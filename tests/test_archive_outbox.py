import json
import tempfile
import unittest
from pathlib import Path

from agent_workforce.archive import PortableArchiveBuilder
from agent_workforce.service import Workforce, WorkforceError


class PortableArchiveTests(unittest.TestCase):
    def test_allowlist_keeps_visible_conversation_and_tool_summaries_only(self):
        thread = {
            "id": "thread-old",
            "turns": [
                {
                    "id": "turn-1",
                    "status": "completed",
                    "items": [
                        {"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": "Build it"}]},
                        {"type": "agentMessage", "id": "a1", "phase": "final_answer", "text": "Done"},
                        {"type": "plan", "id": "p1", "text": "1. Test\n2. Build"},
                        {
                            "type": "reasoning",
                            "id": "r1",
                            "summary": ["PRIVATE_REASONING_SUMMARY"],
                            "content": ["PRIVATE_REASONING_CONTENT"],
                        },
                        {
                            "type": "commandExecution",
                            "id": "c1",
                            "command": "python -m unittest",
                            "cwd": "D:/project",
                            "status": "completed",
                            "exitCode": 0,
                            "aggregatedOutput": "SECRET_RAW_OUTPUT",
                        },
                        {
                            "type": "mcpToolCall",
                            "id": "m1",
                            "server": "files",
                            "tool": "read",
                            "status": "completed",
                            "arguments": {"secret": "SECRET_ARGUMENT"},
                            "appContext": {"resourceUri": "file:///artifact.txt"},
                            "result": {
                                "text": "SECRET_RESULT",
                                "content": [
                                    {"resource": {"uri": "file:///result-artifact.json"}}
                                ],
                            },
                        },
                        {
                            "type": "webSearch",
                            "id": "w1",
                            "query": "SECRET_SEARCH_QUERY",
                            "action": {"type": "search"},
                        },
                    ],
                }
            ],
        }

        archive = PortableArchiveBuilder.build(
            thread=thread,
            employee_id="emp_old",
            exported_at="2026-08-02T00:00:00Z",
        )
        encoded = PortableArchiveBuilder.render_json(archive)

        self.assertIn("Build it", encoded)
        self.assertIn("Done", encoded)
        self.assertIn("file:///artifact.txt", encoded)
        self.assertIn("file:///result-artifact.json", encoded)
        self.assertNotIn("PRIVATE_REASONING", encoded)
        self.assertNotIn("python -m unittest", encoded)
        self.assertNotIn("D:/project", encoded)
        self.assertNotIn("SECRET_SEARCH_QUERY", encoded)
        self.assertNotIn("SECRET_RAW_OUTPUT", encoded)
        self.assertNotIn("SECRET_ARGUMENT", encoded)
        self.assertNotIn("SECRET_RESULT", encoded)
        self.assertIn("command_sha256", encoded)
        self.assertIn("query_sha256", encoded)
        self.assertIn("output_sha256", encoded)


class WorkforceArchiveAndOutboxTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        self.sender = self.workforce.register_role(
            alias="sender",
            display_name="Sender",
            handbook={"duties": ["Send"]},
            session_id="thread-sender",
        )
        self.recipient = self.workforce.register_role(
            alias="recipient",
            display_name="Recipient",
            handbook={"duties": ["Receive"]},
            session_id="thread-recipient",
        )

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def test_portable_archive_is_sealed_verified_and_access_audited(self):
        sealed = self.workforce.seal_employee_archive(
            employee_id=self.sender["employee_id"],
            native_thread_id="thread-sender",
            thread={
                "id": "thread-sender",
                "turns": [
                    {
                        "id": "turn-1",
                        "status": "completed",
                        "items": [
                            {"type": "userMessage", "id": "u1", "content": [{"type": "text", "text": "Hello"}]},
                            {"type": "agentMessage", "id": "a1", "text": "World", "phase": "final_answer"},
                        ],
                    }
                ],
            },
        )

        self.assertEqual(sealed["status"], "SEALED")
        self.assertTrue(self.workforce.verify_archive(self.sender["employee_id"])["valid"])
        history = self.workforce.history_show(
            requester_session_id="thread-recipient",
            employee_id=self.sender["employee_id"],
            reason="Investigate a prior decision",
        )
        self.assertEqual(history["employee_id"], self.sender["employee_id"])
        self.assertEqual(self.workforce.count_audit_events("HISTORY_ACCESSED"), 1)

    def test_archive_verification_detects_markdown_tamper_and_unsafe_database_path(self):
        sealed = self.workforce.seal_employee_archive(
            employee_id=self.sender["employee_id"],
            native_thread_id="thread-sender",
            thread={"id": "thread-sender", "turns": []},
        )
        markdown_path = Path(sealed["markdown_path"])
        markdown_path.write_text("tampered\n", encoding="utf-8")

        tampered = self.workforce.verify_archive(self.sender["employee_id"])
        reconciled = self.workforce.reconcile()
        with self.workforce.database.immediate() as connection:
            connection.execute(
                "UPDATE archives SET json_path = ? WHERE employee_id = ?",
                (str(self.project.parent / "outside.json"), self.sender["employee_id"]),
            )
        unsafe = self.workforce.verify_archive(self.sender["employee_id"])

        self.assertFalse(tampered["valid"])
        self.assertIn("portable Markdown hash mismatch", tampered["problems"])
        self.assertIn(self.sender["employee_id"], reconciled["invalid_archives"])
        self.assertFalse(unsafe["valid"])
        self.assertTrue(any("outside project state" in item for item in unsafe["problems"]))

    def test_outbox_lease_token_fences_late_worker(self):
        sent = self.workforce.send_message(
            session_id="thread-sender",
            recipient="recipient",
            body="Wake recipient",
            idempotency_key="wake-recipient",
        )
        leased = self.workforce.lease_outbox(worker_id="worker-1", limit=1, action_types=["WAKE_MESSAGE"])

        self.assertEqual(leased[0]["aggregate_id"], sent["message_id"])
        with self.assertRaises(WorkforceError) as stale:
            self.workforce.complete_outbox(leased[0]["action_id"], lease_token="lease_wrong")
        self.assertEqual(stale.exception.code, "STALE_LEASE")

        completed = self.workforce.complete_outbox(
            leased[0]["action_id"],
            lease_token=leased[0]["lease_token"],
        )
        self.assertEqual(completed["status"], "DONE")


if __name__ == "__main__":
    unittest.main()
