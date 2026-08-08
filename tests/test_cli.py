from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_workforce.cli import main
from agent_workforce.service import Workforce


class WorkforceCliTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.session_capabilities: dict[str, str] = {}

    def tearDown(self):
        self.temp_dir.cleanup()

    def run_cli(
        self,
        *arguments: str,
        body: object | None = None,
        raw_body: str | None = None,
        environment: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, object], str]:
        stdin = io.StringIO(
            raw_body if raw_body is not None else json.dumps({} if body is None else body)
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        command_environment = dict(environment or {})
        session_id = command_environment.get("CODEX_THREAD_ID") or command_environment.get(
            "CODEX_SESSION_ID"
        )
        if (
            session_id
            and "AGENT_WORKFORCE_SESSION_CAPABILITY" not in command_environment
            and session_id in self.session_capabilities
        ):
            command_environment["AGENT_WORKFORCE_SESSION_CAPABILITY"] = (
                self.session_capabilities[session_id]
            )
        exit_code = main(
            ["--project-root", str(self.project), *arguments],
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            environ=command_environment,
        )
        output = stdout.getvalue() or stderr.getvalue()
        envelope = json.loads(output)
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if (
            session_id
            and isinstance(data, dict)
            and isinstance(data.get("session_capability"), str)
        ):
            self.session_capabilities[session_id] = data["session_capability"]
        return exit_code, envelope, stderr.getvalue()

    def initialize(self) -> None:
        exit_code, envelope, _ = self.run_cli("init", body={"mode": "fallback"})
        self.assertEqual(exit_code, 0)
        self.assertEqual(set(envelope), {"ok", "code", "data", "nextActions"})
        self.assertTrue(envelope["ok"])
        self.assertEqual(envelope["code"], "INITIALIZED")

    def register_role(self, alias: str, session_id: str) -> dict[str, object]:
        exit_code, envelope, _ = self.run_cli(
            "role",
            "register",
            body={
                "alias": alias,
                "display_name": alias.title(),
                "handbook": {"duties": [f"Act as {alias}"]},
            },
            environment={"CODEX_THREAD_ID": session_id},
        )
        self.assertEqual(exit_code, 0)
        self.assertEqual(envelope["code"], "ROLE_REGISTERED")
        return envelope["data"]

    def test_init_and_role_registration_emit_fixed_success_envelopes(self):
        self.initialize()

        role = self.register_role("builder", "thread-builder")
        exit_code, envelope, _ = self.run_cli("role", "status", "builder")

        self.assertEqual(exit_code, 0)
        self.assertEqual(set(envelope), {"ok", "code", "data", "nextActions"})
        self.assertEqual(envelope["code"], "ROLE_STATUS")
        self.assertEqual(envelope["data"]["role_id"], role["role_id"])
        self.assertIsInstance(envelope["nextActions"], list)

    def test_enterprise_template_bootstrap_and_status_use_public_cli_contract(self):
        self.initialize()

        list_code, listed, _ = self.run_cli("organization", "template", "list")
        show_code, shown, _ = self.run_cli(
            "organization",
            "template",
            "show",
            "enterprise-web-saas-14",
            "--version",
            "1",
        )
        bootstrap_code, bootstrapped, _ = self.run_cli(
            "organization",
            "bootstrap",
            "enterprise-web-saas-14",
            "--version",
            "1",
            body={"command_id": "bootstrap-enterprise-cli-v1"},
            environment={"CODEX_THREAD_ID": "thread-organization-controller"},
        )
        status_code, status, _ = self.run_cli("organization", "status")

        self.assertEqual((list_code, show_code, bootstrap_code, status_code), (0, 0, 0, 0))
        self.assertEqual(listed["code"], "ORGANIZATION_TEMPLATES_LISTED")
        self.assertEqual(listed["data"][0]["template_id"], "enterprise-web-saas-14")
        self.assertEqual(shown["code"], "ORGANIZATION_TEMPLATE_SHOWN")
        self.assertEqual(
            shown["data"]["template_hash"], bootstrapped["data"]["template_hash"]
        )
        self.assertEqual(status["code"], "ORGANIZATION_STATUS")
        self.assertEqual(status["data"]["organization_id"], bootstrapped["data"]["organization_id"])
        self.assertEqual(status["data"]["missing_roles"], 14)
        self.assertRegex(
            bootstrapped["data"]["session_capability"], r"^session_[0-9a-f]{32}$"
        )

    def test_manual_onboarding_ticket_and_template_claim_bind_the_fresh_task(self):
        self.initialize()
        self.run_cli(
            "organization",
            "bootstrap",
            "enterprise-web-saas-14",
            "--version",
            "1",
            body={"command_id": "bootstrap-manual-cli"},
            environment={"CODEX_THREAD_ID": "thread-controller"},
        )
        _, status, _ = self.run_cli("organization", "status")
        slot = status["data"]["slots"][0]

        ticket_code, ticket, _ = self.run_cli(
            "organization",
            "onboarding",
            "ticket",
            slot["slot_id"],
            body={
                "command_id": "ticket-manual-cli",
                "target_session_id": "thread-product-manager",
            },
            environment={"CODEX_THREAD_ID": "thread-controller"},
        )
        claim_code, claimed, _ = self.run_cli(
            "role",
            "claim-template",
            slot["slot_id"],
            body={
                "command_id": "claim-manual-cli",
                "claim_token": ticket["data"]["claim_token"],
                "session_capability": ticket["data"]["session_capability"],
                "acceptance": ticket["data"]["acceptance"],
            },
            environment={
                "CODEX_THREAD_ID": "thread-product-manager",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "",
            },
        )

        self.assertEqual((ticket_code, claim_code), (0, 0))
        self.assertEqual(ticket["code"], "ORGANIZATION_ONBOARDING_TICKET_ISSUED")
        self.assertEqual(claimed["code"], "ROLE_TEMPLATE_CLAIMED")
        self.assertEqual(claimed["data"]["role_id"], slot["role_id"])
        self.assertNotIn("session_capability", claimed["data"])

    def test_onboarding_ticket_requires_controller_capability_not_only_its_session_id(self):
        self.initialize()
        _, bootstrapped, _ = self.run_cli(
            "organization",
            "bootstrap",
            "enterprise-web-saas-14",
            "--version",
            "1",
            body={"command_id": "bootstrap-ticket-fencing-cli"},
            environment={"CODEX_THREAD_ID": "thread-controller"},
        )
        _, status, _ = self.run_cli("organization", "status")
        slot = status["data"]["slots"][0]

        missing_code, missing, _ = self.run_cli(
            "organization",
            "onboarding",
            "ticket",
            slot["slot_id"],
            body={"command_id": "ticket-without-capability", "target_session_id": "fresh-a"},
            environment={
                "CODEX_THREAD_ID": "thread-controller",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "",
            },
        )
        wrong_code, wrong, _ = self.run_cli(
            "organization",
            "onboarding",
            "ticket",
            slot["slot_id"],
            body={"command_id": "ticket-with-wrong-capability", "target_session_id": "fresh-b"},
            environment={
                "CODEX_THREAD_ID": "thread-controller",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "session_wrong",
            },
        )

        self.assertRegex(
            bootstrapped["data"]["session_capability"], r"^session_[0-9a-f]{32}$"
        )
        self.assertEqual(missing_code, 3)
        self.assertEqual(missing["error"]["code"], "SESSION_CAPABILITY_REQUIRED")
        self.assertEqual(wrong_code, 3)
        self.assertEqual(wrong["error"]["code"], "INVALID_SESSION_CAPABILITY")

    def test_session_identity_uses_session_fallback_and_is_never_a_cli_argument(self):
        self.initialize()
        exit_code, envelope, _ = self.run_cli(
            "role",
            "register",
            body={
                "alias": "reviewer",
                "display_name": "Reviewer",
                "handbook": {"duties": ["Review"]},
            },
            environment={"CODEX_SESSION_ID": "session-reviewer"},
        )
        rejected_code, rejected, _ = self.run_cli(
            "role",
            "register",
            "--session-id",
            "forged",
            body={"alias": "forged"},
        )

        self.assertEqual(exit_code, 0)
        self.assertEqual(envelope["data"]["alias"], "reviewer")
        self.assertEqual(rejected_code, 2)
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error"]["code"], "CLI_USAGE")

    def test_employee_mutation_requires_the_matching_session_capability(self):
        self.initialize()
        builder = self.register_role("builder", "thread-builder")
        reviewer = self.register_role("reviewer", "thread-reviewer")
        created_code, created, _ = self.run_cli(
            "task",
            "create",
            body={
                "objective": "Protect this task from session impersonation",
                "acceptance_criteria": ["A mismatched capability is rejected"],
            },
            environment={"CODEX_THREAD_ID": "thread-reviewer"},
        )
        forged_code, forged, _ = self.run_cli(
            "task",
            "update",
            created["data"]["task_id"],
            body={"expected_version": 1, "status": "DONE"},
            environment={
                "CODEX_THREAD_ID": "thread-reviewer",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": builder["session_capability"],
            },
        )

        self.assertEqual(created_code, 0)
        self.assertEqual(forged_code, 3)
        self.assertEqual(forged["error"]["code"], "INVALID_SESSION_CAPABILITY")
        self.assertNotEqual(
            builder["session_capability"], reviewer["session_capability"]
        )

    def test_missing_identity_and_unknown_role_emit_fixed_error_envelopes(self):
        self.initialize()
        exit_code, envelope, stderr = self.run_cli(
            "role",
            "register",
            body={
                "alias": "builder",
                "display_name": "Builder",
                "handbook": {"duties": ["Build"]},
            },
        )
        missing_code, missing, missing_stderr = self.run_cli("role", "status", "missing")

        self.assertEqual(exit_code, 2)
        self.assertEqual(set(envelope), {"ok", "error"})
        self.assertEqual(
            set(envelope["error"]), {"code", "message", "retryable", "details"}
        )
        self.assertEqual(envelope["error"]["code"], "IDENTITY_REQUIRED")
        self.assertNotIn("Traceback", stderr)
        self.assertEqual(missing_code, 4)
        self.assertEqual(missing["error"]["code"], "ROLE_NOT_FOUND")
        self.assertNotIn("Traceback", missing_stderr)

    def test_json_input_must_be_an_object_and_at_most_one_mibibyte(self):
        invalid_code, invalid, _ = self.run_cli("init", raw_body="[]")
        oversized_code, oversized, _ = self.run_cli(
            "init", raw_body='{"padding":"' + ("x" * (1024 * 1024)) + '"}'
        )
        nested_code, nested, _ = self.run_cli(
            "init", raw_body=("[" * 1100) + "{}" + ("]" * 1100)
        )
        self.initialize()
        nonstandard_code, nonstandard, _ = self.run_cli(
            "role",
            "register",
            raw_body=(
                '{"alias":"unsafe","display_name":"Unsafe",'
                '"handbook":{"score":NaN}}'
            ),
            environment={"CODEX_THREAD_ID": "thread-unsafe"},
        )

        self.assertEqual(invalid_code, 2)
        self.assertEqual(invalid["error"]["code"], "INVALID_JSON_BODY")
        self.assertEqual(oversized_code, 2)
        self.assertEqual(oversized["error"]["code"], "INPUT_TOO_LARGE")
        self.assertEqual(nested_code, 2)
        self.assertEqual(nested["error"]["code"], "INVALID_JSON_BODY")
        self.assertEqual(nonstandard_code, 2)
        self.assertEqual(nonstandard["error"]["code"], "INVALID_JSON_BODY")

    def test_input_file_is_supported_without_reading_stdin(self):
        input_path = self.project / "init.json"
        input_path.write_text('{"mode":"fallback"}', encoding="utf-8")
        stdout = io.StringIO()
        stderr = io.StringIO()

        exit_code = main(
            ["--project-root", str(self.project), "init", "--input", str(input_path)],
            stdin=io.StringIO("not json"),
            stdout=stdout,
            stderr=stderr,
            environ=os.environ,
        )
        envelope = json.loads(stdout.getvalue())

        self.assertEqual(exit_code, 0)
        self.assertEqual(envelope["data"]["mode"], "fallback")
        self.assertEqual(stderr.getvalue(), "")

    def test_task_and_message_commands_cover_the_delivery_lifecycle(self):
        self.initialize()
        self.register_role("builder", "thread-builder")
        self.register_role("reviewer", "thread-reviewer")

        create_code, created, _ = self.run_cli(
            "task",
            "create",
            body={
                "objective": "Implement the CLI",
                "acceptance_criteria": ["Focused tests pass"],
                "status": "IN_PROGRESS",
            },
            environment={"CODEX_THREAD_ID": "thread-builder"},
        )
        task = created["data"]
        update_code, updated, _ = self.run_cli(
            "task",
            "update",
            task["task_id"],
            body={"expected_version": 1, "status": "DONE", "verification": {"tests": "pass"}},
            environment={"CODEX_THREAD_ID": "thread-builder"},
        )
        list_code, listed, _ = self.run_cli("task", "list", "--status", "DONE")

        send_code, sent, _ = self.run_cli(
            "message",
            "send",
            "reviewer",
            body={"body": "Please review", "idempotency_key": "review-cli"},
            environment={"CODEX_THREAD_ID": "thread-builder"},
        )
        receive_code, received, _ = self.run_cli(
            "message",
            "receive",
            "--message-id",
            sent["data"]["message_id"],
            environment={"CODEX_THREAD_ID": "thread-reviewer"},
        )
        delivery = received["data"][0]
        ack_code, acked, _ = self.run_cli(
            "message",
            "ack",
            sent["data"]["message_id"],
            body={
                "attempt_token": delivery["attempt_token"],
                "handler": "review",
                "result": {"accepted": True},
            },
            environment={"CODEX_THREAD_ID": "thread-reviewer"},
        )

        self.assertEqual((create_code, update_code, list_code), (0, 0, 0))
        self.assertEqual(updated["data"]["version"], 2)
        self.assertEqual([item["task_id"] for item in listed["data"]], [task["task_id"]])
        self.assertEqual((send_code, receive_code, ack_code), (0, 0, 0))
        self.assertEqual(acked["data"]["status"], "ACKED")

    def test_handoff_commands_prepare_claim_and_commit_with_inferred_sessions(self):
        self.initialize()
        role = self.register_role("operator", "thread-old")
        workforce = Workforce(self.project)
        try:
            trigger = None
            for number in range(1, 32):
                trigger = workforce.record_compaction(
                    session_id="thread-old",
                    source_item_id=f"compact-{number}",
                    trigger="auto",
                )
        finally:
            workforce.close()

        continuation_code, continuation, _ = self.run_cli(
            "handoff",
            "prepare",
            trigger["rotation_id"],
            body={
                "decisions": ["Use the durable fallback claim path"],
                "risks": ["Native archive may remain pending"],
            },
            environment={"CODEX_THREAD_ID": "thread-old"},
        )
        prepare_code, prepared, _ = self.run_cli(
            "handoff",
            "prepare",
            trigger["rotation_id"],
            body={
                "decisions": ["Use the durable fallback claim path"],
                "risks": ["Native archive may remain pending"],
            },
            environment={"CODEX_THREAD_ID": "thread-old"},
        )
        handoff = prepared["data"]
        fallback_onboarding = handoff["fallback_onboarding"]
        acceptance = fallback_onboarding["acceptance"]
        workforce = Workforce(self.project)
        try:
            action = workforce.database.connection.execute(
                """
                SELECT payload_json FROM outbox_actions
                WHERE action_type = 'SPAWN_SUCCESSOR' AND aggregate_id = ?
                """,
                (trigger["rotation_id"],),
            ).fetchone()
            claim_token = json.loads(action["payload_json"])["claim_token"]
            attacker = workforce.create_successor_candidate(
                rotation_id=trigger["rotation_id"], session_id="thread-attacker"
            )
            candidate = workforce.create_successor_candidate(
                rotation_id=trigger["rotation_id"], session_id="thread-new"
            )
            self.session_capabilities["thread-attacker"] = attacker[
                "session_capability"
            ]
            self.session_capabilities["thread-new"] = candidate[
                "session_capability"
            ]
        finally:
            workforce.close()
        rejected_code, rejected, _ = self.run_cli(
            "handoff",
            "claim",
            trigger["rotation_id"],
            body={
                "claim_token": "claim_wrong",
                "acceptance": acceptance,
                "session_capability": attacker["session_capability"],
            },
            environment={
                "CODEX_THREAD_ID": "thread-attacker",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "",
            },
        )
        unbound_code, unbound, _ = self.run_cli(
            "handoff",
            "claim",
            trigger["rotation_id"],
            body={
                "claim_token": claim_token,
                "acceptance": acceptance,
                "session_capability": "session_not_prebound",
            },
            environment={
                "CODEX_THREAD_ID": "thread-unbound",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "",
            },
        )
        workforce = Workforce(self.project)
        try:
            stats_after_rejection = workforce.generation_stats(role["role_id"])
        finally:
            workforce.close()
        missing_claim_code, missing_claim, _ = self.run_cli(
            "handoff",
            "claim",
            trigger["rotation_id"],
            body={"claim_token": claim_token, "acceptance": acceptance},
            environment={
                "CODEX_THREAD_ID": "thread-new",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": candidate[
                    "session_capability"
                ],
            },
        )
        claim_code, claimed, _ = self.run_cli(
            "handoff",
            "claim",
            trigger["rotation_id"],
            body={
                "claim_token": claim_token,
                "acceptance": acceptance,
                "session_capability": candidate["session_capability"],
            },
            environment={
                "CODEX_THREAD_ID": "thread-new",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "",
            },
        )
        missing_commit_code, missing_commit, _ = self.run_cli(
            "handoff",
            "commit",
            trigger["rotation_id"],
            body={},
            environment={
                "CODEX_THREAD_ID": "thread-new",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": candidate[
                    "session_capability"
                ],
            },
        )
        commit_code, committed, _ = self.run_cli(
            "handoff",
            "commit",
            trigger["rotation_id"],
            body={"session_capability": candidate["session_capability"]},
            environment={
                "CODEX_THREAD_ID": "thread-new",
                "AGENT_WORKFORCE_SESSION_CAPABILITY": "",
            },
        )

        self.assertEqual(rejected_code, 3)
        self.assertEqual(rejected["error"]["code"], "INVALID_CLAIM_TOKEN")
        self.assertEqual(unbound_code, 6)
        self.assertEqual(unbound["error"]["code"], "SUCCESSOR_NOT_PREBOUND")
        self.assertEqual(stats_after_rejection["total"], 3)
        self.assertEqual(missing_claim_code, 2)
        self.assertEqual(missing_claim["error"]["code"], "INVALID_JSON_BODY")
        self.assertEqual(missing_commit_code, 2)
        self.assertEqual(missing_commit["error"]["code"], "INVALID_JSON_BODY")
        self.assertEqual(continuation_code, 6)
        self.assertEqual(continuation["error"]["code"], "CONTINUATION_REQUIRED")
        self.assertEqual((prepare_code, claim_code, commit_code), (0, 0, 0))
        self.assertEqual(prepared["code"], "HANDOFF_PREPARED")
        handoff_snapshot = json.loads(
            Path(prepared["data"]["json_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(
            handoff_snapshot["decisions"], ["Use the durable fallback claim path"]
        )
        self.assertNotIn("claim_token", handoff_snapshot)
        self.assertEqual(fallback_onboarding["role_id"], role["role_id"])
        self.assertNotIn("claim_token", fallback_onboarding)
        self.assertEqual(claimed["data"]["status"], "ACKED")
        self.assertFalse(claimed["data"]["enrolled"])
        self.assertEqual(committed["data"]["role_id"], role["role_id"])
        self.assertEqual(committed["data"]["generation_no"], 2)

    def test_history_doctor_and_reconcile_commands_return_json_envelopes(self):
        self.initialize()
        archived_role = self.register_role("archived", "thread-archived")
        self.register_role("auditor", "thread-auditor")
        workforce = Workforce(self.project)
        try:
            workforce.seal_employee_archive(
                employee_id=archived_role["employee_id"],
                native_thread_id="thread-archived",
                thread={
                    "id": "thread-archived",
                    "turns": [
                        {
                            "id": "turn-1",
                            "status": "completed",
                            "items": [{"type": "agentMessage", "id": "a1", "text": "Done"}],
                        }
                    ],
                },
            )
        finally:
            workforce.close()

        verify_code, verified, _ = self.run_cli(
            "history", "verify", archived_role["employee_id"]
        )
        show_code, shown, _ = self.run_cli(
            "history",
            "show",
            archived_role["employee_id"],
            body={"reason": "Audit a prior decision"},
            environment={"CODEX_THREAD_ID": "thread-auditor"},
        )
        doctor_code, doctor, _ = self.run_cli("doctor")
        reconcile_code, reconciled, _ = self.run_cli("reconcile")

        self.assertEqual((verify_code, show_code, doctor_code, reconcile_code), (0, 0, 0, 0))
        self.assertTrue(verified["data"]["valid"])
        self.assertEqual(shown["data"]["employee_id"], archived_role["employee_id"])
        self.assertEqual(doctor["data"]["database_status"], "PASS")
        self.assertIn("sealed_handoffs", reconciled["data"])

    def test_doctor_is_the_hard_gate_for_automatic_mode(self):
        init_code, initialized, _ = self.run_cli("init", body={"mode": "auto"})
        platform = {
            "automatic_mode": "READY",
            "cli": {"usable": True, "path": "codex.exe", "version": "test"},
            "app_server": {"initialized": True},
            "checks": {},
            "failures": [],
        }

        graphify = {
            "state": "MISSING",
            "expected_version": "0.9.35",
            "expected_wheel_sha256": "97f5aa68a2779fe0bf14ce0419c3bfa42afeca2f4dc0c3db93b922c191f6967f",
        }
        with mock.patch(
            "agent_workforce.cli.run_platform_doctor", return_value=platform
        ), mock.patch(
            "agent_workforce.cli.inspect_graphify_runtime", return_value=graphify
        ):
            doctor_code, doctor, _ = self.run_cli("doctor")

        marker = json.loads(
            (self.project / ".agent-workforce" / "project.json").read_text(encoding="utf-8")
        )
        self.assertEqual(init_code, 0)
        self.assertEqual(initialized["data"]["auto_gate"], "UNVERIFIED")
        self.assertEqual(doctor_code, 0)
        self.assertEqual(doctor["data"]["auto_gate"], "READY")
        self.assertEqual(doctor["data"]["platform"], platform)
        self.assertEqual(
            doctor["data"]["optional_capabilities"]["graphify"]["state"],
            "MISSING",
        )
        self.assertEqual(marker["auto_gate"], "READY")


if __name__ == "__main__":
    unittest.main()
