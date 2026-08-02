import tempfile
import unittest
from pathlib import Path

from agent_workforce.service import Workforce, WorkforceError


class CoordinatorAndTemporaryEmployeeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="auto")
        self.role = self.workforce.register_role(
            alias="builder",
            display_name="Builder",
            handbook={"duties": ["Build and verify"]},
            session_id="thread-builder",
        )

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def test_coordinator_lease_allows_only_one_live_owner_and_fences_stale_tokens(self):
        first = self.workforce.acquire_coordinator_lease(
            lease_name="project-worker", owner_id="worker-a", lease_seconds=60
        )
        self.assertIsNotNone(first)
        self.assertIsNone(
            self.workforce.acquire_coordinator_lease(
                lease_name="project-worker", owner_id="worker-b", lease_seconds=60
            )
        )

        with self.assertRaises(WorkforceError) as stale:
            self.workforce.renew_coordinator_lease(
                lease_name="project-worker", lease_token="lease_wrong", lease_seconds=60
            )
        self.assertEqual(stale.exception.code, "STALE_LEASE")

        renewed = self.workforce.renew_coordinator_lease(
            lease_name="project-worker",
            lease_token=first["lease_token"],
            lease_seconds=60,
        )
        self.assertEqual(renewed["lease_epoch"], first["lease_epoch"])
        self.workforce.release_coordinator_lease(
            lease_name="project-worker", lease_token=first["lease_token"]
        )
        self.assertIsNotNone(
            self.workforce.acquire_coordinator_lease(
                lease_name="project-worker", owner_id="worker-b", lease_seconds=60
            )
        )

    def test_failed_outbox_action_is_requeued_under_the_same_id(self):
        self.workforce.register_role(
            alias="reviewer",
            display_name="Reviewer",
            handbook={"duties": ["Review"]},
            session_id="thread-reviewer",
        )
        sent = self.workforce.send_message(
            session_id="thread-builder",
            recipient="reviewer",
            body="Review the result",
            idempotency_key="review-result",
        )
        leased = self.workforce.lease_outbox(
            worker_id="worker-a", limit=1, action_types=["WAKE_MESSAGE"]
        )[0]
        failed = self.workforce.fail_outbox(
            leased["action_id"],
            lease_token=leased["lease_token"],
            error={"code": "THREAD_BUSY"},
            retry_delay_seconds=0,
        )
        self.assertEqual(failed["status"], "PENDING")
        next_lease = self.workforce.lease_outbox(
            worker_id="worker-b", limit=1, action_types=["WAKE_MESSAGE"]
        )[0]
        self.assertEqual(next_lease["action_id"], leased["action_id"])
        self.assertEqual(next_lease["aggregate_id"], sent["message_id"])

    def test_temporary_subagent_is_registered_but_never_becomes_role_holder(self):
        task = self.workforce.create_task(
            session_id="thread-builder",
            objective="Delegate a bounded review",
            acceptance_criteria=["Review result recorded"],
        )
        temporary = self.workforce.register_temporary_employee(
            parent_session_id="thread-builder",
            subagent_id="review-helper",
            task_id=task["task_id"],
        )

        self.assertEqual(temporary["kind"], "TEMP_SUBAGENT")
        self.assertEqual(
            self.workforce.role_status(self.role["role_id"])["active_employee_id"],
            self.role["employee_id"],
        )
        ignored = self.workforce.record_compaction(
            session_id=temporary["session_id"],
            provisional_key="subagent-compact-1",
            trigger="auto",
        )
        self.assertFalse(ignored["counted"])
        self.assertEqual(ignored["reason"], "TEMP_SUBAGENT")
        retired = self.workforce.retire_temporary_employee(subagent_id="review-helper")
        self.assertEqual(retired["status"], "RETIRED")
        self.assertEqual(self.workforce.check_invariants(), [])


if __name__ == "__main__":
    unittest.main()
