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
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Literal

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
_JS_COMMAND_LITERAL = re.compile(
    r"(?:[\"']?(?:cmd|command)[\"']?)\s*:\s*"
    r"(?P<raw>String\s*\.\s*raw\s*)?"
    r"(?P<quote>[\"'`])(?P<body>(?:\\.|(?!\2).)*)\2",
    re.DOTALL,
)
_JS_SHELL_CALL = re.compile(r"\btools\.(?:shell_command|exec_command)\s*\(")
_JS_APPLY_PATCH_CALL = re.compile(r"\btools\.apply_patch\s*\(")
_JS_STRING_LITERAL = re.compile(
    r"(?P<raw>String\s*\.\s*raw\s*)?"
    r"(?P<quote>[\"'`])(?P<body>(?:\\.|(?!\2).)*)\2",
    re.DOTALL,
)
_JS_COMMAND_PROPERTY = re.compile(
    r"(?:^|[,\{])\s*[\"']?(?:cmd|command)[\"']?\s*:", re.IGNORECASE
)
_BUNDLED_WORKFORCE_SCRIPT = Path(__file__).resolve().parents[1] / "workforce.py"
_BUNDLED_GRAPHIFY_ADAPTER_SCRIPT = (
    Path(__file__).resolve().parents[1] / "graphify_adapter.py"
)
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
_DEPENDENCY_MUTATION_PREFIXES = {
    "npm": {
        ("add",),
        ("ci",),
        ("i",),
        ("install",),
        ("remove",),
        ("rm",),
        ("uninstall",),
        ("update",),
    },
    "pnpm": {
        ("add",),
        ("i",),
        ("install",),
        ("remove",),
        ("rm",),
        ("uninstall",),
        ("update",),
    },
    "yarn": {
        ("add",),
        ("install",),
        ("remove",),
        ("up",),
        ("upgrade",),
    },
    "bun": {
        ("add",),
        ("i",),
        ("install",),
        ("remove",),
        ("rm",),
        ("update",),
    },
    "poetry": {
        ("add",),
        ("install",),
        ("remove",),
        ("self", "add"),
        ("update",),
    },
    "pipenv": {
        ("install",),
        ("uninstall",),
        ("update",),
    },
    "conda": {
        ("create",),
        ("install",),
        ("remove",),
        ("update",),
    },
    "micromamba": {
        ("create",),
        ("install",),
        ("remove",),
        ("update",),
    },
    "winget": {("install",)},
    "choco": {("install",)},
    "scoop": {("install",)},
    "dotnet": {
        ("tool", "install"),
        ("tool", "update"),
        ("tool", "uninstall"),
    },
    "cargo": {("install",)},
    "gem": {("install",)},
    "composer": {("require",), ("remove",), ("update",)},
}
_LITERAL_COMMAND_RUNNERS = {"conda", "micromamba", "pipenv", "poetry", "uv"}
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


def _parse_graphify_adapter_shell_command(
    command: str,
    *,
    project_root: Path,
) -> tuple[str, bool] | None:
    """Recognize only the bundled, identity-fenced Graphify adapter."""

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
        raw_tail = tokens[pipe_at + 1 :]
        if not _json_stdin_prefix(prefix):
            return None
        has_stdin = True
    else:
        raw_tail = tokens
        has_stdin = False
    tail = [_unquote_shell_token(token) for token in raw_tail]
    if not tail:
        return None
    try:
        executable = _input_path_token(raw_tail[0])
        if executable is None or executable != tail[0]:
            return None
        executable_path = Path(executable)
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
    script = _input_path_token(raw_tail[cursor])
    if script is None or script != tail[cursor]:
        return None
    try:
        script_path = Path(script)
        if not script_path.is_absolute():
            return None
        if script_path.resolve(strict=False) != _BUNDLED_GRAPHIFY_ADAPTER_SCRIPT.resolve():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    cursor += 1
    if tail[cursor : cursor + 1] != ["--project-root"] or cursor + 1 >= len(tail):
        return None
    supplied_root = _input_path_token(raw_tail[cursor + 1])
    if supplied_root is None or supplied_root != tail[cursor + 1]:
        return None
    try:
        root_path = Path(supplied_root)
        if not root_path.is_absolute() or root_path.resolve() != project_root.resolve():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    cursor += 2
    if cursor >= len(tail):
        return None
    action = tail[cursor]
    if action not in {
        "status",
        "build-code",
        "refresh-code",
        "query",
        "path",
        "affected",
        "explain",
    }:
        return None
    cursor += 1
    input_path = False
    if cursor < len(tail):
        if cursor + 2 != len(tail) or tail[cursor] != "--input":
            return None
        if not _safe_project_input_path(raw_tail[cursor + 1], project_root=project_root):
            return None
        input_path = True
    if has_stdin and input_path:
        return None
    return action, has_stdin or input_path


