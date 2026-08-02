import json
import tempfile
import unittest
from pathlib import Path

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

    def create_thread(self, *, cwd, title):
        thread_id = f"thread-successor-{self.next_thread}"
        self.next_thread += 1
        self.created.append((thread_id, cwd, title))
        return thread_id

    def start_turn(self, *, thread_id, prompt, skill_path):
        self.turns.append((thread_id, prompt, skill_path))
        if self.claim_on_turn is not None:
            self.claim_on_turn(thread_id)
        return {"status": "completed"}

    def wake_thread(self, *, thread_id, prompt, skill_path):
        self.wakes.append((thread_id, prompt, skill_path))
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

    def test_worker_drains_full_rotation_saga_and_native_archive(self):
        trigger = None
        for number in range(1, 32):
            trigger = self.workforce.record_compaction(
                session_id="thread-builder",
                source_item_id=f"compact-{number}",
                trigger="auto",
            )
        platform = FakePlatform(self.workforce)

        def claim(thread_id):
            bundle = self.workforce.rotation_bundle(trigger["rotation_id"])
            self.workforce.claim_handoff(
                session_id=thread_id,
                rotation_id=trigger["rotation_id"],
                claim_token=trigger["claim_token"],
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
        self.assertIn("$manage-agent-workforce", prompt)
        self.assertIn(trigger["rotation_id"], prompt)
        self.assertIn("handoff_hash", prompt)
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
        result = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-wake",
        ).run_until_idle()

        self.assertEqual(result["failed"], 0)
        self.assertEqual(len(platform.wakes), 1)
        self.assertEqual(platform.wakes[0][0], "thread-reviewer")
        self.assertIn(message["message_id"], platform.wakes[0][1])

    def test_worker_reconciles_stable_app_server_compaction_ids(self):
        platform = FakePlatform(self.workforce)
        platform.compactions = [f"context-compaction-{number}" for number in range(1, 32)]

        result = Coordinator(
            self.project,
            platform=platform,
            worker_id="worker-compaction-sync",
        ).run_until_idle(max_actions=1)

        status = self.workforce.role_status(self.builder["role_id"])
        self.assertEqual(result["failed"], 0)
        self.assertEqual(status["compaction_count"], 31)
        self.assertEqual(status["status"], "ROTATING")
        self.assertEqual(self.workforce.count_rotations(self.builder["role_id"]), 1)

    def test_real_platform_worker_refuses_unverified_automatic_mode(self):
        with self.assertRaises(WorkforceError) as raised:
            Coordinator(self.project, worker_id="worker-unverified")

        self.assertEqual(raised.exception.code, "AUTO_MODE_NOT_READY")
        self.assertTrue(raised.exception.retryable)


if __name__ == "__main__":
    unittest.main()
