from __future__ import annotations

import base64
import csv
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .graphify_worker import (
    MAX_GRAPH_BYTES,
    MAX_STATE_BYTES,
    WorkerError as GraphifyWorkerError,
    _bounded_file_sha256 as _worker_bounded_file_sha256,
    _load_validated_manifest_artifact,
)
from .graphify_worker import _code_source_revision, _read_bounded_json, _valid_map_state
from .service import Workforce, WorkforceError


PINNED_GRAPHIFY_VERSION = "0.9.35"
PINNED_GRAPHIFY_WHEEL_SHA256 = (
    "97f5aa68a2779fe0bf14ce0419c3bfa42afeca2f4dc0c3db93b922c191f6967f"
)
PINNED_GRAPHIFY_SKILL_SHA256 = (
    "973adef5ea6b52ba5b2fa05947a1c06abbc96c2b75dada3b14917c864dbee4d9"
)
PINNED_GRAPHIFY_LOCK_SHA256 = (
    "2df8a5eb0c99ab96b731253932ab47dcc0f8efc23931a41d21eacedd3b4ea931"
)

_ACTIONS = {
    "status",
    "build-code",
    "refresh-code",
    "query",
    "path",
    "affected",
    "explain",
}
_WRITE_ACTIONS = {"build-code", "refresh-code"}
_MAX_INPUT_BYTES = 64 * 1024
_MAX_OUTPUT_BYTES = 1024 * 1024
_SAFE_CHILD_ENV_KEYS = {
    "COMSPEC",
    "HOME",
    "LANG",
    "LC_ALL",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL",
    "PROCESSOR_REVISION",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "USERPROFILE",
    "WINDIR",
}
_DEFAULT_GRAPHIFY_LOCK = (
    Path(__file__).resolve().parents[2] / "resources" / "graphify" / "graphify-lock.json"
)


def _run_bounded_text(
    runner: Callable[..., subprocess.CompletedProcess[str]],
    command: Sequence[str],
    *,
    max_output_bytes: int,
    **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    if not isinstance(max_output_bytes, int) or max_output_bytes < 0:
        raise ValueError("max_output_bytes must be a non-negative integer")
    if runner is not subprocess.run:
        completed = runner(command, capture_output=True, text=True, **kwargs)
        if (
            not isinstance(completed.stdout, str)
            or len(completed.stdout.encode("utf-8", errors="replace"))
            > max_output_bytes
        ):
            raise subprocess.SubprocessError(
                "test runner stdout exceeded the configured byte limit"
            )
        return completed

    input_value = kwargs.pop("input", None)
    timeout = kwargs.pop("timeout", None)
    check = kwargs.pop("check", False)
    controlled_streams = {
        "capture_output",
        "encoding",
        "errors",
        "stderr",
        "stdin",
        "stdout",
        "text",
        "universal_newlines",
    }
    if controlled_streams & set(kwargs):
        raise ValueError("bounded subprocess I/O streams cannot be overridden")
    if input_value is None:
        input_bytes = None
    elif isinstance(input_value, str):
        input_bytes = input_value.encode("utf-8")
    elif isinstance(input_value, (bytes, bytearray)):
        input_bytes = bytes(input_value)
    else:
        raise TypeError("bounded subprocess input must be text or bytes")

    process = subprocess.Popen(
        command,
        stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )
    assert process.stdout is not None
    output = bytearray()
    read_errors: list[OSError] = []
    write_errors: list[OSError] = []

    def read_stdout() -> None:
        try:
            while len(output) <= max_output_bytes:
                chunk = process.stdout.read(max_output_bytes + 1 - len(output))
                if not chunk:
                    break
                output.extend(chunk)
        except OSError as exc:
            read_errors.append(exc)
        finally:
            process.stdout.close()

    def write_stdin() -> None:
        assert process.stdin is not None
        try:
            if input_bytes:
                process.stdin.write(input_bytes)
                process.stdin.flush()
        except BrokenPipeError:
            pass
        except OSError as exc:
            write_errors.append(exc)
        finally:
            try:
                process.stdin.close()
            except BrokenPipeError:
                pass

    def stop_process() -> None:
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=1)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    writer = None
    if input_bytes is not None:
        writer = threading.Thread(target=write_stdin, daemon=True)
        writer.start()

    started = time.monotonic()
    try:
        reader.join(timeout=timeout)
        if reader.is_alive():
            stop_process()
            reader.join(timeout=1)
            if writer is not None:
                writer.join(timeout=1)
            raise subprocess.TimeoutExpired(
                command,
                timeout,
                output=bytes(output).decode("utf-8", errors="replace"),
            )
        if len(output) > max_output_bytes:
            stop_process()
        else:
            remaining = None
            if timeout is not None:
                remaining = max(0.0, float(timeout) - (time.monotonic() - started))
            process.wait(timeout=remaining)
        if writer is not None:
            writer.join(timeout=1)
        if read_errors:
            raise read_errors[0]
        if write_errors:
            raise write_errors[0]
    except BaseException:
        stop_process()
        raise

    completed = subprocess.CompletedProcess(
        process.args,
        process.returncode,
        stdout=bytes(output).decode("utf-8", errors="replace"),
        stderr="",
    )
    if check:
        completed.check_returncode()
    return completed


