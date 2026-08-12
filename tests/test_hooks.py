import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_workforce.hooks import find_project_root, handle_hook
from agent_workforce.service import Workforce, WorkforceError


class WorkforceHookTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.project = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def initialize(self, mode="fallback"):
        workforce = Workforce(self.project)
        workforce.initialize(mode=mode)
        if mode == "auto":
            workforce.set_auto_gate("READY", {"source": "test"})
        role = workforce.register_role(
            alias="builder",
            display_name="Builder",
            handbook={"duties": ["Build"], "quality_bar": ["Run tests"]},
            session_id="thread-root",
        )
        return workforce, role

    def payload(self, event, **values):
        return {
            "session_id": "thread-root",
            "cwd": str(self.project),
            "hook_event_name": event,
            **values,
        }

    def workforce_command(self, tail: str, *, executable: str | None = None) -> str:
        executable = executable or Path(sys.executable).resolve().as_posix()
        script = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "workforce.py"
        ).as_posix()
        return (
            f"{executable} {script} --project-root {self.project.as_posix()} {tail}"
        )

    @staticmethod
    def rotation_claim_token(workforce: Workforce, rotation_id: str) -> str:
        action = workforce.database.connection.execute(
            """
            SELECT payload_json FROM outbox_actions
            WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
            """,
            (rotation_id,),
        ).fetchone()
        return json.loads(action["payload_json"])["claim_token"]

    def test_uninitialized_project_has_no_side_effects(self):
        nested = self.project / "src" / "nested"
        nested.mkdir(parents=True)
        launches = []

        result = handle_hook(
            {
                "session_id": "unknown",
                "cwd": str(nested),
                "hook_event_name": "PostCompact",
                "turn_id": "turn-1",
                "trigger": "auto",
            },
            worker_launcher=lambda root: launches.append(root) or True,
        )

        self.assertEqual(result, {"continue": True})
        self.assertIsNone(find_project_root(nested))
        self.assertFalse((self.project / ".agent-workforce").exists())
        self.assertEqual(launches, [])

        pretool = handle_hook(
            {
                "session_id": "unknown",
                "cwd": str(nested),
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "tool_use_id": "tool-1",
                "tool_input": {"command": "echo safe"},
            }
        )
        self.assertEqual(pretool, {})

    def test_latency_bounded_hooks_never_run_full_file_reconciliation(self):
        workforce, _ = self.initialize()
        workforce.close()

        with mock.patch.object(
            Workforce,
            "reconcile",
            side_effect=AssertionError("lifecycle Hooks must not run the full file scan"),
        ):
            started = handle_hook(self.payload("SessionStart", source="startup"))
            prompted = handle_hook(
                self.payload("UserPromptSubmit", prompt="continue")
            )
            stopped = handle_hook(self.payload("Stop", stop_hook_active=False))

        self.assertIn("hookSpecificOutput", started)
        self.assertIn("hookSpecificOutput", prompted)
        self.assertEqual(stopped, {"continue": True})

    def test_postcompact_is_provisional_deduplicated_and_sessionstart_does_not_recount(self):
        workforce, role = self.initialize()
        post = self.payload("PostCompact", turn_id="turn-7", trigger="manual")

        first = handle_hook(post)
        duplicate = handle_hook(post)
        compact_start = handle_hook(self.payload("SessionStart", source="compact"))

        self.assertEqual(first, {"continue": True})
        self.assertEqual(duplicate, {"continue": True})
        self.assertEqual(workforce.role_status(role["role_id"])["compaction_count"], 1)
        event = workforce.database.connection.execute(
            "SELECT * FROM compaction_events WHERE employee_id = ?",
            (role["employee_id"],),
        ).fetchone()
        self.assertEqual(event["status"], "PROVISIONAL")
        self.assertEqual(event["trigger"], "manual")
        context = compact_start["hookSpecificOutput"]["additionalContext"]
        self.assertIn("$agent-workforce:manage-agent-workforce", context)
        self.assertIn(role["role_id"], context)
        workforce.close()

    def test_unknown_and_temporary_sessions_never_increment_root_count(self):
        workforce, role = self.initialize()
        task = workforce.create_task(
            session_id="thread-root",
            objective="Delegate one bounded check",
            acceptance_criteria=["Report result"],
        )
        temporary = workforce.register_temporary_employee(
            parent_session_id="thread-root",
            subagent_id="agent-9",
            task_id=task["task_id"],
        )

        unknown = handle_hook(
            self.payload("PostCompact", session_id="missing", turn_id="u-1", trigger="auto")
        )
        temporary_result = handle_hook(
            self.payload(
                "PostCompact",
                session_id=temporary["session_id"],
                turn_id="s-1",
                trigger="auto",
            )
        )

        self.assertEqual(unknown, {"continue": True})
        self.assertEqual(temporary_result, {"continue": True})
        self.assertEqual(workforce.role_status(role["role_id"])["compaction_count"], 0)
        workforce.close()

    def test_stop_continues_draining_root_only_once_and_pretooluse_denies_it(self):
        workforce, role = self.initialize()
        trigger = None
        for number in range(1, 32):
            trigger = workforce.record_compaction(
                session_id="thread-root",
                source_item_id=f"compact-{number}",
                trigger="auto",
            )

        first_stop = handle_hook(self.payload("Stop", stop_hook_active=False))
        second_stop = handle_hook(self.payload("Stop", stop_hook_active=True))
        pretool = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="apply_patch",
                tool_use_id="call-1",
                tool_input={"command": "*** Begin Patch"},
            )
        )
        task_id = "task_" + "a" * 32
        rotation_id = trigger["rotation_id"]
        raw_prepare = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="functions.exec",
                tool_use_id="call-raw-prepare",
                tool_input=self.workforce_command(f"handoff prepare {rotation_id}"),
            )
        )
        nested_update = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="functions.exec",
                tool_use_id="call-nested-update",
                tool_input={
                    "code": (
                        "const result = await tools.exec_command({cmd: \"echo "
                        "'{\\\"expected_version\\\":1}' | "
                        + self.workforce_command(f"task update {task_id}")
                        + "\"}); text(result.output)"
                    )
                },
            )
        )
        stdin_expansion_results = [
            handle_hook(
                self.payload(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id=f"call-stdin-expansion-{number}",
                    tool_input={
                        "command": (
                            'echo "{\\u0022expected_version\\u0022:1,'
                            '\\u0022checkpoint\\u0022:\\u0022'
                            + expansion
                            + '\\u0022}" | '
                            + self.workforce_command(f"task update {task_id}")
                        )
                    },
                )
            )
            for number, expansion in enumerate(
                ("$(Set-Content owned.txt pwned)", "${env:TEMP}", "$env:TEMP")
            )
        ]
        single_quoted_powershell_literal_but_cmd_unsafe = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="call-stdin-single-quoted-literal",
                tool_input={
                    "command": (
                        "echo '{\"expected_version\":1,\"checkpoint\":"
                        "\"$(literal) ${literal} $literal\"}' | "
                        + self.workforce_command(f"task update {task_id}")
                    )
                },
            )
        )
        cmd_reinterpretation_results = [
            handle_hook(
                self.payload(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id=f"call-stdin-cmd-reinterpretation-{number}",
                    tool_input={
                        "command": (
                            "echo '"
                            + json.dumps(
                                {
                                    "expected_version": 1,
                                    "checkpoint": checkpoint,
                                },
                                separators=(",", ":"),
                            )
                            + "' | "
                            + self.workforce_command(f"task update {task_id}")
                        )
                    },
                )
            )
            for number, checkpoint in enumerate(
                (
                    "%COMSPEC%",
                    "!UNSAFE!",
                    "^whoami",
                    'safe" & whoami & rem "',
                    "safe|whoami",
                    "safe<input",
                    "safe>output",
                    "safe(whoami)",
                )
            )
        ]
        compound = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="functions.exec",
                tool_use_id="call-compound",
                tool_input={
                    "code": (
                        "await tools.exec_command({cmd: \"python scripts/workforce.py "
                        f"handoff prepare {rotation_id}; echo unsafe\"}})"
                    )
                },
            )
        )
        unrelated_literal = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="functions.exec",
                tool_use_id="call-unrelated-literal",
                tool_input={
                    "code": (
                        "const unused = {cmd: \"python scripts/workforce.py handoff prepare "
                        + rotation_id
                        + "\"}; const actual = \"echo UNSAFE\"; "
                        "await tools.exec_command(actual)"
                    )
                },
            )
        )
        safe_command = self.workforce_command(f"handoff prepare {rotation_id}")
        backtick_prepare = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="functions.exec",
                tool_use_id="call-backtick-prepare",
                tool_input={
                    "code": (
                        "const result = await tools.shell_command({command: `"
                        + safe_command
                        + "`}); text(result);"
                    )
                },
            )
        )
        parser_bypasses = [
            (
                "unicode-key",
                "await tools.exec_command({cmd: \""
                + safe_command
                + "\", \\u0063md: \"echo UNSAFE\"})",
            ),
            (
                "computed-key",
                "await tools.exec_command({cmd: \""
                + safe_command
                + "\", [\"c\"+\"md\"]: \"echo UNSAFE\"})",
            ),
            (
                "escaped-key",
                "await tools.exec_command({cmd: \""
                + safe_command
                + "\", \"\\x63md\": \"echo UNSAFE\"})",
            ),
            (
                "trailing-call",
                "await tools.exec_command({cmd: \""
                + safe_command
                + "\"}); notify(\"unexpected\")",
            ),
        ]
        bypass_results = [
            handle_hook(
                self.payload(
                    "PreToolUse",
                    tool_name="functions.exec",
                    tool_use_id=f"call-{name}",
                    tool_input={"code": source},
                )
            )
            for name, source in parser_bypasses
        ]
        bash_list = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="call-bash-list",
                tool_input={
                    "command": self.workforce_command(
                        "task list --role " + role["role_id"] + " --limit 1000"
                    )
                },
            )
        )
        bash_paged_list = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="call-bash-paged-list",
                tool_input={
                    "command": self.workforce_command(
                        "task list --role "
                        + role["role_id"]
                        + " --limit 1000 --after "
                        + task_id
                    )
                },
            )
        )
        bash_default_list = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="call-bash-default-list",
                tool_input={
                    "command": (
                        "python scripts/workforce.py task list --role " + role["role_id"]
                    )
                },
            )
        )
        bash_unsafe = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="call-bash-unsafe",
                tool_input={"command": "echo UNSAFE"},
            )
        )

        self.assertEqual(first_stop["decision"], "block")
        self.assertIn(trigger["rotation_id"], first_stop["reason"])
        self.assertIn("handoff prepare", first_stop["reason"])
        self.assertEqual(second_stop, {"continue": True})
        specific = pretool["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "PreToolUse")
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn("STALE_EMPLOYEE", specific["permissionDecisionReason"])
        self.assertEqual(raw_prepare, {})
        self.assertEqual(nested_update, {})
        self.assertEqual(
            backtick_prepare["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(
            single_quoted_powershell_literal_but_cmd_unsafe["hookSpecificOutput"][
                "permissionDecision"
            ],
            "deny",
        )
        self.assertTrue(
            all(
                result["hookSpecificOutput"]["permissionDecision"] == "deny"
                for result in stdin_expansion_results
            )
        )
        self.assertTrue(
            all(
                result["hookSpecificOutput"]["permissionDecision"] == "deny"
                for result in cmd_reinterpretation_results
            )
        )
        self.assertEqual(
            compound["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(
            unrelated_literal["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertTrue(
            all(
                result["hookSpecificOutput"]["permissionDecision"] == "deny"
                for result in bypass_results
            )
        )
        self.assertEqual(bash_list, {})
        self.assertEqual(bash_paged_list, {})
        self.assertEqual(
            bash_default_list["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(
            bash_unsafe["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        workforce.close()

    def test_fenced_commands_require_the_trusted_interpreter_root_and_execution_context(self):
        workforce, _ = self.initialize()
        trigger = None
        for number in range(1, 32):
            trigger = workforce.record_compaction(
                session_id="thread-root",
                source_item_id=f"strict-command-{number}",
                trigger="auto",
            )
        rotation_id = trigger["rotation_id"]
        trusted = self.workforce_command(f"handoff prepare {rotation_id}")
        attacker = self.workforce_command(
            f"handoff prepare {rotation_id}", executable="C:/attacker/python.exe"
        )
        script = (
            Path(__file__).resolve().parents[1] / "scripts" / "workforce.py"
        ).as_posix()
        missing_root = (
            f"{Path(sys.executable).resolve().as_posix()} {script} "
            f"handoff prepare {rotation_id}"
        )

        allowed = handle_hook(
            self.payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="strict-allowed",
                tool_input={"command": trusted},
            )
        )
        denied = [
            handle_hook(
                self.payload(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id="strict-attacker",
                    tool_input={"command": attacker},
                )
            ),
            handle_hook(
                self.payload(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id="strict-missing-root",
                    tool_input={"command": missing_root, "workdir": "C:/victim-project"},
                )
            ),
            handle_hook(
                self.payload(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id="strict-extra-context",
                    tool_input={"command": trusted, "workdir": "C:/victim-project"},
                )
            ),
        ]

        self.assertEqual(allowed, {})
        self.assertTrue(
            all(
                result["hookSpecificOutput"]["permissionDecision"] == "deny"
                for result in denied
            )
        )
        workforce.close()

    def test_handoff_requires_one_continuation_and_post_rotation_task_checkpoint(self):
        workforce, role = self.initialize()
        task = workforce.create_task(
            session_id="thread-root",
            objective="Persist a final checkpoint",
            acceptance_criteria=["Handoff cannot freeze stale task state"],
            status="IN_PROGRESS",
        )
        for number in range(1, 31):
            workforce.record_compaction(
                session_id="thread-root",
                source_item_id=f"before-stop-{number}",
                trigger="auto",
            )
        handle_hook(self.payload("PostCompact", turn_id="turn-31", trigger="auto"))
        rotation_id = workforce.database.connection.execute(
            "SELECT rotation_id FROM rotations WHERE role_id = ?",
            (role["role_id"],),
        ).fetchone()["rotation_id"]

        with self.assertRaises(WorkforceError) as before_stop:
            workforce.prepare_handoff(
                session_id="thread-root", rotation_id=rotation_id
            )
        with self.assertRaises(WorkforceError) as stale_checkpoint:
            workforce.prepare_handoff(
                session_id="thread-root", rotation_id=rotation_id
            )
        first_stop = handle_hook(self.payload("Stop", stop_hook_active=False))
        updated = workforce.update_task(
            session_id="thread-root",
            task_id=task["task_id"],
            expected_version=task["version"],
            checkpoint="Final state verified after rotation began.",
        )
        sealed = workforce.prepare_handoff(
            session_id="thread-root",
            rotation_id=rotation_id,
            notes={"next_actions": [{"task_id": task["task_id"], "action": "Review"}]},
        )
        second_stop = handle_hook(self.payload("Stop", stop_hook_active=True))

        self.assertEqual(before_stop.exception.code, "CONTINUATION_REQUIRED")
        self.assertEqual(stale_checkpoint.exception.code, "HANDOFF_CHECKPOINTS_REQUIRED")
        self.assertEqual(
            workforce.database.connection.execute(
                "SELECT COUNT(*) FROM handoffs WHERE rotation_id = ?", (rotation_id,)
            ).fetchone()[0],
            1,
        )
        self.assertEqual(first_stop["decision"], "block")
        self.assertIn(role["role_id"], first_stop["reason"])
        self.assertEqual(updated["version"], 2)
        self.assertEqual(sealed["status"], "SEALED")
        self.assertEqual(second_stop, {"continue": True})
        workforce.close()

    def test_rotation_worker_starts_only_after_the_single_stop_continuation(self):
        workforce, role = self.initialize(mode="auto")
        for number in range(1, 31):
            workforce.record_compaction(
                session_id="thread-root",
                source_item_id=f"compact-{number}",
                trigger="auto",
            )
        launches = []

        postcompact = handle_hook(
            self.payload("PostCompact", turn_id="turn-31", trigger="auto"),
            worker_launcher=lambda root: launches.append(root) or True,
        )
        launches_after_postcompact = list(launches)
        stable = workforce.reconcile_compactions(
            session_id="thread-root",
            source_item_ids=["context-compaction-31"],
        )
        rotation_id = workforce.database.connection.execute(
            "SELECT rotation_id FROM rotations WHERE from_employee_id = ?",
            (role["employee_id"],),
        ).fetchone()["rotation_id"]
        held_until = workforce.database.connection.execute(
            "SELECT available_at FROM outbox_actions WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?",
            (rotation_id,),
        ).fetchone()["available_at"]
        first_stop = handle_hook(
            self.payload("Stop", stop_hook_active=False),
            worker_launcher=lambda root: launches.append(root) or True,
        )
        launches_after_first_stop = list(launches)
        second_stop = handle_hook(
            self.payload("Stop", stop_hook_active=True),
            worker_launcher=lambda root: launches.append(root) or True,
        )
        released_at = workforce.database.connection.execute(
            "SELECT available_at FROM outbox_actions WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?",
            (rotation_id,),
        ).fetchone()["available_at"]
        employee_status = workforce.employee_status(role["employee_id"])["status"]
        workforce.close()

        self.assertEqual(postcompact, {"continue": True})
        self.assertEqual(stable["confirmed_from_provisional"], 1)
        self.assertTrue(held_until.startswith("9999-"))
        self.assertFalse(released_at.startswith("9999-"))
        self.assertEqual(employee_status, "DRAINING")
        self.assertEqual(launches_after_postcompact, [])
        self.assertEqual(first_stop["decision"], "block")
        self.assertEqual(launches_after_first_stop, [])
        self.assertEqual(second_stop, {"continue": True})
        self.assertEqual(launches, [self.project.resolve()])

    def test_fallback_root_compaction_after_subagent_stop_is_not_lost_forever(self):
        workforce, role = self.initialize()
        task = workforce.create_task(
            session_id="thread-root",
            objective="Finish delegated work",
            acceptance_criteria=["Result returned"],
        )
        workforce.authorize_subagent_delegation(
            parent_session_id="thread-root",
            turn_id="shared-turn",
            tool_use_id="tool-shared",
            task_id=task["task_id"],
        )
        handle_hook(
            self.payload(
                "SubagentStart",
                turn_id="shared-turn",
                agent_id="agent-shared",
                agent_type="worker",
            )
        )
        handle_hook(
            self.payload(
                "SubagentStop",
                turn_id="shared-turn",
                agent_id="agent-shared",
                agent_type="worker",
            )
        )

        result = handle_hook(
            self.payload("PostCompact", turn_id="shared-turn", trigger="manual")
        )

        self.assertEqual(result, {"continue": True})
        self.assertEqual(workforce.role_status(role["role_id"])["compaction_count"], 1)
        workforce.close()

    def test_auto_mode_launches_worker_and_fallback_injects_actionable_context(self):
        workforce, _ = self.initialize(mode="auto")
        launches = []

        auto = handle_hook(
            self.payload("UserPromptSubmit", prompt="continue"),
            worker_launcher=lambda root: launches.append(root) or True,
        )
        marker_path = self.project / ".agent-workforce" / "project.json"
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
        marker["mode"] = "fallback"
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
        fallback = handle_hook(self.payload("UserPromptSubmit", prompt="continue"))

        self.assertEqual(launches, [self.project.resolve()])
        self.assertIn("hookSpecificOutput", auto)
        context = fallback["hookSpecificOutput"]["additionalContext"]
        self.assertIn("DEGRADED", context)
        self.assertIn("$agent-workforce:manage-agent-workforce", context)
        workforce.close()

    def test_auto_successor_hook_allows_only_its_exact_claim_until_worker_commits(self):
        workforce, role = self.initialize(mode="auto")
        trigger = None
        for number in range(1, 32):
            trigger = workforce.record_compaction(
                session_id="thread-root",
                source_item_id=f"candidate-hook-{number}",
                trigger="auto",
            )
        workforce.request_rotation_continuation(
            session_id="thread-root", rotation_id=trigger["rotation_id"]
        )
        handoff = workforce.prepare_handoff(
            session_id="thread-root", rotation_id=trigger["rotation_id"]
        )
        candidate = workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"], session_id="thread-candidate"
        )
        claim_token = self.rotation_claim_token(workforce, trigger["rotation_id"])
        acceptance = {
            field: handoff[field]
            for field in (
                "handoff_version",
                "handoff_hash",
                "handbook_version",
                "handbook_hash",
                "work_revision",
                "task_set_hash",
            )
        }
        claim_input = self.project / "claim.json"
        claim_input.write_text(
            json.dumps(
                {
                    "claim_token": claim_token,
                    "session_capability": candidate["session_capability"],
                    "acceptance": acceptance,
                }
            ),
            encoding="utf-8",
        )
        outside_input = self.project.parent / f"{self.project.name}-outside-claim.json"
        outside_input.write_text("{}", encoding="utf-8")
        self.addCleanup(lambda: outside_input.unlink(missing_ok=True))
        nested = self.project / "nested"
        nested.mkdir()
        candidate_payload = lambda event, **values: {
            **self.payload(event),
            "session_id": "thread-candidate",
            **values,
        }

        context = handle_hook(
            candidate_payload("SessionStart", source="startup"),
            worker_launcher=lambda root: False,
        )
        claim_body = json.dumps(
            {
                "claim_token": claim_token,
                "session_capability": candidate["session_capability"],
                "acceptance": acceptance,
            },
            separators=(",", ":"),
        )
        safe_claim = handle_hook(
            candidate_payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="candidate-claim-stdin",
                tool_input={
                    "command": (
                        "echo '"
                        + claim_body
                        + "' | "
                        + self.workforce_command(
                            "handoff claim " + trigger["rotation_id"]
                        )
                    )
                },
            )
        )
        denied_input_claim = handle_hook(
            candidate_payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="candidate-claim-input",
                tool_input={
                    "command": self.workforce_command(
                        "handoff claim "
                        + trigger["rotation_id"]
                        + ' --input "'
                        + claim_input.resolve().as_posix()
                        + '"'
                    )
                },
            )
        )
        input_injection_attempts = [
            '"$(Set-Content owned.txt pwned)"',
            '"$env:TEMP\\claim.json"',
            '"%TEMP%\\claim.json"',
            f'"{outside_input.resolve().as_posix()}"',
            f'"{nested.as_posix()}/../claim.json"',
        ]
        reparse_input = self.project / "claim-link.json"
        try:
            reparse_input.symlink_to(claim_input)
        except OSError:
            pass
        else:
            input_injection_attempts.append(f'"{reparse_input.as_posix()}"')
        denied_input_injections = [
            handle_hook(
                candidate_payload(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id=f"candidate-input-injection-{number}",
                    tool_input={
                        "command": self.workforce_command(
                            "handoff claim "
                            + trigger["rotation_id"]
                            + " --input "
                            + input_argument
                        )
                    },
                )
            )
            for number, input_argument in enumerate(input_injection_attempts)
        ]
        with mock.patch(
            "agent_workforce.hooks._path_has_reparse_component",
            return_value=True,
        ):
            denied_mock_reparse = handle_hook(
                candidate_payload(
                    "PreToolUse",
                    tool_name="Bash",
                    tool_use_id="candidate-input-reparse",
                    tool_input={
                        "command": self.workforce_command(
                            "handoff claim "
                            + trigger["rotation_id"]
                            + ' --input "'
                            + claim_input.resolve().as_posix()
                            + '"'
                        )
                    },
                )
            )
        denied_task = handle_hook(
            candidate_payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="candidate-task",
                tool_input={
                    "command": self.workforce_command(
                        "task list --role " + role["role_id"] + " --limit 1000"
                    )
                },
            )
        )
        denied_file_tool = handle_hook(
            candidate_payload(
                "PreToolUse",
                tool_name="apply_patch",
                tool_use_id="candidate-file",
                tool_input={"patch": "unsafe"},
            )
        )

        claimed = workforce.claim_handoff(
            session_id="thread-candidate",
            rotation_id=trigger["rotation_id"],
            claim_token=claim_token,
            session_capability=candidate["session_capability"],
            acceptance=acceptance,
        )
        denied_auto_commit = handle_hook(
            candidate_payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="candidate-commit",
                tool_input={
                    "command": (
                        "echo '"
                        + json.dumps(
                            {"session_capability": claimed["session_capability"]},
                            separators=(",", ":"),
                        )
                        + "' | "
                        + self.workforce_command(
                            "handoff commit " + trigger["rotation_id"]
                        )
                    )
                },
            )
        )

        self.assertIn("Claim-only onboarding", context["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(safe_claim, {})
        self.assertEqual(
            denied_input_claim["hookSpecificOutput"]["permissionDecision"],
            "deny",
        )
        self.assertTrue(
            all(
                result["hookSpecificOutput"]["permissionDecision"] == "deny"
                for result in denied_input_injections
            )
        )
        self.assertEqual(
            denied_mock_reparse["hookSpecificOutput"]["permissionDecision"],
            "deny",
        )
        self.assertEqual(candidate["status"], "PROVISIONING")
        self.assertEqual(denied_task["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(denied_file_tool["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(
            denied_auto_commit["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        workforce.close()

    def test_fallback_prebound_successor_can_commit_only_its_acked_rotation(self):
        workforce, role = self.initialize(mode="fallback")
        trigger = None
        for number in range(1, 32):
            trigger = workforce.record_compaction(
                session_id="thread-root",
                source_item_id=f"fallback-candidate-{number}",
                trigger="auto",
            )
        workforce.request_rotation_continuation(
            session_id="thread-root", rotation_id=trigger["rotation_id"]
        )
        handoff = workforce.prepare_handoff(
            session_id="thread-root", rotation_id=trigger["rotation_id"]
        )
        candidate = workforce.create_successor_candidate(
            rotation_id=trigger["rotation_id"],
            session_id="thread-fallback-new",
        )
        acceptance = {
            field: handoff[field]
            for field in (
                "handoff_version",
                "handoff_hash",
                "handbook_version",
                "handbook_hash",
                "work_revision",
                "task_set_hash",
            )
        }
        claimed = workforce.claim_handoff(
            session_id="thread-fallback-new",
            rotation_id=trigger["rotation_id"],
            claim_token=self.rotation_claim_token(workforce, trigger["rotation_id"]),
            session_capability=candidate["session_capability"],
            acceptance=acceptance,
        )
        candidate_payload = lambda event, **values: {
            **self.payload(event),
            "session_id": "thread-fallback-new",
            **values,
        }
        commit_body = json.dumps(
            {"session_capability": claimed["session_capability"]},
            separators=(",", ":"),
        )
        allowed_commit = handle_hook(
            candidate_payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="fallback-commit-stdin",
                tool_input={
                    "command": (
                        "echo '"
                        + commit_body
                        + "' | "
                        + self.workforce_command(
                            "handoff commit " + trigger["rotation_id"]
                        )
                    )
                },
            )
        )
        denied_bare_commit = handle_hook(
            candidate_payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="fallback-commit-without-stdin",
                tool_input={
                    "command": self.workforce_command(
                        "handoff commit " + trigger["rotation_id"]
                    )
                },
            )
        )
        commit_context = handle_hook(
            candidate_payload("UserPromptSubmit", prompt="finish fallback takeover")
        )
        denied_other_commit = handle_hook(
            candidate_payload(
                "PreToolUse",
                tool_name="Bash",
                tool_use_id="fallback-wrong-commit",
                tool_input={
                    "command": (
                        "echo '"
                        + commit_body
                        + "' | "
                        + self.workforce_command(
                            "handoff commit rot_" + "0" * 32
                        )
                    )
                },
            )
        )

        committed = workforce.commit_handoff(
            trigger["rotation_id"],
            session_id="thread-fallback-new",
            session_capability=claimed["session_capability"],
        )

        self.assertEqual(allowed_commit, {})
        self.assertEqual(
            denied_bare_commit["hookSpecificOutput"]["permissionDecision"],
            "deny",
        )
        self.assertIn(
            "Commit-only fallback recovery",
            commit_context["hookSpecificOutput"]["additionalContext"],
        )
        self.assertEqual(
            denied_other_commit["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(committed["role_id"], role["role_id"])
        self.assertEqual(committed["routing_epoch"], 2)
        workforce.close()

    def test_unverified_auto_mode_never_launches_worker(self):
        workforce = Workforce(self.project)
        initialized = workforce.initialize(mode="auto")
        workforce.register_role(
            alias="builder",
            display_name="Builder",
            handbook={"duties": ["Build"]},
            session_id="thread-root",
        )
        launches = []

        result = handle_hook(
            self.payload("UserPromptSubmit", prompt="continue"),
            worker_launcher=lambda root: launches.append(root) or True,
        )

        self.assertEqual(initialized["auto_gate"], "UNVERIFIED")
        self.assertEqual(launches, [])
        self.assertIn("DEGRADED", result["hookSpecificOutput"]["additionalContext"])
        workforce.close()

    def test_subagent_registration_requires_task_and_stop_retires_registered_employee(self):
        workforce, _ = self.initialize()
        task = workforce.create_task(
            session_id="thread-root",
            objective="Check hooks",
            acceptance_criteria=["Focused test passes"],
        )

        missing_task = handle_hook(
            self.payload("SubagentStart", agent_id="agent-no-task", agent_type="worker")
        )
        registered = handle_hook(
            self.payload(
                "SubagentStart",
                agent_id="agent-with-task",
                agent_type="worker",
                task_id=task["task_id"],
            )
        )
        row = workforce.database.connection.execute(
            """
            SELECT e.* FROM employee_sessions s JOIN employees e ON e.employee_id = s.employee_id
            WHERE s.session_id = 'subagent:agent-with-task'
            """
        ).fetchone()
        stopped = handle_hook(
            self.payload(
                "SubagentStop",
                agent_id="agent-with-task",
                agent_type="worker",
                stop_hook_active=False,
            )
        )

        self.assertIn("parent task gateway", missing_task["hookSpecificOutput"]["additionalContext"])
        self.assertIn(task["task_id"], registered["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(row["kind"], "TEMP_SUBAGENT")
        self.assertEqual(stopped, {"continue": True})
        self.assertEqual(workforce.employee_status(row["employee_id"])["status"], "RETIRED")
        workforce.close()

    def test_official_subagent_payload_uses_pretool_task_gateway_and_never_counts_parent(self):
        workforce, role = self.initialize()
        task = workforce.create_task(
            session_id="thread-root",
            objective="Delegate a bounded review",
            acceptance_criteria=["Subagent reports through the parent"],
        )
        missing = handle_hook(
            self.payload(
                "PreToolUse",
                turn_id="turn-delegate",
                tool_name="Agent",
                tool_use_id="call-missing-task",
                tool_input={"message": "Review this without a gateway"},
            )
        )
        authorized = handle_hook(
            self.payload(
                "PreToolUse",
                turn_id="turn-delegate",
                tool_name="Agent",
                tool_use_id="call-with-task",
                tool_input={"message": f"For {task['task_id']}, review the tests"},
            )
        )
        started = handle_hook(
            self.payload(
                "SubagentStart",
                turn_id="turn-delegate",
                agent_id="agent-official",
                agent_type="worker",
            )
        )
        child_cli = handle_hook(
            self.payload(
                "PreToolUse",
                turn_id="turn-delegate",
                tool_name="Bash",
                tool_use_id="call-child-workforce",
                tool_input={
                    "command": f"python scripts/workforce.py task update {task['task_id']}"
                },
            )
        )
        child_nested_cli = handle_hook(
            self.payload(
                "PreToolUse",
                turn_id="turn-delegate",
                tool_name="functions.exec",
                tool_use_id="call-child-nested-workforce",
                tool_input={
                    "code": (
                        "await tools.exec_command({cmd: 'python scripts/"
                        "workforce.py task list'})"
                    )
                },
            )
        )
        child_freeform_cli = handle_hook(
            self.payload(
                "PreToolUse",
                turn_id="turn-delegate",
                tool_name="functions.exec",
                tool_use_id="call-child-freeform-workforce",
                tool_input="python scripts/workforce.py task list",
            )
        )
        root_compacted = handle_hook(
            self.payload(
                "PostCompact",
                turn_id="turn-root-while-child-active",
                trigger="manual",
            )
        )
        compacted = handle_hook(
            self.payload(
                "PostCompact",
                turn_id="turn-delegate",
                trigger="auto",
            )
        )
        stopped = handle_hook(
            self.payload(
                "SubagentStop",
                turn_id="turn-delegate",
                agent_id="agent-official",
                agent_type="worker",
            )
        )
        parent_update = workforce.update_task(
            session_id="thread-root",
            task_id=task["task_id"],
            expected_version=1,
            checkpoint="Child result returned through the parent gateway",
        )

        self.assertEqual(
            missing["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(authorized, {})
        self.assertIn(task["task_id"], started["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(
            child_cli["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(
            child_nested_cli["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(
            child_freeform_cli["hookSpecificOutput"]["permissionDecision"], "deny"
        )
        self.assertEqual(root_compacted, {"continue": True})
        self.assertEqual(compacted, {"continue": True})
        self.assertEqual(stopped, {"continue": True})
        self.assertEqual(parent_update["version"], 2)
        self.assertEqual(workforce.role_status(role["role_id"])["compaction_count"], 1)
        run = workforce.database.connection.execute(
            "SELECT * FROM subagent_runs WHERE agent_id = 'agent-official'"
        ).fetchone()
        self.assertEqual(run["task_id"], task["task_id"])
        self.assertEqual(run["status"], "CLOSED")
        self.assertEqual(workforce.employee_status(run["employee_id"])["status"], "RETIRED")
        workforce.close()

    def test_sessionend_is_advisory_and_kicks_auto_worker(self):
        workforce, _ = self.initialize(mode="auto")
        launches = []

        result = handle_hook(
            self.payload("SessionEnd", reason="other"),
            worker_launcher=lambda root: launches.append(root) or True,
        )

        self.assertEqual(result, {})
        self.assertEqual(launches, [self.project.resolve()])
        workforce.close()


if __name__ == "__main__":
    unittest.main()
