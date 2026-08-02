from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from .service import Workforce, WorkforceError


WorkerLauncher = Callable[[Path], bool]
_CANONICAL_TASK_ID = re.compile(r"^task_[0-9a-f]{32}$")
_CANONICAL_TASK_REF = re.compile(r"(?<![0-9a-f])task_[0-9a-f]{32}(?![0-9a-f])")


def find_project_root(start: str | Path) -> Path | None:
    """Return the nearest initialized workforce root without creating anything."""

    try:
        candidate = Path(start).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    if candidate.is_file():
        candidate = candidate.parent
    for directory in (candidate, *candidate.parents):
        state = directory / ".agent-workforce"
        if (state / "project.json").is_file() and (state / "workforce.sqlite3").is_file():
            return directory
    return None


def launch_worker(project_root: Path) -> bool:
    """Start the short-lived coordinator without a console window when available."""

    plugin_root = Path(__file__).resolve().parents[2]
    worker = plugin_root / "scripts" / "workforce_worker.py"
    if not worker.is_file():
        return False
    command = [sys.executable, str(worker), "--project", str(project_root)]
    options: dict[str, Any] = {
        "cwd": str(project_root),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
    else:
        options["start_new_session"] = True
    try:
        subprocess.Popen(command, **options)
    except (OSError, ValueError):
        return False
    return True


def _event_name(payload: dict[str, Any]) -> str:
    value = payload.get("hook_event_name") or payload.get("hookEventName")
    return value if isinstance(value, str) else ""


def _session_id(payload: dict[str, Any]) -> str | None:
    value = payload.get("session_id") or payload.get("thread_id")
    return value if isinstance(value, str) and value.strip() else None


def _mode(workforce: Workforce) -> str:
    marker_path = workforce.state_root / "project.json"
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return "fallback"
    return (
        "auto"
        if marker.get("mode") == "auto" and marker.get("auto_gate") == "READY"
        else "fallback"
    )


def _binding(workforce: Workforce, session_id: str | None) -> dict[str, Any] | None:
    if not session_id or workforce.database is None:
        return None
    row = workforce.database.connection.execute(
        """
        SELECT s.session_id, s.parent_session_id, s.status AS session_status,
               e.employee_id, e.role_id, e.kind, e.status AS employee_status,
               e.routing_epoch AS employee_epoch, e.compaction_count,
               r.alias, r.status AS role_status, r.active_employee_id,
               r.routing_epoch AS role_epoch
        FROM employee_sessions s
        JOIN employees e ON e.employee_id = s.employee_id
        JOIN roles r ON r.role_id = e.role_id
        WHERE s.session_id = ?
        """,
        (session_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def _rotation(workforce: Workforce, binding: dict[str, Any]) -> dict[str, Any] | None:
    row = workforce.database.connection.execute(
        """
        SELECT rotation_id, status FROM rotations
        WHERE from_employee_id = ? OR successor_employee_id = ?
        ORDER BY created_at DESC LIMIT 1
        """,
        (binding["employee_id"], binding["employee_id"]),
    ).fetchone()
    return dict(row) if row is not None else None


def _is_current_root(binding: dict[str, Any] | None) -> bool:
    return bool(
        binding
        and binding["kind"] == "ROOT"
        and binding["session_status"] == "ACTIVE"
        and binding["employee_status"] == "ACTIVE"
        and binding["role_status"] == "ACTIVE"
        and binding["active_employee_id"] == binding["employee_id"]
        and binding["role_epoch"] == binding["employee_epoch"]
    )


def _context(
    workforce: Workforce,
    binding: dict[str, Any] | None,
    *,
    degraded: bool,
) -> str:
    lines = ["Agent Workforce lifecycle check:"]
    if degraded:
        lines.append(
            "- Mode is DEGRADED (Skill/Hook fallback). Call $manage-agent-workforce reconcile; "
            "persist every action and do not assume another task was awakened."
        )
    else:
        lines.append(
            "- The coordinator was requested. Use $manage-agent-workforce for all durable "
            "task, message, and handoff state."
        )
    if binding is None:
        lines.append(
            "- This task is not bound to an employee. Register or claim its role with "
            "$manage-agent-workforce before durable work."
        )
        return "\n".join(lines)

    lines.append(
        f"- Bound role_id={binding['role_id']} employee_id={binding['employee_id']} "
        f"routing_epoch={binding['employee_epoch']} status={binding['employee_status']}."
    )
    if binding["kind"] == "TEMP_SUBAGENT":
        lines.append(
            "- This is a temporary subagent. Work only through the parent task gateway; "
            "do not inherit the permanent role or count context compactions."
        )
        return "\n".join(lines)

    pending_count = workforce.database.connection.execute(
        """
        SELECT COUNT(*) FROM message_deliveries
        WHERE recipient_role_id = ? AND status = 'QUEUED'
        """,
        (binding["role_id"],),
    ).fetchone()[0]
    if pending_count:
        lines.append(
            f"- {pending_count} message(s) are queued. Run $manage-agent-workforce message receive."
        )
    rotation = _rotation(workforce, binding)
    if binding["employee_status"] == "DRAINING" and rotation:
        lines.append(
            f"- Rotation {rotation['rotation_id']} is {rotation['status']}. Stop new work and run "
            f"$manage-agent-workforce handoff prepare {rotation['rotation_id']}."
        )
    elif not _is_current_root(binding):
        active_session = workforce.database.connection.execute(
            """
            SELECT s.session_id FROM roles r
            LEFT JOIN employee_sessions s
              ON s.employee_id = r.active_employee_id AND s.status = 'ACTIVE'
            WHERE r.role_id = ?
            """,
            (binding["role_id"],),
        ).fetchone()
        successor = active_session["session_id"] if active_session else None
        suffix = f" Current holder task: {successor}." if successor else ""
        lines.append(
            "- STALE_EMPLOYEE: this employee no longer owns the routing epoch. Do not mutate "
            f"tasks, send messages, or ACK deliveries.{suffix}"
        )
    return "\n".join(lines)


def _context_output(event: str, context: str) -> dict[str, Any]:
    return {
        "continue": True,
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": context,
        },
    }


def _kick(mode: str, root: Path, launcher: WorkerLauncher) -> bool:
    if mode != "auto":
        return False
    try:
        return bool(launcher(root))
    except Exception:
        return False


def _postcompact(
    workforce: Workforce,
    payload: dict[str, Any],
    binding: dict[str, Any] | None,
    *,
    mode: str,
) -> dict[str, Any]:
    trigger = payload.get("trigger")
    turn_id = payload.get("turn_id")
    if trigger not in {"manual", "auto"} or not isinstance(turn_id, str) or not turn_id:
        return {"continue": True}
    # The Hook event is recorded provisionally so the current root sees DRAINING
    # before its Stop event. In automatic mode the worker later associates this
    # row with a stable contextCompaction.id from App Server history.
    session_id = _session_id(payload)
    if session_id and workforce.is_subagent_turn(
        parent_session_id=session_id, turn_id=turn_id
    ):
        return {"continue": True}
    if not binding or binding["kind"] != "ROOT" or not _is_current_root(binding):
        return {"continue": True}
    workforce.record_compaction(
        session_id=binding["session_id"],
        provisional_key=f"hook:{binding['session_id']}:{turn_id}:{trigger}",
        trigger=trigger,
    )
    return {"continue": True}


def _pretool(workforce: Workforce, payload: dict[str, Any], binding: dict[str, Any] | None) -> dict[str, Any]:
    if binding is None or binding["kind"] == "TEMP_SUBAGENT":
        return {}
    tool_name = payload.get("tool_name")
    command = ""
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, str):
        encoded_tool_input = tool_input
    else:
        try:
            encoded_tool_input = json.dumps(
                tool_input, ensure_ascii=False, sort_keys=True
            )
        except (TypeError, ValueError, RecursionError):
            encoded_tool_input = ""
    if isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str):
        command = tool_input["command"].lower()
    if _is_current_root(binding):
        if isinstance(tool_name, str) and tool_name.casefold() in {"agent", "spawn_agent"}:
            tool_input = payload.get("tool_input")
            encoded = json.dumps(tool_input, ensure_ascii=False) if isinstance(tool_input, dict) else ""
            task_ids = sorted(set(_CANONICAL_TASK_REF.findall(encoded)))
            if len(task_ids) != 1:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": (
                            "Agent Workforce requires exactly one canonical task_id in every "
                            "spawn_agent request so the temporary employee can use the parent task gateway."
                        ),
                    }
                }
            turn_id = payload.get("turn_id")
            tool_use_id = payload.get("tool_use_id")
            if not isinstance(turn_id, str) or not isinstance(tool_use_id, str):
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": "Agent Workforce cannot authorize a subagent without turn/tool IDs.",
                    }
                }
            try:
                workforce.authorize_subagent_delegation(
                    parent_session_id=binding["session_id"],
                    turn_id=turn_id,
                    tool_use_id=tool_use_id,
                    task_id=task_ids[0],
                )
            except WorkforceError as exc:
                return {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": f"Agent Workforce delegation rejected: {exc.code}.",
                    }
                }
        turn_id = payload.get("turn_id")
        if (
            isinstance(turn_id, str)
            and any(
                marker in encoded_tool_input.casefold()
                for marker in ("workforce.py", "agent_workforce", "agent-workforce")
            )
            and workforce.is_subagent_turn(
                parent_session_id=binding["session_id"], turn_id=turn_id
            )
        ):
            return {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": (
                        "Agent Workforce temporary subagents cannot invoke the workforce CLI "
                        "under their parent's root identity. Return results through the parent "
                        "task gateway."
                    ),
                }
            }
        return {}
    if (
        binding["employee_status"] == "DRAINING"
        and "workforce" in command
        and (
            ("handoff" in command and "prepare" in command)
            or ("task" in command and "update" in command)
        )
    ):
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "STALE_EMPLOYEE: this employee does not hold the current routing epoch. "
                "Only the explicit Agent Workforce handoff preparation command is allowed while draining."
            ),
        }
    }


