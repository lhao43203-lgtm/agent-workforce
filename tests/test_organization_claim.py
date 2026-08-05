from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from agent_workforce.service import Workforce, WorkforceError, content_hash


class OrganizationManualClaimTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        bootstrap = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-claim-tests",
            session_id="thread-controller",
        )
        self.controller_capability = bootstrap["session_capability"]
        self.slot = self.workforce.organization_status()["slots"][0]

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def test_ticket_and_claim_activate_one_real_employee_with_exact_acceptance(self):
        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=self.slot["slot_id"],
            command_id="ticket-first-slot",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id="thread-first-employee",
        )
        replayed_ticket = self.workforce.organization_onboarding_ticket(
            slot_id=self.slot["slot_id"],
            command_id="ticket-first-slot",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id="thread-first-employee",
        )

        claimed = self.workforce.claim_template_role(
            slot_id=self.slot["slot_id"],
            session_id="thread-first-employee",
            claim_token=replayed_ticket["claim_token"],
            session_capability=replayed_ticket["session_capability"],
            acceptance=replayed_ticket["acceptance"],
            command_id="claim-first-slot",
        )
        replayed_claim = self.workforce.claim_template_role(
            slot_id=self.slot["slot_id"],
            session_id="thread-first-employee",
            claim_token=replayed_ticket["claim_token"],
            session_capability=replayed_ticket["session_capability"],
            acceptance=replayed_ticket["acceptance"],
            command_id="claim-first-slot",
        )

        self.assertEqual(ticket["employee_id"], replayed_ticket["employee_id"])
        self.assertNotEqual(ticket["claim_token"], replayed_ticket["claim_token"])
        self.assertNotEqual(ticket["session_capability"], replayed_ticket["session_capability"])
        self.assertEqual(claimed, replayed_claim)
        self.assertRegex(ticket["claim_token"], r"^claim_[0-9a-f]{32}$")
        self.assertRegex(ticket["session_capability"], r"^session_[0-9a-f]{32}$")
        self.assertEqual(set(ticket["acceptance"]), {
            "organization_id",
            "template_id",
            "template_version",
            "template_hash",
            "slot_id",
            "role_id",
            "handbook_version",
            "handbook_hash",
            "agents_section_hash",
        })
        self.assertEqual(claimed["role_id"], self.slot["role_id"])
        self.assertEqual(claimed["status"], "ACTIVE")
        self.assertEqual(claimed["generation_no"], 1)
        self.assertEqual(claimed["routing_epoch"], 1)
        self.assertNotIn("session_capability", claimed)
        connection = self.workforce.database.connection
        self.assertEqual(connection.execute("SELECT COUNT(*) FROM employees").fetchone()[0], 1)
        self.assertEqual(connection.execute(
            "SELECT COUNT(*) FROM employees WHERE role_id = ? AND status = 'ACTIVE'",
            (self.slot["role_id"],),
        ).fetchone()[0], 1)
        status = self.workforce.organization_status()
        current = next(item for item in status["slots"] if item["slot_id"] == self.slot["slot_id"])
        self.assertEqual(current["state"], "ACTIVE")
        self.assertEqual(current["employee_id"], claimed["employee_id"])

    def test_ticket_is_single_winner_and_later_batches_remain_locked(self):
        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=self.slot["slot_id"],
            command_id="ticket-winner",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id="thread-winner",
        )
        batch_two = next(
            slot for slot in self.workforce.organization_status()["slots"] if slot["batch"] == 2
        )

        with self.assertRaises(WorkforceError) as competing:
            self.workforce.organization_onboarding_ticket(
                slot_id=self.slot["slot_id"],
                command_id="ticket-loser",
                issuer_session_id="thread-controller",
                issuer_session_capability=self.controller_capability,
                target_session_id="thread-loser",
            )
        with self.assertRaises(WorkforceError) as locked:
            self.workforce.organization_onboarding_ticket(
                slot_id=batch_two["slot_id"],
                command_id="ticket-batch-two-too-early",
                issuer_session_id="thread-controller",
                issuer_session_capability=self.controller_capability,
                target_session_id="thread-batch-two",
            )
        with self.assertRaises(WorkforceError) as changed_replay:
            self.workforce.organization_onboarding_ticket(
                slot_id=batch_two["slot_id"],
                command_id="ticket-winner",
                issuer_session_id="thread-controller",
                issuer_session_capability=self.controller_capability,
                target_session_id="thread-winner",
            )

        self.assertEqual(competing.exception.code, "ORGANIZATION_ONBOARDING_IN_PROGRESS")
        self.assertEqual(locked.exception.code, "ORGANIZATION_BATCH_LOCKED")
        self.assertEqual(changed_replay.exception.code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(ticket["slot_id"], self.slot["slot_id"])

    def test_claim_rejects_wrong_token_capability_acceptance_and_session(self):
        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=self.slot["slot_id"],
            command_id="ticket-fenced",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id="thread-fenced",
        )

        cases = [
            ("thread-fenced", "claim_wrong", ticket["session_capability"], ticket["acceptance"], "INVALID_CLAIM_TOKEN"),
            ("thread-fenced", ticket["claim_token"], "session_wrong", ticket["acceptance"], "INVALID_SESSION_CAPABILITY"),
            ("thread-other", ticket["claim_token"], ticket["session_capability"], ticket["acceptance"], "ORGANIZATION_CLAIM_SESSION_MISMATCH"),
            (
                "thread-fenced",
                ticket["claim_token"],
                ticket["session_capability"],
                {**ticket["acceptance"], "template_hash": "0" * 64},
                "ORGANIZATION_CLAIM_MISMATCH",
            ),
        ]
        for index, (session_id, token, capability, acceptance, expected_code) in enumerate(cases):
            with self.subTest(expected_code=expected_code):
                with self.assertRaises(WorkforceError) as raised:
                    self.workforce.claim_template_role(
                        slot_id=self.slot["slot_id"],
                        session_id=session_id,
                        claim_token=token,
                        session_capability=capability,
                        acceptance=acceptance,
                        command_id=f"invalid-claim-{index}",
                    )
                self.assertEqual(raised.exception.code, expected_code)
        self.assertEqual(
            self.workforce.database.connection.execute(
                "SELECT COUNT(*) FROM employees WHERE status = 'ACTIVE'"
            ).fetchone()[0],
            0,
        )

    def test_ticket_rejects_non_controller_and_never_persists_plaintext_secrets(self):
        with self.assertRaises(WorkforceError) as unauthorized:
            self.workforce.organization_onboarding_ticket(
                slot_id=self.slot["slot_id"],
                command_id="attacker-ticket",
                issuer_session_id="attacker-thread",
                issuer_session_capability=self.controller_capability,
                target_session_id="attacker-target",
            )
        self.assertEqual(unauthorized.exception.code, "ORGANIZATION_CONTROLLER_REQUIRED")

        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=self.slot["slot_id"],
            command_id="safe-ticket",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id="safe-target",
        )
        database_text = "\n".join(
            str(value)
            for row in self.workforce.database.connection.execute(
                "SELECT result_json FROM organization_command_results"
            )
            for value in row
        )
        self.assertNotIn(ticket["claim_token"], database_text)
        self.assertNotIn(ticket["session_capability"], database_text)
        self.assertNotIn(self.controller_capability, database_text)

    def test_controller_session_id_alone_cannot_issue_a_ticket(self):
        for capability in (None, "session_wrong"):
            with self.subTest(capability=capability):
                with self.assertRaises(WorkforceError) as raised:
                    self.workforce.organization_onboarding_ticket(
                        slot_id=self.slot["slot_id"],
                        command_id=f"spoofed-controller-{capability}",
                        issuer_session_id="thread-controller",
                        issuer_session_capability=capability,
                        target_session_id=f"spoofed-target-{capability}",
                    )
                self.assertIn(
                    raised.exception.code,
                    {"SESSION_CAPABILITY_REQUIRED", "INVALID_SESSION_CAPABILITY"},
                )

    def test_exact_bootstrap_replay_rotates_and_recovers_the_controller_capability(self):
        unauthenticated_replay = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-claim-tests",
            session_id="thread-controller",
        )
        saved_hash = self.workforce.database.connection.execute(
            "SELECT value_json FROM project_settings WHERE key = 'organization_controller_session_capability_hash'"
        ).fetchone()["value_json"]

        self.assertNotIn("session_capability", unauthenticated_replay)
        self.assertIn(content_hash(self.controller_capability), saved_hash)
        self.assertEqual(
            self.workforce.count_audit_events("ORGANIZATION_CONTROLLER_CAPABILITY_ROTATED"),
            0,
        )

        replay = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-claim-tests",
            session_id="thread-controller",
            controller_session_capability=self.controller_capability,
        )

        self.assertRegex(replay["session_capability"], r"^session_[0-9a-f]{32}$")
        self.assertNotEqual(replay["session_capability"], self.controller_capability)
        with self.assertRaises(WorkforceError) as old_capability:
            self.workforce.organization_onboarding_ticket(
                slot_id=self.slot["slot_id"],
                command_id="ticket-with-rotated-controller-capability",
                issuer_session_id="thread-controller",
                issuer_session_capability=self.controller_capability,
                target_session_id="rotated-controller-old-target",
            )
        self.assertEqual(old_capability.exception.code, "INVALID_SESSION_CAPABILITY")

        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=self.slot["slot_id"],
            command_id="ticket-with-recovered-controller-capability",
            issuer_session_id="thread-controller",
            issuer_session_capability=replay["session_capability"],
            target_session_id="rotated-controller-new-target",
        )
        self.assertEqual(ticket["slot_id"], self.slot["slot_id"])
        self.workforce.database.connection.execute("PRAGMA wal_checkpoint(FULL)")
        database_bytes = b"".join(
            path.read_bytes()
            for path in (
                self.project / ".agent-workforce" / "workforce.sqlite3",
                self.project / ".agent-workforce" / "workforce.sqlite3-wal",
            )
            if path.exists()
        )
        self.assertNotIn(self.controller_capability.encode(), database_bytes)
        self.assertNotIn(replay["session_capability"].encode(), database_bytes)

    def test_pre_generated_controller_capability_recovers_a_lost_first_response(self):
        recovery_project = self.project / "response-loss-recovery"
        recovery = Workforce(recovery_project)
        pre_generated = "session_00000000000040008000000000000001"
        try:
            recovery.initialize(mode="fallback")
            recovery.organization_bootstrap(
                template_id="enterprise-web-saas-14",
                template_version=1,
                command_id="bootstrap-response-loss",
                session_id="response-loss-controller",
                controller_session_capability=pre_generated,
            )

            recovered = recovery.organization_bootstrap(
                template_id="enterprise-web-saas-14",
                template_version=1,
                command_id="bootstrap-response-loss",
                session_id="response-loss-controller",
                controller_session_capability=pre_generated,
            )

            self.assertRegex(recovered["session_capability"], r"^session_[0-9a-f]{32}$")
            self.assertNotEqual(recovered["session_capability"], pre_generated)
            recovery.database.connection.execute("PRAGMA wal_checkpoint(FULL)")
            database_bytes = b"".join(
                path.read_bytes()
                for path in (
                    recovery_project / ".agent-workforce" / "workforce.sqlite3",
                    recovery_project / ".agent-workforce" / "workforce.sqlite3-wal",
                )
                if path.exists()
            )
            self.assertNotIn(pre_generated.encode(), database_bytes)
            self.assertNotIn(recovered["session_capability"].encode(), database_bytes)
        finally:
            recovery.close()

    def test_active_delivery_manager_may_issue_a_fallback_ticket(self):
        delivery_slot = next(
            slot
            for slot in self.workforce.organization_status()["slots"]
            if slot["alias"] == "delivery-manager"
        )
        target_slot = next(
            slot
            for slot in self.workforce.organization_status()["slots"]
            if slot["batch"] == 1 and slot["alias"] != "delivery-manager"
        )
        delivery_ticket = self.workforce.organization_onboarding_ticket(
            slot_id=delivery_slot["slot_id"],
            command_id="ticket-delivery-manager",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id="thread-delivery-manager",
        )
        self.workforce.claim_template_role(
            slot_id=delivery_slot["slot_id"],
            session_id="thread-delivery-manager",
            claim_token=delivery_ticket["claim_token"],
            session_capability=delivery_ticket["session_capability"],
            acceptance=delivery_ticket["acceptance"],
            command_id="claim-delivery-manager",
        )
        replacement = self.workforce.force_replace_for_test(
            delivery_slot["role_id"],
            successor_session_id="thread-delivery-successor",
        )

        with self.assertRaises(WorkforceError) as retired_issuer:
            self.workforce.organization_onboarding_ticket(
                slot_id=target_slot["slot_id"],
                command_id="ticket-issued-by-retired-delivery-manager",
                issuer_session_id="thread-delivery-manager",
                issuer_session_capability=delivery_ticket["session_capability"],
                target_session_id="thread-retired-delegated-role",
            )
        self.assertEqual(retired_issuer.exception.code, "STALE_EMPLOYEE")

        delegated = self.workforce.organization_onboarding_ticket(
            slot_id=target_slot["slot_id"],
            command_id="ticket-issued-by-delivery-manager",
            issuer_session_id="thread-delivery-successor",
            issuer_session_capability=replacement["session_capability"],
            target_session_id="thread-delegated-role",
        )

        self.assertEqual(delegated["slot_id"], target_slot["slot_id"])
        self.assertEqual(delegated["role_id"], target_slot["role_id"])

    def test_expired_manual_ticket_is_atomically_reclaimed_and_old_credentials_are_fenced(self):
        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=self.slot["slot_id"],
            command_id="expiring-manual-ticket",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id="expired-manual-target",
        )
        connection = self.workforce.database.connection
        connection.execute(
            "UPDATE organization_onboarding_jobs SET ticket_expires_at = '2000-01-01T00:00:00.000000Z' WHERE slot_id = ?",
            (self.slot["slot_id"],),
        )

        reconciled = self.workforce.reconcile()

        employee = connection.execute(
            "SELECT status FROM employees WHERE employee_id = ?", (ticket["employee_id"],)
        ).fetchone()
        session = connection.execute(
            "SELECT status, claim_token_hash, session_capability_hash FROM employee_sessions WHERE employee_id = ?",
            (ticket["employee_id"],),
        ).fetchone()
        slot = connection.execute(
            "SELECT status FROM organization_slots WHERE slot_id = ?", (self.slot["slot_id"],)
        ).fetchone()
        job = connection.execute(
            "SELECT status, claim_token_hash, candidate_employee_id, candidate_session_id, ticket_expires_at FROM organization_onboarding_jobs WHERE slot_id = ?",
            (self.slot["slot_id"],),
        ).fetchone()
        self.assertEqual(employee["status"], "FAILED")
        self.assertEqual(session["status"], "FAILED")
        self.assertIsNone(session["claim_token_hash"])
        self.assertIsNone(session["session_capability_hash"])
        self.assertEqual(slot["status"], "MISSING")
        self.assertEqual(job["status"], "WAITING_MANUAL")
        self.assertIsNone(job["claim_token_hash"])
        self.assertIsNone(job["candidate_employee_id"])
        self.assertIsNone(job["candidate_session_id"])
        self.assertIsNone(job["ticket_expires_at"])
        self.assertIn(self.slot["slot_id"], reconciled["reclaimed_organization_slots"])
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM outbox_actions WHERE action_type = 'ARCHIVE_CANDIDATE' AND aggregate_id = ? AND status = 'PENDING'",
                (ticket["employee_id"],),
            ).fetchone()[0],
            1,
        )

        with self.assertRaises(WorkforceError) as stale_claim:
            self.workforce.claim_template_role(
                slot_id=self.slot["slot_id"],
                session_id="expired-manual-target",
                claim_token=ticket["claim_token"],
                session_capability=ticket["session_capability"],
                acceptance=ticket["acceptance"],
                command_id="stale-expired-claim",
            )
        self.assertEqual(stale_claim.exception.code, "ORGANIZATION_CLAIM_SESSION_MISMATCH")

        with self.assertRaises(WorkforceError) as old_replay:
            self.workforce.organization_onboarding_ticket(
                slot_id=self.slot["slot_id"],
                command_id="expiring-manual-ticket",
                issuer_session_id="thread-controller",
                issuer_session_capability=self.controller_capability,
                target_session_id="expired-manual-target",
            )
        self.assertEqual(old_replay.exception.code, "ONE_TIME_TICKET_ALREADY_USED")

        replacement = self.workforce.organization_onboarding_ticket(
            slot_id=self.slot["slot_id"],
            command_id="replacement-manual-ticket",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id="replacement-manual-target",
        )
        self.assertNotEqual(replacement["employee_id"], ticket["employee_id"])
        self.assertNotEqual(replacement["claim_token"], ticket["claim_token"])


if __name__ == "__main__":
    unittest.main()
