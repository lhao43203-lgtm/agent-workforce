from __future__ import annotations

import argparse
import contextlib
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, TextIO

from .appserver import CodexAppServerPlatform
from .graphify_adapter import (
    inspect_graphify_runtime,
    public_graphify_runtime_status,
)
from .git_broker import run_git_broker
from .platform_doctor import run_platform_doctor
from .service import Workforce, WorkforceError


MAX_INPUT_BYTES = 1024 * 1024


class CliError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
        exit_code: int = 2,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}
        self.exit_code = exit_code


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise CliError("CLI_USAGE", message)


def _add_input_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--input", metavar="PATH", help="Read the JSON body from PATH")


def build_parser() -> argparse.ArgumentParser:
    parser = JsonArgumentParser(prog="workforce", description="Manage a durable agent workforce")
    parser.add_argument(
        "--project-root",
        default=".",
        help="Project whose .agent-workforce state should be used (default: current directory)",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    init_parser = commands.add_parser("init", help="Initialize workforce state")
    _add_input_argument(init_parser)

    role_parser = commands.add_parser("role", help="Manage roles")
    role_commands = role_parser.add_subparsers(dest="role_command", required=True)
    role_register = role_commands.add_parser("register", help="Register a role and first employee")
    _add_input_argument(role_register)
    role_status = role_commands.add_parser("status", help="Show role status")
    role_status.add_argument("role", help="Role ID or alias")
    role_claim_template = role_commands.add_parser(
        "claim-template", help="Claim an approved vacant organization slot"
    )
    role_claim_template.add_argument("slot_id", help="Canonical organization slot ID")
    _add_input_argument(role_claim_template)
    role_handbook = role_commands.add_parser("handbook", help="Manage the current role handbook")
    role_handbook_commands = role_handbook.add_subparsers(
        dest="role_handbook_command", required=True
    )
    role_handbook_sync = role_handbook_commands.add_parser(
        "sync-template", help="Confirm the pending organization template handbook"
    )
    _add_input_argument(role_handbook_sync)

    organization_parser = commands.add_parser(
        "organization", help="Manage a reusable organization template"
    )
    organization_commands = organization_parser.add_subparsers(
        dest="organization_command", required=True
    )
    organization_template = organization_commands.add_parser(
        "template", help="Inspect bundled organization templates"
    )
    organization_template_commands = organization_template.add_subparsers(
        dest="organization_template_command", required=True
    )
    organization_template_commands.add_parser("list", help="List bundled templates")
    organization_template_show = organization_template_commands.add_parser(
        "show", help="Show one bundled template"
    )
    organization_template_show.add_argument("template_id")
    organization_template_show.add_argument("--version", type=int, required=True)
    organization_bootstrap = organization_commands.add_parser(
        "bootstrap", help="Adopt a bundled organization template"
    )
    organization_bootstrap.add_argument("template_id")
    organization_bootstrap.add_argument("--version", type=int, required=True)
    _add_input_argument(organization_bootstrap)
    organization_commands.add_parser("status", help="Show organization slots and health")
    organization_ownership = organization_commands.add_parser(
        "ownership", help="Manage directory ownership"
    )
    organization_ownership_commands = organization_ownership.add_subparsers(
        dest="organization_ownership_command", required=True
    )
    organization_ownership_finalize = organization_ownership_commands.add_parser(
        "finalize", help="Finalize ADR-approved Monorepo ownership"
    )
    _add_input_argument(organization_ownership_finalize)
    organization_onboarding = organization_commands.add_parser(
        "onboarding", help="Manage degraded onboarding"
    )
    organization_onboarding_commands = organization_onboarding.add_subparsers(
        dest="organization_onboarding_command", required=True
    )
    organization_ticket = organization_onboarding_commands.add_parser(
        "ticket", help="Issue a one-time manual slot claim ticket"
    )
    organization_ticket.add_argument("slot_id")
    _add_input_argument(organization_ticket)
    organization_upgrade = organization_commands.add_parser(
        "upgrade", help="Stage an approved organization template upgrade"
    )
    organization_upgrade.add_argument("template_id")
    organization_upgrade.add_argument("--version", type=int, required=True)
    _add_input_argument(organization_upgrade)

    task_parser = commands.add_parser("task", help="Manage tasks")
    task_commands = task_parser.add_subparsers(dest="task_command", required=True)
    task_create = task_commands.add_parser("create", help="Create a task owned by this role")
    _add_input_argument(task_create)
    task_update = task_commands.add_parser("update", help="Update an owned task")
    task_update.add_argument("task_id")
    _add_input_argument(task_update)
    task_list = task_commands.add_parser("list", help="List tasks")
    task_list.add_argument("--role", help="Filter by role ID or alias")
    task_list.add_argument("--status", help="Filter by task status")
    task_list.add_argument("--limit", type=int, default=100)
    task_list.add_argument(
        "--after",
        dest="after_task_id",
        help="Continue after the last canonical task ID from the previous page",
    )

    message_parser = commands.add_parser("message", help="Route messages by role")
    message_commands = message_parser.add_subparsers(dest="message_command", required=True)
    message_send = message_commands.add_parser("send", help="Send a message to a role")
    message_send.add_argument("recipient", help="Recipient role ID or alias")
    _add_input_argument(message_send)
    message_receive = message_commands.add_parser("receive", help="Receive queued messages")
    message_receive.add_argument("--limit", type=int, default=10)
    message_receive.add_argument(
        "--message-id",
        help="Lease only this canonical message ID (used by durable wake-ups)",
    )
    message_ack = message_commands.add_parser("ack", help="Acknowledge a delivered message")
    message_ack.add_argument("message_id")
    _add_input_argument(message_ack)

    handoff_parser = commands.add_parser("handoff", help="Manage role succession")
    handoff_commands = handoff_parser.add_subparsers(dest="handoff_command", required=True)
    handoff_prepare = handoff_commands.add_parser("prepare", help="Seal a retiring employee handoff")
    handoff_prepare.add_argument("rotation_id")
    _add_input_argument(handoff_prepare)
    handoff_claim = handoff_commands.add_parser("claim", help="Claim a sealed handoff")
    handoff_claim.add_argument("rotation_id")
    _add_input_argument(handoff_claim)
    handoff_commit = handoff_commands.add_parser("commit", help="Commit an acknowledged handoff")
    handoff_commit.add_argument("rotation_id")

    history_parser = commands.add_parser("history", help="Inspect sealed conversation history")
    history_commands = history_parser.add_subparsers(dest="history_command", required=True)
    history_show = history_commands.add_parser("show", help="Show archived employee history")
    history_show.add_argument("employee_id")
    _add_input_argument(history_show)
    history_verify = history_commands.add_parser("verify", help="Verify an employee archive")
    history_verify.add_argument("employee_id")

    device_parser = commands.add_parser("device", help="Move a sealed project to another device")
    device_commands = device_parser.add_subparsers(dest="device_command", required=True)
    device_commands.add_parser("prepare", help="Fence and seal the source project for copying")
    device_claim = device_commands.add_parser(
        "claim", help="Claim one transferred role from a fresh target task"
    )
    device_claim.add_argument("role", help="Canonical role ID or alias to claim")
    _add_input_argument(device_claim)

    git_parser = commands.add_parser("git", help="Run the managed v3 Git broker")
    git_commands = git_parser.add_subparsers(dest="git_command", required=True)
    git_commands.add_parser("broker", help="Execute one exact Git operation from JSON stdin")

    commands.add_parser("doctor", help="Check database health and invariants")
    commands.add_parser("reconcile", help="Repair recoverable incomplete lifecycle work")

    return parser


def _read_limited_text(stream: TextIO) -> str:
    text = stream.read(MAX_INPUT_BYTES + 1)
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise CliError("INVALID_JSON_BODY", "JSON input must be valid UTF-8") from exc
    if size > MAX_INPUT_BYTES:
        raise CliError(
            "INPUT_TOO_LARGE",
            "JSON input exceeds the 1 MiB limit",
            details={"maxBytes": MAX_INPUT_BYTES},
        )
    return text


def _read_input_file(path: str) -> str:
    input_path = Path(path)
    try:
        if input_path.stat().st_size > MAX_INPUT_BYTES:
            raise CliError(
                "INPUT_TOO_LARGE",
                "JSON input exceeds the 1 MiB limit",
                details={"maxBytes": MAX_INPUT_BYTES},
            )
        with input_path.open("rb") as handle:
            raw = handle.read(MAX_INPUT_BYTES + 1)
    except CliError:
        raise
    except OSError as exc:
        raise CliError(
            "INPUT_UNREADABLE",
            f"Cannot read JSON input file: {input_path}",
            details={"path": str(input_path)},
        ) from exc
    if len(raw) > MAX_INPUT_BYTES:
        raise CliError(
            "INPUT_TOO_LARGE",
            "JSON input exceeds the 1 MiB limit",
            details={"maxBytes": MAX_INPUT_BYTES},
        )
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CliError("INVALID_JSON_BODY", "JSON input must be valid UTF-8") from exc


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"non-standard JSON constant: {value}")


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