def _bounded_file_sha256(path: Path, *, max_bytes: int) -> str:
    return _worker_bounded_file_sha256(path, max_bytes=max_bytes)


_RUNTIME_PROBE = r"""
import base64
import csv
from concurrent.futures import ThreadPoolExecutor
import hashlib
import importlib.metadata as metadata
import json
from pathlib import Path
import platform
import re
import sys

def normalized(name):
    return re.sub(r"[-_.]+", "-", name).lower()

def file_sha256(candidate):
    digest = hashlib.sha256()
    with candidate.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.digest()

def stable_payload_manifest(record):
    entries = []
    for path, encoded_hash, size in csv.reader(record.splitlines()):
        path = path.replace("\\", "/")
        lowered = path.lower()
        if (
            not encoded_hash
            or not size
            or path.startswith("../")
            or ".data/scripts/" in lowered
            or lowered.endswith(("/record", "/installer", "/requested", "/direct_url.json"))
        ):
            continue
        algorithm, separator, digest = encoded_hash.partition("=")
        if separator != "=" or algorithm != "sha256":
            continue
        entries.append((path, digest, str(size)))
    canonical = "".join(
        f"{path},{encoded_hash},{size}\n"
        for path, encoded_hash, size in sorted(entries)
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest(), entries

def inspect_distribution(distribution, site_packages):
    record = distribution.read_text("RECORD")
    failures = 0
    checked = 0
    owned_site_files = set()
    if record:
        for path, encoded_hash, expected_size in csv.reader(record.splitlines()):
            candidate = distribution.locate_file(path)
            if not encoded_hash:
                continue
            algorithm, separator, expected = encoded_hash.partition("=")
            if separator != "=" or algorithm != "sha256":
                failures += 1
                continue
            try:
                if expected_size and candidate.stat().st_size != int(expected_size):
                    failures += 1
                    continue
                observed = base64.urlsafe_b64encode(
                    file_sha256(candidate)
                ).rstrip(b"=").decode("ascii")
            except (OSError, ValueError):
                failures += 1
                continue
            checked += 1
            if observed != expected:
                failures += 1
                continue
            try:
                relative = candidate.resolve().relative_to(site_packages.resolve())
                owned_site_files.add(relative.as_posix().casefold())
            except (OSError, ValueError):
                pass
    payload_manifest_sha256, _payload_entries = stable_payload_manifest(record or "")
    return {
        "version": distribution.version,
        "record_verified": bool(record) and checked > 0 and failures == 0,
        "record_failures": failures,
        "record_sha256": hashlib.sha256(record.encode("utf-8")).hexdigest() if record else None,
        "payload_manifest_sha256": payload_manifest_sha256 if record else None,
        "owned_site_files": sorted(owned_site_files),
    }

def runtime_site_packages():
    executable = Path(sys.executable)
    if sys.platform == "win32":
        return executable.parent.parent / "Lib" / "site-packages"
    return (
        executable.parent.parent
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )

def unowned_executable_files(site_packages, owned_site_files):
    executable_suffixes = {
        ".dll", ".dylib", ".egg-link", ".pth", ".py", ".pyc", ".pyd", ".pyw", ".so", ".zip"
    }
    unexpected = {}
    for candidate in site_packages.rglob("*"):
        if not candidate.is_file() or candidate.suffix.casefold() not in executable_suffixes:
            continue
        relative = candidate.relative_to(site_packages).as_posix().casefold()
        if relative in owned_site_files:
            continue
        if candidate.suffix.casefold() == ".pyc" and "/__pycache__/" in f"/{relative}":
            continue
        unexpected[relative] = file_sha256(candidate).hex()
    return dict(sorted(unexpected.items()))

result = {
    "version": None,
    "record_verified": False,
    "record_failures": 0,
    "distributions": {},
    "duplicate_distributions": [],
    "unowned_executable_files": {},
    "target": {
        "os": platform.system().casefold(),
        "arch": "x86_64" if platform.machine().casefold() in {"amd64", "x86_64"} else platform.machine().casefold(),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}",
    },
}
try:
    site_packages = runtime_site_packages()
    distributions = []
    names = set()
    for distribution in metadata.distributions(path=[str(site_packages)]):
        name = distribution.metadata.get("Name")
        if not isinstance(name, str) or not name:
            continue
        normalized_name = normalized(name)
        if normalized_name in names:
            result["duplicate_distributions"].append(normalized_name)
        names.add(normalized_name)
        distributions.append((normalized_name, distribution))
    with ThreadPoolExecutor(max_workers=min(8, max(1, len(distributions)))) as executor:
        inspected = executor.map(
            inspect_distribution,
            (distribution for _name, distribution in distributions),
            (site_packages for _name, _distribution in distributions),
        )
        for (name, _distribution), evidence in zip(distributions, inspected):
            result["distributions"][name] = evidence
    owned_site_files = {
        path
        for evidence in result["distributions"].values()
        for path in evidence.pop("owned_site_files", [])
    }
    result["unowned_executable_files"] = unowned_executable_files(
        site_packages, owned_site_files
    )
    graphify = result["distributions"].get("graphifyy") or {}
    result["version"] = graphify.get("version")
    result["record_verified"] = bool(graphify.get("record_verified"))
    result["record_failures"] = int(graphify.get("record_failures", 0))
except Exception as exc:
    result["probe_error"] = type(exc).__name__
print(json.dumps(result, sort_keys=True))
""".strip()


