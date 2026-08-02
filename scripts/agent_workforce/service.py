from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .db import Database, SCHEMA_VERSION, json_dumps


TASK_STATUSES = {"BACKLOG", "READY", "IN_PROGRESS", "BLOCKED", "DONE", "CANCELLED"}
TERMINAL_TASK_STATUSES = {"DONE", "CANCELLED"}


class WorkforceError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "details": self.details,
        }


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex}"


def content_hash(value: object) -> str:
    payload = value if isinstance(value, str) else json_dumps(value)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


class Workforce:
    def __init__(self, project_root: str | Path):
        self.project_root = Path(project_root).resolve()
        self.state_root = self.project_root / ".agent-workforce"
        self.database: Database | None = None
        database_path = self.state_root / "workforce.sqlite3"
        if database_path.is_file():
            self.database = Database(database_path)

    def initialize(self, mode: str = "auto") -> dict[str, Any]:
        if mode not in {"auto", "fallback"}:
            raise WorkforceError("INVALID_MODE", "mode must be auto or fallback")
        for folder in ("handbooks", "handoffs", "archives", "views"):
            (self.state_root / folder).mkdir(parents=True, exist_ok=True)

        marker_path = self.state_root / "project.json"
        if marker_path.is_file():
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        else:
            marker = {
                "project_id": new_id("project"),
                "schema_version": SCHEMA_VERSION,
                "created_at": utc_now(),
            }
        marker["mode"] = mode
        marker["updated_at"] = utc_now()
        atomic_write_text(marker_path, json.dumps(marker, ensure_ascii=False, indent=2) + "\n")

        if self.database is None:
            self.database = Database(self.state_root / "workforce.sqlite3")
        self.database.initialize(utc_now())
        with self.database.immediate() as connection:
            connection.execute(
                """
                INSERT INTO project_settings(key, value_json, updated_at) VALUES ('mode', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (json_dumps(mode), utc_now()),
            )
        self.render_views()
        return {"project_id": marker["project_id"], "mode": mode, "schema_version": SCHEMA_VERSION}

    def close(self) -> None:
        if self.database is not None:
            self.database.close()
            self.database = None

    def _db(self) -> Database:
        if self.database is None:
            raise WorkforceError(
                "NOT_INITIALIZED",
                f"No workforce state found under {self.project_root}",
            )
        return self.database

    @staticmethod
    def _validate_alias(alias: str) -> str:
        alias = alias.strip()
        if not alias or len(alias) > 64 or re.search(r"[\x00-\x1f/\\]", alias):
            raise WorkforceError("INVALID_ALIAS", "Role alias must be 1-64 characters without slashes or controls")
        return alias

    @staticmethod
    def _employee_for_session(
        connection: sqlite3.Connection,
        session_id: str,
        *,
        require_active: bool = True,
    ) -> sqlite3.Row:
        row = connection.execute(
            """
            SELECT e.*, r.active_employee_id, r.routing_epoch AS role_routing_epoch,
                   r.status AS role_status, s.status AS session_status
            FROM employee_sessions s
            JOIN employees e ON e.employee_id = s.employee_id
            JOIN roles r ON r.role_id = e.role_id
            WHERE s.session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if row is None:
            raise WorkforceError("UNBOUND_SESSION", f"Session {session_id} is not registered")
        if require_active and not (
            row["session_status"] == "ACTIVE"
            and row["status"] == "ACTIVE"
            and row["role_status"] == "ACTIVE"
            and row["active_employee_id"] == row["employee_id"]
            and row["role_routing_epoch"] == row["routing_epoch"]
        ):
            raise WorkforceError(
                "STALE_EMPLOYEE",
                "This employee no longer holds the role",
                details={"employee_id": row["employee_id"], "role_id": row["role_id"]},
            )
        return row

    @staticmethod
    def _role_by_address(connection: sqlite3.Connection, address: str) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM roles WHERE role_id = ? OR alias = ? COLLATE NOCASE",
            (address, address),
        ).fetchone()
        if row is None:
            raise WorkforceError("ROLE_NOT_FOUND", f"Unknown role: {address}")
        return row

    def register_role(
        self,
        *,
        alias: str,
        display_name: str,
        handbook: dict[str, Any],
        session_id: str,
    ) -> dict[str, Any]:
        database = self._db()
        alias = self._validate_alias(alias)
        display_name = display_name.strip()
        if not display_name:
            raise WorkforceError("INVALID_DISPLAY_NAME", "display_name is required")
        if not isinstance(handbook, dict) or not handbook:
            raise WorkforceError("INVALID_HANDBOOK", "handbook must be a non-empty object")

        role_id = new_id("role")
        employee_id = new_id("emp")
        now = utc_now()
        handbook_body = json_dumps(handbook)
        handbook_digest = content_hash(handbook_body)
        handbook_path = self.state_root / "handbooks" / role_id / "v1.json"
        atomic_write_text(handbook_path, json.dumps(handbook, ensure_ascii=False, indent=2) + "\n")

        try:
            with database.immediate() as connection:
                connection.execute(
                    """
                    INSERT INTO roles(
                        role_id, alias, display_name, status, active_employee_id,
                        routing_epoch, work_revision, handbook_version, handbook_hash,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, 'ACTIVE', NULL, 1, 0, 1, ?, ?, ?)
                    """,
                    (role_id, alias, display_name, handbook_digest, now, now),
                )
                connection.execute(
                    """
                    INSERT INTO handbook_versions(
                        role_id, version, body_json, content_hash, file_path, created_at
                    ) VALUES (?, 1, ?, ?, ?, ?)
                    """,
                    (role_id, handbook_body, handbook_digest, str(handbook_path), now),
                )
                connection.execute(
                    """
                    INSERT INTO employees(
                        employee_id, role_id, generation_no, attempt_no, kind, status,
                        routing_epoch, compaction_count, started_at, created_at, updated_at
                    ) VALUES (?, ?, 1, 1, 'ROOT', 'ACTIVE', 1, 0, ?, ?, ?)
                    """,
                    (employee_id, role_id, now, now, now),
                )
                connection.execute(
                    """
                    INSERT INTO employee_sessions(
                        session_id, employee_id, endpoint_kind, status, created_at, updated_at
                    ) VALUES (?, ?, 'ROOT', 'ACTIVE', ?, ?)
                    """,
                    (session_id, employee_id, now, now),
                )
                connection.execute(
                    "UPDATE roles SET active_employee_id = ? WHERE role_id = ?",
                    (employee_id, role_id),
                )
        except sqlite3.IntegrityError as exc:
            raise WorkforceError("ROLE_EXISTS", f"Role alias or session already exists: {alias}") from exc

        self.render_views()
        return {
            "role_id": role_id,
            "employee_id": employee_id,
            "alias": alias,
            "generation_no": 1,
            "routing_epoch": 1,
            "status": "ACTIVE",
            "handbook_hash": handbook_digest,
        }

    def role_status(self, address: str) -> dict[str, Any]:
        connection = self._db().connection
        role = self._role_by_address(connection, address)
        employee = connection.execute(
            "SELECT * FROM employees WHERE employee_id = ?",
            (role["active_employee_id"],),
        ).fetchone()
        return {
            "role_id": role["role_id"],
            "alias": role["alias"],
            "status": role["status"],
            "active_employee_id": role["active_employee_id"],
            "generation_no": employee["generation_no"] if employee else None,
            "routing_epoch": role["routing_epoch"],
            "work_revision": role["work_revision"],
            "compaction_count": employee["compaction_count"] if employee else None,
        }

    def create_task(
        self,
        *,
        session_id: str,
        objective: str,
        acceptance_criteria: list[str],
        status: str = "READY",
        command_id: str | None = None,
    ) -> dict[str, Any]:
        if status not in TASK_STATUSES:
            raise WorkforceError("INVALID_TASK_STATUS", f"Unsupported task status: {status}")
        objective = objective.strip()
        if not objective:
            raise WorkforceError("INVALID_TASK", "objective is required")
        if not isinstance(acceptance_criteria, list) or not acceptance_criteria:
            raise WorkforceError("INVALID_TASK", "acceptance_criteria must be a non-empty list")

        database = self._db()
        task_id = new_id("task")
        event_id = new_id("event")
        command_id = command_id or new_id("cmd")
        now = utc_now()
        with database.immediate() as connection:
            actor = self._employee_for_session(connection, session_id)
            connection.execute(
                """
                UPDATE roles SET work_revision = work_revision + 1, updated_at = ?
                WHERE role_id = ? AND active_employee_id = ? AND routing_epoch = ? AND status = 'ACTIVE'
                """,
                (now, actor["role_id"], actor["employee_id"], actor["routing_epoch"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "Role changed while creating the task")
            connection.execute(
                """
                INSERT INTO tasks(
                    task_id, objective, acceptance_json, owner_role_id, current_employee_id,
                    status, version, checkpoint, artifacts_json, verification_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, NULL, '[]', '{}', ?, ?)
                """,
                (
                    task_id,
                    objective,
                    json_dumps(acceptance_criteria),
                    actor["role_id"],
                    actor["employee_id"],
                    status,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO task_events(
                    event_id, task_id, version, command_id, actor_employee_id,
                    event_type, payload_json, created_at
                ) VALUES (?, ?, 1, ?, ?, 'CREATED', ?, ?)
                """,
                (
                    event_id,
                    task_id,
                    command_id,
                    actor["employee_id"],
                    json_dumps({"objective": objective, "status": status}),
                    now,
                ),
            )
        self.render_views()
        return self.get_task(task_id)

    def get_task(self, task_id: str) -> dict[str, Any]:
        row = self._db().connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise WorkforceError("TASK_NOT_FOUND", f"Unknown task: {task_id}")
        result = dict(row)
        result["acceptance_criteria"] = json.loads(result.pop("acceptance_json"))
        result["artifacts"] = json.loads(result.pop("artifacts_json"))
        result["verification"] = json.loads(result.pop("verification_json"))
        return result

    def update_task(
        self,
        *,
        session_id: str,
        task_id: str,
        expected_version: int,
        status: str | None = None,
        checkpoint: str | None = None,
        artifacts: list[Any] | None = None,
        verification: dict[str, Any] | None = None,
        command_id: str | None = None,
    ) -> dict[str, Any]:
        if status is not None and status not in TASK_STATUSES:
            raise WorkforceError("INVALID_TASK_STATUS", f"Unsupported task status: {status}")
        database = self._db()
        command_id = command_id or new_id("cmd")
        now = utc_now()
        with database.immediate() as connection:
            actor = self._employee_for_session(connection, session_id)
            task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task is None:
                raise WorkforceError("TASK_NOT_FOUND", f"Unknown task: {task_id}")
            if task["owner_role_id"] != actor["role_id"]:
                raise WorkforceError("UNAUTHORIZED_ROLE", "Only the owning role can update the task")
            if task["version"] != expected_version:
                raise WorkforceError(
                    "VERSION_CONFLICT",
                    "Task version changed",
                    details={"expected": expected_version, "actual": task["version"]},
                )
            next_version = expected_version + 1
            next_status = status if status is not None else task["status"]
            next_checkpoint = checkpoint if checkpoint is not None else task["checkpoint"]
            next_artifacts = json_dumps(artifacts) if artifacts is not None else task["artifacts_json"]
            next_verification = json_dumps(verification) if verification is not None else task["verification_json"]

            connection.execute(
                """
                UPDATE roles SET work_revision = work_revision + 1, updated_at = ?
                WHERE role_id = ? AND active_employee_id = ? AND routing_epoch = ? AND status = 'ACTIVE'
                """,
                (now, actor["role_id"], actor["employee_id"], actor["routing_epoch"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "Role changed while updating the task")
            connection.execute(
                """
                UPDATE tasks
                SET status = ?, version = ?, checkpoint = ?, artifacts_json = ?,
                    verification_json = ?, updated_at = ?
                WHERE task_id = ? AND version = ? AND owner_role_id = ? AND current_employee_id = ?
                """,
                (
                    next_status,
                    next_version,
                    next_checkpoint,
                    next_artifacts,
                    next_verification,
                    now,
                    task_id,
                    expected_version,
                    actor["role_id"],
                    actor["employee_id"],
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "Task holder changed while updating the task")
            connection.execute(
                """
                INSERT INTO task_events(
                    event_id, task_id, version, command_id, actor_employee_id,
                    event_type, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, 'UPDATED', ?, ?)
                """,
                (
                    new_id("event"),
                    task_id,
                    next_version,
                    command_id,
                    actor["employee_id"],
                    json_dumps(
                        {
                            "status": next_status,
                            "checkpoint": next_checkpoint,
                            "artifacts": json.loads(next_artifacts),
                            "verification": json.loads(next_verification),
                        }
                    ),
                    now,
                ),
            )
        self.render_views()
        return self.get_task(task_id)

    def send_message(
        self,
        *,
        session_id: str,
        recipient: str,
        body: str,
        idempotency_key: str,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        body = body.strip()
        idempotency_key = idempotency_key.strip()
        if not body or not idempotency_key:
            raise WorkforceError("INVALID_MESSAGE", "body and idempotency_key are required")
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            sender = self._employee_for_session(connection, session_id)
            recipient_role = self._role_by_address(connection, recipient)
            payload = {
                "recipient_role_id": recipient_role["role_id"],
                "task_id": task_id,
                "body": body,
            }
            digest = content_hash(payload)
            existing = connection.execute(
                "SELECT * FROM messages WHERE sender_role_id = ? AND idempotency_key = ?",
                (sender["role_id"], idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["payload_hash"] != digest:
                    raise WorkforceError(
                        "IDEMPOTENCY_CONFLICT",
                        "The idempotency key was already used with a different payload",
                    )
                return dict(existing)

            if task_id is not None and connection.execute(
                "SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone() is None:
                raise WorkforceError("TASK_NOT_FOUND", f"Unknown task: {task_id}")

            message_id = new_id("msg")
            connection.execute(
                """
                INSERT INTO messages(
                    message_id, sender_role_id, sender_employee_id, recipient_role_id,
                    task_id, body, payload_hash, idempotency_key, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'QUEUED', ?, ?)
                """,
                (
                    message_id,
                    sender["role_id"],
                    sender["employee_id"],
                    recipient_role["role_id"],
                    task_id,
                    body,
                    digest,
                    idempotency_key,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO message_deliveries(
                    message_id, recipient_role_id, status, updated_at
                ) VALUES (?, ?, 'QUEUED', ?)
                """,
                (message_id, recipient_role["role_id"], now),
            )
            connection.execute(
                """
                INSERT INTO outbox_actions(
                    action_id, action_type, aggregate_id, idempotency_key, payload_json,
                    status, available_at, created_at, updated_at
                ) VALUES (?, 'WAKE_MESSAGE', ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (
                    new_id("action"),
                    message_id,
                    f"wake:{message_id}",
                    json_dumps({"message_id": message_id, "recipient_role_id": recipient_role["role_id"]}),
                    now,
                    now,
                    now,
                ),
            )
            return dict(connection.execute("SELECT * FROM messages WHERE message_id = ?", (message_id,)).fetchone())

    def force_replace_for_test(self, role_id: str, *, successor_session_id: str) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        successor_id = new_id("emp")
        with database.immediate() as connection:
            role = self._role_by_address(connection, role_id)
            old_id = role["active_employee_id"]
            old = connection.execute("SELECT * FROM employees WHERE employee_id = ?", (old_id,)).fetchone()
            next_epoch = role["routing_epoch"] + 1
            connection.execute(
                "UPDATE employees SET status = 'RETIRED', retired_at = ?, updated_at = ? WHERE employee_id = ? AND status = 'ACTIVE'",
                (now, now, old_id),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "Role changed before replacement")
            connection.execute(
                "UPDATE employee_sessions SET status = 'CLOSED', updated_at = ? WHERE employee_id = ? AND status = 'ACTIVE'",
                (now, old_id),
            )
            connection.execute(
                """
                INSERT INTO employees(
                    employee_id, role_id, generation_no, attempt_no, kind, status,
                    routing_epoch, compaction_count, started_at, created_at, updated_at
                ) VALUES (?, ?, ?, 1, 'ROOT', 'ACTIVE', ?, 0, ?, ?, ?)
                """,
                (successor_id, role_id, old["generation_no"] + 1, next_epoch, now, now, now),
            )
            connection.execute(
                """
                INSERT INTO employee_sessions(
                    session_id, employee_id, endpoint_kind, status, created_at, updated_at
                ) VALUES (?, ?, 'ROOT', 'ACTIVE', ?, ?)
                """,
                (successor_session_id, successor_id, now, now),
            )
            connection.execute(
                """
                UPDATE roles
                SET active_employee_id = ?, routing_epoch = ?, status = 'ACTIVE',
                    work_revision = work_revision + 1, updated_at = ?
                WHERE role_id = ? AND active_employee_id = ? AND routing_epoch = ?
                """,
                (successor_id, next_epoch, now, role_id, old_id, role["routing_epoch"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "Role changed during replacement")
            placeholders = ",".join("?" for _ in TERMINAL_TASK_STATUSES)
            connection.execute(
                f"""
                UPDATE tasks SET current_employee_id = ?, updated_at = ?
                WHERE owner_role_id = ? AND current_employee_id = ?
                  AND status NOT IN ({placeholders})
                """,
                (successor_id, now, role_id, old_id, *sorted(TERMINAL_TASK_STATUSES)),
            )
        self.render_views()
        return self.role_status(role_id)

    def count_task_rows(self, task_id: str) -> int:
        return self._db().connection.execute(
            "SELECT COUNT(*) FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()[0]

    def count_task_events(self, task_id: str) -> int:
        return self._db().connection.execute(
            "SELECT COUNT(*) FROM task_events WHERE task_id = ?", (task_id,)
        ).fetchone()[0]

    def count_outbox(self, action_type: str) -> int:
        return self._db().connection.execute(
            "SELECT COUNT(*) FROM outbox_actions WHERE action_type = ?", (action_type,)
        ).fetchone()[0]

    def render_views(self) -> None:
        database = self._db()
        employees = database.connection.execute(
            """
            SELECT r.role_id, r.alias, r.routing_epoch, e.employee_id, e.generation_no,
                   e.kind, e.status, e.compaction_count
            FROM employees e JOIN roles r ON r.role_id = e.role_id
            ORDER BY r.alias COLLATE NOCASE, e.generation_no, e.attempt_no
            """
        ).fetchall()
        employee_lines = [
            "# Employee Registry",
            "",
            "| Role ID | Alias | Employee ID | Generation | Kind | Status | Epoch | Compactions |",
            "|---|---|---|---:|---|---|---:|---:|",
        ]
        employee_lines.extend(
            f"| {row['role_id']} | {row['alias']} | {row['employee_id']} | {row['generation_no']} | "
            f"{row['kind']} | {row['status']} | {row['routing_epoch']} | {row['compaction_count']} |"
            for row in employees
        )
        atomic_write_text(
            self.state_root / "views" / "employee-registry.md",
            "\n".join(employee_lines) + "\n",
        )

        tasks = database.connection.execute(
            """
            SELECT task_id, owner_role_id, current_employee_id, status, version, objective, checkpoint
            FROM tasks ORDER BY created_at, task_id
            """
        ).fetchall()
        task_lines = [
            "# Task Table",
            "",
            "| Task ID | Role ID | Employee ID | Status | Version | Objective | Checkpoint |",
            "|---|---|---|---|---:|---|---|",
        ]
        for row in tasks:
            objective = row["objective"].replace("|", "\\|").replace("\n", " ")
            checkpoint = (row["checkpoint"] or "").replace("|", "\\|").replace("\n", " ")
            task_lines.append(
                f"| {row['task_id']} | {row['owner_role_id']} | {row['current_employee_id']} | "
                f"{row['status']} | {row['version']} | {objective} | {checkpoint} |"
            )
        atomic_write_text(self.state_root / "views" / "task-table.md", "\n".join(task_lines) + "\n")
