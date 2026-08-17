from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_workforce import hooks as hooks_module
from agent_workforce.hooks import handle_hook
from agent_workforce.service import Workforce, WorkforceError, content_hash


class OrganizationOwnershipHookTests(unittest.TestCase):
    CODE_ROLE_ALIASES = {
        "frontend-engineer",
        "backend-engineer",
        "data-engineer",
        "platform-engineer",
        "qa-automation-engineer",
        "site-reliability-engineer",
    }

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.container = Path(self.temp_dir.name)
        self.project = self.container / "project"
        self.project.mkdir()
        self.workforce = Workforce(self.project)
        self.workforce.initialize(mode="fallback")
        bootstrap = self.workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=3,
            command_id="bootstrap-hook-tests",
            session_id="thread-controller",
        )
        self.controller_capability = bootstrap["session_capability"]
        self.sessions: dict[str, str] = {}
        self.code_tasks: dict[str, dict[str, object]] = {}
        self.tool_use_sequence = 0
        subprocess.run(
            ["git", "init", "-b", "main"],
            cwd=self.project,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "config", "user.email", "workforce-tests@example.invalid"],
            cwd=self.project,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Agent Workforce Tests"],
            cwd=self.project,
            check=True,
        )
        subprocess.run(
            ["git", "config", "core.autocrlf", "false"],
            cwd=self.project,
            check=True,
        )
        (self.project / ".gitignore").write_text(
            ".agent-workforce/\n", encoding="utf-8"
        )
        subprocess.run(["git", "add", "-A"], cwd=self.project, check=True)
        subprocess.run(
            ["git", "commit", "-m", "test baseline"],
            cwd=self.project,
            check=True,
            capture_output=True,
            text=True,
        )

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
            if alias in self.CODE_ROLE_ALIASES:
                self.code_tasks[alias] = self.workforce.create_task(
                    session_id=session_id,
                    objective=f"Implement the bounded {alias} hook-test slice",
                    acceptance_criteria=[
                        "Only owned project paths are changed and verification is recorded"
                    ],
                    status="IN_PROGRESS",
                    command_id=f"hook-test-task-{alias}",
                )

    def finish_code_task(self, alias: str, *, status: str = "DONE") -> dict[str, object]:
        task = self.workforce.get_task(str(self.code_tasks[alias]["task_id"]))
        updated = self.workforce.update_task(
            session_id=self.sessions[alias],
            task_id=task["task_id"],
            expected_version=task["version"],
            status=status,
            checkpoint="Bounded implementation stopped at a durable review boundary.",
            verification={"reviewed": True, "tests": "hook fixture"},
            command_id=f"finish-hook-test-task-{alias}-{task['version']}",
        )
        self.code_tasks[alias] = updated
        return updated

    def payload(self, alias: str, *, tool_name: str, tool_input: object) -> dict[str, object]:
        self.tool_use_sequence += 1
        return {
            "session_id": self.sessions[alias],
            "cwd": str(self.project),
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_use_id": f"tool-{alias}-{self.tool_use_sequence}",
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

    def test_solution_architect_capability_wrapper_defers_finalize_to_service_authorization(self):
        self.activate_through("solution-architect")
        session_id = self.sessions["solution-architect"]
        with self.workforce.database.immediate() as connection:
            connection.execute(
                "UPDATE employee_sessions SET session_capability_hash = ? WHERE session_id = ?",
                (content_hash("session_test"), session_id),
            )
        executable = Path(sys.executable).resolve().as_posix()
        script = (Path(__file__).resolve().parents[1] / "scripts" / "workforce.py").as_posix()
        body = json.dumps(
            {
                "command_id": "finalize-test",
                "request_id": "request-test",
                "adr_task_id": "task_" + "a" * 32,
                "ownership": [],
                "approval_message_ids": [],
            },
            separators=(",", ":"),
        )
        command = (
            "$env:AGENT_WORKFORCE_SESSION_CAPABILITY = 'session_test'; try {\n"
            f"@'\n{body}\n'@ | & '{executable}' '{script}' --project-root "
            f"'{self.project.resolve().as_posix()}' organization ownership finalize\n"
            "} finally { Remove-Item Env:\\AGENT_WORKFORCE_SESSION_CAPABILITY "
            "-ErrorAction SilentlyContinue }"
        )

        result = handle_hook(
            self.payload(
                "solution-architect",
                tool_name="Bash",
                tool_input={"command": command},
            )
        )

        self.assertEqual(result, {})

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

    def test_v3_all_direct_and_wrapped_git_commands_require_the_managed_broker(self):
        self.activate_through("release-manager")

        cases = (
            ("frontend-engineer", "git status --short"),
            ("release-manager", "git status --short"),
            ("release-manager", "git add -- release/notes.md"),
            ("release-manager", 'cmd /c "git status --short"'),
            ("release-manager", 'powershell -Command "git diff --stat"'),
        )
        for alias, command in cases:
            with self.subTest(alias=alias, command=command):
                result = handle_hook(
                    self.payload(
                        alias,
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertTrue(
                    "GIT_BROKER_REQUIRED"
                    in result["hookSpecificOutput"]["permissionDecisionReason"]
                    or "UNSAFE_GIT_WRAPPER"
                    in result["hookSpecificOutput"]["permissionDecisionReason"]
                )

    def test_static_wrappers_cannot_hide_git_writes_from_role_fencing(self):
        self.activate_through("release-manager")
        wrapped_writes = (
            "python -c \"import subprocess; subprocess.run(['git','reset','--hard'])\"",
            'cmd /c "git reset --hard"',
            'powershell -Command "git commit -am bypass"',
        )

        for index, command in enumerate(wrapped_writes):
            with self.subTest(command=command):
                denied = handle_hook(
                    self.payload(
                        "frontend-engineer",
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertTrue(
                    "GIT_WRITE_FORBIDDEN"
                    in denied["hookSpecificOutput"]["permissionDecisionReason"]
                    or "UNSAFE_GIT_WRAPPER"
                    in denied["hookSpecificOutput"]["permissionDecisionReason"]
                )

        release_denied = handle_hook(
            self.payload(
                "release-manager",
                tool_name="shell_command",
                tool_input={'command': 'cmd /c "git commit -am reviewed"'},
            )
        )
        self.assertEqual(
            release_denied["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertIn(
            "UNSAFE_GIT_WRAPPER",
            release_denied["hookSpecificOutput"]["permissionDecisionReason"],
        )
        wrapped_reads = (
            'cmd /c "git status --short"',
            'powershell -Command "git diff HEAD"',
            'sh -c "git status --short"',
            "python -c \"import subprocess; subprocess.run(['git','status'])\"",
            "GIT_DIR=.git git status --short",
            "env GIT_OPTIONAL_LOCKS=0 git diff HEAD",
            r'cmd /c "C:\Temp\git.exe status"',
            r'powershell -Command ".\tools\git.exe diff HEAD"',
            r'& ".\tools\git.exe" status',
            "git status --short && echo bypass",
            "git diff HEAD | type",
        )
        for command in wrapped_reads:
            with self.subTest(command=command):
                denied = handle_hook(
                    self.payload(
                        "frontend-engineer",
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "UNSAFE_GIT_WRAPPER",
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_path_qualified_fake_git_executables_are_never_treated_as_read_only(self):
        self.activate_through("frontend-engineer")
        commands = (r"C:\Temp\git.exe status", r".\tools\git.exe diff HEAD")
        for command in commands:
            with self.subTest(command=command):
                denied = handle_hook(
                    self.payload(
                        "frontend-engineer",
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "UNSAFE_GIT_WRAPPER",
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_code_role_requires_a_clean_recoverable_git_baseline_before_writing(self):
        self.activate_through("frontend-engineer")

        subprocess.run(
            ["git", "update-ref", "-d", "refs/heads/main"],
            cwd=self.project,
            check=True,
        )
        no_head = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/no-head.ts"),
            )
        )
        self.assertEqual(no_head["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "CODE_GIT_BASELINE_REQUIRED",
            no_head["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_git_probe_rejects_an_untrusted_path_executable(self):
        fake_git = self.container / ("git.exe" if sys.platform == "win32" else "git")
        fake_git.write_bytes(b"untrusted")
        original_which = hooks_module.shutil.which
        hooks_module.shutil.which = lambda *_args, **_kwargs: str(fake_git)
        try:
            with self.assertRaisesRegex(OSError, "trusted installation root"):
                hooks_module._git_probe(
                    self.project, "rev-parse", "--show-toplevel"
                )
        finally:
            hooks_module.shutil.which = original_which

    def _assert_legacy_code_role_write_without_git(self, version: int) -> None:
        legacy_project = self.container / f"legacy-v{version}"
        legacy_project.mkdir()
        legacy = Workforce(legacy_project)
        try:
            legacy.initialize(mode="fallback")
            bootstrap = legacy.organization_bootstrap(
                template_id="enterprise-web-saas-14",
                template_version=version,
                command_id=f"bootstrap-legacy-v{version}-git-compatibility",
                session_id=f"thread-legacy-v{version}-controller",
            )
            sessions: dict[str, str] = {}
            slots = legacy.organization_status()["slots"]
            target_batch = next(
                slot["batch"]
                for slot in slots
                if slot["alias"] == "frontend-engineer"
            )
            for slot in slots:
                if slot["batch"] >= target_batch and slot["alias"] != "frontend-engineer":
                    continue
                alias = slot["alias"]
                session_id = f"thread-legacy-v{version}-{alias}"
                ticket = legacy.organization_onboarding_ticket(
                    slot_id=slot["slot_id"],
                    command_id=f"ticket-legacy-v{version}-{alias}",
                    issuer_session_id=f"thread-legacy-v{version}-controller",
                    issuer_session_capability=bootstrap["session_capability"],
                    target_session_id=session_id,
                )
                legacy.claim_template_role(
                    slot_id=slot["slot_id"],
                    session_id=session_id,
                    claim_token=ticket["claim_token"],
                    session_capability=ticket["session_capability"],
                    acceptance=ticket["acceptance"],
                    command_id=f"claim-legacy-v{version}-{alias}",
                )
                sessions[alias] = session_id

            result = handle_hook(
                {
                    "session_id": sessions["frontend-engineer"],
                    "cwd": str(legacy_project),
                    "hook_event_name": "PreToolUse",
                    "tool_name": "apply_patch",
                    "tool_use_id": "tool-legacy-frontend",
                    "tool_input": self.patch("apps/web/src/legacy.ts"),
                }
            )

            self.assertEqual(result, {})
            task = legacy.create_task(
                session_id=sessions["frontend-engineer"],
                objective="Delegate a legacy compatibility check",
                acceptance_criteria=["Return one bounded legacy result"],
            )
            temporary = legacy.register_temporary_employee(
                parent_session_id=sessions["frontend-engineer"],
                subagent_id=f"legacy-v{version}-temporary",
                task_id=task["task_id"],
            )
            self.assertEqual(
                handle_hook(
                    {
                        "session_id": temporary["session_id"],
                        "cwd": str(legacy_project),
                        "hook_event_name": "PreToolUse",
                        "tool_name": "apply_patch",
                        "tool_use_id": f"tool-legacy-v{version}-temporary",
                        "tool_input": self.patch("apps/web/src/legacy-temporary.ts"),
                    }
                ),
                {},
            )
        finally:
            legacy.close()

    def test_legacy_v1_code_role_write_does_not_require_a_git_repository(self):
        self._assert_legacy_code_role_write_without_git(1)

    def test_legacy_v2_code_role_write_does_not_require_a_git_repository(self):
        self._assert_legacy_code_role_write_without_git(2)

    def test_code_role_rejects_dirty_first_baseline_and_detached_head(self):
        self.activate_through("frontend-engineer")
        (self.project / "untracked-before-baseline.txt").write_text(
            "user work\n", encoding="utf-8"
        )
        dirty = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/dirty-baseline.ts"),
            )
        )
        self.assertEqual(dirty["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "CODE_GIT_WORKTREE_NOT_CLEAN",
            dirty["hookSpecificOutput"]["permissionDecisionReason"],
        )

        (self.project / "untracked-before-baseline.txt").unlink()
        subprocess.run(
            ["git", "checkout", "--detach", "HEAD"],
            cwd=self.project,
            check=True,
            capture_output=True,
        )
        detached = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/detached-baseline.ts"),
            )
        )
        self.assertEqual(
            detached["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertIn(
            "CODE_GIT_BASELINE_REQUIRED",
            detached["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_code_role_rejects_a_repository_root_above_the_workforce_project(self):
        self.activate_through("frontend-engineer")
        (self.project / ".git").rename(self.container / "saved-project-git")
        (self.container / ".gitignore").write_text(
            "saved-project-git/\nproject/.agent-workforce/\n", encoding="utf-8"
        )
        subprocess.run(
            ["git", "init", "-b", "main"],
            cwd=self.container,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "config", "user.email", "workforce-tests@example.invalid"],
            cwd=self.container,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Agent Workforce Tests"],
            cwd=self.container,
            check=True,
        )
        subprocess.run(["git", "add", "-A"], cwd=self.container, check=True)
        subprocess.run(
            ["git", "commit", "-m", "outer baseline"],
            cwd=self.container,
            check=True,
            capture_output=True,
            text=True,
        )

        denied = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/nested-root.ts"),
            )
        )

        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "CODE_GIT_BASELINE_REQUIRED",
            denied["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_code_role_baseline_is_recorded_once_and_allows_the_same_head_to_continue(self):
        self.activate_through("frontend-engineer")

        first = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/first.ts"),
            )
        )
        (self.project / "apps" / "web" / "src").mkdir(parents=True, exist_ok=True)
        (self.project / "apps" / "web" / "src" / "first.ts").write_text(
            "first\n", encoding="utf-8"
        )
        second = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/second.ts"),
            )
        )

        self.assertEqual(first, {})
        self.assertEqual(second, {})
        baselines = self.audit_rows("ORGANIZATION_CODE_GIT_BASELINE_CAPTURED")
        self.assertEqual(len(baselines), 1)
        self.assertRegex(baselines[0]["head_sha"], r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
        self.assertEqual(baselines[0]["branch"], "main")
        self.assertEqual(baselines[0]["worktree_state"], "CLEAN")

    def test_second_code_role_cannot_join_the_same_baseline_before_the_first_write_occurs(self):
        self.activate_through("backend-engineer")
        self.activate_through("frontend-engineer")
        self.assertEqual(
            handle_hook(
                self.payload(
                    "frontend-engineer",
                    tool_name="apply_patch",
                    tool_input=self.patch("apps/web/src/in-progress.ts"),
                )
            ),
            {},
        )
        denied = handle_hook(
            self.payload(
                "backend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/api/src/concurrent.ts"),
            )
        )

        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "CODE_GIT_WORKTREE_RESERVED",
            denied["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_direct_git_reads_and_owned_outputs_require_the_managed_broker(self):
        self.activate_through("release-manager")

        ordinary_reads = [
            "git diff --stat HEAD~1",
            "git show --stat HEAD",
            "git log -1 --oneline",
        ]
        for command in ordinary_reads:
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        "frontend-engineer",
                        tool_name="Bash",
                        tool_input={"command": command},
                    )
                )
                self.assertIn(
                    "GIT_BROKER_REQUIRED",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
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
        self.assertIn(
            "GIT_BROKER_REQUIRED",
            allowed_relative["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertIn(
            "GIT_BROKER_REQUIRED",
            allowed_absolute["hookSpecificOutput"]["permissionDecisionReason"],
        )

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

        broker_required = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="Bash",
                tool_input={"command": "git --no-pager diff --no-ext-diff HEAD~1"},
            )
        )
        self.assertIn(
            "GIT_BROKER_REQUIRED",
            broker_required["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_direct_git_reads_require_broker_and_unsafe_context_is_rejected_first(self):
        self.activate_through("release-manager")
        broker_required = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="shell_command",
                tool_input={"command": "git --no-pager status --short"},
            )
        )
        self.assertIn(
            "GIT_BROKER_REQUIRED",
            broker_required["hookSpecificOutput"]["permissionDecisionReason"],
        )
        commands = (
            "git -C . status --short",
            "git -c core.pager=cat status --short",
            "git --config-env=core.pager=PAGER status --short",
            "git --git-dir=.git status --short",
            "git --work-tree=. status --short",
            "git --namespace=other status --short",
            "git --no-pager --no-pager status --short",
            "git --no-pager -C . status --short",
            "git diff --no-index ../outside-a ../outside-b",
            "git grep --no-index needle -- ../outside",
            "git blame --contents=../outside.txt -- apps/web/src/app.ts",
            "git ls-remote ../outside-repository",
            "git ls-remote https://example.invalid/repository.git",
        )
        for command in commands:
            with self.subTest(command=command):
                denied = handle_hook(
                    self.payload(
                        "release-manager",
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "GIT_OPERATION_NOT_APPROVED",
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_git_shell_redirection_obeys_release_ownership_and_project_boundaries(self):
        self.activate_through("release-manager")
        cases = (
            (
                "frontend-engineer",
                "git show HEAD > .agent-workforce/workforce.sqlite3",
                "deny",
                "GIT_WRITE_FORBIDDEN",
            ),
            (
                "release-manager",
                "git show HEAD > .agent-workforce/workforce.sqlite3",
                "deny",
                "SYSTEM_MANAGED_PATH",
            ),
            (
                "release-manager",
                "git diff HEAD > apps/api/cross-role.patch",
                "deny",
                "OWNERSHIP_VIOLATION",
            ),
            (
                "release-manager",
                "git status >> C:/Temp/out.txt",
                "deny",
                "UNRESOLVED_GIT_OUTPUT_PATH",
            ),
        )
        for alias, command, decision, reason in cases:
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        alias,
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], decision
                )
                self.assertIn(
                    reason, result["hookSpecificOutput"]["permissionDecisionReason"]
                )

        broker_required = handle_hook(
            self.payload(
                "release-manager",
                tool_name="shell_command",
                tool_input={"command": "git show HEAD > release/output.patch"},
            )
        )
        self.assertIn(
            "GIT_BROKER_REQUIRED",
            broker_required["hookSpecificOutput"]["permissionDecisionReason"],
        )
        unsafe_outputs = (
            'git show HEAD > ".agent-workforce/workforce.sqlite3"',
            "git status > $TARGET",
            "git status > release/one.txt > release/two.txt",
            "git commit > release/log.txt",
            'cmd /c "git show HEAD > .agent-workforce/workforce.sqlite3"',
            'powershell -Command "git status > $TARGET"',
            "python -c \"import os; os.system('git show HEAD > .agent-workforce/workforce.sqlite3')\"",
            'cmd /c "git show --output=.agent-workforce/workforce.sqlite3 HEAD"',
        )
        for command in unsafe_outputs:
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        "release-manager",
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )

    def test_release_manager_cannot_run_irrecoverable_git_cleanup(self):
        self.activate_through("release-manager")
        commands = (
            "git clean -fdx",
            'cmd /c "git clean -fdx"',
            "python -c \"import subprocess; subprocess.run(['git','reset','--hard'])\"",
            "git reset --hard",
            "git checkout -- apps/web",
            "git checkout README.md",
            "git restore --source HEAD -- apps/web",
            "git restore apps/web",
            "git switch --discard-changes main",
            "git reflog expire --all",
            "git reflog delete HEAD@{1}",
            "git reflog drop refs/heads/main",
            "git prune",
            "git gc --prune=now",
            "git -C . reset --hard",
            "git -C . clean -fdx",
            "git -c alias.destroy=clean destroy -fdx",
            "GIT_DIR=.git git reset --hard",
            "git archive --output=.agent-workforce/workforce.sqlite3 HEAD",
            "git bundle create .agent-workforce/workforce.sqlite3 HEAD",
            "git format-patch -o .agent-workforce HEAD~1",
            "git add -f .agent-workforce",
            "git archive --output=.git/config HEAD",
            "git bundle create .git/HEAD HEAD",
            "git format-patch -o .git HEAD~1",
            "git update-ref -d refs/heads/main",
            "git branch -D main",
            "git tag -d important-backup",
            "git apply --index release/untrusted.patch",
            "git push --force origin main",
            "git push origin :refs/heads/main",
            "git push origin +main:main",
            "git stash clear",
            "git stash drop",
            "git worktree remove --force ../other",
            "git symbolic-ref --delete HEAD",
            "git rm -rf apps",
            "git read-tree --reset -u HEAD~1",
            "git checkout-index -a -f",
            "git branch feature/unreviewed",
            "git tag lightweight",
        )
        for command in commands:
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        "release-manager",
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertRegex(
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                    r"(?:GIT_OPERATION_NOT_APPROVED|UNSAFE_GIT_WRAPPER)",
                )

    def test_release_manager_direct_git_allowlist_is_replaced_by_the_broker(self):
        self.activate_through("release-manager")
        allowed = (
            "git config --local user.name release-manager",
            "git config --local user.email release@example.invalid",
            "git add -- apps/web/src/app.ts",
            "git restore --staged -- apps/web/src/app.ts",
            "git switch -c feature/reviewed",
            "git switch feature/reviewed",
            "git merge --ff-only feature/reviewed",
            "git revert --no-edit " + "a" * 40,
            'git tag -a v0.5.0 -m "Release v0.5.0"',
        )
        for command in allowed:
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        "release-manager",
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertIn(
                    "GIT_BROKER_REQUIRED",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

        denied = (
            "git add .",
            "git add -A",
            "git add -f apps/web/src/app.ts",
            "git add -- .agent-workforce/workforce.sqlite3",
            "git add -- .git/config",
            "git add -- package.json",
            "git add -- ../outside.txt",
            "git add -- $TARGET",
            "git commit -am bypass",
            "git commit --amend -m rewrite",
            "git switch --discard-changes main",
            "git merge feature/reviewed",
            "git restore apps/web/src/app.ts",
            "git tag v0.5.0",
        )
        for command in denied:
            with self.subTest(command=command):
                result = handle_hook(
                    self.payload(
                        "release-manager",
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "GIT_OPERATION_NOT_APPROVED",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_release_manager_commit_rejects_empty_or_unowned_staged_content(self):
        self.activate_through("release-manager")
        empty = handle_hook(
            self.payload(
                "release-manager",
                tool_name="shell_command",
                tool_input={"command": "git commit -m empty"},
            )
        )
        self.assertIn(
            "GIT_OPERATION_NOT_APPROVED",
            empty["hookSpecificOutput"]["permissionDecisionReason"],
        )

        (self.project / "package.json").write_text("{}\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "--", "package.json"], cwd=self.project, check=True
        )
        unowned = handle_hook(
            self.payload(
                "release-manager",
                tool_name="shell_command",
                tool_input={"command": "git commit -m unowned"},
            )
        )
        self.assertIn(
            "GIT_OPERATION_NOT_APPROVED",
            unowned["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertIn(
            "not assigned by ownership policy",
            unowned["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_staged_rename_probe_validates_both_ownership_paths(self):
        self.activate_through("release-manager")
        source = self.project / "apps" / "web" / "src" / "rename-source.ts"
        target = self.project / "apps" / "api" / "src" / "rename-target.ts"
        source.parent.mkdir(parents=True, exist_ok=True)
        target.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("rename me\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "--", "apps/web/src/rename-source.ts"],
            cwd=self.project,
            check=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "add rename source"],
            cwd=self.project,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            [
                "git",
                "mv",
                "apps/web/src/rename-source.ts",
                "apps/api/src/rename-target.ts",
            ],
            cwd=self.project,
            check=True,
        )
        policy = hooks_module._organization_write_policy(self.workforce)
        self.assertIsNotNone(policy)
        observed: list[str] = []
        original = hooks_module._release_git_path_reason

        def record_path(raw_path, *, project_root, policy):
            observed.append(raw_path)
            return original(raw_path, project_root=project_root, policy=policy)

        hooks_module._release_git_path_reason = record_path
        try:
            reason = hooks_module._staged_paths_reason(
                project_root=self.project, policy=policy
            )
        finally:
            hooks_module._release_git_path_reason = original

        self.assertIsNone(reason)
        self.assertEqual(
            set(observed),
            {
                "apps/web/src/rename-source.ts",
                "apps/api/src/rename-target.ts",
            },
        )

    def test_release_manager_branch_changing_operations_require_a_clean_worktree(self):
        self.activate_through("release-manager")
        (self.project / "untracked-release-work.txt").write_text(
            "preserve me\n", encoding="utf-8"
        )
        commands = (
            "git switch main",
            "git merge --ff-only main",
            "git revert --no-edit " + "a" * 40,
        )
        for command in commands:
            with self.subTest(command=command):
                denied = handle_hook(
                    self.payload(
                        "release-manager",
                        tool_name="shell_command",
                        tool_input={"command": command},
                    )
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "GIT_OPERATION_NOT_APPROVED",
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                )
                self.assertIn(
                    "clean worktree",
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_code_writer_lease_blocks_release_until_terminal_and_new_checkpoint(self):
        self.activate_through("backend-engineer")
        self.activate_through("release-manager")
        self.activate_through("frontend-engineer")

        self.assertEqual(
            handle_hook(
                self.payload(
                    "frontend-engineer",
                    tool_name="apply_patch",
                    tool_input=self.patch("apps/web/src/lease.ts"),
                )
            ),
            {},
        )
        release_while_active = handle_hook(
            self.payload(
                "release-manager",
                tool_name="shell_command",
                tool_input={"command": "git add -- apps/web/src/lease.ts"},
            )
        )
        other_while_active = handle_hook(
            self.payload(
                "backend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/api/src/lease.ts"),
            )
        )
        self.assertIn(
            "CODE_GIT_WORKTREE_RESERVED",
            release_while_active["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertIn(
            "CODE_GIT_WORKTREE_RESERVED",
            other_while_active["hookSpecificOutput"]["permissionDecisionReason"],
        )

        self.finish_code_task("frontend-engineer")
        terminal_same_head = handle_hook(
            self.payload(
                "backend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/api/src/same-head.ts"),
            )
        )
        self.assertIn(
            "CODE_GIT_CHECKPOINT_REQUIRED",
            terminal_same_head["hookSpecificOutput"]["permissionDecisionReason"],
        )

        (self.project / "apps" / "web" / "src").mkdir(parents=True, exist_ok=True)
        (self.project / "apps" / "web" / "src" / "lease.ts").write_text(
            "leased\n", encoding="utf-8"
        )
        add_requires_broker = handle_hook(
            self.payload(
                "release-manager",
                tool_name="shell_command",
                tool_input={"command": "git add -- apps/web/src/lease.ts"},
            )
        )
        self.assertIn(
            "GIT_BROKER_REQUIRED",
            add_requires_broker["hookSpecificOutput"]["permissionDecisionReason"],
        )
        subprocess.run(
            ["git", "add", "--", "apps/web/src/lease.ts"],
            cwd=self.project,
            check=True,
        )
        commit_requires_broker = handle_hook(
            self.payload(
                "release-manager",
                tool_name="shell_command",
                tool_input={"command": "git commit -m checkpoint"},
            )
        )
        self.assertIn(
            "GIT_BROKER_REQUIRED",
            commit_requires_broker["hookSpecificOutput"]["permissionDecisionReason"],
        )
        subprocess.run(
            ["git", "commit", "-m", "checkpoint frontend task"],
            cwd=self.project,
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            handle_hook(
                self.payload(
                    "backend-engineer",
                    tool_name="apply_patch",
                    tool_input=self.patch("apps/api/src/after-checkpoint.ts"),
                )
            ),
            {},
        )
        released = self.audit_rows("ORGANIZATION_CODE_GIT_LEASE_RELEASED")
        self.assertEqual(len(released), 1)

    def test_code_write_requires_exactly_one_current_in_progress_task(self):
        self.activate_through("frontend-engineer")
        self.finish_code_task("frontend-engineer")
        no_task = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/no-task.ts"),
            )
        )
        self.assertIn(
            "CODE_TASK_REQUIRED",
            no_task["hookSpecificOutput"]["permissionDecisionReason"],
        )

        self.code_tasks["frontend-engineer"] = self.workforce.create_task(
            session_id=self.sessions["frontend-engineer"],
            objective="First conflicting implementation task",
            acceptance_criteria=["One task owns the code lease"],
            status="IN_PROGRESS",
            command_id="first-conflicting-code-task",
        )
        self.workforce.create_task(
            session_id=self.sessions["frontend-engineer"],
            objective="Second conflicting implementation task",
            acceptance_criteria=["This must prevent ambiguous lease selection"],
            status="IN_PROGRESS",
            command_id="second-conflicting-code-task",
        )
        ambiguous = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/two-tasks.ts"),
            )
        )
        self.assertIn(
            "CODE_TASK_REQUIRED",
            ambiguous["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_successor_reclaims_the_same_in_progress_task_lease_and_old_employee_is_stale(self):
        self.activate_through("frontend-engineer")
        self.assertEqual(
            handle_hook(
                self.payload(
                    "frontend-engineer",
                    tool_name="apply_patch",
                    tool_input=self.patch("apps/web/src/before-rotation.ts"),
                )
            ),
            {},
        )
        (self.project / "apps" / "web" / "src").mkdir(parents=True, exist_ok=True)
        (self.project / "apps" / "web" / "src" / "before-rotation.ts").write_text(
            "unfinished\n", encoding="utf-8"
        )
        old_session = self.sessions["frontend-engineer"]
        task_id = str(self.code_tasks["frontend-engineer"]["task_id"])
        role = self.workforce.database.connection.execute(
            "SELECT * FROM roles WHERE alias = 'frontend-engineer'"
        ).fetchone()
        old_employee = role["active_employee_id"]
        successor_employee = hooks_module.new_id("employee")
        successor_session = "thread-frontend-engineer-successor"
        now = hooks_module.utc_now()
        with self.workforce.database.immediate() as connection:
            connection.execute(
                "UPDATE employee_sessions SET status = 'CLOSED', updated_at = ? WHERE session_id = ?",
                (now, old_session),
            )
            connection.execute(
                "UPDATE employees SET status = 'RETIRED', retired_at = ?, updated_at = ? WHERE employee_id = ?",
                (now, now, old_employee),
            )
            connection.execute(
                """
                INSERT INTO employees(
                    employee_id, role_id, generation_no, attempt_no, kind, status,
                    routing_epoch, compaction_count, started_at, created_at, updated_at
                ) VALUES (?, ?, 2, 1, 'ROOT', 'ACTIVE', 2, 0, ?, ?, ?)
                """,
                (successor_employee, role["role_id"], now, now, now),
            )
            connection.execute(
                """
                INSERT INTO employee_sessions(
                    session_id, employee_id, endpoint_kind, status, created_at, updated_at
                ) VALUES (?, ?, 'ROOT', 'ACTIVE', ?, ?)
                """,
                (successor_session, successor_employee, now, now),
            )
            connection.execute(
                """
                UPDATE roles SET active_employee_id = ?, routing_epoch = 2, updated_at = ?
                WHERE role_id = ?
                """,
                (successor_employee, now, role["role_id"]),
            )
            connection.execute(
                "UPDATE tasks SET current_employee_id = ?, updated_at = ? WHERE task_id = ?",
                (successor_employee, now, task_id),
            )
        self.sessions["frontend-engineer"] = successor_session

        stale = handle_hook(
            {
                "session_id": old_session,
                "cwd": str(self.project),
                "hook_event_name": "PreToolUse",
                "tool_name": "apply_patch",
                "tool_use_id": "tool-old-employee-after-rotation",
                "tool_input": self.patch("apps/web/src/stale.ts"),
            }
        )
        resumed = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input=self.patch("apps/web/src/after-rotation.ts"),
            )
        )

        self.assertIn(
            "STALE_EMPLOYEE", stale["hookSpecificOutput"]["permissionDecisionReason"]
        )
        self.assertEqual(resumed, {})
        reassigned = self.audit_rows("ORGANIZATION_CODE_GIT_LEASE_REASSIGNED")
        self.assertEqual(len(reassigned), 1)
        self.assertEqual(reassigned[0]["task_id"], task_id)
        self.assertEqual(reassigned[0]["employee_id"], successor_employee)

    def test_v3_registered_temporary_employee_is_read_only(self):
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
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "TEMPORARY_EMPLOYEE_READ_ONLY",
            result["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertEqual(len(self.audit_rows("ORGANIZATION_WRITE_DENIED")), 1)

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
        denied_exec = handle_hook(
            {
                "session_id": "thread-controller",
                "cwd": str(self.project),
                "hook_event_name": "PreToolUse",
                "tool_name": "exec",
                "tool_use_id": "tool-controller-dynamic-exec",
                "tool_input": {
                    "code": (
                        "const registry = globalThis['to' + 'ols']; "
                        "await registry['shell_' + 'command']({command:'git reset --hard HEAD'});"
                    )
                },
            }
        )

        self.assertEqual(read_only, {})
        self.assertEqual(denied_patch["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(denied_script["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(denied_exec["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn("ACTIVE permanent role", denied_patch["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("ACTIVE permanent role", denied_exec["hookSpecificOutput"]["permissionDecisionReason"])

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

    def test_provisioning_candidate_may_claim_with_literal_powershell_here_string(self):
        slot = self.workforce.organization_status()["slots"][0]
        session_id = "thread-powershell-here-string-candidate"
        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=slot["slot_id"],
            command_id="ticket-powershell-here-string-candidate",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id=session_id,
        )
        claim_body = json.dumps(
            {
                "command_id": "claim-powershell-here-string-candidate",
                "claim_token": ticket["claim_token"],
                "session_capability": ticket["session_capability"],
                "acceptance": ticket["acceptance"],
            },
            separators=(",", ":"),
        )
        claim_tail = self.workforce_command(f"role claim-template {slot['slot_id']}")
        command_without_call_operator = (
            "@'\n"
            f"{claim_body}\n"
            "'@ | "
            + claim_tail
        )
        command = "@'\n" f"{claim_body}\n" "'@ | & " + claim_tail
        base = {
            "session_id": session_id,
            "cwd": str(self.project),
            "hook_event_name": "PreToolUse",
            "tool_name": "PowerShell",
        }

        allowed = handle_hook(
            {
                **base,
                "tool_use_id": "tool-powershell-here-string-template-claim",
                "tool_input": {"command": command},
            }
        )
        encoded_command = json.dumps(command)
        outer_code = (
            "const result = await tools.shell_command({command: "
            + encoded_command
            + ", workdir: "
            + json.dumps(str(self.project))
            + ", timeout_ms: 30000}); text(result);"
        )
        allowed_outer = handle_hook(
            {
                **base,
                "tool_name": "exec",
                "tool_use_id": "tool-exec-powershell-here-string-template-claim",
                "tool_input": {"code": outer_code},
            }
        )
        allowed_outer_exec = handle_hook(
            {
                **base,
                "tool_name": "exec",
                "tool_use_id": "tool-exec-command-here-string-template-claim",
                "tool_input": {
                    "code": (
                        "const result = await tools.exec_command({cmd: "
                        + encoded_command
                        + "}); text(result.output);"
                    )
                },
            }
        )

        self.assertEqual(allowed, {})
        self.assertEqual(allowed_outer, {})
        self.assertEqual(allowed_outer_exec, {})
        denied_commands = (
            ("missing-call-operator", command_without_call_operator),
            (
                "multiline-body",
                "@'\n"
                + json.dumps(json.loads(claim_body), indent=2)
                + "\n'@ | & "
                + claim_tail,
            ),
            (
                "expandable-body",
                '@"\n' + claim_body + '\n"@ | & ' + claim_tail,
            ),
            ("extra-command", command + "; git status --short"),
            ("second-pipe", "@'\n{}\n'@ | Write-Output '{}' | & " + claim_tail),
        )
        for label, denied_command in denied_commands:
            with self.subTest(label=label):
                denied = handle_hook(
                    {
                        **base,
                        "tool_use_id": f"tool-powershell-here-string-{label}",
                        "tool_input": {"command": denied_command},
                    }
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "STALE_EMPLOYEE",
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                )
        denied_outer_sources = (
            (
                "spread",
                "const result = await tools.shell_command({command: "
                + encoded_command
                + ", ...options}); text(result);",
            ),
            (
                "dynamic-workdir",
                "const result = await tools.shell_command({command: "
                + encoded_command
                + ", workdir: resolveWorkdir(), timeout_ms: 30000}); text(result);",
            ),
            (
                "dynamic-timeout",
                "const result = await tools.shell_command({command: "
                + encoded_command
                + ", workdir: "
                + json.dumps(str(self.project))
                + ", timeout_ms: timeout}); text(result);",
            ),
            (
                "extra-property",
                "const result = await tools.shell_command({command: "
                + encoded_command
                + ', login: true}); text(result);',
            ),
            ("extra-call", outer_code + " notify(result);"),
            (
                "second-tool-call",
                outer_code + " await tools.shell_command({command: 'git status'});",
            ),
            (
                "dynamic-command",
                "const result = await tools.shell_command({command: "
                + encoded_command
                + " + suffix}); text(result);",
            ),
        )
        for label, denied_source in denied_outer_sources:
            with self.subTest(outer=label):
                denied = handle_hook(
                    {
                        **base,
                        "tool_name": "exec",
                        "tool_use_id": f"tool-exec-here-string-{label}",
                        "tool_input": {"code": denied_source},
                    }
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "STALE_EMPLOYEE",
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_provisioning_candidate_may_claim_with_static_backtick_wrapper_and_trusted_runtime(
        self,
    ):
        slot = self.workforce.organization_status()["slots"][0]
        session_id = "thread-static-backtick-candidate"
        ticket = self.workforce.organization_onboarding_ticket(
            slot_id=slot["slot_id"],
            command_id="ticket-static-backtick-candidate",
            issuer_session_id="thread-controller",
            issuer_session_capability=self.controller_capability,
            target_session_id=session_id,
        )
        claim_body = json.dumps(
            {
                "command_id": "claim-static-backtick-candidate",
                "claim_token": ticket["claim_token"],
                "session_capability": ticket["session_capability"],
                "acceptance": ticket["acceptance"],
            },
            separators=(",", ":"),
        )
        executable = Path(sys.executable).resolve().as_posix()
        script = (
            (Path(__file__).resolve().parents[1] / "scripts" / "workforce.py")
            .resolve()
            .as_posix()
        )
        project_root = self.project.resolve().as_posix()
        command_without_call_operator = (
            "@'\n"
            f"{claim_body}\n"
            "'@ | "
            f'"{executable}" "{script}" --project-root "{project_root}" '
            f"role claim-template \"{slot['slot_id']}\""
        )
        command = command_without_call_operator.replace("'@ | ", "'@ | & ", 1)
        template_body = command.replace("\\", "\\\\")
        template_executable = executable.replace("\\", "\\\\")
        source = (
            "const result = await tools.shell_command({\n"
            f"  command: `{template_body}`,\n"
            f"  workdir: {json.dumps(str(self.project))},\n"
            "  timeout_ms: 10000\n"
            "});\n"
            "text(result);\n"
        )
        base = {
            "session_id": session_id,
            "cwd": str(self.project),
            "hook_event_name": "PreToolUse",
            "tool_name": "exec",
        }

        allowed = handle_hook(
            {
                **base,
                "tool_use_id": "tool-static-backtick-template-claim",
                "tool_input": {"code": source},
            }
        )

        self.assertEqual(allowed, {})

        denied_sources = (
            (
                "interpolation",
                source.replace("command: `", "command: `${suffix}", 1),
            ),
            (
                "string-raw",
                source.replace("command: `", "command: String.raw`", 1),
            ),
            (
                "unsupported-escape",
                source.replace("command: `", "command: `\\q", 1),
            ),
            (
                "bare-python",
                source.replace(f'\"{template_executable}\"', "python", 1),
            ),
            (
                "missing-call-operator",
                source.replace("'@ | & ", "'@ | ", 1),
            ),
            (
                "backtick-workdir",
                source.replace(
                    json.dumps(str(self.project)), f"`{self.project}`", 1
                ),
            ),
            (
                "extra-property",
                source.replace(
                    "  timeout_ms: 10000",
                    "  timeout_ms: 10000,\n  login: true",
                    1,
                ),
            ),
            ("extra-call", source + "notify(result);"),
        )
        for label, denied_source in denied_sources:
            with self.subTest(label=label):
                self.assertNotEqual(denied_source, source)
                denied = handle_hook(
                    {
                        **base,
                        "tool_use_id": f"tool-static-backtick-{label}",
                        "tool_input": {"code": denied_source},
                    }
                )
                self.assertEqual(
                    denied["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "STALE_EMPLOYEE",
                    denied["hookSpecificOutput"]["permissionDecisionReason"],
                )

        denied_dynamic_read = handle_hook(
            {
                **base,
                "tool_use_id": "tool-dynamic-node-read",
                "tool_input": {
                    "code": (
                        "const result = await tools.mcp__node_repl__js({"
                        "code: `var fs = await import(\"node:fs/promises\"); "
                        "var paths = [\"D:/creator-studio/AGENTS.md\"]; "
                        "await Promise.all(paths.map(p => fs.readFile(p, \"utf8\")));`"
                        "}); text(result);"
                    )
                },
            }
        )
        self.assertEqual(
            denied_dynamic_read["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertIn(
            "STALE_EMPLOYEE",
            denied_dynamic_read["hookSpecificOutput"]["permissionDecisionReason"],
        )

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

    def test_exec_static_git_read_requires_broker_but_rg_remains_allowed(self):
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
                result = handle_hook(payload)
                if index == 0:
                    self.assertIn(
                        "GIT_BROKER_REQUIRED",
                        result["hookSpecificOutput"]["permissionDecisionReason"],
                    )
                else:
                    self.assertEqual(result, {})

    def test_exec_dynamic_nested_graphify_command_fails_closed(self):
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

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "UNRESOLVED_NESTED_TOOL_CALL",
            result["hookSpecificOutput"]["permissionDecisionReason"],
        )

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

    def test_exec_dynamic_nested_apply_patch_fails_closed(self):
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

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "UNRESOLVED_NESTED_TOOL_CALL",
            result["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_exec_dynamic_nested_shell_command_fails_closed(self):
        self.activate_through("frontend-engineer")
        source = (
            "const verb = 'git'; "
            "const request = {command: verb + ' reset --hard HEAD'}; "
            "const result = await tools.shell_command(request); text(result);"
        )

        result = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="exec",
                tool_input={"code": source},
            )
        )

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "UNRESOLVED_NESTED_TOOL_CALL",
            result["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_exec_aliased_or_computed_nested_tools_fail_closed(self):
        self.activate_through("frontend-engineer")
        sources = (
            (
                "const run = tools.shell_command; "
                "await run({command:'git reset --hard HEAD'});"
            ),
            (
                "const name = 'shell_command'; "
                "await tools[name]({command:'git reset --hard HEAD'});"
            ),
            "await tools['shell_command']({command:'git reset --hard HEAD'});",
            (
                "const {shell_command} = tools; "
                "await shell_command({command:'git reset --hard HEAD'});"
            ),
            (
                "const registry = globalThis['to' + 'ols']; "
                "await registry.shell_command({command:'git reset --hard HEAD'});"
            ),
            (
                "const marker = 'unconsumed'; "
                "await tools.shell_command({command:'rg marker apps/web'});"
            ),
            (
                "await tools.shell_command({command:'rg marker apps/web', "
                "workdir:'D:/outside'});"
            ),
        )

        for index, source in enumerate(sources):
            with self.subTest(source=source):
                payload = self.payload(
                    "frontend-engineer",
                    tool_name="exec",
                    tool_input={"code": source},
                )
                payload["tool_use_id"] = f"dynamic-tool-alias-{index}"
                result = handle_hook(payload)

                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "UNRESOLVED_NESTED_TOOL_CALL",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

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

    def test_official_apply_patch_command_field_obeys_cross_role_ownership(self):
        self.activate_through("frontend-engineer")
        result = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="apply_patch",
                tool_input={
                    "command": (
                        "*** Begin Patch\n"
                        "*** Add File: apps/api/routes.ts\n"
                        "+export const route = true;\n"
                        "*** End Patch"
                    )
                },
            )
        )

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "OWNERSHIP_VIOLATION",
            result["hookSpecificOutput"]["permissionDecisionReason"],
        )


    def test_ambiguous_code_write_records_an_inflight_fence(self):
        self.activate_through("frontend-engineer")
        result = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="shell_command",
                tool_input={
                    "command": "python tools/generate.py --output $DYNAMIC_TARGET"
                },
            )
        )

        self.assertEqual(result, {})
        rows = self.audit_rows("ORGANIZATION_CODE_WRITE_INFLIGHT_STARTED")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session_id"], self.sessions["frontend-engineer"])
        self.assertEqual(rows[0]["paths"], [])

    def test_posttool_with_invalid_tool_use_id_does_not_clear_active_write_fence(self):
        self.activate_through("frontend-engineer")
        invalid_tool_ids = (
            ("missing", None, False),
            ("non-string", 42, True),
            ("empty", "", True),
        )

        for label, invalid_tool_id, include_tool_id in invalid_tool_ids:
            with self.subTest(tool_use_id=label):
                pretool = self.payload(
                    "frontend-engineer",
                    tool_name="shell_command",
                    tool_input={
                        "command": f"python tools/generate.py --output $TARGET_{label.upper()}"
                    },
                )
                active_tool_id = f"tool-posttool-invalid-{label}"
                pretool["tool_use_id"] = active_tool_id
                self.assertEqual(handle_hook(pretool), {})

                posttool = {
                    "session_id": self.sessions["frontend-engineer"],
                    "cwd": str(self.project),
                    "hook_event_name": "PostToolUse",
                    "tool_name": "shell_command",
                }
                if include_tool_id:
                    posttool["tool_use_id"] = invalid_tool_id
                self.assertEqual(handle_hook(posttool), {"continue": True})

                row = self.workforce.database.connection.execute(
                    "SELECT value_json FROM project_settings "
                    "WHERE key = 'code_write_inflight_v1'"
                ).fetchone()
                self.assertIsNotNone(row)
                active = json.loads(row["value_json"])["active"]
                self.assertIn(active_tool_id, active)

    def test_cleared_tool_id_cannot_be_reused_for_a_second_code_write(self):
        self.activate_through("frontend-engineer")
        payload = self.payload(
            "frontend-engineer",
            tool_name="shell_command",
            tool_input={"command": "python tools/generate.py --output $DYNAMIC_TARGET"},
        )
        payload["tool_use_id"] = "tool-reused-after-clear"

        self.assertEqual(handle_hook(payload), {})
        self.assertEqual(
            handle_hook(
                {
                    "session_id": self.sessions["frontend-engineer"],
                    "cwd": str(self.project),
                    "hook_event_name": "PostToolUse",
                    "tool_name": "shell_command",
                    "tool_use_id": payload["tool_use_id"],
                }
            ),
            {"continue": True},
        )
        reused = handle_hook(payload)

        self.assertEqual(
            reused["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertIn(
            "CODE_WRITE_INFLIGHT_UNAVAILABLE",
            reused["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_active_tool_id_cannot_be_reused_for_different_code_write_bytes(self):
        self.activate_through("frontend-engineer")
        first = self.payload(
            "frontend-engineer",
            tool_name="shell_command",
            tool_input={"command": "python tools/generate.py --output $FIRST_TARGET"},
        )
        first["tool_use_id"] = "tool-active-reuse"
        second = {
            **first,
            "tool_input": {
                "command": "python tools/generate.py --output $SECOND_TARGET"
            },
        }

        self.assertEqual(handle_hook(first), {})
        reused = handle_hook(second)

        self.assertEqual(reused["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "CODE_WRITE_INFLIGHT_UNAVAILABLE",
            reused["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_active_git_broker_reservation_blocks_new_code_write_authorization(self):
        self.activate_through("frontend-engineer")
        with self.workforce.database.immediate() as connection:
            connection.execute(
                """
                INSERT INTO project_settings(key, value_json, updated_at)
                VALUES ('git_broker_active_v1', ?, ?)
                """,
                (
                    json.dumps(
                        {
                            "version": 1,
                            "request_hash": "a" * 64,
                            "operation": "ADD_PATHS",
                        },
                        separators=(",", ":"),
                    ),
                    "2026-01-01T00:00:00Z",
                ),
            )

        result = handle_hook(
            self.payload(
                "frontend-engineer",
                tool_name="shell_command",
                tool_input={
                    "command": "python tools/generate.py --output $DYNAMIC_TARGET"
                },
            )
        )

        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "CODE_WRITE_INFLIGHT_UNAVAILABLE",
            result["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_code_role_may_list_its_task_through_the_managed_wrapper_without_a_git_baseline(self):
        alias = "site-reliability-engineer"
        capability = "session_test_sre_task_list"
        self.activate_through(alias)
        with self.workforce.database.immediate() as connection:
            connection.execute(
                "UPDATE employee_sessions SET session_capability_hash = ? WHERE session_id = ?",
                (content_hash(capability), self.sessions[alias]),
            )
        subprocess.run(
            ["git", "checkout", "--detach"],
            cwd=self.project,
            check=True,
            capture_output=True,
            text=True,
        )
        role_id = self.workforce.role_status(alias)["role_id"]
        executable = Path(sys.executable).resolve().as_posix()
        script = (Path(__file__).resolve().parents[1] / "scripts" / "workforce.py").as_posix()
        invocation = (
            f"& '{executable}' '{script}' --project-root '{self.project.as_posix()}' "
            f"task list --role {role_id} --status IN_PROGRESS --limit 1000"
        )
        command = (
            "$env:AGENT_WORKFORCE_SESSION_CAPABILITY = "
            f"'{capability}'; try {{\n{invocation}\n}} finally {{ "
            "Remove-Item Env:\\AGENT_WORKFORCE_SESSION_CAPABILITY "
            "-ErrorAction SilentlyContinue }"
        )
        paged_invocation = (
            invocation + f" --after {self.code_tasks[alias]['task_id']}"
        )
        paged_command = command.replace(invocation, paged_invocation)

        direct = handle_hook(
            self.payload(
                alias,
                tool_name="shell_command",
                tool_input={"command": command},
            )
        )
        outer = handle_hook(
            self.payload(
                alias,
                tool_name="functions.exec",
                tool_input={
                    "code": (
                        "const result = await tools.shell_command({command:"
                        + json.dumps(paged_command)
                        + "}); text(result);"
                    )
                },
            )
        )

        self.assertEqual(direct, {})
        self.assertEqual(outer, {})

    def test_posttool_hook_dispatches_for_apply_patch_and_other_write_tools(self):
        hooks = json.loads(
            (Path(__file__).resolve().parents[1] / "hooks" / "hooks.json").read_text(
                encoding="utf-8"
            )
        )

        self.assertEqual(hooks["hooks"]["PostToolUse"][0]["matcher"], "*")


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

    def set_test_session_capability(self, capability: str = "session_test") -> None:
        with self.workforce.database.immediate() as connection:
            connection.execute(
                "UPDATE employee_sessions SET session_capability_hash = ? WHERE session_id = ?",
                (content_hash(capability), self.session_id),
            )

    def managed_wake_command(
        self,
        action: str,
        *,
        body: dict[str, object] | None = None,
        capability: str = "session_test",
        executable: Path | None = None,
        script: Path | None = None,
        project_root: Path | None = None,
    ) -> str:
        executable = executable or Path(sys.executable).resolve()
        script = script or Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        project_root = project_root or self.project.resolve()
        invocation = (
            f"& '{executable.as_posix()}' '{script.as_posix()}' --project-root "
            f"'{project_root.as_posix()}' {action}"
        )
        if body is not None:
            serialized = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
            invocation = f"@'\n{serialized}\n'@ | {invocation}"
        return (
            "$env:AGENT_WORKFORCE_SESSION_CAPABILITY = "
            f"'{capability}'; try {{\n{invocation}\n}} finally {{ "
            "Remove-Item Env:\\AGENT_WORKFORCE_SESSION_CAPABILITY "
            "-ErrorAction SilentlyContinue }"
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

    def test_draft_allows_exact_powershell_call_operator_for_workforce_health_commands(self):
        executable = Path(sys.executable).resolve().as_posix()
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        root = self.project.resolve().as_posix()

        for action in ("doctor", "reconcile"):
            command = (
                f'& "{executable}" "{script}" '
                f'--project-root "{root}" {action}'
            )
            with self.subTest(action=action, wrapper="direct"):
                self.assertEqual(
                    handle_hook(
                        self.payload(
                            tool_name="shell_command",
                            tool_input={"command": command},
                            suffix=f"health-{action}-direct",
                        )
                    ),
                    {},
                )
            with self.subTest(action=action, wrapper="functions.exec"):
                source = (
                    "const result = await tools.exec_command({cmd:"
                    + json.dumps(command)
                    + "}); text(result);"
                )
                self.assertEqual(
                    handle_hook(
                        self.payload(
                            tool_name="functions.exec",
                            tool_input={"code": source},
                            suffix=f"health-{action}-exec",
                        )
                    ),
                    {},
                )

    def test_trusted_pretool_rotates_and_injects_a_capability_for_a_bare_workforce_mutation(self):
        previous_capability = "session_previous_context"
        self.set_test_session_capability(previous_capability)
        message_id = "msg_" + "a" * 32
        executable = Path(sys.executable).resolve().as_posix()
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        root = self.project.resolve().as_posix()
        command = (
            f'& "{executable}" "{script}" --project-root "{root}" '
            f"message receive --message-id {message_id}"
        )
        payload = self.payload(
            tool_name="Bash",
            tool_input={"command": command},
            suffix="host-capability-injection",
        )
        payload["turn_id"] = "turn-host-capability-injection"

        result = handle_hook(payload)

        output = result["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PreToolUse")
        self.assertEqual(output["permissionDecision"], "allow")
        rewritten = output["updatedInput"]["command"]
        self.assertIn(command, rewritten)
        self.assertIn("AGENT_WORKFORCE_SESSION_CAPABILITY", rewritten)
        self.assertIn(
            "Remove-Item Env:\\AGENT_WORKFORCE_SESSION_CAPABILITY -ErrorAction SilentlyContinue",
            rewritten,
        )
        match = re.search(
            r"AGENT_WORKFORCE_SESSION_CAPABILITY\s*=\s*'(session_[0-9a-f]{32})'",
            rewritten,
        )
        self.assertIsNotNone(match)
        issued_capability = match.group(1)
        authenticated = self.workforce.authenticate_session(
            self.session_id, issued_capability
        )
        self.assertEqual(authenticated["role_id"], self.slot["role_id"])
        with self.assertRaises(WorkforceError) as replayed:
            self.workforce.authenticate_session(self.session_id, issued_capability)
        self.assertEqual(replayed.exception.code, "INVALID_SESSION_CAPABILITY")
        with self.assertRaises(WorkforceError) as raised:
            self.workforce.authenticate_session(self.session_id, previous_capability)
        self.assertEqual(raised.exception.code, "INVALID_SESSION_CAPABILITY")
        self.assertNotIn(
            issued_capability.encode("utf-8"),
            (self.project / ".agent-workforce" / "workforce.sqlite3").read_bytes(),
        )
        audits = self.audit_rows("SESSION_CAPABILITY_REAUTHORIZED")
        self.assertEqual(len(audits), 1)
        self.assertNotIn(issued_capability, json.dumps(audits[0], sort_keys=True))
        consumed = self.audit_rows("SESSION_CAPABILITY_CONSUMED")
        self.assertEqual(len(consumed), 1)
        self.assertNotIn(issued_capability, json.dumps(consumed[0], sort_keys=True))

    def test_bare_workforce_mutation_without_host_turn_identity_fails_closed(self):
        message_id = "msg_" + "a" * 32
        executable = Path(sys.executable).resolve().as_posix()
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        root = self.project.resolve().as_posix()
        command = (
            f'& "{executable}" "{script}" --project-root "{root}" '
            f"message receive --message-id {message_id}"
        )

        result = handle_hook(
            self.payload(
                tool_name="Bash",
                tool_input={"command": command},
                suffix="missing-host-turn-identity",
            )
        )

        self.assertEqual(
            result["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertIn(
            "SESSION_REAUTHORIZATION_CONTEXT_REQUIRED",
            result["hookSpecificOutput"]["permissionDecisionReason"],
        )

    def test_trusted_pretool_injects_capability_into_one_static_outer_exec_call(self):
        message_id = "msg_" + "b" * 32
        executable = Path(sys.executable).resolve().as_posix()
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        root = self.project.resolve().as_posix()
        command = (
            f'& "{executable}" "{script}" --project-root "{root}" '
            f"message receive --message-id {message_id}"
        )
        source = (
            "const result = await tools.exec_command({cmd:"
            + json.dumps(command)
            + "}); text(result);"
        )
        payload = self.payload(
            tool_name="functions.exec",
            tool_input={"code": source},
            suffix="outer-exec-capability-injection",
        )
        payload["turn_id"] = "turn-outer-exec-capability-injection"

        result = handle_hook(payload)

        output = result["hookSpecificOutput"]
        self.assertEqual(output["permissionDecision"], "allow")
        rewritten = output["updatedInput"]["code"]
        self.assertIn("tools.exec_command({cmd:", rewritten)
        self.assertIn("AGENT_WORKFORCE_SESSION_CAPABILITY", rewritten)
        self.assertIn(command, json.loads(re.search(r"\{cmd:(\".*\")\}", rewritten).group(1)))
        self.assertNotIn("updatedInput", source)

    def test_trusted_pretool_preserves_the_direct_tool_command_field(self):
        executable = Path(sys.executable).resolve().as_posix()
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        root = self.project.resolve().as_posix()
        command = (
            f'& "{executable}" "{script}" --project-root "{root}" '
            f"message receive --message-id msg_{'c' * 32}"
        )
        payload = self.payload(
            tool_name="exec_command",
            tool_input={"cmd": command, "yield_time_ms": 10000},
            suffix="preserve-direct-command-field",
        )
        payload["turn_id"] = "turn-preserve-direct-command-field"

        updated = handle_hook(payload)["hookSpecificOutput"]["updatedInput"]

        self.assertIn("cmd", updated)
        self.assertNotIn("command", updated)
        self.assertEqual(updated["yield_time_ms"], 10000)
        self.assertIn("AGENT_WORKFORCE_SESSION_CAPABILITY", updated["cmd"])

    @unittest.skipUnless(sys.platform == "win32", "PowerShell wrapper is Windows-specific")
    def test_injected_capability_executes_the_exact_cli_once_and_is_consumed(self):
        message = self.workforce.send_message(
            session_id=self.session_id,
            recipient=self.slot["role_id"],
            body="bounded test message",
            idempotency_key="hook-injected-cli-once",
        )
        executable = Path(sys.executable).resolve().as_posix()
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        root = self.project.resolve().as_posix()
        command = (
            f'& "{executable}" "{script}" --project-root "{root}" '
            f"message receive --message-id {message['message_id']}"
        )
        payload = self.payload(
            tool_name="Bash",
            tool_input={"command": command},
            suffix="execute-injected-capability",
        )
        payload["turn_id"] = "turn-execute-injected-capability"
        rewritten = handle_hook(payload)["hookSpecificOutput"]["updatedInput"][
            "command"
        ]
        issued_capability = re.search(
            r"AGENT_WORKFORCE_SESSION_CAPABILITY\s*=\s*'(session_[0-9a-f]{32})'",
            rewritten,
        ).group(1)
        environment = os.environ.copy()
        environment["CODEX_THREAD_ID"] = self.session_id

        completed = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                rewritten,
            ],
            cwd=self.project,
            env=environment,
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn(issued_capability, completed.stdout + completed.stderr)
        response = json.loads(completed.stdout)
        self.assertEqual(response["code"], "MESSAGES_RECEIVED")
        self.assertEqual(response["data"][0]["message_id"], message["message_id"])
        self.assertRegex(response["data"][0]["attempt_token"], r"^attempt_[0-9a-f]{32}$")
        self.assertEqual(
            self.workforce.message_status(message["message_id"])["delivery_status"],
            "DELIVERED",
        )
        with self.assertRaises(WorkforceError) as replayed:
            self.workforce.authenticate_session(self.session_id, issued_capability)
        self.assertEqual(replayed.exception.code, "INVALID_SESSION_CAPABILITY")

    def test_powershell_call_operator_does_not_expand_the_workforce_cli_boundary(self):
        executable = Path(sys.executable).resolve().as_posix()
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        root = self.project.resolve().as_posix()
        trusted = (
            f'& "{executable}" "{script}" '
            f'--project-root "{root}" reconcile'
        )
        cases = {
            "double-call-operator": "& " + trusted,
            "dynamic-executable": trusted.replace(
                f'& "{executable}"', "& $pythonExecutable", 1
            ),
            "wrong-executable": trusted.replace(
                f'& "{executable}"', '& "C:/attacker/python.exe"', 1
            ),
            "wrong-script": trusted.replace(
                f'"{script}"', '"C:/attacker/workforce.py"', 1
            ),
            "wrong-project-root": trusted.replace(
                f'"{root}"', '"C:/attacker/project"', 1
            ),
            "trailing-command": trusted + "; Set-Content owned.txt unsafe",
            "trailing-pipeline": trusted + " | Write-Output",
        }

        for name, command in cases.items():
            with self.subTest(name=name):
                result = handle_hook(
                    self.payload(
                        tool_name="shell_command",
                        tool_input={"command": command},
                        suffix=f"health-call-operator-denied-{name}",
                    )
                )
                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )

    def test_draft_allows_static_managed_wake_cli_for_bash_and_exec_wrappers(self):
        self.set_test_session_capability()
        message_id = "msg_" + "a" * 32
        task_id = "task_" + "b" * 32
        commands = (
            self.managed_wake_command(
                f"message receive --message-id {message_id}"
            ),
            self.managed_wake_command(
                f"task update {task_id}",
                body={"expected_version": 1, "checkpoint": "wake checkpoint"},
            ),
            self.managed_wake_command(
                "task create",
                body={
                    "objective": "Handle the durable work request",
                    "acceptance_criteria": ["Report the handled result"],
                },
            ),
            self.managed_wake_command(
                "message send backend-engineer",
                body={"body": "status", "idempotency_key": "wake-status"},
            ),
            self.managed_wake_command(
                f"message ack {message_id}",
                body={
                    "attempt_token": "attempt_test",
                    "handler": "wake-test",
                    "result": {"handled": True},
                },
            ),
            self.managed_wake_command(
                "git broker",
                body={
                    "command_id": "managed-git-status",
                    "operation": "STATUS",
                    "args": {},
                },
            ),
        )

        bash_results = [
            handle_hook(
                self.payload(
                    tool_name="Bash",
                    tool_input={"command": command},
                    suffix=f"managed-wake-bash-{index}",
                )
            )
            for index, command in enumerate(commands)
        ]
        wrapped = commands[1]
        exec_results = [
            handle_hook(
                self.payload(
                    tool_name="functions.exec",
                    tool_input={
                        "code": (
                            f"const result = await tools.{nested_tool}({{command:"
                            + json.dumps(wrapped)
                            + "}); text(result);"
                        )
                    },
                    suffix=f"managed-wake-{nested_tool}-wrapper",
                )
            )
            for nested_tool in ("shell_command", "exec_command")
        ]

        self.assertEqual(bash_results, [{}, {}, {}, {}, {}, {}])
        self.assertEqual(exec_results, [{}, {}])

    def test_draft_rejects_managed_wake_cli_near_misses(self):
        self.set_test_session_capability()
        message_id = "msg_" + "a" * 32
        trusted = self.managed_wake_command(
            f"message receive --message-id {message_id}"
        )
        python = Path(sys.executable).resolve().as_posix()
        script = (Path(__file__).resolve().parents[1] / "scripts" / "workforce.py").as_posix()
        root = self.project.resolve().as_posix()
        json_update = self.managed_wake_command(
            "task update " + "task_" + "b" * 32,
            body={"expected_version": 1, "checkpoint": "safe"},
        )
        cases = {
            "ordinary-project-write": "Set-Content -LiteralPath capabilities/requests/wake.md -Value unsafe",
            "bare-python": f"python '{script}' --project-root '{root}' message receive --message-id {message_id}",
            "dynamic-command": (
                "$env:AGENT_WORKFORCE_SESSION_CAPABILITY = 'session_test'; "
                f"try {{ $command = '{python}'; & $command '{script}' --project-root '{root}' "
                f"message receive --message-id {message_id} }} finally {{ Remove-Item "
                "Env:\\AGENT_WORKFORCE_SESSION_CAPABILITY -ErrorAction SilentlyContinue }"
            ),
            "extra-pipe": trusted.replace("\n} finally", " | Out-Null\n} finally"),
            "extra-command": trusted.replace("\n} finally", "; Write-Output unsafe\n} finally"),
            "wrong-python": self.managed_wake_command(
                f"message receive --message-id {message_id}",
                executable=Path("C:/attacker/python.exe"),
            ),
            "wrong-script": self.managed_wake_command(
                f"message receive --message-id {message_id}",
                script=Path("C:/attacker/workforce.py"),
            ),
            "wrong-root": self.managed_wake_command(
                f"message receive --message-id {message_id}",
                project_root=Path("C:/attacker/project"),
            ),
            "wrong-capability": self.managed_wake_command(
                f"message receive --message-id {message_id}",
                capability="session_wrong",
            ),
            "missing-cleanup": trusted.replace(
                "Remove-Item Env:\\AGENT_WORKFORCE_SESSION_CAPABILITY -ErrorAction SilentlyContinue",
                "Write-Output retained",
            ),
            "missing-json-pipe": json_update.split("try {\n", 1)[0]
            + "try {\n"
            + json_update.split("| & ", 1)[1],
            "task-create-without-stdin": self.managed_wake_command("task create"),
            "task-create-extra-argument": self.managed_wake_command(
                "task create unexpected",
                body={
                    "objective": "Handle the durable work request",
                    "acceptance_criteria": ["Report the handled result"],
                },
            ),
        }

        for name, command in cases.items():
            with self.subTest(name=name):
                result = handle_hook(
                    self.payload(
                        tool_name="Bash",
                        tool_input={"command": command},
                        suffix=f"managed-wake-denied-{name}",
                    )
                )
                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )

        wrapped_cases = {
            "workdir": (
                "const result = await tools.shell_command({command:"
                + json.dumps(trusted)
                + ", workdir:'D:/outside'}); text(result);"
            ),
            "timeout": (
                "const result = await tools.exec_command({command:"
                + json.dumps(trusted)
                + ", timeout_ms:1000}); text(result);"
            ),
        }
        for name, source in wrapped_cases.items():
            with self.subTest(outer_exec=name):
                result = handle_hook(
                    self.payload(
                        tool_name="functions.exec",
                        tool_input={"code": source},
                        suffix=f"managed-wake-wrapper-denied-{name}",
                    )
                )
                self.assertEqual(
                    result["hookSpecificOutput"]["permissionDecision"], "deny"
                )
                self.assertIn(
                    "UNRESOLVED_NESTED_TOOL_CALL",
                    result["hookSpecificOutput"]["permissionDecisionReason"],
                )

    def test_non_wake_capability_wrapper_is_strict_only_for_draft_orchestrator(self):
        self.set_test_session_capability()
        command = self.managed_wake_command(
            "organization ownership finalize",
            body={
                "command_id": "finalize-test",
                "request_id": "request-test",
                "adr_task_id": "task_" + "a" * 32,
                "ownership": [],
                "approval_message_ids": [],
            },
        )

        draft = handle_hook(
            self.payload(
                tool_name="Bash",
                tool_input={"command": command},
                suffix="draft-non-wake-capability-wrapper",
            )
        )
        self.finalize_ownership_for_test()
        final = handle_hook(
            self.payload(
                tool_name="Bash",
                tool_input={"command": command},
                suffix="final-non-wake-capability-wrapper",
            )
        )

        self.assertEqual(draft["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertIn(
            "MANAGED_WORKFORCE_COMMAND_INVALID",
            draft["hookSpecificOutput"]["permissionDecisionReason"],
        )
        self.assertEqual(final, {})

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
        cases = (
            (
                "await tools.shell_command({command:`graphify extract .`});",
                "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN",
            ),
            (
                "await tools.exec_command({cmd:String.raw`pip install x`});",
                "UNRESOLVED_NESTED_TOOL_CALL",
            ),
            (
                "await tools.shell_command({command:`pip install x`, "
                "timeout_ms:1000, workdir:'D:/project'});",
                "UNRESOLVED_NESTED_TOOL_CALL",
            ),
            (
                "const result = await tools.shell_command("
                "{command:String.raw`npx skills add owner/repo`}); text(result);",
                "UNRESOLVED_NESTED_TOOL_CALL",
            ),
        )

        for index, (source, expected_reason) in enumerate(cases):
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
                    expected_reason,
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

    def test_dynamic_shell_processes_stay_audited_but_unresolved_exec_tools_fail_closed(self):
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

        denied = 0
        for index, (tool_name, tool_input) in enumerate(payloads):
            with self.subTest(tool_name=tool_name, tool_input=tool_input):
                result = handle_hook(
                    self.payload(
                        tool_name=tool_name,
                        tool_input=tool_input,
                        suffix=f"dynamic-python-js-{index}",
                    )
                )
                if tool_name == "exec":
                    denied += 1
                    self.assertEqual(
                        result["hookSpecificOutput"]["permissionDecision"], "deny"
                    )
                    self.assertIn(
                        "UNRESOLVED_NESTED_TOOL_CALL",
                        result["hookSpecificOutput"]["permissionDecisionReason"],
                    )
                else:
                    self.assertEqual(result, {})

        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(denied, 3)
        self.assertEqual(len(audit), 2)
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

    def test_exec_static_read_is_not_substring_denied_but_dynamic_tool_call_fails_closed(self):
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
                if index == 0:
                    self.assertEqual(result, {})
                else:
                    self.assertEqual(
                        result["hookSpecificOutput"]["permissionDecision"], "deny"
                    )
                    self.assertIn(
                        "UNRESOLVED_NESTED_TOOL_CALL",
                        result["hookSpecificOutput"]["permissionDecisionReason"],
                    )

        audit = self.audit_rows("ORGANIZATION_AMBIGUOUS_WRITE_AUDITED")
        self.assertEqual(len(audit), 1)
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
