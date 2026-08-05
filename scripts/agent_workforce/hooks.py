from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

from .service import Workforce, WorkforceError, new_id, utc_now


WorkerLauncher = Callable[[Path], bool]
_CANONICAL_TASK_ID = re.compile(r"^task_[0-9a-f]{32}$")
_CANONICAL_TASK_REF = re.compile(r"(?<![0-9a-f])task_[0-9a-f]{32}(?![0-9a-f])")
_CANONICAL_ROTATION_ID = re.compile(r"^rot_[0-9a-f]{32}$")
_CANONICAL_ROLE_ID = re.compile(r"^role_[0-9a-f]{32}$")
_CANONICAL_SLOT_ID = re.compile(r"^slot_[0-9a-f]{32}$")
_JS_CMD_LITERAL = re.compile(
    r"(?:[\"']?cmd[\"']?)\s*:\s*(?P<quote>[\"'])(?P<body>(?:\\.|(?!\1).)*)\1",
    re.DOTALL,
)
_BUNDLED_WORKFORCE_SCRIPT = Path(__file__).resolve().parents[1] / "workforce.py"
_APPLY_PATCH_PATH = re.compile(
    r"^\*\*\* (?:Add|Update|Delete) File:\s*(?P<path>.+?)\s*$", re.MULTILINE
)
_APPLY_PATCH_MOVE_PATH = re.compile(r"^\*\*\* Move to:\s*(?P<path>.+?)\s*$", re.MULTILINE)
_GIT_READ_ONLY_COMMANDS = {
    "annotate",
    "blame",
    "cat-file",
    "diff",
    "diff-tree",
    "for-each-ref",
    "grep",
    "log",
    "ls-files",
    "ls-remote",
    "ls-tree",
    "merge-base",
    "name-rev",
    "rev-list",
    "rev-parse",
    "shortlog",
    "show",
    "show-ref",
    "status",
    "version",
    "whatchanged",
}
_POWERSHELL_SINGLE_TARGET_COMMANDS = {
    "add-content": ("-literalpath", "-path"),
    "clear-content": ("-literalpath", "-path"),
    "mkdir": ("-literalpath", "-path"),
    "md": ("-literalpath", "-path"),
    "new-item": ("-literalpath", "-path"),
    "out-file": ("-literalpath", "-filepath"),
    "remove-item": ("-literalpath", "-path"),
    "set-content": ("-literalpath", "-path"),
    "touch": (),
    "rm": ("-literalpath", "-path"),
    "del": ("-literalpath", "-path"),
}
_POWERSHELL_TWO_TARGET_COMMANDS = {
    "copy-item": (("-literalpath", "-path"), ("-destination",)),
    "move-item": (("-literalpath", "-path"), ("-destination",)),
    "cp": ((), ()),
    "mv": ((), ()),
}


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


def _provisioning_rotation(
    workforce: Workforce, binding: dict[str, Any] | None
) -> dict[str, Any] | None:
    if not binding or not (
        binding["kind"] == "ROOT"
        and binding["employee_status"] == "PROVISIONING"
        and binding["session_status"] == "STARTING"
        and binding["role_status"] == "ROTATING"
    ):
        return None
    row = workforce.database.connection.execute(
        """
        SELECT rotation.rotation_id, rotation.status, rotation.successor_employee_id
        FROM rotations AS rotation
        JOIN employees AS employee
          ON employee.role_id = rotation.role_id
         AND employee.generation_no = rotation.successor_generation_no
        JOIN employee_sessions AS session
          ON session.employee_id = employee.employee_id
        WHERE employee.employee_id = ? AND session.session_id = ?
          AND employee.routing_epoch = rotation.expected_routing_epoch + 1
          AND employee.status = 'PROVISIONING' AND employee.kind = 'ROOT'
          AND session.status = 'STARTING'
          AND session.claim_token_hash = rotation.claim_token_hash
          AND rotation.status IN ('HANDOFF_READY', 'SUCCESSOR_STARTED', 'ACKED')
        ORDER BY rotation.created_at DESC LIMIT 1
        """,
        (binding["employee_id"], binding["session_id"]),
    ).fetchone()
    return dict(row) if row is not None else None