def _shell_command_name(token: str) -> str:
    name = Path(token).name.casefold().removeprefix("@")
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _graphify_module(module: str) -> bool:
    value = module.casefold()
    return value == "graphify" or value.startswith("graphify.")


def _literal_ast_strings(node: ast.AST) -> list[str] | None:
    if not isinstance(node, (ast.List, ast.Tuple)):
        return None
    if not all(
        isinstance(element, ast.Constant) and isinstance(element.value, str)
        for element in node.elts
    ):
        return None
    return [element.value for element in node.elts]


def _resolved_python_module(
    node: ast.AST,
    *,
    module_aliases: dict[str, str],
    function_aliases: dict[str, tuple[str, str]],
) -> str | None:
    if isinstance(node, ast.Name):
        return module_aliases.get(node.id)
    if not isinstance(node, ast.Call) or not node.args:
        return None
    first = node.args[0]
    if not isinstance(first, ast.Constant) or not isinstance(first.value, str):
        return None
    if isinstance(node.func, ast.Name) and node.func.id == "__import__":
        return first.value
    resolved_loader: tuple[str, str] | None = None
    if (
        isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in module_aliases
    ):
        resolved_loader = (module_aliases[node.func.value.id], node.func.attr)
    elif isinstance(node.func, ast.Name):
        resolved_loader = function_aliases.get(node.func.id)
    if resolved_loader == ("importlib", "import_module"):
        return first.value
    return None


def _quoted_process_wrapper_body(arguments: list[str]) -> list[str]:
    if len(arguments) < 3:
        return arguments
    executable = _shell_command_name(arguments[0].casefold())
    values = [argument.casefold() for argument in arguments]
    body_at: int | None = None
    if executable in {"cmd", "cmd.exe"}:
        for index, value in enumerate(values[1:], start=1):
            if value in {"/c", "/k"} and index + 1 < len(arguments):
                body_at = index + 1
                break
    elif executable in {"bash", "sh"}:
        for index, value in enumerate(values[1:], start=1):
            if value in {"-c", "-lc"} and index + 1 < len(arguments):
                body_at = index + 1
                break
    elif executable in {"powershell", "pwsh"}:
        for index, value in enumerate(values[1:], start=1):
            if value in {"-c", "-command"} and index + 1 < len(arguments):
                body_at = index + 1
                break
    if body_at is None or body_at + 1 != len(arguments):
        return arguments
    return [*arguments[:body_at], json.dumps(arguments[body_at])]