def _truthy(value: str | None) -> bool:
    return isinstance(value, str) and value.strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _default_runtime_candidates(environ: Mapping[str, str]) -> list[Path]:
    candidates: list[Path] = []
    explicit = environ.get("AGENT_WORKFORCE_GRAPHIFY_PYTHON")
    if explicit:
        candidates.append(Path(explicit))

    local_app_data = environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(
            Path(local_app_data)
            / "AgentWorkforce"
            / "tools"
            / "graphify"
            / PINNED_GRAPHIFY_VERSION
            / "Scripts"
            / "python.exe"
        )
    app_data = environ.get("APPDATA")
    if app_data:
        candidates.append(
            Path(app_data)
            / "uv"
            / "tools"
            / "graphifyy"
            / "Scripts"
            / "python.exe"
        )

    if os.name != "nt":
        home = Path(environ.get("HOME", str(Path.home())))
        candidates.extend(
            [
                home / ".local" / "share" / "uv" / "tools" / "graphifyy" / "bin" / "python",
                home / ".local" / "AgentWorkforce" / "tools" / "graphify" / PINNED_GRAPHIFY_VERSION / "bin" / "python",
            ]
        )
    candidates.append(Path(sys.executable))

    result: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = str(candidate).casefold() if os.name == "nt" else str(candidate)
        if key not in seen:
            seen.add(key)
            result.append(candidate)
    return result


def _default_skill_paths(environ: Mapping[str, str]) -> list[Path]:
    paths: list[Path] = []
    codex_home = environ.get("CODEX_HOME")
    if codex_home:
        paths.append(Path(codex_home) / "skills" / "graphify" / "SKILL.md")
    paths.append(Path.home() / ".codex" / "skills" / "graphify" / "SKILL.md")
    return paths