def _json_body(args: argparse.Namespace, stdin: TextIO, *, required: bool = True) -> dict[str, Any]:
    if getattr(args, "input", None):
        text = _read_input_file(args.input)
    elif not required and stdin.isatty():
        return {}
    else:
        text = _read_limited_text(stdin)
    if not text.strip():
        if not required:
            return {}
        raise CliError("JSON_BODY_REQUIRED", "A JSON object is required on stdin or via --input")
    try:
        value = json.loads(
            text,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_reject_duplicate_json_keys,
        )
    except json.JSONDecodeError as exc:
        raise CliError(
            "INVALID_JSON_BODY",
            "Input is not valid JSON",
            details={"line": exc.lineno, "column": exc.colno},
        ) from exc
    except (RecursionError, ValueError) as exc:
        raise CliError("INVALID_JSON_BODY", "Input is not valid JSON") from exc
    if not isinstance(value, dict):
        raise CliError("INVALID_JSON_BODY", "JSON input must be an object")
    return value


def _validate_fields(
    body: dict[str, Any],
    *,
    required: set[str] = frozenset(),
    optional: set[str] = frozenset(),
) -> None:
    missing = sorted(required - body.keys())
    unexpected = sorted(body.keys() - required - optional)
    if missing or unexpected:
        raise CliError(
            "INVALID_JSON_BODY",
            "JSON body fields do not match the command contract",
            details={"missing": missing, "unexpected": unexpected},
        )


