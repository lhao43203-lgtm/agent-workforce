from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

from agent_workforce.hooks import handle_hook
from agent_workforce.service import Workforce


class OrganizationOwnershipHookTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        bootstrap = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=1,
            command_id="bootstrap-hook-tests",
            session_id="thread-controller",
        )
        self.controller_capability = bootstrap["session_capability"]
        self.sessions: dict[str, str] = {}

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def activate_through(self, target_alias: str) -> None:
        slots = self.workforce.organization_status()["slots"]
        target_batch = next(slot["batch"] for slot in slots if slot["alias"] == target_alias)
        selected = [
            slot
            for slot in slots
            if slot["batch"] < target_batch or slot["alias"] == target_alias
        ]
        for slot in selected:
            alias = slot["alias"]
            if alias in self.sessions:
                continue
            session_id = f"thread-{alias}"
            ticket = self.workforce.organization_onboarding_ticket(
                slot_id=slot["slot_id"],
                command_id=f"ticket-{alias}",
                issuer_session_id="thread-controller",
                issuer_session_capability=self.controller_capability,
                target_session_id=session_id,
            )
            self.workforce.claim_template_role(
                slot_id=slot["slot_id"],
                session_id=session_id,
                claim_token=ticket["claim_token"],
                session_capability=ticket["session_capability"],
                acceptance=ticket["acceptance"],
                command_id=f"claim-{alias}",
            )
            self.sessions[alias] = session_id

    def payload(self, alias: str, *, tool_name: str, tool_input: object) -> dict[str, object]:
        return {
            "session_id": self.sessions[alias],
            "cwd": str(self.project),
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_use_id": f"tool-{alias}",
            "tool_input": tool_input,
        }

    def workforce_command(self, tail: str) -> str:
        executable = Path(sys.executable).resolve().as_posix()
        script = (Path(__file__).resolve().parents[1] / "scripts" / "workforce.py").as_posix()
        return f"{executable} {script} --project-root {self.project.as_posix()} {tail}"

    @staticmethod
    def patch(path: str) -> dict[str, str]:
        return {
            "patch": (
                "*** Begin Patch\n"
                f"*** Add File: {path}\n"
                "+owned content\n"
                "*** End Patch"
            )
        }

    def audit_rows(self, event_type: str) -> list[dict[str, object]]:
        return [
            json.loads(row["details_json"])
            for row in self.workforce.database.connection.execute(
                "SELECT details_json FROM audit_events WHERE event_type = ? ORDER BY created_at",
                (event_type,),
            )
        ]

    def test_apply_patch_enforces_draft_ownership_and_system_managed_boundary(self):
        self.activate_through("frontend-engineer")

        allowed = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch(r"apps\web\src\Page.tsx"),
            )
        )
        denied_other_role = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/api/routes.py"),
            )
        )
        denied_managed = handle_hook(
            self.payload(
                "solution-architect",
                tool_name="apply_patch",
                tool_input=self.patch(".agent-workforce/views/task-table.md"),
            )
        )
        architect_allowed = handle_hook(
            self.payload(
                "solution-architect",
                tool_name="apply_patch",
                tool_input=self.patch("AGENTS.md"),
            )
        )

        self.assertEqual(allowed, {})
        self.assertEqual(architect_allowed, {})
        self.assertEqual(
            denied_other_role["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertIn("belongs to backend-engineer", denied_other_role["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("Ownership status is DRAFT", denied_other_role["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(denied_managed["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("SYSTEM_MANAGED_PATH", denied_managed["hookSpecificOutput"]["permissionDecisionReason"])
        draft_rows = self.audit_rows("ORGANIZATION_DRAFT_WRITE_ALLOWED")
        self.assertEqual(len(draft_rows), 2)
        self.assertTrue(all(row["ownership_status"] == "DRAFT" for row in draft_rows))

    def test_apply_patch_denies_literal_paths_outside_the_project(self):
        self.activate_through("frontend-engineer")

        outside_paths = (
            "../agent-workforce-hook-escape.py",
            "/tmp/agent-workforce-hook-escape.py",
            r"C:\agent-workforce-hook-escape.py",
        )

        for outside_path in outside_paths:
            with self.subTest(outside_path=outside_path):
                result = handle_hook(
                    self.payload(
                        "frontend-engineer",
                        tool_name="apply_patch",
                        tool_input=self.patch(outside_path),
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "PROJECT_PATH_ESCAPE",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

        mixed = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input={
                    "patch": (
                        "*** Begin Patch\n"
                        "*** Add File: $PATCH_TARGET\n"
                        "+dynamic\n"
                        "*** Add File: ../agent-workforce-mixed-escape.py\n"
                        "+outside\n"
                        "*** End Patch"
                    )
                },
            )
        )
        self.assertEqual(mixed["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "PROJECT_PATH_ESCAPE",
            mixed["hookSpecificOutput"]["permissionDecisionReason"],
        )

        denied = self.audit_rows("ORGANIZATION_WRITE_DENIED")
        self.assertEqual(len(denied), len(outside_paths) + 1)
        self.assertTrue(all(row["decision"] == "DENY" for row in denied))

    def test_apply_patch_preserves_owned_absolute_and_dynamic_path_flows(self):
        self.activate_through("frontend-engineer")
        owned_absolute = self.project / "apps" / "web" / "src" / "absolute.ts"

        owned = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch(str(owned_absolute)),
            )
        )
        dynamic = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("$PATCH_TARGET"),
            )
        )

        self.assertEqual(owned, {})
        self.assertEqual(dynamic, {})
        ambiguous = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(ambiguous[0]["decision"], "AUDIT_ALLOW")

    def test_final_policy_blocks_unowned_and_cross_role_paths_without_draft_audit(self):
        self.activate_through("frontend-engineer")
        with self.workforce.database.immediate() as connection:
            connection.execute("UPDATE organization_ownership_policies SET status = 'FINAL'")
            connection.execute("UPDATE organizations SET ownership_status = 'FINAL'")

        allowed = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("packages/ui/Button.tsx"),
            )
        )
        denied_unowned = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("package.json"),
            )
        )
        denied_cross_role = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("database/schema.sql"),
            )
        )

        self.assertEqual(allowed, {})
        self.assertEqual(self.audit_rows("ORGANIZATION_DRAFT_WRITE_ALLOWED"), [])
        self.assertIn("UNOWNED_PATH", denied_unowned["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("Ownership status is FINAL", denied_unowned["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("belongs to data-engineer", denied_cross_role["hookSpecificOutput"]["permissionDecisionReason"])

    def test_direct_shell_paths_are_checked_and_unresolved_scripts_are_audited(self):
        self.activate_through("frontend-engineer")

        own_write = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="Bash",
                tool_input={
                    "command": "Set-Content -LiteralPath apps/web/src/app.ts -Value ok"
                },
            )
        )
        redirected_write = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="Bash",
                tool_input={"command": "echo ok > packages/ui/generated.ts"},
            )
        )
        cross_role_write = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="shell_command",
                tool_input={
                    "command": "Set-Content -LiteralPath apps/api/routes.py -Value unsafe"
                },
            )
        )
        ambiguous_script = "python tools/generate.py --output apps/api/generated.py"
        audited = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="Bash",
                tool_input={"command": ambiguous_script},
            )
        )

        self.assertEqual(own_write, {})
        self.assertEqual(redirected_write, {})
        self.assertEqual(cross_role_write["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(audited, {})
        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["decision"], "AUDIT_ALLOW")
        self.assertNotIn(ambiguous_script, json.dumps(audit[0], ensure_ascii=False))
        self.assertRegex(audit[0]["command_sha256"], r"^[0-9a-f]{64}$")

    def test_direct_shell_denies_literal_paths_outside_the_project(self):
        self.activate_through("frontend-engineer")
        outside_paths = (
            "../agent-workforce-shell-escape.py",
            "/tmp/agent-workforce-shell-escape.py",
            r"C:\agent-workforce-shell-escape.py",
        )

        for index, outside_path in enumerate(outside_paths):
            with self.subTest(outside_path=outside_path):
                result = handle_hook(
                    self.payload(
                        "frontend-engineer",
                        tool_name="shell_command",
                        tool_input={
                            "command": (
                                f'Set-Content -LiteralPath "{outside_path}" '
                                "-Value unsafe"
                            )
                        },
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "PROJECT_PATH_ESCAPE",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

        denied = self.audit_rows("ORGANIZATION_WRITE_DENIED")
        self.assertEqual(len(denied), len(outside_paths))
        self.assertTrue(all(row["decision"] == "DENY" for row in denied))

        dynamic = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="shell_command",
                tool_input={
                    "command": "Set-Content -LiteralPath $TARGET -Value dynamic"
                },
            )
        )
        self.assertEqual(dynamic, {})
        ambiguous = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(ambiguous[0]["decision"], "AUDIT_ALLOW")

    def test_only_release_manager_may_run_direct_git_writes(self):
        self.activate_through("release-manager")

        read_only = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="Bash",
                tool_input={"command": "git status --short"},
            )
        )
        denied = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="Bash",
                tool_input={"command": "git add apps/web/src/app.ts"},
            )
        )
        allowed_add = handle_hook(
            self.payload(
                "release-manager",
                tool_name="Bash",
                tool_input={"command": "git add apps/web/src/app.ts"},
            )
        )
        allowed_commit = handle_hook(
            self.payload(
                "release-manager",
                tool_name="Bash",
                tool_input={"command": "git commit -m release"},
            )
        )
        denied_configured = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="Bash",
                tool_input={"command": "git -c alias.publish=commit publish -m bypass"},
            )
        )

        self.assertEqual(read_only, {})
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(
            denied_configured["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertIn("only the current release-manager", denied["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertEqual(allowed_add, {})
        self.assertEqual(allowed_commit, {})
        self.assertEqual(len(self.audit_rows("ORGANIZATION_GIT_WRITE_ALLOWED")), 2)

    def test_git_read_commands_with_output_paths_require_release_and_obey_ownership(self):
        self.activate_through("release-manager")

        ordinary_reads = [
            "git diff --stat HEAD~1",
            "git show --stat HEAD",
            "git log -1 --oneline",
        ]
        for command in ordinary_reads:
            with self.subTest(command=command):
                self.assertEqual(
                    handle_hook(
                        self.payload(
                            "frontend-engineer",
                            tool_name="Bash",
                            tool_input={"command": command},
                        )
                    ),
                    {},
                )

        denied_non_release = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="Bash",
                tool_input={"command": r"git diff --output=apps\web\src\owned.patch"},
            )
        )
        denied_managed = handle_hook(
            self.payload(
                "release-manager",
                tool_name="Bash",
                tool_input={
                    "command": (
                        "git log -1 --output "
                        r".agent-workforce\workforce.sqlite3"
                    )
                },
            )
        )
        denied_managed_with_pager = handle_hook(
            self.payload(
                "release-manager",
                tool_name="Bash",
                tool_input={
                    "command": (
                        "git -p log -1 --output="
                        r".agent-workforce\workforce.sqlite3"
                    )
                },
            )
        )
        denied_other_role = handle_hook(
            self.payload(
                "release-manager",
                tool_name="Bash",
                tool_input={
                    "command": (
                        r"git show --ext-diff --output=apps\api\leak.patch HEAD"
                    )
                },
            )
        )
        allowed_relative = handle_hook(
            self.payload(
                "release-manager",
                tool_name="Bash",
                tool_input={"command": r"git show --output release\show.patch HEAD"},
            )
        )
        absolute_windows_path = str(self.project / "release" / "absolute.patch")
        allowed_absolute = handle_hook(
            self.payload(
                "release-manager",
                tool_name="Bash",
                tool_input={
                    "command": f'git diff --output "{absolute_windows_path}" HEAD~1'
                },
            )
        )

        self.assertIn(
            "only the current release-manager",
            denied_non_release["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertIn(
            "SYSTEM_MANAGED_PATH",
            denied_managed["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertIn(
            "SYSTEM_MANAGED_PATH",
            denied_managed_with_pager["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertIn(
            "belongs to backend-engineer",
            denied_other_role["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertEqual(allowed_relative, {})
        self.assertEqual(allowed_absolute, {})

    def test_git_read_commands_reject_external_helper_and_pager_overrides(self):
        self.activate_through("frontend-engineer")

        dangerous_commands = [
            "git diff --ext-diff HEAD~1",
            "git show --textconv HEAD",
            "git -p log -1",
            "git --paginate show HEAD",
            "git --config-env=core.pager=PAGER log -1",
            "git --exec-path=tools/git-core diff HEAD~1",
            "git grep --open-files-in-pager=viewer-helper needle",
            "git grep --open-files-in-pager needle",
            "git grep -Oviewer-helper needle",
            "git grep -O viewer-helper needle",
            "git help status",
            "git help --web status",
            "git help --man status",
            "git help --info status",
            "git cat-file --filters HEAD:README.md",
            "git ls-remote --upload-pack=custom-upload-pack .",
            "git ls-remote --upload-pack custom-upload-pack .",
            "git ls-remote -u custom-upload-pack .",
            "git log --show-signature -1",
            "git show --show-signature HEAD",
        ]
        for command in dangerous_commands:
            with self.subTest(command=command):
                denied = handle_hook(
                    self.payload(
                        "frontend-engineer",
                        tool_name="Bash",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "only the current release-manager",
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                )

        self.assertEqual(
            handle_hook(
                self.payload(
                    "frontend-engineer",
                    tool_name="Bash",
                    tool_input={"command": "git --no-pager diff --no-ext-diff HEAD~1"},
                )
            ),
            {},
        )

    def test_registered_temporary_employee_is_excluded_from_permanent_role_guard(self):
        self.activate_through("product-manager")
        task = self.workforce.create_task(
            session_id=self.sessions["product-manager"],
            objective="Delegate a bounded product review",
            acceptance_criteria=["Return findings through the parent task gateway"],
        )
        temporary = self.workforce.register_temporary_employee(
            parent_session_id=self.sessions["product-manager"],
            subagent_id="organization-hook-temp",
            task_id=task["task_id"],
        )

        result = handle_hook(
            {
                "session_id": "subagent:organization-hook-temp",
                "cwd": str(self.project),
                "hook_event_name": "PreToolUse",
                "tool_name": "apply_patch",
                "tool_use_id": "tool-temporary",
                "tool_input": self.patch("apps/api/temporary-review.txt"),
            }
        )

        self.assertEqual(temporary["kind"], "TEMP_SUBAGENT")
        self.assertEqual(result, {})
        self.assertEqual(self.audit_rows("ORGANIZATION_WRITE_DENIED"), [])

    def test_unbound_controller_is_read_only_until_it_claims_a_permanent_role(self):
        read_only = handle_hook(
            {
                "session_id": "thread-controller",
                "cwd": str(self.project),
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_use_id": "tool-controller-read",
                "tool_input": {"command": "git status --short"},
            }
        )
        denied_patch = handle_hook(
            {
                "session_id": "thread-controller",
                "cwd": str(self.project),
                "hook_event_name": "PreToolUse",
                "tool_name": "apply_patch",
                "tool_use_id": "tool-controller-write",
                "tool_input": self.patch("apps/web/controller-bypass.ts"),
            }
        )
        denied_script = handle_hook(
            {
                "session_id": "thread-controller",
                "cwd": str(self.project),
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_use_id": "tool-controller-script",
                "tool_input": {"command": "python tools/generate.py"},
            }
        )

        self.assertEqual(read_only, {})
        self.assertEqual(denied_patch["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(denied_script["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("ACTIVE permanent role", denied_patch["hookSpecificOutput"]["permissionDecisionReason"])

    def test_provisioning_candidate_may_only_run_its_exact_stdin_template_claim(self):
        slot = self.workforce.organization_status()["slots"][0]
        session_id = "thread-template-candidate"
        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=slot["slot_id"],
            command_id="ticket-hook-candidate",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id=session_id,
        )
        claim_body = json.dumps(
            {
                "command_id": "claim-hook-candidate",
                "claim_token": ticket["claim_token"],
                "session_capability": ticket["session_capability"],
                "acceptance": ticket["acceptance"],
            },
            separators=(",", ":"),
        )
        exact_command = (
            f"echo '{claim_body}' | "
            + self.workforce_command(f"role claim-template {slot['slot_id']}")
        )
        base = {
            "session_id": session_id,
            "cwd": str(self.project),
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
        }

        context = handle_hook(
            {
                "session_id": session_id,
                "cwd": str(self.project),
                "hook_event_name": "SessionStart",
                "source": "startup",
            }
        )
        allowed = handle_hook(
            {
                **base,
                "tool_use_id": "tool-exact-template-claim",
                "tool_input": {"command": exact_command},
            }
        )
        claim_file = self.project / "claim.json"
        claim_file.write_text(claim_body, encoding="utf-8")
        denied_input_file = handle_hook(
            {
                **base,
                "tool_use_id": "tool-file-template-claim",
                "tool_input": {
                    "command": self.workforce_command(
                        f'role claim-template {slot["slot_id"]} --input "{claim_file.as_posix()}"'
                    )
                },
            }
        )
        denied_other_command = handle_hook(
            {
                **base,
                "tool_use_id": "tool-other-template-command",
                "tool_input": {"command": "git status --short"},
            }
        )
        denied_patch = handle_hook(
            {
                **base,
                "tool_name": "apply_patch",
                "tool_use_id": "tool-template-patch",
                "tool_input": self.patch("product/bypass.md"),
            }
        )

        self.assertIn(
            "Claim-only organization onboarding",
            context["hookSpecificOutput"]["additionalContext"],
        )
        self.assertEqual(allowed, {})
        for denied in (denied_input_file, denied_other_command, denied_patch):
            self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("STALE_EMPLOYEE", denied["hookSpecificOutput"]["permissionDecisionReason"])

    def test_exec_static_nested_graphify_writes_are_denied_for_every_role(self):
        self.activate_through("frontend-engineer")
        sources = (
            (
                "await tools.shell_command({command:"
                "'python -m graphify query architecture'});"
            ),
            (
                "await tools.shell_command({command:'python "
                "scripts/agent_workforce/graphify_worker.py --project-root . "
                "--action build-code'});"
            ),
            (
                "await tools.shell_command({command:"
                "'scripts/agent_workforce/graphify_worker.py "
                "--project-root . --action refresh-code'});"
            ),
        )

        for index, source in enumerate(sources):
            with self.subTest(source=source):
                payload = self.payload(
                    "frontend-engineer",
                    tool_name="exec",
                    tool_input={"code": source},
                )
                payload["tool_use_id"] = f"tool-frontend-exec-graphify-{index}"
                result = handle_hook(payload)

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_static_graphify_loader_and_runners_are_denied_for_every_role(self):
        self.activate_through("frontend-engineer")
        commands = (
            'python -c "import importlib; importlib.import_module(\'graphify\')"',
            "uv run graphify extract .",
            "bash -c graphify",
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                payload = self.payload(
                    "frontend-engineer",
                    tool_name="shell_command",
                    tool_input={"command": command},
                )
                payload["tool_use_id"] = f"tool-frontend-graphify-runner-{index}"
                result = handle_hook(payload)

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_exec_static_read_commands_with_graphify_paths_remain_allowed(self):
        self.activate_through("frontend-engineer")
        sources = (
            (
                "await tools.shell_command({command:'git diff -- "
                "scripts/agent_workforce/graphify_worker.py'});"
            ),
            (
                "await tools.shell_command({command:"
                "'rg graphify_worker.py scripts/agent_workforce'});"
            ),
        )

        for index, source in enumerate(sources):
            with self.subTest(source=source):
                payload = self.payload(
                    "frontend-engineer",
                    tool_name="exec",
                    tool_input={"code": source},
                )
                payload["tool_use_id"] = f"tool-frontend-exec-read-{index}"
                self.assertEqual(handle_hook(payload), {})

    def test_exec_dynamic_nested_graphify_command_stays_ambiguous_and_audited(self):
        self.activate_through("frontend-engineer")
        source = (
            "const moduleName = 'graphify'; "
            "await tools.shell_command({command:'python -m ' + moduleName});"
        )
        payload = self.payload(
            "frontend-engineer",
            tool_name="exec",
            tool_input={"code": source},
        )
        payload["tool_use_id"] = "tool-frontend-exec-dynamic-graphify"

        result = handle_hook(payload)

        self.assertEqual(result, {})
        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["decision"], "AUDIT_ALLOW")
        self.assertNotIn(source, json.dumps(audit[0], ensure_ascii=False))
        self.assertRegex(audit[0]["command_sha256"], r"^[0-9a-f]{64}$")

    def test_exec_static_nested_apply_patch_reuses_ownership_and_system_guards(self):
        self.activate_through("frontend-engineer")

        def nested_patch(path: str) -> str:
            body = self.patch(path)["patch"]
            return f"await tools.apply_patch({json.dumps(body)});"

        owned = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="exec",
                tool_input={"code": nested_patch("apps/web/src/nested.ts")},
            )
        )
        cross_role = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="exec",
                tool_input={"code": nested_patch("apps/api/nested.py")},
            )
        )
        system_managed = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="exec",
                tool_input={"code": nested_patch(".agent-workforce/nested.md")},
            )
        )

        self.assertEqual(owned, {})
        self.assertEqual(
            cross_role["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertIn(
            "OWNERSHIP_VIOLATION",
            cross_role["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertEqual(
            system_managed["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertIn(
            "SYSTEM_MANAGED_PATH",
            system_managed["hookSpecificOutput"]["permissionDecisionReason"],
        )
        draft = self.audit_rows("ORGANIZATION_DRAFT_WRITE_ALLOWED")
        self.assertEqual(len(draft), 1)
        self.assertEqual(draft[0]["paths"], ["apps/web/src/nested.ts"])

    def test_exec_dynamic_nested_apply_patch_stays_ambiguous_and_audited(self):
        self.activate_through("frontend-engineer")
        source = (
            "const target = 'apps/api/nested.py'; "
            "await tools.apply_patch(`*** Begin Patch\n"
            "*** Add File: ${target}\n"
            "+dynamic\n"
            "*** End Patch`);"
        )

        result = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="exec",
                tool_input={"code": source},
            )
        )

        self.assertEqual(result, {})
        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["decision"], "AUDIT_ALLOW")

    def test_exec_static_nested_shell_commands_reuse_write_and_git_guards(self):
        self.activate_through("frontend-engineer")
        cases = (
            (
                "cross-role",
                "await tools.shell_command({command:'Set-Content -LiteralPath apps/api/nested.py -Value unsafe'});",
                "OWNERSHIP_VIOLATION",
            ),
            (
                "system-managed",
                "await tools.shell_command({command:'echo unsafe > .agent-workforce/nested.txt'});",
                "SYSTEM_MANAGED_PATH",
            ),
            (
                "git-write",
                "await tools.shell_command({command:'git add apps/web/src/nested.ts'});",
                "GIT_WRITE_FORBIDDEN",
            ),
            (
                "multiple",
                "await tools.shell_command({command:'Set-Content -LiteralPath apps/web/src/owned.ts -Value ok'});"
                "await tools.shell_command({command:'Set-Content -LiteralPath apps/api/denied.py -Value unsafe'});",
                "OWNERSHIP_VIOLATION",
            ),
        )

        for name, source, expected_reason in cases:
            with self.subTest(name=name):
                result = handle_hook(
                    self.payload(
                        "frontend-engineer",
                        tool_name="exec",
                        tool_input={"code": source},
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    expected_reason,
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_exec_static_owned_shell_write_uses_draft_ownership_policy(self):
        self.activate_through("frontend-engineer")
        source = (
            "await tools.shell_command({command:"
            "'Set-Content -LiteralPath apps/web/src/nested.ts -Value ok'});"
        )

        result = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="exec",
                tool_input={"code": source},
            )
        )

        self.assertEqual(result, {})
        draft = self.audit_rows("ORGANIZATION_DRAFT_WRITE_ALLOWED")
        self.assertEqual(len(draft), 1)
        self.assertEqual(draft[0]["paths"], ["apps/web/src/nested.ts"])
        ambiguous = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(ambiguous), 1)
        self.assertEqual(ambiguous[0]["decision"], "AUDIT_ALLOW")


class EngineeringOrchestratorHookTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        bootstrap = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=2,
            command_id="bootstrap-orchestrator-hook-tests",
            session_id="thread-controller",
        )
        slots = self.workforce.organization_status()["slots"]
        self.slot = next(
            slot for slot in slots if slot["alias"] == "engineering-orchestrator"
        )
        self.session_id = "thread-engineering-orchestrator"
        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=self.slot["slot_id"],
            command_id="ticket-engineering-orchestrator",
            issuer_session_id="thread-controller",
            issuer_session_capability=bootstrap["session_capability"],
            target_session_id=self.session_id,
        )
        self.workforce.claim_template_role(
            slot_id=self.slot["slot_id"],
            session_id=self.session_id,
            claim_token=ticket["claim_token"],
            session_capability=ticket["session_capability"],
            acceptance=ticket["acceptance"],
            command_id="claim-engineering-orchestrator",
        )

    def tearDown(self):
        self.workforce.close()
        self.temp_dir.cleanup()

    def payload(self, *, tool_name: str, tool_input: object, suffix: str) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "cwd": str(self.project),
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_use_id": f"tool-orchestrator-{suffix}",
            "tool_input": tool_input,
        }

    @staticmethod
    def patch(path: str) -> dict[str, str]:
        return {
            "patch": (
                "*** Begin Patch\n"
                f"*** Add File: {path}\n"
                "+draft\n"
                "*** End Patch"
            )
        }

    def finalize_ownership_for_test(self) -> None:
        with self.workforce.database.immediate() as connection:
            connection.execute("UPDATE organization_ownership_policies SET status = 'FINAL'")
            connection.execute("UPDATE organizations SET ownership_status = 'FINAL'")

    def audit_rows(self, event_type: str) -> list[dict[str, object]]:
        return [
            json.loads(row["details_json"])
            for row in self.workforce.database.connection.execute(
                "SELECT details_json FROM audit_events WHERE event_type = ? ORDER BY created_at",
                (event_type,),
            )
        ]

    def adapter_command(self, action: str) -> str:
        executable = Path(sys.executable).resolve().as_posix()
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "graphify_adapter.py"
        ).as_posix()
        return (
            f"{executable} {script} --project-root "
            f"{self.project.resolve().as_posix()} {action}"
        )

    def test_draft_ownership_blocks_orchestrator_writes_but_allows_adapter_status(self):
        denied = handle_hook(
            self.payload(
                tool_name="apply_patch",
                tool_input=self.patch("capabilities/requests/request-1/orchestration.md"),
                suffix="draft-write",
            )
        )
        adapter_status = handle_hook(
            self.payload(
                tool_name="shell_command",
                tool_input={"command": self.adapter_command("status")},
                suffix="adapter-status",
            )
        )

        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "ORGANIZATION_OWNERSHIP_NOT_FINAL",
            denied["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertEqual(adapter_status, {})

    def test_final_ownership_allows_only_declared_paths(self):
        self.finalize_ownership_for_test()

        allowed = handle_hook(
            self.payload(
                tool_name="apply_patch",
                tool_input=self.patch("capabilities/requests/request-1/orchestration.json"),
                suffix="owned-write",
            )
        )
        denied = handle_hook(
            self.payload(
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/bypass.ts"),
                suffix="cross-role-write",
            )
        )

        self.assertEqual(allowed, {})
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("belongs to frontend-engineer", denied["hookSpecificOutput"]["permissionDecisionReason"])

    def test_raw_graphify_and_install_commands_are_denied(self):
        self.finalize_ownership_for_test()
        commands = (
            "graphify extract . --code-only",
            "graphify.exe extract . --code-only",
            "python -m graphify query architecture",
            "python -m graphify.cli query architecture",
            "echo ok; graphify extract . --code-only",
            "python -c \"import graphify; graphify.extract([])\"",
            "python -c \"from graphify import extract\"",
            "py -c \"__import__('graphify')\"",
            "uv tool install --upgrade graphifyy",
            "pip install graphifyy==0.9.35",
            "npx skills add owner/repo -g -y",
        )

        results = [
            handle_hook(
                self.payload(
                    tool_name="shell_command",
                    tool_input={"command": command},
                    suffix=f"blocked-{index}",
                )
            )
            for index, command in enumerate(commands)
        ]

        for result in results:
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn(
                "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                result["hookSpecificOutput"]["permissionDecisionReason"],
            )

        read_only_search = handle_hook(
            self.payload(
                tool_name="shell_command",
                tool_input={"command": "rg graphify scripts"},
                suffix="read-only-graphify-search",
            )
        )
        self.assertEqual(read_only_search, {})

    def test_install_command_wrappers_are_denied(self):
        self.finalize_ownership_for_test()
        commands = (
            "py -m pip install requests==2.32.4",
            "cmd /c pip install requests==2.32.4",
            "npm exec skills -- add owner/repo",
            "pnpm dlx skills add owner/repo",
            "poetry add requests==2.32.4",
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-wrapper-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_literal_shell_wrappers_reparse_forbidden_commands(self):
        self.finalize_ownership_for_test()
        commands = (
            'powershell -Command "pip install requests==2.32.4"',
            "pwsh -c 'python -m graphify query architecture'",
            'bash -c "pip install requests==2.32.4"',
            "sh -c 'python -m graphify query architecture'",
            'cmd /c "pip install requests==2.32.4"',
            'cmd.exe /d /s /c "python -m graphify query architecture"',
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-literal-wrapper-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_literal_graphify_loaders_and_runners_are_denied(self):
        self.finalize_ownership_for_test()
        commands = (
            'python -c "import importlib; importlib.import_module(\'graphify\')"',
            'python -c "import runpy; runpy.run_module(\'graphify\')"',
            "uv run graphify extract .",
            "poetry run graphify extract .",
            "pipenv run graphify extract .",
            "conda run graphify extract .",
            "conda run -n x graphify extract .",
            "conda run --name x graphify extract .",
            "micromamba run -n x graphify extract .",
            "env uv run graphify extract .",
            "npm exec graphify",
            "pnpm exec graphify",
            "yarn exec graphify",
            "bun run graphify",
            "bash -c graphify",
            "cmd /c graphify",
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-graphify-runner-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_literal_process_wrappers_reparse_raw_graphify_commands(self):
        self.finalize_ownership_for_test()
        commands = (
            "command graphify extract .",
            "nohup graphify extract .",
            "sudo -- graphify extract .",
            "xargs graphify",
            "exec graphify extract .",
            "time -p graphify extract .",
            "nice -n 5 graphify extract .",
            "timeout --signal TERM 10 graphify extract .",
            "watch -n 1 graphify extract .",
            "setsid --fork graphify extract .",
            'cmd /c "call graphify extract ."',
            'powershell -Command "Start-Process graphify"',
            'powershell -Command "Invoke-Expression \'graphify extract .\'"',
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-process-wrapper-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_literal_python_process_calls_reparse_raw_graphify_commands(self):
        self.finalize_ownership_for_test()
        commands = (
            'python -c "import os; os.system(\'graphify extract .\')"',
            (
                'python -c "import subprocess; '
                "subprocess.run(['graphify', 'extract', '.'])\""
            ),
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-python-process-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_literal_python_aliases_reparse_all_forbidden_capabilities(self):
        self.finalize_ownership_for_test()
        commands = (
            'python -c "import os as operating; operating.system(\'pip install x\')"',
            (
                'python -c "from os import popen as launch; '
                "launch('npx skills add owner/repo')\""
            ),
            (
                'python -c "import os; '
                "os.execlp('uvx', 'uvx', 'graphifyy')\""
            ),
            (
                'python -c "from os import execlp as launch; '
                "launch('pip', 'pip', 'install', 'x')\""
            ),
            (
                'python -c "import subprocess as process; '
                "process.run(['graphify', 'extract', '.'])\""
            ),
            (
                'python -c "from subprocess import run as launch; '
                "launch(['pip', 'install', 'x'])\""
            ),
            (
                'python -c "import subprocess; '
                "subprocess.run('npx skills add owner/repo', shell=True)\""
            ),
            (
                'python -c "from subprocess import Popen; '
                "Popen('uvx graphifyy', shell=True)\""
            ),
            (
                'python -c "import subprocess; '
                "subprocess.run(args=['pip', 'install', 'x'])\""
            ),
            (
                'python -c "import importlib as loader; '
                "loader.import_module('graphify')\""
            ),
            (
                'python -c "from runpy import run_module as load; '
                "load('graphify')\""
            ),
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-python-alias-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_literal_python_nested_module_and_process_wrappers_are_denied(self):
        self.finalize_ownership_for_test()
        commands = (
            'python -c "__import__(\'os\').system(\'graphify extract .\')"',
            (
                'python -c "import importlib; '
                "importlib.import_module('os').system('pip install x')\""
            ),
            (
                'python -c "import subprocess; '
                "subprocess.Popen(['cmd', '/c', 'graphify extract .'])\""
            ),
            (
                'python -c "import subprocess; '
                "subprocess.run(['bash', '-c', 'pip install x'])\""
            ),
            (
                'python -c "import asyncio; '
                "asyncio.create_subprocess_shell('npx skills add owner/repo')\""
            ),
            (
                'python -c "import os; '
                "os.spawnlp(os.P_NOWAIT, 'graphify', 'graphify', 'extract', '.')\""
            ),
            (
                'python -c "import os; '
                "os.execvp('graphify', ['graphify', 'extract', '.'])\""
            ),
            (
                'python -c "import os; '
                "os.execv('/bin/sh', ['sh', '-c', 'pip install x'])\""
            ),
            (
                'python -c "import os; '
                "os.spawnvp(os.P_NOWAIT, 'graphify', ['graphify', 'extract', '.'])\""
            ),
            (
                'python -c "import os; '
                "os.posix_spawnp('graphify', ['graphify', 'extract', '.'], {})\""
            ),
            (
                'python -c "import os; '
                "os.execlpe('graphify', 'graphify', 'extract', '.', {})\""
            ),
            (
                'python -c "import importlib; '
                "importlib.import_module('os').execvp('graphify', ['graphify'])\""
            ),
            (
                'python -c "import subprocess; '
                "subprocess.getoutput('graphify extract .')\""
            ),
            (
                'python -c "from subprocess import getstatusoutput; '
                "getstatusoutput('pip install x')\""
            ),
            (
                'python -c "import subprocess; '
                "subprocess.Popen('graphify extract .')\""
            ),
            (
                'python -c "import subprocess; '
                "subprocess.run('pip install x')\""
            ),
            (
                "python -c 'exec(\"import os; "
                "os.system(\\\"graphify extract .\\\")\")'"
            ),
            'python -c "eval(\"__import__(\'graphify\')\")"',
            (
                "python -c 'exec(compile(\"import os; "
                "os.system(\\\"graphify extract .\\\")\", "
                "\"<hook>\", \"exec\"))'"
            ),
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-python-nested-wrapper-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_literal_platform_wrappers_reparse_all_forbidden_capabilities(self):
        self.finalize_ownership_for_test()
        commands = (
            'cmd /c "@graphify extract ."',
            'cmd /c "@pip install x"',
            'cmd /c "start /wait graphify extract ."',
            'powershell -Command "Start-Process pip -ArgumentList \'install\',\'x\'"',
            (
                'powershell -Command "Start-Process -FilePath npx '
                "-ArgumentList 'skills','add','owner/repo'\""
            ),
            (
                'powershell -Command "Start-Process '
                "-ArgumentList 'install','x' -FilePath pip -Wait\""
            ),
            'powershell -Command "Start-Process pip -ArgumentList \'install x\'"',
            (
                'powershell -Command "Start-Process pip '
                "-ArgumentList @('install','x')\""
            ),
            'powershell -Command "Invoke-Expression \'pip install x\'"',
            "wsl graphify extract .",
            "wsl --exec pip install x",
            "wsl sh -c 'npx skills add owner/repo'",
            "busybox sh -c 'uvx graphifyy'",
            "wsl busybox sh -c 'pip install x'",
            " ".join(["wsl"] * 10 + ["pip", "install", "x"]),
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-platform-wrapper-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_exec_static_template_literals_reparse_forbidden_capabilities(self):
        self.finalize_ownership_for_test()
        sources = (
            "await tools.shell_command({command:`graphify extract .`});",
            "await tools.exec_command({cmd:String.raw`pip install x`});",
            (
                "await tools.shell_command({command:`pip install x`, "
                "timeout_ms:1000, workdir:'D:/project'});"
            ),
            (
                "const result = await tools.shell_command("
                "{command:String.raw`npx skills add owner/repo`}); text(result);"
            ),
        )

        for index, source in enumerate(sources):
            with self.subTest(source=source):
                result = handle_hook(
                    self.payload(
                        tool_name="exec",
                        tool_input={"code": source},
                        suffix=f"blocked-js-template-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_literal_package_runner_aliases_cannot_execute_skills_cli(self):
        self.finalize_ownership_for_test()
        commands = (
            "corepack pnpm dlx skills add owner/repo",
            "npm x skills add owner/repo",
            "yarn dlx skills add owner/repo",
            "bun x skills add owner/repo",
            "pnpm --package skills dlx",
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-package-runner-alias-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_additional_package_manager_mutations_are_denied(self):
        self.finalize_ownership_for_test()
        commands = (
            "python -m uv pip install requests==2.32.4",
            "py -m uv pip install requests==2.32.4",
            "poetry remove requests",
            "poetry update requests",
            "npm install -g skills",
            "pnpm add graphifyy",
            "yarn add graphifyy",
            "bun add graphifyy",
            "uvx graphifyy",
            "pipenv install requests",
            "conda install requests",
            "winget install graphifyy",
            "choco install graphifyy",
            "scoop install graphifyy",
            'powershell -Command "Install-Module Graphifyy"',
            "dotnet tool install graphifyy",
            "dotnet tool update graphifyy",
            "dotnet tool uninstall graphifyy",
            "cargo install graphifyy",
            "gem install graphifyy",
            "go install example.com/tool@latest",
            "go install example.com/tool@v1.2.3",
            "composer require vendor/package",
            "composer remove vendor/package",
            "composer update vendor/package",
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-package-manager-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_dynamic_additional_package_manager_command_stays_audited(self):
        self.finalize_ownership_for_test()
        command = "$installer install graphifyy"

        result = handle_hook(
            self.payload(
                tool_name="shell_command",
                tool_input={"command": command},
                suffix="dynamic-package-manager",
            )
        )

        self.assertEqual(result, {})
        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["decision"], "AUDIT_ALLOW")

    def test_literal_dependency_mutation_aliases_are_denied(self):
        self.finalize_ownership_for_test()
        commands = (
            'bash -lc "pip install requests"',
            "env pip install requests",
            "npm i -g skills",
            "npm ci",
            "npm rm",
            "pnpm i",
            "yarn up",
            "bun i",
            "poetry install",
            "poetry self add",
            "conda create",
            "micromamba install",
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"blocked-mutation-alias-{index}",
                    )
                )

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_dynamic_shell_wrapper_bodies_stay_ambiguous_and_audited(self):
        self.finalize_ownership_for_test()
        commands = (
            'powershell -Command "$runtime -m graphify query architecture"',
            'bash -c "$runtime -m graphify query architecture"',
            "bash -c $runtime",
            'bash -lc "$runtime install requests"',
            'cmd /c "%RUNTIME% -m graphify query architecture"',
            "env $runtime install requests",
            "uv run $runtime extract .",
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"dynamic-wrapper-{index}",
                    )
                )
                self.assertEqual(result, {})

        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), len(commands))
        self.assertTrue(all(row["decision"] == "AUDIT_ALLOW" for row in audit))
        serialized = json.dumps(audit, ensure_ascii=False)
        for command in commands:
            self.assertNotIn(command, serialized)
        self.assertTrue(
            all(re.fullmatch(r"[0-9a-f]{64}", row["command_sha256"]) for row in audit)
        )

    def test_read_only_git_diff_allows_graphify_named_file_path(self):
        self.finalize_ownership_for_test()

        result = handle_hook(
            self.payload(
                tool_name="shell_command",
                tool_input={
                    "command": "git diff -- scripts/agent_workforce/graphify_adapter.py"
                },
                suffix="read-only-graphify-path",
            )
        )

        self.assertEqual(result, {})

    def test_dynamic_graphify_shell_stays_ambiguous_and_audited(self):
        self.finalize_ownership_for_test()
        command = "$runtime -m graphify query architecture"

        result = handle_hook(
            self.payload(
                tool_name="shell_command",
                tool_input={"command": command},
                suffix="dynamic-graphify",
            )
        )

        self.assertEqual(result, {})
        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["decision"], "AUDIT_ALLOW")
        self.assertNotIn(command, json.dumps(audit[0], ensure_ascii=False))
        self.assertRegex(audit[0]["command_sha256"], r"^[0-9a-f]{64}$")

    def test_dynamic_python_module_loading_stays_ambiguous_and_audited(self):
        self.finalize_ownership_for_test()
        command = (
            'python -c "import importlib; module = \'graph\' + \'ify\'; '
            'importlib.import_module(module)"'
        )

        result = handle_hook(
            self.payload(
                tool_name="shell_command",
                tool_input={"command": command},
                suffix="dynamic-python-module",
            )
        )

        self.assertEqual(result, {})
        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]["decision"], "AUDIT_ALLOW")
        self.assertNotIn(command, json.dumps(audit[0], ensure_ascii=False))

    def test_dynamic_process_wrappers_stay_ambiguous_and_audited(self):
        self.finalize_ownership_for_test()
        commands = (
            'powershell -Command "$runtime = \'graphify\'; Start-Process $runtime"',
            'powershell -Command "$cmd = \'graphify\'; Invoke-Expression $cmd"',
            'python -c "import os; command = \'graph\' + \'ify\'; os.system(command)"',
            (
                'python -c "import subprocess; command = \'graph\' + \'ify\'; '
                'subprocess.run([command])"'
            ),
            'node -e "require(\'child_process\').execSync(\'graphify extract .\')"',
            'ruby -e "system(\'graphify extract .\')"',
            'perl -e "system(\'graphify extract .\')"',
            "xargs $runtime",
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"dynamic-process-wrapper-{index}",
                    )
                )
                self.assertEqual(result, {})

        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), len(commands))
        self.assertTrue(all(row["decision"] == "AUDIT_ALLOW" for row in audit))

    def test_dynamic_python_and_js_process_commands_stay_audited(self):
        self.finalize_ownership_for_test()
        payloads = (
            (
                "shell_command",
                {
                    "command": (
                        'python -c "import subprocess; command = \'pip \' + \'install\'; '
                        'subprocess.run(command, shell=True)"'
                    )
                },
            ),
            (
                "shell_command",
                {
                    "command": (
                        'python -c "from subprocess import run; '
                        "run(['rg', 'graphify', 'scripts'])\""
                    )
                },
            ),
            (
                "exec",
                {
                    "code": (
                        "const executable = 'graphify'; "
                        "await tools.shell_command({command:`${executable} extract .`});"
                    )
                },
            ),
            (
                "exec",
                {
                    "code": (
                        "const action = 'install'; "
                        "await tools.exec_command({cmd:String.raw`pip ${action} x`});"
                    )
                },
            ),
            (
                "exec",
                {
                    "code": (
                        "const command = 'pip ' + action; "
                        "await tools.shell_command({command});"
                    )
                },
            ),
        )

        for index, (tool_name, tool_input) in enumerate(payloads):
            with self.subTest(tool_name=tool_name, tool_input=tool_input):
                result = handle_hook(
                    self.payload(
                        tool_name=tool_name,
                        tool_input=tool_input,
                        suffix=f"dynamic-python-js-{index}",
                    )
                )
                self.assertEqual(result, {})

        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), len(payloads))
        self.assertTrue(all(row["decision"] == "AUDIT_ALLOW" for row in audit))

    def test_read_commands_can_search_for_wrapper_examples_and_graphify_paths(self):
        self.finalize_ownership_for_test()
        commands = (
            "git diff -- scripts/agent_workforce/graphify_adapter.py",
            'rg "Start-Process graphify" scripts tests',
            'rg "subprocess.run\\(\\[\'graphify\'" tests',
        )

        for index, command in enumerate(commands):
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"read-wrapper-example-{index}",
                    )
                )
                self.assertEqual(result, {})

    def test_exec_read_and_dynamic_graphify_text_are_not_substring_denied(self):
        self.finalize_ownership_for_test()
        sources = (
            (
                "await tools.shell_command({command:'git diff -- "
                "scripts/agent_workforce/graphify_worker.py'});"
            ),
            (
                "const moduleName = 'graphify'; "
                "await tools.shell_command({command:'python -m ' + moduleName});"
            ),
        )

        for index, source in enumerate(sources):
            with self.subTest(source=source):
                result = handle_hook(
                    self.payload(
                        tool_name="exec",
                        tool_input={"code": source},
                        suffix=f"exec-nonsubstring-{index}",
                    )
                )
                self.assertEqual(result, {})

        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), len(sources))
        self.assertTrue(all(row["decision"] == "AUDIT_ALLOW" for row in audit))

    def test_graphify_output_cannot_be_manually_patched_around_adapter(self):
        self.finalize_ownership_for_test()

        result = handle_hook(
            self.payload(
                tool_name="apply_patch",
                tool_input=self.patch("graphify-out/graph.json"),
                suffix="manual-map-write",
            )
        )

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "GRAPHIFY_ADAPTER_REQUIRED",
            result["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_exec_static_nested_patch_cannot_bypass_graphify_adapter(self):
        self.finalize_ownership_for_test()
        patch_body = self.patch("graphify-out/graph.json")["patch"]

        result = handle_hook(
            self.payload(
                tool_name="exec",
                tool_input={
                    "code": f"await tools.apply_patch({json.dumps(patch_body)});"
                },
                suffix="nested-manual-map-write",
            )
        )

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "GRAPHIFY_ADAPTER_REQUIRED",
            result["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_exact_adapter_command_is_allowed_after_finalization(self):
        self.finalize_ownership_for_test()

        result = handle_hook(
            self.payload(
                tool_name="shell_command",
                tool_input={"command": self.adapter_command("build-code")},
                suffix="adapter-build",
            )
        )

        self.assertEqual(result, {})


if __name__ == "__main__":
    unittest.main()