def _stop(workforce: Workforce, payload: dict[str, Any], binding: dict[str, Any] | None) -> dict[str, Any]:
    if payload.get("stop_hook_active") is True:
        if binding and binding["kind"] == "ROOT" and binding["employee_status"] == "DRAINING":
            workforce.release_rotation_continuation(session_id=binding["session_id"])
        return {"continue": True}
    if binding and binding["kind"] == "ROOT" and binding["employee_status"] == "DRAINING":
        rotation = _rotation(workforce, binding)
        if rotation and rotation["status"] in {"PREPARING", "HANDOFF_READY"}:
            return {
                "decision": "block",
                "reason": (
                    "Complete exactly one durable continuation: first update every unfinished "
                    "task checkpoint, next action, artifacts, and verification; then call "
                    f"$manage-agent-workforce handoff prepare {rotation['rotation_id']} with "
                    "structured decisions, assumptions, blockers, and risks. Allow the turn to "
                    "end after that; do not start new work."
                ),
            }
    return {"continue": True}


def _subagent_start(workforce: Workforce, payload: dict[str, Any]) -> dict[str, Any]:
    parent_session_id = _session_id(payload)
    subagent_id = payload.get("agent_id")
    if not isinstance(subagent_id, str) or not subagent_id.strip():
        return {"continue": True}
    turn_id = payload.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id:
        turn_id = f"legacy:{subagent_id}"
    legacy_task_id = payload.get("task_id")
    if not isinstance(legacy_task_id, str) or not _CANONICAL_TASK_ID.fullmatch(legacy_task_id):
        legacy_task_id = None
    run = workforce.start_subagent_run(
        parent_session_id=parent_session_id or "",
        turn_id=turn_id,
        agent_id=subagent_id,
        task_id=legacy_task_id,
    )
    task_id = run.get("task_id")
    if not task_id:
        return _context_output(
            "SubagentStart",
            "Agent Workforce recorded this subagent as unbound because its parent spawn was not "
            "authorized with one canonical task_id. Do not perform durable work or inherit the "
            "permanent role; return control to the parent task gateway.",
        )
    registered = workforce.register_temporary_employee(
        parent_session_id=parent_session_id or "",
        subagent_id=subagent_id,
        task_id=task_id,
    )
    workforce.attach_subagent_employee(
        run_id=run["run_id"], employee_id=registered["employee_id"]
    )
    return _context_output(
        "SubagentStart",
        f"Agent Workforce temporary employee {registered['employee_id']} is registered for "
        f"task {task_id}. Use the parent task gateway for communication; do not inherit role "
        "ownership, and do not count this subagent's context compactions.",
    )


