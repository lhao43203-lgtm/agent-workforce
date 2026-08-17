from __future__ import annotations

import io
import hashlib
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import agent_workforce.git_broker as git_broker
from agent_workforce.cli import main
from agent_workforce.hooks import handle_hook
from agent_workforce.service import Workforce


class ManagedGitBrokerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name) / "project"
        self.project.mkdir()
        workforce = Workforce(self.project)
        workforce.initialize(mode="fallback")
        bootstrap = workforce.organization_bootstrap(
            template_id="enterprise-web-saas-14",
            template_version=3,
            command_id="bootstrap-git-broker-tests",
            session_id="thread-controller",
        )
        controller_capability = bootstrap["session_capability"]
        self.sessions: dict[str, str] = {}
        self.capabilities: dict[str, str] = {}
        for slot in workforce.organization_status()["slots"]:
            alias = slot["alias"]
            session_id = f"thread-{alias}"
            ticket = workforce.organization_onboarding_ticket(
                slot_id=slot["slot_id"],
                command_id=f"ticket-{alias}",
                issuer_session_id="thread-controller",
                issuer_session_capability=controller_capability,
                target_session_id=session_id,
            )
            workforce.claim_template_role(
                slot_id=slot["slot_id"],
                session_id=session_id,
                claim_token=ticket["claim_token"],
                session_capability=ticket["session_capability"],
                acceptance=ticket["acceptance"],
                command_id=f"claim-{alias}",
            )
            self.sessions[alias] = session_id
            self.capabilities[alias] = ticket["session_capability"]
        self.assertEqual(workforce.organization_status()["status"], "ACTIVE")
        workforce.close()

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    def run_broker(
        self,
        alias: str,
        *,
        command_id: str,
        operation: str,
        args: dict[str, object],
        capability: str | None = None,
    ) -> tuple[int, dict[str, object]]:
        stdin = io.StringIO(
            json.dumps(
                {"command_id": command_id, "operation": operation, "args": args},
                separators=(",", ":"),
            )
        )
        stdout = io.StringIO()
        stderr = io.StringIO()
        environment = {
            "CODEX_THREAD_ID": self.sessions[alias],
            "AGENT_WORKFORCE_SESSION_CAPABILITY": (
                self.capabilities[alias] if capability is None else capability
            ),
        }
        exit_code = main(
            ["--project-root", str(self.project), "git", "broker"],
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            environ=environment,
        )
        return exit_code, json.loads(stdout.getvalue() or stderr.getvalue())

    def initialize_repository(self) -> None:
        code, result = self.run_broker(
            "release-manager",
            command_id="git-init",
            operation="INIT",
            args={"branch": "main"},
        )
        self.assertEqual((code, result["code"]), (0, "GIT_BROKER_COMPLETED"))

    def test_managed_git_scopes_safe_directory_to_the_exact_project(self) -> None:
        unicode_project = self.project / "获客方法"
        unicode_project.mkdir()

        prefix = git_broker._fixed_git_prefix(Path("git"), unicode_project)

        self.assertIn(
            f"safe.directory={unicode_project.resolve().as_posix()}",
            prefix,
        )
        self.assertNotIn("safe.directory=*", prefix)

    def test_broker_requires_exact_ephemeral_json_and_current_capability(self) -> None:
        missing_stdin = io.StringIO("")
        stdout = io.StringIO()
        stderr = io.StringIO()
        code = main(
            ["--project-root", str(self.project), "git", "broker", "--input", "request.json"],
            stdin=missing_stdin,
            stdout=stdout,
            stderr=stderr,
            environ={
                "CODEX_THREAD_ID": self.sessions["release-manager"],
                "AGENT_WORKFORCE_SESSION_CAPABILITY": self.capabilities["release-manager"],
            },
        )
        wrong_code, wrong = self.run_broker(
            "release-manager",
            command_id="wrong-capability",
            operation="INIT",
            args={"branch": "main"},
            capability="session_wrong",
        )
        extra_code, extra = self.run_broker(
            "release-manager",
            command_id="extra-field",
            operation="INIT",
            args={"branch": "main", "unexpected": True},
        )
        duplicate_stdout = io.StringIO()
        duplicate_stderr = io.StringIO()
        duplicate_code = main(
            ["--project-root", str(self.project), "git", "broker"],
            stdin=io.StringIO(
                '{"command_id":"duplicate-json","operation":"STATUS",'
                '"operation":"INIT","args":{"branch":"main"}}'
            ),
            stdout=duplicate_stdout,
            stderr=duplicate_stderr,
            environ={
                "CODEX_THREAD_ID": self.sessions["release-manager"],
                "AGENT_WORKFORCE_SESSION_CAPABILITY": self.capabilities[
                    "release-manager"
                ],
            },
        )

        self.assertEqual(code, 2)
        self.assertEqual(json.loads(stderr.getvalue())["error"]["code"], "CLI_USAGE")
        self.assertEqual(wrong_code, 3)
        self.assertEqual(wrong["error"]["code"], "INVALID_SESSION_CAPABILITY")
        self.assertEqual(extra_code, 2)
        self.assertEqual(extra["error"]["code"], "INVALID_GIT_BROKER_REQUEST")
        self.assertEqual(duplicate_code, 2)
        self.assertEqual(
            json.loads(duplicate_stderr.getvalue())["error"]["code"],
            "INVALID_JSON_BODY",
        )

    def test_only_release_manager_can_mutate_but_code_role_can_read_owned_diff(self) -> None:
        denied_code, denied = self.run_broker(
            "frontend-engineer",
            command_id="frontend-init",
            operation="INIT",
            args={"branch": "main"},
        )
        self.assertEqual(denied_code, 3)
        self.assertEqual(denied["error"]["code"], "GIT_BROKER_ROLE_FORBIDDEN")

        self.initialize_repository()
        source = self.project / "apps" / "web" / "src" / "page.ts"
        source.parent.mkdir(parents=True)
        source.write_text("export const value = 1;\n", encoding="utf-8")
        read_code, read = self.run_broker(
            "frontend-engineer",
            command_id="frontend-diff",
            operation="DIFF",
            args={"cached": False, "paths": ["apps/web/src/page.ts"]},
        )
        escaped_code, escaped = self.run_broker(
            "frontend-engineer",
            command_id="frontend-escape",
            operation="DIFF",
            args={"cached": False, "paths": ["../outside.txt"]},
        )
        other_code, other = self.run_broker(
            "frontend-engineer",
            command_id="frontend-cross-owner",
            operation="DIFF",
            args={"cached": False, "paths": ["apps/api/routes.ts"]},
        )

        self.assertEqual(read_code, 0)
        self.assertEqual(read["data"]["operation"], "DIFF")
        self.assertEqual(escaped_code, 2)
        self.assertEqual(escaped["error"]["code"], "GIT_BROKER_PATH_INVALID")
        self.assertEqual(other_code, 3)
        self.assertEqual(other["error"]["code"], "GIT_BROKER_OWNERSHIP_VIOLATION")

    def test_rejected_mutation_validation_does_not_leave_a_recovery_reservation(self) -> None:
        self.initialize_repository()
        unowned = self.project / "unowned.txt"
        unowned.write_text("not owned\n", encoding="utf-8")
        rejected_code, rejected = self.run_broker(
            "release-manager",
            command_id="reject-unowned-add",
            operation="ADD_PATHS",
            args={"paths": ["unowned.txt"]},
        )

        owned = self.project / "apps" / "web" / "src" / "allowed-after-reject.ts"
        owned.parent.mkdir(parents=True, exist_ok=True)
        owned.write_text("export const allowed = true;\n", encoding="utf-8")
        allowed_code, allowed = self.run_broker(
            "release-manager",
            command_id="allowed-after-reject",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/allowed-after-reject.ts"]},
        )

        self.assertEqual(rejected_code, 3)
        self.assertEqual(
            rejected["error"]["code"], "GIT_BROKER_OWNERSHIP_VIOLATION"
        )
        self.assertEqual(allowed_code, 0, allowed)

    def test_repository_identity_rejects_external_worktree_configuration(self) -> None:
        self.initialize_repository()
        config_path = self.project / ".git" / "config"
        original = config_path.read_bytes()
        outside = self.project.parent / "outside-worktree"
        outside.mkdir()
        try:
            config_path.write_bytes(
                original
                + (
                    f'\n[core]\n\tworktree = {outside.as_posix()}\n'
                ).encode("utf-8")
            )
            core_code, core = self.run_broker(
                "release-manager",
                command_id="reject-core-worktree",
                operation="STATUS",
                args={},
            )
            self.assertEqual(core_code, 1)
            self.assertEqual(
                core["error"]["code"], "GIT_BROKER_REPOSITORY_UNSAFE"
            )

            config_path.write_bytes(
                original + b"\n[extensions]\n\tworktreeConfig = true\n"
            )
            (self.project / ".git" / "config.worktree").write_text(
                f"[core]\n\tworktree = {outside.as_posix()}\n",
                encoding="utf-8",
            )
            worktree_code, worktree = self.run_broker(
                "release-manager",
                command_id="reject-config-worktree",
                operation="STATUS",
                args={},
            )
            self.assertEqual(worktree_code, 1)
            self.assertEqual(
                worktree["error"]["code"], "GIT_BROKER_REPOSITORY_UNSAFE"
            )
        finally:
            config_path.write_bytes(original)
            (self.project / ".git" / "config.worktree").unlink(missing_ok=True)

    def test_broker_rejects_a_stale_employee_routing_epoch(self) -> None:
        self.initialize_repository()
        workforce = Workforce(self.project)
        try:
            with workforce.database.immediate() as connection:
                connection.execute(
                    """
                    UPDATE roles SET routing_epoch = routing_epoch + 1
                    WHERE role_id = (
                        SELECT role_id FROM employees
                        WHERE employee_id = (
                            SELECT employee_id FROM employee_sessions
                            WHERE session_id = ?
                        )
                    )
                    """,
                    (self.sessions["release-manager"],),
                )
        finally:
            workforce.close()

        code, result = self.run_broker(
            "release-manager",
            command_id="stale-release-epoch",
            operation="STATUS",
            args={},
        )

        self.assertEqual(code, 3)
        self.assertEqual(result["error"]["code"], "GIT_BROKER_ROLE_FORBIDDEN")

    def test_identical_concurrent_mutations_execute_git_only_once(self) -> None:
        self.initialize_repository()
        source = self.project / "apps" / "web" / "src" / "concurrent.ts"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("export const concurrent = true;\n", encoding="utf-8")
        entered = threading.Event()
        release = threading.Event()
        add_calls: list[list[str]] = []
        results: list[tuple[int, dict[str, object]]] = []
        original = git_broker._run_bounded

        def controlled_run(git, project, arguments, **kwargs):
            if arguments and arguments[0] == "add":
                add_calls.append(list(arguments))
                entered.set()
                if not release.wait(5):
                    raise AssertionError("concurrent mutation test did not release Git")
            return original(git, project, arguments, **kwargs)

        def invoke() -> None:
            results.append(
                self.run_broker(
                    "release-manager",
                    command_id="concurrent-add",
                    operation="ADD_PATHS",
                    args={"paths": ["apps/web/src/concurrent.ts"]},
                )
            )

        with patch.object(git_broker, "_run_bounded", side_effect=controlled_run):
            first = threading.Thread(target=invoke)
            second = threading.Thread(target=invoke)
            first.start()
            self.assertTrue(entered.wait(5))
            second.start()
            time.sleep(0.2)
            release.set()
            first.join(10)
            second.join(10)

        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(len(add_calls), 1)
        self.assertEqual(sorted(code for code, _ in results), [0, 0])
        self.assertEqual(
            sorted(result["data"]["replayed"] for _, result in results),
            [False, True],
        )

    def test_successful_revert_uses_the_same_affected_path_snapshot_and_clears_reservation(self) -> None:
        self.initialize_repository()
        source = self.project / "apps" / "web" / "src" / "revert.ts"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("export const value = 'base';\n", encoding="utf-8")
        add_base_code, add_base = self.run_broker(
            "release-manager",
            command_id="add-revert-base",
            operation="ADD_PATHS",
            args={"paths": ["AGENTS.md", "apps/web/src/revert.ts"]},
        )
        self.assertEqual(add_base_code, 0, add_base)
        base_commit_code, base_commit = self.run_broker(
            "release-manager",
            command_id="commit-revert-base",
            operation="COMMIT",
            args={
                "message": "test: add revert base",
                "expected_head": None,
                "staged_sha256": add_base["data"]["receipt"]["post"]["state"][
                    "staged_sha256"
                ],
                "task_id": None,
                "expected_task_version": None,
            },
        )
        self.assertEqual(base_commit_code, 0, base_commit)
        base_head = base_commit["data"]["receipt"]["post"]["state"]["head"]

        source.write_text("export const value = 'changed';\n", encoding="utf-8")
        workforce = Workforce(self.project)
        try:
            task = workforce.create_task(
                session_id=self.sessions["frontend-engineer"],
                objective="Review the nested revert change",
                acceptance_criteria=["The exact file and verification are recorded"],
                status="IN_PROGRESS",
                command_id="review-revert-change",
            )
            task = workforce.update_task(
                session_id=self.sessions["frontend-engineer"],
                task_id=task["task_id"],
                expected_version=task["version"],
                status="DONE",
                checkpoint="Reviewed the exact nested change and recovery boundary.",
                artifacts=[
                    {
                        "path": "apps/web/src/revert.ts",
                        "byte_length": source.stat().st_size,
                        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                    }
                ],
                verification={"focused_test": "PASS", "diff_review": "PASS"},
                command_id="finish-review-revert-change",
            )
        finally:
            workforce.close()

        add_change_code, add_change = self.run_broker(
            "release-manager",
            command_id="add-revert-change",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/revert.ts"]},
        )
        self.assertEqual(add_change_code, 0, add_change)
        changed_commit_code, changed_commit = self.run_broker(
            "release-manager",
            command_id="commit-revert-change",
            operation="COMMIT",
            args={
                "message": "test: change nested file",
                "expected_head": base_head,
                "staged_sha256": add_change["data"]["receipt"]["post"]["state"][
                    "staged_sha256"
                ],
                "task_id": task["task_id"],
                "expected_task_version": task["version"],
            },
        )
        self.assertEqual(changed_commit_code, 0, changed_commit)
        changed_head = changed_commit["data"]["receipt"]["post"]["state"]["head"]

        revert_code, reverted = self.run_broker(
            "release-manager",
            command_id="revert-nested-change",
            operation="REVERT",
            args={
                "commit": changed_head,
                "task_id": task["task_id"],
                "expected_task_version": task["version"],
            },
        )

        self.assertEqual(revert_code, 0, reverted)
        self.assertNotEqual(
            reverted["data"]["receipt"]["post"]["state"]["head"], changed_head
        )
        self.assertEqual(source.read_text(encoding="utf-8"), "export const value = 'base';\n")
        workforce = Workforce(self.project)
        try:
            reservation = workforce.database.connection.execute(
                "SELECT 1 FROM project_settings WHERE key = 'git_broker_active_v1'"
            ).fetchone()
            self.assertIsNone(reservation)
        finally:
            workforce.close()

    def test_failed_revert_with_failed_abort_keeps_recovery_reservation(self) -> None:
        self.initialize_repository()
        source = self.project / "apps" / "web" / "src" / "abort-revert.ts"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("export const value = 'base';\n", encoding="utf-8")
        add_base_code, add_base = self.run_broker(
            "release-manager",
            command_id="add-abort-revert-base",
            operation="ADD_PATHS",
            args={"paths": ["AGENTS.md", "apps/web/src/abort-revert.ts"]},
        )
        self.assertEqual(add_base_code, 0, add_base)
        base_commit_code, base_commit = self.run_broker(
            "release-manager",
            command_id="commit-abort-revert-base",
            operation="COMMIT",
            args={
                "message": "test: add abort-revert base",
                "expected_head": None,
                "staged_sha256": add_base["data"]["receipt"]["post"]["state"][
                    "staged_sha256"
                ],
                "task_id": None,
                "expected_task_version": None,
            },
        )
        self.assertEqual(base_commit_code, 0, base_commit)
        base_head = base_commit["data"]["receipt"]["post"]["state"]["head"]

        source.write_text("export const value = 'changed';\n", encoding="utf-8")
        workforce = Workforce(self.project)
        try:
            task = workforce.create_task(
                session_id=self.sessions["frontend-engineer"],
                objective="Review the failed revert recovery boundary",
                acceptance_criteria=["A failed abort retains durable recovery state"],
                status="IN_PROGRESS",
                command_id="review-abort-revert-change",
            )
            task = workforce.update_task(
                session_id=self.sessions["frontend-engineer"],
                task_id=task["task_id"],
                expected_version=task["version"],
                status="DONE",
                checkpoint="Reviewed the exact abort-revert file and recovery boundary.",
                artifacts=["apps/web/src/abort-revert.ts"],
                verification={"focused_test": "PASS", "diff_review": "PASS"},
                command_id="finish-review-abort-revert-change",
            )
        finally:
            workforce.close()

        add_change_code, add_change = self.run_broker(
            "release-manager",
            command_id="add-abort-revert-change",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/abort-revert.ts"]},
        )
        self.assertEqual(add_change_code, 0, add_change)
        changed_commit_code, changed_commit = self.run_broker(
            "release-manager",
            command_id="commit-abort-revert-change",
            operation="COMMIT",
            args={
                "message": "test: change abort-revert file",
                "expected_head": base_head,
                "staged_sha256": add_change["data"]["receipt"]["post"]["state"][
                    "staged_sha256"
                ],
                "task_id": task["task_id"],
                "expected_task_version": task["version"],
            },
        )
        self.assertEqual(changed_commit_code, 0, changed_commit)
        changed_head = changed_commit["data"]["receipt"]["post"]["state"]["head"]
        original_run = git_broker._run_bounded
        revert_calls: list[list[str]] = []

        def fail_revert_and_abort(git, project, arguments, **kwargs):
            if arguments and arguments[0] == "revert":
                revert_calls.append(list(arguments))
                if arguments == ["revert", "--abort"]:
                    return 1, b"", b"simulated abort failure"
                (project / ".git" / "REVERT_HEAD").write_text(
                    changed_head + "\n", encoding="ascii"
                )
                return 1, b"", b"simulated revert failure"
            return original_run(git, project, arguments, **kwargs)

        with patch.object(git_broker, "_run_bounded", side_effect=fail_revert_and_abort):
            revert_code, reverted = self.run_broker(
                "release-manager",
                command_id="failed-abort-revert",
                operation="REVERT",
                args={
                    "commit": changed_head,
                    "task_id": task["task_id"],
                    "expected_task_version": task["version"],
                },
            )

        workforce = Workforce(self.project)
        try:
            reservation = workforce.database.connection.execute(
                "SELECT value_json FROM project_settings "
                "WHERE key = 'git_broker_active_v1'"
            ).fetchone()
            failed_receipts = [
                json.loads(row["details_json"])
                for row in workforce.database.connection.execute(
                    "SELECT details_json FROM audit_events "
                    "WHERE event_type = 'ORGANIZATION_GIT_BROKER_RECEIPT'"
                )
                if json.loads(row["details_json"])["outcome"] == "FAILED"
            ]
        finally:
            workforce.close()

        self.assertEqual(
            (
                revert_code,
                reverted["error"]["code"],
                reservation is not None,
                len(failed_receipts),
                (self.project / ".git" / "REVERT_HEAD").exists(),
                ["revert", "--abort"] in revert_calls,
            ),
            (1, "GIT_BROKER_RECOVERY_REQUIRED", True, 0, True, True),
        )

    def test_recovery_reconstructs_a_completed_add_without_executing_git_twice(self) -> None:
        self.initialize_repository()
        source = self.project / "apps" / "web" / "src" / "recover-add.ts"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("export const recovered = true;\n", encoding="utf-8")
        original_persist = git_broker._persist_receipt
        crashed = False

        def crash_after_git(*args, **kwargs):
            nonlocal crashed
            if not crashed and kwargs.get("outcome") == "COMPLETED":
                crashed = True
                raise KeyboardInterrupt("simulated process loss after Git")
            return original_persist(*args, **kwargs)

        with patch.object(git_broker, "_persist_receipt", side_effect=crash_after_git):
            with self.assertRaises(KeyboardInterrupt):
                self.run_broker(
                    "release-manager",
                    command_id="recoverable-add",
                    operation="ADD_PATHS",
                    args={"paths": ["apps/web/src/recover-add.ts"]},
                )

        recover_code, recovered = self.run_broker(
            "release-manager",
            command_id="recover-add-reservation",
            operation="RECOVER",
            args={},
        )
        replay_code, replayed = self.run_broker(
            "release-manager",
            command_id="recoverable-add",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/recover-add.ts"]},
        )

        self.assertEqual(recover_code, 0, recovered)
        self.assertEqual(recovered["data"]["recovered_outcome"], "COMPLETED")
        self.assertEqual(replay_code, 0, replayed)
        self.assertTrue(replayed["data"]["replayed"])
        workforce = Workforce(self.project)
        try:
            reservation = workforce.database.connection.execute(
                "SELECT 1 FROM project_settings WHERE key = 'git_broker_active_v1'"
            ).fetchone()
            self.assertIsNone(reservation)
        finally:
            workforce.close()

    def test_recovery_reconstructs_a_completed_init_without_reexecuting_git(self) -> None:
        original_persist = git_broker._persist_receipt
        crashed = False

        def crash_after_git(*args, **kwargs):
            nonlocal crashed
            if not crashed and kwargs.get("outcome") == "COMPLETED":
                crashed = True
                raise KeyboardInterrupt("simulated process loss after Git init")
            return original_persist(*args, **kwargs)

        with patch.object(git_broker, "_persist_receipt", side_effect=crash_after_git):
            with self.assertRaises(KeyboardInterrupt):
                self.run_broker(
                    "release-manager",
                    command_id="recoverable-init",
                    operation="INIT",
                    args={"branch": "main"},
                )

        recover_code, recovered = self.run_broker(
            "release-manager",
            command_id="recover-init-reservation",
            operation="RECOVER",
            args={},
        )
        replay_code, replayed = self.run_broker(
            "release-manager",
            command_id="recoverable-init",
            operation="INIT",
            args={"branch": "main"},
        )

        self.assertEqual(recover_code, 0, recovered)
        self.assertEqual(recovered["data"]["recovered_outcome"], "COMPLETED")
        self.assertEqual(recovered["data"]["receipt"]["post"]["state"]["branch"], "main")
        self.assertIsNone(recovered["data"]["receipt"]["post"]["state"]["head"])
        self.assertEqual(replay_code, 0, replayed)
        self.assertTrue(replayed["data"]["replayed"])

    def test_recovery_preserves_init_reservation_when_the_branch_changed(self) -> None:
        original_persist = git_broker._persist_receipt

        def crash_after_git(*args, **kwargs):
            if kwargs.get("outcome") == "COMPLETED":
                raise KeyboardInterrupt("simulated process loss after Git init")
            return original_persist(*args, **kwargs)

        with patch.object(git_broker, "_persist_receipt", side_effect=crash_after_git):
            with self.assertRaises(KeyboardInterrupt):
                self.run_broker(
                    "release-manager",
                    command_id="unsafe-init-recovery",
                    operation="INIT",
                    args={"branch": "main"},
                )
        (self.project / ".git" / "HEAD").write_text(
            "ref: refs/heads/changed-after-init\n",
            encoding="ascii",
        )

        recover_code, recovered = self.run_broker(
            "release-manager",
            command_id="reject-changed-init-reservation",
            operation="RECOVER",
            args={},
        )

        self.assertEqual(recover_code, 1, recovered)
        self.assertEqual(recovered["error"]["code"], "GIT_BROKER_RECOVERY_REQUIRED")
        workforce = Workforce(self.project)
        try:
            reservation = workforce.database.connection.execute(
                "SELECT 1 FROM project_settings WHERE key = 'git_broker_active_v1'"
            ).fetchone()
            self.assertIsNotNone(reservation)
        finally:
            workforce.close()

    def test_recovery_hashes_a_large_67_path_staged_diff_without_reexecuting_add(self) -> None:
        self.initialize_repository()
        paths: list[str] = []
        for index in range(66):
            relative = f"apps/web/src/recovery/file-{index:02d}.ts"
            source = self.project.joinpath(*Path(relative).parts)
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_text(f"export const value{index} = {index};\n", encoding="utf-8")
            paths.append(relative)
        binary_path = "apps/web/public/recovery-proof.bin"
        binary = self.project.joinpath(*Path(binary_path).parts)
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(os.urandom(git_broker._MAX_OUTPUT_BYTES + 131_072))
        paths.append(binary_path)

        original_persist = git_broker._persist_receipt
        crashed = False

        def crash_after_git(*args, **kwargs):
            nonlocal crashed
            if not crashed and kwargs.get("outcome") == "COMPLETED":
                crashed = True
                raise KeyboardInterrupt("simulated process loss after large ADD_PATHS")
            return original_persist(*args, **kwargs)

        with patch.object(git_broker, "_persist_receipt", side_effect=crash_after_git):
            with self.assertRaises(KeyboardInterrupt):
                self.run_broker(
                    "release-manager",
                    command_id="recoverable-large-add",
                    operation="ADD_PATHS",
                    args={"paths": paths},
                )

        recover_code, recovered = self.run_broker(
            "release-manager",
            command_id="recover-large-add-reservation",
            operation="RECOVER",
            args={},
        )
        replay_code, replayed = self.run_broker(
            "release-manager",
            command_id="recoverable-large-add",
            operation="ADD_PATHS",
            args={"paths": paths},
        )

        self.assertEqual(recover_code, 0, recovered)
        self.assertEqual(recovered["data"]["recovered_outcome"], "COMPLETED")
        self.assertEqual(recovered["data"]["receipt"]["post"]["state"]["staged_paths"], sorted(paths))
        self.assertEqual(replay_code, 0, replayed)
        self.assertTrue(replayed["data"]["replayed"])

    def test_managed_commit_disables_hooks_and_replays_without_a_second_commit(self) -> None:
        self.initialize_repository()
        marker = self.project / "hook-ran.txt"
        hook = self.project / ".git" / "hooks" / "post-commit"
        hook.write_text(
            f"#!/bin/sh\nprintf ran > '{marker.as_posix()}'\n", encoding="utf-8"
        )
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)

        source = self.project / "apps" / "web" / "src" / "page.ts"
        source.parent.mkdir(parents=True)
        source.write_text("export const value = 1;\n", encoding="utf-8")
        add_code, add = self.run_broker(
            "release-manager",
            command_id="add-page",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/page.ts"]},
        )
        commit_args = {
            "message": "test: create managed baseline",
            "expected_head": None,
            "staged_sha256": add["data"]["receipt"]["post"]["state"]["staged_sha256"],
            "task_id": None,
            "expected_task_version": None,
        }
        commit_code, committed = self.run_broker(
            "release-manager",
            command_id="commit-page",
            operation="COMMIT",
            args=commit_args,
        )
        replay_code, replayed = self.run_broker(
            "release-manager",
            command_id="commit-page",
            operation="COMMIT",
            args=commit_args,
        )

        self.assertEqual(add_code, 0, add)
        self.assertEqual(commit_code, 0, committed)
        self.assertEqual(replay_code, 0, replayed)
        self.assertFalse(marker.exists())
        self.assertEqual(
            committed["data"]["receipt"]["post"]["state"]["head"],
            replayed["data"]["receipt"]["post"]["state"]["head"],
        )
        self.assertTrue(replayed["data"]["replayed"])

    def test_broker_rejects_active_writer_lease_and_malicious_filter_config(self) -> None:
        self.initialize_repository()
        workforce = Workforce(self.project)
        frontend_task = workforce.create_task(
            session_id=self.sessions["frontend-engineer"],
            objective="Hold the code writer lease",
            acceptance_criteria=["Lease blocks release mutations"],
            status="IN_PROGRESS",
            command_id="active-frontend-task",
        )
        binding = workforce.database.connection.execute(
            """
            SELECT role_id, employee_id FROM employees
            WHERE employee_id = (
                SELECT employee_id FROM employee_sessions WHERE session_id = ?
            )
            """,
            (self.sessions["frontend-engineer"],),
        ).fetchone()
        with workforce.database.immediate() as connection:
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, task_id,
                    details_json, created_at
                ) VALUES (?, 'ORGANIZATION_CODE_GIT_BASELINE_CAPTURED', ?, ?, ?, ?, ?)
                """,
                (
                    "audit_" + "a" * 32,
                    binding["role_id"],
                    binding["employee_id"],
                    frontend_task["task_id"],
                    json.dumps(
                        {
                            "lease_id": "lease_" + "b" * 32,
                            "task_id": frontend_task["task_id"],
                            "head_sha": None,
                            "branch": "main",
                        }
                    ),
                    "2026-01-01T00:00:00Z",
                ),
            )
        workforce.close()

        source = self.project / "apps" / "web" / "src" / "leased.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("leased\n", encoding="utf-8")
        blocked_code, blocked = self.run_broker(
            "release-manager",
            command_id="add-while-leased",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/leased.txt"]},
        )
        self.assertEqual(blocked_code, 5)
        self.assertEqual(blocked["error"]["code"], "GIT_BROKER_WORKTREE_RESERVED")

        workforce = Workforce(self.project)
        task = workforce.get_task(frontend_task["task_id"])
        workforce.update_task(
            session_id=self.sessions["frontend-engineer"],
            task_id=task["task_id"],
            expected_version=task["version"],
            status="DONE",
            checkpoint="Writer stopped before release mutation.",
            verification={"reviewed": True},
            command_id="finish-active-frontend-task",
        )
        workforce.close()

        config_path = self.project / ".git" / "config"
        with config_path.open("a", encoding="utf-8") as handle:
            handle.write("\n[filter \"evil\"]\n\tclean = echo exploited\n")
        source = self.project / "apps" / "web" / "src" / "unsafe.txt"
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("unsafe\n", encoding="utf-8")
        rejected_code, rejected = self.run_broker(
            "release-manager",
            command_id="reject-filter",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/unsafe.txt"]},
        )
        self.assertEqual(rejected_code, 1)
        self.assertEqual(rejected["error"]["code"], "GIT_BROKER_REPOSITORY_UNSAFE")

    def test_inflight_code_write_blocks_mutation_until_the_matching_posttool(self) -> None:
        self.initialize_repository()
        baseline = self.project / "apps" / "web" / "src" / "baseline.ts"
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_text("export const baseline = true;\n", encoding="utf-8")
        add_code, add = self.run_broker(
            "release-manager",
            command_id="add-baseline",
            operation="ADD_PATHS",
            args={"paths": ["AGENTS.md", "apps/web/src/baseline.ts"]},
        )
        commit_code, committed = self.run_broker(
            "release-manager",
            command_id="commit-baseline",
            operation="COMMIT",
            args={
                "message": "test: establish writer baseline",
                "expected_head": None,
                "staged_sha256": add["data"]["receipt"]["post"]["state"]["staged_sha256"],
                "task_id": None,
                "expected_task_version": None,
            },
        )
        self.assertEqual(add_code, 0, add)
        self.assertEqual(commit_code, 0, committed)

        workforce = Workforce(self.project)
        try:
            task = workforce.create_task(
                session_id=self.sessions["frontend-engineer"],
                objective="Write one owned frontend file",
                acceptance_criteria=["The write is fenced until PostToolUse"],
                status="IN_PROGRESS",
                command_id="frontend-inflight-task",
            )
            tool_use_id = "tool_frontend_inflight"
            allowed = handle_hook(
                {
                    "session_id": self.sessions["frontend-engineer"],
                    "cwd": str(self.project),
                    "hook_event_name": "PreToolUse",
                    "tool_name": "apply_patch",
                    "tool_use_id": tool_use_id,
                    "tool_input": {
                        "patch": (
                            "*** Begin Patch\n"
                            "*** Add File: apps/web/src/inflight.ts\n"
                            "+export const inflight = true;\n"
                            "*** End Patch"
                        )
                    },
                }
            )
            self.assertEqual(allowed, {})
            current = workforce.get_task(task["task_id"])
            workforce.update_task(
                session_id=self.sessions["frontend-engineer"],
                task_id=task["task_id"],
                expected_version=current["version"],
                status="DONE",
                checkpoint="The tool was authorized but has not returned yet.",
                artifacts=["apps/web/src/inflight.ts"],
                verification={"reviewed": True},
                command_id="finish-frontend-inflight-task",
            )
        finally:
            workforce.close()

        blocked_code, blocked = self.run_broker(
            "release-manager",
            command_id="blocked-before-posttool",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/inflight.ts"]},
        )
        self.assertEqual(blocked_code, 5)
        self.assertEqual(blocked["error"]["code"], "GIT_BROKER_WORKTREE_RESERVED")

        handle_hook(
            {
                "session_id": self.sessions["release-manager"],
                "cwd": str(self.project),
                "hook_event_name": "PostToolUse",
                "tool_use_id": tool_use_id,
            }
        )
        still_blocked_code, still_blocked = self.run_broker(
            "release-manager",
            command_id="blocked-after-wrong-session",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/inflight.ts"]},
        )
        self.assertEqual(still_blocked_code, 5)
        self.assertEqual(
            still_blocked["error"]["code"], "GIT_BROKER_WORKTREE_RESERVED"
        )

        handle_hook(
            {
                "session_id": self.sessions["frontend-engineer"],
                "cwd": str(self.project),
                "hook_event_name": "PostToolUse",
                "tool_use_id": "tool_other",
            }
        )
        exact_still_blocked_code, exact_still_blocked = self.run_broker(
            "release-manager",
            command_id="blocked-after-wrong-tool",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/inflight.ts"]},
        )
        self.assertEqual(exact_still_blocked_code, 5)
        self.assertEqual(
            exact_still_blocked["error"]["code"], "GIT_BROKER_WORKTREE_RESERVED"
        )

        handle_hook(
            {
                "session_id": self.sessions["frontend-engineer"],
                "cwd": str(self.project),
                "hook_event_name": "PostToolUse",
                "tool_use_id": tool_use_id,
            }
        )
        written = self.project / "apps" / "web" / "src" / "inflight.ts"
        written.write_text("export const inflight = true;\n", encoding="utf-8")
        allowed_code, allowed_result = self.run_broker(
            "release-manager",
            command_id="add-after-posttool",
            operation="ADD_PATHS",
            args={"paths": ["apps/web/src/inflight.ts"]},
        )
        self.assertEqual(allowed_code, 0, allowed_result)


if __name__ == "__main__":
    unittest.main()
