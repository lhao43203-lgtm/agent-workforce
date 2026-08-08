from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_workforce.service as service_module
from agent_workforce.organization import TemplateRepository
from agent_workforce.service import Workforce, WorkforceError, content_hash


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
        self.v2 = json.loads((target / "v2.json").read_text(encoding="utf-8"))
        self.workforce = Workforce(self.project, template_root=self.template_root)
        self.workforce.initialize(mode="fallback")
        bootstrap = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-upgrade",
            session_id="organization-controller",
        )
        self.controller_capability = bootstrap["session_capability"]
        self.sessions: dict[str, str] = {}
        for slot in self.workforce.organization_status()["slots"]:
            session_id = f"upgrade-{slot['alias']}"
            ticket = self.workforce.organization_onboarding_ticket(
                slot_id=slot["slot_id"],
                command_id=f"upgrade-ticket-{slot['alias']}",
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
                command_id=f"upgrade-claim-{slot['alias']}",
            )
            self.sessions[slot["alias"]] = session_id
        self.incumbent_identities = {
            slot["alias"]: {
                "role_id": slot["role_id"],
                "employee_id": slot["employee_id"],
                "routing_epoch": self.workforce.role_status(slot["role_id"])["routing_epoch"],
            }
            for slot in self.workforce.organization_status()["slots"]
        }

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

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

    def _finalize_current_ownership(
        self, ownership: list[dict] | None = None
    ) -> dict:
        if ownership is None:
            ownership = self.workforce.organization_status()["ownership"]["entries"]
        task = self.workforce.create_task(
            session_id=self.sessions["solution-architect"],
            objective="Finalize v1 ownership before upgrading",
            acceptance_criteria=["Platform and security approve the exact ownership hash"],
            status="IN_PROGRESS",
        )
        request_id = "upgrade-test-finalize-v1-ownership"
        target_hash = content_hash(ownership)
        message_ids: list[str] = []
        for alias in ("platform-engineer", "security-engineer"):
            decision = {
                "request_id": request_id,
                "source_task_id": task["task_id"],
                "target_hash": target_hash,
                "decision": "APPROVED",
                "evidence": [f"{alias} approved the exact v1 ownership hash"],
            }
            sent = self.workforce.send_message(
                session_id=self.sessions["solution-architect"],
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
                handler="organization-ownership-approval",
                result=decision,
            )
            message_ids.append(sent["message_id"])
        return self.workforce.organization_ownership_finalize(
            session_id=self.sessions["solution-architect"],
            command_id="upgrade-test-finalize-v1-ownership",
            request_id=request_id,
            adr_task_id=task["task_id"],
            ownership=ownership,
            approval_message_ids=message_ids,
        )

    def test_upgrade_preserves_final_custom_ownership_and_appends_new_role(self):
        custom_ownership = json.loads(
            json.dumps(
                self.workforce.organization_status()["ownership"]["entries"],
                ensure_ascii=False,
            )
        )
        frontend = next(
            entry
            for entry in custom_ownership
            if entry["owner_role"] == "frontend-engineer"
        )
        frontend["paths"] = [
            "apps/customer-portal/**",
            "packages/acme-design-system/**",
        ]
        finalized = self._finalize_current_ownership(custom_ownership)
        self.assertEqual(finalized["status"], "FINAL")

        self._initiate_upgrade()
        for alias, session_id in self.sessions.items():
            self.workforce.role_handbook_sync_template(
                session_id=session_id,
                command_id=f"custom-ownership-sync-v2-{alias}",
            )

        status = self.workforce.organization_status()
        added_default = next(
            entry
            for entry in self.v2["default_ownership"]
            if entry["owner_role"] == "engineering-orchestrator"
        )
        self.assertEqual(status["ownership"]["status"], "DRAFT")
        self.assertEqual(
            status["ownership"]["revision"], finalized["revision"] + 1
        )
        self.assertEqual(status["ownership"]["entries"][:-1], custom_ownership)
        self.assertEqual(status["ownership"]["entries"][-1], added_default)

    def test_upgrade_rejects_new_role_ownership_conflict_before_staging(self):
        custom_ownership = json.loads(
            json.dumps(
                self.workforce.organization_status()["ownership"]["entries"],
                ensure_ascii=False,
            )
        )
        frontend = next(
            entry
            for entry in custom_ownership
            if entry["owner_role"] == "frontend-engineer"
        )
        frontend["paths"].append("capabilities/**")
        self.assertEqual(self._finalize_current_ownership(custom_ownership)["status"], "FINAL")
        before = self.workforce.organization_status()

        with self.assertRaises(WorkforceError) as raised:
            self._initiate_upgrade()

        self.assertEqual(raised.exception.code, "ORGANIZATION_OWNERSHIP_CONFLICT")
        self.assertIn("frontend-engineer", raised.exception.message)
        self.assertIn("engineering-orchestrator", raised.exception.message)
        after = self.workforce.organization_status()
        self.assertEqual(after["status"], "ACTIVE")
        self.assertEqual(after["template_version"], 1)
        self.assertEqual(after["organization_version"], 1)
        self.assertIsNone(after["upgrade"])
        self.assertEqual(after["ownership"], before["ownership"])
        connection = self.workforce.database.connection
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM organization_versions WHERE status = 'STAGED'"
            ).fetchone()[0],
            0,
        )
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM organization_upgrades").fetchone()[0],
            0,
        )

    def test_every_incumbent_confirms_then_version_switches_and_new_role_is_vacant(self):
        self.assertEqual(self._finalize_current_ownership()["status"], "FINAL")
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
        self.assertEqual(status["ownership"]["status"], "DRAFT")
        self.assertEqual(status["ownership"]["revision"], 2)
        self.assertIn(
            {
                "owner_role": "engineering-orchestrator",
                "paths": ["capabilities/**", "graphify-out/**"],
            },
            status["ownership"]["entries"],
        )
        self.assertEqual(len(status["slots"]), 15)
        for alias, identity in self.incumbent_identities.items():
            current = next(slot for slot in status["slots"] if slot["alias"] == alias)
            self.assertEqual(current["role_id"], identity["role_id"])
            self.assertEqual(current["employee_id"], identity["employee_id"])
            self.assertEqual(
                self.workforce.role_status(current["role_id"])["routing_epoch"],
                identity["routing_epoch"],
            )
        added = next(
            slot for slot in status["slots"] if slot["alias"] == "engineering-orchestrator"
        )
        self.assertEqual(added["batch"], 1)
        self.assertEqual(added["state"], "MISSING")
        self.assertIsNone(added["employee_id"])
        frontend = next(slot for slot in status["slots"] if slot["alias"] == "frontend-engineer")
        self.assertEqual(frontend["handbook_version"], 2)
        delivery_handbook = json.loads(
            self.workforce.database.connection.execute(
                """
                SELECT handbook.body_json
                FROM handbook_versions AS handbook
                JOIN roles AS role ON role.role_id = handbook.role_id
                WHERE role.alias = 'delivery-manager' AND handbook.version = 2
                """
            ).fetchone()[0]
        )
        self.assertEqual(
            delivery_handbook["template_provenance"]["organization_role_count"],
            15,
        )
        self.assertIn("十五个岗位", delivery_handbook["mission"])
        self.assertNotIn("十四个岗位", delivery_handbook["mission"])

    def test_removed_alias_is_rejected_as_incompatible(self):
        incompatible = json.loads(json.dumps(self.v2, ensure_ascii=False))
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

    def test_final_sync_file_failure_reconcile_uses_exact_prior_agents_cas(self):
        staged = self._initiate_upgrade()
        aliases = list(self.sessions)
        final_alias = aliases[-1]
        for alias in aliases[:-1]:
            self.workforce.role_handbook_sync_template(
                session_id=self.sessions[alias], command_id=f"recovery-sync-{alias}"
            )
        agents_path = self.project / "AGENTS.md"
        prior_agents = agents_path.read_bytes()
        real_write = service_module.atomic_write_text
        write_calls = 0

        def fail_first_publication(path, text, **kwargs):
            nonlocal write_calls
            write_calls += 1
            if write_calls == 1:
                raise OSError("injected upgrade publication failure")
            return real_write(path, text, **kwargs)

        final_command = f"recovery-sync-{final_alias}"
        with patch.object(
            service_module, "atomic_write_text", side_effect=fail_first_publication
        ):
            with self.assertRaisesRegex(OSError, "upgrade publication"):
                self.workforce.role_handbook_sync_template(
                    session_id=self.sessions[final_alias], command_id=final_command
                )

        connection = self.workforce.database.connection
        status = self.workforce.organization_status()
        self.assertEqual(status["organization_version"], 2)
        self.assertEqual(status["template_version"], 2)
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM organization_versions WHERE status = 'ACTIVE'"
            ).fetchone()[0],
            1,
        )
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM organization_upgrades WHERE upgrade_id = ? AND status = 'COMMITTED'",
                (staged["upgrade_id"],),
            ).fetchone()[0],
            1,
        )
        self.assertEqual(agents_path.read_bytes(), prior_agents)

        manually_changed = prior_agents + b"\n# concurrent manual edit\n"
        agents_path.write_bytes(manually_changed)
        blocked = self.workforce.reconcile()
        self.assertIn(
            "AGENTS_POLICY_CONCURRENT_MODIFICATION",
            {item.get("code") for item in blocked["errors"]},
        )
        self.assertEqual(agents_path.read_bytes(), manually_changed)

        agents_path.write_bytes(prior_agents)
        recovered = self.workforce.reconcile()
        self.assertEqual(recovered["organization_derived_file_issues"], [])
        self.assertIn("AGENTS.md", recovered["repaired_organization_files"])
        self.assertIn("version=2", agents_path.read_text(encoding="utf-8"))
        doctor = self.workforce.doctor()
        self.assertEqual(doctor["database_status"], "PASS")
        self.assertEqual(doctor["organization_derived_file_issues"], [])
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM organization_versions WHERE organization_id = ?",
                (status["organization_id"],),
            ).fetchone()[0],
            2,
        )

    def test_final_sync_response_interruption_replays_without_second_cutover(self):
        staged = self._initiate_upgrade()
        aliases = list(self.sessions)
        final_alias = aliases[-1]
        for alias in aliases[:-1]:
            self.workforce.role_handbook_sync_template(
                session_id=self.sessions[alias], command_id=f"response-sync-{alias}"
            )
        final_command = f"response-sync-{final_alias}"

        with patch.object(
            self.workforce,
            "render_views",
            side_effect=OSError("injected response interruption"),
        ):
            with self.assertRaisesRegex(OSError, "response interruption"):
                self.workforce.role_handbook_sync_template(
                    session_id=self.sessions[final_alias], command_id=final_command
                )

        connection = self.workforce.database.connection
        before = self.workforce.organization_status()
        self.assertEqual(before["organization_version"], 2)
        replay = self.workforce.role_handbook_sync_template(
            session_id=self.sessions[final_alias], command_id=final_command
        )

        self.assertTrue(replay["organization_committed"])
        self.assertEqual(replay["upgrade_id"], staged["upgrade_id"])
        self.assertEqual(self.workforce.organization_status()["organization_version"], 2)
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM organization_versions WHERE organization_id = ?",
                (before["organization_id"],),
            ).fetchone()[0],
            2,
        )
        self.assertEqual(
            connection.execute(
                """
                SELECT COUNT(*) FROM organization_command_results
                WHERE scope_id = ? AND command_id = ?
                """,
                (before["organization_id"], final_command),
            ).fetchone()[0],
            1,
        )
        doctor = self.workforce.doctor()
        self.assertEqual(doctor["database_status"], "PASS")
        self.assertEqual(doctor["organization_derived_file_issues"], [])