def _subagent_stop(workforce: Workforce, payload: dict[str, Any]) -> dict[str, Any]:
    subagent_id = payload.get("agent_id")
    if isinstance(subagent_id, str) and subagent_id.strip():
        workforce.close_subagent_run(agent_id=subagent_id)
        try:
            workforce.retire_temporary_employee(subagent_id=subagent_id)
        except WorkforceError as exc:
            if exc.code != "EMPLOYEE_NOT_FOUND":
                raise
    return {"continue": True}


def handle_hook(
    payload: dict[str, Any],
    *,
    cwd: str | Path | None = None,
    worker_launcher: WorkerLauncher | None = None,
) -> dict[str, Any]:
    """Handle one Codex hook payload and return one wire-compatible JSON object."""

    if not isinstance(payload, dict):
        return {"continue": True}
    event = _event_name(payload)
    start = cwd if cwd is not None else payload.get("cwd", os.getcwd())
    root = find_project_root(start)
    if root is None:
        if event in {"SessionEnd", "PreToolUse"}:
            return {}
        return {"continue": True}

    workforce = Workforce(root)
    launcher = worker_launcher or launch_worker
    try:
        mode = _mode(workforce)
        session_id = _session_id(payload)
        binding = _binding(workforce, session_id)

        if event == "PostCompact":
            result = _postcompact(workforce, payload, binding, mode=mode)
            binding = _binding(workforce, session_id)
            if not binding or binding["employee_status"] != "DRAINING":
                _kick(mode, root, launcher)
            return result
        if event == "PreToolUse":
            return _pretool(workforce, payload, binding)
        if event == "SubagentStart":
            result = _subagent_start(workforce, payload)
            _kick(mode, root, launcher)
            return result
        if event == "SubagentStop":
            result = _subagent_stop(workforce, payload)
            _kick(mode, root, launcher)
            return result
        if event == "SessionEnd":
            _kick(mode, root, launcher)
            return {}

        if event in {"SessionStart", "UserPromptSubmit", "Stop"}:
            workforce.reconcile()
            binding = _binding(workforce, session_id)
            if event == "Stop":
                result = _stop(workforce, payload, binding)
                if result.get("decision") != "block":
                    _kick(mode, root, launcher)
                return result
            worker_started = _kick(mode, root, launcher)
            context = _context(
                workforce,
                binding,
                degraded=mode != "auto" or not worker_started,
            )
            return _context_output(event, context)
        return {}
    except WorkforceError as exc:
        if exc.code in {"UNBOUND_SESSION", "STALE_EMPLOYEE", "EMPLOYEE_NOT_FOUND"}:
            return {} if event == "PreToolUse" else {"continue": True}
        result = {
            "systemMessage": f"Agent Workforce hook deferred: {exc.code}. Run doctor and reconcile."
        }
        if event != "PreToolUse":
            result["continue"] = True
        return result
    except Exception:
        result = {
            "systemMessage": "Agent Workforce hook deferred unexpectedly. Run doctor and reconcile."
        }
        if event != "PreToolUse":
            result["continue"] = True
        return result
    finally:
        workforce.close()