def _required_string(body: dict[str, Any], field: str) -> str:
    value = body.get(field)
    if not isinstance(value, str) or not value.strip():
        raise CliError(
            "INVALID_JSON_BODY",
            f"{field} must be a non-empty string",
            details={"field": field},
        )
    return value


def _optional_string(body: dict[str, Any], field: str) -> str | None:
    value = body.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise CliError(
            "INVALID_JSON_BODY",
            f"{field} must be a string",
            details={"field": field},
        )
    return value


def _required_integer(body: dict[str, Any], field: str) -> int:
    value = body.get(field)
    if isinstance(value, bool) or not isinstance(value, int):
        raise CliError(
            "INVALID_JSON_BODY",
            f"{field} must be an integer",
            details={"field": field},
        )
    return value


def _session_identity(environ: Mapping[str, str]) -> str:
    for name in ("CODEX_THREAD_ID", "CODEX_SESSION_ID"):
        value = environ.get(name, "").strip()
        if value:
            return value
    raise CliError(
        "IDENTITY_REQUIRED",
        "Set CODEX_THREAD_ID or CODEX_SESSION_ID for commands that act as an employee",
        details={"environmentVariables": ["CODEX_THREAD_ID", "CODEX_SESSION_ID"]},
    )


def _session_capability(environ: Mapping[str, str]) -> str:
    value = environ.get("AGENT_WORKFORCE_SESSION_CAPABILITY", "").strip()
    if value:
        return value
    raise CliError(
        "SESSION_CAPABILITY_REQUIRED",
        "Set AGENT_WORKFORCE_SESSION_CAPABILITY for employee mutation commands",
        details={"environmentVariable": "AGENT_WORKFORCE_SESSION_CAPABILITY"},
        exit_code=3,
    )


