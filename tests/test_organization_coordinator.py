from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_workforce.coordinator import Coordinator
from agent_workforce.service import Workforce


class ClaimingOrganizationPlatform:
    def __init__(self, project: Path, *, claim: bool = True):
        self.project = project
        self.claim = claim
        self.created: list[tuple[str, str, str]] = []
        self.turns: list[tuple[str, dict]] = []
        self.wakes: list[tuple[str, dict]] = []
        self.archived: list[str] = []
        self._counter = 0

    def create_thread(self, *, cwd, title):
        self._counter += 1
        thread_id = f"organization-root-{self._counter}"
        self.created.append((thread_id, cwd, title))
        return thread_id

    @staticmethod
    def _payload(prompt: str) -> dict:
        return json.loads(prompt.rsplit("\n", 1)[-1])

    def _claim(self, thread_id: str, payload: dict) -> None:
        if not self.claim:
            return
        workforce = Workforce(self.project)
        try:
            workforce.claim_template_role(
                slot_id=payload["slot_id"],
                session_id=thread_id,
                claim_token=payload["claim_token"],
                session_capability=payload["session_capability"],
                acceptance=payload["acceptance"],
                command_id=f"auto-claim-{payload['employee_id']}",
            )
        finally:
            workforce.close()

    def start_turn(self, *, thread_id, prompt, skill_path):
        payload = self._payload(prompt)
        self.turns.append((thread_id, payload))
        self._claim(thread_id, payload)
        return {"status": "completed"}

    def wake_thread(self, *, thread_id, prompt, skill_path):
        payload = self._payload(prompt)
        self.wakes.append((thread_id, payload))
        self._claim(thread_id, payload)
        return {"status": "completed"}

    def read_thread(self, *, thread_id, include_turns):
        return {"id": thread_id, "turns": []}

    def archive_thread(self, *, thread_id):
        self.archived.append(thread_id)
        return {"ok": True}

    def close(self):
        return None


class OrganizationCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="auto")
        self.workforce.set_auto_gate("READY", {"source": "organization-test"})
        self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-auto-organization",
            session_id="organization-controller",
        )

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def test_three_batches_create_fourteen_fresh_root_tasks_and_claim_every_slot(self):
        platform = ClaimingOrganizationPlatform(self.project)
        result = Coordinator(
            self.project, platform=platform, worker_id="organization-onboarder"
        ).run_until_idle(max_actions=100)

        self.assertEqual(result["failed"], 0)
        self.assertEqual(len(platform.created), 14)
        self.assertEqual(len({thread_id for thread_id, _, _ in platform.created}), 14)
        self.assertEqual(len(platform.turns), 14)
        batches = [payload["batch"] for _, payload in platform.turns]
        self.assertEqual(batches, [1] * 6 + [2] * 4 + [3] * 4)
        status = self.workforce.organization_status()
        self.assertEqual(status["status"], "ACTIVE")
        self.assertEqual(status["missing_roles"], 0)
        connection = self.workforce.database.connection
        self.assertEqual(connection.execute(
            "SELECT COUNT(*) FROM employees WHERE kind = 'ROOT' AND status = 'ACTIVE'"
        ).fetchone()[0], 14)
        self.assertEqual(connection.execute(
            "SELECT COUNT(*) FROM employees WHERE compaction_count != 0"
        ).fetchone()[0], 0)

    def test_unclaimed_candidate_is_failed_archived_and_slot_remains_retryable(self):
        platform = ClaimingOrganizationPlatform(self.project, claim=False)
        result = Coordinator(
            self.project, platform=platform, worker_id="organization-failing-onboarder"
        ).run_until_idle(max_actions=1)

        self.assertEqual(result["failed"], 1)
        connection = self.workforce.database.connection
        self.assertEqual(connection.execute(
            "SELECT COUNT(*) FROM employees WHERE status = 'FAILED'"
        ).fetchone()[0], 1)
        self.assertEqual(connection.execute(
            "SELECT COUNT(*) FROM organization_slots WHERE status = 'PROVISIONING'"
        ).fetchone()[0], 0)
        self.assertEqual(connection.execute(
            "SELECT COUNT(*) FROM outbox_actions WHERE action_type = 'ARCHIVE_CANDIDATE' AND status = 'PENDING'"
        ).fetchone()[0], 1)

    def test_degraded_gate_does_not_unlock_the_next_batch(self):
        self.workforce.set_auto_gate("DEGRADED", {"source": "organization-test"})
        first_batch = [
            slot for slot in self.workforce.organization_status()["slots"] if slot["batch"] == 1
        ]
        for index, slot in enumerate(first_batch):
            session_id = f"manual-governance-{index}"
            ticket = self.workforce.organization_onboarding_ticket(
                slot_id=slot["slot_id"],
                command_id=f"manual-ticket-{index}",
                issuer_session_id="organization-controller",
                target_session_id=session_id,
            )
            self.workforce.claim_template_role(
                slot_id=slot["slot_id"],
                session_id=session_id,
                claim_token=ticket["claim_token"],
                session_capability=ticket["session_capability"],
                acceptance=ticket["acceptance"],
                command_id=f"manual-claim-{index}",
            )

        connection = self.workforce.database.connection
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM organization_onboarding_jobs WHERE batch_no = 2 AND status = 'BLOCKED'"
            ).fetchone()[0],
            4,
        )
        self.assertEqual(
            connection.execute(
                """
                SELECT COUNT(*) FROM outbox_actions AS action
                JOIN organization_slots AS slot ON slot.slot_id = action.aggregate_id
                WHERE action.action_type = 'ONBOARD_ROLE_SLOT'
                  AND action.status = 'PENDING' AND slot.batch_no = 2
                """
            ).fetchone()[0],
            0,
        )

        self.workforce.set_auto_gate("READY", {"source": "organization-recovered"})
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM organization_onboarding_jobs WHERE batch_no = 2 AND status = 'PENDING'"
            ).fetchone()[0],
            4,
        )
        self.assertEqual(
            connection.execute(
                """
                SELECT COUNT(*) FROM outbox_actions AS action
                JOIN organization_slots AS slot ON slot.slot_id = action.aggregate_id
                WHERE action.action_type = 'ONBOARD_ROLE_SLOT'
                  AND action.status = 'PENDING' AND slot.batch_no = 2
                """
            ).fetchone()[0],
            4,
        )


if __name__ == "__main__":
    unittest.main()