def _provisioning_organization_slot(
    workforce: Workforce, binding: dict[str, Any] | None
) -> str | None:
    if not binding or not (
        binding["kind"] == "ROOT"
        and binding["employee_status"] == "PROVISIONING"
        and binding["session_status"] == "STARTING"
        and binding["role_status"] == "PAUSED"
        and binding["active_employee_id"] is None
    ):
        return None
    row = workforce.database.connection.execute(
        """
        SELECT slot.slot_id
        FROM organization_slots AS slot
        JOIN organization_onboarding_jobs AS job ON job.slot_id = slot.slot_id
        WHERE slot.role_id = ? AND slot.status = 'PROVISIONING'
          AND job.status = 'PROVISIONING'
          AND job.candidate_employee_id = ? AND job.candidate_session_id = ?
        """,
        (binding["role_id"], binding["employee_id"], binding["session_id"]),
    ).fetchone()
    return row["slot_id"] if row is not None else None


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
            "- Mode is DEGRADED (Skill/Hook fallback). Call $agent-workforce:manage-agent-workforce reconcile; "
            "persist every action and do not assume another task was awakened."
        )
    else:
        lines.append(
            "- The coordinator was requested. Use $agent-workforce:manage-agent-workforce for all durable "
            "task, message, and handoff state."
        )
    if binding is None:
        lines.append(
            "- This task is not bound to an employee. Register or claim its role with "
            "$agent-workforce:manage-agent-workforce before durable work."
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

    provisioning_slot = _provisioning_organization_slot(workforce, binding)
    if provisioning_slot is not None:
        lines.append(
            f"- Claim-only organization onboarding for slot {provisioning_slot}. Run only its "
            "exact `role claim-template` command through ephemeral stdin; do no task, message, "
            "file, Git, or role work until the slot becomes ACTIVE."
        )
        return "\n".join(lines)

    provisioning_rotation = _provisioning_rotation(workforce, binding)
    if provisioning_rotation is not None:
        if (
            degraded
            and provisioning_rotation["status"] == "ACKED"
            and provisioning_rotation["successor_employee_id"] == binding["employee_id"]
        ):
            lines.append(
                f"- Commit-only fallback recovery for rotation {provisioning_rotation['rotation_id']}. "
                f"Run only `handoff commit {provisioning_rotation['rotation_id']}`, then reconcile "
                "and check role status. Do no task, message, file, or role work before commit."
            )
        else:
            lines.append(
                f"- Claim-only onboarding for rotation {provisioning_rotation['rotation_id']}. "
                "Read the sealed handoff, run only its exact `handoff claim` command, and do no "
                "task, message, file, or role work until the routing switch commits."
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
            f"- {pending_count} message(s) are queued. Run $agent-workforce:manage-agent-workforce message receive."
        )
    rotation = _rotation(workforce, binding)
    if binding["employee_status"] == "DRAINING" and rotation:
        lines.append(
            f"- Rotation {rotation['rotation_id']} is {rotation['status']}. Stop new work and run "
            f"$agent-workforce:manage-agent-workforce handoff prepare {rotation['rotation_id']}."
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


def _unquote_shell_token(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        return token[1:-1]
    return token


def _input_path_token(token: str) -> str | None:
    """Return a literal path token with no shell expansion syntax."""

    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        value = token[1:-1]
    elif "'" in token or '"' in token:
        return None
    else:
        value = token
    if not value or any(
        not (character.isalnum() or character in " ._-/\\:")
        for character in value
    ):
        return None
    return value


def _path_has_reparse_component(path: Path, *, project_root: Path) -> bool:
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    current = path
    while True:
        try:
            details = os.lstat(current)
        except OSError:
            return True
        if stat.S_ISLNK(details.st_mode) or (
            getattr(details, "st_file_attributes", 0) & reparse_flag
        ):
            return True
        if current == project_root:
            return False
        parent = current.parent
        if parent == current:
            return True
        current = parent


def _safe_project_input_path(token: str, *, project_root: Path) -> bool:
    value = _input_path_token(token)
    if value is None:
        return False
    try:
        supplied = Path(value)
        if not supplied.is_absolute() or ".." in supplied.parts:
            return False
        canonical_root = project_root.resolve(strict=True)
        canonical_input = supplied.resolve(strict=True)
        if supplied != canonical_input or not canonical_input.is_file():
            return False
        canonical_input.relative_to(canonical_root)
    except (OSError, RuntimeError, ValueError):
        return False
    return not _path_has_reparse_component(
        canonical_input,
        project_root=canonical_root,
    )


def _shell_tokens(command: str) -> list[str] | None:
    if (
        not command
        or len(command) > 100_000
        or "\x00" in command
        or "\r" in command
        or "\n" in command
        or "`" in command
    ):
        return None
    try:
        lexer = shlex.shlex(
            command,
            posix=False,
            punctuation_chars="|&;<>()",
        )
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    except ValueError:
        return None


def _json_stdin_prefix(tokens: list[str]) -> bool:
    if len(tokens) != 2 or tokens[0].casefold() not in {"echo", "write-output"}:
        return False
    literal = tokens[1]
    # PowerShell expands $(), ${name}, and $name inside double quotes before
    # invoking the workforce CLI. Only its single-quoted literal form is safe.
    if len(literal) < 2 or literal[0] != "'" or literal[-1] != "'":
        return False
    try:
        raw_body = literal[1:-1]
        # cmd.exe ignores PowerShell single-quote semantics. Reject its
        # expansion, escape, control, redirection, and grouping characters so
        # the same accepted command cannot be reinterpreted by another shell.
        if any(character in raw_body for character in "%!^&|<>()"):
            return False
        body = raw_body.replace("''", "'")
        return isinstance(body, str) and isinstance(json.loads(body), dict)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False


def _parse_workforce_shell_command(
    command: str,
    *,
    project_root: Path,
) -> tuple[bool, list[str], bool] | None:
    tokens = _shell_tokens(command)
    if not tokens:
        return None
    punctuation = {"|", "&", ";", "<", ">", "(", ")"}
    if any(token != "|" and set(token) <= punctuation for token in tokens):
        return None
    if tokens.count("|") > 1:
        return None
    if "|" in tokens:
        pipe_at = tokens.index("|")
        prefix = tokens[:pipe_at]
        tail = tokens[pipe_at + 1 :]
        if not _json_stdin_prefix(prefix):
            return None
    else:
        prefix = []
        tail = tokens

    raw_tail = tail
    tail = [_unquote_shell_token(token) for token in raw_tail]
    if not tail:
        return None
    try:
        executable_value = _input_path_token(raw_tail[0])
        if executable_value is None or executable_value != tail[0]:
            return None
        executable_path = Path(executable_value)
        if not executable_path.is_absolute():
            return None
        if executable_path.resolve(strict=False) != Path(sys.executable).resolve():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    cursor = 1
    if tail[cursor : cursor + 2] == ["-X", "utf8"]:
        cursor += 2
    if cursor >= len(tail):
        return None
    script_token = _input_path_token(raw_tail[cursor])
    if script_token is None or script_token != tail[cursor]:
        return None
    try:
        script_path = Path(script_token)
        if not script_path.is_absolute():
            return None
        if script_path.resolve(strict=False) != _BUNDLED_WORKFORCE_SCRIPT.resolve():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    cursor += 1
    if tail[cursor : cursor + 1] != ["--project-root"]:
        return None
    if cursor + 1 >= len(tail) or not tail[cursor + 1]:
        return None
    try:
        supplied_root_value = _input_path_token(raw_tail[cursor + 1])
        if supplied_root_value is None or supplied_root_value != tail[cursor + 1]:
            return None
        supplied_root = Path(supplied_root_value)
        if not supplied_root.is_absolute():
            return None
        if supplied_root.resolve(strict=False) != project_root.resolve():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    cursor += 2
    remaining = tail[cursor:]
    input_path = False
    if len(remaining) >= 2 and remaining[-2] == "--input":
        raw_input_token = raw_tail[-1]
        if not _safe_project_input_path(raw_input_token, project_root=project_root):
            return None
        input_path = True
        remaining = remaining[:-2]
    return bool(prefix), remaining, input_path


def _safe_draining_shell_command(
    command: str, *, role_id: str, project_root: Path
) -> bool:
    """Accept one fenced workforce checkpoint/prepare command and nothing else."""

    parsed = _parse_workforce_shell_command(command, project_root=project_root)
    if parsed is None:
        return False
    has_stdin, remaining, input_path = parsed
    if remaining[:2] == ["task", "update"]:
        allowed = len(remaining) == 3 and bool(_CANONICAL_TASK_ID.fullmatch(remaining[2]))
        return allowed and ((has_stdin and not input_path) or (not has_stdin and input_path))
    if remaining[:2] == ["handoff", "prepare"]:
        allowed = len(remaining) == 3 and bool(
            _CANONICAL_ROTATION_ID.fullmatch(remaining[2])
        )
        return allowed and not (has_stdin and input_path)
    if remaining[:2] == ["task", "list"]:
        base = ["task", "list", "--role", role_id, "--limit", "1000"]
        paged = (
            len(remaining) == len(base) + 2
            and remaining[: len(base)] == base
            and remaining[len(base)] == "--after"
            and _CANONICAL_TASK_ID.fullmatch(remaining[-1]) is not None
        )
        return (
            not has_stdin
            and not input_path
            and (remaining == base or paged)
            and _CANONICAL_ROLE_ID.fullmatch(role_id) is not None
        )
    if remaining[:2] == ["role", "status"]:
        return (
            not has_stdin
            and not input_path
            and remaining == ["role", "status", role_id]
            and _CANONICAL_ROLE_ID.fullmatch(role_id) is not None
        )
    return False


def _safe_provisioning_claim_shell_command(
    command: str, *, rotation_id: str, project_root: Path
) -> bool:
    parsed = _parse_workforce_shell_command(command, project_root=project_root)
    if parsed is None:
        return False
    has_stdin, remaining, input_path = parsed
    return (
        remaining == ["handoff", "claim", rotation_id]
        and _CANONICAL_ROTATION_ID.fullmatch(rotation_id) is not None
        and has_stdin
        and not input_path
    )


def _safe_provisioning_commit_shell_command(
    command: str, *, rotation_id: str, project_root: Path
) -> bool:
    parsed = _parse_workforce_shell_command(command, project_root=project_root)
    if parsed is None:
        return False
    has_stdin, remaining, input_path = parsed
    return (
        remaining == ["handoff", "commit", rotation_id]
        and _CANONICAL_ROTATION_ID.fullmatch(rotation_id) is not None
        and has_stdin
        and not input_path
    )


def _safe_organization_claim_shell_command(
    command: str, *, slot_id: str, project_root: Path
) -> bool:
    parsed = _parse_workforce_shell_command(command, project_root=project_root)
    if parsed is None:
        return False
    has_stdin, remaining, input_path = parsed
    return (
        remaining == ["role", "claim-template", slot_id]
        and _CANONICAL_SLOT_ID.fullmatch(slot_id) is not None
        and has_stdin
        and not input_path
    )


def _single_exec_argument(source: str) -> tuple[str, int, int] | None:
    match = re.search(r"\btools\.exec_command\s*\(", source)
    if match is None or "`" in source:
        return None
    start = match.end()
    depth = 1
    quote: str | None = None
    escaped = False
    for index in range(start, len(source)):
        character = source[index]
        if quote is not None:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == quote:
                quote = None
            continue
        if character in {"'", '"'}:
            quote = character
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return source[start:index], match.start(), index + 1
    return None


def _fenced_workforce_action_allowed(
    payload: dict[str, Any], *, command_allowed: Callable[[str], bool]
) -> bool:
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict) and isinstance(tool_input.get("command"), str):
        if set(tool_input) != {"command"}:
            return False
        return command_allowed(tool_input["command"])
    source = tool_input.get("code") if isinstance(tool_input, dict) else tool_input
    if not isinstance(source, str):
        return False
    tool_calls = re.findall(r"\btools\.([A-Za-z_]\w*)\s*\(", source)
    if not tool_calls:
        return command_allowed(source)
    if tool_calls != ["exec_command"]:
        return False
    extracted = _single_exec_argument(source)
    if extracted is None:
        return False
    argument, call_start, call_end = extracted
    prefix = source[:call_start]
    suffix = source[call_end:]
    assigned = re.fullmatch(
        r"\s*const\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*await\s*",
        prefix,
    )
    if assigned is not None:
        variable = re.escape(assigned.group(1))
        if re.fullmatch(
            rf"\s*;\s*text\(\s*{variable}(?:\.output)?\s*\)\s*;?\s*",
            suffix,
        ) is None:
            return False
    elif re.fullmatch(r"\s*await\s*", prefix) is not None:
        if re.fullmatch(r"\s*;?\s*", suffix) is None:
            return False
    else:
        return False
    if not argument.lstrip().startswith("{") or not argument.rstrip().endswith("}"):
        return False
    matches = list(_JS_CMD_LITERAL.finditer(argument))
    if len(matches) != 1:
        return False
    # The argument object contains exactly one direct cmd property and nothing else.
    if not re.fullmatch(r"\s*\{\s*", argument[: matches[0].start()]):
        return False
    if re.fullmatch(r"\s*\}\s*", argument[matches[0].end() :]) is None:
        return False
    literal = matches[0].group("quote") + matches[0].group("body") + matches[0].group("quote")
    try:
        command = ast.literal_eval(literal)
    except (SyntaxError, ValueError):
        return False
    return isinstance(command, str) and command_allowed(command)


def _draining_workforce_action_allowed(
    payload: dict[str, Any], *, role_id: str, project_root: Path
) -> bool:
    return _fenced_workforce_action_allowed(
        payload,
        command_allowed=lambda command: _safe_draining_shell_command(
            command, role_id=role_id, project_root=project_root
        ),
    )


def _provisioning_claim_allowed(
    payload: dict[str, Any], *, rotation_id: str, project_root: Path
) -> bool:
    return _fenced_workforce_action_allowed(
        payload,
        command_allowed=lambda command: _safe_provisioning_claim_shell_command(
            command, rotation_id=rotation_id, project_root=project_root
        ),
    )


def _provisioning_commit_allowed(
    payload: dict[str, Any], *, rotation_id: str, project_root: Path
) -> bool:
    return _fenced_workforce_action_allowed(
        payload,
        command_allowed=lambda command: _safe_provisioning_commit_shell_command(
            command, rotation_id=rotation_id, project_root=project_root
        ),
    )


def _organization_claim_allowed(
    payload: dict[str, Any], *, slot_id: str, project_root: Path
) -> bool:
    return _fenced_workforce_action_allowed(
        payload,
        command_allowed=lambda command: _safe_organization_claim_shell_command(
            command, slot_id=slot_id, project_root=project_root
        ),
    )


def _device_claim_allowed(
    payload: dict[str, Any], *, project_root: Path, role_id: str | None = None
) -> bool:
    def command_allowed(command: str) -> bool:
        parsed = _parse_workforce_shell_command(command, project_root=project_root)
        if parsed is None:
            return False
        has_stdin, remaining, input_path = parsed
        return (
            len(remaining) == 3
            and remaining[:2] == ["device", "claim"]
            and _CANONICAL_ROLE_ID.fullmatch(remaining[2]) is not None
            and (role_id is None or remaining[2] == role_id)
            and ((has_stdin and not input_path) or (not has_stdin and input_path))
        )

    return _fenced_workforce_action_allowed(payload, command_allowed=command_allowed)


def _device_claim_resume_role(
    workforce: Workforce,
    binding: dict[str, Any] | None,
    ownership: dict[str, Any],
) -> str | None:
    if not binding or not (
        binding["kind"] == "ROOT"
        and ownership["state"] == "IMPORTING"
        and ownership["device_matches"]
        and ownership["active_transfer_id"]
    ):
        return None
    row = workforce.database.connection.execute(
        """
        SELECT role_id, status FROM rotations
        WHERE transfer_id = ? AND cause = 'DEVICE_MOVE' AND status = 'ACKED'
          AND successor_employee_id = ? AND role_id = ?
          AND successor_generation_no = (
              SELECT generation_no FROM employees WHERE employee_id = ?
          )
        """,
        (
            ownership["active_transfer_id"],
            binding["employee_id"],
            binding["role_id"],
            binding["employee_id"],
        ),
    ).fetchone()
    if row is not None and (
        binding["employee_status"] == "PROVISIONING"
        and binding["session_status"] == "STARTING"
        and binding["role_status"] == "ROTATING"
    ):
        return row["role_id"]
    row = workforce.database.connection.execute(
        """
        SELECT role_id FROM rotations
        WHERE transfer_id = ? AND cause = 'DEVICE_MOVE' AND status = 'ARCHIVED'
          AND successor_employee_id = ? AND role_id = ?
        """,
        (
            ownership["active_transfer_id"],
            binding["employee_id"],
            binding["role_id"],
        ),
    ).fetchone()
    if row is not None and (
        binding["employee_status"] == "ACTIVE"
        and binding["session_status"] == "ACTIVE"
        and binding["role_status"] == "ACTIVE"
        and binding["active_employee_id"] == binding["employee_id"]
        and binding["role_epoch"] == binding["employee_epoch"]
    ):
        return row["role_id"]
    return None


def _organization_write_policy(workforce: Workforce) -> dict[str, Any] | None:
    """Load the project-local policy without enabling it for legacy projects."""

    row = workforce.database.connection.execute(
        """
        SELECT organization.organization_id, organization.ownership_status,
               organization.ownership_revision, policy.status AS policy_status,
               policy.body_json, policy.content_hash
        FROM project_organization AS project
        JOIN organizations AS organization
          ON organization.organization_id = project.organization_id
        LEFT JOIN organization_ownership_policies AS policy
          ON policy.organization_id = organization.organization_id
         AND policy.revision = organization.ownership_revision
        WHERE project.singleton_id = 1
        """
    ).fetchone()
    if row is None:
        return None
    result = dict(row)
    try:
        entries = json.loads(result["body_json"])
    except (TypeError, json.JSONDecodeError):
        entries = None
    result["entries"] = entries
    result["valid"] = bool(
        result["ownership_status"] in {"DRAFT", "FINAL"}
        and result["policy_status"] == result["ownership_status"]
        and isinstance(entries, list)
    )
    return result


def _literal_project_relative_path(raw_path: str, *, project_root: Path) -> str | None:
    """Resolve one literal path and return its canonical project-relative POSIX form."""

    value = _unquote_shell_token(raw_path.strip())
    if (
        not value
        or any(ord(character) < 32 for character in value)
        or any(marker in value for marker in ("$", "%", "`", "*", "?", "[", "]", "{", "}"))
    ):
        return None
    try:
        canonical_root = project_root.resolve(strict=True)
        supplied = Path(value.replace("\\", os.sep))
        candidate = supplied if supplied.is_absolute() else canonical_root / supplied
        canonical = candidate.resolve(strict=False)
        relative = canonical.relative_to(canonical_root)
    except (OSError, RuntimeError, TypeError, ValueError):
        return None
    rendered = relative.as_posix()
    return rendered if rendered and rendered != "." else None


def _ownership_owner(entries: list[dict[str, Any]], relative_path: str) -> str | None:
    normalize_case = str.casefold if os.name == "nt" else lambda value: value
    normalized = normalize_case(relative_path)
    owner: str | None = None
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        alias = entry.get("owner_role")
        paths = entry.get("paths")
        if not isinstance(alias, str) or not isinstance(paths, list):
            return None
        for raw_scope in paths:
            if not isinstance(raw_scope, str):
                return None
            tree = raw_scope.endswith("/**")
            base = (raw_scope[:-3] if tree else raw_scope).replace("\\", "/").rstrip("/")
            base_folded = normalize_case(base)
            matches = normalized == base_folded or (
                tree and normalized.startswith(base_folded + "/")
            )
            if matches:
                if owner is not None and owner != alias:
                    return None
                owner = alias
    return owner


def _organization_guard_audit(
    workforce: Workforce,
    binding: dict[str, Any],
    policy: dict[str, Any],
    *,
    event_type: str,
    tool_name: str,
    tool_use_id: Any,
    decision: str,
    reason: str,
    command: str | None = None,
    paths: list[str] | None = None,
) -> bool:
    details: dict[str, Any] = {
        "organization_id": policy["organization_id"],
        "ownership_status": policy["ownership_status"],
        "ownership_revision": policy["ownership_revision"],
        "ownership_hash": policy["content_hash"],
        "role_alias": binding["alias"],
        "tool_name": tool_name,
        "decision": decision,
        "reason": reason,
    }
    if isinstance(tool_use_id, str) and tool_use_id:
        details["tool_use_id"] = tool_use_id
    if command is not None:
        details["command_sha256"] = hashlib.sha256(command.encode("utf-8")).hexdigest()
    if paths:
        details["paths"] = paths
    try:
        with workforce.database.immediate() as connection:
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    event_type,
                    binding["role_id"],
                    binding["employee_id"],
                    json.dumps(details, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    utc_now(),
                ),
            )
    except Exception:
        return False
    return True


def _deny_organization_write(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _apply_patch_body(payload: dict[str, Any]) -> str | None:
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, str):
        return tool_input
    if not isinstance(tool_input, dict):
        return None
    for key in ("patch", "input", "code"):
        value = tool_input.get(key)
        if isinstance(value, str):
            return value
    return None


def _apply_patch_paths(payload: dict[str, Any]) -> tuple[list[str] | None, str | None]:
    body = _apply_patch_body(payload)
    if body is None:
        return None, None
    raw_paths = [match.group("path") for match in _APPLY_PATCH_PATH.finditer(body)]
    raw_paths.extend(match.group("path") for match in _APPLY_PATCH_MOVE_PATH.finditer(body))
    return (raw_paths or None), body


def _shell_command(payload: dict[str, Any]) -> str | None:
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, str):
        return tool_input
    if not isinstance(tool_input, dict):
        return None
    for key in ("command", "cmd"):
        value = tool_input.get(key)
        if isinstance(value, str):
            return value
    return None


