import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from collections import deque
from pathlib import Path
from unittest import mock

from agent_workforce.appserver import (
    AppServerClient,
    AppServerLineTooLarge,
    AppServerRemoteError,
    AppServerTimeout,
    CodexAppServerPlatform,
    discover_codex_executable,
)


class _QueueReadPipe:
    def __init__(self):
        self._condition = threading.Condition()
        self._chunks = deque()
        self._buffer = bytearray()
        self._closed = False

    def feed_json(self, value):
        self.feed((json.dumps(value, separators=(",", ":")) + "\n").encode("utf-8"))

    def feed(self, data):
        with self._condition:
            if self._closed:
                return
            self._chunks.append(bytes(data))
            self._condition.notify_all()

    def readline(self, size=-1):
        with self._condition:
            while True:
                newline = self._buffer.find(b"\n")
                if newline >= 0:
                    length = newline + 1
                    if size >= 0:
                        length = min(length, size)
                    result = bytes(self._buffer[:length])
                    del self._buffer[:length]
                    return result
                if size >= 0 and len(self._buffer) >= size:
                    result = bytes(self._buffer[:size])
                    del self._buffer[:size]
                    return result
                if self._chunks:
                    self._buffer.extend(self._chunks.popleft())
                    continue
                if self._closed:
                    result = bytes(self._buffer)
                    self._buffer.clear()
                    return result
                self._condition.wait()

    def close(self):
        with self._condition:
            self._closed = True
            self._condition.notify_all()


class _CaptureWritePipe:
    def __init__(self, on_message):
        self._on_message = on_message
        self._buffer = bytearray()
        self._condition = threading.Condition()
        self.messages = []
        self.closed = False

    def write(self, data):
        with self._condition:
            if self.closed:
                raise ValueError("closed")
            self._buffer.extend(data)
            while b"\n" in self._buffer:
                raw, _, remainder = self._buffer.partition(b"\n")
                self._buffer = bytearray(remainder)
                message = json.loads(raw.decode("utf-8"))
                self.messages.append(message)
                self._condition.notify_all()
                self._on_message(message)
            return len(data)

    def flush(self):
        return None

    def close(self):
        with self._condition:
            self.closed = True
            self._condition.notify_all()

    def wait_for(self, predicate, timeout=1):
        deadline = time.monotonic() + timeout
        with self._condition:
            while True:
                for message in self.messages:
                    if predicate(message):
                        return message
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError("timed out waiting for client message")
                self._condition.wait(remaining)


class _FakeProcess:
    def __init__(self, handler):
        self.stdout = _QueueReadPipe()
        self.stderr = _QueueReadPipe()
        self.stdin = _CaptureWritePipe(lambda message: handler(self, message))
        self.command = None
        self.options = None
        self._returncode = None

    def poll(self):
        return self._returncode

    def terminate(self):
        self._returncode = 0
        self.stdout.close()
        self.stderr.close()

    def kill(self):
        self.terminate()

    def wait(self, timeout=None):
        self._returncode = 0
        return 0


def _factory_for(handler):
    holder = {}

    def factory(command, **options):
        process = _FakeProcess(handler)
        process.command = command
        process.options = options
        holder["process"] = process
        return process

    return factory, holder


def _initialize_handler(process, message):
    if message.get("method") == "initialize":
        process.stdout.feed_json({"id": message["id"], "result": {"serverInfo": {"name": "fake"}}})


