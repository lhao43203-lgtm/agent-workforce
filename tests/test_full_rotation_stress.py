from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from agent_workforce.service import Workforce, WorkforceError, new_id, utc_now


FULL_STRESS = os.environ.get("AGENT_WORKFORCE_FULL_STRESS") == "1"


@unittest.skipUnless(FULL_STRESS, "set AGENT_WORKFORCE_FULL_STRESS=1 for the 1000-rotation acceptance")
class FullRotationStressTests(unittest.TestCase):
    @staticmethod
    def _seed_first_thirty(workforce: Workforce, employee_id: str, generation: int) -> None:
        now = utc_now()
        with workforce.database.immediate() as connection:
            connection.executemany(
                """
                INSERT INTO compaction_events(
                    event_id, employee_id, source_item_id, provisional_key,
                    trigger, status, created_at, confirmed_at
                ) VALUES (?, ?, ?, NULL, 'auto', 'CONFIRMED', ?, ?)
                """,
                [
                    (
                        new_id("compact"),
                        employee_id,
                        f"generation-{generation}-compaction-{number}",
                        now,
                        now,
                    )
                    for number in range(1, 31)
                ],
            )
            connection.execute(
                """
                UPDATE employees SET compaction_count = 30, updated_at = ?
                WHERE employee_id = ? AND status = 'ACTIVE'
                """,
                (now, employee_id),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise AssertionError("stress fixture could not seed the active employee")

    def test_one_thousand_complete_handoffs_preserve_work_and_fence_every_retiree(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce = Workforce(Path(directory))
            try:
                workforce.initialize(mode="fallback")
                role = workforce.register_role(
                    alias="permanent-role",
                    display_name="Permanent Role",
                    handbook={"duties": ["Continue from sealed state"]},
                    session_id="thread-0",
                )
                sender = workforce.register_role(
                    alias="sender",
                    display_name="Sender",
                    handbook={"duties": ["Send one durable message"]},
                    session_id="thread-sender",
                )
                task = workforce.create_task(
                    session_id="thread-0",
                    objective="Survive one thousand complete handoffs",
                    acceptance_criteria=["Task and message remain intact"],
                    status="IN_PROGRESS",
                )
                task = workforce.update_task(
                    session_id="thread-0",
                    task_id=task["task_id"],
                    expected_version=task["version"],
                    checkpoint="Continue from the durable task row",
                    artifacts=["artifact://stable"],
                    verification={"baseline": "pass"},
                )
                message = workforce.send_message(
                    session_id="thread-sender",
                    recipient=role["role_id"],
                    body="Carry this message across every generation",
                    idempotency_key="one-message-across-1000-generations",
                    task_id=task["task_id"],
                )

                current_session = "thread-0"
                delivered = workforce.receive_messages(session_id=current_session, limit=1)[0]
                employee_ids = {role["employee_id"]}
                first_retired_session = current_session

                for generation in range(1, 1001):
                    current = workforce.role_status(role["role_id"])
                    self._seed_first_thirty(
                        workforce, current["active_employee_id"], generation
                    )
                    trigger = workforce.record_compaction(
                        session_id=current_session,
                        source_item_id=f"generation-{generation}-compaction-31",
                        trigger="auto",
                    )
                    self.assertTrue(trigger["rotation_triggered"])
                    current_task = workforce.get_task(task["task_id"])
                    workforce.update_task(
                        session_id=current_session,
                        task_id=task["task_id"],
                        expected_version=current_task["version"],
                        checkpoint="Continue from the durable task row",
                        artifacts=current_task["artifacts"],
                        verification=current_task["verification"],
                    )
                    workforce.request_rotation_continuation(
                        session_id=current_session,
                        rotation_id=trigger["rotation_id"],
                    )
                    handoff = workforce.prepare_handoff(
                        session_id=current_session,
                        rotation_id=trigger["rotation_id"],
                    )
                    successor_session = f"thread-{generation}"
                    candidate = workforce.create_successor_candidate(
                        rotation_id=trigger["rotation_id"],
                        session_id=successor_session,
                    )
                    prepare_action = workforce.database.connection.execute(
                        """
                        SELECT payload_json FROM outbox_actions
                        WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
                        """,
                        (trigger["rotation_id"],),
                    ).fetchone()
                    claim_token = json.loads(prepare_action["payload_json"])[
                        "claim_token"
                    ]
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
                    workforce.claim_handoff(
                        session_id=successor_session,
                        rotation_id=trigger["rotation_id"],
                        claim_token=claim_token,
                        session_capability=candidate["session_capability"],
                        acceptance=acceptance,
                    )
                    committed = workforce.commit_handoff(
                        trigger["rotation_id"],
                        session_id=successor_session,
                        session_capability=candidate["session_capability"],
                    )
                    employee_ids.add(candidate["employee_id"])
                    self.assertEqual(committed["active_employee_id"], candidate["employee_id"])
                    self.assertEqual(committed["compaction_count"], 0)
                    current_session = successor_session
                    delivered = workforce.receive_messages(
                        session_id=current_session, limit=1
                    )[0]

                acked = workforce.ack_message(
                    session_id=current_session,
                    message_id=message["message_id"],
                    attempt_token=delivered["attempt_token"],
                    handler="stress-acceptance",
                    result={"generations": 1000},
                )
                final_task = workforce.get_task(task["task_id"])
                status = workforce.role_status(role["role_id"])
                stats = workforce.generation_stats(role["role_id"])
                doctor = workforce.doctor()

                with self.assertRaises(WorkforceError) as stale_task:
                    workforce.update_task(
                        session_id=first_retired_session,
                        task_id=task["task_id"],
                        expected_version=final_task["version"],
                        status="DONE",
                    )
                with self.assertRaises(WorkforceError) as stale_send:
                    workforce.send_message(
                        session_id=first_retired_session,
                        recipient=sender["role_id"],
                        body="late write",
                        idempotency_key="retired-late-write",
                    )
                with self.assertRaises(WorkforceError) as stale_ack:
                    workforce.ack_message(
                        session_id=first_retired_session,
                        message_id=message["message_id"],
                        attempt_token=delivered["attempt_token"],
                        handler="late",
                        result={},
                    )

                self.assertEqual(status["role_id"], role["role_id"])
                self.assertEqual(status["generation_no"], 1001)
                self.assertEqual(status["routing_epoch"], 1001)
                self.assertEqual(len(employee_ids), 1001)
                self.assertEqual(stats["total"], 1001)
                self.assertEqual(stats["active"], 1)
                self.assertEqual(stats["retired"], 1000)
                self.assertEqual(stats["draining"], 0)
                self.assertEqual(stats["quiesced"], 0)
                self.assertEqual(final_task["current_employee_id"], status["active_employee_id"])
                self.assertEqual(final_task["version"], 2002)
                self.assertEqual(workforce.count_task_rows(task["task_id"]), 1)
                self.assertEqual(workforce.count_task_events(task["task_id"]), 2002)
                event_versions = [
                    row[0]
                    for row in workforce.database.connection.execute(
                        "SELECT version FROM task_events WHERE task_id = ? ORDER BY version",
                        (task["task_id"],),
                    ).fetchall()
                ]
                self.assertEqual(event_versions, list(range(1, 2003)))
                self.assertEqual(acked["status"], "ACKED")
                self.assertEqual(workforce.count_consumptions(message["message_id"]), 1)
                self.assertEqual(workforce.count_rotations(role["role_id"]), 1000)
                self.assertEqual(stale_task.exception.code, "STALE_EMPLOYEE")
                self.assertEqual(stale_send.exception.code, "STALE_EMPLOYEE")
                self.assertEqual(stale_ack.exception.code, "STALE_EMPLOYEE")
                self.assertEqual(doctor["database_status"], "PASS")
                self.assertEqual(doctor["integrity"]["integrity"], "ok")
                self.assertEqual(doctor["integrity"]["foreign_key_violations"], [])
                registry = (
                    Path(directory) / ".agent-workforce" / "views" / "employee-registry.md"
                ).read_text(encoding="utf-8")
                task_view = (
                    Path(directory) / ".agent-workforce" / "views" / "task-table.md"
                ).read_text(encoding="utf-8")
                self.assertIn(role["role_id"], registry)
                self.assertIn(status["active_employee_id"], registry)
                self.assertIn(task["task_id"], task_view)
            finally:
                workforce.close()


if __name__ == "__main__":
    unittest.main()
