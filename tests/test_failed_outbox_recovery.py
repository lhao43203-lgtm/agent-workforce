import tempfile
import unittest
from pathlib import Path

from agent_workforce.service import Workforce


class FailedOutboxRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        self.workforce.register_role(
            alias="sender",
            display_name="Sender",
            handbook={"duties": ["Send"]},
            session_id="thread-sender",
        )
        self.workforce.register_role(
            alias="recipient",
            display_name="Recipient",
            handbook={"duties": ["Receive"]},
            session_id="thread-recipient",
        )

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def _failed_wake(self, error):
        self.workforce.send_message(
            session_id="thread-sender",
            recipient="recipient",
            body="Preserve this durable action",
            idempotency_key="failed-outbox-recovery",
        )
        action = self.workforce.lease_outbox(
            worker_id="worker", limit=1, action_types=["WAKE_MESSAGE"]
        )[0]
        return self.workforce.fail_outbox(
            action["action_id"],
            lease_token=action["lease_token"],
            error=error,
            permanent=True,
        )

    def test_permanent_protocol_failure_is_not_requeued_by_reconcile(self):
        failed = self._failed_wake(
            {
                "code": "APP_SERVER_PROTOCOL_ERROR",
                "message": "thread/start returned no thread id",
                "retryable": False,
            }
        )

        reconciled = self.workforce.reconcile()
        current = self.workforce.outbox_status(failed["action_id"])

        self.assertEqual(current["status"], "FAILED")
        self.assertEqual(reconciled["retried_failed_outbox"], [])
        self.assertEqual(self.workforce.count_audit_events("FAILED_OUTBOX_RETRIED"), 0)

    def test_reconcile_requeues_legacy_workspace_write_enum_failure(self):
        failed = self._failed_wake(
            {
                "code": "APP_SERVER_REMOTE_ERROR",
                "message": (
                    "Invalid request: unknown variant `workspaceWrite`, expected one of "
                    "`read-only`, `workspace-write`, `danger-full-access`"
                ),
                "retryable": False,
            }
        )

        reconciled = self.workforce.reconcile()
        current = self.workforce.outbox_status(failed["action_id"])

        self.assertEqual(current["status"], "PENDING")
        self.assertEqual(reconciled["retried_failed_outbox"], [failed["action_id"]])
        self.assertEqual(self.workforce.count_audit_events("FAILED_OUTBOX_RETRIED"), 1)


if __name__ == "__main__":
    unittest.main()
