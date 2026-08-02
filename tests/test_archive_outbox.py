import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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

    def prepare_archive_action(self):
        trigger = None
        for number in range(1, 32):
            trigger = self.workforce.record_compaction(
                session_id="thread-sender",
                source_item_id=f"archive-compact-{number}",
                trigger="auto",
            )
        self.workforce.request_rotation_continuation(
            session_id="thread-sender", rotation_id=trigger["rotation_id"]
        )
        handoff = self.workforce.prepare_handoff(
            session_id="thread-sender",
            rotation_id=trigger["rotation_id"],
        )
        candidate = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"],
            session_id="thread-sender-successor",
        )
        spawn = self.workforce.database.connection.execute(
            """
            SELECT payload_json FROM outbox_actions
            WHERE action_type = 'SPAWN_SUCCESSOR' AND aggregate_id = ?
            """,
            (trigger["rotation_id"],),
        ).fetchone()
        claim_token = json.loads(spawn["payload_json"])["claim_token"]
        self.workforce.claim_handoff(
            session_id="thread-sender-successor",
            rotation_id=trigger["rotation_id"],
            claim_token=claim_token,
            session_capability=candidate["session_capability"],
            acceptance={
                field: handoff[field]
                for field in (
                    "handoff_version",
                    "handoff_hash",
                    "handbook_version",
                    "handbook_hash",
                    "work_revision",
                    "task_set_hash",
                )
            },
        )
        self.workforce.commit_handoff(
            trigger["rotation_id"],
            session_id="thread-sender-successor",
            session_capability=candidate["session_capability"],
        )
        action = self.workforce.lease_outbox(
            worker_id="archive-worker", limit=1, action_types=["ARCHIVE_EMPLOYEE"]
        )[0]
        return trigger, action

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

    def test_archive_seal_rejects_a_valid_lease_for_the_wrong_action(self):
        self.workforce.send_message(
            session_id="thread-recipient",
            recipient="recipient",
            body="This WAKE lease must not authorize archive writes",
            idempotency_key="wrong-action-lease",
        )
        wake = self.workforce.lease_outbox(
            worker_id="wake-worker", limit=1, action_types=["WAKE_MESSAGE"]
        )[0]

        with self.assertRaises(WorkforceError) as rejected:
            self.workforce.seal_employee_archive(
                employee_id=self.sender["employee_id"],
                native_thread_id="thread-sender",
                thread={"id": "thread-sender", "turns": []},
                outbox_lease={
                    "action_id": wake["action_id"],
                    "lease_token": wake["lease_token"],
                },
            )

        self.assertEqual(rejected.exception.code, "OUTBOX_ACTION_MISMATCH")
        self.assertFalse(
            (self.workforce.state_root / "archives" / self.sender["employee_id"]).exists()
        )

    def test_archive_seal_binds_aggregate_and_all_archive_payload_identifiers(self):
        trigger, action = self.prepare_archive_action()
        original_payload = action["payload"]
        mutations = {
            "aggregate": ({**original_payload}, "archive_other"),
            "archive_id": ({**original_payload, "archive_id": "archive_other"}, action["aggregate_id"]),
            "employee_id": ({**original_payload, "employee_id": self.recipient["employee_id"]}, action["aggregate_id"]),
            "thread_id": ({**original_payload, "thread_id": "thread-other"}, action["aggregate_id"]),
            "rotation_id": ({**original_payload, "rotation_id": "rot_other"}, action["aggregate_id"]),
        }

        for label, (payload, aggregate_id) in mutations.items():
            with self.subTest(label=label):
                with self.workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET aggregate_id = ?, payload_json = ? WHERE action_id = ?",
                        (aggregate_id, json.dumps(payload), action["action_id"]),
                    )
                with self.assertRaises(WorkforceError) as rejected:
                    self.workforce.seal_employee_archive(
                        employee_id=self.sender["employee_id"],
                        native_thread_id="thread-sender",
                        thread={"id": "thread-sender", "turns": []},
                        outbox_lease={
                            "action_id": action["action_id"],
                            "lease_token": action["lease_token"],
                        },
                    )
                self.assertEqual(rejected.exception.code, "OUTBOX_ACTION_MISMATCH")
                self.assertEqual(
                    self.workforce.archive_status(self.sender["employee_id"])["status"],
                    "STAGING",
                )

        with self.workforce.database.immediate() as connection:
            connection.execute(
                "UPDATE outbox_actions SET aggregate_id = ?, payload_json = ? WHERE action_id = ?",
                (action["aggregate_id"], json.dumps(original_payload), action["action_id"]),
            )
        self.assertEqual(original_payload["rotation_id"], trigger["rotation_id"])

    def test_sealed_and_native_archived_content_is_immutable_but_exact_replay_is_idempotent(self):
        trigger, action = self.prepare_archive_action()
        lease = {"action_id": action["action_id"], "lease_token": action["lease_token"]}
        thread = {
            "id": "thread-sender",
            "turns": [
                {
                    "id": "turn-1",
                    "status": "completed",
                    "items": [
                        {
                            "type": "userMessage",
                            "id": "message-1",
                            "content": [{"type": "text", "text": "IMMUTABLE_ARCHIVE"}],
                        }
                    ],
                }
            ],
        }
        sealed = self.workforce.seal_employee_archive(
            employee_id=self.sender["employee_id"],
            native_thread_id="thread-sender",
            thread=thread,
            outbox_lease=lease,
        )
        replayed = self.workforce.seal_employee_archive(
            employee_id=self.sender["employee_id"],
            native_thread_id="thread-sender",
            thread=thread,
            outbox_lease=lease,
        )

        self.assertEqual(replayed, sealed)
        with self.assertRaises(WorkforceError) as changed:
            self.workforce.seal_employee_archive(
                employee_id=self.sender["employee_id"],
                native_thread_id="thread-sender",
                thread={"id": "thread-sender", "turns": []},
                outbox_lease=lease,
            )
        self.assertEqual(changed.exception.code, "ARCHIVE_CONTENT_CONFLICT")

        self.workforce.mark_native_archived(
            employee_id=self.sender["employee_id"],
            rotation_id=trigger["rotation_id"],
            native_thread_id="thread-sender",
            outbox_lease=lease,
        )
        native_replay = self.workforce.seal_employee_archive(
            employee_id=self.sender["employee_id"],
            native_thread_id="thread-sender",
            thread=thread,
            outbox_lease=lease,
        )
        self.assertEqual(native_replay["status"], "NATIVE_ARCHIVED")
        self.assertEqual(native_replay["content_hash"], sealed["content_hash"])
        self.assertIn(
            "IMMUTABLE_ARCHIVE", Path(sealed["json_path"]).read_text(encoding="utf-8")
        )

    def test_stale_archive_lease_cannot_overwrite_files_written_by_the_new_lease(self):
        _, stale = self.prepare_archive_action()
        with self.workforce.database.immediate() as connection:
            connection.execute(
                "UPDATE outbox_actions SET lease_until = '2000-01-01T00:00:00.000000Z' WHERE action_id = ?",
                (stale["action_id"],),
            )
        fresh = self.workforce.lease_outbox(
            worker_id="fresh-archive-worker",
            limit=1,
            action_types=["ARCHIVE_EMPLOYEE"],
        )[0]
        sealed = self.workforce.seal_employee_archive(
            employee_id=self.sender["employee_id"],
            native_thread_id="thread-sender",
            thread={
                "id": "thread-sender",
                "turns": [
                    {
                        "id": "fresh-turn",
                        "status": "completed",
                        "items": [
                            {
                                "type": "userMessage",
                                "id": "fresh-message",
                                "content": [{"type": "text", "text": "FRESH_ARCHIVE"}],
                            }
                        ],
                    }
                ],
            },
            outbox_lease={
                "action_id": fresh["action_id"],
                "lease_token": fresh["lease_token"],
            },
        )

        with self.assertRaises(WorkforceError) as rejected:
            self.workforce.seal_employee_archive(
                employee_id=self.sender["employee_id"],
                native_thread_id="thread-sender",
                thread={"id": "thread-sender", "turns": []},
                outbox_lease={
                    "action_id": stale["action_id"],
                    "lease_token": stale["lease_token"],
                },
            )

        archive_text = Path(sealed["json_path"]).read_text(encoding="utf-8")
        self.assertEqual(rejected.exception.code, "STALE_LEASE")
        self.assertIn("FRESH_ARCHIVE", archive_text)
        self.assertTrue(self.workforce.verify_archive(self.sender["employee_id"])["valid"])

    def test_reconcile_does_not_downgrade_a_concurrently_resealed_valid_archive(self):
        thread = {"id": "thread-sender", "turns": []}
        sealed = self.workforce.seal_employee_archive(
            employee_id=self.sender["employee_id"],
            native_thread_id="thread-sender",
            thread=thread,
        )
        Path(sealed["markdown_path"]).write_text("tampered\n", encoding="utf-8")
        original_verify = self.workforce.verify_archive
        first_call = True

        def verify_then_reseal(employee_id):
            nonlocal first_call
            verification = original_verify(employee_id)
            if first_call:
                first_call = False
                self.workforce.mark_archive_partial(
                    employee_id=employee_id,
                    error={"code": "RESEAL_IN_PROGRESS"},
                )
                self.workforce.seal_employee_archive(
                    employee_id=employee_id,
                    native_thread_id="thread-sender",
                    thread=thread,
                )
            return verification

        with mock.patch.object(self.workforce, "verify_archive", side_effect=verify_then_reseal):
            reconciled = self.workforce.reconcile()

        self.assertNotIn(self.sender["employee_id"], reconciled["invalid_archives"])
        self.assertEqual(
            self.workforce.archive_status(self.sender["employee_id"])["status"], "SEALED"
        )
        self.assertTrue(original_verify(self.sender["employee_id"])["valid"])

    def test_reconcile_retries_cas_after_metadata_race_when_archive_remains_invalid(self):
        sealed = self.workforce.seal_employee_archive(
            employee_id=self.sender["employee_id"],
            native_thread_id="thread-sender",
            thread={"id": "thread-sender", "turns": []},
        )
        Path(sealed["markdown_path"]).write_text("tampered\n", encoding="utf-8")
        original_verify = self.workforce.verify_archive
        first_call = True

        def verify_then_touch(employee_id):
            nonlocal first_call
            verification = original_verify(employee_id)
            if first_call:
                first_call = False
                with self.workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE archives SET updated_at = '2099-01-01T00:00:00.000000Z' WHERE employee_id = ?",
                        (employee_id,),
                    )
            return verification

        with mock.patch.object(self.workforce, "verify_archive", side_effect=verify_then_touch):
            reconciled = self.workforce.reconcile()

        self.assertIn(self.sender["employee_id"], reconciled["invalid_archives"])
        self.assertEqual(
            self.workforce.archive_status(self.sender["employee_id"])["status"], "PARTIAL"
        )

    def test_reconcile_retries_external_failed_actions_and_doctor_reports_degraded(self):
        self.workforce.send_message(
            session_id="thread-sender",
            recipient="recipient",
            body="Retry after credentials recover",
            idempotency_key="retry-failed-app-server-action",
        )
        action = self.workforce.lease_outbox(
            worker_id="failed-worker", limit=1, action_types=["WAKE_MESSAGE"]
        )[0]
        self.workforce.fail_outbox(
            action["action_id"],
            lease_token=action["lease_token"],
            error={
                "code": "APP_SERVER_REMOTE_ERROR",
                "message": "authentication unavailable",
                "retryable": False,
            },
            permanent=True,
        )

        degraded = self.workforce.doctor()
        reconciled = self.workforce.reconcile()
        recovered = self.workforce.doctor()
        row = self.workforce.outbox_status(action["action_id"])

        self.assertEqual(degraded["failed_outbox"], 1)
        self.assertEqual(degraded["lifecycle_status"], "DEGRADED")
        self.assertEqual(reconciled["retried_failed_outbox"], [action["action_id"]])
        self.assertEqual(row["status"], "PENDING")
        self.assertEqual(recovered["failed_outbox"], 0)
        self.assertEqual(recovered["lifecycle_status"], "READY")
        self.assertEqual(self.workforce.count_audit_events("FAILED_OUTBOX_RETRIED"), 1)


if __name__ == "__main__":
    unittest.main()