def _requires_session_capability(args: argparse.Namespace) -> bool:
    if args.command == "organization":
        return (
            args.organization_command == "upgrade"
            or (
                args.organization_command == "ownership"
                and args.organization_ownership_command == "finalize"
            )
        )
    if args.command == "role" and args.role_command == "handbook":
        return True
    if args.command in {"task", "message"}:
        return not (args.command == "task" and args.task_command == "list")
    if args.command == "handoff":
        return args.handoff_command == "prepare"
    if args.command == "history":
        return args.history_command == "show"
    if args.command == "git":
        return args.git_command == "broker"
    return False


def _is_organization_onboarding_ticket(args: argparse.Namespace) -> bool:
    return (
        args.command == "organization"
        and args.organization_command == "onboarding"
        and args.organization_onboarding_command == "ticket"
    )


def _dispatch(
    workforce: Workforce,
    args: argparse.Namespace,
    *,
    stdin: TextIO,
    environ: Mapping[str, str],
    device_platform_factory: Callable[[], Any] | None = None,
) -> tuple[str, Any]:
    if args.command == "init":
        body = _json_body(args, stdin, required=False)
        _validate_fields(body, optional={"mode"})
        mode = body.get("mode", "auto")
        if not isinstance(mode, str):
            raise CliError("INVALID_JSON_BODY", "mode must be a string", details={"field": "mode"})
        return "INITIALIZED", workforce.initialize(mode=mode)

    if (
        args.command == "organization"
        and args.organization_command == "template"
        and args.organization_template_command == "list"
    ):
        return "ORGANIZATION_TEMPLATES_LISTED", workforce.organization_template_list()

    if (
        args.command == "organization"
        and args.organization_command == "template"
        and args.organization_template_command == "show"
    ):
        return "ORGANIZATION_TEMPLATE_SHOWN", workforce.organization_template_show(
            args.template_id, args.version
        )

    if args.command == "organization" and args.organization_command == "bootstrap":
        body = _json_body(args, stdin)
        _validate_fields(body, required={"command_id"})
        return "ORGANIZATION_BOOTSTRAPPED", workforce.organization_bootstrap(
            template_id=args.template_id,
            template_version=args.version,
            command_id=_required_string(body, "command_id"),
            session_id=_session_identity(environ),
            controller_session_capability=(
                environ.get("AGENT_WORKFORCE_SESSION_CAPABILITY", "").strip() or None
            ),
        )

    if args.command == "organization" and args.organization_command == "status":
        return "ORGANIZATION_STATUS", workforce.organization_status()

    ticket_issuer_capability: str | None = None
    if _is_organization_onboarding_ticket(args):
        ticket_issuer_capability = _session_capability(environ)
    elif _requires_session_capability(args):
        authenticated_session_id = _session_identity(environ)
        authenticated_session = workforce.authenticate_session(
            authenticated_session_id, _session_capability(environ)
        )
        authenticated_session = {
            **authenticated_session,
            "session_id": authenticated_session_id,
        }
    else:
        authenticated_session = None

    if args.command == "git" and args.git_command == "broker":
        assert authenticated_session is not None
        body = _json_body(args, stdin)
        return "GIT_BROKER_COMPLETED", run_git_broker(
            workforce,
            identity=authenticated_session,
            request=body,
        )

    if (
        args.command == "organization"
        and args.organization_command == "ownership"
        and args.organization_ownership_command == "finalize"
    ):
        body = _json_body(args, stdin)
        _validate_fields(
            body,
            required={
                "command_id",
                "request_id",
                "adr_task_id",
                "ownership",
                "approval_message_ids",
            },
        )
        ownership = body["ownership"]
        approval_message_ids = body["approval_message_ids"]
        if not isinstance(ownership, list) or not isinstance(approval_message_ids, list):
            raise CliError(
                "INVALID_JSON_BODY",
                "ownership and approval_message_ids must be arrays",
            )
        return "ORGANIZATION_OWNERSHIP_FINALIZED", workforce.organization_ownership_finalize(
            session_id=_session_identity(environ),
            command_id=_required_string(body, "command_id"),
            request_id=_required_string(body, "request_id"),
            adr_task_id=_required_string(body, "adr_task_id"),
            ownership=ownership,
            approval_message_ids=approval_message_ids,
        )

    if args.command == "organization" and args.organization_command == "upgrade":
        body = _json_body(args, stdin)
        _validate_fields(
            body,
            required={
                "command_id",
                "request_id",
                "source_task_id",
                "approval_message_ids",
            },
        )
        approval_message_ids = body["approval_message_ids"]
        if not isinstance(approval_message_ids, list):
            raise CliError(
                "INVALID_JSON_BODY", "approval_message_ids must be an array"
            )
        return "ORGANIZATION_UPGRADE_STAGED", workforce.organization_upgrade(
            session_id=_session_identity(environ),
            template_id=args.template_id,
            template_version=args.version,
            command_id=_required_string(body, "command_id"),
            request_id=_required_string(body, "request_id"),
            source_task_id=_required_string(body, "source_task_id"),
            approval_message_ids=approval_message_ids,
        )

    if (
        args.command == "role"
        and args.role_command == "handbook"
        and args.role_handbook_command == "sync-template"
    ):
        body = _json_body(args, stdin)
        _validate_fields(body, required={"command_id"})
        return "ROLE_HANDBOOK_TEMPLATE_SYNCED", workforce.role_handbook_sync_template(
            session_id=_session_identity(environ),
            command_id=_required_string(body, "command_id"),
        )

    if (
        args.command == "organization"
        and args.organization_command == "onboarding"
        and args.organization_onboarding_command == "ticket"
    ):
        if args.input:
            raise CliError(
                "SECRET_INPUT_FILE_FORBIDDEN",
                "Onboarding ticket commands must read their body from ephemeral stdin",
            )
        body = _json_body(args, stdin)
        _validate_fields(body, required={"command_id", "target_session_id"})
        return (
            "ORGANIZATION_ONBOARDING_TICKET_ISSUED",
            workforce.organization_onboarding_ticket(
                slot_id=args.slot_id,
                command_id=_required_string(body, "command_id"),
                issuer_session_id=_session_identity(environ),
                issuer_session_capability=ticket_issuer_capability,
                target_session_id=_required_string(body, "target_session_id"),
            ),
        )

    if args.command == "role" and args.role_command == "claim-template":
        if args.input:
            raise CliError(
                "SECRET_INPUT_FILE_FORBIDDEN",
                "Template claim credentials must be passed through ephemeral stdin",
            )
        body = _json_body(args, stdin)
        _validate_fields(
            body,
            required={
                "command_id",
                "claim_token",
                "session_capability",
                "acceptance",
            },
        )
        acceptance = body["acceptance"]
        if not isinstance(acceptance, dict):
            raise CliError(
                "INVALID_JSON_BODY", "acceptance must be an object", details={"field": "acceptance"}
            )
        return "ROLE_TEMPLATE_CLAIMED", workforce.claim_template_role(
            slot_id=args.slot_id,
            session_id=_session_identity(environ),
            claim_token=_required_string(body, "claim_token"),
            session_capability=_required_string(body, "session_capability"),
            acceptance=acceptance,
            command_id=_required_string(body, "command_id"),
        )

    if args.command == "role" and args.role_command == "register":
        body = _json_body(args, stdin)
        _validate_fields(body, required={"alias", "display_name", "handbook"})
        handbook = body["handbook"]
        if not isinstance(handbook, dict):
            raise CliError(
                "INVALID_JSON_BODY", "handbook must be an object", details={"field": "handbook"}
            )
        return "ROLE_REGISTERED", workforce.register_role(
            alias=_required_string(body, "alias"),
            display_name=_required_string(body, "display_name"),
            handbook=handbook,
            session_id=_session_identity(environ),
        )

    if args.command == "role" and args.role_command == "status":
        return "ROLE_STATUS", workforce.role_status(args.role)

    if args.command == "task" and args.task_command == "create":
        body = _json_body(args, stdin)
        _validate_fields(
            body,
            required={"objective", "acceptance_criteria"},
            optional={"status", "command_id"},
        )
        criteria = body["acceptance_criteria"]
        if not isinstance(criteria, list) or not criteria or not all(
            isinstance(item, str) and item.strip() for item in criteria
        ):
            raise CliError(
                "INVALID_JSON_BODY",
                "acceptance_criteria must be a non-empty list of non-empty strings",
                details={"field": "acceptance_criteria"},
            )
        status = body.get("status", "READY")
        if not isinstance(status, str):
            raise CliError("INVALID_JSON_BODY", "status must be a string", details={"field": "status"})
        return "TASK_CREATED", workforce.create_task(
            session_id=_session_identity(environ),
            objective=_required_string(body, "objective"),
            acceptance_criteria=criteria,
            status=status,
            command_id=_optional_string(body, "command_id"),
        )

    if args.command == "task" and args.task_command == "update":
        body = _json_body(args, stdin)
        _validate_fields(
            body,
            required={"expected_version"},
            optional={"status", "checkpoint", "artifacts", "verification", "command_id"},
        )
        artifacts = body.get("artifacts")
        verification = body.get("verification")
        if artifacts is not None and not isinstance(artifacts, list):
            raise CliError(
                "INVALID_JSON_BODY", "artifacts must be an array", details={"field": "artifacts"}
            )
        if verification is not None and not isinstance(verification, dict):
            raise CliError(
                "INVALID_JSON_BODY",
                "verification must be an object",
                details={"field": "verification"},
            )
        status = body.get("status")
        if status is not None and not isinstance(status, str):
            raise CliError("INVALID_JSON_BODY", "status must be a string", details={"field": "status"})
        return "TASK_UPDATED", workforce.update_task(
            session_id=_session_identity(environ),
            task_id=args.task_id,
            expected_version=_required_integer(body, "expected_version"),
            status=status,
            checkpoint=_optional_string(body, "checkpoint"),
            artifacts=artifacts,
            verification=verification,
            command_id=_optional_string(body, "command_id"),
        )

    if args.command == "task" and args.task_command == "list":
        return "TASKS_LISTED", workforce.list_tasks(
            owner=args.role,
            status=args.status,
            limit=args.limit,
            after_task_id=args.after_task_id,
        )

    if args.command == "message" and args.message_command == "send":
        body = _json_body(args, stdin)
        _validate_fields(
            body,
            required={"body", "idempotency_key"},
            optional={"task_id"},
        )
        task_id = body.get("task_id")
        if task_id is not None and not isinstance(task_id, str):
            raise CliError(
                "INVALID_JSON_BODY", "task_id must be a string", details={"field": "task_id"}
            )
        return "MESSAGE_SENT", workforce.send_message(
            session_id=_session_identity(environ),
            recipient=args.recipient,
            body=_required_string(body, "body"),
            idempotency_key=_required_string(body, "idempotency_key"),
            task_id=task_id,
        )

    if args.command == "message" and args.message_command == "receive":
        return "MESSAGES_RECEIVED", workforce.receive_messages(
            session_id=_session_identity(environ),
            limit=args.limit,
            message_id=args.message_id,
        )

    if args.command == "message" and args.message_command == "ack":
        body = _json_body(args, stdin)
        _validate_fields(
            body,
            required={"attempt_token", "handler", "result"},
        )
        result = body["result"]
        if not isinstance(result, dict):
            raise CliError(
                "INVALID_JSON_BODY", "result must be an object", details={"field": "result"}
            )
        return "MESSAGE_ACKNOWLEDGED", workforce.ack_message(
            session_id=_session_identity(environ),
            message_id=args.message_id,
            attempt_token=_required_string(body, "attempt_token"),
            handler=_required_string(body, "handler"),
            result=result,
        )

    if args.command == "handoff" and args.handoff_command == "prepare":
        body = _json_body(args, stdin, required=False)
        _validate_fields(
            body,
            optional={"decisions", "assumptions", "blockers", "risks", "next_actions"},
        )
        return "HANDOFF_PREPARED", workforce.prepare_handoff(
            session_id=_session_identity(environ),
            rotation_id=args.rotation_id,
            notes=body,
        )

    if args.command == "handoff" and args.handoff_command == "claim":
        body = _json_body(args, stdin)
        _validate_fields(
            body,
            required={"claim_token", "acceptance", "session_capability"},
        )
        acceptance = body["acceptance"]
        if not isinstance(acceptance, dict):
            raise CliError(
                "INVALID_JSON_BODY",
                "acceptance must be an object",
                details={"field": "acceptance"},
            )
        session_id = _session_identity(environ)
        claim_token = _required_string(body, "claim_token")
        claimed = workforce.claim_handoff(
            session_id=session_id,
            rotation_id=args.rotation_id,
            claim_token=claim_token,
            session_capability=_required_string(body, "session_capability"),
            acceptance=acceptance,
        )
        return "HANDOFF_CLAIMED", claimed

    if args.command == "handoff" and args.handoff_command == "commit":
        body = _json_body(args, stdin)
        _validate_fields(body, required={"session_capability"})
        return "HANDOFF_COMMITTED", workforce.commit_handoff(
            args.rotation_id,
            session_id=_session_identity(environ),
            session_capability=_required_string(body, "session_capability"),
        )

    if args.command == "history" and args.history_command == "show":
        body = _json_body(args, stdin)
        _validate_fields(body, required={"reason"})
        return "HISTORY_SHOWN", workforce.history_show(
            requester_session_id=_session_identity(environ),
            employee_id=args.employee_id,
            reason=_required_string(body, "reason"),
        )

    if args.command == "history" and args.history_command == "verify":
        return "HISTORY_VERIFIED", workforce.verify_archive(args.employee_id)

    if args.command == "device" and args.device_command == "prepare":
        ownership = workforce.project_ownership_status()
        if ownership["state"] == "EXPORTED" and ownership["device_matches"]:
            return "DEVICE_PREPARED", workforce.device_prepare(
                session_id=_session_identity(environ), platform=None
            )
        factory = device_platform_factory or CodexAppServerPlatform.from_environment
        try:
            platform = factory()
        except Exception as exc:
            raise CliError(
                "DEVICE_ARCHIVE_PLATFORM_UNAVAILABLE",
                "Source task history cannot be sealed because App Server is unavailable",
                retryable=True,
                details={"cause": str(exc)},
                exit_code=6,
            ) from exc
        try:
            return "DEVICE_PREPARED", workforce.device_prepare(
                session_id=_session_identity(environ), platform=platform
            )
        finally:
            platform.close()

    if args.command == "device" and args.device_command == "claim":
        body = _json_body(args, stdin)
        _validate_fields(
            body,
            required={"transfer_id", "transfer_token", "manifest_hash"},
        )
        return "DEVICE_CLAIMED", workforce.device_claim(
            session_id=_session_identity(environ),
            transfer_id=_required_string(body, "transfer_id"),
            transfer_token=_required_string(body, "transfer_token"),
            manifest_hash=_required_string(body, "manifest_hash"),
            role=args.role,
        )

    if args.command == "doctor":
        report = workforce.doctor()
        try:
            graphify = public_graphify_runtime_status(inspect_graphify_runtime())
        except Exception as exc:
            graphify = {
                "state": "INTEGRITY_UNVERIFIED",
                "cause": type(exc).__name__,
            }
        report["optional_capabilities"] = {"graphify": graphify}
        ownership = report["ownership"]
        if ownership["state"] != "ACTIVE" or not ownership["device_matches"]:
            report["platform"] = {
                "automatic_mode": "DISABLED",
                "failures": [
                    {
                        "code": "PROJECT_OWNERSHIP_FENCED",
                        "state": ownership["state"],
                        "device_matches": ownership["device_matches"],
                    }
                ],
            }
        elif report["mode"] == "auto":
            platform = run_platform_doctor()
            gate = (
                "READY"
                if report["database_status"] == "PASS"
                and platform["automatic_mode"] == "READY"
                else "DEGRADED"
            )
            workforce.set_auto_gate(gate, platform)
            report["platform"] = platform
            report["auto_gate"] = gate
        else:
            workforce.set_auto_gate("DISABLED", {"reason": "fallback mode selected"})
            report["platform"] = {"automatic_mode": "DISABLED", "failures": []}
            report["auto_gate"] = "DISABLED"
        return "DOCTOR_COMPLETED", report

    if args.command == "reconcile":
        return "RECONCILED", workforce.reconcile()

    raise CliError("CLI_USAGE", "Unsupported command")