def inspect_graphify_runtime(
    *,
    environ: Mapping[str, str] | None = None,
    candidates: Sequence[Path] | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    skill_paths: Sequence[Path] | None = None,
    dependency_lock: Mapping[str, Any] | None = None,
    dependency_lock_trusted: bool = False,
) -> dict[str, Any]:
    """Inspect the optional pinned runtime without installing or importing it."""

    environment = dict(os.environ if environ is None else environ)
    if _truthy(environment.get("AGENT_WORKFORCE_GRAPHIFY_DISABLED")):
        return {
            "state": "DISABLED",
            "expected_version": PINNED_GRAPHIFY_VERSION,
            "expected_wheel_sha256": PINNED_GRAPHIFY_WHEEL_SHA256,
        }

    installed_skill_match: bool | None = None
    existing_skill_paths = [
        path
        for path in (skill_paths or _default_skill_paths(environment))
        if path.is_file()
    ]
    if existing_skill_paths:
        installed_skill_match = any(
            hashlib.sha256(path.read_bytes()).hexdigest()
            == PINNED_GRAPHIFY_SKILL_SHA256
            for path in existing_skill_paths
        )

    result_base: dict[str, Any] = {
        "expected_version": PINNED_GRAPHIFY_VERSION,
        "expected_wheel_sha256": PINNED_GRAPHIFY_WHEEL_SHA256,
        "expected_skill_sha256": PINNED_GRAPHIFY_SKILL_SHA256,
        "expected_lock_sha256": PINNED_GRAPHIFY_LOCK_SHA256,
        "installed_skill_snapshot_match": installed_skill_match,
    }
    lock_is_trusted = False
    if dependency_lock is None:
        try:
            lock_bytes = _DEFAULT_GRAPHIFY_LOCK.read_bytes()
            loaded_lock = json.loads(lock_bytes.decode("utf-8"))
            dependency_lock = loaded_lock if isinstance(loaded_lock, dict) else None
            lock_is_trusted = (
                hashlib.sha256(lock_bytes).hexdigest()
                == PINNED_GRAPHIFY_LOCK_SHA256
            )
        except (OSError, UnicodeError, json.JSONDecodeError):
            dependency_lock = None
    else:
        lock_is_trusted = dependency_lock_trusted
    observed_probe: dict[str, Any] | None = None
    observed_python: Path | None = None
    for candidate in candidates or _default_runtime_candidates(environment):
        try:
            if not candidate.is_file():
                continue
            with tempfile.TemporaryDirectory(
                prefix="agent-workforce-graphify-probe-"
            ) as temporary:
                sandbox = Path(temporary)
                completed = _run_bounded_text(
                    runner,
                    [
                        str(candidate),
                        "-I",
                        "-S",
                        "-X",
                        f"pycache_prefix={sandbox / 'pycache'}",
                        "-c",
                        _RUNTIME_PROBE,
                    ],
                    max_output_bytes=_MAX_OUTPUT_BYTES,
                    env=graphify_child_environment(
                        environment, sandbox=sandbox / "environment"
                    ),
                    timeout=30,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError, ValueError):
            continue
        if completed.returncode != 0 or len(completed.stdout) > _MAX_OUTPUT_BYTES:
            continue
        try:
            probe = json.loads(completed.stdout)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(probe, dict) or not isinstance(probe.get("version"), str):
            continue
        observed_probe = probe
        observed_python = candidate
        if probe["version"] == PINNED_GRAPHIFY_VERSION:
            break

    if observed_probe is None or observed_python is None:
        return {**result_base, "state": "MISSING", "version": None}

    version = observed_probe["version"]
    common = {
        **result_base,
        "version": version,
        "record_verified": bool(observed_probe.get("record_verified")),
        "_python": str(observed_python),
    }
    if version != PINNED_GRAPHIFY_VERSION:
        return {**common, "state": "VERSION_MISMATCH"}
    locked_evidence: dict[str, tuple[str, str, str]] = {}
    lock_valid = isinstance(dependency_lock, Mapping) and lock_is_trusted
    if lock_valid:
        root = dependency_lock.get("root")
        dependencies = dependency_lock.get("dependencies")
        target = dependency_lock.get("target")
        bootstrap_files = dependency_lock.get("bootstrap_files", [])
        lock_valid = (
            isinstance(root, Mapping)
            and isinstance(dependencies, list)
            and isinstance(target, Mapping)
            and isinstance(bootstrap_files, list)
            and dict(target) == observed_probe.get("target")
        )
        locked_bootstrap: dict[str, str] = {}
        if lock_valid:
            for entry in bootstrap_files:
                if not isinstance(entry, Mapping):
                    lock_valid = False
                    break
                path = entry.get("path")
                digest = entry.get("sha256")
                if (
                    not isinstance(path, str)
                    or not path
                    or Path(path).is_absolute()
                    or ".." in Path(path).parts
                    or path.casefold() in locked_bootstrap
                    or not isinstance(digest, str)
                    or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                ):
                    lock_valid = False
                    break
                locked_bootstrap[path.casefold()] = digest
        if lock_valid:
            root_name = root.get("name")
            root_version = root.get("version")
            root_record = root.get("record_sha256")
            root_payload = root.get("payload_manifest_sha256")
            if (
                isinstance(root_name, str)
                and isinstance(root_version, str)
                and isinstance(root_record, str)
                and re.fullmatch(r"[0-9a-f]{64}", root_record) is not None
                and isinstance(root_payload, str)
                and re.fullmatch(r"[0-9a-f]{64}", root_payload) is not None
            ):
                locked_evidence[re.sub(r"[-_.]+", "-", root_name).casefold()] = (
                    root_version,
                    root_record,
                    root_payload,
                )
            else:
                lock_valid = False
        if lock_valid:
            for entry in dependencies:
                if not isinstance(entry, Mapping):
                    lock_valid = False
                    break
                name = entry.get("name")
                dependency_version = entry.get("version")
                hashes = entry.get("sha256")
                record_hash = entry.get("record_sha256")
                payload_hash = entry.get("payload_manifest_sha256")
                if (
                    not isinstance(name, str)
                    or not isinstance(dependency_version, str)
                    or not isinstance(hashes, list)
                    or not hashes
                    or any(
                        not isinstance(digest, str)
                        or re.fullmatch(r"[0-9a-f]{64}", digest) is None
                        for digest in hashes
                    )
                    or not isinstance(record_hash, str)
                    or re.fullmatch(r"[0-9a-f]{64}", record_hash) is None
                    or not isinstance(payload_hash, str)
                    or re.fullmatch(r"[0-9a-f]{64}", payload_hash) is None
                ):
                    lock_valid = False
                    break
                normalized_name = re.sub(r"[-_.]+", "-", name).casefold()
                if normalized_name in locked_evidence:
                    lock_valid = False
                    break
                locked_evidence[normalized_name] = (
                    dependency_version,
                    record_hash,
                    payload_hash,
                )
    observed_distributions = observed_probe.get("distributions")
    if not isinstance(observed_distributions, Mapping):
        lock_valid = False
    if lock_valid:
        observed_unowned = observed_probe.get("unowned_executable_files")
        lock_valid = (
            set(observed_distributions) == set(locked_evidence)
            and observed_probe.get("duplicate_distributions") == []
            and isinstance(observed_unowned, Mapping)
            and {
                str(path).casefold(): digest
                for path, digest in observed_unowned.items()
                if isinstance(path, str) and isinstance(digest, str)
            }
            == locked_bootstrap
        )
    if lock_valid:
        for name, (
            expected_version,
            expected_record_hash,
            expected_payload_hash,
        ) in locked_evidence.items():
            installed = observed_distributions.get(name)
            if (
                not isinstance(installed, Mapping)
                or installed.get("version") != expected_version
                or installed.get("record_verified") is not True
                or installed.get("record_sha256") != expected_record_hash
                or installed.get("payload_manifest_sha256") != expected_payload_hash
            ):
                lock_valid = False
                break
    common["dependency_lock_verified"] = bool(lock_valid)
    if not observed_probe.get("record_verified") or not lock_valid:
        return {**common, "state": "INTEGRITY_UNVERIFIED"}
    return {**common, "state": "READY"}


