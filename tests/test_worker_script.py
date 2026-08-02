from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import workforce_worker


class WorkerScriptTests(unittest.TestCase):
    def test_worker_continues_immediately_after_batch_cap_until_idle(self):
        results = [
            {"status": "IDLE", "processed": 100, "failed": 0, "remaining": 1, "errors": []},
            {"status": "IDLE", "processed": 1, "failed": 0, "remaining": 0, "errors": []},
        ]
        coordinators = []

        class FakeCoordinator:
            def __init__(self, project):
                coordinators.append(project)

            def run_until_idle(self, *, max_actions):
                return results.pop(0)

        with tempfile.TemporaryDirectory() as project, mock.patch.object(
            workforce_worker, "Coordinator", FakeCoordinator
        ), mock.patch.object(workforce_worker.time, "sleep") as sleep, mock.patch.object(
            workforce_worker, "_spawn_continuation"
        ) as spawn, mock.patch(
            "sys.argv",
            [
                "workforce_worker.py",
                "--project",
                project,
                "--max-actions",
                "100",
                "--retry-rounds",
                "2",
            ],
        ), mock.patch("sys.stdout", new_callable=io.StringIO):
            exit_code = workforce_worker.main()

        self.assertEqual(exit_code, 0)
        self.assertEqual(len(coordinators), 2)
        sleep.assert_not_called()
        spawn.assert_not_called()

    def test_worker_schedules_a_fresh_short_lived_process_after_retry_budget(self):
        class FakeCoordinator:
            def __init__(self, project):
                self.project = project

            def run_until_idle(self, *, max_actions):
                return {
                    "status": "DEGRADED",
                    "processed": 0,
                    "failed": 1,
                    "remaining": 1,
                    "errors": [{"code": "TEMPORARY", "retryable": True}],
                }

        with tempfile.TemporaryDirectory() as project, mock.patch.object(
            workforce_worker, "Coordinator", FakeCoordinator
        ), mock.patch.object(workforce_worker.time, "sleep"), mock.patch.object(
            workforce_worker, "_spawn_continuation", return_value=True
        ) as spawn, mock.patch(
            "sys.argv",
            [
                "workforce_worker.py",
                "--project",
                project,
                "--retry-rounds",
                "1",
            ],
        ), mock.patch("sys.stdout", new_callable=io.StringIO):
            exit_code = workforce_worker.main()

        self.assertEqual(exit_code, 3)
        spawn.assert_called_once_with(
            project=str(Path(project).resolve()),
            max_actions=100,
            retry_rounds=1,
            delay_seconds=5,
        )


if __name__ == "__main__":
    unittest.main()
