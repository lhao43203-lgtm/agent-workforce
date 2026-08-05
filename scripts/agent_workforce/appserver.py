"""Minimal, defensive JSONL client for the Codex App Server.

The coordinator uses this module as a transport adapter.  It deliberately does
not understand workforce state and it never approves server-initiated requests.
"""

from __future__ import annotations

import collections
import json
import os
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping, MutableMapping, Sequence


DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_TURN_COMPLETION_TIMEOUT = 3_600.0
DEFAULT_MAX_LINE_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_NOTIFICATIONS = 1_000
DEFAULT_THREAD_STARTED_RECOVERY_TIMEOUT = 5.0
_CODEX_ENV_KEYS = ("AGENT_WORKFORCE_CODEX_CLI", "CODEX_CLI_PATH")
_TURN_COMPLETION_TIMEOUT_ENV = "AGENT_WORKFORCE_TURN_COMPLETION_TIMEOUT_SECONDS"


class AppServerError(RuntimeError):
    """Base error carrying a stable code for the CLI/worker boundary."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.details = dict(details or {})


class AppServerDiscoveryError(AppServerError):
    def __init__(self, attempts: Sequence[Mapping[str, str]]) -> None:
        super().__init__(
            "APP_SERVER_EXECUTABLE_NOT_FOUND",
            "No usable Codex executable was found.",
            details={"attempts": list(attempts)},
        )


class AppServerTimeout(AppServerError):
    def __init__(self, method: str, timeout: float) -> None:
        super().__init__(
            "APP_SERVER_TIMEOUT",
            f"App Server request {method!r} timed out after {timeout:g} seconds.",
            retryable=True,
            details={"method": method, "timeout_seconds": timeout},
        )


class AppServerRemoteError(AppServerError):
    def __init__(self, method: str, error: Any) -> None:
        error_object = error if isinstance(error, Mapping) else {"message": str(error)}
        message = str(error_object.get("message", "App Server returned an error."))
        retryable = any(
            token in message.casefold()
            for token in ("active turn", "busy", "conflict", "temporarily unavailable", "try again")
        )
        super().__init__(
            "APP_SERVER_REMOTE_ERROR",
            message,
            retryable=retryable,
            details={"method": method, "remote_error": dict(error_object)},
        )


class AppServerLineTooLarge(AppServerError):
    def __init__(self, maximum: int) -> None:
        super().__init__(
            "APP_SERVER_LINE_TOO_LARGE",
            f"App Server emitted a JSONL record larger than {maximum} bytes.",
            details={"max_line_bytes": maximum},
        )


@dataclass(frozen=True)
class AppServerNotification:
    method: str
    params: Any
    raw: Mapping[str, Any]


@dataclass
class _PendingCall:
    method: str
    event: threading.Event = field(default_factory=threading.Event)
    result: Any = None
    error: BaseException | None = None


def _creation_flags() -> int:
    if os.name != "nt":
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _version_is_usable(
    executable: Path,
    *,
    runner: Callable[..., Any] = subprocess.run,
    timeout: float = 5.0,
) -> tuple[bool, str]:
    if not executable.is_file():
        return False, "not a file"
    try:
        completed = runner(
            [str(executable), "--version"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    output = f"{getattr(completed, 'stdout', '')}\n{getattr(completed, 'stderr', '')}".strip()
    if getattr(completed, "returncode", 1) != 0:
        return False, f"--version exited {completed.returncode}"
    if "codex" not in output.casefold():
        return False, "--version output did not identify Codex"
    return True, output.splitlines()[0][:200]


def discover_codex_executable(
    *,
    environ: Mapping[str, str] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] = subprocess.run,
) -> Path:
    """Find and validate Codex without copying or modifying its executable.

    Resolution order is explicit environment overrides, the executable PATH,
    then the newest Desktop-bundled ``LOCALAPPDATA/OpenAI/Codex/bin/*/codex.exe``.
    Invalid candidates are skipped and reported only through the final error.
    """

    environment = os.environ if environ is None else environ
    candidates: list[tuple[str, Path]] = []
    for key in _CODEX_ENV_KEYS:
        value = environment.get(key)
        if value:
            candidates.append((key, Path(value)))

    path_candidate = which("codex")
    if path_candidate:
        candidates.append(("PATH", Path(path_candidate)))
    exe_candidate = which("codex.exe")
    if exe_candidate:
        candidates.append(("PATH", Path(exe_candidate)))

    local_app_data = environment.get("LOCALAPPDATA")
    if local_app_data:
        bundled_root = Path(local_app_data) / "OpenAI" / "Codex" / "bin"
        bundled = list(bundled_root.glob("*/codex.exe")) if bundled_root.is_dir() else []

        def modified(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:
                return -1.0

        for path in sorted(bundled, key=modified, reverse=True):
            candidates.append(("LOCALAPPDATA", path))

    seen: set[str] = set()
    attempts: list[dict[str, str]] = []
    for source, candidate in candidates:
        try:
            normalized = candidate.expanduser().resolve(strict=False)
        except OSError:
            normalized = candidate
        identity = os.path.normcase(str(normalized))
        if identity in seen:
            continue
        seen.add(identity)
        usable, detail = _version_is_usable(normalized, runner=runner)
        attempts.append({"source": source, "path": str(normalized), "detail": detail})
        if usable:
            return normalized
    raise AppServerDiscoveryError(attempts)


class AppServerClient:
    """Thread-safe client for ``codex app-server --listen stdio://``."""

    def __init__(
        self,
        executable: str | os.PathLike[str],
        *,
        cwd: str | os.PathLike[str] | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        max_line_bytes: int = DEFAULT_MAX_LINE_BYTES,
        max_notifications: int = DEFAULT_MAX_NOTIFICATIONS,
        process_factory: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        if request_timeout <= 0:
            raise ValueError("request_timeout must be positive")
        if max_line_bytes < 256:
            raise ValueError("max_line_bytes must be at least 256")
        if max_notifications < 1:
            raise ValueError("max_notifications must be positive")
        self.executable = Path(executable)
        self.cwd = Path(cwd) if cwd is not None else None
        self.request_timeout = request_timeout
        self.max_line_bytes = max_line_bytes
        self._process_factory = process_factory
        self._process: Any | None = None
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._notification_condition = threading.Condition(self._state_lock)
        self._pending: MutableMapping[int, _PendingCall] = {}
        self._next_id = 1
        self._notifications: collections.deque[AppServerNotification] = collections.deque(
            maxlen=max_notifications
        )
        self._orphan_responses: collections.deque[Mapping[str, Any]] = collections.deque(maxlen=100)
        self._server_requests: collections.deque[Mapping[str, Any]] = collections.deque(maxlen=100)
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=100)
        self._fatal_error: BaseException | None = None
        self._closing = False
        self.initialize_result: Any = None

    @classmethod
    def discover(cls, **kwargs: Any) -> "AppServerClient":
        discovery_keys = {"environ", "which", "runner"}
        discovery = {key: kwargs.pop(key) for key in list(kwargs) if key in discovery_keys}
        return cls(discover_codex_executable(**discovery), **kwargs)

    @property
    def stderr_tail(self) -> str:
        with self._state_lock:
            return "".join(self._stderr_tail)[-16_384:]

    @property
    def orphan_responses(self) -> tuple[Mapping[str, Any], ...]:
        with self._state_lock:
            return tuple(self._orphan_responses)

    @property
    def rejected_server_requests(self) -> tuple[Mapping[str, Any], ...]:
        with self._state_lock:
            return tuple(self._server_requests)

    def start(self) -> Any:
        if self._process is not None:
            return self.initialize_result
        command = [str(self.executable), "app-server", "--listen", "stdio://"]
        options: dict[str, Any] = {
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "bufsize": 0,
        }
        if self.cwd is not None:
            options["cwd"] = str(self.cwd)
        flags = _creation_flags()
        if flags:
            options["creationflags"] = flags
        try:
            self._process = self._process_factory(command, **options)
        except OSError as exc:
            self._process = None
            raise AppServerError(
                "APP_SERVER_START_FAILED",
                f"Could not start Codex App Server: {exc}",
                retryable=True,
            ) from exc
        if self._process.stdin is None or self._process.stdout is None or self._process.stderr is None:
            self.close()
            raise AppServerError("APP_SERVER_START_FAILED", "App Server stdio pipes are unavailable.")

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="agent-workforce-appserver-stdout",
            daemon=True,
        )
        self._stderr_thread = threading.Thread(
            target=self._stderr_loop,
            name="agent-workforce-appserver-stderr",
            daemon=True,
        )
        self._reader_thread.start()
        self._stderr_thread.start()
        try:
            self.initialize_result = self.request(
                "initialize",
                {
                    "clientInfo": {
                        "name": "agent-workforce",
                        "title": "Agent Workforce",
                        "version": "0.2.0",
                    }
                },
            )
            self.notify("initialized", {})
            return self.initialize_result
        except BaseException:
            self.close()
            raise

    def request(self, method: str, params: Any | None = None, *, timeout: float | None = None) -> Any:
        if not method:
            raise ValueError("method is required")
        effective_timeout = self.request_timeout if timeout is None else timeout
        if effective_timeout <= 0:
            raise ValueError("timeout must be positive")
        with self._state_lock:
            if self._fatal_error is not None:
                raise self._fatal_error
            if self._process is None:
                raise AppServerError("APP_SERVER_NOT_STARTED", "Call start() before sending requests.")
            request_id = self._next_id
            self._next_id += 1
            pending = _PendingCall(method=method)
            self._pending[request_id] = pending
        message: dict[str, Any] = {"id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        try:
            self._write_message(message)
        except BaseException:
            with self._state_lock:
                self._pending.pop(request_id, None)
            raise
        if not pending.event.wait(effective_timeout):
            with self._state_lock:
                unresolved = self._pending.pop(request_id, None)
            if unresolved is not None:
                raise AppServerTimeout(method, effective_timeout)
            pending.event.wait()
        if pending.error is not None:
            raise pending.error
        return pending.result

    def notify(self, method: str, params: Any | None = None) -> None:
        if not method:
            raise ValueError("method is required")
        with self._state_lock:
            if self._fatal_error is not None:
                raise self._fatal_error
            if self._process is None:
                raise AppServerError("APP_SERVER_NOT_STARTED", "Call start() before sending notifications.")
        message: dict[str, Any] = {"method": method}
        if params is not None:
            message["params"] = params
        self._write_message(message)

    def wait_for_notification(
        self,
        method: str,
        *,
        predicate: Callable[[AppServerNotification], bool] | None = None,
        timeout: float | None = None,
    ) -> AppServerNotification:
        effective_timeout = self.request_timeout if timeout is None else timeout
        deadline = time.monotonic() + effective_timeout
        with self._notification_condition:
            while True:
                for index, notification in enumerate(self._notifications):
                    if notification.method == method and (predicate is None or predicate(notification)):
                        del self._notifications[index]
                        return notification
                if self._fatal_error is not None:
                    raise self._fatal_error
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AppServerTimeout(f"notification:{method}", effective_timeout)
                self._notification_condition.wait(remaining)

    def thread_start(
        self,
        *,
        cwd: str | os.PathLike[str],
        approval_policy: str = "never",
        model: str | None = None,
        sandbox: Any = "workspaceWrite",
        extra: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        params: dict[str, Any] = {
            "cwd": str(Path(cwd).resolve()),
            "approvalPolicy": approval_policy,
        }
        if model is not None:
            params["model"] = model
        params["sandbox"] = sandbox
        if extra:
            params.update(extra)
        return self.request("thread/start", params, timeout=timeout)

    def thread_resume(self, thread_id: str, *, timeout: float | None = None) -> Any:
        return self.request("thread/resume", {"threadId": thread_id}, timeout=timeout)

    def thread_read(
        self,
        thread_id: str,
        *,
        include_turns: bool = True,
        timeout: float | None = None,
    ) -> Any:
        return self.request(
            "thread/read",
            {"threadId": thread_id, "includeTurns": include_turns},
            timeout=timeout,
        )

    def thread_list(
        self,
        *,
        archived: bool,
        cursor: str | None = None,
        limit: int = 100,
        use_state_db_only: bool = True,
        timeout: float | None = None,
    ) -> Any:
        params: dict[str, Any] = {
            "archived": archived,
            "limit": limit,
            "useStateDbOnly": use_state_db_only,
        }
        if cursor is not None:
            params["cursor"] = cursor
        return self.request("thread/list", params, timeout=timeout)

    def thread_archive(self, thread_id: str, *, timeout: float | None = None) -> Any:
        return self.request("thread/archive", {"threadId": thread_id}, timeout=timeout)

    def turn_start(
        self,
        thread_id: str,
        input_items: Sequence[Mapping[str, Any]],
        *,
        extra: Mapping[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        if not input_items:
            raise ValueError("input_items must not be empty")
        params: dict[str, Any] = {
            "threadId": thread_id,
            "input": [dict(item) for item in input_items],
        }
        if extra:
            params.update(extra)
        return self.request("turn/start", params, timeout=timeout)

    def wait_turn_completed(
        self,
        *,
        turn_id: str,
        thread_id: str | None = None,
        timeout: float | None = None,
    ) -> AppServerNotification:
        def matches(notification: AppServerNotification) -> bool:
            params = notification.params if isinstance(notification.params, Mapping) else {}
            turn = params.get("turn") if isinstance(params.get("turn"), Mapping) else {}
            observed_turn_id = params.get("turnId") or turn.get("id")
            observed_thread_id = params.get("threadId") or turn.get("threadId")
            return observed_turn_id == turn_id and (
                thread_id is None or observed_thread_id in (None, thread_id)
            )

        return self.wait_for_notification("turn/completed", predicate=matches, timeout=timeout)

    def _write_message(self, message: Mapping[str, Any]) -> None:
        encoded = (json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if len(encoded) > self.max_line_bytes:
            raise AppServerLineTooLarge(self.max_line_bytes)
        process = self._process
        if process is None or process.stdin is None:
            raise AppServerError("APP_SERVER_CLOSED", "App Server input is closed.", retryable=True)
        try:
            with self._write_lock:
                process.stdin.write(encoded)
                process.stdin.flush()
        except (OSError, ValueError) as exc:
            error = AppServerError(
                "APP_SERVER_WRITE_FAILED",
                f"Could not write to App Server: {exc}",
                retryable=True,
            )
            self._set_fatal(error)
            raise error from exc

    def _reader_loop(self) -> None:
        process = self._process
        assert process is not None and process.stdout is not None
        try:
            while True:
                raw = process.stdout.readline(self.max_line_bytes + 1)
                if raw in (b"", ""):
                    if not self._closing:
                        self._set_fatal(
                            AppServerError(
                                "APP_SERVER_CLOSED",
                                "App Server closed its output stream.",
                                retryable=True,
                            )
                        )
                    return
                if isinstance(raw, str):
                    raw = raw.encode("utf-8")
                if len(raw) > self.max_line_bytes:
                    self._set_fatal(AppServerLineTooLarge(self.max_line_bytes))
                    return
                if not raw.strip():
                    continue
                try:
                    message = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    self._set_fatal(
                        AppServerError(
                            "APP_SERVER_INVALID_JSON",
                            f"App Server emitted invalid JSONL: {exc}",
                        )
                    )
                    return
                if not isinstance(message, Mapping):
                    self._set_fatal(
                        AppServerError("APP_SERVER_PROTOCOL_ERROR", "App Server message must be an object.")
                    )
                    return
                self._dispatch_message(message)
        except (OSError, ValueError) as exc:
            if not self._closing:
                self._set_fatal(
                    AppServerError(
                        "APP_SERVER_READ_FAILED",
                        f"Could not read from App Server: {exc}",
                        retryable=True,
                    )
                )

    def _dispatch_message(self, message: Mapping[str, Any]) -> None:
        if "method" in message:
            if "id" in message:
                with self._state_lock:
                    self._server_requests.append(dict(message))
                self._write_message(
                    {
                        "id": message["id"],
                        "error": {
                            "code": -32601,
                            "message": "Agent Workforce does not permit server-initiated requests.",
                        },
                    }
                )
                return
            notification = AppServerNotification(
                method=str(message["method"]),
                params=message.get("params"),
                raw=dict(message),
            )
            if notification.method.casefold().endswith("delta"):
                return
            with self._notification_condition:
                self._notifications.append(notification)
                self._notification_condition.notify_all()
            return

        if "id" not in message:
            self._set_fatal(
                AppServerError("APP_SERVER_PROTOCOL_ERROR", "Response did not contain an id or method.")
            )
            return
        response_id = message["id"]
        with self._state_lock:
            pending = self._pending.pop(response_id, None)
            if pending is None:
                self._orphan_responses.append(dict(message))
                return
        if "error" in message:
            pending.error = AppServerRemoteError(pending.method, message["error"])
        elif "result" in message:
            pending.result = message["result"]
        else:
            pending.error = AppServerError(
                "APP_SERVER_PROTOCOL_ERROR",
                f"Response to {pending.method!r} contained neither result nor error.",
            )
        pending.event.set()

    def _stderr_loop(self) -> None:
        process = self._process
        assert process is not None and process.stderr is not None
        try:
            while True:
                raw = process.stderr.readline(4097)
                if raw in (b"", ""):
                    return
                if isinstance(raw, bytes):
                    line = raw.decode("utf-8", errors="replace")
                else:
                    line = raw
                with self._state_lock:
                    self._stderr_tail.append(line[:4097])
        except (OSError, ValueError):
            return

    def _set_fatal(self, error: BaseException) -> None:
        with self._notification_condition:
            if self._fatal_error is not None:
                return
            self._fatal_error = error
            pending = list(self._pending.values())
            self._pending.clear()
            self._notification_condition.notify_all()
        for call in pending:
            call.error = error
            call.event.set()

    def close(self) -> None:
        process = self._process
        if process is None:
            return
        self._closing = True
        self._set_fatal(AppServerError("APP_SERVER_CLOSED", "App Server client was closed."))
        try:
            if process.stdin is not None:
                process.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            try:
                process.kill()
            except OSError:
                pass
        for stream_name in ("stdout", "stderr"):
            stream: BinaryIO | None = getattr(process, stream_name, None)
            if stream is not None:
                try:
                    stream.close()
                except (OSError, ValueError):
                    pass
        current = threading.current_thread()
        for thread in (self._reader_thread, self._stderr_thread):
            if thread is not None and thread is not current:
                thread.join(timeout=1)
        self._process = None

    def __enter__(self) -> "AppServerClient":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


class CodexAppServerPlatform:
    """Synchronous platform facade used by the durable coordinator."""

    def __init__(
        self,
        client: AppServerClient,
        *,
        turn_completion_timeout: float = DEFAULT_TURN_COMPLETION_TIMEOUT,
    ):
        if turn_completion_timeout <= 0:
            raise ValueError("turn_completion_timeout must be positive")
        self.client = client
        self.turn_completion_timeout = turn_completion_timeout
        self.warnings: list[dict[str, Any]] = []
        self._started_thread_ids: set[str] = set()

    @classmethod
    def from_environment(
        cls, *, environ: Mapping[str, str] | None = None
    ) -> "CodexAppServerPlatform":
        environment = os.environ if environ is None else environ
        raw_timeout = environment.get(_TURN_COMPLETION_TIMEOUT_ENV)
        try:
            turn_completion_timeout = (
                DEFAULT_TURN_COMPLETION_TIMEOUT if raw_timeout is None else float(raw_timeout)
            )
        except ValueError as exc:
            raise AppServerError(
                "INVALID_TURN_COMPLETION_TIMEOUT",
                f"{_TURN_COMPLETION_TIMEOUT_ENV} must be a positive number.",
            ) from exc
        if turn_completion_timeout <= 0:
            raise AppServerError(
                "INVALID_TURN_COMPLETION_TIMEOUT",
                f"{_TURN_COMPLETION_TIMEOUT_ENV} must be a positive number.",
            )
        client = AppServerClient.discover(environ=environment)
        client.start()
        return cls(client, turn_completion_timeout=turn_completion_timeout)

    @staticmethod
    def _mapping(value: Any, label: str) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            raise AppServerError("APP_SERVER_PROTOCOL_ERROR", f"{label} response must be an object.")
        return value

    def create_thread(self, *, cwd: str, title: str) -> str:
        recovered = False
        try:
            response = self._mapping(self.client.thread_start(cwd=cwd), "thread/start")
            thread = self._mapping(response.get("thread"), "thread/start thread")
        except AppServerTimeout as start_error:
            def is_untracked_started_thread(notification: AppServerNotification) -> bool:
                params = notification.params
                if not isinstance(params, Mapping):
                    return False
                candidate = params.get("thread")
                if not isinstance(candidate, Mapping):
                    return False
                candidate_id = candidate.get("id")
                return (
                    isinstance(candidate_id, str)
                    and bool(candidate_id)
                    and candidate_id not in self._started_thread_ids
                )

            timeout = min(
                DEFAULT_THREAD_STARTED_RECOVERY_TIMEOUT,
                max(0.1, float(getattr(self.client, "request_timeout", 1.0))),
            )
            try:
                notification = self.client.wait_for_notification(
                    "thread/started",
                    predicate=is_untracked_started_thread,
                    timeout=timeout,
                )
            except AppServerError:
                raise start_error
            params = self._mapping(notification.params, "thread/started")
            thread = self._mapping(params.get("thread"), "thread/started thread")
            recovered = True
        thread_id = thread.get("id")
        if not isinstance(thread_id, str) or not thread_id:
            raise AppServerError("APP_SERVER_PROTOCOL_ERROR", "thread/start returned no thread id.")
        self._started_thread_ids.add(thread_id)
        if recovered:
            self.warnings.append(
                {
                    "code": "THREAD_START_RESPONSE_RECOVERED",
                    "message": "Recovered a created thread from thread/started after the response timed out.",
                    "thread_id": thread_id,
                }
            )
        try:
            self.client.request("thread/name/set", {"threadId": thread_id, "name": title})
        except Exception as exc:
            # Naming is cosmetic. Once thread/start returned an ID, losing that ID
            # would create an untracked orphan that the coordinator cannot archive.
            self.warnings.append(
                {
                    "code": getattr(exc, "code", "THREAD_NAME_FAILED"),
                    "message": str(exc),
                    "thread_id": thread_id,
                }
            )
        return thread_id

    @staticmethod
    def _turn_items(prompt: str, skill_path: str) -> list[dict[str, Any]]:
        return [
            {"type": "text", "text": prompt, "text_elements": []},
            {
                "type": "skill",
                "name": "manage-agent-workforce",
                "path": skill_path,
            },
        ]

    def start_turn(self, *, thread_id: str, prompt: str, skill_path: str) -> dict[str, Any]:
        response = self._mapping(
            self.client.turn_start(thread_id, self._turn_items(prompt, skill_path)),
            "turn/start",
        )
        turn = self._mapping(response.get("turn"), "turn/start turn")
        turn_id = turn.get("id")
        if not isinstance(turn_id, str) or not turn_id:
            raise AppServerError("APP_SERVER_PROTOCOL_ERROR", "turn/start returned no turn id.")
        if turn.get("status") == "completed":
            return dict(turn)
        notification = self.client.wait_turn_completed(
            turn_id=turn_id,
            thread_id=thread_id,
            timeout=self.turn_completion_timeout,
        )
        params = self._mapping(notification.params, "turn/completed")
        completed = self._mapping(params.get("turn"), "turn/completed turn")
        status = completed.get("status")
        if status != "completed":
            raise AppServerError(
                "APP_SERVER_TURN_INCOMPLETE",
                f"Codex turn {turn_id} ended with status {status!r}.",
                retryable=True,
                details={"thread_id": thread_id, "turn_id": turn_id, "status": status},
            )
        return dict(completed)

    def wake_thread(self, *, thread_id: str, prompt: str, skill_path: str) -> dict[str, Any]:
        self.client.thread_resume(thread_id)
        return self.start_turn(thread_id=thread_id, prompt=prompt, skill_path=skill_path)

    def read_thread(self, *, thread_id: str, include_turns: bool) -> dict[str, Any]:
        response = self._mapping(
            self.client.thread_read(thread_id, include_turns=include_turns),
            "thread/read",
        )
        return dict(self._mapping(response.get("thread"), "thread/read thread"))

    def archive_thread(self, *, thread_id: str) -> dict[str, Any]:
        result = self.client.thread_archive(thread_id)
        return {"ok": True, "result": result}

    def is_thread_archived(self, *, thread_id: str) -> bool:
        cursor: str | None = None
        seen_cursors: set[str] = set()
        while True:
            response = self._mapping(
                self.client.thread_list(archived=True, cursor=cursor),
                "thread/list",
            )
            data = response.get("data")
            if not isinstance(data, Sequence) or isinstance(data, (str, bytes, bytearray)):
                raise AppServerError(
                    "APP_SERVER_PROTOCOL_ERROR", "thread/list data must be an array."
                )
            for thread in data:
                if isinstance(thread, Mapping) and thread.get("id") == thread_id:
                    return True
            next_cursor = response.get("nextCursor")
            if next_cursor is None:
                return False
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen_cursors:
                raise AppServerError(
                    "APP_SERVER_PROTOCOL_ERROR", "thread/list returned an invalid cursor."
                )
            seen_cursors.add(next_cursor)
            cursor = next_cursor

    def close(self) -> None:
        self.client.close()


__all__ = [
    "AppServerClient",
    "AppServerDiscoveryError",
    "AppServerError",
    "AppServerLineTooLarge",
    "AppServerNotification",
    "AppServerRemoteError",
    "AppServerTimeout",
    "CodexAppServerPlatform",
    "DEFAULT_TURN_COMPLETION_TIMEOUT",
    "discover_codex_executable",
]