def public_graphify_runtime_status(status: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in status.items() if not key.startswith("_")}


def graphify_child_environment(
    environ: Mapping[str, str] | None = None, *, sandbox: Path | None = None
) -> dict[str, str]:
    source = os.environ if environ is None else environ
    child: dict[str, str] = {}
    for key, value in source.items():
        upper = key.upper()
        if upper in _SAFE_CHILD_ENV_KEYS or upper.startswith("LC_"):
            child[key] = value
    if sandbox is not None:
        home = sandbox / "home"
        app_data = home / "AppData" / "Roaming"
        local_app_data = home / "AppData" / "Local"
        temporary = sandbox / "tmp"
        for directory in (home, app_data, local_app_data, temporary):
            directory.mkdir(parents=True, exist_ok=True)
        child.update(
            {
                "APPDATA": str(app_data),
                "HOME": str(home),
                "LOCALAPPDATA": str(local_app_data),
                "TEMP": str(temporary),
                "TMP": str(temporary),
                "USERPROFILE": str(home),
            }
        )
    child["GRAPHIFY_QUERY_LOG_DISABLE"] = "1"
    child["PYTHONNOUSERSITE"] = "1"
    return child


def _success(code: str, data: Any) -> dict[str, Any]:
    return {"ok": True, "code": code, "data": data, "nextActions": []}