def _git_invocation(tokens: list[str]) -> tuple[str, int] | None:
    if not tokens:
        return None
    executable = Path(_unquote_shell_token(tokens[0])).name.casefold()
    if executable not in {"git", "git.exe"}:
        return None
    cursor = 1
    while cursor < len(tokens):
        token = _unquote_shell_token(tokens[cursor])
        folded = token.casefold()
        if folded in {
            "-c",
            "--config-env",
            "--git-dir",
            "--work-tree",
            "--namespace",
        }:
            cursor += 2
            continue
        if folded.startswith(("--git-dir=", "--work-tree=", "--namespace=")):
            cursor += 1
            continue
        if token.startswith("-"):
            cursor += 1
            continue
        return folded, cursor
    return "", len(tokens)


def _git_read_effects(
    tokens: list[str], *, subcommand_index: int
) -> tuple[str, list[str] | None, str]:
    """Classify explicit side effects hidden behind an otherwise read-only Git command."""

    global_tokens = [
        _unquote_shell_token(token) for token in tokens[1:subcommand_index]
    ]
    unsafe_reason = None
    if any(
        token == "-c"
        or token in {"-p", "--paginate"}
        or token.startswith("--config-env=")
        or token == "--config-env"
        or token.startswith("--exec-path=")
        for token in global_tokens
    ):
        unsafe_reason = "Git configuration, pager, or helper overrides are not read-only"

    command_tokens = tokens[subcommand_index + 1 :]
    subcommand = _unquote_shell_token(tokens[subcommand_index]).casefold()
    if "--" in [_unquote_shell_token(token) for token in command_tokens]:
        sentinel = next(
            index
            for index, token in enumerate(command_tokens)
            if _unquote_shell_token(token) == "--"
        )
        command_tokens = command_tokens[:sentinel]

    output_paths: list[str] = []
    cursor = 0
    while cursor < len(command_tokens):
        raw_token = _unquote_shell_token(command_tokens[cursor])
        folded = raw_token.casefold()
        if folded in {"--ext-diff", "--textconv"}:
            unsafe_reason = "Git external diff or text conversion may execute a helper"
            cursor += 1
            continue
        if subcommand == "grep" and (
            folded == "--open-files-in-pager"
            or folded.startswith("--open-files-in-pager=")
            or raw_token == "-O"
            or raw_token.startswith("-O")
        ):
            unsafe_reason = "Git grep pager options may execute an external viewer"
            cursor += 1
            continue
        if subcommand == "cat-file" and folded == "--filters":
            unsafe_reason = "Git object filters may execute an external helper"
            cursor += 1
            continue
        if subcommand == "ls-remote" and (
            folded in {"-u", "--upload-pack"}
            or folded.startswith("--upload-pack=")
        ):
            unsafe_reason = "Git transport overrides may execute an external helper"
            cursor += 1
            continue
        if folded == "--show-signature":
            unsafe_reason = "Git signature display may execute an external verifier"
            cursor += 1
            continue
        if folded == "--output":
            if cursor + 1 >= len(command_tokens):
                return "git-write", [], "Git output path is missing or cannot be resolved"
            output_paths.append(command_tokens[cursor + 1])
            cursor += 2
            continue
        if folded.startswith("--output="):
            output_paths.append(raw_token.split("=", 1)[1])
        cursor += 1

    if output_paths:
        return (
            "git-output-paths",
            output_paths,
            unsafe_reason or "Git writes command output to literal paths",
        )
    if unsafe_reason is not None:
        return "git-write", [], unsafe_reason
    return "read", [], "read-only Git command without explicit side effects"