class AppServerDiscoveryTests(unittest.TestCase):
    def test_env_override_precedes_path_and_is_version_validated(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            override = root / "override.exe"
            path_copy = root / "path.exe"
            override.touch()
            path_copy.touch()
            calls = []

            def runner(command, **_kwargs):
                calls.append(command)
                return subprocess.CompletedProcess(command, 0, stdout="codex-cli 1.2.3", stderr="")

            selected = discover_codex_executable(
                environ={"AGENT_WORKFORCE_CODEX_CLI": str(override)},
                which=lambda _name: str(path_copy),
                runner=runner,
            )

            self.assertEqual(selected, override.resolve())
            self.assertEqual(calls, [[str(override.resolve()), "--version"]])

    def test_invalid_candidates_fall_through_to_newest_desktop_bundle(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            invalid = root / "invalid.exe"
            old = root / "OpenAI" / "Codex" / "bin" / "old" / "codex.exe"
            newest = root / "OpenAI" / "Codex" / "bin" / "new" / "codex.exe"
            for path in (invalid, old, newest):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            os.utime(old, (10, 10))
            os.utime(newest, (20, 20))

            def runner(command, **_kwargs):
                executable = Path(command[0])
                if executable == newest.resolve():
                    return subprocess.CompletedProcess(command, 0, stdout="codex-cli current", stderr="")
                return subprocess.CompletedProcess(command, 1, stdout="", stderr="denied")

            selected = discover_codex_executable(
                environ={
                    "CODEX_CLI_PATH": str(invalid),
                    "LOCALAPPDATA": str(root),
                },
                which=lambda _name: None,
                runner=runner,
            )

            self.assertEqual(selected, newest.resolve())


class AppServerClientTests(unittest.TestCase):
    def test_initializes_and_correlates_out_of_order_responses(self):
        waiting = {}
        waiting_lock = threading.Lock()

        def handler(process, message):
            if message.get("method") == "initialize":
                _initialize_handler(process, message)
                return
            if message.get("method") in {"alpha", "beta"}:
                with waiting_lock:
                    waiting[message["method"]] = message["id"]
                    if len(waiting) == 2:
                        process.stdout.feed_json({"id": waiting["beta"], "result": "B"})
                        process.stdout.feed_json({"id": waiting["alpha"], "result": "A"})

        factory, holder = _factory_for(handler)
        client = AppServerClient("fake-codex", process_factory=factory, request_timeout=1)
        try:
            result = {}
            client.start()
            threads = [
                threading.Thread(target=lambda: result.setdefault("alpha", client.request("alpha"))),
                threading.Thread(target=lambda: result.setdefault("beta", client.request("beta"))),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(1)

            self.assertEqual(result, {"alpha": "A", "beta": "B"})
            self.assertEqual(
                holder["process"].command,
                ["fake-codex", "app-server", "--listen", "stdio://"],
            )
            initialized = [
                message for message in holder["process"].stdin.messages if message.get("method") == "initialized"
            ]
            self.assertEqual(initialized, [{"method": "initialized", "params": {}}])
            initialize_request = next(
                message
                for message in holder["process"].stdin.messages
                if message.get("method") == "initialize"
            )
            self.assertEqual(
                initialize_request["params"]["clientInfo"]["version"], "0.5.14"
            )
        finally:
            client.close()

    def test_notification_buffer_drops_deltas_and_stays_bounded(self):
        factory, holder = _factory_for(_initialize_handler)
        client = AppServerClient("fake-codex", process_factory=factory, request_timeout=1)
        try:
            client.start()
            process = holder["process"]
            for index in range(2_000):
                process.stdout.feed_json(
                    {
                        "method": "item/agentMessage/delta",
                        "params": {"index": index, "text": "x"},
                    }
                )
            for index in range(1_100):
                process.stdout.feed_json(
                    {"method": "turn/status", "params": {"index": index}}
                )
            process.stdout.feed_json(
                {
                    "method": "turn/completed",
                    "params": {"threadId": "thread-1", "turn": {"id": "turn-1"}},
                }
            )

            notification = client.wait_turn_completed(
                turn_id="turn-1", thread_id="thread-1", timeout=1
            )

            self.assertEqual(notification.method, "turn/completed")
            self.assertLessEqual(len(client._notifications), 1_000)
            self.assertFalse(
                any(item.method.casefold().endswith("delta") for item in client._notifications)
            )
        finally:
            client.close()


class _PlatformClientStub:
    def __init__(self):
        self.requests = []
        self.turn_items = []
        self.waited = []

    def thread_start(self, **params):
        self.requests.append(("thread/start", params))
        return {"thread": {"id": "thread-new"}}

    def request(self, method, params):
        self.requests.append((method, params))
        return {}

    def turn_start(self, thread_id, input_items):
        self.turn_items.append((thread_id, input_items))
        return {"turn": {"id": "turn-new", "status": "inProgress"}}

    def wait_turn_completed(self, **params):
        self.waited.append(params)
        return type(
            "Notification",
            (),
            {"params": {"threadId": params["thread_id"], "turn": {"id": params["turn_id"], "status": "completed"}}},
        )()

    def thread_resume(self, thread_id):
        self.requests.append(("thread/resume", {"threadId": thread_id}))
        return {"thread": {"id": thread_id}}

    def thread_read(self, thread_id, include_turns=True):
        return {"thread": {"id": thread_id, "turns": []}}

    def thread_archive(self, thread_id):
        self.requests.append(("thread/archive", {"threadId": thread_id}))
        return {}

    def thread_list(self, **params):
        self.requests.append(("thread/list", params))
        if params.get("cursor") is None:
            return {"data": [{"id": "thread-other"}], "nextCursor": "page-2"}
        return {"data": [{"id": "thread-old"}], "nextCursor": None}

    def close(self):
        return None


class CodexPlatformAdapterTests(unittest.TestCase):
    def test_environment_configures_turn_completion_timeout_separately(self):
        client = mock.Mock()
        with mock.patch.object(AppServerClient, "discover", return_value=client) as discover:
            platform = CodexAppServerPlatform.from_environment(
                environ={"AGENT_WORKFORCE_TURN_COMPLETION_TIMEOUT_SECONDS": "5400"}
            )

        self.assertEqual(platform.turn_completion_timeout, 5_400)
        discover.assert_called_once_with(
            environ={"AGENT_WORKFORCE_TURN_COMPLETION_TIMEOUT_SECONDS": "5400"}
        )
        client.start.assert_called_once_with()

    def test_platform_uses_fresh_thread_skill_item_and_waits_for_completion(self):
        client = _PlatformClientStub()
        platform = CodexAppServerPlatform(client, turn_completion_timeout=7_200)

        thread_id = platform.create_thread(cwd=".", title="Successor")
        completed = platform.start_turn(
            thread_id=thread_id,
            prompt="Claim the handoff",
            skill_path="D:/plugin/skills/manage-agent-workforce/SKILL.md",
        )

        self.assertEqual(thread_id, "thread-new")
        self.assertEqual(
            client.requests[1],
            ("thread/name/set", {"threadId": "thread-new", "name": "Successor"}),
        )
        self.assertEqual(
            client.turn_items[0][1],
            [
                {"type": "text", "text": "Claim the handoff", "text_elements": []},
                {
                    "type": "skill",
                    "name": "manage-agent-workforce",
                    "path": "D:/plugin/skills/manage-agent-workforce/SKILL.md",
                },
            ],
        )
        self.assertEqual(completed["status"], "completed")
        self.assertEqual(
            client.waited,
            [{"turn_id": "turn-new", "thread_id": "thread-new", "timeout": 7_200}],
        )

    def test_thread_name_failure_does_not_hide_the_created_thread_id(self):
        class NameFailureClient(_PlatformClientStub):
            def request(self, method, params):
                self.requests.append((method, params))
                if method == "thread/name/set":
                    raise RuntimeError("name service unavailable")
                return {}

        client = NameFailureClient()
        platform = CodexAppServerPlatform(client)

        thread_id = platform.create_thread(cwd=".", title="Successor")

        self.assertEqual(thread_id, "thread-new")
        self.assertEqual(platform.warnings[0]["thread_id"], "thread-new")
        self.assertEqual(platform.warnings[0]["code"], "THREAD_NAME_FAILED")

    def test_thread_start_timeout_recovers_id_from_started_notification(self):
        class LostResponseClient(_PlatformClientStub):
            def __init__(self):
                super().__init__()
                self.start_count = 0

            def thread_start(self, **params):
                self.requests.append(("thread/start", params))
                self.start_count += 1
                if self.start_count == 1:
                    return {"thread": {"id": "thread-known"}}
                raise AppServerTimeout("thread/start", 0.01)

            def wait_for_notification(self, method, *, predicate, timeout):
                self.requests.append(("wait-for-notification", {"method": method, "timeout": timeout}))
                for thread_id in ("thread-known", "thread-recovered"):
                    notification = type(
                        "Notification",
                        (),
                        {"params": {"thread": {"id": thread_id}}},
                    )()
                    if predicate(notification):
                        return notification
                raise AssertionError("no notification matched")

        client = LostResponseClient()
        platform = CodexAppServerPlatform(client)

        self.assertEqual(platform.create_thread(cwd=".", title="Known successor"), "thread-known")
        thread_id = platform.create_thread(cwd=".", title="Recovered successor")

        self.assertEqual(thread_id, "thread-recovered")
        self.assertEqual(client.requests[3][0], "wait-for-notification")
        self.assertEqual(client.requests[3][1]["method"], "thread/started")
        self.assertEqual(
            client.requests[4],
            ("thread/name/set", {"threadId": "thread-recovered", "name": "Recovered successor"}),
        )

    def test_platform_unwraps_read_response_and_resumes_before_wake(self):
        client = _PlatformClientStub()
        platform = CodexAppServerPlatform(client)

        platform.wake_thread(
            thread_id="thread-old",
            prompt="Receive message",
            skill_path="D:/plugin/SKILL.md",
        )
        thread = platform.read_thread(thread_id="thread-old", include_turns=True)
        platform.archive_thread(thread_id="thread-old")
        archived = platform.is_thread_archived(thread_id="thread-old")

        self.assertEqual(client.requests[0][0], "thread/resume")
        self.assertEqual(thread, {"id": "thread-old", "turns": []})
        self.assertIn(
            ("thread/archive", {"threadId": "thread-old"}), client.requests
        )
        self.assertTrue(archived)
        self.assertEqual(
            [request for request in client.requests if request[0] == "thread/list"],
            [
                (
                    "thread/list",
                    {"archived": True, "cursor": None},
                ),
                (
                    "thread/list",
                    {"archived": True, "cursor": "page-2"},
                ),
            ],
        )

    def test_notifications_wait_and_server_requests_are_rejected(self):
        factory, holder = _factory_for(_initialize_handler)
        client = AppServerClient("fake-codex", process_factory=factory, request_timeout=1)
        try:
            client.start()
            process = holder["process"]
            process.stdout.feed_json(
                {"method": "turn/completed", "params": {"threadId": "t1", "turn": {"id": "v1"}}}
            )
            notification = client.wait_turn_completed(turn_id="v1", thread_id="t1")
            self.assertEqual(notification.method, "turn/completed")

            process.stdout.feed_json(
                {"id": 77, "method": "item/commandExecution/requestApproval", "params": {"command": "x"}}
            )
            rejection = process.stdin.wait_for(lambda message: message.get("id") == 77)
            self.assertEqual(rejection["error"]["code"], -32601)
            self.assertEqual(len(client.rejected_server_requests), 1)
        finally:
            client.close()

    def test_timeout_remote_error_and_line_size_guard(self):
        def handler(process, message):
            if message.get("method") == "initialize":
                _initialize_handler(process, message)
            elif message.get("method") == "remote-error":
                process.stdout.feed_json(
                    {"id": message["id"], "error": {"code": 123, "message": "not available"}}
                )
            elif message.get("method") == "oversize":
                process.stdout.feed_json({"id": message["id"], "result": {"padding": "x" * 500}})

        factory, _holder = _factory_for(handler)
        client = AppServerClient(
            "fake-codex",
            process_factory=factory,
            request_timeout=0.1,
            max_line_bytes=256,
        )
        try:
            client.start()
            with self.assertRaises(AppServerTimeout):
                client.request("never", timeout=0.03)
            with self.assertRaises(AppServerRemoteError):
                client.request("remote-error")
            with self.assertRaises(AppServerLineTooLarge):
                client.request("oversize")
        finally:
            client.close()

    def test_thread_and_turn_wrappers_use_public_protocol_methods(self):
        def handler(process, message):
            if "id" in message:
                process.stdout.feed_json({"id": message["id"], "result": {"called": message["method"]}})

        factory, holder = _factory_for(handler)
        client = AppServerClient("fake-codex", process_factory=factory, request_timeout=1)
        try:
            client.start()
            self.assertEqual(client.thread_start(cwd=".")["called"], "thread/start")
            self.assertEqual(client.thread_resume("thread-1")["called"], "thread/resume")
            self.assertEqual(client.thread_read("thread-1")["called"], "thread/read")
            self.assertEqual(client.thread_archive("thread-1")["called"], "thread/archive")
            self.assertEqual(
                client.turn_start("thread-1", [{"type": "text", "text": "continue"}])["called"],
                "turn/start",
            )

            sent = {
                message["method"]: message
                for message in holder["process"].stdin.messages
                if "id" in message
            }
            self.assertEqual(sent["thread/resume"]["params"], {"threadId": "thread-1"})
            self.assertEqual(
                sent["thread/read"]["params"], {"threadId": "thread-1", "includeTurns": True}
            )
            self.assertEqual(sent["thread/archive"]["params"], {"threadId": "thread-1"})
            self.assertEqual(
                sent["thread/start"]["params"],
                {
                    "cwd": str(Path(".").resolve()),
                    "approvalPolicy": "never",
                    "sandbox": "workspace-write",
                },
            )
            self.assertEqual(
                sent["turn/start"]["params"],
                {
                    "threadId": "thread-1",
                    "input": [{"type": "text", "text": "continue"}],
                },
            )
        finally:
            client.close()

    def test_thread_start_defaults_to_app_server_workspace_write_enum(self):
        def handler(process, message):
            if message.get("method") == "initialize":
                _initialize_handler(process, message)
            elif message.get("method") == "thread/start":
                process.stdout.feed_json({"id": message["id"], "result": {}})

        factory, holder = _factory_for(handler)
        client = AppServerClient("fake-codex", process_factory=factory, request_timeout=1)
        try:
            client.start()
            client.thread_start(cwd=".")

            thread_start = next(
                message
                for message in holder["process"].stdin.messages
                if message.get("method") == "thread/start"
            )
            self.assertEqual(thread_start["params"]["sandbox"], "workspace-write")
        finally:
            client.close()


if __name__ == "__main__":
    unittest.main()
