import json
import tempfile
import unittest
from pathlib import Path

from agent_workforce.hooks import find_project_root, handle_hook
from agent_workforce.service import Workforce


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
        self.assertIn("$manage-agent-workforce", context)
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
        workforce, _ = self.initialize()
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

        self.assertEqual(first_stop["decision"], "block")
        self.assertIn(trigger["rotation_id"], first_stop["reason"])
        self.assertIn("handoff prepare", first_stop["reason"])
        self.assertEqual(second_stop, {"continue": True})
        specific = pretool["hookSpecificOutput"]
        self.assertEqual(specific["hookEventName"], "PreToolUse")
        self.assertEqual(specific["permissionDecision"], "deny")
        self.assertIn("STALE_EMPLOYEE", specific["permissionDecisionReason"])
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
        self.assertIn("$manage-agent-workforce", context)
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
        self.assertEqual(compacted, {"continue": True})
        self.assertEqual(stopped, {"continue": True})
        self.assertEqual(workforce.role_status(role["role_id"])["compaction_count"], 0)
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
