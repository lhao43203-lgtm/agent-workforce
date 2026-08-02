import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_workforce.platform_doctor import run_platform_doctor


class _DoctorClient:
    def __init__(self, _path):
        self.closed = False

    def start(self):
        return {"serverInfo": {"name": "fake"}}

    def request(self, method, params=None):
        if method == "account/read":
            return {"requiresOpenaiAuth": True, "account": {"type": "chatgpt"}}
        if method == "config/read":
            return {"config": {"model": "test"}, "origins": {}}
        if method == "configRequirements/read":
            return {"requirements": {}}
        raise AssertionError(method)

    def close(self):
        self.closed = True


class PlatformDoctorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.executable = Path(self.temp_dir.name) / "codex.exe"
        self.executable.touch()

    def tearDown(self):
        self.temp_dir.cleanup()

    @staticmethod
    def _payload(overrides=None):
        checks = {
            name: {"id": name, "status": "ok", "summary": "ok"}
            for name in (
                "auth.credentials",
                "config.load",
                "state.paths",
                "network.provider_reachability",
            )
        }
        checks.update(overrides or {})
        return {"overallStatus": "fail", "codexVersion": "test", "checks": checks}

    def test_selective_hard_checks_pass_even_when_unrelated_overall_status_fails(self):
        def runner(command, **_kwargs):
            return subprocess.CompletedProcess(
                command,
                1,
                stdout=json.dumps(self._payload()),
                stderr="terminal check failed",
            )

        result = run_platform_doctor(
            discover=lambda: self.executable,
            client_factory=_DoctorClient,
            runner=runner,
        )

        self.assertEqual(result["automatic_mode"], "READY")
        self.assertTrue(result["app_server"]["initialized"])
        self.assertEqual(result["failures"], [])
        self.assertNotIn("account", json.dumps(result))

    def test_one_failed_hard_check_degrades_automatic_mode(self):
        def runner(command, **_kwargs):
            payload = self._payload(
                {
                    "auth.credentials": {
                        "id": "auth.credentials",
                        "status": "fail",
                        "summary": "auth missing",
                    }
                }
            )
            return subprocess.CompletedProcess(command, 1, stdout=json.dumps(payload), stderr="")

        result = run_platform_doctor(
            discover=lambda: self.executable,
            client_factory=_DoctorClient,
            runner=runner,
        )

        self.assertEqual(result["automatic_mode"], "DEGRADED")
        self.assertIn("auth.credentials", result["failures"])


if __name__ == "__main__":
    unittest.main()