def _flag_value(tokens: list[str], names: tuple[str, ...]) -> str | None:
    folded = [_unquote_shell_token(token).casefold() for token in tokens]
    indexes = [index for index, token in enumerate(folded) if token in names]
    if len(indexes) != 1 or indexes[0] + 1 >= len(tokens):
        return None
    return tokens[indexes[0] + 1]


def _simple_positionals(tokens: list[str]) -> list[str] | None:
    values: list[str] = []
    cursor = 1
    while cursor < len(tokens):
        token = _unquote_shell_token(tokens[cursor])
        if token.startswith("-"):
            # Common force/recurse switches are flag-only. Other options make
            # positional interpretation unsafe, so the command is audited.
            if token.casefold() in {"-f", "-force", "-r", "-recurse", "-rf", "-fr"}:
                cursor += 1
                continue
            return None
        values.append(tokens[cursor])
        cursor += 1
    return values


def _direct_shell_write_paths(tokens: list[str]) -> list[str] | None:
    separators = {"|", "&", ";", "&&", "||", "<", ">", ">>"}
    redirections = [index for index, token in enumerate(tokens) if token in {">", ">>"}]
    if redirections:
        if len(redirections) != 1 or redirections[0] + 1 != len(tokens) - 1:
            return None
        producer = Path(_unquote_shell_token(tokens[0])).name.casefold()
        if producer not in {"echo", "get-content", "type", "write-output"}:
            return None
        return [tokens[redirections[0] + 1]]

    starts = [0]
    starts.extend(index + 1 for index, token in enumerate(tokens) if token in separators)
    write_starts: list[int] = []
    for start in starts:
        if start >= len(tokens):
            continue
        command = Path(_unquote_shell_token(tokens[start])).name.casefold()
        if command in _POWERSHELL_SINGLE_TARGET_COMMANDS or command in _POWERSHELL_TWO_TARGET_COMMANDS:
            write_starts.append(start)
        elif command in {"tee", "tee-object"}:
            write_starts.append(start)
    if len(write_starts) != 1:
        return None
    segment_start = write_starts[0]
    segment_end = next(
        (index for index in range(segment_start + 1, len(tokens)) if tokens[index] in separators),
        len(tokens),
    )
    segment = tokens[segment_start:segment_end]
    command = Path(_unquote_shell_token(segment[0])).name.casefold()
    if command in _POWERSHELL_SINGLE_TARGET_COMMANDS:
        flag_names = _POWERSHELL_SINGLE_TARGET_COMMANDS[command]
        if flag_names:
            value = _flag_value(segment, flag_names)
            if value is not None:
                return [value]
            if command in {"del", "md", "mkdir", "remove-item", "rm"}:
                values = _simple_positionals(segment)
                return values if values is not None and len(values) == 1 else None
            return None
        values = _simple_positionals(segment)
        return values[:1] if values and len(values) == 1 else None
    if command in _POWERSHELL_TWO_TARGET_COMMANDS:
        source_flags, destination_flags = _POWERSHELL_TWO_TARGET_COMMANDS[command]
        if source_flags:
            source = _flag_value(segment, source_flags)
            destination = _flag_value(segment, destination_flags)
            if source is None or destination is None:
                return None
            return [destination] if command == "copy-item" else [source, destination]
        values = _simple_positionals(segment)
        if values is None or len(values) != 2:
            return None
        return values[-1:] if command == "cp" else values
    if command in {"tee", "tee-object"}:
        file_path = _flag_value(segment, ("-literalpath", "-filepath"))
        if file_path is not None:
            return [file_path]
        values = _simple_positionals(segment)
        return values if values is not None and len(values) == 1 else None
    return None