class OrganizationV2ToV3UpgradeTests(unittest.TestCase):
    def test_active_v2_to_v3_preserves_all_identities_final_ownership_and_row_counts(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            template_root = project / "template-repository"
            source = PLUGIN_ROOT / "templates" / "enterprise-web-saas-14"
            target = template_root / "enterprise-web-saas-14"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(source, target)
            workforce = Workforce(project, template_root=template_root)
            workforce.initialize(mode="fallback")
            try:
                bootstrap = workforce.organization_bootstrap(
                    template_id="enterprise-web-saas-14",
                    template_version=2,
                    command_id="bootstrap-v2-for-v3-upgrade",
                    session_id="v2-v3-controller",
                )
                sessions: dict[str, str] = {}
                for slot in workforce.organization_status()["slots"]:
                    session_id = f"v2-v3-{slot['alias']}"
                    ticket = workforce.organization_onboarding_ticket(
                        slot_id=slot["slot_id"],
                        command_id=f"v2-v3-ticket-{slot['alias']}",
                        issuer_session_id="v2-v3-controller",
                        issuer_session_capability=bootstrap["session_capability"],
                        target_session_id=session_id,
                    )
                    workforce.claim_template_role(
                        slot_id=slot["slot_id"],
                        session_id=session_id,
                        claim_token=ticket["claim_token"],
                        session_capability=ticket["session_capability"],
                        acceptance=ticket["acceptance"],
                        command_id=f"v2-v3-claim-{slot['alias']}",
                    )
                    sessions[slot["alias"]] = session_id

                custom_ownership = json.loads(
                    json.dumps(
                        workforce.organization_status()["ownership"]["entries"],
                        ensure_ascii=False,
                    )
                )
                frontend = next(
                    item
                    for item in custom_ownership
                    if item["owner_role"] == "frontend-engineer"
                )
                frontend["paths"] = [
                    "apps/customer-console/**",
                    "packages/customer-ui/**",
                ]
                ownership_task = workforce.create_task(
                    session_id=sessions["solution-architect"],
                    objective="Finalize custom v2 ownership before v3 upgrade",
                    acceptance_criteria=["Exact custom ownership receives both approvals"],
                    status="IN_PROGRESS",
                )
                ownership_request = "v2-v3-final-ownership"
                ownership_hash = content_hash(custom_ownership)
                ownership_approvals: list[str] = []
                for alias in ("platform-engineer", "security-engineer"):
                    decision = {
                        "request_id": ownership_request,
                        "source_task_id": ownership_task["task_id"],
                        "target_hash": ownership_hash,
                        "decision": "APPROVED",
                        "evidence": [f"{alias} approved custom v2 ownership"],
                    }
                    sent = workforce.send_message(
                        session_id=sessions["solution-architect"],
                        recipient=alias,
                        body=json.dumps(decision, ensure_ascii=False),
                        idempotency_key=f"{ownership_request}:{alias}",
                        task_id=ownership_task["task_id"],
                    )
                    received = workforce.receive_messages(
                        session_id=sessions[alias],
                        message_id=sent["message_id"],
                    )[0]
                    workforce.ack_message(
                        session_id=sessions[alias],
                        message_id=sent["message_id"],
                        attempt_token=received["attempt_token"],
                        handler="v2-v3-ownership-approval",
                        result=decision,
                    )
                    ownership_approvals.append(sent["message_id"])
                finalized = workforce.organization_ownership_finalize(
                    session_id=sessions["solution-architect"],
                    command_id="v2-v3-finalize-custom-ownership",
                    request_id=ownership_request,
                    adr_task_id=ownership_task["task_id"],
                    ownership=custom_ownership,
                    approval_message_ids=ownership_approvals,
                )
                self.assertEqual(finalized["status"], "FINAL")

                before = workforce.organization_status()
                connection = workforce.database.connection
                identities_before = {
                    slot["alias"]: {
                        "slot_id": slot["slot_id"],
                        "role_id": slot["role_id"],
                        "employee_id": slot["employee_id"],
                        "routing_epoch": slot["routing_epoch"],
                    }
                    for slot in before["slots"]
                }
                counts_before = {
                    "roles": connection.execute("SELECT COUNT(*) FROM roles").fetchone()[0],
                    "slots": connection.execute(
                        "SELECT COUNT(*) FROM organization_slots"
                    ).fetchone()[0],
                    "jobs": connection.execute(
                        "SELECT COUNT(*) FROM organization_onboarding_jobs"
                    ).fetchone()[0],
                    "employees": connection.execute(
                        "SELECT COUNT(*) FROM employees"
                    ).fetchone()[0],
                }
                ownership_row_before = dict(
                    connection.execute(
                        """
                        SELECT revision, status, content_hash, body_json
                        FROM organization_ownership_policies
                        WHERE organization_id = ? AND revision = ?
                        """,
                        (before["organization_id"], before["ownership"]["revision"]),
                    ).fetchone()
                )
                ownership_bytes_before = ownership_row_before["body_json"].encode("utf-8")

                upgrade_task = workforce.create_task(
                    session_id=sessions["delivery-manager"],
                    objective="Upgrade active v2 organization to v3",
                    acceptance_criteria=["All 15 incumbents confirm the exact v3 hash"],
                    status="IN_PROGRESS",
                )
                target_hash = TemplateRepository(template_root).load(
                    "enterprise-web-saas-14", 3
                ).template_hash
                upgrade_request = "v2-v3-template-upgrade"
                upgrade_approvals: list[str] = []
                for alias in (
                    "product-manager",
                    "solution-architect",
                    "compliance-auditor",
                ):
                    decision = {
                        "request_id": upgrade_request,
                        "source_task_id": upgrade_task["task_id"],
                        "target_hash": target_hash,
                        "decision": "APPROVED",
                        "evidence": [f"{alias} approved exact v3 hash"],
                    }
                    sent = workforce.send_message(
                        session_id=sessions["delivery-manager"],
                        recipient=alias,
                        body=json.dumps(decision, ensure_ascii=False),
                        idempotency_key=f"{upgrade_request}:{alias}",
                        task_id=upgrade_task["task_id"],
                    )
                    received = workforce.receive_messages(
                        session_id=sessions[alias],
                        message_id=sent["message_id"],
                    )[0]
                    workforce.ack_message(
                        session_id=sessions[alias],
                        message_id=sent["message_id"],
                        attempt_token=received["attempt_token"],
                        handler="v2-v3-template-approval",
                        result=decision,
                    )
                    upgrade_approvals.append(sent["message_id"])
                workforce.organization_upgrade(
                    session_id=sessions["delivery-manager"],
                    template_id="enterprise-web-saas-14",
                    template_version=3,
                    command_id="stage-v2-v3-upgrade",
                    request_id=upgrade_request,
                    source_task_id=upgrade_task["task_id"],
                    approval_message_ids=upgrade_approvals,
                )

                staged = workforce.organization_status()
                self.assertEqual(staged["status"], "UPGRADING")
                self.assertEqual(staged["template_version"], 2)
                self.assertNotIn("runtime_policy", staged)
                aliases = list(sessions)
                for alias in aliases[:-1]:
                    result = workforce.role_handbook_sync_template(
                        session_id=sessions[alias],
                        command_id=f"v2-v3-sync-{alias}",
                    )
                    self.assertFalse(result["organization_committed"])
                    self.assertEqual(workforce.organization_status()["template_version"], 2)
                final = workforce.role_handbook_sync_template(
                    session_id=sessions[aliases[-1]],
                    command_id=f"v2-v3-sync-{aliases[-1]}",
                )
                self.assertTrue(final["organization_committed"])

                after = workforce.organization_status()
                identities_after = {
                    slot["alias"]: {
                        "slot_id": slot["slot_id"],
                        "role_id": slot["role_id"],
                        "employee_id": slot["employee_id"],
                        "routing_epoch": slot["routing_epoch"],
                    }
                    for slot in after["slots"]
                }
                counts_after = {
                    "roles": connection.execute("SELECT COUNT(*) FROM roles").fetchone()[0],
                    "slots": connection.execute(
                        "SELECT COUNT(*) FROM organization_slots"
                    ).fetchone()[0],
                    "jobs": connection.execute(
                        "SELECT COUNT(*) FROM organization_onboarding_jobs"
                    ).fetchone()[0],
                    "employees": connection.execute(
                        "SELECT COUNT(*) FROM employees"
                    ).fetchone()[0],
                }
                ownership_row_after = dict(
                    connection.execute(
                        """
                        SELECT revision, status, content_hash, body_json
                        FROM organization_ownership_policies
                        WHERE organization_id = ? AND revision = ?
                        """,
                        (after["organization_id"], after["ownership"]["revision"]),
                    ).fetchone()
                )

                self.assertEqual(after["status"], "ACTIVE")
                self.assertEqual(after["template_version"], 3)
                self.assertEqual(after["missing_roles"], 0)
                self.assertEqual(len(after["slots"]), 15)
                self.assertEqual(identities_after, identities_before)
                self.assertEqual(counts_before, counts_after)
                self.assertEqual(counts_after, {"roles": 15, "slots": 15, "jobs": 15, "employees": 15})
                self.assertEqual(after["ownership"]["status"], "FINAL")
                self.assertEqual(after["ownership"]["revision"], before["ownership"]["revision"])
                self.assertEqual(after["ownership"]["hash"], before["ownership"]["hash"])
                self.assertEqual(after["ownership"]["entries"], before["ownership"]["entries"])
                self.assertEqual(ownership_row_after, ownership_row_before)
                self.assertEqual(
                    ownership_row_after["body_json"].encode("utf-8"),
                    ownership_bytes_before,
                )
                self.assertEqual(
                    after["runtime_policy"]["controller"],
                    {"model": "gpt-5.6-sol", "effort": "ultra"},
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM organization_slots WHERE status = 'ACTIVE'"
                    ).fetchone()[0],
                    15,
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM organization_onboarding_jobs WHERE status = 'ACTIVE'"
                    ).fetchone()[0],
                    15,
                )
            finally:
                workforce.close()


if __name__ == "__main__":
    unittest.main()
