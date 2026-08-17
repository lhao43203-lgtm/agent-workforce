import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_workforce.service import Workforce, WorkforceError, atomic_write_text


class WorkforceCoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def register_role(self, alias="builder", session_id="thread-builder"):
        return self.workforce.register_role(
            alias=alias,
            display_name=alias.title(),
            handbook={
                "duties": ["Deliver assigned work"],
                "boundaries": ["Do not invent requirements"],
                "quality_bar": ["Verify acceptance criteria"],
            },
            session_id=session_id,
        )

    def test_atomic_write_retries_a_transient_windows_permission_error(self):
        target = self.project / "transient-view.md"
        real_replace = os.replace
        attempts = 0

        def transient_replace(source, destination):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise PermissionError("transient Windows sharing violation")
            return real_replace(source, destination)

        with mock.patch(
            "agent_workforce.service.os.replace", side_effect=transient_replace
        ), mock.patch("agent_workforce.service.time.sleep") as sleep:
            atomic_write_text(target, "durable\n")

        self.assertEqual(target.read_text(encoding="utf-8"), "durable\n")
        self.assertEqual(attempts, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_initialize_creates_database_marker_and_empty_views(self):
        state = self.project / ".agent-workforce"

        self.assertTrue((state / "project.json").is_file())
        self.assertTrue((state / "workforce.sqlite3").is_file())
        marker = json.loads((state / "project.json").read_text(encoding="utf-8"))
        self.assertEqual(marker["schema_version"], 9)
        migration = self.workforce.database.connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 9"
        ).fetchone()
        command_results = self.workforce.database.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'command_results'"
        ).fetchone()
        self.assertIsNotNone(migration)
        self.assertIsNotNone(command_results)
        task_baselines = self.workforce.database.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'rotation_task_baselines'"
        ).fetchone()
        self.assertIsNotNone(task_baselines)
        self.assertIn("Employee Registry", (state / "views" / "employee-registry.md").read_text(encoding="utf-8"))
        self.assertIn("Task Table", (state / "views" / "task-table.md").read_text(encoding="utf-8"))

    def test_open_upgrades_an_existing_v3_project_to_v9_before_commands(self):
        state = self.project / ".agent-workforce"
        self.register_role()
        connection = self.workforce.database.connection
        connection.execute("DROP TABLE command_results")
        connection.execute("ALTER TABLE employee_sessions DROP COLUMN compaction_baseline_json")
        connection.execute("DELETE FROM schema_migrations WHERE version = 9")
        connection.execute(
            "DELETE FROM project_settings WHERE key = 'managed_paths_version'"
        )
        connection.execute(
            "UPDATE handbook_versions SET file_path = 'C:\\legacy\\handbook.json'"
        )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (3, 'v3')"
        )
        marker = json.loads((state / "project.json").read_text(encoding="utf-8"))
        marker["schema_version"] = 3
        (state / "project.json").write_text(
            json.dumps(marker, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self.workforce.close()

        self.workforce = Workforce(self.project)
        doctor = self.workforce.doctor()
        task = self.workforce.create_task(
            session_id="thread-builder",
            objective="Use the automatically migrated schema",
            acceptance_criteria=["Doctor and task commands both succeed"],
            command_id="first-v7-command",
        )

        self.assertEqual(doctor["database_status"], "PASS")
        self.assertEqual(task["objective"], "Use the automatically migrated schema")
        migrated_marker = json.loads(
            (state / "project.json").read_text(encoding="utf-8")
        )
        self.assertEqual(migrated_marker["schema_version"], 9)
        versions = {
            row[0]
            for row in self.workforce.database.connection.execute(
                "SELECT version FROM schema_migrations"
            )
        }
        self.assertEqual(versions, {3, 9})
        command_results = self.workforce.database.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'command_results'"
        ).fetchone()
        self.assertIsNotNone(command_results)
        session_columns = {
            row[1]
            for row in self.workforce.database.connection.execute(
                "PRAGMA table_info(employee_sessions)"
            )
        }
        self.assertIn("compaction_baseline_json", session_columns)
        stored_path = self.workforce.database.connection.execute(
            "SELECT file_path FROM handbook_versions"
        ).fetchone()[0]
        self.assertRegex(stored_path, r"^handbooks/role_[0-9a-f]{32}/v1\.json$")

    def test_managed_path_migration_retries_when_schema_upgrade_was_already_marked(self):
        self.register_role()
        connection = self.workforce.database.connection
        connection.execute(
            "UPDATE handbook_versions SET file_path = 'D:\\old-device\\handbook.json'"
        )
        connection.execute(
            "DELETE FROM project_settings WHERE key = 'managed_paths_version'"
        )
        self.workforce.close()

        with mock.patch.object(
            Workforce,
            "_migrate_managed_paths",
            side_effect=RuntimeError("injected data migration crash"),
        ):
            with self.assertRaisesRegex(RuntimeError, "data migration crash"):
                Workforce(self.project)

        self.workforce = Workforce(self.project)
        stored_path = self.workforce.database.connection.execute(
            "SELECT file_path FROM handbook_versions"
        ).fetchone()[0]
        migration_marker = self.workforce.database.connection.execute(
            "SELECT value_json FROM project_settings WHERE key = 'managed_paths_version'"
        ).fetchone()[0]
        self.assertRegex(stored_path, r"^handbooks/role_[0-9a-f]{32}/v1\.json$")
        self.assertEqual(json.loads(migration_marker), 7)

    def test_open_rejects_a_database_from_a_future_schema_version(self):
        connection = self.workforce.database.connection
        connection.execute(
            "INSERT INTO schema_migrations(version, applied_at) VALUES (10, 'future')"
        )
        self.workforce.close()

        with self.assertRaises(WorkforceError) as raised:
            Workforce(self.project)

        self.assertEqual(raised.exception.code, "SCHEMA_VERSION_UNSUPPORTED")
        self.assertEqual(
            raised.exception.details,
            {"database_version": 10, "supported_version": 9},
        )

    def test_register_role_keeps_role_id_separate_from_employee_id(self):
        role = self.register_role()

        self.assertRegex(role["role_id"], r"^role_[0-9a-f]{32}$")
        self.assertRegex(role["employee_id"], r"^emp_[0-9a-f]{32}$")
        self.assertNotEqual(role["role_id"], role["employee_id"])
        self.assertEqual(role["generation_no"], 1)
        self.assertEqual(role["routing_epoch"], 1)
        self.assertEqual(role["status"], "ACTIVE")

        registry = (self.project / ".agent-workforce" / "views" / "employee-registry.md").read_text(encoding="utf-8")
        self.assertIn(role["role_id"], registry)
        self.assertIn(role["employee_id"], registry)

    def test_task_is_one_versioned_row_with_append_only_events(self):
        role = self.register_role()
        task = self.workforce.create_task(
            session_id="thread-builder",
            objective="Implement the worker",
            acceptance_criteria=["Tests pass"],
        )

        updated = self.workforce.update_task(
            session_id="thread-builder",
            task_id=task["task_id"],
            expected_version=1,
            status="IN_PROGRESS",
            checkpoint="Schema complete",
        )

        self.assertEqual(task["owner_role_id"], role["role_id"])
        self.assertEqual(updated["version"], 2)
        self.assertEqual(updated["status"], "IN_PROGRESS")
        self.assertEqual(updated["checkpoint"], "Schema complete")
        self.assertEqual(self.workforce.count_task_rows(task["task_id"]), 1)
        self.assertEqual(self.workforce.count_task_events(task["task_id"]), 2)

        with self.assertRaises(WorkforceError) as raised:
            self.workforce.update_task(
                session_id="thread-builder",
                task_id=task["task_id"],
                expected_version=1,
                status="DONE",
            )
        self.assertEqual(raised.exception.code, "VERSION_CONFLICT")

    def test_task_listing_can_page_past_the_default_limit_without_skipping(self):
        self.register_role()
        created = [
            self.workforce.create_task(
                session_id="thread-builder",
                objective=f"Paged task {number}",
                acceptance_criteria=["Appears exactly once"],
            )
            for number in range(3)
        ]

        first_page = self.workforce.list_tasks(owner="builder", limit=2)
        second_page = self.workforce.list_tasks(
            owner="builder", limit=2, after_task_id=first_page[-1]["task_id"]
        )

        self.assertEqual(
            [task["task_id"] for task in first_page + second_page],
            [task["task_id"] for task in created],
        )

    def test_task_create_command_is_persistently_idempotent(self):
        role = self.register_role()

        created = self.workforce.create_task(
            session_id="thread-builder",
            objective="Create this task exactly once",
            acceptance_criteria=["One row", "One event"],
            command_id="create-task-once",
        )
        replayed = self.workforce.create_task(
            session_id="thread-builder",
            objective="Create this task exactly once",
            acceptance_criteria=["One row", "One event"],
            command_id="create-task-once",
        )

        self.assertEqual(replayed, created)
        self.assertEqual(self.workforce.count_task_rows(created["task_id"]), 1)
        self.assertEqual(self.workforce.count_task_events(created["task_id"]), 1)
        task_count = self.workforce.database.connection.execute(
            "SELECT COUNT(*) FROM tasks WHERE owner_role_id = ?", (role["role_id"],)
        ).fetchone()[0]
        work_revision = self.workforce.database.connection.execute(
            "SELECT work_revision FROM roles WHERE role_id = ?", (role["role_id"],)
        ).fetchone()[0]
        self.assertEqual(task_count, 1)
        self.assertEqual(work_revision, 1)

        with self.assertRaises(WorkforceError) as changed_payload:
            self.workforce.create_task(
                session_id="thread-builder",
                objective="A different task",
                acceptance_criteria=["Must conflict"],
                command_id="create-task-once",
            )
        self.assertEqual(changed_payload.exception.code, "IDEMPOTENCY_CONFLICT")

        with self.assertRaises(WorkforceError) as changed_command_type:
            self.workforce.update_task(
                session_id="thread-builder",
                task_id=created["task_id"],
                expected_version=1,
                status="DONE",
                command_id="create-task-once",
            )
        self.assertEqual(changed_command_type.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.workforce.count_task_events(created["task_id"]), 1)

        self.workforce.force_replace_for_test(
            role["role_id"], successor_session_id="thread-replacement"
        )
        with self.assertRaises(WorkforceError) as stale_replay:
            self.workforce.create_task(
                session_id="thread-builder",
                objective="Create this task exactly once",
                acceptance_criteria=["One row", "One event"],
                command_id="create-task-once",
            )
        self.assertEqual(stale_replay.exception.code, "STALE_EMPLOYEE")

    def test_task_update_command_replays_before_version_check_but_after_fencing(self):
        role = self.register_role()
        task = self.workforce.create_task(
            session_id="thread-builder",
            objective="Update this task exactly once",
            acceptance_criteria=["One update event"],
        )

        updated = self.workforce.update_task(
            session_id="thread-builder",
            task_id=task["task_id"],
            expected_version=1,
            status="IN_PROGRESS",
            checkpoint="Durable checkpoint",
            command_id="update-task-once",
        )
        replayed = self.workforce.update_task(
            session_id="thread-builder",
            task_id=task["task_id"],
            expected_version=1,
            status="IN_PROGRESS",
            checkpoint="Durable checkpoint",
            command_id="update-task-once",
        )

        self.assertEqual(replayed, updated)
        self.assertEqual(updated["version"], 2)
        self.assertEqual(self.workforce.count_task_rows(task["task_id"]), 1)
        self.assertEqual(self.workforce.count_task_events(task["task_id"]), 2)
        work_revision = self.workforce.database.connection.execute(
            "SELECT work_revision FROM roles WHERE role_id = ?", (role["role_id"],)
        ).fetchone()[0]
        self.assertEqual(work_revision, 2)

        with self.assertRaises(WorkforceError) as changed_payload:
            self.workforce.update_task(
                session_id="thread-builder",
                task_id=task["task_id"],
                expected_version=1,
                status="DONE",
                checkpoint="Different payload",
                command_id="update-task-once",
            )
        self.assertEqual(changed_payload.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(self.workforce.count_task_events(task["task_id"]), 2)

        self.workforce.force_replace_for_test(
            role["role_id"], successor_session_id="thread-replacement"
        )
        with self.assertRaises(WorkforceError) as stale_replay:
            self.workforce.update_task(
                session_id="thread-builder",
                task_id=task["task_id"],
                expected_version=1,
                status="IN_PROGRESS",
                checkpoint="Durable checkpoint",
                command_id="update-task-once",
            )
        self.assertEqual(stale_replay.exception.code, "STALE_EMPLOYEE")

    def test_task_command_id_is_bounded(self):
        self.register_role()

        for command_id in ("   ", "x" * 257):
            with self.subTest(command_id_length=len(command_id)):
                with self.assertRaises(WorkforceError) as raised:
                    self.workforce.create_task(
                        session_id="thread-builder",
                        objective="Must not be created",
                        acceptance_criteria=["Invalid command rejected"],
                        command_id=command_id,
                    )
                self.assertEqual(raised.exception.code, "INVALID_COMMAND_ID")

        task_count = self.workforce.database.connection.execute(
            "SELECT COUNT(*) FROM tasks"
        ).fetchone()[0]
        self.assertEqual(task_count, 0)

    def test_messages_are_addressed_to_role_and_idempotent(self):
        sender = self.register_role("builder", "thread-builder")
        recipient = self.register_role("reviewer", "thread-reviewer")

        message = self.workforce.send_message(
            session_id="thread-builder",
            recipient="reviewer",
            body="Please review task task-1",
            idempotency_key="review-task-1",
        )
        duplicate = self.workforce.send_message(
            session_id="thread-builder",
            recipient=recipient["role_id"],
            body="Please review task task-1",
            idempotency_key="review-task-1",
        )

        self.assertEqual(message["message_id"], duplicate["message_id"])
        self.assertEqual(message["sender_role_id"], sender["role_id"])
        self.assertEqual(message["recipient_role_id"], recipient["role_id"])
        self.assertEqual(message["status"], "QUEUED")
        self.assertEqual(self.workforce.count_outbox("WAKE_MESSAGE"), 1)

        with self.assertRaises(WorkforceError) as raised:
            self.workforce.send_message(
                session_id="thread-builder",
                recipient="reviewer",
                body="Different payload",
                idempotency_key="review-task-1",
            )
        self.assertEqual(raised.exception.code, "IDEMPOTENCY_CONFLICT")

    def test_retired_employee_cannot_mutate_with_a_stale_epoch(self):
        role = self.register_role()
        task = self.workforce.create_task(
            session_id="thread-builder",
            objective="Guard stale writes",
            acceptance_criteria=["Old holder is rejected"],
        )
        self.workforce.force_replace_for_test(role["role_id"], successor_session_id="thread-new")

        with self.assertRaises(WorkforceError) as raised:
            self.workforce.update_task(
                session_id="thread-builder",
                task_id=task["task_id"],
                expected_version=1,
                status="DONE",
            )
        self.assertEqual(raised.exception.code, "STALE_EMPLOYEE")

        replacement = self.workforce.role_status(role["role_id"])
        self.assertEqual(replacement["role_id"], role["role_id"])
        self.assertNotEqual(replacement["active_employee_id"], role["employee_id"])
        self.assertEqual(replacement["routing_epoch"], 2)

    def test_doctor_detects_device_rotation_without_a_transfer(self):
        role = self.register_role()
        trigger = None
        for number in range(1, 32):
            trigger = self.workforce.record_compaction(
                session_id="thread-builder",
                source_item_id=f"invalid-device-cause-{number}",
                trigger="auto",
            )
        self.workforce.database.connection.execute(
            "UPDATE rotations SET cause = 'DEVICE_MOVE', transfer_id = NULL WHERE rotation_id = ?",
            (trigger["rotation_id"],),
        )

        violations = self.workforce.check_invariants()

        self.assertIn(
            {
                "code": "ROTATION_CAUSE",
                "rotation_id": trigger["rotation_id"],
                "cause": "DEVICE_MOVE",
                "transfer_id": None,
            },
            violations,
        )
        self.assertEqual(
            self.workforce.database.connection.execute(
                "SELECT role_id FROM rotations WHERE rotation_id = ?",
                (trigger["rotation_id"],),
            ).fetchone()[0],
            role["role_id"],
        )


if __name__ == "__main__":
    unittest.main()