def _shell_analysis(command: str, *, project_root: Path) -> tuple[str, list[str] | None, str]:
    if _parse_workforce_shell_command(command, project_root=project_root) is not None:
        return "workforce", [], "managed workforce command"
    tokens = _shell_tokens(command)
    if not tokens:
        return "ambiguous", None, "shell syntax or expansion cannot be resolved reliably"
    if any(token in {"|", "&", ";", "&&", "||", "<", "(", ")"} for token in tokens):
        return "ambiguous", None, "compound shell side effects cannot be resolved reliably"
    invocation = _git_invocation(tokens)
    if invocation is not None:
        subcommand, subcommand_index = invocation
        if subcommand in _GIT_READ_ONLY_COMMANDS:
            classification, paths, reason = _git_read_effects(
                tokens, subcommand_index=subcommand_index
            )
            if classification != "read":
                return classification, paths, reason
            if any(marker in command for marker in ("$", "%")):
                return "ambiguous", None, "shell expansion side effects cannot be resolved reliably"
            return "read", [], f"read-only git {subcommand}"
        return "git-write", [], f"git {subcommand or 'command'} may mutate repository state"
    if any(marker in command for marker in ("$", "%", "`", "\r", "\n")):
        return "ambiguous", None, "shell expansion or multiline side effects cannot be resolved reliably"
    paths = _direct_shell_write_paths(tokens)
    if paths is not None:
        return "paths", paths, "direct shell write paths"
    executable = Path(_unquote_shell_token(tokens[0])).name.casefold()
    if executable in {
        "dir", "echo", "get-childitem", "get-content", "get-location", "grep", "ls",
        "pwd", "resolve-path", "rg", "select-string", "test-path", "type", "write-output",
    } and not any(token in {"|", "&", ";", "&&", "||", ">", ">>"} for token in tokens):
        return "read", [], f"recognized read-only shell command: {executable}"
    return "ambiguous", None, "script side effects or target paths cannot be resolved reliably"


