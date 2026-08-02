import json
import tempfile
import unittest
from pathlib import Path

from agent_workforce.service import Workforce, WorkforceError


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

    def test_initialize_creates_database_marker_and_empty_views(self):
        state = self.project / ".agent-workforce"

        self.assertTrue((state / "project.json").is_file())
        self.assertTrue((state / "workforce.sqlite3").is_file())
        self.assertIn("Employee Registry", (state / "views" / "employee-registry.md").read_text(encoding="utf-8"))
        self.assertIn("Task Table", (state / "views" / "task-table.md").read_text(encoding="utf-8"))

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


if __name__ == "__main__":
    unittest.main()
