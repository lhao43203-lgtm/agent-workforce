from __future__ import annotations

import json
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


if __name__ == "__main__":
    unittest.main()
