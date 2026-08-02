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


if __name__ == "__main__":
    unittest.main()