def _success(code: str, data: Any) -> dict[str, Any]:
    return {"ok": True, "code": code, "data": data, "nextActions": []}


def _error(code: str, message: str, retryable: bool, details: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "retryable": retryable,
            "details": details,
        },
    }


def _service_exit_code(error: WorkforceError) -> int:
    if error.retryable:
        return 6
    if error.code.endswith("_NOT_FOUND") or error.code in {"ROLE_NOT_FOUND", "NOT_INITIALIZED"}:
        return 4
    if error.code.startswith("UNAUTHORIZED") or error.code in {
        "UNBOUND_SESSION",
        "STALE_EMPLOYEE",
        "SESSION_CAPABILITY_REQUIRED",
        "INVALID_SESSION_CAPABILITY",
        "STALE_ATTEMPT",
        "INVALID_ATTEMPT_TOKEN",
        "INVALID_CLAIM_TOKEN",
        "ORGANIZATION_CLAIM_SESSION_MISMATCH",
        "SESSION_ALREADY_BOUND",
        "GIT_BROKER_ROLE_FORBIDDEN",
        "GIT_BROKER_OWNERSHIP_VIOLATION",
    }:
        return 3
    if error.code.endswith("_CONFLICT") or error.code.startswith("STALE_") or error.code in {
        "ROLE_EXISTS",
        "HANDOFF_ALREADY_CLAIMED",
        "HANDOFF_MISMATCH",
        "HANDOFF_STALE",
        "INVALID_ROTATION_STATE",
        "INVALID_DELIVERY_STATE",
        "GIT_BROKER_WORKTREE_RESERVED",
        "ORGANIZATION_ONBOARDING_IN_PROGRESS",
        "ORGANIZATION_BATCH_LOCKED",
        "ORGANIZATION_SLOT_ALREADY_ACTIVE",
        "ORGANIZATION_SLOT_NOT_AVAILABLE",
        "ORGANIZATION_CLAIM_MISMATCH",
    }:
        return 5
    return 2 if error.code.startswith("INVALID_") or error.code in {
        "INPUT_TOO_LARGE",
        "GIT_BROKER_PATH_INVALID",
    } else 1


