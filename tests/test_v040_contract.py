from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_workforce.appserver import AppServerError, CodexAppServerPlatform
from agent_workforce.coordinator import Coordinator
from agent_workforce.organization import OrganizationTemplateError, validate_template
from agent_workforce.service import Workforce, WorkforceError
from scripts import publish_plugin


ROOT = Path(__file__).resolve().parents[1]
TEMPLATE_ROOT = ROOT / "templates" / "enterprise-web-saas-14"
V3_PATH = TEMPLATE_ROOT / "v3.json"
LUNA_ALIASES = {
    "frontend-engineer",
    "backend-engineer",
    "data-engineer",
    "platform-engineer",
    "qa-automation-engineer",
    "site-reliability-engineer",
}


class V040TemplateContractTests(unittest.TestCase):
    def test_v3_preserves_v2_roles_batches_and_ownership_with_exact_runtime_policy(self):
        v2 = json.loads((TEMPLATE_ROOT / "v2.json").read_text(encoding="utf-8"))
        v3 = json.loads(V3_PATH.read_text(encoding="utf-8"))

        self.assertEqual(v3["version"], 3)
        self.assertEqual(v3["roles"], v2["roles"])
        self.assertEqual(v3["batches"], v2["batches"])
        self.assertEqual(v3["default_ownership"], v2["default_ownership"])
        policy = v3["project_profile"]["runtime_policy"]
        self.assertEqual(policy["controller"], {"model": "gpt-5.6-sol", "effort": "ultra"})
        self.assertEqual(policy["luna"], {"model": "gpt-5.6-luna", "effort": "max"})
        self.assertEqual(policy["dispatch_only_alias"], "engineering-orchestrator")
        self.assertEqual(policy["execution_skill"], "agent-workforce:execute-sol-luna-work")
        self.assertEqual(policy["orchestration_skill"], "agent-workforce:orchestrate-workforce-skills")
        self.assertEqual(set(policy["luna_enabled_aliases"]), LUNA_ALIASES)
        self.assertEqual(len(policy["luna_enabled_aliases"]), len(LUNA_ALIASES))
        validate_template(v3, expected_id="enterprise-web-saas-14", expected_version=3)

    def test_v3_runtime_policy_rejects_unknown_and_duplicate_enabled_aliases(self):
        original = json.loads(V3_PATH.read_text(encoding="utf-8"))
        cases = {
            "unknown alias": [
                "frontend-engineer",
                "backend-engineer",
                "data-engineer",
                "platform-engineer",
                "qa-automation-engineer",
                "unknown-role",
            ],
            "duplicate alias": [
                "frontend-engineer",
                "backend-engineer",
                "data-engineer",
                "platform-engineer",
                "qa-automation-engineer",
                "frontend-engineer",
            ],
        }

        for label, aliases in cases.items():
            with self.subTest(label=label):
                candidate = json.loads(json.dumps(original))
                candidate["project_profile"]["runtime_policy"][
                    "luna_enabled_aliases"
                ] = aliases
                with self.assertRaises(OrganizationTemplateError):
                    validate_template(
                        candidate,
                        expected_id="enterprise-web-saas-14",
                        expected_version=3,
                    )

    def test_v3_status_exposes_runtime_modes_without_changing_legacy_status_shape(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce = Workforce(project)
            workforce.initialize(mode="fallback")
            try:
                workforce.organization_bootstrap(
                    template_id="enterprise-web-saas-14",
                    template_version=3,
                    command_id="bootstrap-v3-status",
                    session_id="controller-v3-status",
                )
                status = workforce.organization_status()
                self.assertEqual(status["runtime_policy"]["controller"]["effort"], "ultra")
                by_alias = {slot["alias"]: slot for slot in status["slots"]}
                self.assertEqual(by_alias["frontend-engineer"]["execution_mode"], "SOL_LUNA")
                self.assertEqual(by_alias["frontend-engineer"]["execution_skill_state"], "AVAILABLE")
                self.assertEqual(by_alias["engineering-orchestrator"]["execution_mode"], "DISPATCH_ONLY")
                self.assertEqual(
                    by_alias["engineering-orchestrator"]["execution_skill_state"],
                    "NOT_APPLICABLE",
                )
                self.assertEqual(by_alias["product-manager"]["execution_mode"], "SOL_DIRECT")
                self.assertEqual(by_alias["product-manager"]["execution_skill_state"], "NOT_APPLICABLE")
                for alias in (
                    "frontend-engineer",
                    "engineering-orchestrator",
                    "product-manager",
                ):
                    self.assertEqual(by_alias[alias]["controller_model"], "gpt-5.6-sol")
                    self.assertEqual(by_alias[alias]["controller_effort"], "ultra")
            finally:
                workforce.close()

        for version in (1, 2):
            with self.subTest(legacy_version=version), tempfile.TemporaryDirectory() as directory:
                workforce = Workforce(Path(directory))
                workforce.initialize(mode="fallback")
                try:
                    workforce.organization_bootstrap(
                        template_id="enterprise-web-saas-14",
                        template_version=version,
                        command_id=f"bootstrap-v{version}-legacy-status",
                        session_id=f"controller-v{version}-legacy-status",
                    )
                    legacy = workforce.organization_status()
                    self.assertNotIn("runtime_policy", legacy)
                    for slot in legacy["slots"]:
                        self.assertNotIn("controller_model", slot)
                        self.assertNotIn("controller_effort", slot)
                        self.assertNotIn("execution_mode", slot)
                        self.assertNotIn("execution_skill_state", slot)
                        self.assertNotIn("runtime_profile", slot)
                finally:
                    workforce.close()


class _V3ClaimingPlatform:
    def __init__(self, project: Path):
        self.project = project
        self.created: list[dict[str, str | None]] = []
        self.turns: list[dict] = []
        self.wakes: list[dict] = []
        self.archived: list[str] = []
        self.capability_checks: list[tuple[str, str]] = []
        self.capability_error: Exception | None = None
        self._counter = 0

    def ensure_model_capability(self, model: str, effort: str) -> None:
        self.capability_checks.append((model, effort))
        if self.capability_error is not None:
            raise self.capability_error

    def create_thread(self, *, cwd: str, title: str, model: str | None = None) -> str:
        self._counter += 1
        thread_id = f"v3-root-{self._counter}"
        self.created.append({"id": thread_id, "title": title, "model": model})
        return thread_id

    def start_turn(self, *, thread_id, prompt, model, effort, skills, **_kwargs):
        payload = json.loads(prompt.rsplit("\n", 1)[-1])
        self.turns.append({"thread_id": thread_id, "payload": payload, "model": model, "effort": effort, "skills": skills})
        workforce = Workforce(self.project)
        try:
            if "slot_id" in payload:
                workforce.claim_template_role(
                    slot_id=payload["slot_id"],
                    session_id=thread_id,
                    claim_token=payload["claim_token"],
                    session_capability=payload["session_capability"],
                    acceptance=payload["acceptance"],
                    command_id=f"claim-{payload['employee_id']}",
                )
            else:
                workforce.claim_handoff(
                    session_id=thread_id,
                    rotation_id=payload["rotation_id"],
                    claim_token=payload["claim_token"],
                    session_capability=payload["session_capability"],
                    acceptance=payload["acceptance"],
                )
        finally:
            workforce.close()
        return {"status": "completed"}

    def wake_thread(self, *, thread_id, prompt, model, effort, skills, **_kwargs):
        call = {
            "thread_id": thread_id,
            "prompt": prompt,
            "model": model,
            "effort": effort,
            "skills": skills,
        }
        self.wakes.append(call)
        match = re.search(r"message receive --message-id (msg_[0-9a-f]+)", prompt)
        if match is not None:
            workforce = Workforce(self.project)
            try:
                received = workforce.receive_messages(
                    session_id=thread_id,
                    message_id=match.group(1),
                )[0]
                workforce.ack_message(
                    session_id=thread_id,
                    message_id=match.group(1),
                    attempt_token=received["attempt_token"],
                    handler="v3-runtime-propagation-test",
                    result={"handled": True},
                )
            finally:
                workforce.close()
        return {"status": "completed"}

    def read_thread(self, *, thread_id, include_turns):
        return {"id": thread_id, "turns": []}

    def archive_thread(self, *, thread_id):
        self.archived.append(thread_id)
        return {"ok": True}

    def close(self):
        return None


class V040CoordinatorContractTests(unittest.TestCase):
    def _activate_v3(self, project: Path, suffix: str) -> tuple[Workforce, _V3ClaimingPlatform]:
        workforce = Workforce(project)
        workforce.initialize(mode="auto")
        workforce.set_auto_gate("READY", {"source": f"v3-{suffix}"})
        workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=3,
            command_id=f"bootstrap-v3-{suffix}",
            session_id=f"controller-v3-{suffix}",
        )
        platform = _V3ClaimingPlatform(project)
        result = Coordinator(
            project,
            platform=platform,
            worker_id=f"v3-{suffix}-onboarder",
        ).run_until_idle(max_actions=100)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(workforce.organization_status()["status"], "ACTIVE")
        return workforce, platform

    def test_v3_onboarding_uses_sol_ultra_and_exact_role_skill_sets(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce = Workforce(project)
            workforce.initialize(mode="auto")
            workforce.set_auto_gate("READY", {"source": "v3-coordinator-test"})
            workforce.organization_bootstrap(
                template_id="enterprise-web-saas-14",
                template_version=3,
                command_id="bootstrap-v3-coordinator",
                session_id="controller-v3-coordinator",
            )
            platform = _V3ClaimingPlatform(project)
            try:
                result = Coordinator(
                    project, platform=platform, worker_id="v3-onboarder"
                ).run_until_idle(max_actions=100)
                self.assertEqual(result["failed"], 0)
                self.assertEqual(len(platform.created), 15)
                self.assertEqual(
                    {entry["model"] for entry in platform.created}, {"gpt-5.6-sol"}
                )
                self.assertEqual(
                    set(platform.capability_checks), {("gpt-5.6-sol", "ultra")}
                )
                by_alias = {turn["payload"]["alias"]: turn for turn in platform.turns}
                self.assertEqual(
                    [skill["name"] for skill in by_alias["frontend-engineer"]["skills"]],
                    ["manage-agent-workforce", "execute-sol-luna-work"],
                )
                self.assertEqual(
                    [skill["name"] for skill in by_alias["engineering-orchestrator"]["skills"]],
                    ["manage-agent-workforce", "orchestrate-workforce-skills"],
                )
                self.assertEqual(
                    [skill["name"] for skill in by_alias["product-manager"]["skills"]],
                    ["manage-agent-workforce"],
                )
                self.assertEqual(
                    {turn["effort"] for turn in platform.turns}, {"ultra"}
                )
            finally:
                workforce.close()

    def test_v3_durable_message_wake_propagates_exact_runtime_without_fork(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, platform = self._activate_v3(project, "message-runtime")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                recipient = workforce.active_role_endpoint("frontend-engineer")
                sent = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient="frontend-engineer",
                    body="Verify the exact v3 wake runtime.",
                    idempotency_key="v3-message-runtime",
                )
                created_before = list(platform.created)
                platform.capability_checks.clear()
                platform.wakes.clear()

                result = Coordinator(
                    project,
                    platform=platform,
                    worker_id="v3-message-runtime-worker",
                ).run_until_idle(max_actions=1)

                self.assertEqual(result["failed"], 0)
                self.assertEqual(workforce.message_status(sent["message_id"])["delivery_status"], "ACKED")
                self.assertEqual(platform.created, created_before)
                self.assertEqual(platform.capability_checks, [("gpt-5.6-sol", "ultra")])
                self.assertEqual(len(platform.wakes), 1)
                wake = platform.wakes[0]
                self.assertEqual(wake["thread_id"], recipient["session_id"])
                self.assertEqual(wake["model"], "gpt-5.6-sol")
                self.assertEqual(wake["effort"], "ultra")
                self.assertEqual(
                    [skill["name"] for skill in wake["skills"]],
                    ["manage-agent-workforce", "execute-sol-luna-work"],
                )
                self.assertFalse(hasattr(platform, "fork_thread"))
            finally:
                workforce.close()

    def test_v3_message_capability_failure_stays_pending_without_fallback_wake(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, platform = self._activate_v3(project, "message-failure")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                sent = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient="frontend-engineer",
                    body="This wake must remain pending without exact ultra support.",
                    idempotency_key="v3-message-capability-failure",
                )
                created_before = list(platform.created)
                platform.capability_checks.clear()
                platform.wakes.clear()
                platform.capability_error = WorkforceError(
                    "MODEL_EFFORT_UNSUPPORTED",
                    "ultra is unavailable",
                    retryable=True,
                )

                result = Coordinator(
                    project,
                    platform=platform,
                    worker_id="v3-message-failure-worker",
                ).run_until_idle(max_actions=1)

                self.assertEqual(result["status"], "DEGRADED")
                self.assertEqual(result["failed"], 1)
                self.assertEqual(result["errors"][0]["code"], "MODEL_EFFORT_UNSUPPORTED")
                self.assertEqual(platform.capability_checks, [("gpt-5.6-sol", "ultra")])
                self.assertEqual(platform.created, created_before)
                self.assertEqual(platform.wakes, [])
                self.assertEqual(
                    workforce.message_status(sent["message_id"])["delivery_status"],
                    "QUEUED",
                )
                self.assertGreater(workforce.doctor()["pending_outbox"], 0)
                self.assertEqual(workforce.doctor()["failed_outbox"], 0)
            finally:
                workforce.close()

    def test_v3_rotation_successor_and_continuation_keep_exact_role_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, platform = self._activate_v3(project, "rotation-runtime")
            try:
                endpoint = workforce.active_role_endpoint("backend-engineer")
                task = workforce.create_task(
                    session_id=endpoint["session_id"],
                    objective="Verify v3 successor runtime propagation",
                    acceptance_criteria=["Successor and continuation use exact Sol runtime"],
                    status="IN_PROGRESS",
                )
                trigger = None
                for number in range(1, 32):
                    trigger = workforce.record_compaction(
                        session_id=endpoint["session_id"],
                        source_item_id=f"v3-rotation-runtime-{number}",
                        trigger="auto",
                    )
                current = workforce.get_task(task["task_id"])
                workforce.update_task(
                    session_id=endpoint["session_id"],
                    task_id=task["task_id"],
                    expected_version=current["version"],
                    checkpoint="Frozen checkpoint for v3 runtime propagation.",
                )
                workforce.request_rotation_continuation(
                    session_id=endpoint["session_id"],
                    rotation_id=trigger["rotation_id"],
                )
                workforce.prepare_handoff(
                    session_id=endpoint["session_id"],
                    rotation_id=trigger["rotation_id"],
                )
                created_before = len(platform.created)
                turns_before = len(platform.turns)
                platform.capability_checks.clear()
                platform.wakes.clear()

                result = Coordinator(
                    project,
                    platform=platform,
                    worker_id="v3-rotation-runtime-worker",
                ).run_until_idle(max_actions=20)

                self.assertEqual(result["failed"], 0)
                self.assertEqual(len(platform.created), created_before + 1)
                successor_create = platform.created[-1]
                self.assertEqual(successor_create["model"], "gpt-5.6-sol")
                successor_turn = platform.turns[turns_before]
                self.assertEqual(successor_turn["model"], "gpt-5.6-sol")
                self.assertEqual(successor_turn["effort"], "ultra")
                self.assertEqual(
                    [skill["name"] for skill in successor_turn["skills"]],
                    ["manage-agent-workforce", "execute-sol-luna-work"],
                )
                continuation = next(
                    wake
                    for wake in platform.wakes
                    if "routing commit is complete" in wake["prompt"]
                )
                self.assertEqual(continuation["model"], "gpt-5.6-sol")
                self.assertEqual(continuation["effort"], "ultra")
                self.assertEqual(
                    [skill["name"] for skill in continuation["skills"]],
                    ["manage-agent-workforce", "execute-sol-luna-work"],
                )
                self.assertGreaterEqual(
                    platform.capability_checks.count(("gpt-5.6-sol", "ultra")),
                    3,
                )
                self.assertFalse(hasattr(platform, "fork_thread"))
                self.assertEqual(
                    len({entry["id"] for entry in platform.created}),
                    len(platform.created),
                )
            finally:
                workforce.close()


class V040AppServerContractTests(unittest.TestCase):
    def test_model_list_pagination_and_exact_effort_rejection_have_no_fallback(self):
        client = mock.Mock()
        client.model_list.side_effect = [
            {
                "data": [
                    {
                        "id": "gpt-5.6-sol",
                        "supportedReasoningEfforts": ["ultra"],
                    },
                    {"id": "gpt-5.6-hidden", "hidden": True, "supportedReasoningEfforts": ["max"]},
                ],
                "nextCursor": "page-2",
            },
            {
                "data": [
                    {
                        "id": "gpt-5.6-luna",
                        "supportedReasoningEfforts": [{"reasoningEffort": "max"}],
                    }
                ],
                "nextCursor": None,
            },
        ]
        platform = CodexAppServerPlatform(client)
        platform.ensure_model_capability("gpt-5.6-sol", "ultra")
        platform.ensure_model_capability("gpt-5.6-luna", "max")
        self.assertEqual(client.model_list.call_count, 2)
        self.assertEqual(client.model_list.call_args_list[1].kwargs["cursor"], "page-2")

        with self.assertRaises(AppServerError) as raised:
            platform.ensure_model_capability("gpt-5.6-hidden", "max")
        self.assertEqual(raised.exception.code, "MODEL_NOT_VISIBLE")

    def test_coordinator_keeps_exact_model_failure_pending_and_degraded(self):
        class FailingPlatform:
            def ensure_model_capability(self, model, effort):
                raise WorkforceError(
                    "MODEL_EFFORT_UNSUPPORTED", "ultra is unavailable", retryable=True
                )

            def create_thread(self, **kwargs):
                raise AssertionError("thread creation must not follow a failed capability check")

            def start_turn(self, **kwargs):
                raise AssertionError("turn start must not follow a failed capability check")

            def wake_thread(self, **kwargs):
                raise AssertionError("wake must not follow a failed capability check")

            def read_thread(self, **kwargs):
                return {"id": kwargs["thread_id"], "turns": []}

            def archive_thread(self, **kwargs):
                return {"ok": True}

            def is_thread_archived(self, **kwargs):
                return False

            def close(self):
                return None

        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce = Workforce(project)
            workforce.initialize(mode="auto")
            workforce.set_auto_gate("READY", {"source": "v3-model-failure"})
            workforce.organization_bootstrap(
                template_id="enterprise-web-saas-14",
                template_version=3,
                command_id="bootstrap-v3-model-failure",
                session_id="controller-v3-model-failure",
            )
            workforce.close()

            result = Coordinator(
                project,
                platform=FailingPlatform(),
                worker_id="v3-model-failure",
            ).run_until_idle(max_actions=1)
            self.assertEqual(result["status"], "DEGRADED")
            self.assertEqual(result["failed"], 1)
            check = Workforce(project)
            try:
                health = check.doctor()
                self.assertGreater(health["pending_outbox"], 0)
                self.assertEqual(health["failed_outbox"], 0)
            finally:
                check.close()

    def test_platform_requires_exact_model_effort_and_injects_all_requested_skills(self):
        client = mock.Mock()
        client.model_list.side_effect = [
            {
                "data": [
                    {
                        "id": "gpt-5.6-sol",
                        "supportedReasoningEfforts": [{"reasoningEffort": "ultra"}],
                    }
                ],
                "nextCursor": None,
            }
        ]
        client.thread_start.return_value = {"thread": {"id": "thread-v3"}}
        client.turn_start.return_value = {"turn": {"id": "turn-v3", "status": "completed"}}
        platform = CodexAppServerPlatform(client)

        platform.create_thread(cwd=".", title="v3", model="gpt-5.6-sol")
        platform.start_turn(
            thread_id="thread-v3",
            prompt="run",
            model="gpt-5.6-sol",
            effort="ultra",
            skills=[
                {"name": "manage-agent-workforce", "path": "manage.md"},
                {"name": "execute-sol-luna-work", "path": "execute.md"},
            ],
        )

        self.assertEqual(client.model_list.call_count, 1)
        self.assertEqual(client.thread_start.call_args.kwargs["model"], "gpt-5.6-sol")
        turn_items = client.turn_start.call_args.args[1]
        self.assertEqual(
            [item["name"] for item in turn_items if item["type"] == "skill"],
            ["manage-agent-workforce", "execute-sol-luna-work"],
        )
        self.assertEqual(client.turn_start.call_args.kwargs["extra"], {
            "model": "gpt-5.6-sol",
            "effort": "ultra",
        })

    def test_platform_rejects_missing_exact_capability_without_fallback(self):
        client = mock.Mock()
        client.model_list.return_value = {"data": [], "nextCursor": None}
        platform = CodexAppServerPlatform(client)

        with self.assertRaises(Exception):
            platform.ensure_model_capability("gpt-5.6-sol", "ultra")
        client.thread_start.assert_not_called()


class V040SkillAndPublisherContractTests(unittest.TestCase):
    def test_v1_and_v2_bytes_are_immutable_and_real_v040_source_validates(self):
        expected = {
            "v1.json": "9072461acb425099695773497bfd55bc2880f0619961c4638d159e634a14de71",
            "v2.json": "a17ec946ca0eacce35924858b246894ecaacf19505c91bc1ae54f142ec326245",
        }
        for name, digest in expected.items():
            self.assertEqual(
                hashlib.sha256((TEMPLATE_ROOT / name).read_bytes()).hexdigest(), digest
            )
        self.assertEqual(
            publish_plugin._validate_source(ROOT),
            {"name": "agent-workforce", "version": "0.4.0"},
        )

    def test_v040_publisher_fails_closed_for_extra_skill_and_grill_files(self):
        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory) / "agent-workforce"
            shutil.copytree(
                ROOT,
                copied,
                ignore=shutil.ignore_patterns(".git", ".agent-workforce", "__pycache__"),
            )
            extra = copied / "skills" / "execute-sol-luna-work" / "payload.exe"
            extra.write_bytes(b"untrusted")
            with self.assertRaises(publish_plugin.PublishError) as raised:
                publish_plugin._validate_source(copied)
            self.assertEqual(raised.exception.details.get("path"), extra.relative_to(copied).as_posix())

            extra.unlink()
            grill_extra = (
                copied
                / "skills"
                / "orchestrate-workforce-skills"
                / "references"
                / "vendor"
                / "grill-me"
                / "SKILL.md"
            )
            grill_extra.write_text("---\nname: injected\n---\n", encoding="utf-8")
            with self.assertRaises(publish_plugin.PublishError) as raised:
                publish_plugin._validate_source(copied)
            self.assertEqual(
                raised.exception.details.get("path"),
                grill_extra.relative_to(copied).as_posix(),
            )

    def test_execution_skill_is_the_only_new_active_workforce_skill(self):
        skill_root = ROOT / "skills" / "execute-sol-luna-work"
        skill = (skill_root / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("name: execute-sol-luna-work", skill)
        self.assertIn("exactly one", skill)
        self.assertIn("gpt-5.6-luna", skill)
        self.assertIn("two repair", skill)
        self.assertIn("SOL_DIRECT", skill)
        self.assertIn("stale", skill.casefold())
        for required in (
            "gpt-5.6-sol",
            "ultra",
            "gpt-5.6-luna",
            "max",
            "Every Luna creation, continuation, and repair turn",
            "task title",
            "Handoff",
            "must not be trusted as model evidence",
            "PENDING",
            "DEGRADED",
            "implementation-contract SHA-256",
            "execution_class",
            "classification reasons",
            "threadId",
            "hostId",
            "clientThreadId",
            "staged",
            "unstaged",
            "untracked",
            "handoff state",
            "repair round",
            "real test results",
            "Sol review result",
            "clean named branch",
            "dirty/untracked working tree",
            "unique task",
            "never create a duplicate",
            "Local baseline",
            "Handoff",
            "never disclose",
            "delivery-manager",
            "reclassify",
            "never edit the same task concurrently",
            "authentication",
            "authorization",
            "payments",
            "secrets",
            "PII",
            "dependency upgrades",
            "high-volume mechanical",
            "unknown root cause",
        ):
            self.assertIn(required, skill)
        active = sorted(path.parent.name for path in (ROOT / "skills").glob("*/SKILL.md"))
        self.assertEqual(
            active,
            [
                "execute-sol-luna-work",
                "manage-agent-workforce",
                "orchestrate-workforce-skills",
            ],
        )

    def test_v040_publisher_rejects_self_signed_v3_template_drift(self):
        with tempfile.TemporaryDirectory() as directory:
            copied = Path(directory) / "agent-workforce"
            shutil.copytree(
                ROOT,
                copied,
                ignore=shutil.ignore_patterns(".git", ".agent-workforce", "__pycache__"),
            )
            template_path = copied / "templates" / "enterprise-web-saas-14" / "v3.json"
            template = json.loads(template_path.read_text(encoding="utf-8"))
            template["project_profile"]["product"] = "self-signed drift"
            template_path.write_text(
                json.dumps(template, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            integrity_path = copied / ".codex-plugin" / "release-integrity.json"
            integrity = json.loads(integrity_path.read_text(encoding="utf-8"))
            relative = "templates/enterprise-web-saas-14/v3.json"
            integrity["files"][relative] = hashlib.sha256(template_path.read_bytes()).hexdigest()
            integrity_path.write_text(
                json.dumps(integrity, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

            with self.assertRaises(publish_plugin.PublishError) as raised:
                publish_plugin._validate_source(copied)

            self.assertEqual(raised.exception.code, "PACKAGE_INTEGRITY_FAILED")
            self.assertEqual(raised.exception.details.get("path"), relative)

    def test_pinned_grill_dependency_is_non_active_and_intake_is_gated(self):
        orchestrator = (ROOT / "skills" / "orchestrate-workforce-skills" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("fixed-snapshot", orchestrator)
        self.assertIn("exactly one", orchestrator)
        self.assertIn("explicitly confirms", orchestrator)
        self.assertIn("DRAFT", orchestrator)
        vendor = ROOT / "skills" / "orchestrate-workforce-skills" / "references" / "vendor" / "grill-me"
        self.assertEqual(hashlib.sha256((vendor / "grill-me-reference.md").read_bytes()).hexdigest(), "6189dfceb7304a6e5558f75d87e68fa3bc7fcf7ba120e44f21f8a61fe01eba54")
        self.assertEqual(hashlib.sha256((vendor / "grilling-reference.md").read_bytes()).hexdigest(), "fa5c1e5ee76b1c8f1ae56101f52c9e239de75d5c578adc61227b92d10b7e52ef")
        self.assertFalse((vendor / "SKILL.md").exists())

    def test_v040_publisher_inventory_requires_three_active_skills_and_v3(self):
        self.assertEqual(publish_plugin.V040_PLUGIN_VERSION, "0.4.0")
        self.assertIn("templates/enterprise-web-saas-14/v3.json", publish_plugin.V040_REQUIRED_PATHS)
        self.assertIn("skills/execute-sol-luna-work/SKILL.md", publish_plugin.V040_REQUIRED_PATHS)


if __name__ == "__main__":
    unittest.main()
