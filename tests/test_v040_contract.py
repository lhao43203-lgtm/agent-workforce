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
from agent_workforce.service import (
    MAX_NEXT_ACTION_CHARS,
    MAX_STATE_JSON_BYTES,
    Workforce,
    WorkforceError,
)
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
        self.wake_handler = None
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

    def start_turn(
        self, *, thread_id, prompt, model=None, effort=None, skills=None, **_kwargs
    ):
        payload = json.loads(prompt.rsplit("\n", 1)[-1])
        self.turns.append(
            {
                "thread_id": thread_id,
                "payload": payload,
                "model": model,
                "effort": effort,
                "skills": skills,
            }
        )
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

    def wake_thread(
        self, *, thread_id, prompt, model=None, effort=None, skills=None, **_kwargs
    ):
        call = {
            "thread_id": thread_id,
            "prompt": prompt,
            "model": model,
            "effort": effort,
            "skills": skills,
        }
        self.wakes.append(call)
        if self.wake_handler is not None:
            self.wake_handler(thread_id, prompt)
            return {"status": "completed"}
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

    @staticmethod
    def _work_request_body(
        *,
        sender_role_id: str,
        source_task_id: str,
        request_id: str,
        objective: str = "Implement the bounded frontend slice",
        acceptance_criteria: list[str] | None = None,
        required_approvals: list[dict] | None = None,
    ) -> dict:
        return {
            "schema_version": 1,
            "kind": "WORK_REQUEST",
            "sender_role_id": sender_role_id,
            "request_id": request_id,
            "source_task_id": source_task_id,
            "objective": objective,
            "acceptance_criteria": acceptance_criteria or ["Focused test passes"],
            "required_approvals": required_approvals or [],
        }

    @staticmethod
    def _create_bound_receiving_task(
        workforce: Workforce,
        *,
        session_id: str,
        message_id: str,
        body: dict,
        checkpoint: str = "Envelope validated; resume only in CONTINUE_TASK.",
    ) -> dict:
        task = workforce.create_task(
            session_id=session_id,
            objective=body["objective"],
            acceptance_criteria=body["acceptance_criteria"],
            status="IN_PROGRESS",
            command_id=f"work-request-task:{message_id}",
        )
        if not task.get("checkpoint"):
            task = workforce.update_task(
                session_id=session_id,
                task_id=task["task_id"],
                expected_version=task["version"],
                checkpoint=checkpoint,
                command_id=f"work-request-checkpoint:{message_id}",
            )
        return task

    def _acked_work(
        self,
        workforce: Workforce,
        suffix: str,
        *,
        count: int = 1,
        bind_to_first: bool = False,
        v040: bool = False,
        clear_actions: bool = False,
        status: str = "IN_PROGRESS",
    ) -> dict:
        sender = workforce.active_role_endpoint("product-manager")
        receiver = workforce.active_role_endpoint("frontend-engineer")
        source = workforce.create_task(
            session_id=sender["session_id"],
            objective=f"Route {suffix}",
            acceptance_criteria=["Keep acknowledged work recoverable"],
            status="IN_PROGRESS",
        )
        messages, tasks = [], []
        for index in range(count):
            request_id = f"request-{suffix}-{index + 1}"
            body = self._work_request_body(
                sender_role_id=sender["role_id"],
                source_task_id=source["task_id"],
                request_id=request_id,
                objective=f"Implement {suffix}",
            )
            message = workforce.send_message(
                session_id=sender["session_id"],
                recipient=receiver["role_id"],
                task_id=source["task_id"],
                body=json.dumps(body, sort_keys=True),
                idempotency_key=request_id,
            )
            delivery = workforce.receive_messages(
                session_id=receiver["session_id"], message_id=message["message_id"]
            )[0]
            task = self._create_bound_receiving_task(
                workforce,
                session_id=receiver["session_id"],
                message_id=message["message_id"],
                body=body,
                checkpoint=f"Checkpoint {suffix} {index + 1}.",
            )
            workforce.ack_message(
                session_id=receiver["session_id"],
                message_id=message["message_id"],
                attempt_token=delivery["attempt_token"],
                handler="legacy-migration-test",
                result={
                    "request_id": request_id,
                    "task_id": task["task_id"],
                    "status": "IN_PROGRESS",
                    "next_action": f"Resume {suffix} {index + 1}.",
                },
            )
            messages.append(message)
            tasks.append(task)

        with workforce.database.immediate() as connection:
            if clear_actions:
                connection.execute(
                    "DELETE FROM outbox_actions WHERE action_type = 'CONTINUE_TASK'"
                )
            if bind_to_first:
                for message in messages[1:]:
                    row = connection.execute(
                        "SELECT result_json FROM consumed_messages WHERE message_id = ?",
                        (message["message_id"],),
                    ).fetchone()
                    result = json.loads(row["result_json"])
                    result["task_id"] = tasks[0]["task_id"]
                    connection.execute(
                        "UPDATE consumed_messages SET result_json = ? WHERE message_id = ?",
                        (self._encoded(result), message["message_id"]),
                    )
        if v040:
            for message in messages:
                self._rewrite_ack_as_v040(
                    workforce,
                    message_id=message["message_id"],
                    source_task_id=source["task_id"],
                )

        task = workforce.get_task(tasks[0]["task_id"])
        if status != "IN_PROGRESS":
            update = dict(
                session_id=receiver["session_id"],
                task_id=task["task_id"],
                expected_version=task["version"],
                status=status,
                checkpoint=f"Resolved legacy {status} checkpoint.",
            )
            if status == "DONE":
                update.update(
                    artifacts=[{"path": "tests/evidence.json"}],
                    verification={"test": "PASS"},
                )
            elif status == "BLOCKED":
                update["verification"] = {"next_action": "Await recovery."}
            task = workforce.update_task(**update)
        return {
            "messages": messages,
            "message_ids": sorted(item["message_id"] for item in messages),
            "receiver": receiver,
            "source_task": source,
            "task": task,
            "tasks": tasks,
        }

    def _legacy_binding_conflict(
        self, workforce: Workforce, suffix: str, status: str = "IN_PROGRESS"
    ) -> dict:
        return self._acked_work(
            workforce,
            suffix,
            count=2,
            bind_to_first=True,
            v040=True,
            clear_actions=True,
            status=status,
        )

    @staticmethod
    def _encoded(value: dict) -> str:
        return json.dumps(value, separators=(",", ":"), sort_keys=True)

    @staticmethod
    def _rewrite_ack_as_v040(
        workforce: Workforce, *, message_id: str, source_task_id: str
    ) -> None:
        with workforce.database.immediate() as connection:
            connection.execute(
                "DELETE FROM project_settings "
                "WHERE key = 'work_request_checkpoint_contract_v1'"
            )
            body = json.loads(
                connection.execute(
                    "SELECT body FROM messages WHERE message_id = ?", (message_id,)
                ).fetchone()["body"]
            )
            result = json.loads(
                connection.execute(
                    "SELECT result_json FROM consumed_messages WHERE message_id = ?",
                    (message_id,),
                ).fetchone()["result_json"]
            )
            connection.execute(
                "UPDATE messages SET body = ? WHERE message_id = ?",
                (
                    V040CoordinatorContractTests._encoded(
                        {
                            "kind": "WORK_REQUEST",
                            "request_id": body["request_id"],
                            "source_task_id": source_task_id,
                            "objective": body["objective"],
                            "acceptance_criteria": body["acceptance_criteria"],
                        },
                    ),
                    message_id,
                ),
            )
            connection.execute(
                "UPDATE consumed_messages SET result_json = ? WHERE message_id = ?",
                (
                    V040CoordinatorContractTests._encoded(
                        {
                            "request_id": result["request_id"],
                            "task_id": result["task_id"],
                        },
                    ),
                    message_id,
                ),
            )
            connection.execute(
                "DELETE FROM command_results WHERE command_id IN (?, ?)",
                (
                    f"work-request-task:{message_id}",
                    f"work-request-checkpoint:{message_id}",
                ),
            )

    @staticmethod
    def _legacy_evidence(workforce: Workforce) -> dict:
        connection = workforce.database.connection
        return {
            table: [dict(row) for row in connection.execute(f"SELECT * FROM {table}").fetchall()]
            for table in (
                "messages",
                "message_deliveries",
                "consumed_messages",
                "command_results",
                "task_events",
            )
        }

    @staticmethod
    def _legacy_group_hash(
        task_id: str, recipient_role_id: str, message_ids: list[str]
    ) -> str:
        canonical = json.dumps(
            {
                "message_ids": sorted(message_ids),
                "recipient_role_id": recipient_role_id,
                "task_id": task_id,
            },
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _legacy_coordinates(self, legacy: dict) -> tuple[str, str]:
        group_hash = self._legacy_group_hash(
            legacy["task"]["task_id"],
            legacy["receiver"]["role_id"],
            legacy["message_ids"],
        )
        return group_hash, (
            f"legacy_work_request_binding_v1:{legacy['task']['task_id']}:{group_hash}"
        )

    @staticmethod
    def _lease_action(workforce: Workforce, legacy: dict, key: str, suffix: str) -> dict:
        now = "2026-08-12T00:00:00.000000Z"
        with workforce.database.immediate() as connection:
            connection.execute(
                "INSERT INTO outbox_actions(action_id, action_type, aggregate_id, "
                "idempotency_key, payload_json, status, available_at, lease_token, "
                "lease_until, created_at, updated_at) VALUES (?, 'CONTINUE_TASK', ?, ?, "
                "'{}', 'LEASED', ?, ?, '9999-12-31T23:59:59.999999Z', ?, ?)",
                (
                    f"action_{suffix}",
                    legacy["task"]["task_id"],
                    key,
                    now,
                    f"lease-{suffix}",
                    now,
                    now,
                ),
            )
        return dict(
            workforce.database.connection.execute(
                "SELECT * FROM outbox_actions WHERE idempotency_key = ?", (key,)
            ).fetchone()
        )

    def _assert_legacy_archived(self, workforce: Workforce, legacy: dict) -> None:
        before = self._legacy_evidence(workforce)
        first = workforce.reconcile()
        second = workforce.reconcile()
        rows = workforce.database.connection.execute(
            "SELECT details_json FROM audit_events "
            "WHERE event_type = 'WORK_REQUEST_LEGACY_BINDING_RESOLVED' AND task_id = ?",
            (legacy["task"]["task_id"],),
        ).fetchall()
        expected_hash, receipt_key = self._legacy_coordinates(legacy)
        matching = [
            json.loads(row["details_json"])
            for row in rows
            if json.loads(row["details_json"]).get("binding_group_hash") == expected_hash
        ]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["message_ids"], legacy["message_ids"])
        self.assertEqual(matching[0]["resolution"], "ARCHIVED_NO_CONTINUATION")
        self.assertEqual(matching[0]["task_status"], legacy["task"]["status"])
        receipt = workforce.database.connection.execute(
            "SELECT value_json FROM project_settings WHERE key = ?",
            (receipt_key,),
        ).fetchone()
        self.assertIsNotNone(receipt)
        self.assertEqual(json.loads(receipt["value_json"]), matching[0])
        self.assertEqual(first["failed_task_continuations"], [])
        self.assertEqual(second["failed_task_continuations"], [])
        self.assertEqual(self._legacy_evidence(workforce), before)
        self.assertEqual(workforce.doctor()["database_status"], "PASS")
        count = workforce.database.connection.execute(
            "SELECT COUNT(*) FROM outbox_actions WHERE action_type = 'CONTINUE_TASK' AND aggregate_id = ?",
            (legacy["task"]["task_id"],),
        ).fetchone()[0]
        self.assertEqual(count, 0)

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

    def test_v1_and_v2_keep_legacy_work_request_ack_contract(self):
        for version in (1, 2):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as directory:
                project = Path(directory)
                workforce = Workforce(project)
                workforce.initialize(mode="auto")
                workforce.set_auto_gate("READY", {"source": f"legacy-v{version}-ack"})
                workforce.organization_bootstrap(
                    template_id="enterprise-web-saas-14",
                    template_version=version,
                    command_id=f"legacy-v{version}-ack-bootstrap",
                    session_id=f"legacy-v{version}-controller",
                )
                platform = _V3ClaimingPlatform(project)
                try:
                    onboarded = Coordinator(
                        project,
                        platform=platform,
                        worker_id=f"legacy-v{version}-ack-onboarder",
                    ).run_until_idle(max_actions=100)
                    self.assertEqual(onboarded["failed"], 0)
                    sender = workforce.active_role_endpoint("product-manager")
                    receiver = workforce.active_role_endpoint("frontend-engineer")
                    source_task = workforce.create_task(
                        session_id=sender["session_id"],
                        objective="Route a legacy request",
                        acceptance_criteria=["Legacy ACK shape remains accepted"],
                        status="IN_PROGRESS",
                    )
                    request_id = f"legacy-v{version}-request"
                    message = workforce.send_message(
                        session_id=sender["session_id"],
                        recipient=receiver["role_id"],
                        task_id=source_task["task_id"],
                        body=json.dumps(
                            {"kind": "WORK_REQUEST", "request_id": request_id},
                            sort_keys=True,
                        ),
                        idempotency_key=request_id,
                    )
                    delivery = workforce.receive_messages(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                    )[0]
                    receiving_task = workforce.create_task(
                        session_id=receiver["session_id"],
                        objective="Handle the legacy request",
                        acceptance_criteria=["Legacy receiver owns its task"],
                        status="READY",
                    )
                    acked = workforce.ack_message(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        attempt_token=delivery["attempt_token"],
                        handler="legacy-work-request-test",
                        result={
                            "request_id": request_id,
                            "task_id": receiving_task["task_id"],
                        },
                    )
                    self.assertEqual(acked["status"], "ACKED")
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

    def test_v3_reconcile_dead_letters_only_a_completed_request_with_missing_legacy_declarations(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, _platform = self._activate_v3(
                project, "dead-letter-completed-legacy-request"
            )
            try:
                sender = workforce.active_role_endpoint("release-manager")
                receiver = workforce.active_role_endpoint("platform-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Establish the recoverable Git baseline",
                    acceptance_criteria=["The repository has a clean committed HEAD"],
                    status="IN_PROGRESS",
                )
                request_id = "legacy-platform-git-baseline-diagnosis"
                body = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=source_task["task_id"],
                    request_id=request_id,
                    objective="Diagnose the Git Broker INIT failure",
                )
                body.pop("schema_version")
                body.pop("required_approvals")
                sent = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient=receiver["role_id"],
                    task_id=source_task["task_id"],
                    body=json.dumps(body, sort_keys=True),
                    idempotency_key=request_id,
                )
                source_task = workforce.update_task(
                    session_id=sender["session_id"],
                    task_id=source_task["task_id"],
                    expected_version=source_task["version"],
                    status="DONE",
                    checkpoint="Git Broker recovery completed and the baseline is clean.",
                    artifacts=[{"kind": "git_broker_receipt", "outcome": "COMPLETED"}],
                    verification={"clean": True, "head": "a" * 40},
                )
                failure = {
                    "code": "MESSAGE_CAPABILITY_RECOVERY_REQUIRED",
                    "message": "The recipient did not acknowledge after bounded wake attempts",
                    "retryable": False,
                    "details": {"message_id": sent["message_id"], "attempt_count": 3},
                }
                with workforce.database.immediate() as connection:
                    action = connection.execute(
                        "SELECT action_id FROM outbox_actions "
                        "WHERE action_type = 'WAKE_MESSAGE' AND aggregate_id = ?",
                        (sent["message_id"],),
                    ).fetchone()
                    action_id = action["action_id"]
                    connection.execute(
                        "UPDATE outbox_actions SET status = 'FAILED', attempt_count = 3, "
                        "last_error_json = ? WHERE action_id = ?",
                        (self._encoded(failure), action_id),
                    )

                reconciled = workforce.reconcile()

                self.assertEqual(
                    reconciled.get("dead_lettered_messages"), [sent["message_id"]]
                )
                status = workforce.message_status(sent["message_id"])
                self.assertEqual(status["status"], "DEAD_LETTER")
                self.assertEqual(status["delivery_status"], "QUEUED")
                self.assertIsNone(status["ack_result"])
                self.assertEqual(
                    workforce.receive_messages(
                        session_id=receiver["session_id"],
                        message_id=sent["message_id"],
                    ),
                    [],
                )
                action = workforce.database.connection.execute(
                    "SELECT action_id, status, last_error_json FROM outbox_actions "
                    "WHERE action_type = 'WAKE_MESSAGE' AND aggregate_id = ?",
                    (sent["message_id"],),
                ).fetchone()
                self.assertEqual(action["status"], "DONE")
                self.assertEqual(json.loads(action["last_error_json"]), failure)
                audits = workforce.database.connection.execute(
                    "SELECT details_json FROM audit_events "
                    "WHERE event_type = 'LEGACY_WORK_REQUEST_DEAD_LETTERED'"
                ).fetchall()
                self.assertEqual(len(audits), 1)
                audit = json.loads(audits[0]["details_json"])
                self.assertEqual(
                    audit,
                    {
                        "message_id": sent["message_id"],
                        "outbox_action_id": action_id,
                        "previous_error_code": "MESSAGE_CAPABILITY_RECOVERY_REQUIRED",
                        "recipient_role_id": receiver["role_id"],
                        "reason": "LEGACY_V3_DECLARATIONS_MISSING_SOURCE_TASK_DONE",
                        "sender_role_id": sender["role_id"],
                        "source_task_id": source_task["task_id"],
                    },
                )
                health = workforce.doctor()
                self.assertEqual(health["failed_outbox"], 0)
                self.assertEqual(health["pending_outbox"], 0)
                self.assertEqual(health["lifecycle_status"], "READY")
                self.assertEqual(workforce.reconcile()["dead_lettered_messages"], [])
            finally:
                workforce.close()

    def test_v3_reconcile_keeps_unfinished_or_tampered_schema_missing_requests_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, _platform = self._activate_v3(
                project, "reject-unsafe-legacy-dead-letter"
            )
            try:
                sender = workforce.active_role_endpoint("release-manager")
                receiver = workforce.active_role_endpoint("platform-engineer")
                active_source = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Keep active work routed",
                    acceptance_criteria=["The active request remains recoverable"],
                    status="IN_PROGRESS",
                )
                done_source = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Complete a separate source task",
                    acceptance_criteria=["The separate task is terminal"],
                    status="IN_PROGRESS",
                )
                done_source = workforce.update_task(
                    session_id=sender["session_id"],
                    task_id=done_source["task_id"],
                    expected_version=done_source["version"],
                    status="DONE",
                    checkpoint="Separate source completed.",
                    artifacts=[{"kind": "verification", "outcome": "COMPLETED"}],
                    verification={"focused_test": "PASS"},
                )
                messages = []
                for suffix, envelope_source, body_source in (
                    ("active", active_source, active_source),
                    ("tampered", done_source, active_source),
                ):
                    body = self._work_request_body(
                        sender_role_id=sender["role_id"],
                        source_task_id=body_source["task_id"],
                        request_id=f"unsafe-legacy-{suffix}",
                    )
                    body.pop("schema_version")
                    body.pop("required_approvals")
                    message = workforce.send_message(
                        session_id=sender["session_id"],
                        recipient=receiver["role_id"],
                        task_id=envelope_source["task_id"],
                        body=json.dumps(body, sort_keys=True),
                        idempotency_key=f"unsafe-legacy-{suffix}",
                    )
                    messages.append(message)
                with workforce.database.immediate() as connection:
                    for message in messages:
                        connection.execute(
                            "UPDATE outbox_actions SET status = 'FAILED', attempt_count = 3, "
                            "last_error_json = ? WHERE action_type = 'WAKE_MESSAGE' "
                            "AND aggregate_id = ?",
                            (
                                self._encoded(
                                    {
                                        "code": "MESSAGE_CAPABILITY_RECOVERY_REQUIRED",
                                        "message": "Bounded wake attempts exhausted",
                                        "retryable": False,
                                        "details": {
                                            "message_id": message["message_id"],
                                            "attempt_count": 3,
                                        },
                                    }
                                ),
                                message["message_id"],
                            ),
                        )

                reconciled = workforce.reconcile()

                self.assertEqual(reconciled["dead_lettered_messages"], [])
                for message in messages:
                    with self.subTest(message_id=message["message_id"]):
                        self.assertEqual(
                            workforce.message_status(message["message_id"])["status"],
                            "QUEUED",
                        )
                        action_status = workforce.database.connection.execute(
                            "SELECT status FROM outbox_actions "
                            "WHERE action_type = 'WAKE_MESSAGE' AND aggregate_id = ?",
                            (message["message_id"],),
                        ).fetchone()["status"]
                        self.assertEqual(action_status, "FAILED")
                self.assertEqual(workforce.doctor()["failed_outbox"], 2)
            finally:
                workforce.close()

    def test_v3_acked_in_progress_work_request_enqueues_and_runs_same_task_continuation(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, platform = self._activate_v3(project, "task-continuation")
            receiver_task_id = None
            try:
                sender = workforce.active_role_endpoint("product-manager")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route one reversible frontend slice",
                    acceptance_criteria=["The same receiving task resumes after ACK"],
                    status="IN_PROGRESS",
                )
                request_id = "v3-continuation-request"
                body = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=source_task["task_id"],
                    request_id=request_id,
                )
                sent = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient="frontend-engineer",
                    task_id=source_task["task_id"],
                    body=json.dumps(body, sort_keys=True),
                    idempotency_key=request_id,
                )

                def accept_in_progress(thread_id, prompt):
                    nonlocal receiver_task_id
                    self.assertIn(f"work-request-task:{sent['message_id']}", prompt)
                    self.assertIn("quick validation", prompt)
                    self.assertIn("Do not implement", prompt)
                    self.assertNotIn(
                        "complete bounded in-scope implementation and verification", prompt
                    )
                    delivered = workforce.receive_messages(
                        session_id=thread_id, message_id=sent["message_id"]
                    )[0]
                    task = self._create_bound_receiving_task(
                        workforce,
                        session_id=thread_id,
                        message_id=sent["message_id"],
                        body=body,
                    )
                    with self.assertRaises(WorkforceError) as rejection:
                        workforce.ack_message(
                            session_id=thread_id,
                            message_id=sent["message_id"],
                            attempt_token=delivered["attempt_token"],
                            handler="v3-continuation-test",
                            result={
                                "request_id": request_id,
                                "task_id": task["task_id"],
                                "status": "BLOCKED",
                                "next_action": "Use the mismatched result status.",
                            },
                        )
                    self.assertEqual(
                        rejection.exception.code,
                        "WORK_REQUEST_STATUS_MISMATCH",
                    )
                    with self.assertRaises(WorkforceError) as rejection:
                        workforce.ack_message(
                            session_id=thread_id,
                            message_id=sent["message_id"],
                            attempt_token=delivered["attempt_token"],
                            handler="v3-continuation-test",
                            result={
                                "request_id": request_id,
                                "task_id": task["task_id"],
                                "status": "IN_PROGRESS",
                                "next_action": "   ",
                            },
                        )
                    self.assertEqual(
                        rejection.exception.code,
                        "WORK_REQUEST_NEXT_ACTION_REQUIRED",
                    )
                    receiver_task_id = task["task_id"]
                    workforce.ack_message(
                        session_id=thread_id,
                        message_id=sent["message_id"],
                        attempt_token=delivered["attempt_token"],
                        handler="v3-continuation-test",
                        result={
                            "request_id": request_id,
                            "task_id": task["task_id"],
                            "status": "IN_PROGRESS",
                            "next_action": "Resume the exact task from its checkpoint.",
                        },
                    )

                platform.wake_handler = accept_in_progress
                first = Coordinator(
                    project, platform=platform, worker_id="v3-continuation-accept"
                ).run_until_idle(max_actions=1)
                self.assertEqual(first["failed"], 0)
                self.assertIsNotNone(receiver_task_id)
                rows = workforce.database.connection.execute(
                    "SELECT * FROM outbox_actions WHERE action_type = 'CONTINUE_TASK'"
                ).fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["status"], "PENDING")
                continuation_payload = json.loads(rows[0]["payload_json"])
                self.assertEqual(
                    continuation_payload["next_action"],
                    "Resume the exact task from its checkpoint.",
                )

                def finish_same_task(thread_id, prompt):
                    self.assertIn(receiver_task_id, prompt)
                    self.assertIn("resume this exact existing task", prompt)
                    self.assertIn("--after", prompt)
                    self.assertNotIn("--after-task-id", prompt)
                    self.assertIn(
                        "Resume the exact task from its checkpoint.", prompt
                    )
                    task = workforce.get_task(receiver_task_id)
                    workforce.update_task(
                        session_id=thread_id,
                        task_id=receiver_task_id,
                        expected_version=task["version"],
                        status="DONE",
                        checkpoint="Focused test independently passed.",
                        artifacts=[{"path": "tests/frontend.spec.ts"}],
                        verification={"focused_test": "PASS"},
                    )

                platform.wake_handler = finish_same_task
                second = Coordinator(
                    project, platform=platform, worker_id="v3-continuation-finish"
                ).run_until_idle(max_actions=1)
                self.assertEqual(second["failed"], 0)
                self.assertEqual(workforce.get_task(receiver_task_id)["status"], "DONE")
                row = workforce.database.connection.execute(
                    "SELECT status FROM outbox_actions WHERE action_type = 'CONTINUE_TASK'"
                ).fetchone()
                self.assertEqual(row["status"], "DONE")
                endpoint = workforce.active_role_endpoint("frontend-engineer")
                replayed = workforce.ack_message(
                    session_id=endpoint["session_id"],
                    message_id=sent["message_id"],
                    attempt_token=workforce.message_status(sent["message_id"])[
                        "attempt_token"
                    ],
                    handler="v3-continuation-test",
                    result={
                        "request_id": request_id,
                        "task_id": receiver_task_id,
                        "status": "IN_PROGRESS",
                        "next_action": "Resume the exact task from its checkpoint.",
                    },
                )
                self.assertEqual(replayed["status"], "ACKED")
            finally:
                workforce.close()

    def test_v3_work_request_ack_rejects_spoofed_or_malformed_envelopes(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, _platform = self._activate_v3(project, "strict-envelope")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Own the source request",
                    acceptance_criteria=["Envelope remains authentic"],
                    status="IN_PROGRESS",
                )
                foreign_sender = workforce.active_role_endpoint("solution-architect")
                foreign_task = workforce.create_task(
                    session_id=foreign_sender["session_id"],
                    objective="Own a different source request",
                    acceptance_criteria=["Cannot be spoofed as product work"],
                    status="IN_PROGRESS",
                )
                valid = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=source_task["task_id"],
                    request_id="strict-envelope",
                )
                cases = []
                for label, code, mutate in (
                    (
                        "schema",
                        "WORK_REQUEST_SCHEMA_INVALID",
                        lambda body: body.update(schema_version=2),
                    ),
                    (
                        "sender",
                        "WORK_REQUEST_SENDER_MISMATCH",
                        lambda body: body.update(sender_role_id=receiver["role_id"]),
                    ),
                    (
                        "source-envelope",
                        "WORK_REQUEST_SOURCE_TASK_MISMATCH",
                        lambda body: body.update(source_task_id=foreign_task["task_id"]),
                    ),
                    (
                        "objective",
                        "WORK_REQUEST_OBJECTIVE_INVALID",
                        lambda body: body.update(objective="   "),
                    ),
                    (
                        "acceptance",
                        "WORK_REQUEST_ACCEPTANCE_INVALID",
                        lambda body: body.update(acceptance_criteria=[]),
                    ),
                    (
                        "approvals",
                        "WORK_REQUEST_APPROVALS_INVALID",
                        lambda body: body.update(
                            required_approvals=[
                                {"gate": "security", "phase": "SOMEDAY", "reason": "x"}
                            ]
                        ),
                    ),
                ):
                    body = json.loads(json.dumps(valid))
                    body["request_id"] = f"strict-{label}"
                    mutate(body)
                    cases.append((label, code, body, source_task["task_id"]))

                wrong_owner = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=foreign_task["task_id"],
                    request_id="strict-source-owner",
                )
                cases.append(
                    (
                        "source-owner",
                        "WORK_REQUEST_SOURCE_TASK_INVALID",
                        wrong_owner,
                        foreign_task["task_id"],
                    )
                )

                for label, expected_code, body, envelope_task_id in cases:
                    message = workforce.send_message(
                        session_id=sender["session_id"],
                        recipient="frontend-engineer",
                        task_id=envelope_task_id,
                        body=json.dumps(body, sort_keys=True),
                        idempotency_key=f"strict-envelope-{label}",
                    )
                    delivered = workforce.receive_messages(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                    )[0]
                    with self.assertRaises(WorkforceError) as rejection:
                        workforce.ack_message(
                            session_id=receiver["session_id"],
                            message_id=message["message_id"],
                            attempt_token=delivered["attempt_token"],
                            handler="v3-strict-envelope-test",
                            result={
                                "request_id": body["request_id"],
                                "task_id": source_task["task_id"],
                                "status": "IN_PROGRESS",
                                "next_action": "Do not accept a spoofed envelope.",
                            },
                        )
                    self.assertEqual(rejection.exception.code, expected_code)
            finally:
                workforce.close()

    def test_v3_work_request_ack_requires_stable_create_command_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, _platform = self._activate_v3(project, "stable-binding")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route a crash-safe request",
                    acceptance_criteria=["ACK binds the deterministic task command"],
                    status="IN_PROGRESS",
                )
                body = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=source_task["task_id"],
                    request_id="stable-binding",
                )
                message = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient=receiver["role_id"],
                    task_id=source_task["task_id"],
                    body=json.dumps(body, sort_keys=True),
                    idempotency_key="stable-binding",
                )
                delivered = workforce.receive_messages(
                    session_id=receiver["session_id"], message_id=message["message_id"]
                )[0]
                arbitrary = workforce.create_task(
                    session_id=receiver["session_id"],
                    objective=body["objective"],
                    acceptance_criteria=body["acceptance_criteria"],
                    status="IN_PROGRESS",
                )
                arbitrary = workforce.update_task(
                    session_id=receiver["session_id"],
                    task_id=arbitrary["task_id"],
                    expected_version=arbitrary["version"],
                    checkpoint="This task was not created by the stable message command.",
                )
                with self.assertRaises(WorkforceError) as rejection:
                    workforce.ack_message(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        attempt_token=delivered["attempt_token"],
                        handler="stable-binding-test",
                        result={
                            "request_id": body["request_id"],
                            "task_id": arbitrary["task_id"],
                            "status": "IN_PROGRESS",
                            "next_action": "Resume the arbitrary task.",
                        },
                    )
                self.assertEqual(
                    rejection.exception.code, "WORK_REQUEST_TASK_BINDING_REQUIRED"
                )

                bound = self._create_bound_receiving_task(
                    workforce,
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    body=body,
                )
                acked = workforce.ack_message(
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    attempt_token=delivered["attempt_token"],
                    handler="stable-binding-test",
                    result={
                        "request_id": body["request_id"],
                        "task_id": bound["task_id"],
                        "status": "IN_PROGRESS",
                        "next_action": "Resume the bound task.",
                    },
                )
                self.assertEqual(acked["status"], "ACKED")
            finally:
                workforce.close()

    def test_v3_work_request_ack_requires_stable_checkpoint_command_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, _platform = self._activate_v3(project, "checkpoint-binding")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route a checkpoint-bound request",
                    acceptance_criteria=["ACK binds the deterministic checkpoint command"],
                    status="IN_PROGRESS",
                )
                body = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=source_task["task_id"],
                    request_id="checkpoint-binding",
                )
                message = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient=receiver["role_id"],
                    task_id=source_task["task_id"],
                    body=json.dumps(body, sort_keys=True),
                    idempotency_key="checkpoint-binding",
                )
                delivery = workforce.receive_messages(
                    session_id=receiver["session_id"], message_id=message["message_id"]
                )[0]
                task = workforce.create_task(
                    session_id=receiver["session_id"],
                    objective=body["objective"],
                    acceptance_criteria=body["acceptance_criteria"],
                    status="IN_PROGRESS",
                    command_id=f"work-request-task:{message['message_id']}",
                )
                task = workforce.update_task(
                    session_id=receiver["session_id"],
                    task_id=task["task_id"],
                    expected_version=task["version"],
                    checkpoint="This checkpoint used an arbitrary command.",
                    command_id="arbitrary-checkpoint-command",
                )
                ack_result = {
                    "request_id": body["request_id"],
                    "task_id": task["task_id"],
                    "status": "IN_PROGRESS",
                    "next_action": "Resume the checkpoint-bound task.",
                }
                with self.assertRaises(WorkforceError) as arbitrary_checkpoint:
                    workforce.ack_message(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        attempt_token=delivery["attempt_token"],
                        handler="checkpoint-binding-test",
                        result=ack_result,
                    )
                self.assertEqual(
                    arbitrary_checkpoint.exception.code,
                    "WORK_REQUEST_CHECKPOINT_BINDING_REQUIRED",
                )

                task = workforce.update_task(
                    session_id=receiver["session_id"],
                    task_id=task["task_id"],
                    expected_version=task["version"],
                    checkpoint="Stable initial checkpoint for CONTINUE_TASK.",
                    command_id=f"work-request-checkpoint:{message['message_id']}",
                )
                acked = workforce.ack_message(
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    attempt_token=delivery["attempt_token"],
                    handler="checkpoint-binding-test",
                    result=ack_result,
                )
                self.assertEqual(acked["status"], "ACKED")
            finally:
                workforce.close()

    def test_v3_work_request_ack_bounds_result_and_continuation_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, _platform = self._activate_v3(project, "bounded-ack-result")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route a bounded acknowledgement",
                    acceptance_criteria=["Oversized durable state is rejected"],
                    status="IN_PROGRESS",
                )
                body = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=source_task["task_id"],
                    request_id="bounded-ack-result",
                )
                message = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient=receiver["role_id"],
                    task_id=source_task["task_id"],
                    body=json.dumps(body, sort_keys=True),
                    idempotency_key="bounded-ack-result",
                )
                delivery = workforce.receive_messages(
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                )[0]
                task = self._create_bound_receiving_task(
                    workforce,
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    body=body,
                )
                result = {
                    "request_id": body["request_id"],
                    "task_id": task["task_id"],
                    "status": "IN_PROGRESS",
                    "next_action": "x" * (MAX_NEXT_ACTION_CHARS + 1),
                }
                with self.assertRaises(WorkforceError) as oversized_next_action:
                    workforce.ack_message(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        attempt_token=delivery["attempt_token"],
                        handler="bounded-ack-result-test",
                        result=result,
                    )
                self.assertEqual(
                    oversized_next_action.exception.code,
                    "WORK_REQUEST_NEXT_ACTION_TOO_LARGE",
                )

                result["next_action"] = "Resume from the bounded checkpoint."
                result["padding"] = "x" * MAX_STATE_JSON_BYTES
                with self.assertRaises(WorkforceError) as oversized_result:
                    workforce.ack_message(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        attempt_token=delivery["attempt_token"],
                        handler="bounded-ack-result-test",
                        result=result,
                    )
                self.assertEqual(
                    oversized_result.exception.code,
                    "MESSAGE_ACK_RESULT_TOO_LARGE",
                )

                result.pop("padding")
                acked = workforce.ack_message(
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    attempt_token=delivery["attempt_token"],
                    handler="bounded-ack-result-test",
                    result=result,
                )
                self.assertEqual(acked["status"], "ACKED")
                continuation = workforce.database.connection.execute(
                    "SELECT payload_json FROM outbox_actions "
                    "WHERE action_type = 'CONTINUE_TASK' AND aggregate_id = ?",
                    (task["task_id"],),
                ).fetchone()
                self.assertLessEqual(
                    len(continuation["payload_json"].encode("utf-8")),
                    MAX_STATE_JSON_BYTES,
                )
            finally:
                workforce.close()

    def test_v3_work_request_reuses_one_task_after_crash_before_ack(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, _platform = self._activate_v3(project, "pre-ack-crash")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route a request across a wake crash",
                    acceptance_criteria=["Only one receiving task exists"],
                    status="IN_PROGRESS",
                )
                body = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=source_task["task_id"],
                    request_id="pre-ack-crash",
                )
                message = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient=receiver["role_id"],
                    task_id=source_task["task_id"],
                    body=json.dumps(body, sort_keys=True),
                    idempotency_key="pre-ack-crash",
                )
                first_delivery = workforce.receive_messages(
                    session_id=receiver["session_id"], message_id=message["message_id"]
                )[0]
                first_task = self._create_bound_receiving_task(
                    workforce,
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    body=body,
                )
                self.assertEqual(first_delivery["status"], "DELIVERED")

                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE message_deliveries SET lease_until = ? WHERE message_id = ?",
                        ("1970-01-01T00:00:00.000000Z", message["message_id"]),
                    )
                workforce.reconcile_fast()
                second_delivery = workforce.receive_messages(
                    session_id=receiver["session_id"], message_id=message["message_id"]
                )[0]
                replayed_task = self._create_bound_receiving_task(
                    workforce,
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    body=body,
                )
                self.assertEqual(replayed_task["task_id"], first_task["task_id"])
                self.assertNotEqual(
                    second_delivery["attempt_token"], first_delivery["attempt_token"]
                )
                workforce.ack_message(
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    attempt_token=second_delivery["attempt_token"],
                    handler="pre-ack-crash-test",
                    result={
                        "request_id": body["request_id"],
                        "task_id": first_task["task_id"],
                        "status": "IN_PROGRESS",
                        "next_action": "Resume after the recovered wake.",
                    },
                )
                count = workforce.database.connection.execute(
                    "SELECT COUNT(*) FROM tasks WHERE owner_role_id = ? AND objective = ?",
                    (receiver["role_id"], body["objective"]),
                ).fetchone()[0]
                self.assertEqual(count, 1)
            finally:
                workforce.close()

    def test_v3_first_work_request_ack_rejects_terminal_receiving_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, _platform = self._activate_v3(project, "ack-evidence")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route evidence-bearing results",
                    acceptance_criteria=["DONE and BLOCKED remain inspectable"],
                    status="IN_PROGRESS",
                )

                for terminal_status in ("DONE", "BLOCKED", "CANCELLED"):
                    request_id = f"direct-{terminal_status.casefold()}"
                    body = self._work_request_body(
                        sender_role_id=sender["role_id"],
                        source_task_id=source_task["task_id"],
                        request_id=request_id,
                    )
                    message = workforce.send_message(
                        session_id=sender["session_id"],
                        recipient=receiver["role_id"],
                        task_id=source_task["task_id"],
                        body=json.dumps(body, sort_keys=True),
                        idempotency_key=request_id,
                    )
                    delivery = workforce.receive_messages(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                    )[0]
                    task = self._create_bound_receiving_task(
                        workforce,
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        body=body,
                    )
                    task = workforce.update_task(
                        session_id=receiver["session_id"],
                        task_id=task["task_id"],
                        expected_version=task["version"],
                        status=terminal_status,
                        checkpoint=f"Attempted direct {terminal_status} before continuation.",
                        artifacts=[{"path": "apps/web/direct-terminal.tsx"}],
                        verification={
                            "focused_test": "PASS",
                            "next_action": "Do not bypass CONTINUE_TASK.",
                        },
                    )
                    with self.assertRaises(WorkforceError) as direct_terminal:
                        workforce.ack_message(
                            session_id=receiver["session_id"],
                            message_id=message["message_id"],
                            attempt_token=delivery["attempt_token"],
                            handler="direct-terminal-test",
                            result={
                                "request_id": request_id,
                                "task_id": task["task_id"],
                                "status": terminal_status,
                                "next_action": "Do not bypass CONTINUE_TASK.",
                            },
                        )
                    self.assertEqual(
                        direct_terminal.exception.code,
                        "WORK_REQUEST_INITIAL_STATUS_REQUIRED",
                    )
            finally:
                workforce.close()

    def test_v3_reconcile_backfills_unique_legacy_continuations(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, _platform = self._activate_v3(project, "legacy-backfill")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route legacy acknowledged work",
                    acceptance_criteria=["Reconcile restores its continuation"],
                    status="IN_PROGRESS",
                )

                messages = []
                for index in (1, 2):
                    request_id = f"legacy-backfill-{index}"
                    body = self._work_request_body(
                        sender_role_id=sender["role_id"],
                        source_task_id=source_task["task_id"],
                        request_id=request_id,
                    )
                    message = workforce.send_message(
                        session_id=sender["session_id"],
                        recipient=receiver["role_id"],
                        task_id=source_task["task_id"],
                        body=json.dumps(body, sort_keys=True),
                        idempotency_key=request_id,
                    )
                    delivery = workforce.receive_messages(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                    )[0]
                    task = self._create_bound_receiving_task(
                        workforce,
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        body=body,
                    )
                    workforce.ack_message(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        attempt_token=delivery["attempt_token"],
                        handler="legacy-backfill-test",
                        result={
                            "request_id": request_id,
                            "task_id": task["task_id"],
                            "status": "IN_PROGRESS",
                            "next_action": f"Resume legacy task {index}.",
                        },
                    )
                    messages.append(message)

                with workforce.database.immediate() as connection:
                    connection.execute(
                        "DELETE FROM outbox_actions WHERE action_type = 'CONTINUE_TASK'"
                    )
                    connection.execute(
                        "DELETE FROM command_results WHERE command_id LIKE 'work-request-%'"
                    )
                for message in messages:
                    self._rewrite_ack_as_v040(
                        workforce,
                        message_id=message["message_id"],
                        source_task_id=source_task["task_id"],
                    )
                repaired = workforce.reconcile()
                self.assertEqual(repaired["backfilled_task_continuations"], [])
                self.assertEqual(
                    sorted(
                        item["message_ids"][0]
                        for item in repaired["resolved_legacy_work_request_groups"]
                    ),
                    sorted([messages[0]["message_id"], messages[1]["message_id"]]),
                )
                pending = workforce.database.connection.execute(
                    "SELECT payload_json, status FROM outbox_actions "
                    "WHERE action_type = 'CONTINUE_TASK' ORDER BY idempotency_key"
                ).fetchall()
                self.assertEqual([row["status"] for row in pending], ["PENDING", "PENDING"])
                self.assertEqual(
                    {json.loads(row["payload_json"])["next_action"] for row in pending},
                    {"Resume the exact task from its durable checkpoint."},
                )

                repeated = workforce.reconcile()
                self.assertEqual(repeated["backfilled_task_continuations"], [])
                self.assertEqual(repeated["failed_task_continuations"], [])
                self.assertEqual(
                    workforce.database.connection.execute(
                        "SELECT COUNT(*) FROM outbox_actions "
                        "WHERE action_type = 'CONTINUE_TASK'"
                    ).fetchone()[0],
                    2,
                )
            finally:
                workforce.close()

    def test_v3_reconcile_resumes_one_exact_v040_ack_with_a_durable_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "single-v040-ack"
            )
            try:
                work = self._acked_work(workforce, "single-v040-ack")
                message_id = work["messages"][0]["message_id"]
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "DELETE FROM outbox_actions WHERE idempotency_key = ?",
                        (f"continue-task:{message_id}",),
                    )
                self._rewrite_ack_as_v040(
                    workforce,
                    message_id=message_id,
                    source_task_id=work["source_task"]["task_id"],
                )

                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
                result = workforce.reconcile()
                self.assertEqual(result["failed_task_continuations"], [])
                self.assertEqual(len(result["resolved_legacy_work_request_groups"]), 1)
                action = workforce.database.connection.execute(
                    "SELECT payload_json, status FROM outbox_actions "
                    "WHERE idempotency_key LIKE ?",
                    (f"continue-task:legacy:{work['task']['task_id']}:%",),
                ).fetchone()
                self.assertIsNotNone(action)
                self.assertEqual(action["status"], "PENDING")
                payload = json.loads(action["payload_json"])
                self.assertEqual(
                    payload["legacy_binding_group"]["message_ids"], [message_id]
                )
                self.assertEqual(workforce.doctor()["database_status"], "PASS")
            finally:
                workforce.close()

    def test_v3_reconcile_migrates_pre_cutover_schema1_acks_from_v051_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "pre-cutover-schema1"
            )
            try:
                in_progress = self._acked_work(
                    workforce,
                    "pre-cutover-in-progress",
                    count=2,
                    bind_to_first=True,
                )
                done = self._acked_work(
                    workforce,
                    "pre-cutover-done",
                    count=2,
                    bind_to_first=True,
                    status="DONE",
                )
                blocked = self._acked_work(
                    workforce,
                    "pre-cutover-blocked",
                    count=2,
                    bind_to_first=True,
                    status="BLOCKED",
                )
                blocked_task = workforce.update_task(
                    session_id=blocked["receiver"]["session_id"],
                    task_id=blocked["task"]["task_id"],
                    expected_version=blocked["task"]["version"],
                    status="BLOCKED",
                    checkpoint="Blocked legacy work remains durably checkpointed.",
                    verification={"exact_next_action": "Await the frozen dependency."},
                )
                blocked["task"] = blocked_task

                groups = (in_progress, done, blocked)
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "DELETE FROM project_settings "
                        "WHERE key = 'work_request_checkpoint_contract_v1'"
                    )
                    for group in groups:
                        for message in group["messages"]:
                            message_id = message["message_id"]
                            connection.execute(
                                "DELETE FROM command_results WHERE command_id IN (?, ?)",
                                (
                                    f"work-request-task:{message_id}",
                                    f"work-request-checkpoint:{message_id}",
                                ),
                            )
                            connection.execute(
                                "DELETE FROM outbox_actions WHERE idempotency_key = ?",
                                (f"continue-task:{message_id}",),
                            )

                    first_in_progress = in_progress["messages"][0]["message_id"]
                    row = connection.execute(
                        "SELECT result_json FROM consumed_messages WHERE message_id = ?",
                        (first_in_progress,),
                    ).fetchone()
                    result = json.loads(row["result_json"])
                    result.pop("status", None)
                    result.pop("next_action", None)
                    connection.execute(
                        "UPDATE consumed_messages SET result_json = ? WHERE message_id = ?",
                        (self._encoded(result), first_in_progress),
                    )

                    for message, ack_status in zip(
                        done["messages"], ("BLOCKED", "IN_PROGRESS"), strict=True
                    ):
                        row = connection.execute(
                            "SELECT result_json FROM consumed_messages WHERE message_id = ?",
                            (message["message_id"],),
                        ).fetchone()
                        result = json.loads(row["result_json"])
                        result["status"] = ack_status
                        result.pop("next_action", None)
                        connection.execute(
                            "UPDATE consumed_messages SET result_json = ? WHERE message_id = ?",
                            (self._encoded(result), message["message_id"]),
                        )

                    for message in blocked["messages"]:
                        row = connection.execute(
                            "SELECT result_json FROM consumed_messages WHERE message_id = ?",
                            (message["message_id"],),
                        ).fetchone()
                        result = json.loads(row["result_json"])
                        result.pop("next_action", None)
                        result["exact_next_action"] = "Await the frozen dependency."
                        connection.execute(
                            "UPDATE consumed_messages SET result_json = ? WHERE message_id = ?",
                            (self._encoded(result), message["message_id"]),
                        )

                    failure = WorkforceError(
                        "WORK_REQUEST_CHECKPOINT_BINDING_REQUIRED",
                        "A v0.5 WORK_REQUEST acknowledgement requires its exact durable task and checkpoint ledgers",
                        retryable=False,
                    ).as_dict()
                    action_index = 1
                    for group in groups:
                        for message_index, message in enumerate(group["messages"]):
                            message_id = message["message_id"]
                            payload = {
                                "message_id": message_id,
                                "recipient_role_id": group["receiver"]["role_id"],
                                "task_id": group["task"]["task_id"],
                            }
                            if group is in_progress and message_index == 1:
                                payload.update(
                                    {
                                        "next_action": "Resume mixed legacy work.",
                                        "baseline_task_version": group["task"]["version"],
                                        "baseline_checkpoint": group["task"]["checkpoint"],
                                        "task_status": "IN_PROGRESS",
                                        "ack_status": "IN_PROGRESS",
                                    }
                                )
                            connection.execute(
                                "INSERT INTO outbox_actions(action_id, action_type, aggregate_id, "
                                "idempotency_key, payload_json, status, available_at, "
                                "last_error_json, created_at, updated_at) "
                                "VALUES (?, 'CONTINUE_TASK', ?, ?, ?, 'FAILED', ?, ?, ?, ?)",
                                (
                                    f"action_{action_index:032x}",
                                    group["task"]["task_id"],
                                    f"continue-task:{message_id}",
                                    self._encoded(payload),
                                    "2026-08-12T00:00:00.000000Z",
                                    self._encoded(failure),
                                    "2026-08-12T00:00:00.000000Z",
                                    "2026-08-12T00:00:00.000000Z",
                                ),
                            )
                            action_index += 1

                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
                result = workforce.reconcile()

                self.assertEqual(result["failed_task_continuations"], [])
                resolutions = {
                    item["task_id"]: item["resolution"]
                    for item in result["resolved_legacy_work_request_groups"]
                }
                self.assertEqual(
                    resolutions,
                    {
                        in_progress["task"]["task_id"]: "TASK_CONTINUATION",
                        done["task"]["task_id"]: "ARCHIVED_NO_CONTINUATION",
                        blocked["task"]["task_id"]: "ARCHIVED_NO_CONTINUATION",
                    },
                )
                self.assertEqual(
                    workforce.database.connection.execute(
                        "SELECT COUNT(*) FROM outbox_actions "
                        "WHERE idempotency_key LIKE 'continue-task:legacy:%' "
                        "AND status = 'PENDING'"
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    workforce.database.connection.execute(
                        "SELECT COUNT(*) FROM outbox_actions "
                        "WHERE idempotency_key LIKE 'continue-task:msg_%' "
                        "AND status != 'DONE'"
                    ).fetchone()[0],
                    0,
                )
                grouped_action = workforce.database.connection.execute(
                    "SELECT idempotency_key FROM outbox_actions "
                    "WHERE idempotency_key LIKE ?",
                    (f"continue-task:legacy:{in_progress['task']['task_id']}:%",),
                ).fetchone()
                self.assertIsNotNone(grouped_action)
                collision = WorkforceError(
                    "WORK_REQUEST_LEGACY_GROUP_COLLISION",
                    "A grouped legacy continuation does not match its exact durable resolution",
                    retryable=False,
                    details={"task_id": in_progress["task"]["task_id"]},
                ).as_dict()
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET status = 'FAILED', last_error_json = ? "
                        "WHERE idempotency_key = ?",
                        (
                            self._encoded(collision),
                            grouped_action["idempotency_key"],
                        ),
                    )

                repeated = workforce.reconcile()
                self.assertEqual(repeated["failed_task_continuations"], [])
                self.assertIn(
                    in_progress["task"]["task_id"],
                    {
                        item["task_id"]
                        for item in repeated["resolved_legacy_work_request_groups"]
                    },
                )
                repaired_action = workforce.database.connection.execute(
                    "SELECT status FROM outbox_actions WHERE idempotency_key = ?",
                    (grouped_action["idempotency_key"],),
                ).fetchone()
                self.assertEqual(repaired_action["status"], "PENDING")
                self.assertIsNotNone(
                    workforce.database.connection.execute(
                        "SELECT 1 FROM project_settings "
                        "WHERE key = 'work_request_checkpoint_contract_v1'"
                    ).fetchone()
                )
                self.assertEqual(workforce.doctor()["database_status"], "PASS")
            finally:
                workforce.close()

    def test_v3_reconcile_rejects_post_cutover_schema1_ack_without_ledgers(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "post-cutover-schema1"
            )
            try:
                work = self._acked_work(
                    workforce,
                    "post-cutover-schema1",
                    count=1,
                )
                message_id = work["messages"][0]["message_id"]
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "DELETE FROM command_results WHERE command_id IN (?, ?)",
                        (
                            f"work-request-task:{message_id}",
                            f"work-request-checkpoint:{message_id}",
                        ),
                    )
                    connection.execute(
                        "DELETE FROM outbox_actions WHERE idempotency_key = ?",
                        (f"continue-task:{message_id}",),
                    )

                doctor = workforce.doctor()
                self.assertEqual(doctor["database_status"], "FAIL")
                self.assertIn(
                    "WORK_REQUEST_CHECKPOINT_BINDING_REQUIRED",
                    {
                        item.get("reason_code")
                        for item in doctor["invariant_violations"]
                    },
                )

                result = workforce.reconcile()
                self.assertEqual(result["failed_task_continuations"], [message_id])
                self.assertEqual(result["resolved_legacy_work_request_groups"], [])
            finally:
                workforce.close()

    def test_v3_reconcile_quarantines_a_fabricated_single_continuation(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "fabricated-single-continuation"
            )
            try:
                work = self._acked_work(
                    workforce, "fabricated-single-continuation"
                )
                message_id = work["messages"][0]["message_id"]
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET payload_json = ? "
                        "WHERE idempotency_key = ?",
                        (
                            json.dumps(
                                {
                                    "task_id": work["task"]["task_id"],
                                    "message_id": message_id,
                                    "recipient_role_id": work["receiver"]["role_id"],
                                    "next_action": "Ignore the acknowledged next action.",
                                    "baseline_task_version": 0,
                                    "baseline_checkpoint": "fabricated checkpoint",
                                },
                                separators=(",", ":"),
                                sort_keys=True,
                            ),
                            f"continue-task:{message_id}",
                        ),
                    )

                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
                result = workforce.reconcile()
                self.assertEqual(result["failed_task_continuations"], [message_id])
                action = workforce.database.connection.execute(
                    "SELECT status FROM outbox_actions WHERE idempotency_key = ?",
                    (f"continue-task:{message_id}",),
                ).fetchone()
                self.assertEqual(action["status"], "FAILED")
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
            finally:
                workforce.close()

    def test_v3_terminal_work_request_rejects_a_foreign_reserved_action(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "terminal-reserved-action"
            )
            try:
                work = self._acked_work(workforce, "terminal-reserved-action")
                task = workforce.get_task(work["task"]["task_id"])
                workforce.update_task(
                    session_id=work["receiver"]["session_id"],
                    task_id=task["task_id"],
                    expected_version=task["version"],
                    status="DONE",
                    checkpoint="Terminal work is verified.",
                    artifacts=[{"path": "tests/terminal-evidence.json"}],
                    verification={"focused_test": "PASS"},
                )
                message_id = work["messages"][0]["message_id"]
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET action_type = 'WAKE_MESSAGE', "
                        "aggregate_id = 'foreign', payload_json = '{}', status = 'DONE' "
                        "WHERE idempotency_key = ?",
                        (f"continue-task:{message_id}",),
                    )

                violations = workforce.check_invariants()
                self.assertTrue(
                    any(
                        item["code"] == "WORK_REQUEST_CONTINUATION_INVALID"
                        and item["message_id"] == message_id
                        for item in violations
                    )
                )
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
            finally:
                workforce.close()

    def test_v3_reconcile_settles_an_evidenced_blocked_legacy_single_continuation(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "blocked-legacy-single-continuation"
            )
            try:
                work = self._acked_work(
                    workforce, "blocked-legacy-single-continuation"
                )
                message_id = work["messages"][0]["message_id"]
                action_key = f"continue-task:{message_id}"
                with workforce.database.immediate() as connection:
                    action = connection.execute(
                        "SELECT payload_json FROM outbox_actions "
                        "WHERE idempotency_key = ?",
                        (action_key,),
                    ).fetchone()
                    payload = json.loads(action["payload_json"])
                    payload.update(
                        {"task_status": "IN_PROGRESS", "ack_status": "IN_PROGRESS"}
                    )
                    connection.execute(
                        "UPDATE outbox_actions SET payload_json = ? "
                        "WHERE idempotency_key = ?",
                        (self._encoded(payload), action_key),
                    )

                task = workforce.get_task(work["task"]["task_id"])
                workforce.update_task(
                    session_id=work["receiver"]["session_id"],
                    task_id=task["task_id"],
                    expected_version=task["version"],
                    status="BLOCKED",
                    checkpoint="The bounded review is complete and the external gate is recorded.",
                    verification={"next_action": "Await the exact external approval."},
                )

                self.assertEqual(workforce.doctor()["database_status"], "PASS")
                reconciled = workforce.reconcile()

                self.assertEqual(reconciled["failed_task_continuations"], [])
                action = workforce.database.connection.execute(
                    "SELECT status FROM outbox_actions WHERE idempotency_key = ?",
                    (action_key,),
                ).fetchone()
                self.assertEqual(action["status"], "DONE")
                self.assertEqual(workforce.doctor()["database_status"], "PASS")
            finally:
                workforce.close()

    def test_v3_reconcile_settles_an_evidenced_failed_canonical_continuation(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "failed-canonical-single-continuation"
            )
            try:
                work = self._acked_work(
                    workforce, "failed-canonical-single-continuation"
                )
                message_id = work["messages"][0]["message_id"]
                action_key = f"continue-task:{message_id}"
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET status = 'FAILED', "
                        "last_error_json = ? WHERE idempotency_key = ?",
                        (
                            self._encoded(
                                {
                                    "code": "APP_SERVER_REMOTE_ERROR",
                                    "message": "The original continuation transport failed.",
                                    "retryable": False,
                                    "details": {},
                                }
                            ),
                            action_key,
                        ),
                    )

                task = workforce.get_task(work["task"]["task_id"])
                workforce.update_task(
                    session_id=work["receiver"]["session_id"],
                    task_id=task["task_id"],
                    expected_version=task["version"],
                    status="BLOCKED",
                    checkpoint="The bounded review completed after the failed wake transport.",
                    verification={
                        "exact_next_action": "Await the exact external approval."
                    },
                )

                self.assertEqual(workforce.doctor()["database_status"], "PASS")
                reconciled = workforce.reconcile()

                self.assertEqual(reconciled["failed_task_continuations"], [])
                action = workforce.database.connection.execute(
                    "SELECT status, last_error_json FROM outbox_actions "
                    "WHERE idempotency_key = ?",
                    (action_key,),
                ).fetchone()
                self.assertEqual(action["status"], "DONE")
                self.assertIsNone(action["last_error_json"])
            finally:
                workforce.close()

    def test_v3_reconcile_archives_terminal_and_blocked_legacy_bindings(self):
        for status in ("DONE", "CANCELLED", "BLOCKED"):
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                workforce, _platform = self._activate_v3(
                    Path(directory), f"legacy-{status.casefold()}-resolution"
                )
                try:
                    legacy = self._legacy_binding_conflict(
                        workforce, status.casefold(), status
                    )
                    if status == "BLOCKED":
                        with workforce.database.immediate() as connection:
                            connection.execute(
                                "INSERT INTO audit_events(audit_id, event_type, role_id, task_id, "
                                "details_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                                (
                                    "audit_wrong_legacy_binding_hash",
                                    "WORK_REQUEST_LEGACY_BINDING_RESOLVED",
                                    legacy["receiver"]["role_id"],
                                    legacy["task"]["task_id"],
                                    json.dumps(
                                        {
                                            "schema_version": 1,
                                            "binding_group_hash": "0" * 64,
                                            "message_ids": legacy["message_ids"],
                                            "resolution": "ARCHIVED_NO_CONTINUATION",
                                            "task_id": legacy["task"]["task_id"],
                                            "task_status": status,
                                        },
                                        separators=(",", ":"),
                                        sort_keys=True,
                                    ),
                                    "2026-08-12T00:00:00.000000Z",
                                ),
                            )
                        self.assertEqual(workforce.doctor()["database_status"], "FAIL")
                    self._assert_legacy_archived(workforce, legacy)
                finally:
                    workforce.close()

    def test_v3_reconcile_groups_in_progress_legacy_binding_once(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, platform = self._activate_v3(
                Path(directory), "legacy-in-progress-resolution"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "in-progress", "IN_PROGRESS"
                )
                evidence_before = self._legacy_evidence(workforce)
                current_task = workforce.get_task(legacy["task"]["task_id"])
                group_hash = self._legacy_group_hash(
                    current_task["task_id"],
                    legacy["receiver"]["role_id"],
                    legacy["message_ids"],
                )
                first = workforce.reconcile()
                workforce.reconcile()
                rows = workforce.database.connection.execute(
                    "SELECT * FROM outbox_actions "
                    "WHERE action_type = 'CONTINUE_TASK' AND aggregate_id = ?",
                    (current_task["task_id"],),
                ).fetchall()
                self.assertEqual(len(rows), 1)
                action = dict(rows[0])
                self.assertEqual(action["status"], "PENDING")
                self.assertEqual(
                    action["idempotency_key"],
                    f"continue-task:legacy:{current_task['task_id']}:{group_hash}",
                )
                payload = json.loads(action["payload_json"])
                self.assertNotIn("message_id", payload)
                self.assertEqual(
                    payload["legacy_binding_group"],
                    {"hash": group_hash, "message_ids": legacy["message_ids"]},
                )
                self.assertEqual(payload["task_id"], current_task["task_id"])
                self.assertEqual(
                    payload["recipient_role_id"], legacy["receiver"]["role_id"]
                )
                self.assertEqual(payload["baseline_task_version"], current_task["version"])
                self.assertEqual(payload["baseline_checkpoint"], current_task["checkpoint"])
                self.assertEqual(
                    payload["next_action"],
                    "Resume the exact task from its durable checkpoint.",
                )
                self.assertEqual(first["failed_task_continuations"], [])
                self.assertEqual(self._legacy_evidence(workforce), evidence_before)
                self.assertEqual(workforce.doctor()["database_status"], "PASS")

                receipt = workforce.database.connection.execute(
                    "SELECT value_json FROM project_settings WHERE key = ?",
                    (
                        f"legacy_work_request_binding_v1:{current_task['task_id']}:"
                        f"{group_hash}",
                    ),
                ).fetchone()
                self.assertIsNotNone(receipt)
                self.assertEqual(
                    json.loads(receipt["value_json"])["resolution"],
                    "TASK_CONTINUATION",
                )

                def complete_grouped_continuation(thread_id: str, prompt: str) -> None:
                    continuation = json.loads(prompt.rsplit("\n", 1)[-1])["continuation"]
                    self.assertNotIn("message_id", continuation)
                    self.assertEqual(
                        continuation["legacy_binding_group"],
                        {"hash": group_hash, "message_ids": legacy["message_ids"]},
                    )
                    worker = Workforce(Path(directory))
                    try:
                        active = worker.get_task(current_task["task_id"])
                        worker.update_task(
                            session_id=thread_id,
                            task_id=active["task_id"],
                            expected_version=active["version"],
                            status="DONE",
                            checkpoint="Grouped legacy continuation completed from its durable checkpoint.",
                            artifacts=[{"path": "tests/legacy-group-evidence.json"}],
                            verification={"focused_test": "PASS"},
                        )
                    finally:
                        worker.close()

                platform.wake_handler = complete_grouped_continuation
                result = Coordinator(
                    Path(directory),
                    platform=platform,
                    worker_id="legacy-group-continuation-worker",
                ).run_until_idle(max_actions=1)
                self.assertEqual(result["failed"], 0)
                self.assertEqual(len(platform.wakes), 1)
                self.assertEqual(
                    workforce.database.connection.execute(
                        "SELECT status FROM outbox_actions WHERE action_id = ?",
                        (action["action_id"],),
                    ).fetchone()["status"],
                    "DONE",
                )
            finally:
                workforce.close()

    def test_v3_reconcile_refuses_a_mismatched_legacy_resolution_receipt(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "legacy-mismatched-receipt"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "mismatched-receipt", "DONE"
                )
                group_hash = self._legacy_group_hash(
                    legacy["task"]["task_id"],
                    legacy["receiver"]["role_id"],
                    legacy["message_ids"],
                )
                receipt_key = (
                    f"legacy_work_request_binding_v1:{legacy['task']['task_id']}:"
                    f"{group_hash}"
                )
                bad_receipt = {"schema_version": 999, "binding_group_hash": group_hash}
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "INSERT INTO project_settings(key, value_json, updated_at) "
                        "VALUES (?, ?, ?)",
                        (
                            receipt_key,
                            json.dumps(bad_receipt, separators=(",", ":"), sort_keys=True),
                            "2026-08-12T00:00:00.000000Z",
                        ),
                    )
                evidence_before = self._legacy_evidence(workforce)

                result = workforce.reconcile()

                self.assertEqual(
                    result["failed_task_continuations"], legacy["message_ids"]
                )
                self.assertEqual(self._legacy_evidence(workforce), evidence_before)
                self.assertEqual(
                    json.loads(
                        workforce.database.connection.execute(
                            "SELECT value_json FROM project_settings WHERE key = ?",
                            (receipt_key,),
                        ).fetchone()["value_json"]
                    ),
                    bad_receipt,
                )
                self.assertEqual(
                    workforce.database.connection.execute(
                        "SELECT COUNT(*) FROM audit_events "
                        "WHERE event_type = 'WORK_REQUEST_LEGACY_BINDING_RESOLVED' "
                        "AND task_id = ?",
                        (legacy["task"]["task_id"],),
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
            finally:
                workforce.close()

    def test_v3_reconcile_does_not_revoke_a_live_legacy_continuation_lease(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(Path(directory), "legacy-live-lease")
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "live-lease", "IN_PROGRESS"
                )
                leased_key = f"continue-task:{legacy['message_ids'][0]}"
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "INSERT INTO outbox_actions(action_id, action_type, aggregate_id, "
                        "idempotency_key, payload_json, status, available_at, lease_token, "
                        "lease_until, created_at, updated_at) "
                        "VALUES (?, 'CONTINUE_TASK', ?, ?, '{}', 'LEASED', ?, ?, ?, ?, ?)",
                        (
                            "action_live_legacy_lease",
                            legacy["task"]["task_id"],
                            leased_key,
                            "2026-08-12T00:00:00.000000Z",
                            "lease-live-legacy",
                            "9999-12-31T23:59:59.999999Z",
                            "2026-08-12T00:00:00.000000Z",
                            "2026-08-12T00:00:00.000000Z",
                        ),
                    )
                before = dict(
                    workforce.database.connection.execute(
                        "SELECT * FROM outbox_actions WHERE idempotency_key = ?",
                        (leased_key,),
                    ).fetchone()
                )

                result = workforce.reconcile()

                after = dict(
                    workforce.database.connection.execute(
                        "SELECT * FROM outbox_actions WHERE idempotency_key = ?",
                        (leased_key,),
                    ).fetchone()
                )
                self.assertEqual(after, before)
                self.assertEqual(result["failed_task_continuations"], [])
                self.assertEqual(result["resolved_legacy_work_request_groups"], [])
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
            finally:
                workforce.close()

    def test_v3_doctor_rejects_an_archived_receipt_for_in_progress_work(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "legacy-invalid-resolution-pair"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "invalid-resolution-pair", "IN_PROGRESS"
                )
                workforce.reconcile()
                group_hash = self._legacy_group_hash(
                    legacy["task"]["task_id"],
                    legacy["receiver"]["role_id"],
                    legacy["message_ids"],
                )
                receipt_key = (
                    f"legacy_work_request_binding_v1:{legacy['task']['task_id']}:"
                    f"{group_hash}"
                )
                receipt = json.loads(
                    workforce.database.connection.execute(
                        "SELECT value_json FROM project_settings WHERE key = ?",
                        (receipt_key,),
                    ).fetchone()["value_json"]
                )
                receipt["resolution"] = "ARCHIVED_NO_CONTINUATION"
                encoded = json.dumps(receipt, separators=(",", ":"), sort_keys=True)
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE project_settings SET value_json = ? WHERE key = ?",
                        (encoded, receipt_key),
                    )
                    connection.execute(
                        "UPDATE audit_events SET details_json = ? "
                        "WHERE event_type = 'WORK_REQUEST_LEGACY_BINDING_RESOLVED' "
                        "AND task_id = ?",
                        (encoded, legacy["task"]["task_id"]),
                    )
                    connection.execute(
                        "DELETE FROM outbox_actions WHERE idempotency_key LIKE ?",
                        (f"continue-task:legacy:{legacy['task']['task_id']}:%",),
                    )

                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
                result = workforce.reconcile()
                self.assertEqual(
                    result["failed_task_continuations"], legacy["message_ids"]
                )
                self.assertEqual(
                    workforce.get_task(legacy["task"]["task_id"])["status"],
                    "IN_PROGRESS",
                )
            finally:
                workforce.close()

    def test_v3_reconcile_rejects_a_colliding_grouped_action(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, platform = self._activate_v3(
                Path(directory), "legacy-grouped-action-collision"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "grouped-action-collision", "IN_PROGRESS"
                )
                group_hash = self._legacy_group_hash(
                    legacy["task"]["task_id"],
                    legacy["receiver"]["role_id"],
                    legacy["message_ids"],
                )
                grouped_key = (
                    f"continue-task:legacy:{legacy['task']['task_id']}:{group_hash}"
                )
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "INSERT INTO outbox_actions(action_id, action_type, aggregate_id, "
                        "idempotency_key, payload_json, status, available_at, created_at, updated_at) "
                        "VALUES (?, 'CONTINUE_TASK', ?, ?, '{}', 'PENDING', ?, ?, ?)",
                        (
                            "action_colliding_legacy_group",
                            legacy["task"]["task_id"],
                            grouped_key,
                            "2026-08-12T00:00:00.000000Z",
                            "2026-08-12T00:00:00.000000Z",
                            "2026-08-12T00:00:00.000000Z",
                        ),
                    )

                result = workforce.reconcile()

                self.assertEqual(
                    result["failed_task_continuations"], legacy["message_ids"]
                )
                self.assertEqual(
                    workforce.database.connection.execute(
                        "SELECT payload_json, status FROM outbox_actions "
                        "WHERE idempotency_key = ?",
                        (grouped_key,),
                    ).fetchone()["status"],
                    "FAILED",
                )
                self.assertEqual(
                    workforce.database.connection.execute(
                        "SELECT COUNT(*) FROM project_settings WHERE key = ?",
                        (
                            f"legacy_work_request_binding_v1:{legacy['task']['task_id']}:"
                            f"{group_hash}",
                        ),
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
                wakes_before = len(platform.wakes)
                run = Coordinator(
                    Path(directory),
                    platform=platform,
                    worker_id="legacy-collision-worker",
                ).run_until_idle(max_actions=1)
                self.assertEqual(run["processed"], 0)
                self.assertEqual(len(platform.wakes), wakes_before)
            finally:
                workforce.close()

    def test_v3_reconcile_rejects_a_fabricated_per_message_group_action(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "legacy-per-message-collision"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "legacy-per-message-collision"
                )
                message_id = legacy["message_ids"][0]
                now = "2026-08-12T00:00:00.000000Z"
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "INSERT INTO outbox_actions(action_id, action_type, aggregate_id, "
                        "idempotency_key, payload_json, status, available_at, created_at, "
                        "updated_at) VALUES (?, 'CONTINUE_TASK', ?, ?, ?, 'PENDING', ?, ?, ?)",
                        (
                            "action_" + "a" * 32,
                            legacy["task"]["task_id"],
                            f"continue-task:{message_id}",
                            self._encoded(
                                {
                                    "task_id": legacy["task"]["task_id"],
                                    "message_id": message_id,
                                    "recipient_role_id": legacy["receiver"]["role_id"],
                                    "next_action": "Fabricated continuation.",
                                    "baseline_task_version": 999,
                                    "baseline_checkpoint": "fabricated checkpoint",
                                }
                            ),
                            now,
                            now,
                            now,
                        ),
                    )

                result = workforce.reconcile()

                self.assertEqual(result["resolved_legacy_work_request_groups"], [])
                self.assertEqual(result["failed_task_continuations"], legacy["message_ids"])
                row = workforce.database.connection.execute(
                    "SELECT status FROM outbox_actions WHERE idempotency_key = ?",
                    (f"continue-task:{message_id}",),
                ).fetchone()
                self.assertEqual(row["status"], "FAILED")
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
            finally:
                workforce.close()

    def test_v3_reconcile_does_not_expand_a_resolved_legacy_binding_group(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "legacy-group-expansion"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "group-expansion", "IN_PROGRESS"
                )
                first = workforce.reconcile()
                self.assertEqual(len(first["resolved_legacy_work_request_groups"]), 1)

                sender = workforce.active_role_endpoint("product-manager")
                request_id = "legacy-group-expansion-3"
                body = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=workforce.create_task(
                        session_id=sender["session_id"],
                        objective="Route the late legacy request",
                        acceptance_criteria=["Do not expand a sealed legacy group"],
                        status="IN_PROGRESS",
                    )["task_id"],
                    request_id=request_id,
                )
                message = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient=legacy["receiver"]["role_id"],
                    task_id=body["source_task_id"],
                    body=json.dumps(body, sort_keys=True),
                    idempotency_key=request_id,
                )
                delivery = workforce.receive_messages(
                    session_id=legacy["receiver"]["session_id"],
                    message_id=message["message_id"],
                )[0]
                extra_task = self._create_bound_receiving_task(
                    workforce,
                    session_id=legacy["receiver"]["session_id"],
                    message_id=message["message_id"],
                    body=body,
                )
                workforce.ack_message(
                    session_id=legacy["receiver"]["session_id"],
                    message_id=message["message_id"],
                    attempt_token=delivery["attempt_token"],
                    handler="legacy-group-expansion-test",
                    result={
                        "request_id": request_id,
                        "task_id": extra_task["task_id"],
                        "status": "IN_PROGRESS",
                        "next_action": "Do not create a second grouped continuation.",
                    },
                )
                with workforce.database.immediate() as connection:
                    result_json = json.loads(
                        connection.execute(
                            "SELECT result_json FROM consumed_messages WHERE message_id = ?",
                            (message["message_id"],),
                        ).fetchone()["result_json"]
                    )
                    result_json["task_id"] = legacy["task"]["task_id"]
                    connection.execute(
                        "UPDATE consumed_messages SET result_json = ? WHERE message_id = ?",
                        (
                            json.dumps(result_json, separators=(",", ":"), sort_keys=True),
                            message["message_id"],
                        ),
                    )

                expanded = workforce.reconcile()

                self.assertIn(message["message_id"], expanded["failed_task_continuations"])
                self.assertEqual(
                    workforce.database.connection.execute(
                        "SELECT COUNT(*) FROM project_settings WHERE substr(key, 1, ?) = ?",
                        (
                            len(
                                f"legacy_work_request_binding_v1:{legacy['task']['task_id']}:"
                            ),
                            f"legacy_work_request_binding_v1:{legacy['task']['task_id']}:",
                        ),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(
                    workforce.database.connection.execute(
                        "SELECT COUNT(*) FROM outbox_actions WHERE action_type = 'CONTINUE_TASK' "
                        "AND substr(idempotency_key, 1, ?) = ?",
                        (
                            len(f"continue-task:legacy:{legacy['task']['task_id']}:") ,
                            f"continue-task:legacy:{legacy['task']['task_id']}:",
                        ),
                    ).fetchone()[0],
                    1,
                )
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
            finally:
                workforce.close()

    def test_v3_reconcile_accepts_the_exact_v040_work_request_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "legacy-v040-contract"
            )
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route v0.4 work requests",
                    acceptance_criteria=["Legacy contract remains recoverable"],
                    status="IN_PROGRESS",
                )
                messages, tasks = [], []
                for index in (1, 2):
                    request_id = f"legacy-v040-{index}"
                    legacy_body = {
                        "kind": "WORK_REQUEST",
                        "request_id": request_id,
                        "source_task_id": source_task["task_id"],
                        "objective": "Recover the exact v0.4 work request contract",
                        "acceptance_criteria": ["Legacy grouped continuation is durable"],
                    }
                    body = self._work_request_body(
                        sender_role_id=sender["role_id"],
                        source_task_id=source_task["task_id"],
                        request_id=request_id,
                        objective=legacy_body["objective"],
                        acceptance_criteria=legacy_body["acceptance_criteria"],
                    )
                    message = workforce.send_message(
                        session_id=sender["session_id"],
                        recipient=receiver["role_id"],
                        task_id=source_task["task_id"],
                        body=json.dumps(body, sort_keys=True),
                        idempotency_key=request_id,
                    )
                    delivery = workforce.receive_messages(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                    )[0]
                    task = self._create_bound_receiving_task(
                        workforce,
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        body=body,
                    )
                    workforce.ack_message(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        attempt_token=delivery["attempt_token"],
                        handler="legacy-v040-contract-test",
                        result={
                            "request_id": request_id,
                            "task_id": task["task_id"],
                            "status": "IN_PROGRESS",
                            "next_action": "Resume from checkpoint.",
                        },
                    )
                    messages.append(message)
                    tasks.append(task)
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "DELETE FROM project_settings "
                        "WHERE key = 'work_request_checkpoint_contract_v1'"
                    )
                    connection.execute(
                        "DELETE FROM outbox_actions WHERE action_type = 'CONTINUE_TASK'"
                    )
                    connection.execute(
                        "DELETE FROM command_results WHERE command_id LIKE 'work-request-%'"
                    )
                    for message in messages:
                        connection.execute(
                            "UPDATE messages SET body = ? WHERE message_id = ?",
                            (
                                json.dumps(
                                    {
                                        "kind": "WORK_REQUEST",
                                        "request_id": json.loads(message["body"])["request_id"],
                                        "source_task_id": source_task["task_id"],
                                        "objective": "Recover the exact v0.4 work request contract",
                                        "acceptance_criteria": [
                                            "Legacy grouped continuation is durable"
                                        ],
                                    },
                                    separators=(",", ":"),
                                    sort_keys=True,
                                ),
                                message["message_id"],
                            ),
                        )
                    second = json.loads(
                        connection.execute(
                            "SELECT result_json FROM consumed_messages WHERE message_id = ?",
                            (messages[1]["message_id"],),
                        ).fetchone()["result_json"]
                    )
                    second["task_id"] = tasks[0]["task_id"]
                    connection.execute(
                        "UPDATE consumed_messages SET result_json = ? WHERE message_id = ?",
                        (
                            json.dumps(second, separators=(",", ":"), sort_keys=True),
                            messages[1]["message_id"],
                        ),
                    )

                result = workforce.reconcile()

                self.assertEqual(len(result["resolved_legacy_work_request_groups"]), 1)
                self.assertEqual(result["failed_task_continuations"], [])
                self.assertEqual(workforce.doctor()["database_status"], "PASS")
            finally:
                workforce.close()

    def test_v3_reconcile_preserves_a_live_lease_on_invalid_legacy_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "legacy-invalid-live-lease"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "invalid-live-lease", "IN_PROGRESS"
                )
                message_id = legacy["message_ids"][0]
                action_key = f"continue-task:{message_id}"
                with workforce.database.immediate() as connection:
                    result = json.loads(
                        connection.execute(
                            "SELECT result_json FROM consumed_messages WHERE message_id = ?",
                            (message_id,),
                        ).fetchone()["result_json"]
                    )
                    result["next_action"] = "x" * (MAX_NEXT_ACTION_CHARS + 1)
                    connection.execute(
                        "UPDATE consumed_messages SET result_json = ? WHERE message_id = ?",
                        (
                            json.dumps(result, separators=(",", ":"), sort_keys=True),
                            message_id,
                        ),
                    )
                    connection.execute(
                        "INSERT INTO outbox_actions(action_id, action_type, aggregate_id, "
                        "idempotency_key, payload_json, status, available_at, lease_token, "
                        "lease_until, created_at, updated_at) "
                        "VALUES (?, 'CONTINUE_TASK', ?, ?, '{}', 'LEASED', ?, ?, ?, ?, ?)",
                        (
                            "action_invalid_live_legacy_lease",
                            legacy["task"]["task_id"],
                            action_key,
                            "2026-08-12T00:00:00.000000Z",
                            "lease-invalid-legacy",
                            "9999-12-31T23:59:59.999999Z",
                            "2026-08-12T00:00:00.000000Z",
                            "2026-08-12T00:00:00.000000Z",
                        ),
                    )
                before = dict(
                    workforce.database.connection.execute(
                        "SELECT * FROM outbox_actions WHERE idempotency_key = ?",
                        (action_key,),
                    ).fetchone()
                )

                workforce.reconcile()

                after = dict(
                    workforce.database.connection.execute(
                        "SELECT * FROM outbox_actions WHERE idempotency_key = ?",
                        (action_key,),
                    ).fetchone()
                )
                self.assertEqual(after, before)
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
                self.assertIn(
                    "WORK_REQUEST_BINDING_INVALID",
                    {
                        item["code"]
                        for item in workforce.check_invariants()
                    },
                )
            finally:
                workforce.close()

    def test_v3_reconcile_rejects_conflicting_present_legacy_ack_statuses(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "legacy-conflicting-ack-status"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "conflicting-ack-status", "IN_PROGRESS"
                )
                with workforce.database.immediate() as connection:
                    message_id = legacy["message_ids"][0]
                    result = json.loads(
                        connection.execute(
                            "SELECT result_json FROM consumed_messages WHERE message_id = ?",
                            (message_id,),
                        ).fetchone()["result_json"]
                    )
                    result["status"] = "DONE"
                    connection.execute(
                        "UPDATE consumed_messages SET result_json = ? WHERE message_id = ?",
                        (
                            json.dumps(result, separators=(",", ":"), sort_keys=True),
                            message_id,
                        ),
                    )

                reconciled = workforce.reconcile()

                self.assertEqual(
                    reconciled["failed_task_continuations"], legacy["message_ids"]
                )
                self.assertEqual(reconciled["resolved_legacy_work_request_groups"], [])
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
            finally:
                workforce.close()

    def test_v3_terminal_legacy_binding_archives_after_role_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "legacy-terminal-after-rotation"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "terminal-after-rotation", "DONE"
                )
                workforce.force_replace_for_test(
                    legacy["receiver"]["role_id"],
                    successor_session_id="legacy-terminal-successor",
                )

                self._assert_legacy_archived(workforce, legacy)
            finally:
                workforce.close()

    def test_v3_malformed_legacy_ack_never_disappears_from_doctor(self):
        with tempfile.TemporaryDirectory() as directory:
            workforce, _platform = self._activate_v3(
                Path(directory), "legacy-malformed-ack"
            )
            try:
                legacy = self._legacy_binding_conflict(
                    workforce, "malformed-ack", "IN_PROGRESS"
                )
                malformed_id = legacy["message_ids"][0]
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE consumed_messages SET result_json = '{' WHERE message_id = ?",
                        (malformed_id,),
                    )

                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
                reconciled = workforce.reconcile()
                self.assertIn(malformed_id, reconciled["failed_task_continuations"])
                self.assertEqual(workforce.doctor()["database_status"], "FAIL")
                violation = next(
                    item
                    for item in workforce.check_invariants()
                    if item["code"] == "WORK_REQUEST_BINDING_INVALID"
                    and item["message_id"] == malformed_id
                )
                self.assertEqual(
                    violation["reason_code"], "WORK_REQUEST_LEGACY_ACK_INVALID"
                )
            finally:
                workforce.close()

    def test_v3_continuation_requires_version_progress_and_rejects_false_done(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, platform = self._activate_v3(project, "continuation-evidence")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route a continuation evidence check",
                    acceptance_criteria=["False DONE cannot converge"],
                    status="IN_PROGRESS",
                )
                body = self._work_request_body(
                    sender_role_id=sender["role_id"],
                    source_task_id=source_task["task_id"],
                    request_id="continuation-evidence",
                )
                message = workforce.send_message(
                    session_id=sender["session_id"],
                    recipient=receiver["role_id"],
                    task_id=source_task["task_id"],
                    body=json.dumps(body, sort_keys=True),
                    idempotency_key="continuation-evidence",
                )
                delivery = workforce.receive_messages(
                    session_id=receiver["session_id"], message_id=message["message_id"]
                )[0]
                task = self._create_bound_receiving_task(
                    workforce,
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    body=body,
                )
                workforce.ack_message(
                    session_id=receiver["session_id"],
                    message_id=message["message_id"],
                    attempt_token=delivery["attempt_token"],
                    handler="continuation-evidence-test",
                    result={
                        "request_id": body["request_id"],
                        "task_id": task["task_id"],
                        "status": "IN_PROGRESS",
                        "next_action": "Produce a real diff and focused test evidence.",
                    },
                )

                platform.wake_handler = lambda _thread_id, _prompt: None
                no_progress = Coordinator(
                    project, platform=platform, worker_id="continuation-no-progress"
                ).run_until_idle(max_actions=1)
                self.assertEqual(no_progress["failed"], 1)
                self.assertEqual(
                    no_progress["errors"][0]["code"], "TASK_CONTINUATION_NO_PROGRESS"
                )

                action = workforce.database.connection.execute(
                    "SELECT action_id FROM outbox_actions WHERE action_type = 'CONTINUE_TASK'"
                ).fetchone()

                def advance_without_checkpoint(thread_id, _prompt):
                    current = workforce.get_task(task["task_id"])
                    workforce.update_task(
                        session_id=thread_id,
                        task_id=task["task_id"],
                        expected_version=current["version"],
                        artifacts=[{"path": "apps/web/no-checkpoint.tsx"}],
                    )

                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET available_at = ? WHERE action_id = ?",
                        ("1970-01-01T00:00:00.000000Z", action["action_id"]),
                    )
                platform.wake_handler = advance_without_checkpoint
                stale_checkpoint = Coordinator(
                    project,
                    platform=platform,
                    worker_id="continuation-stale-checkpoint",
                ).run_until_idle(max_actions=1)
                self.assertEqual(stale_checkpoint["failed"], 1)
                self.assertEqual(
                    stale_checkpoint["errors"][0]["code"],
                    "TASK_CONTINUATION_CHECKPOINT_REQUIRED",
                )

                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET attempt_count = 2, available_at = ? "
                        "WHERE action_id = ?",
                        ("1970-01-01T00:00:00.000000Z", action["action_id"]),
                    )

                bounded = Coordinator(
                    project, platform=platform, worker_id="continuation-no-progress-final"
                ).run_until_idle(max_actions=1)
                self.assertEqual(bounded["failed"], 1)
                self.assertEqual(
                    bounded["errors"][0]["code"],
                    "TASK_CONTINUATION_RECOVERY_REQUIRED",
                )
                self.assertFalse(bounded["errors"][0]["retryable"])

                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET status = 'PENDING', attempt_count = 1, "
                        "available_at = ?, last_error_json = NULL WHERE action_id = ?",
                        ("1970-01-01T00:00:00.000000Z", action["action_id"]),
                    )

                def claim_done_without_new_checkpoint(thread_id, _prompt):
                    current = workforce.get_task(task["task_id"])
                    workforce.update_task(
                        session_id=thread_id,
                        task_id=task["task_id"],
                        expected_version=current["version"],
                        status="DONE",
                        artifacts=[{"path": "apps/web/false-done.tsx"}],
                        verification={"focused_test": "PASS"},
                    )

                platform.wake_handler = claim_done_without_new_checkpoint
                false_done = Coordinator(
                    project, platform=platform, worker_id="continuation-false-done"
                ).run_until_idle(max_actions=1)
                self.assertEqual(false_done["failed"], 1)
                self.assertEqual(
                    false_done["errors"][0]["code"],
                    "TASK_CONTINUATION_DONE_EVIDENCE_REQUIRED",
                )
                failed_action = workforce.database.connection.execute(
                    "SELECT status FROM outbox_actions WHERE action_type = 'CONTINUE_TASK'"
                ).fetchone()
                self.assertEqual(failed_action["status"], "FAILED")
            finally:
                workforce.close()

    def test_v3_continuation_accepts_committed_progress_when_response_is_lost_and_after_rotation(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, platform = self._activate_v3(project, "continuation-response-loss")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route response-loss continuations",
                    acceptance_criteria=["Durable terminal state wins over transport state"],
                    status="IN_PROGRESS",
                )

                def enqueue(request_id: str) -> tuple[dict, dict]:
                    body = self._work_request_body(
                        sender_role_id=sender["role_id"],
                        source_task_id=source_task["task_id"],
                        request_id=request_id,
                    )
                    message = workforce.send_message(
                        session_id=sender["session_id"],
                        recipient=receiver["role_id"],
                        task_id=source_task["task_id"],
                        body=json.dumps(body, sort_keys=True),
                        idempotency_key=request_id,
                    )
                    delivery = workforce.receive_messages(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                    )[0]
                    task = self._create_bound_receiving_task(
                        workforce,
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        body=body,
                    )
                    workforce.ack_message(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        attempt_token=delivery["attempt_token"],
                        handler="continuation-response-loss-test",
                        result={
                            "request_id": request_id,
                            "task_id": task["task_id"],
                            "status": "IN_PROGRESS",
                            "next_action": "Finish with real evidence.",
                        },
                    )
                    return message, task

                _lost_message, lost_task = enqueue("continuation-response-loss")

                class LostResponsePlatform(_V3ClaimingPlatform):
                    def wake_thread(self, **kwargs):
                        super().wake_thread(**kwargs)
                        raise TimeoutError("turn response lost after durable task update")

                lost_platform = LostResponsePlatform(project)

                def finish_before_response_loss(thread_id, _prompt):
                    current = workforce.get_task(lost_task["task_id"])
                    workforce.update_task(
                        session_id=thread_id,
                        task_id=lost_task["task_id"],
                        expected_version=current["version"],
                        status="DONE",
                        checkpoint="Committed completion before the response was lost.",
                        artifacts=[{"path": "apps/web/response-loss.tsx"}],
                        verification={"focused_test": "PASS"},
                    )

                lost_platform.wake_handler = finish_before_response_loss
                recovered = Coordinator(
                    project,
                    platform=lost_platform,
                    worker_id="continuation-response-loss-worker",
                ).run_until_idle(max_actions=1)
                self.assertEqual(recovered["processed"], 1)
                self.assertEqual(recovered["failed"], 0)

                _rotation_message, rotation_task = enqueue("continuation-after-rotation")
                current = workforce.get_task(rotation_task["task_id"])
                workforce.update_task(
                    session_id=receiver["session_id"],
                    task_id=rotation_task["task_id"],
                    expected_version=current["version"],
                    status="DONE",
                    checkpoint="Completed before the owning employee rotated.",
                    artifacts=[{"path": "apps/web/rotation.tsx"}],
                    verification={"focused_test": "PASS"},
                )
                workforce.force_replace_for_test(
                    receiver["role_id"], successor_session_id="frontend-successor"
                )
                platform.wakes.clear()
                converged = Coordinator(
                    project, platform=platform, worker_id="continuation-after-rotation-worker"
                ).run_until_idle(max_actions=1)
                self.assertEqual(converged["processed"], 1)
                self.assertEqual(converged["failed"], 0)
                self.assertEqual(platform.wakes, [])
            finally:
                workforce.close()

    def test_v3_continuation_requires_blocked_evidence_and_rejects_cancelled(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory)
            workforce, platform = self._activate_v3(project, "blocked-cancelled")
            try:
                sender = workforce.active_role_endpoint("product-manager")
                receiver = workforce.active_role_endpoint("frontend-engineer")
                source_task = workforce.create_task(
                    session_id=sender["session_id"],
                    objective="Route strict terminal continuations",
                    acceptance_criteria=["BLOCKED is evidenced and CANCELLED fails closed"],
                    status="IN_PROGRESS",
                )

                def enqueue(request_id: str) -> tuple[dict, dict]:
                    body = self._work_request_body(
                        sender_role_id=sender["role_id"],
                        source_task_id=source_task["task_id"],
                        request_id=request_id,
                    )
                    message = workforce.send_message(
                        session_id=sender["session_id"],
                        recipient=receiver["role_id"],
                        task_id=source_task["task_id"],
                        body=json.dumps(body, sort_keys=True),
                        idempotency_key=request_id,
                    )
                    delivery = workforce.receive_messages(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                    )[0]
                    task = self._create_bound_receiving_task(
                        workforce,
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        body=body,
                    )
                    workforce.ack_message(
                        session_id=receiver["session_id"],
                        message_id=message["message_id"],
                        attempt_token=delivery["attempt_token"],
                        handler="blocked-cancelled-test",
                        result={
                            "request_id": request_id,
                            "task_id": task["task_id"],
                            "status": "IN_PROGRESS",
                            "next_action": "Continue from the initial checkpoint.",
                        },
                    )
                    return message, task

                _blocked_message, blocked_task = enqueue("blocked-without-evidence")

                def block_without_new_checkpoint(thread_id, _prompt):
                    current = workforce.get_task(blocked_task["task_id"])
                    workforce.update_task(
                        session_id=thread_id,
                        task_id=blocked_task["task_id"],
                        expected_version=current["version"],
                        status="BLOCKED",
                    )

                platform.wake_handler = block_without_new_checkpoint
                blocked_without_evidence = Coordinator(
                    project,
                    platform=platform,
                    worker_id="blocked-without-evidence-worker",
                ).run_until_idle(max_actions=1)
                self.assertEqual(blocked_without_evidence["failed"], 1)
                self.assertEqual(
                    blocked_without_evidence["errors"][0]["code"],
                    "TASK_CONTINUATION_CHECKPOINT_REQUIRED",
                )
                self.assertFalse(blocked_without_evidence["errors"][0]["retryable"])

                current = workforce.get_task(blocked_task["task_id"])
                workforce.update_task(
                    session_id=receiver["session_id"],
                    task_id=blocked_task["task_id"],
                    expected_version=current["version"],
                    checkpoint="Blocked on a missing security decision.",
                )
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET status = 'PENDING', attempt_count = 0, "
                        "available_at = ?, last_error_json = NULL "
                        "WHERE action_type = 'CONTINUE_TASK' AND aggregate_id = ?",
                        (
                            "1970-01-01T00:00:00.000000Z",
                            blocked_task["task_id"],
                        ),
                    )
                blocked_without_verification = Coordinator(
                    project,
                    platform=platform,
                    worker_id="blocked-without-verification-worker",
                ).run_until_idle(max_actions=1)
                self.assertEqual(blocked_without_verification["failed"], 1)
                self.assertEqual(
                    blocked_without_verification["errors"][0]["code"],
                    "TASK_CONTINUATION_BLOCKED_EVIDENCE_REQUIRED",
                )

                current = workforce.get_task(blocked_task["task_id"])
                workforce.update_task(
                    session_id=receiver["session_id"],
                    task_id=blocked_task["task_id"],
                    expected_version=current["version"],
                    verification={
                        "blocker": "security approval missing",
                        "next_action": "Obtain the security approval.",
                    },
                )
                with workforce.database.immediate() as connection:
                    connection.execute(
                        "UPDATE outbox_actions SET status = 'PENDING', attempt_count = 0, "
                        "available_at = ?, last_error_json = NULL "
                        "WHERE action_type = 'CONTINUE_TASK' AND aggregate_id = ?",
                        (
                            "1970-01-01T00:00:00.000000Z",
                            blocked_task["task_id"],
                        ),
                    )
                platform.wakes.clear()
                blocked_with_evidence = Coordinator(
                    project,
                    platform=platform,
                    worker_id="blocked-with-evidence-worker",
                ).run_until_idle(max_actions=1)
                self.assertEqual(blocked_with_evidence["processed"], 1)
                self.assertEqual(blocked_with_evidence["failed"], 0)
                self.assertEqual(platform.wakes, [])

                _cancelled_message, cancelled_task = enqueue("cancelled-continuation")

                def cancel_task(thread_id, _prompt):
                    current = workforce.get_task(cancelled_task["task_id"])
                    workforce.update_task(
                        session_id=thread_id,
                        task_id=cancelled_task["task_id"],
                        expected_version=current["version"],
                        status="CANCELLED",
                        checkpoint="The worker cancelled without an authorized protocol.",
                    )

                platform.wake_handler = cancel_task
                cancelled = Coordinator(
                    project,
                    platform=platform,
                    worker_id="cancelled-continuation-worker",
                ).run_until_idle(max_actions=1)
                self.assertEqual(cancelled["failed"], 1)
                self.assertEqual(
                    cancelled["errors"][0]["code"], "TASK_CONTINUATION_CANCELLED"
                )
                self.assertFalse(cancelled["errors"][0]["retryable"])
                cancelled_action = workforce.database.connection.execute(
                    "SELECT status FROM outbox_actions "
                    "WHERE action_type = 'CONTINUE_TASK' AND aggregate_id = ?",
                    (cancelled_task["task_id"],),
                ).fetchone()
                self.assertEqual(cancelled_action["status"], "FAILED")

                _lost_message, lost_blocked_task = enqueue("lost-blocked-evidence")

                class LostResponsePlatform(_V3ClaimingPlatform):
                    def wake_thread(self, **kwargs):
                        super().wake_thread(**kwargs)
                        raise TimeoutError("response lost after incomplete BLOCKED state")

                lost_platform = LostResponsePlatform(project)

                def lose_response_after_stale_block(thread_id, _prompt):
                    current = workforce.get_task(lost_blocked_task["task_id"])
                    workforce.update_task(
                        session_id=thread_id,
                        task_id=lost_blocked_task["task_id"],
                        expected_version=current["version"],
                        status="BLOCKED",
                    )

                lost_platform.wake_handler = lose_response_after_stale_block
                lost_blocked = Coordinator(
                    project,
                    platform=lost_platform,
                    worker_id="lost-blocked-evidence-worker",
                ).run_until_idle(max_actions=1)
                self.assertEqual(lost_blocked["failed"], 1)
                self.assertEqual(
                    lost_blocked["errors"][0]["code"],
                    "TASK_CONTINUATION_CHECKPOINT_REQUIRED",
                )

                _lost_cancel_message, lost_cancel_task = enqueue("lost-cancelled")

                def lose_response_after_cancel(thread_id, _prompt):
                    current = workforce.get_task(lost_cancel_task["task_id"])
                    workforce.update_task(
                        session_id=thread_id,
                        task_id=lost_cancel_task["task_id"],
                        expected_version=current["version"],
                        status="CANCELLED",
                        checkpoint="Cancelled before the platform response was lost.",
                    )

                lost_platform.wake_handler = lose_response_after_cancel
                lost_cancelled = Coordinator(
                    project,
                    platform=lost_platform,
                    worker_id="lost-cancelled-worker",
                ).run_until_idle(max_actions=1)
                self.assertEqual(lost_cancelled["failed"], 1)
                self.assertEqual(
                    lost_cancelled["errors"][0]["code"],
                    "TASK_CONTINUATION_CANCELLED",
                )
            finally:
                workforce.close()

    def test_v3_continuation_accepts_the_legacy_exact_next_action_evidence(self):
        Coordinator._assert_blocked_task_evidence(
            {
                "task_id": "task_" + "a" * 32,
                "checkpoint": "The compatibility recovery checkpoint advanced.",
                "verification": {
                    "exact_next_action": "Resume the same durable task after recovery."
                },
            },
            previous_checkpoint="The original continuation checkpoint.",
        )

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
            {"name": "agent-workforce", "version": "0.5.15"},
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
            self.assertIn("v0.5", raised.exception.message)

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
            "code implementation with no clean committed named-branch project baseline",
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
            "rollback receipt",
            "baseline HEAD",
            "dependency manifest and lockfile",
            "referenced symbols and APIs exist",
            "placeholder",
            "skipped tests",
            "git diff --check",
            "independently rerun",
            "review verdict",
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

    def test_v050_code_work_contract_is_git_fenced_and_evidence_reviewed(self):
        execute = (ROOT / "skills" / "execute-sol-luna-work" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        orchestrate = (
            ROOT / "skills" / "orchestrate-workforce-skills" / "SKILL.md"
        ).read_text(encoding="utf-8")
        manage = (ROOT / "skills" / "manage-agent-workforce" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        protocol = (
            ROOT
            / "skills"
            / "manage-agent-workforce"
            / "references"
            / "organization-protocol.md"
        ).read_text(encoding="utf-8")

        git_contract = (execute + "\n" + manage + "\n" + protocol).casefold()
        for required in (
            "active durable task",
            "project-level active-task single-writer lease",
            "code roles never run Git mutations",
            "exact Release Manager Git allowlist",
            "recovery receipt",
            "reverse patch",
            "git revert",
        ):
            self.assertIn(required.casefold(), git_contract)

        review_contract = (execute + "\n" + protocol).casefold()
        for required in (
            "baseline plus the real diff",
            "dependency manifest and lockfile",
            "referenced symbols and APIs exist",
            "placeholder",
            "TODO",
            "skipped tests",
            "fabricated test",
            "typecheck, build, and test commands",
            "Luna output is never acceptance evidence",
            "same Luna task",
        ):
            self.assertIn(required.casefold(), review_contract)

        self.assertIn("BLOCKED, never SOL_DIRECT", execute)
        self.assertIn("Luna capability is unavailable", execute)
        self.assertIn("SOL_DIRECT", execute)
        self.assertNotIn("a non-final ownership revision", orchestrate)
        self.assertIn("DRAFT ownership permits audited, reversible writes", orchestrate)
        self.assertIn("FINAL ownership is a hard gate", orchestrate)
        self.assertIn(
            "Bounded, reversible work under one role's literal default paths may begin while ownership is DRAFT",
            manage,
        )

    def test_v050_docs_allow_only_one_shared_root_code_writer_task(self):
        english_paths = (
            ROOT / "README.md",
            ROOT / "skills" / "execute-sol-luna-work" / "SKILL.md",
            ROOT / "skills" / "orchestrate-workforce-skills" / "SKILL.md",
            ROOT / "skills" / "manage-agent-workforce" / "SKILL.md",
            ROOT
            / "skills"
            / "manage-agent-workforce"
            / "references"
            / "organization-protocol.md",
            ROOT
            / "skills"
            / "manage-agent-workforce"
            / "references"
            / "architecture.md",
        )
        chinese_paths = (
            ROOT / "README.zh-CN.md",
            ROOT / "START_HERE_NEW_DEVICE.txt",
            ROOT / "portable" / "NEW_PROJECT_AGENTS.md",
        )
        english = "\n".join(path.read_text(encoding="utf-8") for path in english_paths)
        chinese = "\n".join(
            path.read_text(encoding="utf-8-sig") for path in chinese_paths
        )

        self.assertIn("at most one active code-writer task", english)
        self.assertIn("Luna isolated worktree is accounted for separately", english)
        self.assertIn("共享项目根同一时刻最多一个 active code-writer task", chinese)
        self.assertIn("Luna 隔离工作树单独计算", chinese)
        for obsolete in (
            "at most three mutually non-overlapping writing roles",
            "at most three roles with non-overlapping paths",
            "同一基线只允许一个代码岗位写",
            "同一共享根基线只允许",
            "共享工作树最多允许三个",
            "共享工作树最多并行三个",
        ):
            self.assertNotIn(obsolete, english + "\n" + chinese)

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
        self.assertEqual(publish_plugin.V040_PLUGIN_VERSION, "0.5.15")
        self.assertIn("templates/enterprise-web-saas-14/v3.json", publish_plugin.V040_REQUIRED_PATHS)
        self.assertIn("NEW_DEVICE_TOOLS.md", publish_plugin.V040_REQUIRED_PATHS)
        self.assertNotIn("NEW_DEVICE_TOOLS.md", publish_plugin.V030_REQUIRED_PATHS)
        self.assertIn("skills/execute-sol-luna-work/SKILL.md", publish_plugin.V040_REQUIRED_PATHS)
        self.assertIn(
            "scripts/agent_workforce/git_broker.py",
            publish_plugin.V040_REQUIRED_PATHS,
        )
        self.assertNotIn(
            "scripts/agent_workforce/git_broker.py",
            publish_plugin.V030_REQUIRED_PATHS,
        )
        execute_agent = (
            ROOT
            / "skills"
            / "execute-sol-luna-work"
            / "agents"
            / "openai.yaml"
        ).read_text(encoding="utf-8")
        self.assertIn(
            "policy:\n  allow_implicit_invocation: false",
            execute_agent,
        )


if __name__ == "__main__":
    unittest.main()