def _organization_pretool_guard(
    workforce: Workforce,
    payload: dict[str, Any],
    binding: dict[str, Any],
) -> dict[str, Any]:
    policy = _organization_write_policy(workforce)
    if policy is None:
        return {}
    tool_name_value = payload.get("tool_name")
    tool_name = tool_name_value if isinstance(tool_name_value, str) else ""
    normalized_tool = tool_name.casefold().rsplit(".", 1)[-1]
    command: str | None = None
    raw_paths: list[str] | None = None
    classification = "irrelevant"
    reason = ""

    if normalized_tool == "apply_patch":
        raw_paths, patch_body = _apply_patch_paths(payload)
        command = patch_body
        classification = "paths" if raw_paths is not None else "ambiguous"
        reason = "apply_patch target paths" if raw_paths is not None else "apply_patch paths cannot be resolved"
    elif normalized_tool in {"bash", "shell", "shell_command", "exec_command", "powershell"}:
        command = _shell_command(payload)
        if command is None:
            classification, reason = "ambiguous", "shell command body is unavailable"
        else:
            classification, raw_paths, reason = _shell_analysis(
                command, project_root=workforce.project_root
            )
    elif normalized_tool == "exec":
        tool_input = payload.get("tool_input")
        source = tool_input.get("code") if isinstance(tool_input, dict) else tool_input
        if isinstance(source, str) and any(
            marker in source for marker in ("shell_command", "exec_command", "apply_patch")
        ):
            command = source
            classification = "ambiguous"
            reason = "orchestrated script side effects cannot be resolved reliably"

    if classification in {"irrelevant", "read", "workforce"}:
        return {}
    if not policy["valid"]:
        return _deny_organization_write(
            "ORGANIZATION_OWNERSHIP_INVALID: the current ownership policy is missing, corrupt, or inconsistent."
        )
    git_output_paths = classification == "git-output-paths"
    if classification in {"git-write", "git-output-paths"}:
        allowed = binding["alias"] == "release-manager"
        if not allowed:
            _organization_guard_audit(
                workforce,
                binding,
                policy,
                event_type="ORGANIZATION_WRITE_DENIED",
                tool_name=tool_name,
                tool_use_id=payload.get("tool_use_id"),
                decision="DENY",
                reason=reason,
                command=command,
            )
            return _deny_organization_write(
                "GIT_WRITE_FORBIDDEN: only the current release-manager employee may mutate Git state."
            )
        if classification == "git-write":
            if not _organization_guard_audit(
                workforce,
                binding,
                policy,
                event_type="ORGANIZATION_GIT_WRITE_ALLOWED",
                tool_name=tool_name,
                tool_use_id=payload.get("tool_use_id"),
                decision="ALLOW",
                reason=reason,
                command=command,
            ):
                return _deny_organization_write(
                    "ORGANIZATION_AUDIT_UNAVAILABLE: Git writes require a durable release audit record."
                )
            return {}
        # A Git output allow decision is not complete until the literal
        # destination also passes system-managed and ownership boundaries.
    if classification == "ambiguous":
        recorded = _organization_guard_audit(
            workforce,
            binding,
            policy,
            event_type="ORGANIZATION_AMBIGUOUS_WRITE_AUDITED",
            tool_name=tool_name,
            tool_use_id=payload.get("tool_use_id"),
            decision="AUDIT_ALLOW",
            reason=reason,
            command=command,
        )
        if recorded:
            return {}
        return _deny_organization_write(
            "ORGANIZATION_AUDIT_UNAVAILABLE: unresolved script writes cannot proceed without a durable audit record."
        )

    normalized_paths: list[str] = []
    for raw_path in raw_paths or []:
        normalized = _literal_project_relative_path(
            raw_path, project_root=workforce.project_root
        )
        if normalized is None:
            if git_output_paths:
                _organization_guard_audit(
                    workforce,
                    binding,
                    policy,
                    event_type="ORGANIZATION_WRITE_DENIED",
                    tool_name=tool_name,
                    tool_use_id=payload.get("tool_use_id"),
                    decision="DENY",
                    reason="Git output target is not a literal project path",
                    command=command,
                )
                return _deny_organization_write(
                    "UNRESOLVED_GIT_OUTPUT_PATH: Git output must target a literal owned project path."
                )
            recorded = _organization_guard_audit(
                workforce,
                binding,
                policy,
                event_type="ORGANIZATION_AMBIGUOUS_WRITE_AUDITED",
                tool_name=tool_name,
                tool_use_id=payload.get("tool_use_id"),
                decision="AUDIT_ALLOW",
                reason="a target path contains expansion syntax or cannot be resolved reliably",
                command=command,
            )
            return {} if recorded else _deny_organization_write(
                "ORGANIZATION_AUDIT_UNAVAILABLE: unresolved target paths cannot proceed without a durable audit record."
            )
        normalized_paths.append(normalized)

    denied_reason: str | None = None
    for path in normalized_paths:
        path_key = path.casefold() if os.name == "nt" else path
        if path_key == ".agent-workforce" or path_key.startswith(".agent-workforce/"):
            denied_reason = f"SYSTEM_MANAGED_PATH: {path} cannot be edited directly."
            break
        owner = _ownership_owner(policy["entries"], path)
        if owner is None:
            denied_reason = f"UNOWNED_PATH: {path} is not assigned by ownership revision {policy['ownership_revision']}."
            break
        if owner != binding["alias"]:
            denied_reason = f"OWNERSHIP_VIOLATION: {path} belongs to {owner}, not {binding['alias']}."
            break

    decision = "DENY" if denied_reason else "ALLOW"
    must_audit = (
        denied_reason is not None
        or policy["ownership_status"] == "DRAFT"
        or git_output_paths
    )
    recorded = True
    if must_audit:
        if denied_reason:
            event_type = "ORGANIZATION_WRITE_DENIED"
        elif git_output_paths:
            event_type = "ORGANIZATION_GIT_WRITE_ALLOWED"
        else:
            event_type = "ORGANIZATION_DRAFT_WRITE_ALLOWED"
        recorded = _organization_guard_audit(
            workforce,
            binding,
            policy,
            event_type=event_type,
            tool_name=tool_name,
            tool_use_id=payload.get("tool_use_id"),
            decision=decision,
            reason=(
                denied_reason
                or (
                    "release-manager Git output path passed ownership boundaries"
                    if git_output_paths
                    else "DRAFT ownership policy applied to an owned literal path"
                )
            ),
            command=command,
            paths=normalized_paths,
        )
    if denied_reason is not None:
        return _deny_organization_write(
            f"{denied_reason} Ownership status is {policy['ownership_status']}."
        )
    if not recorded:
        return _deny_organization_write(
            "ORGANIZATION_AUDIT_UNAVAILABLE: DRAFT ownership writes require a durable audit record."
        )
    return {}


