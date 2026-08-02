import tempfile
import unittest
from pathlib import Path

from agent_workforce.service import Workforce, WorkforceError


class WorkforceMessagingTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        self.sender = self.workforce.register_role(
            alias="sender",
            display_name="Sender",
            handbook={"duties": ["Send work"]},
            session_id="thread-sender",
        )
        self.recipient = self.workforce.register_role(
            alias="recipient",
            display_name="Recipient",
            handbook={"duties": ["Receive work"]},
            session_id="thread-recipient",
        )

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def test_receive_and_ack_use_attempt_token_and_consumption_ledger(self):
        sent = self.workforce.send_message(
            session_id="thread-sender",
            recipient="recipient",
            body="Handle this once",
            idempotency_key="once",
        )

        received = self.workforce.receive_messages(session_id="thread-recipient", limit=10)
        acked = self.workforce.ack_message(
            session_id="thread-recipient",
            message_id=sent["message_id"],
            attempt_token=received[0]["attempt_token"],
            handler="default",
            result={"handled": True},
        )
        duplicate = self.workforce.ack_message(
            session_id="thread-recipient",
            message_id=sent["message_id"],
            attempt_token=received[0]["attempt_token"],
            handler="default",
            result={"handled": True},
        )

        self.assertEqual(len(received), 1)
        self.assertEqual(acked["status"], "ACKED")
        self.assertEqual(duplicate["status"], "ACKED")
        self.assertEqual(self.workforce.count_consumptions(sent["message_id"]), 1)

    def test_manual_ack_completes_a_permanently_failed_wake_action(self):
        sent = self.workforce.send_message(
            session_id="thread-sender",
            recipient="recipient",
            body="Recover this message manually",
            idempotency_key="manual-ack-failed-wake",
        )
        action = self.workforce.lease_outbox(
            worker_id="failed-wake-worker", limit=1, action_types=["WAKE_MESSAGE"]
        )[0]
        self.workforce.fail_outbox(
            action["action_id"],
            lease_token=action["lease_token"],
            error={"code": "APP_SERVER_PROTOCOL_ERROR", "retryable": False},
            permanent=True,
        )
        received = self.workforce.receive_messages(
            session_id="thread-recipient", message_id=sent["message_id"]
        )[0]

        self.workforce.ack_message(
            session_id="thread-recipient",
            message_id=sent["message_id"],
            attempt_token=received["attempt_token"],
            handler="manual-recovery",
            result={"handled": True},
        )

        self.assertEqual(self.workforce.outbox_status(action["action_id"])["status"], "DONE")

    def test_exact_receive_leases_only_the_requested_message(self):
        first = self.workforce.send_message(
            session_id="thread-sender",
            recipient="recipient",
            body="First",
            idempotency_key="exact-first",
        )
        second = self.workforce.send_message(
            session_id="thread-sender",
            recipient="recipient",
            body="Second",
            idempotency_key="exact-second",
        )

        received_second = self.workforce.receive_messages(
            session_id="thread-recipient",
            message_id=second["message_id"],
        )
        first_status = self.workforce.message_status(first["message_id"])

        self.assertEqual([item["message_id"] for item in received_second], [second["message_id"]])
        self.assertEqual(first_status["delivery_status"], "QUEUED")
        self.assertIsNone(first_status["attempt_token"])

        repeated = self.workforce.receive_messages(
            session_id="thread-recipient",
            message_id=second["message_id"],
        )
        self.assertEqual(repeated[0]["attempt_token"], received_second[0]["attempt_token"])

    def test_wrong_or_retired_attempt_cannot_ack(self):
        sent = self.workforce.send_message(
            session_id="thread-sender",
            recipient="recipient",
            body="Rotate before ack",
            idempotency_key="rotate-before-ack",
        )
        received = self.workforce.receive_messages(session_id="thread-recipient", limit=1)

        with self.assertRaises(WorkforceError) as wrong_token:
            self.workforce.ack_message(
                session_id="thread-recipient",
                message_id=sent["message_id"],
                attempt_token="attempt_wrong",
                handler="default",
                result={},
            )
        self.assertEqual(wrong_token.exception.code, "INVALID_ATTEMPT_TOKEN")

        self.workforce.force_replace_for_test(
            self.recipient["role_id"],
            successor_session_id="thread-recipient-new",
        )
        with self.assertRaises(WorkforceError) as stale:
            self.workforce.ack_message(
                session_id="thread-recipient",
                message_id=sent["message_id"],
                attempt_token=received[0]["attempt_token"],
                handler="default",
                result={},
            )
        self.assertEqual(stale.exception.code, "STALE_EMPLOYEE")

        redelivered = self.workforce.receive_messages(session_id="thread-recipient-new", limit=1)
        self.assertEqual(redelivered[0]["message_id"], sent["message_id"])
        self.assertNotEqual(redelivered[0]["attempt_token"], received[0]["attempt_token"])

    def test_expired_delivery_is_requeued_with_a_fresh_attempt_token(self):
        sent = self.workforce.send_message(
            session_id="thread-sender",
            recipient="recipient",
            body="Retry after the receiver disappears",
            idempotency_key="expired-delivery",
        )
        first_delivery = self.workforce.receive_messages(
            session_id="thread-recipient", limit=1
        )[0]
        with self.workforce.database.immediate() as connection:
            connection.execute(
                """
                UPDATE message_deliveries
                SET lease_until = '2000-01-01T00:00:00.000000Z'
                WHERE message_id = ? AND recipient_role_id = ?
                """,
                (sent["message_id"], self.recipient["role_id"]),
            )

        self.workforce.reconcile()
        redelivered = self.workforce.receive_messages(
            session_id="thread-recipient", limit=1
        )

        self.assertEqual(len(redelivered), 1)
        self.assertEqual(redelivered[0]["message_id"], sent["message_id"])
        self.assertNotEqual(
            redelivered[0]["attempt_token"], first_delivery["attempt_token"]
        )
        with self.assertRaises(WorkforceError) as stale_attempt:
            self.workforce.ack_message(
                session_id="thread-recipient",
                message_id=sent["message_id"],
                attempt_token=first_delivery["attempt_token"],
                handler="default",
                result={"handled": True},
            )
        self.assertEqual(stale_attempt.exception.code, "INVALID_ATTEMPT_TOKEN")

        acked = self.workforce.ack_message(
            session_id="thread-recipient",
            message_id=sent["message_id"],
            attempt_token=redelivered[0]["attempt_token"],
            handler="default",
            result={"handled": True},
        )
        self.assertEqual(acked["status"], "ACKED")
        self.assertEqual(self.workforce.count_consumptions(sent["message_id"]), 1)


if __name__ == "__main__":
    unittest.main()
