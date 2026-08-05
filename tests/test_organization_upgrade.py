from __future__ import annotations

import copy
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from agent_workforce.organization import TemplateRepository
from agent_workforce.service import Workforce, WorkforceError


PLUGIN_ROOT = Path(__file__).resolve().parents[1]


class OrganizationUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.template_root = self.project / "template-repository"
        source = PLUGIN_ROOT / "templates" / "enterprise-web-saas-14"
        target = self.template_root / "enterprise-web-saas-14"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(source, target)
        v1 = json.loads((target / "v1.json").read_text(encoding="utf-8"))
        self.v1 = v1
        self.v2 = self._version_two(v1)
        (target / "v2.json").write_text(
            json.dumps(self.v2, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self.workforce = Workforce(self.project, template_root=self.template_root)
        self.workforce.initialize(mode="fallback")
        self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-upgrade",
            session_id="organization-controller",
        )
        self.sessions: dict[str, str] = {}
        for slot in self.workforce.organization_status()["slots"]:
            session_id = f"upgrade-{slot['alias']}"
            ticket = self.workforce.organization_onboarding_ticket(
                slot_id=slot["slot_id"],
                command_id=f"upgrade-ticket-{slot['alias']}",
                issuer_session_id="organization-controller",
                target_session_id=session_id,
            )
            self.workforce.claim_template_role(
                slot_id=slot["slot_id"],
                session_id=session_id,
                claim_token=ticket["claim_token"],
                session_capability=ticket["session_capability"],
                acceptance=ticket["acceptance"],
                command_id=f"upgrade-claim-{slot['alias']}",
            )
            self.sessions[slot["alias"]] = session_id

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    @staticmethod
    def _version_two(v1: dict) -> dict:
        v2 = copy.deepcopy(v1)
        v2["version"] = 2
        frontend = next(role for role in v2["roles"] if role["alias"] == "frontend-engineer")
        frontend["mission"] += " 模板 v2 同时负责前端性能预算。"
        new_role = copy.deepcopy(next(role for role in v2["roles"] if role["alias"] == "technical-writer"))
        new_role.update(
            {
                "alias": "integration-engineer",
                "display_name": "集成工程师",
                "batch": 3,
                "mission": "负责经过批准的外部系统集成契约与适配器。",
                "write_scopes": ["extensions/**"],
            }
        )
        v2["roles"].append(new_role)
        v2["batches"][2]["aliases"].append("integration-engineer")
        v2["default_ownership"].append(
            {"owner_role": "integration-engineer", "paths": ["extensions/**"]}
        )
        return v2

    def _initiate_upgrade(self) -> dict:
        task = self.workforce.create_task(
            session_id=self.sessions["delivery-manager"],
            objective="Upgrade enterprise organization template to v2",
            acceptance_criteria=["Three approvals and every incumbent handbook confirmation"],
            status="IN_PROGRESS",
        )
        target_hash = TemplateRepository(self.template_root).load(
            "enterprise-web-saas-14", 2
        ).template_hash
        request_id = "template-upgrade-v2"
        message_ids: list[str] = []
        for alias in ("product-manager", "solution-architect", "compliance-auditor"):
            decision = {
                "request_id": request_id,
                "source_task_id": task["task_id"],
                "target_hash": target_hash,
                "decision": "APPROVED",
                "evidence": [f"{alias} approved exact v2 hash"],
            }
            sent = self.workforce.send_message(
                session_id=self.sessions["delivery-manager"],
                recipient=alias,
                body=json.dumps(decision, ensure_ascii=False),
                idempotency_key=f"{request_id}:{alias}",
                task_id=task["task_id"],
            )
            received = self.workforce.receive_messages(
                session_id=self.sessions[alias], message_id=sent["message_id"]
            )[0]
            self.workforce.ack_message(
                session_id=self.sessions[alias],
                message_id=sent["message_id"],
                attempt_token=received["attempt_token"],
                handler="organization-template-upgrade-approval",
                result=decision,
            )
            message_ids.append(sent["message_id"])
        return self.workforce.organization_upgrade(
            session_id=self.sessions["delivery-manager"],
            template_id="enterprise-web-saas-14",
            template_version=2,
            command_id="upgrade-organization-v2",
            request_id=request_id,
            source_task_id=task["task_id"],
            approval_message_ids=message_ids,
        )

    def test_every_incumbent_confirms_then_version_switches_and_new_role_is_vacant(self):
        staged = self._initiate_upgrade()
        self.assertEqual(staged["status"], "SYNCING")
        self.assertEqual(staged["required_confirmations"], 14)

        results = []
        for alias, session_id in self.sessions.items():
            results.append(
                self.workforce.role_handbook_sync_template(
                    session_id=session_id,
                    command_id=f"sync-v2-{alias}",
                )
            )

        self.assertTrue(results[-1]["organization_committed"])
        status = self.workforce.organization_status()
        self.assertEqual(status["template_version"], 2)
        self.assertEqual(status["organization_version"], 2)
        self.assertEqual(status["missing_roles"], 1)
        added = next(slot for slot in status["slots"] if slot["alias"] == "integration-engineer")
        self.assertEqual(added["state"], "MISSING")
        self.assertIsNone(added["employee_id"])
        frontend = next(slot for slot in status["slots"] if slot["alias"] == "frontend-engineer")
        self.assertEqual(frontend["handbook_version"], 2)

    def test_removed_alias_is_rejected_as_incompatible(self):
        incompatible = copy.deepcopy(self.v2)
        incompatible["version"] = 3
        incompatible["roles"] = [
            role for role in incompatible["roles"] if role["alias"] != "backend-engineer"
        ]
        for batch in incompatible["batches"]:
            batch["aliases"] = [
                alias for alias in batch["aliases"] if alias != "backend-engineer"
            ]
        incompatible["default_ownership"] = [
            item for item in incompatible["default_ownership"]
            if item["owner_role"] != "backend-engineer"
        ]
        path = self.template_root / "enterprise-web-saas-14" / "v3.json"
        path.write_text(json.dumps(incompatible, ensure_ascii=False), encoding="utf-8")

        with self.assertRaises(WorkforceError) as raised:
            self.workforce._validate_organization_upgrade_compatibility(
                current_snapshot=self.v1,
                target_snapshot=incompatible,
            )
        self.assertEqual(raised.exception.code, "ORGANIZATION_UPGRADE_INCOMPATIBLE")

    def test_employee_replacement_invalidates_that_roles_prior_confirmation(self):
        self._initiate_upgrade()
        original = self.workforce.role_status("product-manager")["active_employee_id"]
        self.workforce.role_handbook_sync_template(
            session_id=self.sessions["product-manager"],
            command_id="sync-product-before-replacement",
        )
        replacement_session = "upgrade-product-manager-replacement"
        replacement = self.workforce.force_replace_for_test(
            self.workforce.role_status("product-manager")["role_id"],
            successor_session_id=replacement_session,
        )

        for alias, session_id in self.sessions.items():
            if alias == "product-manager":
                continue
            result = self.workforce.role_handbook_sync_template(
                session_id=session_id,
                command_id=f"sync-after-replacement-{alias}",
            )
        self.assertFalse(result["organization_committed"])
        self.assertEqual(self.workforce.organization_status()["status"], "UPGRADING")

        final = self.workforce.role_handbook_sync_template(
            session_id=replacement_session,
            command_id="sync-product-after-replacement",
        )
        self.assertTrue(final["organization_committed"])
        self.assertNotEqual(replacement["active_employee_id"], original)
        self.assertEqual(self.workforce.organization_status()["template_version"], 2)


if __name__ == "__main__":
    unittest.main()
