import json
import tempfile
import unittest
from pathlib import Path

from agent_workforce.service import Workforce, WorkforceError, content_hash


class WorkforceLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        self.role = self.workforce.register_role(
            alias="builder",
            display_name="Builder",
            handbook={
                "duties": ["Implement tasks"],
                "boundaries": ["Stay within task scope"],
                "quality_bar": ["Run tests"],
            },
            session_id="thread-old",
        )

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def record_compactions(self, count):
        result = None
        for number in range(1, count + 1):
            result = self.workforce.record_compaction(
                session_id="thread-old",
                source_item_id=f"compact-{number}",
                trigger="auto" if number % 2 else "manual",
            )
        return result

    def prepare_handoff(self, *, rotation_id, notes=None):
        existing = self.workforce.database.connection.execute(
            "SELECT 1 FROM handoffs WHERE rotation_id = ?", (rotation_id,)
        ).fetchone()
        if existing is None:
            self.workforce.request_rotation_continuation(
                session_id="thread-old", rotation_id=rotation_id
            )
            tasks = self.workforce.database.connection.execute(
                """
                SELECT task_id, version, checkpoint FROM tasks
                WHERE owner_role_id = ? AND status NOT IN ('DONE', 'CANCELLED')
                """,
                (self.role["role_id"],),
            ).fetchall()
            for task in tasks:
                self.workforce.update_task(
                    session_id="thread-old",
                    task_id=task["task_id"],
                    expected_version=task["version"],
                    checkpoint=task["checkpoint"] or "Final test checkpoint before handoff.",
                )
        return self.workforce.prepare_handoff(
            session_id="thread-old", rotation_id=rotation_id, notes=notes
        )

    def rotation_claim_token(self, rotation_id):
        action = self.workforce.database.connection.execute(
            """
            SELECT payload_json FROM outbox_actions
            WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
            """,
            (rotation_id,),
        ).fetchone()
        return json.loads(action["payload_json"])["claim_token"]

    def test_first_thirty_compactions_do_not_rotate_and_thirty_first_does_once(self):
        thirtieth = self.record_compactions(30)

        self.assertEqual(thirtieth["compaction_count"], 30)
        self.assertFalse(thirtieth["rotation_triggered"])
        self.assertEqual(self.workforce.role_status("builder")["status"], "ACTIVE")

        thirty_first = self.workforce.record_compaction(
            session_id="thread-old",
            source_item_id="compact-31",
            trigger="auto",
        )
        duplicate = self.workforce.record_compaction(
            session_id="thread-old",
            source_item_id="compact-31",
            trigger="auto",
        )

        self.assertEqual(thirty_first["compaction_count"], 31)
        self.assertTrue(thirty_first["rotation_triggered"])
        self.assertEqual(duplicate["compaction_count"], 31)
        self.assertEqual(duplicate["rotation_id"], thirty_first["rotation_id"])
        self.assertEqual(self.workforce.count_rotations(self.role["role_id"]), 1)
        self.assertEqual(self.workforce.count_outbox("PREPARE_HANDOFF"), 1)

    def test_draining_employee_can_checkpoint_existing_work_but_cannot_take_new_work(self):
        task = self.workforce.create_task(
            session_id="thread-old",
            objective="Finish the current unit before retirement",
            acceptance_criteria=["Handoff contains the final checkpoint"],
            status="IN_PROGRESS",
        )
        queued_message = self.workforce.send_message(
            session_id="thread-old",
            recipient=self.role["role_id"],
            body="This must wait for the successor",
            idempotency_key="draining-inbox",
        )
        self.record_compactions(31)

        checkpointed = self.workforce.update_task(
            session_id="thread-old",
            task_id=task["task_id"],
            expected_version=1,
            checkpoint="Implementation is complete; only successor review remains.",
            artifacts=[{"path": "artifacts/build-output.txt", "sha256": "abc123"}],
            verification={"command": "python -m unittest", "passed": True},
        )

        self.assertEqual(checkpointed["version"], 2)
        self.assertEqual(checkpointed["status"], "IN_PROGRESS")
        self.assertEqual(
            checkpointed["checkpoint"],
            "Implementation is complete; only successor review remains.",
        )
        self.assertEqual(
            checkpointed["artifacts"],
            [{"path": "artifacts/build-output.txt", "sha256": "abc123"}],
        )
        self.assertEqual(
            checkpointed["verification"],
            {"command": "python -m unittest", "passed": True},
        )

        with self.assertRaises(WorkforceError):
            self.workforce.create_task(
                session_id="thread-old",
                objective="Start forbidden work while draining",
                acceptance_criteria=["This task must never be created"],
            )
        with self.assertRaises(WorkforceError):
            self.workforce.receive_messages(session_id="thread-old", limit=1)

        self.assertEqual(self.workforce.count_task_rows(task["task_id"]), 1)
        delivery = self.workforce.database.connection.execute(
            "SELECT status FROM message_deliveries WHERE message_id = ?",
            (queued_message["message_id"],),
        ).fetchone()
        self.assertEqual(delivery["status"], "QUEUED")

    def test_more_than_one_hundred_tasks_can_all_be_checkpointed_and_handed_off(self):
        for number in range(101):
            self.workforce.create_task(
                session_id="thread-old",
                objective=f"Large handoff task {number}",
                acceptance_criteria=["Present in the sealed handoff"],
                status="IN_PROGRESS",
            )
        trigger = self.record_compactions(31)
        self.workforce.request_rotation_continuation(
            session_id="thread-old", rotation_id=trigger["rotation_id"]
        )

        tasks = self.workforce.list_tasks(owner=self.role["role_id"], limit=1000)
        self.assertEqual(len(tasks), 101)
        for task in tasks:
            self.workforce.update_task(
                session_id="thread-old",
                task_id=task["task_id"],
                expected_version=task["version"],
                checkpoint="Final checkpoint for the large handoff.",
            )

        handoff = self.workforce.prepare_handoff(
            session_id="thread-old", rotation_id=trigger["rotation_id"]
        )
        snapshot = json.loads(Path(handoff["json_path"]).read_text(encoding="utf-8"))
        self.assertEqual(len(snapshot["tasks"]), 101)

    def test_handoff_freezes_snapshot_and_successor_atomically_takes_role(self):
        task = self.workforce.create_task(
            session_id="thread-old",
            objective="Implement rotation",
            acceptance_criteria=["One active holder"],
            status="IN_PROGRESS",
        )
        trigger = self.record_compactions(31)

        handoff = self.prepare_handoff(
            rotation_id=trigger["rotation_id"],
            notes={
                "decisions": ["Keep SQLite as the authority"],
                "assumptions": ["The successor runs on the same machine"],
                "blockers": [{"summary": "Hook trust still requires user review"}],
                "risks": ["App Server may be temporarily unavailable"],
                "next_actions": [
                    {"task_id": task["task_id"], "action": "Run the final review"}
                ],
            },
        )

        self.assertEqual(handoff["status"], "SEALED")
        self.assertTrue(Path(handoff["json_path"]).is_file())
        self.assertTrue(Path(handoff["markdown_path"]).is_file())
        snapshot = json.loads(Path(handoff["json_path"]).read_text(encoding="utf-8"))
        markdown = Path(handoff["markdown_path"]).read_text(encoding="utf-8")
        self.assertEqual(snapshot["decisions"], ["Keep SQLite as the authority"])
        self.assertEqual(
            snapshot["blockers"], [{"summary": "Hook trust still requires user review"}]
        )
        self.assertIn("## Decisions", markdown)
        self.assertIn("Run the final review", markdown)
        self.assertEqual(self.workforce.employee_status(self.role["employee_id"])["status"], "QUIESCED")

        with self.assertRaises(WorkforceError) as raised:
            self.workforce.update_task(
                session_id="thread-old",
                task_id=task["task_id"],
                expected_version=1,
                status="DONE",
            )
        self.assertEqual(raised.exception.code, "STALE_EMPLOYEE")

        candidate = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"],
            session_id="thread-new",
        )
        acceptance = {
            key: handoff[key]
            for key in (
                "handoff_version",
                "handoff_hash",
                "handbook_version",
                "handbook_hash",
                "work_revision",
                "task_set_hash",
            )
        }
        claimed = self.workforce.claim_handoff(
            session_id="thread-new",
            rotation_id=trigger["rotation_id"],
            claim_token=self.rotation_claim_token(trigger["rotation_id"]),
            session_capability=candidate["session_capability"],
            acceptance=acceptance,
        )
        committed = self.workforce.commit_handoff(
            trigger["rotation_id"],
            session_id="thread-new",
            session_capability=claimed["session_capability"],
        )

        self.assertEqual(claimed["employee_id"], candidate["employee_id"])
        self.assertEqual(committed["role_id"], self.role["role_id"])
        self.assertEqual(committed["active_employee_id"], candidate["employee_id"])
        self.assertEqual(committed["routing_epoch"], 2)
        self.assertEqual(committed["compaction_count"], 0)
        self.assertEqual(self.workforce.get_task(task["task_id"])["current_employee_id"], candidate["employee_id"])
        self.assertEqual(self.workforce.count_outbox("ARCHIVE_EMPLOYEE"), 1)

    def test_handoff_notes_are_bounded_and_cannot_change_after_freeze(self):
        trigger = self.record_compactions(31)
        first = self.prepare_handoff(
            rotation_id=trigger["rotation_id"],
            notes={"decisions": ["Freeze this decision"]},
        )
        repeated = self.prepare_handoff(
            rotation_id=trigger["rotation_id"],
            notes={"decisions": ["Freeze this decision"]},
        )

        self.assertEqual(repeated["handoff_hash"], first["handoff_hash"])
        with self.assertRaises(WorkforceError) as changed:
            self.prepare_handoff(
                rotation_id=trigger["rotation_id"],
                notes={"decisions": ["Rewrite history"]},
            )
        self.assertEqual(changed.exception.code, "HANDOFF_NOTES_CONFLICT")

    def test_only_one_successor_candidate_can_claim(self):
        trigger = self.record_compactions(31)
        handoff = self.prepare_handoff(
            rotation_id=trigger["rotation_id"],
        )
        first = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"],
            session_id="thread-first",
        )
        second = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"],
            session_id="thread-second",
        )
        acceptance = {
            key: handoff[key]
            for key in (
                "handoff_version",
                "handoff_hash",
                "handbook_version",
                "handbook_hash",
                "work_revision",
                "task_set_hash",
            )
        }

        winner = self.workforce.claim_handoff(
            session_id="thread-first",
            rotation_id=trigger["rotation_id"],
            claim_token=self.rotation_claim_token(trigger["rotation_id"]),
            session_capability=first["session_capability"],
            acceptance=acceptance,
        )
        with self.assertRaises(WorkforceError) as raised:
            self.workforce.claim_handoff(
                session_id="thread-second",
                rotation_id=trigger["rotation_id"],
                claim_token=self.rotation_claim_token(trigger["rotation_id"]),
                session_capability=second["session_capability"],
                acceptance=acceptance,
            )

        self.assertEqual(winner["employee_id"], first["employee_id"])
        self.assertNotEqual(first["employee_id"], second["employee_id"])
        self.assertEqual(raised.exception.code, "HANDOFF_ALREADY_CLAIMED")

    def test_claim_requires_exact_typed_acceptance_before_self_enrollment(self):
        trigger = self.record_compactions(31)
        handoff = self.prepare_handoff(
            rotation_id=trigger["rotation_id"],
        )
        acceptance = {
            key: handoff[key]
            for key in (
                "handoff_version",
                "handoff_hash",
                "handbook_version",
                "handbook_hash",
                "work_revision",
                "task_set_hash",
            )
        }
        acceptance["handoff_version"] = True
        acceptance["handbook_version"] = 1.0

        with self.assertRaises(WorkforceError) as raised:
            self.workforce.claim_handoff(
                session_id="thread-unbound-invalid",
                rotation_id=trigger["rotation_id"],
                claim_token=self.rotation_claim_token(trigger["rotation_id"]),
                session_capability="session_unbound",
                acceptance=acceptance,
            )

        self.assertEqual(raised.exception.code, "HANDOFF_MISMATCH")
        self.assertEqual(
            self.workforce.generation_stats(self.role["role_id"])["total"], 1
        )

    def test_handoff_token_cannot_self_enroll_or_authenticate_the_successor(self):
        trigger = self.record_compactions(31)
        handoff = self.prepare_handoff(rotation_id=trigger["rotation_id"])
        acceptance = {
            key: handoff[key]
            for key in (
                "handoff_version",
                "handoff_hash",
                "handbook_version",
                "handbook_hash",
                "work_revision",
                "task_set_hash",
            )
        }
        action = self.workforce.database.connection.execute(
            """
            SELECT payload_json FROM outbox_actions
            WHERE action_type = 'SPAWN_SUCCESSOR' AND aggregate_id = ?
            """,
            (trigger["rotation_id"],),
        ).fetchone()
        claim_token = json.loads(action["payload_json"])["claim_token"]

        self.assertNotIn("claim_token", trigger)
        self.assertNotIn("claim_token", handoff["fallback_onboarding"])
        with self.assertRaises(WorkforceError) as unbound:
            self.workforce.claim_handoff(
                session_id="thread-selected-by-retiring-employee",
                rotation_id=trigger["rotation_id"],
                claim_token=claim_token,
                session_capability="session_selected_by_retiring_employee",
                acceptance=acceptance,
            )
        self.assertEqual(unbound.exception.code, "SUCCESSOR_NOT_PREBOUND")

        candidate = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"], session_id="thread-new"
        )
        claimed = self.workforce.claim_handoff(
            session_id="thread-new",
            rotation_id=trigger["rotation_id"],
            claim_token=claim_token,
            session_capability=candidate["session_capability"],
            acceptance=acceptance,
        )
        credential = self.workforce.database.connection.execute(
            """
            SELECT claim_token_hash, session_capability_hash
            FROM employee_sessions WHERE session_id = 'thread-new'
            """
        ).fetchone()

        self.assertEqual(claimed["employee_id"], candidate["employee_id"])
        self.assertEqual(
            claimed["session_capability"], candidate["session_capability"]
        )
        self.assertNotEqual(claimed["session_capability"], claim_token)
        self.assertEqual(credential["claim_token_hash"], content_hash(claim_token))
        self.assertEqual(
            credential["session_capability_hash"],
            content_hash(claimed["session_capability"]),
        )
        with self.assertRaises(WorkforceError) as impersonated:
            self.workforce.commit_handoff(
                trigger["rotation_id"],
                session_id="thread-new",
                session_capability=claim_token,
            )
        self.assertEqual(impersonated.exception.code, "INVALID_SESSION_CAPABILITY")
        self.assertEqual(
            self.workforce.role_status(self.role["role_id"])["status"], "ROTATING"
        )

        committed = self.workforce.commit_handoff(
            trigger["rotation_id"],
            session_id="thread-new",
            session_capability=claimed["session_capability"],
        )
        self.assertEqual(committed["active_employee_id"], candidate["employee_id"])

    def test_claim_and_commit_revalidate_successor_lineage(self):
        trigger = self.record_compactions(31)
        handoff = self.prepare_handoff(
            rotation_id=trigger["rotation_id"],
        )
        acceptance = {
            key: handoff[key]
            for key in (
                "handoff_version",
                "handoff_hash",
                "handbook_version",
                "handbook_hash",
                "work_revision",
                "task_set_hash",
            )
        }
        candidate = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"],
            session_id="thread-lineage",
        )
        claimed = self.workforce.claim_handoff(
            session_id="thread-lineage",
            rotation_id=trigger["rotation_id"],
            claim_token=self.rotation_claim_token(trigger["rotation_id"]),
            session_capability=candidate["session_capability"],
            acceptance=acceptance,
        )
        with self.workforce.database.immediate() as connection:
            connection.execute(
                "UPDATE employee_sessions SET claim_token_hash = 'tampered' WHERE employee_id = ?",
                (candidate["employee_id"],),
            )

        with self.assertRaises(WorkforceError) as raised:
            self.workforce.commit_handoff(
                trigger["rotation_id"],
                session_id="thread-lineage",
                session_capability=claimed["session_capability"],
            )

        self.assertEqual(raised.exception.code, "HANDOFF_STALE")
        self.assertEqual(
            self.workforce.role_status(self.role["role_id"])["status"], "ROTATING"
        )

    def test_app_server_compaction_ids_confirm_provisional_hooks_without_double_counting(self):
        provisional = self.workforce.record_compaction(
            session_id="thread-old",
            provisional_key="hook:thread-old:turn-1:auto",
            trigger="auto",
        )
        self.assertEqual(provisional["compaction_count"], 1)

        first = self.workforce.reconcile_compactions(
            session_id="thread-old",
            source_item_ids=["context-compaction-1"],
        )
        second = self.workforce.reconcile_compactions(
            session_id="thread-old",
            source_item_ids=["context-compaction-1"],
        )

        self.assertEqual(first["confirmed_from_provisional"], 1)
        self.assertEqual(second["new_confirmed"], 0)
        self.assertEqual(
            self.workforce.role_status(self.role["role_id"])["compaction_count"], 1
        )
        row = self.workforce.database.connection.execute(
            "SELECT source_item_id, status FROM compaction_events"
        ).fetchone()
        self.assertEqual(tuple(row), ("context-compaction-1", "CONFIRMED"))

    def test_successor_claim_rejects_a_tampered_sealed_handoff(self):
        trigger = None
        for number in range(1, 32):
            trigger = self.workforce.record_compaction(
                session_id="thread-old",
                source_item_id=f"tamper-compact-{number}",
                trigger="auto",
            )
        handoff = self.prepare_handoff(rotation_id=trigger["rotation_id"])
        candidate = self.workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"], session_id="thread-new"
        )
        Path(handoff["json_path"]).write_text("{}\n", encoding="utf-8")
        acceptance = {
            key: handoff[key]
            for key in (
                "handoff_version",
                "handoff_hash",
                "handbook_version",
                "handbook_hash",
                "work_revision",
                "task_set_hash",
            )
        }

        with self.assertRaises(WorkforceError) as raised:
            self.workforce.claim_handoff(
                session_id="thread-new",
                rotation_id=trigger["rotation_id"],
                claim_token=self.rotation_claim_token(trigger["rotation_id"]),
                session_capability=candidate["session_capability"],
                acceptance=acceptance,
            )

        self.assertEqual(raised.exception.code, "HANDOFF_INVALID")
        self.assertFalse(self.workforce.verify_handoff(trigger["rotation_id"])["valid"])


if __name__ == "__main__":
    unittest.main()
