from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path, PurePosixPath

from agent_workforce.cli import main
from agent_workforce.service import Workforce, WorkforceError


SOURCE_DEVICE = "device-source-001"
TARGET_DEVICE = "device-target-002"


class WorkforceDevicePortabilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source_project = self.root / "source-project"
        self.target_project = self.root / "新设备 项目 副本"
        self.source_project.mkdir()
        self.workforces: list[Workforce] = []

    def tearDown(self) -> None:
        for workforce in reversed(self.workforces):
            workforce.close()
        self.temp_dir.cleanup()

    def open_workforce(self, project: Path, device_id: str) -> Workforce:
        workforce = Workforce(project, device_id=device_id)
        self.workforces.append(workforce)
        return workforce

    def initialize_two_role_source(self) -> tuple[Workforce, dict, dict, dict, dict]:
        source = self.open_workforce(self.source_project, SOURCE_DEVICE)
        source.initialize(mode="auto")
        source.set_auto_gate("READY", {"source": "device-portability-test"})
        builder = source.register_role(
            alias="builder",
            display_name="Builder",
            handbook={"duties": ["Build the requested artifact"]},
            session_id="thread-builder-old",
        )
        reviewer = source.register_role(
            alias="reviewer",
            display_name="Reviewer",
            handbook={"duties": ["Review the requested artifact"]},
            session_id="thread-reviewer-old",
        )
        build_task = source.create_task(
            session_id="thread-builder-old",
            objective="Keep this build task across devices",
            acceptance_criteria=["The canonical task ID is unchanged"],
            status="IN_PROGRESS",
        )
        review_task = source.create_task(
            session_id="thread-reviewer-old",
            objective="Keep this review task across devices",
            acceptance_criteria=["The new reviewer owns the task"],
            status="READY",
        )
        source.send_message(
            session_id="thread-builder-old",
            recipient=reviewer["role_id"],
            body="Review the portable task after claiming the new device.",
            idempotency_key="portable-review-message",
            task_id=build_task["task_id"],
        )
        return source, builder, reviewer, build_task, review_task

    def assert_workforce_error(self, code: str, action) -> WorkforceError:
        with self.assertRaises(WorkforceError) as raised:
            action()
        self.assertEqual(raised.exception.code, code)
        return raised.exception

    @staticmethod
    def database_dump(workforce: Workforce) -> str:
        return "\n".join(workforce.database.connection.iterdump())

    def copy_prepared_project(self, source: Workforce) -> Workforce:
        source.close()
        self.workforces.remove(source)
        shutil.copytree(self.source_project, self.target_project)
        return self.open_workforce(self.target_project, TARGET_DEVICE)

    def test_offline_copy_to_unicode_path_claims_each_role_without_losing_identity_or_work(self):
        source, builder, reviewer, build_task, review_task = self.initialize_two_role_source()
        original = {
            builder["role_id"]: builder,
            reviewer["role_id"]: reviewer,
        }
        prepared = source.device_prepare(session_id="thread-builder-old")

        self.assertTrue(prepared["copy_ready"])
        self.assertEqual(
            {entry["role_id"] for entry in prepared["roles"]}, set(original)
        )
        manifest_relative = PurePosixPath(prepared["manifest_path"])
        self.assertFalse(manifest_relative.is_absolute())
        self.assertTrue(
            (source.state_root / Path(*manifest_relative.parts)).is_file()
        )

        self.assert_workforce_error(
            "PROJECT_MOVED",
            lambda: source.update_task(
                session_id="thread-builder-old",
                task_id=build_task["task_id"],
                expected_version=build_task["version"],
                checkpoint="A source device must not mutate exported work.",
            ),
        )
        self.assert_workforce_error(
            "PROJECT_MOVED",
            lambda: source.send_message(
                session_id="thread-builder-old",
                recipient=reviewer["role_id"],
                body="This message must be fenced after export.",
                idempotency_key="post-export-message",
            ),
        )

        target = self.copy_prepared_project(source)
        first_claim = target.device_claim(
            session_id="thread-builder-new",
            transfer_id=prepared["transfer_id"],
            transfer_token=prepared["transfer_token"],
            manifest_hash=prepared["manifest_hash"],
            role=builder["role_id"],
        )

        self.assertEqual(first_claim["role_id"], builder["role_id"])
        self.assertNotEqual(first_claim["employee_id"], builder["employee_id"])
        self.assertEqual(first_claim["routing_epoch"], builder["routing_epoch"] + 1)
        self.assertEqual(first_claim["project_state"], "IMPORTING")
        self.assertEqual(target.doctor()["auto_gate"], "UNVERIFIED")

        second_claim = target.device_claim(
            session_id="thread-reviewer-new",
            transfer_id=prepared["transfer_id"],
            transfer_token=prepared["transfer_token"],
            manifest_hash=prepared["manifest_hash"],
            role="reviewer",
        )

        self.assertEqual(second_claim["role_id"], reviewer["role_id"])
        self.assertNotEqual(second_claim["employee_id"], reviewer["employee_id"])
        self.assertEqual(second_claim["routing_epoch"], reviewer["routing_epoch"] + 1)
        self.assertEqual(second_claim["project_state"], "ACTIVE")
        ownership = target.project_ownership_status()
        self.assertEqual(ownership["state"], "ACTIVE")
        self.assertEqual(ownership["device_id"], TARGET_DEVICE)
        self.assertTrue(ownership["device_matches"])
        self.assertEqual(target.doctor()["auto_gate"], "UNVERIFIED")

        claimed_employees = {
            first_claim["role_id"]: first_claim["employee_id"],
            second_claim["role_id"]: second_claim["employee_id"],
        }
        for role_id, old_role in original.items():
            current = target.role_status(role_id)
            self.assertEqual(current["role_id"], role_id)
            self.assertEqual(
                current["active_employee_id"], claimed_employees[role_id]
            )
            self.assertNotEqual(
                current["active_employee_id"], old_role["employee_id"]
            )
            self.assertEqual(current["routing_epoch"], old_role["routing_epoch"] + 1)

        migrated_tasks = {
            task["task_id"]: task
            for task in target.list_tasks(limit=100)
        }
        self.assertEqual(
            {build_task["task_id"], review_task["task_id"]}, set(migrated_tasks)
        )
        self.assertEqual(
            migrated_tasks[build_task["task_id"]]["current_employee_id"],
            first_claim["employee_id"],
        )
        self.assertEqual(
            migrated_tasks[review_task["task_id"]]["current_employee_id"],
            second_claim["employee_id"],
        )
        self.assertEqual(
            target.database.connection.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
            1,
        )

        managed_columns = (
            ("handbook_versions", "file_path"),
            ("handoffs", "json_path"),
            ("handoffs", "markdown_path"),
            ("archives", "json_path"),
            ("archives", "markdown_path"),
        )
        observed_paths: list[str] = []
        for table, column in managed_columns:
            observed_paths.extend(
                row[0]
                for row in target.database.connection.execute(
                    f"SELECT {column} FROM {table}"
                ).fetchall()
            )
        self.assertTrue(observed_paths)
        for raw_path in observed_paths:
            relative = PurePosixPath(raw_path)
            self.assertFalse(relative.is_absolute(), raw_path)
            self.assertNotIn("\\", raw_path)
            self.assertNotIn(":", raw_path)
            self.assertNotIn("..", relative.parts)
            self.assertTrue(
                (target.state_root / Path(*relative.parts)).is_file(), raw_path
            )

    def test_tampered_transfer_manifest_has_zero_database_side_effects(self):
        source, builder, _, _, _ = self.initialize_two_role_source()
        prepared = source.device_prepare(session_id="thread-builder-old")
        target = self.copy_prepared_project(source)
        manifest_path = target.state_root / Path(
            *PurePosixPath(prepared["manifest_path"]).parts
        )
        manifest_path.write_text(
            manifest_path.read_text(encoding="utf-8") + " ", encoding="utf-8"
        )
        before = self.database_dump(target)

        self.assert_workforce_error(
            "MANIFEST_HASH_MISMATCH",
            lambda: target.device_claim(
                session_id="thread-tampered-target",
                transfer_id=prepared["transfer_id"],
                transfer_token=prepared["transfer_token"],
                manifest_hash=prepared["manifest_hash"],
                role=builder["role_id"],
            ),
        )

        self.assertEqual(self.database_dump(target), before)
        self.assertIsNone(
            target.database.connection.execute(
                "SELECT 1 FROM employee_sessions WHERE session_id = ?",
                ("thread-tampered-target",),
            ).fetchone()
        )

    def test_same_device_cannot_claim_its_own_export_and_failure_is_side_effect_free(self):
        source, builder, _, _, _ = self.initialize_two_role_source()
        prepared = source.device_prepare(session_id="thread-builder-old")
        self.assert_workforce_error(
            "SAME_DEVICE_TRANSFER",
            lambda: source.device_claim(
                session_id="thread-illegal-same-device",
                transfer_id=prepared["transfer_id"],
                transfer_token=prepared["transfer_token"],
                manifest_hash=prepared["manifest_hash"],
                role=builder["role_id"],
            ),
        )

class WorkforceDevicePortabilityCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.source_project = self.root / "cli-source"
        self.target_project = self.root / "CLI 新设备 项目"
        self.source_project.mkdir()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    @staticmethod
    def run_cli(
        project: Path,
        *arguments: str,
        body: dict | None = None,
        environment: dict[str, str],
    ) -> tuple[int, dict]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        exit_code = main(
            ["--project-root", str(project), *arguments],
            stdin=io.StringIO(json.dumps({} if body is None else body)),
            stdout=stdout,
            stderr=stderr,
            environ=environment,
        )
        return exit_code, json.loads(stdout.getvalue() or stderr.getvalue())

    def test_cli_device_prepare_uses_environment_identity_and_claim_body_has_three_fields(self):
        source_environment = {"AGENT_WORKFORCE_DEVICE_ID": SOURCE_DEVICE}
        init_code, initialized = self.run_cli(
            self.source_project,
            "init",
            body={"mode": "auto"},
            environment=source_environment,
        )
        self.assertEqual(init_code, 0, initialized)
        register_environment = {
            **source_environment,
            "CODEX_THREAD_ID": "thread-cli-old",
        }
        role_code, registered = self.run_cli(
            self.source_project,
            "role",
            "register",
            body={
                "alias": "builder",
                "display_name": "Builder",
                "handbook": {"duties": ["Build portable work"]},
            },
            environment=register_environment,
        )
        self.assertEqual(role_code, 0, registered)

        prepare_code, prepared = self.run_cli(
            self.source_project,
            "device",
            "prepare",
            environment=register_environment,
        )
        self.assertEqual(prepare_code, 0, prepared)
        self.assertEqual(prepared["code"], "DEVICE_PREPARED")
        shutil.copytree(self.source_project, self.target_project)

        claim_body = {
            "transfer_id": prepared["data"]["transfer_id"],
            "transfer_token": prepared["data"]["transfer_token"],
            "manifest_hash": prepared["data"]["manifest_hash"],
        }
        claim_code, claimed = self.run_cli(
            self.target_project,
            "device",
            "claim",
            "builder",
            body=claim_body,
            environment={
                "AGENT_WORKFORCE_DEVICE_ID": TARGET_DEVICE,
                "CODEX_THREAD_ID": "thread-cli-new",
            },
        )

        self.assertEqual(claim_code, 0, claimed)
        self.assertEqual(claimed["code"], "DEVICE_CLAIMED")
        self.assertEqual(claimed["data"]["role_id"], registered["data"]["role_id"])
        self.assertNotEqual(
            claimed["data"]["employee_id"], registered["data"]["employee_id"]
        )
        self.assertEqual(claimed["data"]["project_state"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