def _error(
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "retryable": retryable,
            "details": dict(details or {}),
        },
    }


class GraphifyAdapter:
    def __init__(
        self,
        *,
        project_root: str | Path,
        environ: Mapping[str, str] | None = None,
        runtime_probe: Callable[[], dict[str, Any]] | None = None,
        identity_resolver: Callable[[bool], dict[str, Any]] | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    ) -> None:
        self.project_root = Path(project_root).resolve()
        self.environ = dict(os.environ if environ is None else environ)
        self.runtime_probe = runtime_probe or (
            lambda: inspect_graphify_runtime(environ=self.environ)
        )
        self.identity_resolver = identity_resolver or self._resolve_workforce_identity
        self.runner = runner

    def _resolve_workforce_identity(self, write: bool) -> dict[str, Any]:
        session_id = self.environ.get("CODEX_THREAD_ID") or self.environ.get(
            "CODEX_SESSION_ID"
        )
        capability = self.environ.get("AGENT_WORKFORCE_SESSION_CAPABILITY")
        if not session_id or not capability:
            raise WorkforceError(
                "SESSION_CAPABILITY_REQUIRED",
                "An active Workforce session and capability are required",
            )
        workforce = Workforce(self.project_root)
        try:
            workforce.authenticate_session(session_id, capability)
            employee = workforce._employee_for_session(
                workforce.database.connection, session_id
            )
            role = workforce.database.connection.execute(
                "SELECT alias FROM roles WHERE role_id = ?",
                (employee["role_id"],),
            ).fetchone()
            if role is None:
                raise WorkforceError("ROLE_NOT_FOUND", "The active role no longer exists")
            ownership_status: str | None = None
            try:
                ownership_status = workforce.organization_status()["ownership"]["status"]
            except WorkforceError as exc:
                if exc.code != "ORGANIZATION_NOT_CONFIGURED":
                    raise
            return {
                "alias": role["alias"],
                "employee_id": employee["employee_id"],
                "role_id": employee["role_id"],
                "ownership_status": ownership_status,
            }
        finally:
            workforce.close()

    def _scan_root(self, payload: Mapping[str, Any]) -> tuple[Path, str] | dict[str, Any]:
        raw = payload.get("scan_root", ".")
        if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
            return _error("GRAPHIFY_INVALID_INPUT", "scan_root must be a project-relative path")
        supplied = Path(raw)
        if supplied.is_absolute():
            return _error("GRAPHIFY_PATH_ESCAPE", "scan_root must be project-relative")
        try:
            resolved = (self.project_root / supplied).resolve()
            relative = resolved.relative_to(self.project_root).as_posix() or "."
        except (OSError, RuntimeError, ValueError):
            return _error("GRAPHIFY_PATH_ESCAPE", "scan_root escapes the project root")
        if not resolved.exists() or not resolved.is_dir():
            return _error("GRAPHIFY_SCAN_ROOT_NOT_FOUND", "scan_root is not an existing directory")
        return resolved, relative

    def _status(self) -> dict[str, Any]:
        runtime = self.runtime_probe()
        public_runtime = public_graphify_runtime_status(runtime)
        state_path = self.project_root / "graphify-out" / "map-state.json"
        graph_path = self.project_root / "graphify-out" / "graph.json"
        manifest_path = self.project_root / "graphify-out" / "manifest.json"
        map_state = "NOT_READY"
        metadata: dict[str, Any] = {}
        if runtime.get("state") == "DISABLED":
            map_state = "DISABLED"
        elif runtime.get("state") != "READY":
            map_state = "UNAVAILABLE"
        elif (
            state_path.is_file()
            and graph_path.is_file()
            and manifest_path.is_file()
        ):
            try:
                stored = _read_bounded_json(
                    state_path, max_bytes=MAX_STATE_BYTES
                )
                observed_hash = _bounded_file_sha256(
                    graph_path, max_bytes=MAX_GRAPH_BYTES
                )
                _manifest, observed_manifest_hash = (
                    _load_validated_manifest_artifact(
                        manifest_path,
                        expected_sha256=(
                            stored.get("manifest_sha256")
                            if isinstance(stored, dict)
                            else None
                        ),
                    )
                )
                if (
                    _valid_map_state(stored)
                    and stored.get("graph_sha256") == observed_hash
                    and stored.get("manifest_sha256")
                    == observed_manifest_hash
                ):
                    map_state = stored["state"]
                    if map_state == "READY":
                        try:
                            scan_root = stored.get("scan_root")
                            if not isinstance(scan_root, str):
                                raise ValueError("missing scan root")
                            resolved_scan_root = (self.project_root / scan_root).resolve()
                            resolved_scan_root.relative_to(self.project_root)
                            if (
                                stored.get("source_revision")
                                != _code_source_revision(
                                    self.project_root, resolved_scan_root
                                )
                            ):
                                map_state = "STALE"
                        except (
                            OSError,
                            RuntimeError,
                            ValueError,
                            WorkforceError,
                            GraphifyWorkerError,
                        ):
                            map_state = "STALE"
                    metadata = {
                        key: stored.get(key)
                        for key in (
                            "graphify_version",
                            "graph_sha256",
                            "manifest_sha256",
                            "generated_at",
                            "scan_root",
                            "source_revision",
                        )
                    }
                else:
                    map_state = "STALE"
            except (
                OSError,
                UnicodeError,
                ValueError,
                json.JSONDecodeError,
                GraphifyWorkerError,
            ):
                map_state = "STALE"
        elif graph_path.exists() or manifest_path.exists() or state_path.exists():
            map_state = "STALE"
        return _success(
            "GRAPHIFY_STATUS",
            {"state": map_state, "runtime": public_runtime, **metadata},
        )

    def execute(self, action: str, payload: Mapping[str, Any] | None = None) -> dict[str, Any]:
        body: Mapping[str, Any] = payload or {}
        if action not in _ACTIONS:
            return _error("GRAPHIFY_ACTION_FORBIDDEN", "Unsupported Graphify adapter action")
        if not isinstance(body, Mapping):
            return _error("GRAPHIFY_INVALID_INPUT", "The adapter body must be an object")
        try:
            encoded_body = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
        except (TypeError, ValueError, RecursionError):
            return _error("GRAPHIFY_INVALID_INPUT", "The adapter body must be JSON serializable")
        if len(encoded_body) > _MAX_INPUT_BYTES:
            return _error("GRAPHIFY_INPUT_TOO_LARGE", "The adapter body exceeds 64 KiB")
        if action == "status":
            return self._status()

        normalized_body = dict(body)
        if action in _WRITE_ACTIONS:
            scan = self._scan_root(body)
            if isinstance(scan, dict):
                return scan
            scan_path, relative_scan_root = scan
            normalized_body["scan_root"] = relative_scan_root
            normalized_body["_scan_root"] = str(scan_path)

        runtime = self.runtime_probe()
        if runtime.get("state") != "READY" or not runtime.get("_python"):
            return _error(
                "GRAPHIFY_UNAVAILABLE",
                "The pinned local Graphify runtime is not ready",
                retryable=True,
                details={"runtime": public_graphify_runtime_status(runtime)},
            )

        write = action in _WRITE_ACTIONS
        try:
            identity = self.identity_resolver(write)
        except WorkforceError as exc:
            return _error(exc.code, exc.message, retryable=exc.retryable, details=exc.details)
        except Exception as exc:
            return _error(
                "GRAPHIFY_IDENTITY_UNAVAILABLE",
                "The current Workforce identity could not be verified",
                details={"cause": type(exc).__name__},
            )
        if write and identity.get("alias") != "engineering-orchestrator":
            return _error(
                "GRAPHIFY_WRITE_FORBIDDEN",
                "Only the active engineering-orchestrator may build or refresh the project map",
            )
        if write and identity.get("ownership_status") != "FINAL":
            return _error(
                "ORGANIZATION_OWNERSHIP_NOT_FINAL",
                "The engineering-orchestrator cannot write the map until ownership is FINAL",
            )

        session_id = self.environ.get("CODEX_THREAD_ID") or self.environ.get(
            "CODEX_SESSION_ID"
        )
        session_capability = self.environ.get("AGENT_WORKFORCE_SESSION_CAPABILITY")
        if not session_id or not session_capability:
            return _error(
                "SESSION_CAPABILITY_REQUIRED",
                "An active Workforce session and capability are required",
            )
        normalized_body["_workforce_authorization"] = {
            "session_id": session_id,
            "session_capability": session_capability,
        }
        normalized_body["_graphify_runtime_python"] = str(runtime["_python"])

        try:
            worker = Path(__file__).with_name("graphify_worker.py").resolve()
            with tempfile.TemporaryDirectory(
                prefix="agent-workforce-graphify-worker-"
            ) as pycache:
                command = [
                    sys.executable,
                    "-I",
                    "-S",
                    "-X",
                    f"pycache_prefix={pycache}",
                    str(worker),
                    "--project-root",
                    str(self.project_root),
                    "--action",
                    action,
                ]
                completed = _run_bounded_text(
                    self.runner,
                    command,
                    max_output_bytes=_MAX_OUTPUT_BYTES,
                    input=json.dumps(normalized_body, ensure_ascii=False),
                    cwd=str(self.project_root),
                    env=graphify_child_environment(self.environ),
                    timeout=900 if write else 60,
                    check=False,
                )
        except (OSError, subprocess.SubprocessError, ValueError) as exc:
            return _error(
                "GRAPHIFY_WORKER_FAILED",
                "The local Graphify worker could not be executed",
                retryable=True,
                details={"cause": type(exc).__name__},
            )
        if (
            completed.returncode != 0
            or len(completed.stdout.encode("utf-8", errors="replace")) > _MAX_OUTPUT_BYTES
        ):
            return _error(
                "GRAPHIFY_WORKER_FAILED",
                "The local Graphify worker failed without publishing a new map",
                retryable=True,
                details={"exit_code": completed.returncode},
            )
        try:
            response = json.loads(completed.stdout)
        except (TypeError, json.JSONDecodeError):
            return _error(
                "GRAPHIFY_WORKER_PROTOCOL_ERROR",
                "The local Graphify worker returned an invalid response",
                retryable=True,
            )
        if not isinstance(response, dict) or type(response.get("ok")) is not bool:
            return _error(
                "GRAPHIFY_WORKER_PROTOCOL_ERROR",
                "The local Graphify worker returned an invalid response",
                retryable=True,
            )
        return response


__all__ = [
    "GraphifyAdapter",
    "PINNED_GRAPHIFY_LOCK_SHA256",
    "PINNED_GRAPHIFY_SKILL_SHA256",
    "PINNED_GRAPHIFY_VERSION",
    "PINNED_GRAPHIFY_WHEEL_SHA256",
    "graphify_child_environment",
    "inspect_graphify_runtime",
    "public_graphify_runtime_status",
]