def _write_json(stream: TextIO, value: dict[str, Any]) -> None:
    stream.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
    device_platform_factory: Callable[[], Any] | None = None,
) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    environ = os.environ if environ is None else environ
    workforce: Workforce | None = None
    try:
        parser = build_parser()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                args = parser.parse_args(argv)
            except SystemExit as exc:
                return int(exc.code or 0)
        workforce = Workforce(
            args.project_root,
            device_id=environ.get("AGENT_WORKFORCE_DEVICE_ID") or None,
            device_state_root=environ.get("AGENT_WORKFORCE_DEVICE_STATE_DIR") or None,
        )
        code, data = _dispatch(
            workforce,
            args,
            stdin=stdin,
            environ=environ,
            device_platform_factory=device_platform_factory,
        )
        workforce.close()
        workforce = None
        _write_json(stdout, _success(code, data))
        return 0
    except CliError as exc:
        _write_json(stderr, _error(exc.code, exc.message, exc.retryable, exc.details))
        return exc.exit_code
    except WorkforceError as exc:
        _write_json(stderr, _error(exc.code, exc.message, exc.retryable, exc.details))
        return _service_exit_code(exc)
    except (OSError, sqlite3.Error):
        _write_json(
            stderr,
            _error("INTERNAL_ERROR", "The workforce command could not be completed", False, {}),
        )
        return 1
    except Exception:
        _write_json(stderr, _error("INTERNAL_ERROR", "Unexpected internal error", False, {}))
        return 1
    finally:
        if workforce is not None:
            try:
                workforce.close()
            except Exception:
                # Preserve the structured error already selected for the command.
                pass


if __name__ == "__main__":
    raise SystemExit(main())
