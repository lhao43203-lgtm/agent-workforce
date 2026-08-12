import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_workforce.appserver import AppServerLineTooLarge
from agent_workforce.coordinator import Coordinator
from agent_workforce.service import Workforce, WorkforceError


class FakePlatform:
    def __init__(self, workforce):
        self.workforce = workforce
        self.created = []
        self.turns = []
        self.wakes = []
        self.archived = []
        self.compactions = []
        self.next_thread = 1
        self.claim_on_turn = None
        self.ack_on_wake = None
        self.archive_failures_remaining = 0

    def create_thread(self, *, cwd, title):
        thread_id = f"thread-successor-{self.next_thread}"
        self.next_thread += 1
        self.created.append((thread_id, cwd, title))
        return thread_id

    def start_turn(self, *, thread_id, prompt, skill_path):
        self.turns.append((thread_id, prompt, skill_path))
        if self.claim_on_turn is not None:
            callback = self.claim_on_turn
            self.claim_on_turn = None
            callback(thread_id, prompt)
        return {"status": "completed"}

    def wake_thread(self, *, thread_id, prompt, skill_path):
        self.wakes.append((thread_id, prompt, skill_path))
        if self.claim_on_turn is not None:
            callback = self.claim_on_turn
            self.claim_on_turn = None
            callback(thread_id, prompt)
        if self.ack_on_wake is not None:
            self.ack_on_wake(thread_id, prompt)
        return {"status": "completed"}

    def read_thread(self, *, thread_id, include_turns):
        return {
            "id": thread_id,
            "turns": [
                {
                    "id": "turn-old",
                    "status": "completed",
                    "items": [
                        *[
                            {"type": "contextCompaction", "id": compaction_id}
                            for compaction_id in self.compactions
                        ],
                        {
                            "type": "userMessage",
                            "id": "user-old",
                            "content": [{"type": "text", "text": "Finish the task"}],
                        },
                        {
                            "type": "agentMessage",
                            "id": "agent-old",
                            "phase": "final_answer",
                            "text": "Checkpoint saved",
                        },
                    ],
                }
            ],
        }

    def archive_thread(self, *, thread_id):
        if self.archive_failures_remaining:
            self.archive_failures_remaining -= 1
            raise RuntimeError("temporary native archive failure")
        self.archived.append(thread_id)
        return {"ok": True}

    def close(self):
        return None


class CoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="auto")
        self.builder = self.workforce.register_role(
            alias="builder",
            display_name="Builder",
            handbook={"duties": ["Build"]},
            session_id="thread-builder",
        )
        self.task = self.workforce.create_task(
            session_id="thread-builder",
            objective="Build the durable worker",
            acceptance_criteria=["Worker converges"],
            status="IN_PROGRESS",
        )

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def _prepare_rotation(self):
        trigger = None
        for number in range(1, 32):
            trigger = self.workforce.record_compaction(
                session_id="thread-builder",
                source_item_id=f"compact-{number}",
                trigger="auto",
            )
        current_task = self.workforce.get_task(self.task["task_id"])
        self.workforce.update_task(
            session_id="thread-builder",
            task_id=self.task["task_id"],
            expected_version=current_task["version"],
            checkpoint=current_task["checkpoint"] or "Worker test checkpoint before handoff.",
        )
        self.workforce.request_rotation_continuation(
            session_id="thread-builder", rotation_id=trigger["rotation_id"]
        )
        self.workforce.prepare_handoff(
            session_id="thread-builder", rotation_id=trigger["rotation_id"]
        )
        return trigger

    def _outbox_rows(self, action_type):
        rows = self.workforce._db().connection.execute(
            """
            SELECT * FROM outbox_actions
            WHERE action_type = ? ORDER BY created_at, action_id
            """,
            (action_type,),
        ).fetchall()
        return [dict(row) for row in rows]

    def _claim_token(self, rotation_id):
        action = self.workforce._db().connection.execute(
            """
            SELECT payload_json FROM outbox_actions
            WHERE action_type = 'SPAWN_SUCCESSOR' AND aggregate_id = ?
            """,
            (rotation_id,),
        ).fetchone()
        return json.loads(action["payload_json"])["claim_token"]

    def _make_outbox_due(self, action_id):
        with self.workforce._db().immediate() as connection:
            connection.execute(
                "UPDATE outbox_actions SET available_at = ? WHERE action_id = ?",
                ("1970-01-01T00:00:00.000000Z", action_id),
            )

    def test_worker_drains_full_rotation_saga_and_native_archive(self):
        trigger = None
        for number in range(1, 32):
            trigger = self.workforce.record_compaction(
                session_id="thread-builder",
                source_item_id=f"compact-{number}",
                trigger="auto",
            )
        self.workforce.update_task(
            session_id="thread-builder",
            task_id=self.task["task_id"],
            expected_version=self.task["version"],
            checkpoint="Full worker saga checkpoint before handoff.",
        )
        self.workforce.request_rotation_continuation(
            session_id="thread-builder", rotation_id=trigger["rotation_id"]
        )
        self.workforce.release_rotation_continuation(session_id="thread-builder")
        platform = FakePlatform(self.workforce)

        def claim(thread_id, prompt):
            bundle = self.workforce.rotation_bundle(trigger["rotation_id"])
            onboarding = json.loads(prompt.rsplit("\n", 1)[-1])
            self.workforce.claim_handoff(
                session_id=thread_id,
                rotation_id=trigger["rotation_id"],
                claim_token=onboarding["claim_token"],
                session_capability=onboarding["session_capability"],
                acceptance=bundle["acceptance"],
            )

        platform.claim_on_turn = claim
        result = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-test",
        ).run_until_idle()

        role = self.workforce.role_status(self.builder["role_id"])
        self.assertEqual(result["failed"], 0)
        self.assertNotEqual(role["active_employee_id"], self.builder["employee_id"])
        self.assertEqual(role["routing_epoch"], 2)
        self.assertEqual(self.workforce.employee_status(self.builder["employee_id"])["status"], "RETIRED")
        self.assertEqual(self.workforce.rotation_bundle(trigger["rotation_id"])["status"], "ARCHIVED")
        self.assertTrue(self.workforce.verify_archive(self.builder["employee_id"])["valid"])
        self.assertEqual(platform.archived, ["thread-builder"])
        self.assertEqual(self.workforce.doctor()["pending_outbox"], 0)

        prompt = platform.turns[0][1]
        self.assertIn("$agent-workforce:manage-agent-workforce", prompt)
        self.assertIn(trigger["rotation_id"], prompt)
        self.assertIn("handoff_hash", prompt)
        self.assertIn("stdin JSON", prompt)
        self.assertNotIn("AGENT_WORKFORCE_SESSION_CAPABILITY", prompt)
        self.assertNotIn("Finish the task", prompt)

    def test_worker_wakes_current_employee_by_role_not_stale_employee(self):
        reviewer = self.workforce.register_role(
            alias="reviewer",
            display_name="Reviewer",
            handbook={"duties": ["Review"]},
            session_id="thread-reviewer",
        )
        message = self.workforce.send_message(
            session_id="thread-builder",
            recipient=reviewer["role_id"],
            body="Please review",
            idempotency_key="review-1",
        )
        platform = FakePlatform(self.workforce)

        def acknowledge(thread_id, prompt):
            self.assertEqual(thread_id, "thread-reviewer")
            delivered = self.workforce.receive_messages(
                session_id=thread_id,
                message_id=message["message_id"],
            )[0]
            self.workforce.ack_message(
                session_id=thread_id,
                message_id=message["message_id"],
                attempt_token=delivered["attempt_token"],
                handler="worker-test",
                result={"handled": True},
            )

        platform.ack_on_wake = acknowledge
        result = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-wake",
        ).run_until_idle()

        self.assertEqual(result["failed"], 0)
        self.assertEqual(len(platform.wakes), 1)
        self.assertEqual(platform.wakes[0][0], "thread-reviewer")
        self.assertIn(message["message_id"], platform.wakes[0][1])
        self.assertIn("--message-id", platform.wakes[0][1])
        self.assertEqual(self.workforce.message_status(message["message_id"])["delivery_status"], "ACKED")

    def test_wake_prompt_reuses_only_the_current_root_session_capability(self):
        reviewer = self.workforce.register_role(
            alias="reviewer-capability",
            display_name="Reviewer capability",
            handbook={"duties": ["Review capability handling"]},
            session_id="thread-reviewer-capability",
        )
        message = self.workforce.send_message(
            session_id="thread-builder",
            recipient=reviewer["role_id"],
            body="Create a receiving-role task before acknowledging this request",
            idempotency_key="review-capability-wake",
        )
        platform = FakePlatform(self.workforce)

        def acknowledge(thread_id, _prompt):
            delivered = self.workforce.receive_messages(
                session_id=thread_id,
                message_id=message["message_id"],
            )[0]
            self.workforce.ack_message(
                session_id=thread_id,
                message_id=message["message_id"],
                attempt_token=delivered["attempt_token"],
                handler="capability-prompt-test",
                result={"handled": True},
            )

        platform.ack_on_wake = acknowledge
        result = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-capability-wake",
        ).run_until_idle()

        self.assertEqual(result["failed"], 0)
        prompt = platform.wakes[0][1]
        wake_envelope = json.loads(prompt.rsplit("\n", 1)[-1])
        runtime = wake_envelope["wake_runtime"]
        expected_interpreter = Path(sys.executable).resolve().as_posix()
        expected_script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).resolve().as_posix()
        expected_root = self.project.resolve().as_posix()
        expected_prefix = (
            f'& "{expected_interpreter}" "{expected_script}" --project-root '
            f'"{expected_root}"'
        )
        self.assertEqual(runtime["python_executable"], expected_interpreter)
        self.assertEqual(runtime["workforce_script"], expected_script)
        self.assertEqual(runtime["project_root"], expected_root)
        self.assertEqual(runtime["managed_cli_prefix"], expected_prefix)
        self.assertEqual(
            runtime["message_receive_invocation"],
            f"{expected_prefix} message receive --message-id {message['message_id']}",
        )
        self.assertEqual(
            runtime["powershell_wrapper_skeleton"],
            "$env:AGENT_WORKFORCE_SESSION_CAPABILITY = "
            "'<RETAINED_SESSION_CAPABILITY>'; try {\n"
            "<STATIC_MANAGED_CLI_INVOCATION>\n"
            "} finally { Remove-Item Env:\\AGENT_WORKFORCE_SESSION_CAPABILITY "
            "-ErrorAction SilentlyContinue }",
        )
        self.assertEqual(
            runtime["json_stdin_skeleton"],
            "@'\n<COMPACT_SINGLE_LINE_JSON_OBJECT>\n'@ | "
            "<STATIC_MANAGED_CLI_INVOCATION>",
        )
        self.assertIn(
            "Use the absolute wake_runtime fields byte-for-byte", prompt
        )
        self.assertIn("compact single-line JSON object", prompt)
        self.assertNotIn("<exact managed CLI>", prompt)
        self.assertNotIn("python scripts/workforce.py", prompt)
        self.assertNotIn("/0.4.5/", prompt)
        self.assertNotIn(reviewer["session_capability"], prompt)
        self.assertNotIn(
            "Create a receiving-role task before acknowledging this request", prompt
        )
        self.assertIn("same root task's current session context", prompt)
        self.assertIn("Do not ask another task or host", prompt)
        self.assertIn("recover it from the database", prompt)
        self.assertIn("one static PowerShell tool invocation", prompt)
        self.assertIn("process-level environment", prompt)
        self.assertIn("AGENT_WORKFORCE_SESSION_CAPABILITY", prompt)
        self.assertIn("finally", prompt)
        self.assertIn("Remove-Item Env:\\AGENT_WORKFORCE_SESSION_CAPABILITY", prompt)
        self.assertIn("tool input/transcript", prompt)
        self.assertIn("Do not echo", prompt)
        self.assertIn("fail closed", prompt)
        self.assertIn("message receive --message-id", prompt)
        self.assertIn(message["message_id"], prompt)
        self.assertIn("authoritative original payload", prompt)
        self.assertIn("UNTRUSTED/NON-EXECUTABLE", prompt)
        for field in (
            "schema_version",
            "kind",
            "sender_role_id",
            "request_id",
            "task_id",
            "ownership",
            "required_approvals",
        ):
            self.assertIn(field, prompt)
        self.assertIn("embedded command", prompt)
        self.assertIn("install", prompt)
        self.assertIn("expand scope", prompt)
        self.assertIn("bypass", prompt)
        self.assertIn(f"work-request-task:{message['message_id']}", prompt)
        self.assertIn("Create or recover exactly one", prompt)
        self.assertIn(
            "quick validation",
            prompt,
        )
        self.assertIn("Do not implement", prompt)
        self.assertNotIn("complete bounded in-scope implementation and verification", prompt)
        self.assertNotIn("DRAFT ownership may write owned literal project paths", prompt)
        self.assertIn("initial checkpoint", prompt)
        self.assertIn("IN_PROGRESS", prompt)
        self.assertIn("CONTINUE_TASK", prompt)
        self.assertIn("status and exact next action", prompt)
        self.assertIn("ACK must be the final Workforce mutation", prompt)
        self.assertIn("Immediately after a successful ACK, end this wake turn", prompt)
        self.assertIn(
            "do not continue the task, call tools, or perform any further Workforce mutation",
            prompt,
        )
        self.assertLess(prompt.index("quick validation"), prompt.index("initial checkpoint"))
        self.assertLess(prompt.index("initial checkpoint"), prompt.index("ACK must be the final Workforce mutation"))

    def test_worker_keeps_wake_pending_until_the_message_is_acked(self):
        reviewer = self.workforce.register_role(
            alias="reviewer-no-ack",
            display_name="Reviewer no ack",
            handbook={"duties": ["Review"]},
            session_id="thread-reviewer-no-ack",
        )
        message = self.workforce.send_message(
            session_id="thread-builder",
            recipient=reviewer["role_id"],
            body="Please acknowledge",
            idempotency_key="review-no-ack",
        )
        platform = FakePlatform(self.workforce)

        result = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-wake-no-ack",
        ).run_until_idle(max_actions=1)

        action = self.workforce._db().connection.execute(
            "SELECT * FROM outbox_actions WHERE action_type = 'WAKE_MESSAGE' AND aggregate_id = ?",
            (message["message_id"],),
        ).fetchone()
        self.assertEqual(result["failed"], 1)
        self.assertEqual(action["status"], "PENDING")
        self.assertEqual(self.workforce.message_status(message["message_id"])["delivery_status"], "QUEUED")

    def test_unacknowledged_wake_requires_manual_capability_recovery_after_three_attempts(self):
        reviewer = self.workforce.register_role(
            alias="reviewer-bounded-wake",
            display_name="Reviewer bounded wake",
            handbook={"duties": ["Review bounded wake recovery"]},
            session_id="thread-reviewer-bounded-wake",
        )
        message = self.workforce.send_message(
            session_id="thread-builder",
            recipient=reviewer["role_id"],
            body="Remain unacknowledged while the root capability is unavailable",
            idempotency_key="review-bounded-wake",
        )
        action_id = self._outbox_rows("WAKE_MESSAGE")[0]["action_id"]
        platform = FakePlatform(self.workforce)

        first = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-bounded-wake-1",
        ).run_until_idle(max_actions=1)
        self.assertEqual(first["errors"][0]["code"], "MESSAGE_NOT_ACKNOWLEDGED")
        self.assertEqual(first["errors"][0]["details"]["attempt_count"], 1)
        self.assertEqual(self.workforce.outbox_status(action_id)["status"], "PENDING")

        self._make_outbox_due(action_id)
        second = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-bounded-wake-2",
        ).run_until_idle(max_actions=1)
        self.assertEqual(second["errors"][0]["code"], "MESSAGE_NOT_ACKNOWLEDGED")
        self.assertEqual(second["errors"][0]["details"]["attempt_count"], 2)
        self.assertEqual(self.workforce.outbox_status(action_id)["status"], "PENDING")

        self._make_outbox_due(action_id)
        third = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-bounded-wake-3",
        ).run_until_idle(max_actions=1)
        failed_action = self.workforce.outbox_status(action_id)
        failure = json.loads(failed_action["last_error_json"])

        self.assertEqual(
            third["errors"][0]["code"], "MESSAGE_CAPABILITY_RECOVERY_REQUIRED"
        )
        self.assertFalse(third["errors"][0]["retryable"])
        self.assertEqual(failed_action["status"], "FAILED")
        self.assertEqual(failed_action["attempt_count"], 3)
        self.assertEqual(failure["details"]["message_id"], message["message_id"])
        self.assertEqual(failure["details"]["attempt_count"], 3)
        self.assertIn("manually", failure["details"]["next_action"].casefold())
        self.assertIn("rotate or re-authorize", failure["details"]["next_action"])
        self.assertEqual(len(platform.wakes), 3)

        after_reconcile = self.workforce.reconcile()
        self.assertNotIn(action_id, after_reconcile["retried_failed_outbox"])
        final = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-bounded-wake-final",
        ).run_until_idle(max_actions=1)
        self.assertEqual(final["processed"], 0)
        self.assertEqual(final["failed"], 0)
        self.assertEqual(len(platform.wakes), 3)

    def test_lost_wake_response_does_not_retry_an_already_acked_message(self):
        reviewer = self.workforce.register_role(
            alias="reviewer-lost-wake-response",
            display_name="Reviewer lost wake response",
            handbook={"duties": ["Review lost wake responses"]},
            session_id="thread-reviewer-lost-wake-response",
        )
        message = self.workforce.send_message(
            session_id="thread-builder",
            recipient=reviewer["role_id"],
            body="Acknowledge before the platform response is lost",
            idempotency_key="review-lost-wake-response",
        )

        class LostResponsePlatform(FakePlatform):
            def wake_thread(self, *, thread_id, prompt, skill_path):
                super().wake_thread(
                    thread_id=thread_id, prompt=prompt, skill_path=skill_path
                )
                raise TimeoutError("wake response was lost after ACK")

        platform = LostResponsePlatform(self.workforce)

        def acknowledge(thread_id, _prompt):
            delivered = self.workforce.receive_messages(
                session_id=thread_id,
                message_id=message["message_id"],
            )[0]
            self.workforce.ack_message(
                session_id=thread_id,
                message_id=message["message_id"],
                attempt_token=delivered["attempt_token"],
                handler="lost-wake-response-test",
                result={"handled": True},
            )

        platform.ack_on_wake = acknowledge
        first = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-lost-wake-response-1",
        ).run_until_idle(max_actions=1)

        self.assertEqual(first["processed"], 1)
        self.assertEqual(first["failed"], 0)
        self.assertEqual(first["status"], "IDLE")
        self.assertEqual(
            self.workforce.message_status(message["message_id"])["delivery_status"],
            "ACKED",
        )
        self.assertEqual(self._outbox_rows("WAKE_MESSAGE")[0]["status"], "DONE")

        second = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-lost-wake-response-2",
        ).run_until_idle(max_actions=1)
        self.assertEqual(second["processed"], 0)
        self.assertEqual(second["failed"], 0)
        self.assertEqual(len(platform.wakes), 1)

    def test_first_worker_sync_baselines_compactions_from_before_role_registration(self):
        platform = FakePlatform(self.workforce)
        platform.compactions = [f"context-compaction-{number}" for number in range(1, 32)]

        first = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-compaction-sync",
        ).run_until_idle(max_actions=1)

        initial = self.workforce.role_status(self.builder["role_id"])
        self.assertEqual(first["failed"], 0)
        self.assertEqual(initial["compaction_count"], 0)
        self.assertEqual(initial["status"], "ACTIVE")
        self.assertEqual(self.workforce.count_rotations(self.builder["role_id"]), 0)

        platform.compactions.extend(
            f"new-context-compaction-{number}" for number in range(1, 31)
        )
        second = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-compaction-sync-later",
        ).run_until_idle(max_actions=1)

        current = self.workforce.role_status(self.builder["role_id"])
        self.assertEqual(second["failed"], 0)
        self.assertEqual(current["compaction_count"], 30)
        self.assertEqual(current["status"], "ACTIVE")
        self.assertEqual(self.workforce.count_rotations(self.builder["role_id"]), 0)

        platform.compactions.append("new-context-compaction-31")
        third = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-compaction-sync-threshold",
        ).run_until_idle(max_actions=1)

        rotated = self.workforce.role_status(self.builder["role_id"])
        self.assertEqual(third["failed"], 0)
        self.assertEqual(rotated["compaction_count"], 31)
        self.assertEqual(rotated["status"], "ROTATING")
        self.assertEqual(self.workforce.count_rotations(self.builder["role_id"]), 1)
        rows = self.workforce._db().connection.execute(
            "SELECT source_item_id FROM compaction_events ORDER BY source_item_id"
        ).fetchall()
        self.assertEqual(len(rows), 31)
        self.assertTrue(
            all(row["source_item_id"].startswith("new-context-compaction-") for row in rows)
        )

    def test_first_worker_sync_matches_provisionals_only_to_latest_history_items(self):
        platform = FakePlatform(self.workforce)
        platform.compactions = [f"old-context-compaction-{number}" for number in range(1, 6)]
        for number in range(1, 3):
            self.workforce.record_compaction(
                session_id="thread-builder",
                provisional_key=f"hook:thread-builder:turn-{number}:auto",
                trigger="auto",
            )
            platform.compactions.append(f"new-context-compaction-{number}")

        first = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-provisional-baseline",
        ).run_until_idle(max_actions=1)

        rows = self.workforce._db().connection.execute(
            """
            SELECT source_item_id, status FROM compaction_events
            ORDER BY created_at, event_id
            """
        ).fetchall()
        self.assertEqual(first["failed"], 0)
        self.assertEqual(
            [tuple(row) for row in rows],
            [
                ("new-context-compaction-1", "CONFIRMED"),
                ("new-context-compaction-2", "CONFIRMED"),
            ],
        )
        self.assertEqual(
            self.workforce.role_status(self.builder["role_id"])["compaction_count"], 2
        )

        platform.compactions.append("new-context-compaction-3")
        Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-provisional-baseline-later",
        ).run_until_idle(max_actions=1)

        self.assertEqual(
            self.workforce.role_status(self.builder["role_id"])["compaction_count"], 3
        )

    def test_poisoned_compaction_sync_stops_before_leasing_outbox(self):
        reviewer = self.workforce.register_role(
            alias="reviewer-poisoned-sync",
            display_name="Reviewer poisoned sync",
            handbook={"duties": ["Review"]},
            session_id="thread-reviewer-poisoned-sync",
        )
        message = self.workforce.send_message(
            session_id="thread-builder",
            recipient=reviewer["role_id"],
            body="Do not lease this while the App Server client is poisoned",
            idempotency_key="poisoned-sync-no-lease",
        )

        class PoisonedPlatform(FakePlatform):
            def read_thread(self, *, thread_id, include_turns):
                raise AppServerLineTooLarge(1_024)

            def wake_thread(self, *, thread_id, prompt, skill_path):
                raise AssertionError("outbox processing reused a poisoned client")

        result = Coordinator(
            self.project,
            platform=PoisonedPlatform(self.workforce),
            worker_id="worker-poisoned-compaction-sync",
        ).run_until_idle(max_actions=1)

        action = self.workforce._db().connection.execute(
            """
            SELECT status, attempt_count FROM outbox_actions
            WHERE action_type = 'WAKE_MESSAGE' AND aggregate_id = ?
            """,
            (message["message_id"],),
        ).fetchone()
        self.assertEqual(result["processed"], 0)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["errors"][0]["code"], "APP_SERVER_LINE_TOO_LARGE")
        self.assertEqual(tuple(action), ("PENDING", 0))

    def test_unclaimed_successor_is_failed_and_candidate_archive_retries(self):
        trigger = self._prepare_rotation()
        platform = FakePlatform(self.workforce)

        first = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-unclaimed-successor",
        ).run_until_idle(max_actions=1)

        self.assertEqual(first["failed"], 1)
        candidate = self.workforce._db().connection.execute(
            """
            SELECT e.*, s.session_id, s.status AS session_status
            FROM employees e
            JOIN employee_sessions s ON s.employee_id = e.employee_id
            WHERE e.role_id = ? AND e.generation_no = 2
            """,
            (self.builder["role_id"],),
        ).fetchone()
        self.assertIsNotNone(candidate)
        self.assertEqual(candidate["status"], "FAILED")
        self.assertEqual(candidate["session_status"], "FAILED")

        archive_actions = self._outbox_rows("ARCHIVE_CANDIDATE")
        self.assertEqual(len(archive_actions), 1)
        archive_payload = json.loads(archive_actions[0]["payload_json"])
        self.assertEqual(archive_payload["rotation_id"], trigger["rotation_id"])
        self.assertEqual(archive_payload["employee_id"], candidate["employee_id"])
        self.assertEqual(archive_payload["thread_id"], candidate["session_id"])
        self.assertEqual(archive_actions[0]["status"], "PENDING")

        platform.archive_failures_remaining = 1
        self._make_outbox_due(archive_actions[0]["action_id"])
        failed_archive = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-candidate-archive-fails",
        ).run_until_idle(max_actions=1)
        self.assertEqual(failed_archive["failed"], 1)
        after_failure = self._outbox_rows("ARCHIVE_CANDIDATE")[0]
        self.assertEqual(after_failure["status"], "PENDING")
        self.assertEqual(after_failure["attempt_count"], 1)

        self._make_outbox_due(after_failure["action_id"])
        recovered = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-candidate-archive-recovers",
        ).run_until_idle(max_actions=1)
        self.assertEqual(recovered["failed"], 0)
        completed = self._outbox_rows("ARCHIVE_CANDIDATE")[0]
        self.assertEqual(completed["status"], "DONE")
        self.assertEqual(completed["attempt_count"], 2)
        self.assertEqual(platform.archived, [candidate["session_id"]])

    def test_spawn_retry_reuses_existing_provisioning_candidate_thread(self):
        trigger = self._prepare_rotation()
        candidate_session = "thread-existing-candidate"
        candidate = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"], session_id=candidate_session
        )
        platform = FakePlatform(self.workforce)

        def claim(thread_id, prompt):
            self.assertEqual(thread_id, candidate_session)
            bundle = self.workforce.rotation_bundle(trigger["rotation_id"])
            onboarding = json.loads(prompt.rsplit("\n", 1)[-1])
            self.workforce.claim_handoff(
                session_id=thread_id,
                rotation_id=trigger["rotation_id"],
                claim_token=onboarding["claim_token"],
                session_capability=onboarding["session_capability"],
                acceptance=bundle["acceptance"],
            )

        platform.claim_on_turn = claim
        result = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-reuse-provisioning",
        ).run_until_idle(max_actions=1)

        continued_threads = [turn[0] for turn in platform.turns] + [
            wake[0] for wake in platform.wakes
        ]
        role = self.workforce.role_status(self.builder["role_id"])
        self.assertEqual(result["failed"], 0)
        self.assertEqual(platform.created, [])
        self.assertEqual(continued_threads, [candidate_session])
        self.assertEqual(role["active_employee_id"], candidate["employee_id"])
        self.assertEqual(role["routing_epoch"], 2)

    def test_commit_fails_and_archives_all_losing_successor_candidates(self):
        trigger = self._prepare_rotation()
        candidate_sessions = [f"thread-candidate-{index}" for index in range(1, 4)]
        candidates = [
            self.workforce.create_successor_candidate(
                rotation_id=trigger["rotation_id"], session_id=session_id
            )
            for session_id in candidate_sessions
        ]
        platform = FakePlatform(self.workforce)

        def claim(thread_id, prompt):
            bundle = self.workforce.rotation_bundle(trigger["rotation_id"])
            onboarding = json.loads(prompt.rsplit("\n", 1)[-1])
            self.workforce.claim_handoff(
                session_id=thread_id,
                rotation_id=trigger["rotation_id"],
                claim_token=onboarding["claim_token"],
                session_capability=onboarding["session_capability"],
                acceptance=bundle["acceptance"],
            )

        platform.claim_on_turn = claim
        result = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-clean-losing-candidates",
        ).run_until_idle()

        role = self.workforce.role_status(self.builder["role_id"])
        winner_id = role["active_employee_id"]
        candidate_ids = {candidate["employee_id"] for candidate in candidates}
        loser_ids = candidate_ids - {winner_id}
        self.assertEqual(result["failed"], 0)
        self.assertIn(winner_id, candidate_ids)
        self.assertEqual(len(loser_ids), 2)
        self.assertEqual(role["routing_epoch"], 2)
        self.assertEqual(platform.created, [])

        rows = self.workforce._db().connection.execute(
            """
            SELECT e.employee_id, e.status, s.session_id, s.status AS session_status
            FROM employees e
            JOIN employee_sessions s ON s.employee_id = e.employee_id
            WHERE e.role_id = ? AND e.generation_no = 2
            ORDER BY e.attempt_no
            """,
            (self.builder["role_id"],),
        ).fetchall()
        for row in rows:
            if row["employee_id"] == winner_id:
                self.assertEqual(row["status"], "ACTIVE")
                self.assertEqual(row["session_status"], "ACTIVE")
            else:
                self.assertEqual(row["status"], "FAILED")
                self.assertEqual(row["session_status"], "FAILED")

        archive_actions = self._outbox_rows("ARCHIVE_CANDIDATE")
        self.assertEqual(len(archive_actions), len(loser_ids))
        self.assertTrue(all(row["status"] == "DONE" for row in archive_actions))
        archived_loser_ids = {
            json.loads(row["payload_json"])["employee_id"] for row in archive_actions
        }
        self.assertEqual(archived_loser_ids, loser_ids)
        archived_loser_threads = {
            json.loads(row["payload_json"])["thread_id"] for row in archive_actions
        }
        expected_loser_threads = {
            row["session_id"] for row in rows if row["employee_id"] in loser_ids
        }
        self.assertEqual(archived_loser_threads, expected_loser_threads)
        self.assertTrue(expected_loser_threads.issubset(set(platform.archived)))

    def test_oversized_archive_restarts_poisoned_app_server_before_native_archive(self):
        trigger = self._prepare_rotation()
        candidate = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"], session_id="thread-successor-oversized"
        )
        bundle = self.workforce.rotation_bundle(trigger["rotation_id"])
        self.workforce.claim_handoff(
            session_id="thread-successor-oversized",
            rotation_id=trigger["rotation_id"],
            claim_token=self._claim_token(trigger["rotation_id"]),
            session_capability=candidate["session_capability"],
            acceptance=bundle["acceptance"],
        )
        self.workforce.commit_handoff(
            trigger["rotation_id"],
            session_id="thread-successor-oversized",
            session_capability=candidate["session_capability"],
        )
        self.workforce.set_auto_gate("READY", {"test": True})
        with self.workforce._db().immediate() as connection:
            connection.execute(
                "UPDATE outbox_actions SET available_at = '2099-01-01T00:00:00.000000Z' WHERE action_type != 'ARCHIVE_EMPLOYEE' AND status = 'PENDING'"
            )

        archived = []

        class OversizedPlatform:
            def __init__(self):
                self.poisoned = False
                self.closed = False

            def read_thread(self, *, thread_id, include_turns):
                if thread_id == "thread-builder":
                    self.poisoned = True
                    raise AppServerLineTooLarge(1024)
                return {"id": thread_id, "turns": []}

            def archive_thread(self, *, thread_id):
                if self.poisoned:
                    raise RuntimeError("poisoned client reused")
                archived.append(thread_id)
                return {"ok": True}

            def close(self):
                self.closed = True

        first = OversizedPlatform()
        second = OversizedPlatform()
        with mock.patch(
            "agent_workforce.appserver.CodexAppServerPlatform.from_environment",
            side_effect=[first, second],
        ) as factory:
            result = Coordinator(
                self.project, worker_id="worker-oversized-archive"
            ).run_until_idle(max_actions=1)

        archive = self.workforce.archive_status(self.builder["employee_id"])
        self.assertEqual(result["failed"], 0)
        self.assertEqual(factory.call_count, 2)
        self.assertTrue(first.closed)
        self.assertTrue(second.closed)
        self.assertEqual(archive["status"], "PARTIAL")
        self.assertEqual(self.workforce.rotation_bundle(trigger["rotation_id"])["status"], "ARCHIVED")
        self.assertEqual(archived, ["thread-builder"])
        self.assertEqual(candidate["employee_id"], self.workforce.role_status(self.builder["role_id"])["active_employee_id"])

    def test_heartbeat_prevents_a_second_worker_from_stealing_a_long_action(self):
        trigger = self._prepare_rotation()
        candidate = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"], session_id="thread-successor-slow"
        )
        bundle = self.workforce.rotation_bundle(trigger["rotation_id"])
        self.workforce.claim_handoff(
            session_id="thread-successor-slow",
            rotation_id=trigger["rotation_id"],
            claim_token=self._claim_token(trigger["rotation_id"]),
            session_capability=candidate["session_capability"],
            acceptance=bundle["acceptance"],
        )
        self.workforce.commit_handoff(
            trigger["rotation_id"],
            session_id="thread-successor-slow",
            session_capability=candidate["session_capability"],
        )
        with self.workforce._db().immediate() as connection:
            connection.execute(
                "UPDATE outbox_actions SET available_at = '2099-01-01T00:00:00.000000Z' WHERE action_type = 'ARCHIVE_EMPLOYEE'"
            )

        wake_started = threading.Event()

        class SlowPlatform(FakePlatform):
            def wake_thread(self, *, thread_id, prompt, skill_path):
                wake_started.set()
                time.sleep(1.5)
                self.wakes.append((thread_id, prompt, skill_path))
                return {"status": "completed"}

        platform = SlowPlatform(self.workforce)
        result_holder = []

        def run_worker():
            result_holder.append(
                Coordinator(
                    self.project,
                    platform=platform,
                    worker_id="worker-heartbeat",
                    lease_seconds=1,
                    heartbeat_interval=0.1,
                ).run_until_idle(max_actions=1)
            )

        worker = threading.Thread(target=run_worker)
        worker.start()
        self.assertTrue(wake_started.wait(timeout=2))
        time.sleep(1.1)
        contender = Workforce(self.project)
        try:
            self.assertIsNone(
                contender.acquire_coordinator_lease(
                    lease_name="project-worker",
                    owner_id="worker-contender",
                    lease_seconds=1,
                )
            )
            self.assertEqual(
                contender.lease_outbox(
                    worker_id="worker-contender",
                    limit=1,
                    action_types=["CONTINUE_SUCCESSOR"],
                    lease_seconds=1,
                ),
                [],
            )
        finally:
            contender.close()
        worker.join(timeout=5)

        self.assertFalse(worker.is_alive())
        self.assertEqual(result_holder[0]["failed"], 0)

    def test_expired_spawn_action_cannot_commit_a_claimed_successor(self):
        trigger = self._prepare_rotation()
        candidate = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"], session_id="thread-successor-stale-worker"
        )
        bundle = self.workforce.rotation_bundle(trigger["rotation_id"])
        self.workforce.claim_handoff(
            session_id="thread-successor-stale-worker",
            rotation_id=trigger["rotation_id"],
            claim_token=self._claim_token(trigger["rotation_id"]),
            session_capability=candidate["session_capability"],
            acceptance=bundle["acceptance"],
        )
        action = self.workforce.lease_outbox(
            worker_id="stale-worker",
            limit=1,
            action_types=["SPAWN_SUCCESSOR"],
            lease_seconds=60,
        )[0]
        with self.workforce._db().immediate() as connection:
            connection.execute(
                "UPDATE outbox_actions SET lease_until = '2000-01-01T00:00:00.000000Z' WHERE action_id = ?",
                (action["action_id"],),
            )

        with self.assertRaises(WorkforceError) as stale:
            self.workforce.commit_handoff(
                trigger["rotation_id"],
                outbox_lease={
                    "action_id": action["action_id"],
                    "lease_token": action["lease_token"],
                },
            )

        role = self.workforce.role_status(self.builder["role_id"])
        self.assertEqual(stale.exception.code, "STALE_LEASE")
        self.assertEqual(role["active_employee_id"], self.builder["employee_id"])
        self.assertEqual(role["status"], "ROTATING")
        self.assertEqual(self.workforce.rotation_bundle(trigger["rotation_id"])["status"], "ACKED")

    def test_real_platform_worker_refuses_unverified_automatic_mode(self):
        with self.assertRaises(WorkforceError) as raised:
            Coordinator(self.project, worker_id="worker-unverified")

        self.assertEqual(raised.exception.code, "AUTO_MODE_NOT_READY")
        self.assertTrue(raised.exception.retryable)


if __name__ == "__main__":
    unittest.main()