def _organization_unbound_pretool_guard(
    workforce: Workforce, payload: dict[str, Any]
) -> dict[str, Any]:
    """Keep an unbound controller read-only while still allowing exact workforce CLI calls."""

    if _organization_write_policy(workforce) is None:
        return {}
    tool_name_value = payload.get("tool_name")
    normalized_tool = (
        tool_name_value.casefold().rsplit(".", 1)[-1]
        if isinstance(tool_name_value, str)
        else ""
    )
    if normalized_tool == "apply_patch":
        return _deny_organization_write(
            "ORGANIZATION_ROLE_REQUIRED: file writes require a current ACTIVE permanent role identity."
        )
    if normalized_tool in {"bash", "shell", "shell_command", "exec_command", "powershell"}:
        command = _shell_command(payload)
        if command is None:
            return _deny_organization_write(
                "ORGANIZATION_ROLE_REQUIRED: unresolved shell use requires a current ACTIVE permanent role identity."
            )
        classification, _, _ = _shell_analysis(command, project_root=workforce.project_root)
        if classification in {"read", "workforce"}:
            return {}
        return _deny_organization_write(
            "ORGANIZATION_ROLE_REQUIRED: shell writes and unresolved scripts require a current ACTIVE permanent role identity."
        )
    if normalized_tool == "exec":
        tool_input = payload.get("tool_input")
        source = tool_input.get("code") if isinstance(tool_input, dict) else tool_input
        if isinstance(source, str) and any(
            marker in source for marker in ("shell_command", "exec_command", "apply_patch")
        ):
            return _deny_organization_write(
                "ORGANIZATION_ROLE_REQUIRED: orchestrated writes require a current ACTIVE permanent role identity."
            )
    return {}


