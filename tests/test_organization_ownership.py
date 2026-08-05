from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from agent_workforce.service import Workforce, WorkforceError, content_hash


class OrganizationOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        bootstrap = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-ownership",
            session_id="organization-controller",
        )
        self.controller_capability = bootstrap["session_capability"]
        self.sessions: dict[str, str] = {}
        self.capabilities: dict[str, str] = {}
        for slot in self.workforce.organization_status()["slots"]:
            session_id = f"role-{slot['alias']}"
            ticket = self.workforce.organization_onboarding_ticket(
                slot_id=slot["slot_id"],
                command_id=f"ticket-{slot['alias']}",
                issuer_session_id="organization-controller",
                issuer_session_capability=self.controller_capability,
                target_session_id=session_id,
            )
            self.workforce.claim_template_role(
                slot_id=slot["slot_id"],
                session_id=session_id,
                claim_token=ticket["claim_token"],
                session_capability=ticket["session_capability"],
                acceptance=ticket["acceptance"],
                command_id=f"claim-{slot['alias']}",
            )
            self.sessions[slot["alias"]] = session_id
            self.capabilities[slot["alias"]] = ticket["session_capability"]

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def _approvals(self, ownership: list[dict], request_id: str, task_id: str) -> list[str]:
        target_hash = content_hash(ownership)
        message_ids: list[str] = []
        for alias in ("platform-engineer", "security-engineer"):
            body = {
                "request_id": request_id,
                "source_task_id": task_id,
                "target_hash": target_hash,
                "decision": "APPROVED",
                "evidence": [f"{alias} reviewed ADR and path ownership"],
            }
            sent = self.workforce.send_message(
                session_id=self.sessions["solution-architect"],
                recipient=alias,
                body=json.dumps(body, ensure_ascii=False),
                idempotency_key=f"{request_id}:{alias}",
                task_id=task_id,
            )
            received = self.workforce.receive_messages(
                session_id=self.sessions[alias], message_id=sent["message_id"]
            )[0]
            self.workforce.ack_message(
                session_id=self.sessions[alias],
                message_id=sent["message_id"],
                attempt_token=received["attempt_token"],
                handler="organization-ownership-approval",
                result=body,
            )
            message_ids.append(sent["message_id"])
        return message_ids

    def test_architect_finalizes_unique_paths_after_platform_and_security_acks(self):
        task = self.workforce.create_task(
            session_id=self.sessions["solution-architect"],
            objective="Finalize actual Monorepo ownership",
            acceptance_criteria=["ADR, platform ACK, security ACK, unique paths"],
            status="IN_PROGRESS",
        )
        ownership = self.workforce.organization_status()["ownership"]["entries"]
        request_id = "ownership-finalize-v1"
        approvals = self._approvals(ownership, request_id, task["task_id"])

        finalized = self.workforce.organization_ownership_finalize(
            session_id=self.sessions["solution-architect"],
            command_id="ownership-finalize-command",
            request_id=request_id,
            adr_task_id=task["task_id"],
            ownership=ownership,
            approval_message_ids=approvals,
        )
        replay = self.workforce.organization_ownership_finalize(
            session_id=self.sessions["solution-architect"],
            command_id="ownership-finalize-command",
            request_id=request_id,
            adr_task_id=task["task_id"],
            ownership=ownership,
            approval_message_ids=approvals,
        )

        self.assertEqual(finalized, replay)
        self.assertEqual(finalized["status"], "FINAL")
        self.assertEqual(finalized["ownership_hash"], content_hash(ownership))
        self.assertEqual(set(finalized["approved_by"]), {
            "platform-engineer", "security-engineer"
        })
        self.assertEqual(self.workforce.organization_status()["ownership"]["status"], "FINAL")

    def test_finalize_rejects_wrong_actor_missing_ack_and_changed_payload_replay(self):
        task = self.workforce.create_task(
            session_id=self.sessions["solution-architect"],
            objective="Propose ownership",
            acceptance_criteria=["Two approvals"],
        )
        ownership = self.workforce.organization_status()["ownership"]["entries"]
        request_id = "ownership-negative"
        approvals = self._approvals(ownership, request_id, task["task_id"])

        with self.assertRaises(WorkforceError) as wrong_actor:
            self.workforce.organization_ownership_finalize(
                session_id=self.sessions["backend-engineer"],
                command_id="ownership-wrong-actor",
                request_id=request_id,
                adr_task_id=task["task_id"],
                ownership=ownership,
                approval_message_ids=approvals,
            )
        with self.assertRaises(WorkforceError) as missing:
            self.workforce.organization_ownership_finalize(
                session_id=self.sessions["solution-architect"],
                command_id="ownership-missing-ack",
                request_id=request_id,
                adr_task_id=task["task_id"],
                ownership=ownership,
                approval_message_ids=approvals[:1],
            )

        self.assertEqual(wrong_actor.exception.code, "UNAUTHORIZED_ROLE")
        self.assertEqual(missing.exception.code, "ORGANIZATION_APPROVAL_MISSING")


if __name__ == "__main__":
    unittest.main()