def _python_source_capabilities(
    source: str, *, depth: int = 0
) -> tuple[bool, list[list[str]]]:
    if depth >= 8:
        return True, []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return False, []

    module_aliases: dict[str, str] = {}
    function_aliases: dict[str, tuple[str, str]] = {}
    imports_graphify = False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _graphify_module(alias.name):
                    imports_graphify = True
                if alias.name in {"asyncio", "importlib", "os", "runpy", "subprocess"}:
                    module_aliases[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            if _graphify_module(node.module):
                imports_graphify = True
            if node.module in {"asyncio", "importlib", "os", "runpy", "subprocess"}:
                for alias in node.names:
                    function_aliases[alias.asname or alias.name] = (
                        node.module,
                        alias.name,
                    )

    invocations: list[list[str]] = []
    nested_sources: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name) and node.func.id in {"eval", "exec"}:
            source_node = node.args[0] if node.args else None
            if (
                isinstance(source_node, ast.Call)
                and isinstance(source_node.func, ast.Name)
                and source_node.func.id == "compile"
            ):
                source_node = source_node.args[0] if source_node.args else None
            if (
                isinstance(source_node, ast.Constant)
                and isinstance(source_node.value, str)
            ):
                nested_sources.append(source_node.value)
            continue
        if (
            isinstance(node.func, ast.Name)
            and node.func.id == "__import__"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and _graphify_module(node.args[0].value)
        ):
            imports_graphify = True
            continue

        resolved: tuple[str, str] | None = None
        if isinstance(node.func, ast.Attribute):
            module = _resolved_python_module(
                node.func.value,
                module_aliases=module_aliases,
                function_aliases=function_aliases,
            )
            if module is not None:
                resolved = (module, node.func.attr)
        elif isinstance(node.func, ast.Name):
            resolved = function_aliases.get(node.func.id)
        if resolved is None:
            continue
        module, function = resolved

        if (
            (module, function)
            in {("importlib", "import_module"), ("runpy", "run_module")}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and _graphify_module(node.args[0].value)
        ):
            imports_graphify = True
            continue

        if (
            module == "os"
            and function in {"popen", "system"}
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            tokens = _shell_tokens(node.args[0].value)
            if tokens:
                invocations.append(tokens)
            continue

        if module == "os" and function in {
            "execl",
            "execle",
            "execlp",
            "execlpe",
        }:
            arguments = node.args[:-1] if function.endswith("e") else node.args
            if len(arguments) >= 2 and all(
                isinstance(argument, ast.Constant)
                and isinstance(argument.value, str)
                for argument in arguments
            ):
                invocations.append(
                    _quoted_process_wrapper_body(
                        [arguments[0].value]
                        + [argument.value for argument in arguments[2:]]
                    )
                )
            continue

        if module == "os" and function in {
            "execv",
            "execve",
            "execvp",
            "execvpe",
        }:
            if (
                len(node.args) >= 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                argument_vector = _literal_ast_strings(node.args[1])
                if argument_vector:
                    invocations.append(
                        _quoted_process_wrapper_body(
                            [node.args[0].value, *argument_vector[1:]]
                        )
                    )
            continue

        if module == "os" and function in {
            "spawnl",
            "spawnle",
            "spawnlp",
            "spawnlpe",
        }:
            arguments = node.args[1:-1] if function.endswith("e") else node.args[1:]
            if len(arguments) >= 2 and all(
                isinstance(argument, ast.Constant)
                and isinstance(argument.value, str)
                for argument in arguments
            ):
                invocations.append(
                    _quoted_process_wrapper_body(
                        [arguments[0].value]
                        + [argument.value for argument in arguments[2:]]
                    )
                )
            continue

        if module == "os" and function in {
            "spawnv",
            "spawnve",
            "spawnvp",
            "spawnvpe",
        }:
            if (
                len(node.args) >= 3
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                argument_vector = _literal_ast_strings(node.args[2])
                if argument_vector:
                    invocations.append(
                        _quoted_process_wrapper_body(
                            [node.args[1].value, *argument_vector[1:]]
                        )
                    )
            continue

        if module == "os" and function in {"posix_spawn", "posix_spawnp"}:
            if (
                len(node.args) >= 2
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                argument_vector = _literal_ast_strings(node.args[1])
                if argument_vector:
                    invocations.append(
                        _quoted_process_wrapper_body(
                            [node.args[0].value, *argument_vector[1:]]
                        )
                    )
            continue

        if module == "asyncio" and function == "create_subprocess_shell":
            if (
                node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                tokens = _shell_tokens(node.args[0].value)
                if tokens:
                    invocations.append(tokens)
            continue

        if module == "asyncio" and function == "create_subprocess_exec":
            if node.args and all(
                isinstance(argument, ast.Constant)
                and isinstance(argument.value, str)
                for argument in node.args
            ):
                invocations.append(
                    _quoted_process_wrapper_body(
                        [argument.value for argument in node.args]
                    )
                )
            continue

        if module != "subprocess" or function not in {
            "Popen",
            "call",
            "check_call",
            "check_output",
            "getoutput",
            "getstatusoutput",
            "run",
        }:
            continue
        argument_node = node.args[0] if node.args else next(
            (
                keyword.value
                for keyword in node.keywords
                if keyword.arg == "args"
            ),
            None,
        )
        if argument_node is None:
            continue
        if (
            isinstance(argument_node, ast.Constant)
            and isinstance(argument_node.value, str)
        ):
            tokens = _shell_tokens(argument_node.value)
            if tokens:
                invocations.append(tokens)
            continue
        literal_arguments = _literal_ast_strings(argument_node)
        if literal_arguments:
            invocations.append(_quoted_process_wrapper_body(literal_arguments))
            continue
    for nested_source in nested_sources:
        nested_imports, nested_invocations = _python_source_capabilities(
            nested_source,
            depth=depth + 1,
        )
        imports_graphify = imports_graphify or nested_imports
        invocations.extend(nested_invocations)
    return imports_graphify, invocations


def _static_quoted_shell_body(token: str, *, shell: str) -> str | None:
    if len(token) < 2 or token[0] != token[-1] or token[0] not in {"'", '"'}:
        return None
    body = token[1:-1]
    if not body or any(marker in body for marker in ("\x00", "\r", "\n", "`", "$", "%")):
        return None
    if shell == "cmd" and any(marker in body for marker in ("!", "^")):
        return None
    if shell in {"bash", "sh"} and token[0] == '"' and "\\" in body:
        return None
    return body


def _static_single_shell_body_tokens(token: str, *, shell: str) -> list[str] | None:
    body = _static_quoted_shell_body(token, shell=shell)
    if body is not None:
        if shell == "powershell" and "@(" in body:
            matches = list(re.finditer(r"@\((?P<arguments>[^()]*)\)", body))
            if len(matches) != 1:
                return None
            match = matches[0]
            if _powershell_literal_arguments([match.group("arguments")]) is None:
                return None
            body = (
                body[: match.start()]
                + match.group("arguments")
                + body[match.end() :]
            )
        return _shell_tokens(body)
    if token != _unquote_shell_token(token) or not re.fullmatch(
        r"[a-zA-Z0-9_./:\\-]+", token
    ):
        return None
    return [token]


def _static_literal_tail(tokens: list[str]) -> list[str] | None:
    if not tokens:
        return None
    joined = " ".join(_unquote_shell_token(token) for token in tokens)
    if any(marker in joined for marker in ("`", "$", "%", "!", "^")):
        return None
    return tokens


def _literal_runner_tail(
    segment: list[str],
    values: list[str],
    *,
    start: int,
    options_with_values: set[str],
) -> list[str] | None:
    valued_options = {option.casefold() for option in options_with_values}
    cursor = start
    while cursor < len(segment):
        option = values[cursor]
        if option == "--":
            cursor += 1
            break
        if not option.startswith("-"):
            break
        if "=" not in option and option in valued_options:
            cursor += 2
        else:
            cursor += 1
    if cursor >= len(segment):
        return None
    return _static_literal_tail(segment[cursor:])


def _powershell_literal_arguments(tokens: list[str]) -> list[str] | None:
    expression = "".join(tokens)
    if not expression or any(marker in expression for marker in ("`", "$", "%")):
        return None
    arguments: list[str] = []
    cursor = 0
    while cursor < len(expression):
        if expression[cursor] not in {"'", '"'}:
            match = re.match(r"[a-zA-Z0-9_./:\\=@+\-]+", expression[cursor:])
            if match is None:
                return None
            arguments.append(match.group(0))
            cursor += len(match.group(0))
        else:
            quote = expression[cursor]
            cursor += 1
            body: list[str] = []
            while cursor < len(expression):
                character = expression[cursor]
                if character == quote:
                    if cursor + 1 < len(expression) and expression[cursor + 1] == quote:
                        body.append(quote)
                        cursor += 2
                        continue
                    cursor += 1
                    break
                body.append(character)
                cursor += 1
            else:
                return None
            arguments.append("".join(body))
        if cursor == len(expression):
            break
        if expression[cursor] != ",":
            return None
        cursor += 1
        if cursor == len(expression):
            return None
    return arguments or None


def _literal_shell_wrapper_tokens(segment: list[str]) -> list[str] | None:
    if not segment:
        return None
    values = [_unquote_shell_token(token).casefold() for token in segment]
    executable = _shell_command_name(values[0])

    if executable == "env":
        command_at = 1
        if command_at < len(segment) and values[command_at] == "--":
            command_at += 1
        while command_at < len(segment) and re.fullmatch(
            r"[a-z_][a-z0-9_]*=[^`$%!^]*", values[command_at]
        ):
            command_at += 1
        if command_at >= len(segment) or values[command_at].startswith("-"):
            return None
        return _static_literal_tail(segment[command_at:])

    if executable == "corepack":
        return _literal_runner_tail(
            segment,
            values,
            start=1,
            options_with_values={"--install-directory"},
        )

    if executable == "wsl":
        return _literal_runner_tail(
            segment,
            values,
            start=1,
            options_with_values={
                "-d",
                "-u",
                "--cd",
                "--distribution",
                "--shell-type",
                "--user",
            },
        )

    if executable == "busybox":
        return _literal_runner_tail(
            segment,
            values,
            start=1,
            options_with_values=set(),
        )

    if executable in {"call", "nohup"}:
        return _literal_runner_tail(
            segment,
            values,
            start=1,
            options_with_values=set(),
        )

    if executable == "command":
        if any(option in {"-v", "-V"} for option in segment[1:]):
            return None
        return _literal_runner_tail(
            segment,
            values,
            start=1,
            options_with_values=set(),
        )

    if executable == "sudo":
        return _literal_runner_tail(
            segment,
            values,
            start=1,
            options_with_values={
                "-C",
                "-D",
                "-g",
                "-h",
                "-p",
                "-R",
                "-r",
                "-T",
                "-t",
                "-u",
                "--chdir",
                "--chroot",
                "--close-from",
                "--group",
                "--host",
                "--other-user",
                "--prompt",
                "--role",
                "--type",
                "--user",
            },
        )

    if executable in {"exec", "nice", "time", "watch", "setsid", "xargs"}:
        options_with_values = {
            "exec": {"-a"},
            "nice": {"-n", "--adjustment"},
            "time": {"-f", "-o", "--format", "--output"},
            "watch": {"-n", "--interval"},
            "setsid": set(),
            "xargs": {
                "-a",
                "-d",
                "-E",
                "-I",
                "-L",
                "-n",
                "-P",
                "-s",
                "--arg-file",
                "--delimiter",
                "--eof",
                "--max-args",
                "--max-chars",
                "--max-lines",
                "--max-procs",
                "--replace",
            },
        }
        return _literal_runner_tail(
            segment,
            values,
            start=1,
            options_with_values=options_with_values[executable],
        )

    if executable == "timeout":
        tail = _literal_runner_tail(
            segment,
            values,
            start=1,
            options_with_values={"-k", "-s", "--kill-after", "--signal"},
        )
        if tail is None or len(tail) < 2:
            return None
        return _static_literal_tail(tail[1:])

    if executable == "start-process":
        options_with_values = {
            "-argumentlist",
            "-credential",
            "-environment",
            "-redirectstandarderror",
            "-redirectstandardinput",
            "-redirectstandardoutput",
            "-verb",
            "-windowstyle",
            "-workingdirectory",
        }
        target: str | None = None
        filepath_at = next(
            (
                index
                for index, option in enumerate(values[1:], 1)
                if option == "-filepath"
            ),
            None,
        )
        if filepath_at is not None:
            if filepath_at + 1 >= len(segment):
                return None
            target = segment[filepath_at + 1]

        cursor = 1
        argument_at = next(
            (
                index + 1
                for index, option in enumerate(values[1:], 1)
                if option == "-argumentlist"
            ),
            None,
        )
        while cursor < len(segment):
            option = values[cursor]
            if cursor == argument_at or option == "-argumentlist":
                break
            if option == "-filepath":
                cursor += 2
                continue
            if option in options_with_values:
                cursor += 2
                continue
            if option.startswith("-"):
                cursor += 1
                continue
            if target is None:
                target = segment[cursor]
            cursor += 1
        if target is None:
            return None
        command = [target]
        if argument_at is not None:
            argument_end = next(
                (
                    index
                    for index in range(argument_at, len(segment))
                    if not (
                        len(segment[index]) >= 2
                        and segment[index][0] == segment[index][-1]
                        and segment[index][0] in {"'", '"'}
                    )
                    and values[index].startswith("-")
                ),
                len(segment),
            )
            arguments = _powershell_literal_arguments(
                segment[argument_at:argument_end]
            )
            if arguments is None:
                return None
            flattened_arguments = _shell_tokens(" ".join(arguments))
            if not flattened_arguments:
                return None
            command.extend(flattened_arguments)
        return _static_literal_tail(command)

    if executable in {"iex", "invoke-expression"}:
        if len(segment) != 2:
            return None
        return _static_single_shell_body_tokens(segment[1], shell="powershell")

    if executable == "start":
        cursor = 1
        title_skipped = False
        while cursor < len(segment):
            if (
                not title_skipped
                and len(segment[cursor]) >= 2
                and segment[cursor][0] == segment[cursor][-1]
                and segment[cursor][0] in {"'", '"'}
            ):
                title_skipped = True
                cursor += 1
                continue
            if values[cursor].startswith("/"):
                option = values[cursor]
                cursor += 2 if option == "/d" else 1
                continue
            break
        if cursor >= len(segment):
            return None
        return _static_literal_tail(segment[cursor:])

    if executable in _LITERAL_COMMAND_RUNNERS and values[1:2] == ["run"]:
        return _literal_runner_tail(
            segment,
            values,
            start=2,
            options_with_values={
                "-n",
                "--name",
                "-p",
                "--prefix",
                "--cwd",
                "--directory",
                "--python",
                "--project",
            },
        )

    package_runner_commands = {
        "npm": {"exec", "x"},
        "pnpm": {"dlx", "exec"},
        "yarn": {"dlx", "exec"},
        "bun": {"run", "x"},
    }
    if values[1:2] and values[1] in package_runner_commands.get(executable, set()):
        return _literal_runner_tail(
            segment,
            values,
            start=2,
            options_with_values={"-c", "--call", "-p", "--package"},
        )

    if executable == "cmd":
        command_at = next(
            (
                index
                for index, token in enumerate(values[1:], 1)
                if token in {"/c", "/k"}
            ),
            None,
        )
        if command_at is None or command_at + 1 >= len(segment):
            return None
        tail = segment[command_at + 1 :]
        if len(tail) > 1:
            return _static_literal_tail(tail)
        return _static_single_shell_body_tokens(tail[0], shell=executable)

    flags = {
        "powershell": {"-command", "-c"},
        "pwsh": {"-command", "-c"},
        "bash": {"-c", "-lc"},
        "sh": {"-c", "-lc"},
    }
    accepted_flags = flags.get(executable)
    if accepted_flags is None:
        return None
    command_at = next(
        (
            index
            for index, token in enumerate(values[1:], 1)
            if token in accepted_flags
        ),
        None,
    )
    if command_at is None or command_at + 2 != len(segment):
        return None
    return _static_single_shell_body_tokens(
        segment[command_at + 1], shell=executable
    )


_MAX_STATIC_COMMAND_DEPTH = 8


def _literal_command_segments(tokens: list[str]) -> list[list[str]]:
    separators = {"|", "&", ";", "&&", "||", "<", ">", ">>", "(", ")"}
    segments: list[list[str]] = []
    current: list[str] = []
    for token in tokens:
        if token in separators:
            if current:
                segments.append(current)
                current = []
        else:
            current.append(token)
    if current:
        segments.append(current)
    return segments


def _matches_command_prefix(
    arguments: list[str], prefixes: set[tuple[str, ...]]
) -> bool:
    return any(arguments[: len(prefix)] == list(prefix) for prefix in prefixes)


def _forbidden_capability_command(
    command: str, *, orchestrator: bool
) -> str | None:
    """Return a reason for raw Graphify or orchestrator-side install bypasses."""

    tokens = _shell_tokens(command)
    if not tokens:
        return None
    return _forbidden_capability_tokens(tokens, orchestrator=orchestrator, depth=0)


def _forbidden_capability_tokens(
    tokens: list[str], *, orchestrator: bool, depth: int
) -> str | None:
    for raw_segment in _literal_command_segments(tokens):
        nested = _literal_shell_wrapper_tokens(raw_segment)
        if nested is not None:
            if depth >= _MAX_STATIC_COMMAND_DEPTH:
                return "statically nested capability command exceeds the safe analysis depth"
            nested_reason = _forbidden_capability_tokens(
                nested,
                orchestrator=orchestrator,
                depth=depth + 1,
            )
            if nested_reason is not None:
                return nested_reason

        raw_values = [_unquote_shell_token(token) for token in raw_segment]
        values = [value.casefold() for value in raw_values]
        executable = _shell_command_name(values[0])
        arguments = values[1:]
        raw_arguments = raw_values[1:]
        python_launcher = executable == "py" or bool(
            re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable)
        )
        if executable == "graphify":
            return "raw Graphify commands must go through the bundled hardened adapter"
        if python_launcher:
            for index, argument in enumerate(arguments[:-1]):
                if argument == "-m" and _graphify_module(arguments[index + 1]):
                    return "raw Graphify commands must go through the bundled hardened adapter"
                if argument != "-c":
                    continue
                imports_graphify, invocations = _python_source_capabilities(
                    raw_arguments[index + 1]
                )
                if imports_graphify:
                    return "raw Graphify commands must go through the bundled hardened adapter"
                for invocation in invocations:
                    if depth >= _MAX_STATIC_COMMAND_DEPTH:
                        return (
                            "statically nested capability command exceeds the safe analysis depth"
                        )
                    nested_reason = _forbidden_capability_tokens(
                        invocation,
                        orchestrator=orchestrator,
                        depth=depth + 1,
                    )
                    if nested_reason is not None:
                        return nested_reason
        worker_invocation = executable == "graphify_worker.py" or (
            python_launcher
            and any(
                Path(argument).name.casefold() == "graphify_worker.py"
                for argument in raw_arguments
            )
        )
        worker_write = any(
            arguments[index : index + 2]
            in (["--action", "build-code"], ["--action", "refresh-code"])
            for index in range(len(arguments) - 1)
        ) or any(
            argument in {"--action=build-code", "--action=refresh-code"}
            for argument in arguments
        )
        if worker_invocation and worker_write:
            return "Graphify map writes must go through the bundled hardened adapter"

        if not orchestrator:
            continue
        if executable == "npx" and "skills" in arguments:
            return "the engineering-orchestrator may not run the third-party Skills CLI"
        if (
            executable == "npm"
            and arguments[:1] in (["exec"], ["x"])
            and "skills" in arguments[1:]
        ):
            return "the engineering-orchestrator may not run the third-party Skills CLI"
        if (
            executable == "pnpm"
            and arguments[:1] == ["dlx"]
            and "skills" in arguments[1:]
        ):
            return "the engineering-orchestrator may not run the third-party Skills CLI"
        if executable == "pnpm" and "dlx" in arguments and any(
            arguments[index] == "--package"
            and index + 1 < len(arguments)
            and arguments[index + 1] == "skills"
            or arguments[index] == "--package=skills"
            for index in range(len(arguments))
        ):
            return "the engineering-orchestrator may not run the third-party Skills CLI"
        if (
            executable in {"yarn", "bun"}
            and arguments[:1] in (["dlx"], ["x"])
            and "skills" in arguments[1:]
        ):
            return "the engineering-orchestrator may not run the third-party Skills CLI"
        if executable == "uv" and any(
            token in arguments for token in ("install", "uninstall", "upgrade")
        ):
            return "the engineering-orchestrator may not install or update dependencies"
        if python_launcher and any(
            arguments[index : index + 2] == ["-m", "uv"]
            for index in range(len(arguments) - 1)
        ) and any(
            token in arguments for token in ("install", "uninstall", "upgrade")
        ):
            return "the engineering-orchestrator may not install or update dependencies"
        pip_invocation = executable == "pipx" or bool(
            re.fullmatch(r"pip(?:\d+(?:\.\d+)*)?", executable)
        )
        if python_launcher:
            pip_invocation = pip_invocation or any(
                arguments[index : index + 2] == ["-m", module]
                for module in ("pip", "pipx")
                for index in range(len(arguments) - 1)
            )
        if pip_invocation and any(
            token in arguments for token in ("install", "uninstall", "upgrade")
        ):
            return "the engineering-orchestrator may not install or update dependencies"
        if executable == "install-module" or (
            executable == "go"
            and arguments[:1] == ["install"]
            and any("@" in argument for argument in arguments[1:])
        ):
            return "the engineering-orchestrator may not install or update dependencies"
        mutation_prefixes = _DEPENDENCY_MUTATION_PREFIXES.get(executable)
        if mutation_prefixes is not None and _matches_command_prefix(
            arguments, mutation_prefixes
        ):
            return "the engineering-orchestrator may not install or update dependencies"
        if executable == "uvx" and any(
            not token.startswith("-") for token in arguments
        ):
            return "the engineering-orchestrator may not install or execute ephemeral dependencies"
        if executable == "codex" and any(
            token in arguments for token in ("plugin", "plugins", "skill", "skills", "mcp")
        ):
            return "the engineering-orchestrator may not mutate Codex capabilities"
    return None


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


def _js_call_argument(source: str, start: int) -> tuple[str, int] | None:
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
            elif (
                quote == "`"
                and character == "$"
                and index + 1 < len(source)
                and source[index + 1] == "{"
            ):
                return None
            elif character == quote:
                quote = None
            continue
        if character in {"'", '"', "`"}:
            quote = character
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth == 0:
                return source[start:index], index + 1
    return None


def _static_js_literal_value(
    literal_match: re.Match[str], *, allow_template_newlines: bool = False
) -> str | None:
    quote = literal_match.group("quote")
    body = literal_match.group("body")
    if quote == "`":
        if "${" in body or "\x00" in body or (
            not allow_template_newlines
            and any(character in body for character in ("\r", "\n"))
        ):
            return None
        if literal_match.group("raw") is not None:
            return body
        if "\\" in body:
            return None
        return body
    literal = quote + body + quote
    try:
        value = ast.literal_eval(literal)
    except (SyntaxError, ValueError):
        return None
    return value if isinstance(value, str) else None


def _static_orchestrated_shell_commands(source: str) -> list[str]:
    commands: list[str] = []
    cursor = 0
    while match := _JS_SHELL_CALL.search(source, cursor):
        extracted = _js_call_argument(source, match.end())
        if extracted is None:
            cursor = match.end()
            continue
        argument, cursor = extracted
        matches = list(_JS_COMMAND_LITERAL.finditer(argument))
        if len(matches) != 1:
            continue
        literal_match = matches[0]
        stripped_argument = argument.strip()
        if not stripped_argument.startswith("{") or not stripped_argument.endswith("}"):
            continue
        literal_tail = argument[literal_match.end() :].lstrip()
        if (
            "..." in argument
            or len(_JS_COMMAND_PROPERTY.findall(argument)) != 1
            or not literal_tail.startswith((",", "}"))
        ):
            continue
        command = _static_js_literal_value(literal_match)
        if command is not None:
            commands.append(command)
    return commands


def _static_orchestrated_apply_patch_bodies(source: str) -> list[str]:
    patches: list[str] = []
    cursor = 0
    while match := _JS_APPLY_PATCH_CALL.search(source, cursor):
        extracted = _js_call_argument(source, match.end())
        if extracted is None:
            cursor = match.end()
            continue
        argument, cursor = extracted
        literal_match = _JS_STRING_LITERAL.fullmatch(argument.strip())
        if literal_match is None:
            continue
        body = _static_js_literal_value(
            literal_match, allow_template_newlines=True
        )
        if body is not None:
            patches.append(body)
    return patches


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


def _project_relative_path_state(
    raw_path: str, *, project_root: Path
) -> tuple[Literal["inside", "outside", "dynamic"], str | None]:
    """Classify a path as project-local, definitely unsafe, or dynamic."""

    value = _unquote_shell_token(raw_path.strip())
    if any(marker in value for marker in ("$", "%", "`", "*", "?", "[", "]", "{", "}")):
        return "dynamic", None
    if not value or any(ord(character) < 32 for character in value):
        return "outside", None
    try:
        canonical_root = project_root.resolve(strict=True)
        if os.name == "nt":
            if (
                PurePosixPath(value).is_absolute()
                and not PureWindowsPath(value).is_absolute()
            ):
                return "outside", None
        elif PureWindowsPath(value).is_absolute():
            return "outside", None
        supplied = Path(value.replace("\\", os.sep))
        candidate = supplied if supplied.is_absolute() else canonical_root / supplied
        canonical = candidate.resolve(strict=False)
        relative = canonical.relative_to(canonical_root)
    except (OSError, RuntimeError, TypeError, ValueError):
        return "outside", None
    rendered = relative.as_posix()
    if not rendered or rendered == ".":
        return "outside", None
    return "inside", rendered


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
    if _parse_graphify_adapter_shell_command(command, project_root=project_root) is not None:
        return "graphify-adapter", [], "managed Graphify adapter command"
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
    orchestrated_commands: list[str] = []
    orchestrated_patches: list[str] = []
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
            orchestrated_commands = _static_orchestrated_shell_commands(source)
            orchestrated_patches = _static_orchestrated_apply_patch_bodies(source)
            classification = "ambiguous"
            reason = "orchestrated script side effects cannot be resolved reliably"

    if normalized_tool == "exec":
        nested_calls = [
            ("shell_command", {"command": nested_command})
            for nested_command in orchestrated_commands
        ] + [
            ("apply_patch", {"patch": patch_body})
            for patch_body in orchestrated_patches
        ]
        for nested_tool, nested_input in nested_calls:
            nested_result = _organization_pretool_guard(
                workforce,
                {
                    **payload,
                    "tool_name": nested_tool,
                    "tool_input": nested_input,
                },
                binding,
            )
            if nested_result:
                return nested_result

    forbidden_reason: str | None = None
    if (
        normalized_tool != "exec"
        and command is not None
        and classification != "graphify-adapter"
    ):
        forbidden_reason = _forbidden_capability_command(
            command,
            orchestrator=binding["alias"] == "engineering-orchestrator",
        )
    if forbidden_reason is not None:
        policy_for_audit = policy if policy["valid"] else {
            **policy,
            "organization_id": policy.get("organization_id"),
        }
        _organization_guard_audit(
            workforce,
            binding,
            policy_for_audit,
            event_type="ORGANIZATION_WRITE_DENIED",
            tool_name=tool_name,
            tool_use_id=payload.get("tool_use_id"),
            decision="DENY",
            reason=forbidden_reason,
            command=command,
        )
        return _deny_organization_write(
            "ORCHESTRATOR_CAPABILITY_COMMAND_FORBIDDEN: " + forbidden_reason + "."
        )

    if classification in {"irrelevant", "read", "workforce", "graphify-adapter"}:
        return {}
    if not policy["valid"]:
        return _deny_organization_write(
            "ORGANIZATION_OWNERSHIP_INVALID: the current ownership policy is missing, corrupt, or inconsistent."
        )
    if (
        binding["alias"] == "engineering-orchestrator"
        and policy["ownership_status"] != "FINAL"
    ):
        _organization_guard_audit(
            workforce,
            binding,
            policy,
            event_type="ORGANIZATION_WRITE_DENIED",
            tool_name=tool_name,
            tool_use_id=payload.get("tool_use_id"),
            decision="DENY",
            reason="engineering-orchestrator writes require FINAL ownership",
            command=command,
            paths=raw_paths,
        )
        return _deny_organization_write(
            "ORGANIZATION_OWNERSHIP_NOT_FINAL: the engineering-orchestrator may only communicate and use read-only adapters until ownership is FINAL."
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
    dynamic_write_path = False
    for raw_path in raw_paths or []:
        path_state, normalized = _project_relative_path_state(
            raw_path, project_root=workforce.project_root
        )
        if path_state == "outside" and not git_output_paths:
            reason = "literal write target escapes the project root"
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
                "PROJECT_PATH_ESCAPE: write targets must stay within the project root."
            )
        if path_state != "inside":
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
            dynamic_write_path = True
            continue
        assert normalized is not None
        normalized_paths.append(normalized)

    denied_reason: str | None = None
    for path in normalized_paths:
        path_key = path.casefold() if os.name == "nt" else path
        if path_key == ".agent-workforce" or path_key.startswith(".agent-workforce/"):
            denied_reason = f"SYSTEM_MANAGED_PATH: {path} cannot be edited directly."
            break
        if (
            binding["alias"] == "engineering-orchestrator"
            and (path_key == "graphify-out" or path_key.startswith("graphify-out/"))
        ):
            denied_reason = (
                f"GRAPHIFY_ADAPTER_REQUIRED: {path} may only be written by the "
                "bundled hardened Graphify adapter."
            )
            break
        owner = _ownership_owner(policy["entries"], path)
        if owner is None:
            denied_reason = f"UNOWNED_PATH: {path} is not assigned by ownership revision {policy['ownership_revision']}."
            break
        if owner != binding["alias"]:
            denied_reason = f"OWNERSHIP_VIOLATION: {path} belongs to {owner}, not {binding['alias']}."
            break

    decision = (
        "DENY"
        if denied_reason
        else "AUDIT_ALLOW" if dynamic_write_path else "ALLOW"
    )
    must_audit = (
        denied_reason is not None
        or dynamic_write_path
        or policy["ownership_status"] == "DRAFT"
        or git_output_paths
    )
    recorded = True
    if must_audit:
        if denied_reason:
            event_type = "ORGANIZATION_WRITE_DENIED"
        elif dynamic_write_path:
            event_type = "ORGANIZATION_AMBIGUOUS_WRITE_AUDITED"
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
                    "a write target contains expansion syntax and cannot be resolved reliably"
                    if dynamic_write_path
                    else (
                        "release-manager Git output path passed ownership boundaries"
                        if git_output_paths
                        else "DRAFT ownership policy applied to an owned literal path"
                    )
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
        if dynamic_write_path:
            return _deny_organization_write(
                "ORGANIZATION_AUDIT_UNAVAILABLE: unresolved target paths cannot proceed without a durable audit record."
            )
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
        if classification in {"read", "workforce", "graphify-adapter"}:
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