def _device_prepare_allowed(payload: dict[str, Any], *, project_root: Path) -> bool:
    def command_allowed(command: str) -> bool:
        parsed = _parse_workforce_shell_command(command, project_root=project_root)
        return parsed == (False, ["device", "prepare"], False)

    return _fenced_workforce_action_allowed(payload, command_allowed=command_allowed)


def _ownership_pretool(
    workforce: Workforce,
    payload: dict[str, Any],
    binding: dict[str, Any] | None,
    ownership: dict[str, Any],
) -> dict[str, Any]:
    target_claim = (
        (ownership["state"] == "EXPORTED" and not ownership["device_matches"])
        or (ownership["state"] == "IMPORTING" and ownership["device_matches"])
    )
    if target_claim:
        resume_role = _device_claim_resume_role(workforce, binding, ownership)
        if (binding is None or resume_role is not None) and _device_claim_allowed(
            payload,
            project_root=workforce.project_root,
            role_id=resume_role,
        ):
            return {}
    source_resume = (
        ownership["state"] in {"MOVING", "EXPORTED"}
        and ownership["device_matches"]
    )
    if source_resume and _device_prepare_allowed(
        payload, project_root=workforce.project_root
    ):
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "Agent Workforce project ownership is fenced for offline device transfer. "
                "Only an unbound migration controller's exact source `device prepare` resume, "
                "a fresh target `device claim`, "
                "or the same interrupted claimant resuming that exact claim is allowed."
            ),
        }
    }


def _ownership_context(ownership: dict[str, Any]) -> str:
    if ownership["state"] == "EXPORTED" and ownership["device_matches"]:
        return (
            "Agent Workforce PROJECT_MOVED: this source is permanently read-only. Copy the "
            "project only from the sealed export, or rerun "
            "$agent-workforce:manage-agent-workforce device prepare "
            "solely to recover its manifest/capability."
        )
    if ownership["state"] == "MOVING" and ownership["device_matches"]:
        return (
            "Agent Workforce device export is incomplete. Run only "
            "$agent-workforce:manage-agent-workforce device prepare from an unbound migration controller task "
            "to resume sealing."
        )
    if ownership["state"] in {"EXPORTED", "IMPORTING"}:
        return (
            "Agent Workforce target import is fenced. Create one fresh root task per remaining role "
            "and run its exact $agent-workforce:manage-agent-workforce device claim <role_id> command. Normal role "
            "work resumes only after project_state becomes ACTIVE."
        )
    return (
        "Agent Workforce DEVICE_MISMATCH: this is an unprepared copy. Return to the owning source, "
        "run device prepare, and copy the sealed project again."
    )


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


def _pretool(
    workforce: Workforce,
    payload: dict[str, Any],
    binding: dict[str, Any] | None,
    *,
    mode: str,
) -> dict[str, Any]:
    if binding is None:
        return _organization_unbound_pretool_guard(workforce, payload)
    if binding["kind"] == "TEMP_SUBAGENT":
        return {}
    tool_name = payload.get("tool_name")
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
        return _organization_pretool_guard(workforce, payload, binding)
    provisioning_slot = _provisioning_organization_slot(workforce, binding)
    if provisioning_slot is not None and _organization_claim_allowed(
        payload,
        slot_id=provisioning_slot,
        project_root=workforce.project_root,
    ):
        return {}
    provisioning_rotation = _provisioning_rotation(workforce, binding)
    if provisioning_rotation is not None and _provisioning_claim_allowed(
        payload,
        rotation_id=provisioning_rotation["rotation_id"],
        project_root=workforce.project_root,
    ):
        return {}
    if (
        provisioning_rotation is not None
        and mode == "fallback"
        and provisioning_rotation["status"] == "ACKED"
        and provisioning_rotation["successor_employee_id"] == binding["employee_id"]
        and _provisioning_commit_allowed(
            payload, rotation_id=provisioning_rotation["rotation_id"]
            , project_root=workforce.project_root
        )
    ):
        return {}
    if binding["employee_status"] == "DRAINING" and _draining_workforce_action_allowed(
        payload, role_id=binding["role_id"], project_root=workforce.project_root
    ):
        return {}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": (
                "STALE_EMPLOYEE: this employee does not hold the current routing epoch. "
                "Only its exact claim command during provisioning or explicit checkpoint/handoff "
                "commands while draining are allowed."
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
            if rotation["status"] == "PREPARING":
                workforce.request_rotation_continuation(
                    session_id=binding["session_id"],
                    rotation_id=rotation["rotation_id"],
                    source="stop_hook",
                )
            return {
                "decision": "block",
                "reason": (
                    "Complete exactly one durable continuation: first update every unfinished "
                    f"task checkpoint, next action, artifacts, and verification. Run `task list --role "
                    f"{binding['role_id']} --limit 1000` to obtain exact task IDs and versions; if a "
                    "page contains 1000 rows, repeat it with `--after <last_task_id>` until the page "
                    "is shorter; then call "
                    f"$agent-workforce:manage-agent-workforce handoff prepare {rotation['rotation_id']} with "
                    "structured decisions, assumptions, blockers, and risks. Preserve the returned "
                    "fallback_onboarding bundle only for a fresh successor root task if auto mode is "
                    "unavailable. Allow the turn to end after that; do not start new work."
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
        ownership = workforce.project_ownership_status()
        if ownership["state"] != "ACTIVE" or not ownership["device_matches"]:
            if event == "PreToolUse":
                return _ownership_pretool(workforce, payload, binding, ownership)
            if event == "SessionEnd":
                return {}
            if event in {"SessionStart", "UserPromptSubmit"}:
                return _context_output(event, _ownership_context(ownership))
            return {"continue": True, "systemMessage": _ownership_context(ownership)}

        if event == "PostCompact":
            result = _postcompact(workforce, payload, binding, mode=mode)
            binding = _binding(workforce, session_id)
            if not binding or binding["employee_status"] != "DRAINING":
                _kick(mode, root, launcher)
            return result
        if event == "PreToolUse":
            return _pretool(workforce, payload, binding, mode=mode)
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
            workforce.reconcile_fast()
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
