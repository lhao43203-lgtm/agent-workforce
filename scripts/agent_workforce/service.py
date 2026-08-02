from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .archive import PortableArchiveBuilder
from .db import Database, SCHEMA_VERSION, SchemaVersionError, json_dumps


TASK_STATUSES = {"BACKLOG", "READY", "IN_PROGRESS", "BLOCKED", "DONE", "CANCELLED"}
TERMINAL_TASK_STATUSES = {"DONE", "CANCELLED"}
MAX_HANDBOOK_BYTES = 1_048_576
MAX_OBJECTIVE_CHARS = 20_000
MAX_BODY_CHARS = 100_000
MAX_STATE_JSON_BYTES = 1_048_576
MAX_COMMAND_ID_CHARS = 256
MESSAGE_LEASE_SECONDS = 300
CONTINUATION_HOLD_AT = "9999-12-31T23:59:59.999999Z"
AUTO_GATE_STATUSES = {"UNVERIFIED", "READY", "DEGRADED", "DISABLED"}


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


def utc_after(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")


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
            database = Database(database_path)
            try:
                database.migrate(utc_now())
            except SchemaVersionError as exc:
                database.close()
                raise WorkforceError(
                    "SCHEMA_VERSION_UNSUPPORTED",
                    "The workforce database was created by a newer plugin version",
                    details={
                        "database_version": exc.current_version,
                        "supported_version": exc.supported_version,
                    },
                ) from exc
            self.database = database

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
        previous_mode = marker.get("mode")
        previous_gate = marker.get("auto_gate")
        if mode == "fallback":
            auto_gate = "DISABLED"
        elif previous_mode == "auto" and previous_gate in AUTO_GATE_STATUSES:
            auto_gate = previous_gate
        else:
            auto_gate = "UNVERIFIED"
        marker["mode"] = mode
        marker["auto_gate"] = auto_gate
        marker["schema_version"] = SCHEMA_VERSION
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
            connection.execute(
                """
                INSERT INTO project_settings(key, value_json, updated_at) VALUES ('auto_gate', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (json_dumps(auto_gate), utc_now()),
            )
        self.render_views()
        return {
            "project_id": marker["project_id"],
            "mode": mode,
            "auto_gate": auto_gate,
            "schema_version": SCHEMA_VERSION,
        }

    def set_auto_gate(self, status: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
        if status not in AUTO_GATE_STATUSES:
            raise WorkforceError("INVALID_AUTO_GATE", f"Unsupported automatic-mode gate: {status}")
        details = details or {}
        details_body = json_dumps(details)
        if len(details_body.encode("utf-8")) > MAX_STATE_JSON_BYTES:
            raise WorkforceError("INPUT_TOO_LARGE", "automatic-mode diagnostics exceed 1 MiB")
        now = utc_now()
        with self._db().immediate() as connection:
            for key, value in (("auto_gate", status), ("auto_gate_details", details)):
                connection.execute(
                    """
                    INSERT INTO project_settings(key, value_json, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                    """,
                    (key, json_dumps(value), now),
                )

        marker_path = self.state_root / "project.json"
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise WorkforceError(
                "PROJECT_MARKER_INVALID",
                "Cannot update the automatic-mode gate because project.json is unreadable",
                details={"path": str(marker_path)},
            ) from exc
        marker["auto_gate"] = status
        marker["updated_at"] = now
        atomic_write_text(marker_path, json.dumps(marker, ensure_ascii=False, indent=2) + "\n")
        return {"status": status, "details": details}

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
                   r.status AS role_status, s.status AS session_status,
                   s.compaction_baseline_json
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
        if not display_name or len(display_name) > 256:
            raise WorkforceError("INVALID_DISPLAY_NAME", "display_name must be 1-256 characters")
        if not isinstance(handbook, dict) or not handbook:
            raise WorkforceError("INVALID_HANDBOOK", "handbook must be a non-empty object")

        role_id = new_id("role")
        employee_id = new_id("emp")
        now = utc_now()
        handbook_body = json_dumps(handbook)
        if len(handbook_body.encode("utf-8")) > MAX_HANDBOOK_BYTES:
            raise WorkforceError("INPUT_TOO_LARGE", "handbook exceeds 1 MiB")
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

    def employee_status(self, employee_id: str) -> dict[str, Any]:
        row = self._db().connection.execute(
            "SELECT * FROM employees WHERE employee_id = ?", (employee_id,)
        ).fetchone()
        if row is None:
            raise WorkforceError("EMPLOYEE_NOT_FOUND", f"Unknown employee: {employee_id}")
        return dict(row)

    def authorize_subagent_delegation(
        self,
        *,
        parent_session_id: str,
        turn_id: str,
        tool_use_id: str,
        task_id: str,
    ) -> dict[str, Any]:
        for label, value in (("turn_id", turn_id), ("tool_use_id", tool_use_id)):
            if not isinstance(value, str) or not value.strip() or len(value) > 256:
                raise WorkforceError("INVALID_SUBAGENT_RUN", f"{label} must be 1-256 characters")
        if not re.fullmatch(r"task_[0-9a-f]{32}", task_id):
            raise WorkforceError("INVALID_TASK", "A canonical task_id is required for delegation")
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            parent = self._employee_for_session(connection, parent_session_id)
            task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task is None:
                raise WorkforceError("TASK_NOT_FOUND", f"Unknown task: {task_id}")
            if (
                task["owner_role_id"] != parent["role_id"]
                or task["current_employee_id"] != parent["employee_id"]
                or task["status"] in TERMINAL_TASK_STATUSES
            ):
                raise WorkforceError(
                    "UNAUTHORIZED_ROLE", "The current employee does not hold this active task"
                )
            existing = connection.execute(
                "SELECT * FROM subagent_runs WHERE tool_use_id = ?", (tool_use_id,)
            ).fetchone()
            if existing is not None:
                if not (
                    existing["parent_session_id"] == parent_session_id
                    and existing["turn_id"] == turn_id
                    and existing["task_id"] == task_id
                ):
                    raise WorkforceError(
                        "IDEMPOTENCY_CONFLICT",
                        "The subagent tool call was already authorized for different work",
                    )
                return dict(existing)
            conflicting_task = connection.execute(
                """
                SELECT task_id FROM subagent_runs
                WHERE parent_session_id = ? AND turn_id = ? AND status = 'AUTHORIZED'
                  AND task_id != ?
                LIMIT 1
                """,
                (parent_session_id, turn_id, task_id),
            ).fetchone()
            if conflicting_task is not None:
                raise WorkforceError(
                    "SUBAGENT_TASK_CONFLICT",
                    "Parallel subagents in one parent turn must share one durable task gateway",
                    details={"existing_task_id": conflicting_task["task_id"], "task_id": task_id},
                )
            run_id = new_id("subrun")
            connection.execute(
                """
                INSERT INTO subagent_runs(
                    run_id, parent_session_id, turn_id, tool_use_id, task_id,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'AUTHORIZED', ?, ?)
                """,
                (run_id, parent_session_id, turn_id, tool_use_id, task_id, now, now),
            )
            return dict(
                connection.execute("SELECT * FROM subagent_runs WHERE run_id = ?", (run_id,)).fetchone()
            )

    def start_subagent_run(
        self,
        *,
        parent_session_id: str,
        turn_id: str,
        agent_id: str,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        agent_id = agent_id.strip()
        if not agent_id or len(agent_id) > 256 or re.search(r"[\x00-\x1f]", agent_id):
            raise WorkforceError("INVALID_SUBAGENT_ID", "agent_id must be 1-256 printable characters")
        if not isinstance(turn_id, str) or not turn_id.strip() or len(turn_id) > 256:
            raise WorkforceError("INVALID_SUBAGENT_RUN", "turn_id must be 1-256 characters")
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            parent = self._employee_for_session(connection, parent_session_id)
            existing = connection.execute(
                "SELECT * FROM subagent_runs WHERE agent_id = ?", (agent_id,)
            ).fetchone()
            if existing is not None:
                return dict(existing)
            if task_id is not None:
                task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if task is None:
                    raise WorkforceError("TASK_NOT_FOUND", f"Unknown task: {task_id}")
                if (
                    task["owner_role_id"] != parent["role_id"]
                    or task["current_employee_id"] != parent["employee_id"]
                    or task["status"] in TERMINAL_TASK_STATUSES
                ):
                    raise WorkforceError(
                        "UNAUTHORIZED_ROLE", "The parent employee does not hold this active task"
                    )
                run_id = new_id("subrun")
                connection.execute(
                    """
                    INSERT INTO subagent_runs(
                        run_id, parent_session_id, turn_id, tool_use_id, agent_id,
                        task_id, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                    """,
                    (
                        run_id,
                        parent_session_id,
                        turn_id,
                        f"legacy-hook:{agent_id}",
                        agent_id,
                        task_id,
                        now,
                        now,
                    ),
                )
            else:
                authorized = connection.execute(
                    """
                    SELECT * FROM subagent_runs
                    WHERE parent_session_id = ? AND turn_id = ? AND status = 'AUTHORIZED'
                    ORDER BY created_at, run_id LIMIT 1
                    """,
                    (parent_session_id, turn_id),
                ).fetchone()
                if authorized is None:
                    run_id = new_id("subrun")
                    connection.execute(
                        """
                        INSERT INTO subagent_runs(
                            run_id, parent_session_id, turn_id, agent_id,
                            status, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?)
                        """,
                        (run_id, parent_session_id, turn_id, agent_id, now, now),
                    )
                else:
                    run_id = authorized["run_id"]
                    connection.execute(
                        """
                        UPDATE subagent_runs SET agent_id = ?, status = 'ACTIVE', updated_at = ?
                        WHERE run_id = ? AND status = 'AUTHORIZED' AND agent_id IS NULL
                        """,
                        (agent_id, now, run_id),
                    )
                    if connection.execute("SELECT changes()").fetchone()[0] != 1:
                        raise WorkforceError(
                            "SUBAGENT_RUN_CONFLICT", "Another subagent consumed this authorization"
                        )
            return dict(
                connection.execute("SELECT * FROM subagent_runs WHERE run_id = ?", (run_id,)).fetchone()
            )

    def attach_subagent_employee(self, *, run_id: str, employee_id: str) -> dict[str, Any]:
        database = self._db()
        with database.immediate() as connection:
            employee = connection.execute(
                "SELECT * FROM employees WHERE employee_id = ? AND kind = 'TEMP_SUBAGENT'",
                (employee_id,),
            ).fetchone()
            run = connection.execute("SELECT * FROM subagent_runs WHERE run_id = ?", (run_id,)).fetchone()
            if employee is None or run is None or run["status"] != "ACTIVE":
                raise WorkforceError("INVALID_SUBAGENT_RUN", "Subagent run or employee is invalid")
            if run["employee_id"] not in {None, employee_id}:
                raise WorkforceError("SUBAGENT_RUN_CONFLICT", "Run is attached to another employee")
            assignment = connection.execute(
                """
                SELECT 1 FROM employee_task_assignments
                WHERE employee_id = ? AND task_id = ? AND released_at IS NULL
                """,
                (employee_id, run["task_id"]),
            ).fetchone()
            if assignment is None:
                raise WorkforceError(
                    "SUBAGENT_RUN_CONFLICT", "Temporary employee does not hold the authorized task"
                )
            connection.execute(
                "UPDATE subagent_runs SET employee_id = ?, updated_at = ? WHERE run_id = ?",
                (employee_id, utc_now(), run_id),
            )
            return dict(
                connection.execute("SELECT * FROM subagent_runs WHERE run_id = ?", (run_id,)).fetchone()
            )

    def close_subagent_run(self, *, agent_id: str) -> None:
        with self._db().immediate() as connection:
            connection.execute(
                """
                UPDATE subagent_runs SET status = 'CLOSED', updated_at = ?
                WHERE agent_id = ? AND status = 'ACTIVE'
                """,
                (utc_now(), agent_id),
            )

    def is_subagent_turn(self, *, parent_session_id: str, turn_id: str) -> bool:
        return (
            self._db().connection.execute(
                """
                SELECT 1 FROM subagent_runs
                WHERE parent_session_id = ? AND turn_id = ?
                  AND status IN ('AUTHORIZED', 'ACTIVE')
                LIMIT 1
                """,
                (parent_session_id, turn_id),
            ).fetchone()
            is not None
        )

    def register_temporary_employee(
        self,
        *,
        parent_session_id: str,
        subagent_id: str,
        task_id: str,
    ) -> dict[str, Any]:
        """Register a bounded subagent behind its parent's root-task gateway."""

        subagent_id = subagent_id.strip()
        if not subagent_id or len(subagent_id) > 256 or re.search(r"[\x00-\x1f]", subagent_id):
            raise WorkforceError("INVALID_SUBAGENT_ID", "subagent_id must be 1-256 printable characters")
        session_id = f"subagent:{subagent_id}"
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            existing = connection.execute(
                """
                SELECT e.*, s.session_id, s.parent_session_id,
                       a.task_id AS assigned_task_id
                FROM employee_sessions s
                JOIN employees e ON e.employee_id = s.employee_id
                LEFT JOIN employee_task_assignments a
                  ON a.employee_id = e.employee_id AND a.released_at IS NULL
                WHERE s.session_id = ?
                """,
                (session_id,),
            ).fetchone()
            if existing is not None:
                if existing["status"] == "ACTIVE":
                    if (
                        existing["assigned_task_id"] != task_id
                        or existing["parent_session_id"] != parent_session_id
                    ):
                        raise WorkforceError(
                            "IDEMPOTENCY_CONFLICT",
                            "The subagent is already registered to a different task gateway",
                        )
                    result = dict(existing)
                    result["task_id"] = existing["assigned_task_id"]
                    return result
                raise WorkforceError("SUBAGENT_EXISTS", f"Subagent is already registered: {subagent_id}")

            parent = self._employee_for_session(connection, parent_session_id)
            task = connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if task is None:
                raise WorkforceError("TASK_NOT_FOUND", f"Unknown task: {task_id}")
            if task["owner_role_id"] != parent["role_id"] or task["current_employee_id"] != parent["employee_id"]:
                raise WorkforceError("UNAUTHORIZED_ROLE", "The parent employee does not hold this task")
            attempt_no = connection.execute(
                """
                SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM employees
                WHERE role_id = ? AND generation_no = ?
                """,
                (parent["role_id"], parent["generation_no"]),
            ).fetchone()[0]
            employee_id = new_id("emp")
            connection.execute(
                """
                INSERT INTO employees(
                    employee_id, role_id, generation_no, attempt_no, kind, status,
                    routing_epoch, compaction_count, started_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'TEMP_SUBAGENT', 'ACTIVE', ?, 0, ?, ?, ?)
                """,
                (
                    employee_id,
                    parent["role_id"],
                    parent["generation_no"],
                    attempt_no,
                    parent["routing_epoch"],
                    now,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO employee_sessions(
                    session_id, employee_id, endpoint_kind, parent_session_id, status,
                    created_at, updated_at
                ) VALUES (?, ?, 'TEMP_SUBAGENT', ?, 'ACTIVE', ?, ?)
                """,
                (session_id, employee_id, parent_session_id, now, now),
            )
            connection.execute(
                """
                INSERT INTO employee_task_assignments(employee_id, task_id, assigned_at)
                VALUES (?, ?, ?)
                """,
                (employee_id, task_id, now),
            )
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, task_id, details_json, created_at
                ) VALUES (?, 'TEMP_EMPLOYEE_REGISTERED', ?, ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    parent["role_id"],
                    employee_id,
                    task_id,
                    json_dumps({"subagent_id": subagent_id, "parent_session_id": parent_session_id}),
                    now,
                ),
            )
        self.render_views()
        return {
            "employee_id": employee_id,
            "role_id": parent["role_id"],
            "task_id": task_id,
            "kind": "TEMP_SUBAGENT",
            "status": "ACTIVE",
            "routing_epoch": parent["routing_epoch"],
            "session_id": session_id,
            "parent_session_id": parent_session_id,
        }

    def retire_temporary_employee(self, *, subagent_id: str) -> dict[str, Any]:
        session_id = f"subagent:{subagent_id.strip()}"
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            row = connection.execute(
                """
                SELECT e.* FROM employee_sessions s
                JOIN employees e ON e.employee_id = s.employee_id
                WHERE s.session_id = ? AND e.kind = 'TEMP_SUBAGENT'
                """,
                (session_id,),
            ).fetchone()
            if row is None:
                raise WorkforceError("EMPLOYEE_NOT_FOUND", f"Unknown temporary employee: {subagent_id}")
            if row["status"] == "ACTIVE":
                connection.execute(
                    """
                    UPDATE employees SET status = 'RETIRED', retired_at = ?, updated_at = ?
                    WHERE employee_id = ? AND status = 'ACTIVE'
                    """,
                    (now, now, row["employee_id"]),
                )
                connection.execute(
                    "UPDATE employee_sessions SET status = 'CLOSED', updated_at = ? WHERE session_id = ?",
                    (now, session_id),
                )
                connection.execute(
                    "UPDATE employee_task_assignments SET released_at = ? WHERE employee_id = ? AND released_at IS NULL",
                    (now, row["employee_id"]),
                )
            result = dict(row)
            result["status"] = "RETIRED"
        self.render_views()
        return result

    def record_compaction(
        self,
        *,
        session_id: str,
        source_item_id: str | None = None,
        provisional_key: str | None = None,
        trigger: str = "unknown",
    ) -> dict[str, Any]:
        if trigger not in {"manual", "auto", "unknown"}:
            raise WorkforceError("INVALID_COMPACTION_TRIGGER", f"Unsupported trigger: {trigger}")
        if not source_item_id and not provisional_key:
            raise WorkforceError(
                "INVALID_COMPACTION_EVENT",
                "source_item_id or provisional_key is required",
            )
        database = self._db()
        now = utc_now()
        claim_token: str | None = None
        with database.immediate() as connection:
            employee = self._employee_for_session(connection, session_id, require_active=False)
            if employee["kind"] != "ROOT":
                return {
                    "counted": False,
                    "reason": "TEMP_SUBAGENT",
                    "compaction_count": employee["compaction_count"],
                    "rotation_triggered": False,
                    "rotation_id": None,
                }
            if source_item_id:
                existing = connection.execute(
                    "SELECT * FROM compaction_events WHERE employee_id = ? AND source_item_id = ?",
                    (employee["employee_id"], source_item_id),
                ).fetchone()
            else:
                existing = connection.execute(
                    "SELECT * FROM compaction_events WHERE employee_id = ? AND provisional_key = ?",
                    (employee["employee_id"], provisional_key),
                ).fetchone()
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE from_employee_id = ?",
                (employee["employee_id"],),
            ).fetchone()
            if existing is not None:
                if rotation is not None:
                    action = connection.execute(
                        """
                        SELECT payload_json FROM outbox_actions
                        WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
                        """,
                        (rotation["rotation_id"],),
                    ).fetchone()
                    if action:
                        claim_token = json.loads(action["payload_json"]).get("claim_token")
                return {
                    "counted": False,
                    "duplicate": True,
                    "compaction_count": employee["compaction_count"],
                    "rotation_triggered": rotation is not None,
                    "rotation_id": rotation["rotation_id"] if rotation else None,
                    "claim_token": claim_token,
                }
            if not (
                employee["status"] == "ACTIVE"
                and employee["session_status"] == "ACTIVE"
                and employee["role_status"] == "ACTIVE"
                and employee["active_employee_id"] == employee["employee_id"]
                and employee["role_routing_epoch"] == employee["routing_epoch"]
            ):
                raise WorkforceError("STALE_EMPLOYEE", "A non-active employee cannot add compaction events")

            connection.execute(
                """
                INSERT INTO compaction_events(
                    event_id, employee_id, source_item_id, provisional_key,
                    trigger, status, created_at, confirmed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("compact"),
                    employee["employee_id"],
                    source_item_id,
                    provisional_key,
                    trigger,
                    "CONFIRMED" if source_item_id else "PROVISIONAL",
                    now,
                    now if source_item_id else None,
                ),
            )
            count = connection.execute(
                "SELECT COUNT(*) FROM compaction_events WHERE employee_id = ?",
                (employee["employee_id"],),
            ).fetchone()[0]
            connection.execute(
                """
                UPDATE employees SET compaction_count = ?, updated_at = ?
                WHERE employee_id = ? AND status = 'ACTIVE' AND routing_epoch = ?
                """,
                (count, now, employee["employee_id"], employee["routing_epoch"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "Employee changed while counting compaction")

            rotation_id = None
            triggered = False
            if count >= 31:
                rotation_id = new_id("rot")
                claim_token = new_id("claim")
                connection.execute(
                    """
                    UPDATE roles SET status = 'ROTATING', updated_at = ?
                    WHERE role_id = ? AND status = 'ACTIVE'
                      AND active_employee_id = ? AND routing_epoch = ?
                    """,
                    (now, employee["role_id"], employee["employee_id"], employee["routing_epoch"]),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("STALE_EMPLOYEE", "Role changed before rotation")
                connection.execute(
                    """
                    UPDATE employees SET status = 'DRAINING', updated_at = ?
                    WHERE employee_id = ? AND status = 'ACTIVE' AND routing_epoch = ?
                    """,
                    (now, employee["employee_id"], employee["routing_epoch"]),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("STALE_EMPLOYEE", "Employee changed before rotation")
                connection.execute(
                    """
                    INSERT INTO rotations(
                        rotation_id, role_id, from_employee_id, successor_generation_no,
                        status, claim_token_hash, expected_routing_epoch, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'PREPARING', ?, ?, ?, ?)
                    """,
                    (
                        rotation_id,
                        employee["role_id"],
                        employee["employee_id"],
                        employee["generation_no"] + 1,
                        content_hash(claim_token),
                        employee["routing_epoch"],
                        now,
                        now,
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO outbox_actions(
                        action_id, action_type, aggregate_id, idempotency_key, payload_json,
                        status, available_at, created_at, updated_at
                    ) VALUES (?, 'PREPARE_HANDOFF', ?, ?, ?, 'PENDING', ?, ?, ?)
                    """,
                    (
                        new_id("action"),
                        rotation_id,
                        f"prepare:{rotation_id}",
                        json_dumps(
                            {
                                "rotation_id": rotation_id,
                                "role_id": employee["role_id"],
                                "from_employee_id": employee["employee_id"],
                                "claim_token": claim_token,
                            }
                        ),
                        CONTINUATION_HOLD_AT,
                        now,
                        now,
                    ),
                )
                triggered = True
            return {
                "counted": True,
                "duplicate": False,
                "compaction_count": count,
                "rotation_triggered": triggered,
                "rotation_id": rotation_id,
                "claim_token": claim_token,
            }

    def release_rotation_continuation(self, *, session_id: str) -> dict[str, Any]:
        """Release the prepare job after the retiring root's one Stop continuation."""

        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            employee = self._employee_for_session(
                connection, session_id, require_active=False
            )
            if employee["kind"] != "ROOT" or employee["status"] != "DRAINING":
                return {"released": False, "rotation_id": None}
            if not (
                employee["role_status"] == "ROTATING"
                and employee["active_employee_id"] == employee["employee_id"]
                and employee["role_routing_epoch"] == employee["routing_epoch"]
            ):
                raise WorkforceError("STALE_EMPLOYEE", "The draining employee lost its role epoch")
            rotation = connection.execute(
                """
                SELECT * FROM rotations
                WHERE from_employee_id = ? AND status = 'PREPARING'
                ORDER BY created_at DESC LIMIT 1
                """,
                (employee["employee_id"],),
            ).fetchone()
            if rotation is None:
                return {"released": False, "rotation_id": None}
            connection.execute(
                """
                UPDATE outbox_actions SET available_at = ?, updated_at = ?
                WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
                  AND status = 'PENDING' AND available_at > ?
                """,
                (now, now, rotation["rotation_id"], now),
            )
            return {
                "released": connection.execute("SELECT changes()").fetchone()[0] == 1,
                "rotation_id": rotation["rotation_id"],
            }

    def reconcile_compactions(
        self,
        *,
        session_id: str,
        source_item_ids: list[str],
        initialize_baseline: bool = True,
    ) -> dict[str, Any]:
        """Associate hook evidence and baseline a session's first complete history."""

        canonical = list(dict.fromkeys(source_item_ids))
        if len(canonical) > 10_000 or any(
            not isinstance(item, str)
            or not item
            or len(item) > 256
            or re.search(r"[\x00-\x1f]", item)
            for item in canonical
        ):
            raise WorkforceError("INVALID_COMPACTION_EVENT", "Invalid App Server compaction IDs")
        database = self._db()
        now = utc_now()
        confirmed_from_provisional = 0
        missing: list[str] = []
        ignored = 0
        baselined = 0
        with database.immediate() as connection:
            employee = self._employee_for_session(connection, session_id, require_active=False)
            if employee["kind"] != "ROOT":
                return {
                    "employee_id": employee["employee_id"],
                    "new_confirmed": 0,
                    "confirmed_from_provisional": 0,
                    "ignored": len(canonical),
                    "baselined": 0,
                    "compaction_count": employee["compaction_count"],
                }
            existing = {
                row["source_item_id"]
                for row in connection.execute(
                    """
                    SELECT source_item_id FROM compaction_events
                    WHERE employee_id = ? AND source_item_id IS NOT NULL
                    """,
                    (employee["employee_id"],),
                ).fetchall()
            }
            provisional = list(
                connection.execute(
                    """
                    SELECT event_id FROM compaction_events
                    WHERE employee_id = ? AND source_item_id IS NULL AND status = 'PROVISIONAL'
                    ORDER BY created_at, event_id
                    """,
                    (employee["employee_id"],),
                ).fetchall()
            )
            baseline_json = employee["compaction_baseline_json"]
            if baseline_json is None and initialize_baseline:
                unseen = [
                    source_item_id
                    for source_item_id in canonical
                    if source_item_id not in existing
                ]
                matched_count = min(len(provisional), len(unseen))
                if matched_count:
                    baseline_ids = unseen[:-matched_count]
                    candidates = unseen[-matched_count:]
                else:
                    baseline_ids = unseen
                    candidates = []
                connection.execute(
                    """
                    UPDATE employee_sessions
                    SET compaction_baseline_json = ?, updated_at = ?
                    WHERE session_id = ? AND compaction_baseline_json IS NULL
                    """,
                    (json_dumps(baseline_ids), now, session_id),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError(
                        "COMPACTION_BASELINE_CONFLICT",
                        "Another worker initialized this session's compaction baseline",
                        retryable=True,
                    )
                baseline = set(baseline_ids)
                baselined = len(baseline_ids)
            else:
                candidates = canonical
                try:
                    decoded_baseline = json.loads(baseline_json) if baseline_json is not None else []
                except (TypeError, json.JSONDecodeError) as exc:
                    raise WorkforceError(
                        "COMPACTION_BASELINE_INVALID",
                        "The persisted compaction baseline is not valid JSON",
                    ) from exc
                if not isinstance(decoded_baseline, list) or any(
                    not isinstance(item, str) for item in decoded_baseline
                ):
                    raise WorkforceError(
                        "COMPACTION_BASELINE_INVALID",
                        "The persisted compaction baseline must be an array of item IDs",
                    )
                baseline = set(decoded_baseline)
            for source_item_id in candidates:
                if source_item_id in existing:
                    continue
                if source_item_id in baseline:
                    continue
                if provisional:
                    event = provisional.pop(0)
                    connection.execute(
                        """
                        UPDATE compaction_events
                        SET source_item_id = ?, status = 'CONFIRMED', confirmed_at = ?
                        WHERE event_id = ? AND source_item_id IS NULL AND status = 'PROVISIONAL'
                        """,
                        (source_item_id, now, event["event_id"]),
                    )
                    if connection.execute("SELECT changes()").fetchone()[0] == 1:
                        confirmed_from_provisional += 1
                        existing.add(source_item_id)
                        continue
                missing.append(source_item_id)

        inserted = 0
        for source_item_id in missing:
            try:
                result = self.record_compaction(
                    session_id=session_id,
                    source_item_id=source_item_id,
                    trigger="unknown",
                )
            except WorkforceError as exc:
                if exc.code == "STALE_EMPLOYEE":
                    ignored += 1
                    continue
                raise
            if result.get("counted"):
                inserted += 1
        employee = self._employee_for_session(
            database.connection, session_id, require_active=False
        )
        return {
            "employee_id": employee["employee_id"],
            "new_confirmed": confirmed_from_provisional + inserted,
            "confirmed_from_provisional": confirmed_from_provisional,
            "inserted_confirmed": inserted,
            "ignored": ignored,
            "baselined": baselined,
            "compaction_count": employee["compaction_count"],
        }

    def root_sessions_for_compaction_sync(self) -> list[dict[str, Any]]:
        rows = self._db().connection.execute(
            """
            SELECT s.session_id, e.employee_id, e.role_id, e.status AS employee_status,
                   e.compaction_count, r.status AS role_status
            FROM roles r
            JOIN employees e ON e.employee_id = r.active_employee_id
            JOIN employee_sessions s ON s.employee_id = e.employee_id
            WHERE e.kind = 'ROOT' AND e.status IN ('ACTIVE', 'DRAINING', 'QUIESCED')
              AND s.endpoint_kind = 'ROOT' AND s.status = 'ACTIVE'
              AND r.status IN ('ACTIVE', 'ROTATING')
            ORDER BY r.role_id
            """
        ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _normalize_command_id(command_id: str | None) -> str:
        if command_id is None:
            return new_id("cmd")
        if not isinstance(command_id, str):
            raise WorkforceError("INVALID_COMMAND_ID", "command_id must be a string")
        command_id = command_id.strip()
        if (
            not command_id
            or len(command_id) > MAX_COMMAND_ID_CHARS
            or re.search(r"[\x00-\x1f]", command_id)
        ):
            raise WorkforceError(
                "INVALID_COMMAND_ID",
                "command_id must be 1-256 characters without controls",
            )
        return command_id

    @staticmethod
    def _task_result(row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        result["acceptance_criteria"] = json.loads(result.pop("acceptance_json"))
        result["artifacts"] = json.loads(result.pop("artifacts_json"))
        result["verification"] = json.loads(result.pop("verification_json"))
        return result

    @staticmethod
    def _replay_task_command(
        connection: sqlite3.Connection,
        *,
        actor_role_id: str,
        command_id: str,
        command_type: str,
        payload_hash: str,
    ) -> dict[str, Any] | None:
        existing = connection.execute(
            """
            SELECT command_type, payload_hash, result_json
            FROM command_results
            WHERE actor_role_id = ? AND command_id = ?
            """,
            (actor_role_id, command_id),
        ).fetchone()
        if existing is None:
            return None
        if existing["command_type"] != command_type or existing["payload_hash"] != payload_hash:
            raise WorkforceError(
                "IDEMPOTENCY_CONFLICT",
                "The command_id was already used with a different task command or payload",
                details={
                    "command_id": command_id,
                    "existing_command_type": existing["command_type"],
                    "requested_command_type": command_type,
                },
            )
        result = json.loads(existing["result_json"])
        if not isinstance(result, dict):
            raise WorkforceError(
                "COMMAND_RESULT_CORRUPT",
                "The persisted task command result is invalid",
                details={"command_id": command_id},
            )
        return result

    @staticmethod
    def _store_task_command_result(
        connection: sqlite3.Connection,
        *,
        actor_role_id: str,
        command_id: str,
        command_type: str,
        payload_hash: str,
        task_id: str,
        result: dict[str, Any],
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO command_results(
                actor_role_id, command_id, command_type, payload_hash,
                result_json, task_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                actor_role_id,
                command_id,
                command_type,
                payload_hash,
                json_dumps(result),
                task_id,
                created_at,
            ),
        )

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
        if not objective or len(objective) > MAX_OBJECTIVE_CHARS:
            raise WorkforceError("INVALID_TASK", "objective must be 1-20000 characters")
        if not isinstance(acceptance_criteria, list) or not acceptance_criteria:
            raise WorkforceError("INVALID_TASK", "acceptance_criteria must be a non-empty list")
        if len(json_dumps(acceptance_criteria).encode("utf-8")) > MAX_STATE_JSON_BYTES:
            raise WorkforceError("INPUT_TOO_LARGE", "acceptance criteria exceed 1 MiB")

        database = self._db()
        task_id = new_id("task")
        event_id = new_id("event")
        command_id = self._normalize_command_id(command_id)
        command_payload_hash = content_hash(
            {
                "objective": objective,
                "acceptance_criteria": acceptance_criteria,
                "status": status,
            }
        )
        now = utc_now()
        with database.immediate() as connection:
            actor = self._employee_for_session(connection, session_id)
            replayed = self._replay_task_command(
                connection,
                actor_role_id=actor["role_id"],
                command_id=command_id,
                command_type="TASK_CREATE",
                payload_hash=command_payload_hash,
            )
            if replayed is not None:
                return replayed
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
            task_row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            result = self._task_result(task_row)
            self._store_task_command_result(
                connection,
                actor_role_id=actor["role_id"],
                command_id=command_id,
                command_type="TASK_CREATE",
                payload_hash=command_payload_hash,
                task_id=task_id,
                result=result,
                created_at=now,
            )
        self.render_views()
        return result

    def get_task(self, task_id: str) -> dict[str, Any]:
        row = self._db().connection.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            raise WorkforceError("TASK_NOT_FOUND", f"Unknown task: {task_id}")
        return self._task_result(row)

    def list_tasks(
        self,
        *,
        owner: str | None = None,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if status is not None and status not in TASK_STATUSES:
            raise WorkforceError("INVALID_TASK_STATUS", f"Unsupported task status: {status}")
        if limit < 1 or limit > 1000:
            raise WorkforceError("INVALID_LIMIT", "limit must be between 1 and 1000")
        connection = self._db().connection
        clauses: list[str] = []
        parameters: list[Any] = []
        if owner is not None:
            role = self._role_by_address(connection, owner)
            clauses.append("owner_role_id = ?")
            parameters.append(role["role_id"])
        if status is not None:
            clauses.append("status = ?")
            parameters.append(status)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        parameters.append(limit)
        rows = connection.execute(
            f"SELECT * FROM tasks{where} ORDER BY created_at, task_id LIMIT ?",
            parameters,
        ).fetchall()
        tasks: list[dict[str, Any]] = []
        for row in rows:
            task = dict(row)
            task["acceptance_criteria"] = json.loads(task.pop("acceptance_json"))
            task["artifacts"] = json.loads(task.pop("artifacts_json"))
            task["verification"] = json.loads(task.pop("verification_json"))
            tasks.append(task)
        return tasks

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
        if checkpoint is not None and len(checkpoint) > MAX_BODY_CHARS:
            raise WorkforceError("INPUT_TOO_LARGE", "checkpoint exceeds 100000 characters")
        for label, value in (("artifacts", artifacts), ("verification", verification)):
            if value is not None and len(json_dumps(value).encode("utf-8")) > MAX_STATE_JSON_BYTES:
                raise WorkforceError("INPUT_TOO_LARGE", f"{label} exceed 1 MiB")
        database = self._db()
        command_id = self._normalize_command_id(command_id)
        command_payload_hash = content_hash(
            {
                "task_id": task_id,
                "expected_version": expected_version,
                "status": status,
                "checkpoint": checkpoint,
                "artifacts": artifacts,
                "verification": verification,
            }
        )
        now = utc_now()
        with database.immediate() as connection:
            actor = self._employee_for_session(connection, session_id, require_active=False)
            active_holder = (
                actor["session_status"] == "ACTIVE"
                and actor["status"] == "ACTIVE"
                and actor["role_status"] == "ACTIVE"
                and actor["active_employee_id"] == actor["employee_id"]
                and actor["role_routing_epoch"] == actor["routing_epoch"]
            )
            draining_holder = (
                actor["session_status"] == "ACTIVE"
                and actor["status"] == "DRAINING"
                and actor["role_status"] == "ROTATING"
                and actor["active_employee_id"] == actor["employee_id"]
                and actor["role_routing_epoch"] == actor["routing_epoch"]
            )
            if not active_holder and not draining_holder:
                raise WorkforceError("STALE_EMPLOYEE", "This employee no longer holds the role")
            replayed = self._replay_task_command(
                connection,
                actor_role_id=actor["role_id"],
                command_id=command_id,
                command_type="TASK_UPDATE",
                payload_hash=command_payload_hash,
            )
            if replayed is not None:
                return replayed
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
            if draining_holder:
                allowed_statuses = {task["status"], "BLOCKED", "DONE", "CANCELLED"}
                if status is not None and status not in allowed_statuses:
                    raise WorkforceError(
                        "DRAINING_RESTRICTION",
                        "A draining employee may only checkpoint, block, finish, or cancel current work",
                    )
            next_version = expected_version + 1
            next_status = status if status is not None else task["status"]
            next_checkpoint = checkpoint if checkpoint is not None else task["checkpoint"]
            next_artifacts = json_dumps(artifacts) if artifacts is not None else task["artifacts_json"]
            next_verification = json_dumps(verification) if verification is not None else task["verification_json"]

            connection.execute(
                """
                UPDATE roles SET work_revision = work_revision + 1, updated_at = ?
                WHERE role_id = ? AND active_employee_id = ? AND routing_epoch = ? AND status = ?
                """,
                (
                    now,
                    actor["role_id"],
                    actor["employee_id"],
                    actor["routing_epoch"],
                    "ROTATING" if draining_holder else "ACTIVE",
                ),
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
            task_row = connection.execute(
                "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            result = self._task_result(task_row)
            self._store_task_command_result(
                connection,
                actor_role_id=actor["role_id"],
                command_id=command_id,
                command_type="TASK_UPDATE",
                payload_hash=command_payload_hash,
                task_id=task_id,
                result=result,
                created_at=now,
            )
        self.render_views()
        return result

    @staticmethod
    def _task_snapshot(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "objective": row["objective"],
            "acceptance_criteria": json.loads(row["acceptance_json"]),
            "owner_role_id": row["owner_role_id"],
            "current_employee_id": row["current_employee_id"],
            "status": row["status"],
            "version": row["version"],
            "checkpoint": row["checkpoint"],
            "artifacts": json.loads(row["artifacts_json"]),
            "verification": json.loads(row["verification_json"]),
        }

    def prepare_handoff(
        self,
        *,
        session_id: str,
        rotation_id: str,
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            self._assert_outbox_lease(connection, outbox_lease)
            employee = self._employee_for_session(connection, session_id, require_active=False)
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            if rotation is None:
                raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
            if rotation["from_employee_id"] != employee["employee_id"]:
                raise WorkforceError("UNAUTHORIZED_HANDOFF", "Only the retiring employee may prepare this handoff")
            existing = connection.execute(
                "SELECT * FROM handoffs WHERE rotation_id = ? ORDER BY version DESC LIMIT 1",
                (rotation_id,),
            ).fetchone()
            if existing is not None:
                pass
            else:
                if not (
                    employee["status"] == "DRAINING"
                    and employee["role_status"] == "ROTATING"
                    and employee["active_employee_id"] == employee["employee_id"]
                    and employee["role_routing_epoch"] == employee["routing_epoch"]
                ):
                    raise WorkforceError("INVALID_ROTATION_STATE", "The employee is not draining this role")
                role = connection.execute(
                    "SELECT * FROM roles WHERE role_id = ?",
                    (employee["role_id"],),
                ).fetchone()
                handbook = connection.execute(
                    "SELECT * FROM handbook_versions WHERE role_id = ? AND version = ?",
                    (role["role_id"], role["handbook_version"]),
                ).fetchone()
                task_rows = connection.execute(
                    """
                    SELECT * FROM tasks
                    WHERE owner_role_id = ? AND current_employee_id = ?
                      AND status NOT IN ('DONE', 'CANCELLED')
                    ORDER BY task_id
                    """,
                    (role["role_id"], employee["employee_id"]),
                ).fetchall()
                tasks = [self._task_snapshot(row) for row in task_rows]
                task_set = [{"task_id": item["task_id"], "version": item["version"]} for item in tasks]
                task_set_hash = content_hash(task_set)
                pending_messages = [
                    {
                        "message_id": row["message_id"],
                        "sender_role_id": row["sender_role_id"],
                        "task_id": row["task_id"],
                        "body": row["body"],
                        "status": row["status"],
                    }
                    for row in connection.execute(
                        """
                        SELECT * FROM messages
                        WHERE recipient_role_id = ? AND status != 'ACKED'
                        ORDER BY created_at, message_id
                        """,
                        (role["role_id"],),
                    ).fetchall()
                ]
                handoff_version = 1
                json_path = self.state_root / "handoffs" / role["role_id"] / f"generation-{employee['generation_no']}.json"
                markdown_path = json_path.with_suffix(".md")
                snapshot = {
                    "schema_version": 1,
                    "handoff_version": handoff_version,
                    "rotation_id": rotation_id,
                    "role": {
                        "role_id": role["role_id"],
                        "alias": role["alias"],
                        "display_name": role["display_name"],
                        "routing_epoch": role["routing_epoch"],
                        "work_revision": role["work_revision"],
                    },
                    "from_employee": {
                        "employee_id": employee["employee_id"],
                        "generation_no": employee["generation_no"],
                        "compaction_count": employee["compaction_count"],
                    },
                    "handbook": {
                        "version": role["handbook_version"],
                        "hash": role["handbook_hash"],
                        "content": json.loads(handbook["body_json"]),
                    },
                    "tasks": tasks,
                    "pending_messages": pending_messages,
                    "decisions": [],
                    "assumptions": [],
                    "blockers": [],
                    "risks": [],
                    "next_actions": [
                        {"task_id": item["task_id"], "checkpoint": item["checkpoint"]}
                        for item in tasks
                    ],
                    "archive_cursor": {"employee_id": employee["employee_id"], "session_id": session_id},
                }
                connection.execute(
                    """
                    INSERT INTO handoffs(
                        rotation_id, version, status, snapshot_json, json_path,
                        markdown_path, created_at
                    ) VALUES (?, ?, 'STAGING', ?, ?, ?, ?)
                    """,
                    (
                        rotation_id,
                        handoff_version,
                        json_dumps(snapshot),
                        str(json_path),
                        str(markdown_path),
                        now,
                    ),
                )
                for item in tasks:
                    connection.execute(
                        """
                        INSERT INTO handoff_tasks(
                            rotation_id, handoff_version, task_id, task_version, snapshot_json
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            rotation_id,
                            handoff_version,
                            item["task_id"],
                            item["version"],
                            json_dumps(item),
                        ),
                    )
                connection.execute(
                    """
                    UPDATE employees SET status = 'QUIESCED', updated_at = ?
                    WHERE employee_id = ? AND status = 'DRAINING' AND routing_epoch = ?
                    """,
                    (now, employee["employee_id"], employee["routing_epoch"]),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("STALE_EMPLOYEE", "Employee changed while freezing the handoff")
                connection.execute(
                    """
                    UPDATE rotations
                    SET work_revision = ?, task_set_hash = ?, handbook_version = ?,
                        handbook_hash = ?, handoff_version = ?, updated_at = ?
                    WHERE rotation_id = ? AND status = 'PREPARING'
                    """,
                    (
                        role["work_revision"],
                        task_set_hash,
                        role["handbook_version"],
                        role["handbook_hash"],
                        handoff_version,
                        now,
                        rotation_id,
                    ),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("INVALID_ROTATION_STATE", "Rotation changed while freezing")
        return self._seal_handoff(rotation_id, outbox_lease=outbox_lease)

    @staticmethod
    def _render_handoff_markdown(snapshot: dict[str, Any]) -> str:
        role = snapshot["role"]
        employee = snapshot["from_employee"]
        lines = [
            f"# Handoff: {role['display_name']}",
            "",
            f"- Role ID: `{role['role_id']}`",
            f"- Retiring employee: `{employee['employee_id']}`",
            f"- Generation: {employee['generation_no']}",
            f"- Work revision: {role['work_revision']}",
            "",
            "## Tasks",
            "",
        ]
        if not snapshot["tasks"]:
            lines.append("No non-terminal tasks.")
        for task in snapshot["tasks"]:
            lines.extend(
                [
                    f"### {task['task_id']}",
                    "",
                    f"- Objective: {task['objective']}",
                    f"- Status: {task['status']}",
                    f"- Version: {task['version']}",
                    f"- Checkpoint: {task['checkpoint'] or 'Not recorded'}",
                    "",
                ]
            )
        lines.extend(["## Pending messages", ""])
        if not snapshot["pending_messages"]:
            lines.append("No pending messages.")
        for message in snapshot["pending_messages"]:
            lines.append(f"- `{message['message_id']}` from `{message['sender_role_id']}`: {message['body']}")
        return "\n".join(lines) + "\n"

    def _seal_handoff(
        self,
        rotation_id: str,
        *,
        repair: bool = False,
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        with database.immediate() as connection:
            self._assert_outbox_lease(connection, outbox_lease)
            row = connection.execute(
                "SELECT * FROM handoffs WHERE rotation_id = ? ORDER BY version DESC LIMIT 1",
                (rotation_id,),
            ).fetchone()
            if row is None:
                raise WorkforceError("HANDOFF_NOT_FOUND", f"No handoff exists for {rotation_id}")
            should_write = row["status"] == "STAGING" or (
                repair and row["status"] == "SEALED"
            )
            if should_write:
                snapshot = json.loads(row["snapshot_json"])
                json_text = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
                markdown_text = self._render_handoff_markdown(snapshot)
                digest = content_hash(json_text)
                json_path = Path(row["json_path"])
                markdown_path = Path(row["markdown_path"])
                # Keep the SQLite writer lock until both atomic replacements and the
                # SEALED transition complete. This serializes competing Windows
                # processes while preserving STAGING recovery after a crash.
                atomic_write_text(json_path, json_text)
                atomic_write_text(markdown_path, markdown_text)
            if row["status"] == "STAGING":
                now = utc_now()
                connection.execute(
                    """
                    UPDATE handoffs SET status = 'SEALED', content_hash = ?, sealed_at = ?
                    WHERE rotation_id = ? AND version = ? AND status = 'STAGING'
                    """,
                    (digest, now, rotation_id, row["version"]),
                )
                connection.execute(
                    """
                    UPDATE rotations SET status = 'HANDOFF_READY', handoff_hash = ?, updated_at = ?
                    WHERE rotation_id = ? AND status = 'PREPARING'
                    """,
                    (digest, now, rotation_id),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError(
                        "INVALID_ROTATION_STATE", "Rotation changed while sealing handoff"
                    )
                prepare_action = connection.execute(
                    """
                    SELECT * FROM outbox_actions
                    WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
                    """,
                    (rotation_id,),
                ).fetchone()
                if prepare_action is None:
                    raise WorkforceError("OUTBOX_MISSING", "Rotation claim token is unavailable")
                claim_token = json.loads(prepare_action["payload_json"])["claim_token"]
                if outbox_lease is None:
                    connection.execute(
                        "UPDATE outbox_actions SET status = 'DONE', updated_at = ? WHERE action_id = ?",
                        (now, prepare_action["action_id"]),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE outbox_actions
                        SET status = 'DONE', lease_token = NULL, lease_until = NULL, updated_at = ?
                        WHERE action_id = ? AND status = 'LEASED' AND lease_token = ?
                          AND lease_until > ?
                        """,
                        (
                            now,
                            outbox_lease["action_id"],
                            outbox_lease["lease_token"],
                            now,
                        ),
                    )
                    if connection.execute("SELECT changes()").fetchone()[0] != 1:
                        raise WorkforceError("STALE_LEASE", "The prepare action lease expired")
                connection.execute(
                    """
                    INSERT OR IGNORE INTO outbox_actions(
                        action_id, action_type, aggregate_id, idempotency_key, payload_json,
                        status, available_at, created_at, updated_at
                    ) VALUES (?, 'SPAWN_SUCCESSOR', ?, ?, ?, 'PENDING', ?, ?, ?)
                    """,
                    (
                        new_id("action"),
                        rotation_id,
                        f"spawn:{rotation_id}",
                        json_dumps(
                            {
                                "rotation_id": rotation_id,
                                "role_id": snapshot["role"]["role_id"],
                                "claim_token": claim_token,
                                "handoff_path": str(json_path),
                                "handoff_hash": digest,
                            }
                        ),
                        now,
                        now,
                        now,
                    ),
                )
        rotation = database.connection.execute(
            "SELECT * FROM rotations WHERE rotation_id = ?", (rotation_id,)
        ).fetchone()
        sealed = database.connection.execute(
            "SELECT * FROM handoffs WHERE rotation_id = ? AND version = ?",
            (rotation_id, row["version"]),
        ).fetchone()
        return {
            "rotation_id": rotation_id,
            "status": sealed["status"],
            "handoff_version": sealed["version"],
            "handoff_hash": sealed["content_hash"],
            "handbook_version": rotation["handbook_version"],
            "handbook_hash": rotation["handbook_hash"],
            "work_revision": rotation["work_revision"],
            "task_set_hash": rotation["task_set_hash"],
            "json_path": sealed["json_path"],
            "markdown_path": sealed["markdown_path"],
        }

    def _state_file_path(
        self,
        raw_path: Any,
        *,
        label: str,
        problems: list[str],
    ) -> Path | None:
        if not isinstance(raw_path, str) or not raw_path:
            problems.append(f"{label} path is missing")
            return None
        try:
            resolved = Path(raw_path).resolve(strict=False)
            resolved.relative_to(self.state_root.resolve())
        except (OSError, RuntimeError, ValueError):
            problems.append(f"{label} path points outside project state")
            return None
        return resolved

    def verify_handoff(self, rotation_id: str) -> dict[str, Any]:
        row = self._db().connection.execute(
            "SELECT * FROM handoffs WHERE rotation_id = ? ORDER BY version DESC LIMIT 1",
            (rotation_id,),
        ).fetchone()
        if row is None:
            raise WorkforceError("HANDOFF_NOT_FOUND", f"No handoff exists for {rotation_id}")
        problems: list[str] = []
        try:
            snapshot = json.loads(row["snapshot_json"])
        except (TypeError, json.JSONDecodeError):
            snapshot = None
            problems.append("database handoff snapshot is invalid")
        expected_json = (
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
            if isinstance(snapshot, dict)
            else None
        )
        if expected_json is not None and content_hash(expected_json) != row["content_hash"]:
            problems.append("database handoff hash mismatch")

        json_path = self._state_file_path(
            row["json_path"], label="handoff JSON", problems=problems
        )
        markdown_path = self._state_file_path(
            row["markdown_path"], label="handoff Markdown", problems=problems
        )
        if json_path is not None:
            if not json_path.is_file():
                problems.append("handoff JSON is missing")
            else:
                try:
                    actual_json = json_path.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    problems.append("handoff JSON is unreadable")
                else:
                    if content_hash(actual_json) != row["content_hash"]:
                        problems.append("handoff JSON hash mismatch")
        if markdown_path is not None:
            if not markdown_path.is_file():
                problems.append("handoff Markdown is missing")
            else:
                try:
                    actual_markdown = markdown_path.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    problems.append("handoff Markdown is unreadable")
                else:
                    if isinstance(snapshot, dict) and actual_markdown != self._render_handoff_markdown(snapshot):
                        problems.append("handoff Markdown content mismatch")
        return {"rotation_id": rotation_id, "valid": not problems, "problems": problems}

    def create_successor_candidate(
        self,
        *,
        rotation_id: str,
        session_id: str,
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        employee_id = new_id("emp")
        with database.immediate() as connection:
            self._assert_outbox_lease(connection, outbox_lease)
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            if rotation is None:
                raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
            if rotation["status"] not in {"HANDOFF_READY", "SUCCESSOR_STARTED", "ACKED"}:
                raise WorkforceError("INVALID_ROTATION_STATE", "The handoff is not ready for a successor")
            attempt_no = connection.execute(
                """
                SELECT COALESCE(MAX(attempt_no), 0) + 1 FROM employees
                WHERE role_id = ? AND generation_no = ?
                """,
                (rotation["role_id"], rotation["successor_generation_no"]),
            ).fetchone()[0]
            connection.execute(
                """
                INSERT INTO employees(
                    employee_id, role_id, generation_no, attempt_no, kind, status,
                    routing_epoch, compaction_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'ROOT', 'PROVISIONING', ?, 0, ?, ?)
                """,
                (
                    employee_id,
                    rotation["role_id"],
                    rotation["successor_generation_no"],
                    attempt_no,
                    rotation["expected_routing_epoch"] + 1,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO employee_sessions(
                    session_id, employee_id, endpoint_kind, status, claim_token_hash,
                    created_at, updated_at
                ) VALUES (?, ?, 'ROOT', 'STARTING', ?, ?, ?)
                """,
                (session_id, employee_id, rotation["claim_token_hash"], now, now),
            )
            if rotation["status"] == "HANDOFF_READY":
                connection.execute(
                    "UPDATE rotations SET status = 'SUCCESSOR_STARTED', updated_at = ? WHERE rotation_id = ?",
                    (now, rotation_id),
                )
        return {
            "employee_id": employee_id,
            "role_id": rotation["role_id"],
            "generation_no": rotation["successor_generation_no"],
            "attempt_no": attempt_no,
            "status": "PROVISIONING",
        }

    def successor_candidates(self, rotation_id: str) -> list[dict[str, Any]]:
        rotation = self._db().connection.execute(
            "SELECT * FROM rotations WHERE rotation_id = ?", (rotation_id,)
        ).fetchone()
        if rotation is None:
            raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
        rows = self._db().connection.execute(
            """
            SELECT e.*, s.session_id, s.status AS session_status
            FROM employees e
            JOIN employee_sessions s ON s.employee_id = e.employee_id
            WHERE e.role_id = ? AND e.generation_no = ? AND e.kind = 'ROOT'
              AND e.status = 'PROVISIONING' AND s.status = 'STARTING'
            ORDER BY e.attempt_no, e.created_at, e.employee_id
            """,
            (rotation["role_id"], rotation["successor_generation_no"]),
        ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _enqueue_candidate_archive(
        connection: Any,
        *,
        rotation_id: str,
        employee_id: str | None,
        thread_id: str,
        reason: str,
        now: str,
    ) -> None:
        identity = employee_id or content_hash({"thread_id": thread_id})
        connection.execute(
            """
            INSERT OR IGNORE INTO outbox_actions(
                action_id, action_type, aggregate_id, idempotency_key, payload_json,
                status, available_at, created_at, updated_at
            ) VALUES (?, 'ARCHIVE_CANDIDATE', ?, ?, ?, 'PENDING', ?, ?, ?)
            """,
            (
                new_id("action"),
                identity,
                f"archive-candidate:{identity}",
                json_dumps(
                    {
                        "rotation_id": rotation_id,
                        "employee_id": employee_id,
                        "thread_id": thread_id,
                        "reason": reason,
                    }
                ),
                now,
                now,
                now,
            ),
        )

    def fail_successor_candidate(
        self,
        *,
        rotation_id: str,
        employee_id: str,
        reason: str,
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            self._assert_outbox_lease(connection, outbox_lease)
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?", (rotation_id,)
            ).fetchone()
            if rotation is None:
                raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
            candidate = connection.execute(
                """
                SELECT e.*, s.session_id, s.status AS session_status
                FROM employees e JOIN employee_sessions s ON s.employee_id = e.employee_id
                WHERE e.employee_id = ?
                ORDER BY s.created_at LIMIT 1
                """,
                (employee_id,),
            ).fetchone()
            if candidate is None:
                raise WorkforceError("EMPLOYEE_NOT_FOUND", f"Unknown employee: {employee_id}")
            if (
                candidate["role_id"] != rotation["role_id"]
                or candidate["generation_no"] != rotation["successor_generation_no"]
            ):
                raise WorkforceError("INVALID_SUCCESSOR", "Employee is not a candidate for this rotation")
            if candidate["status"] == "PROVISIONING":
                connection.execute(
                    "UPDATE employees SET status = 'FAILED', updated_at = ? WHERE employee_id = ? AND status = 'PROVISIONING'",
                    (now, employee_id),
                )
                connection.execute(
                    "UPDATE employee_sessions SET status = 'FAILED', updated_at = ? WHERE employee_id = ? AND status = 'STARTING'",
                    (now, employee_id),
                )
            elif candidate["status"] != "FAILED":
                raise WorkforceError(
                    "INVALID_SUCCESSOR",
                    f"Cannot fail a candidate in state {candidate['status']}",
                )
            self._enqueue_candidate_archive(
                connection,
                rotation_id=rotation_id,
                employee_id=employee_id,
                thread_id=candidate["session_id"],
                reason=reason[:2000],
                now=now,
            )
            row = connection.execute(
                "SELECT * FROM employees WHERE employee_id = ?", (employee_id,)
            ).fetchone()
            return dict(row)

    def enqueue_orphan_candidate_archive(
        self, *, rotation_id: str, thread_id: str, reason: str
    ) -> None:
        now = utc_now()
        with self._db().immediate() as connection:
            if connection.execute(
                "SELECT 1 FROM rotations WHERE rotation_id = ?", (rotation_id,)
            ).fetchone() is None:
                raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
            self._enqueue_candidate_archive(
                connection,
                rotation_id=rotation_id,
                employee_id=None,
                thread_id=thread_id,
                reason=reason[:2000],
                now=now,
            )

    def rotation_bundle(self, rotation_id: str) -> dict[str, Any]:
        connection = self._db().connection
        rotation = connection.execute(
            "SELECT * FROM rotations WHERE rotation_id = ?", (rotation_id,)
        ).fetchone()
        if rotation is None:
            raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
        handoff = connection.execute(
            "SELECT * FROM handoffs WHERE rotation_id = ? ORDER BY version DESC LIMIT 1",
            (rotation_id,),
        ).fetchone()
        old_session = connection.execute(
            """
            SELECT session_id FROM employee_sessions
            WHERE employee_id = ? ORDER BY created_at LIMIT 1
            """,
            (rotation["from_employee_id"],),
        ).fetchone()
        successor_session = None
        if rotation["successor_employee_id"]:
            successor_session = connection.execute(
                """
                SELECT session_id FROM employee_sessions
                WHERE employee_id = ? ORDER BY created_at LIMIT 1
                """,
                (rotation["successor_employee_id"],),
            ).fetchone()
        acceptance = None
        if handoff is not None and handoff["status"] in {"SEALED", "COMMITTED"}:
            acceptance = {
                "handoff_version": handoff["version"],
                "handoff_hash": handoff["content_hash"],
                "handbook_version": rotation["handbook_version"],
                "handbook_hash": rotation["handbook_hash"],
                "work_revision": rotation["work_revision"],
                "task_set_hash": rotation["task_set_hash"],
            }
        result = dict(rotation)
        result["acceptance"] = acceptance
        result["handoff"] = dict(handoff) if handoff is not None else None
        result["from_session_id"] = old_session["session_id"] if old_session else None
        result["successor_session_id"] = (
            successor_session["session_id"] if successor_session else None
        )
        return result

    def prepare_handoff_for_worker(
        self,
        rotation_id: str,
        *,
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        bundle = self.rotation_bundle(rotation_id)
        if not bundle["from_session_id"]:
            raise WorkforceError("SESSION_NOT_FOUND", "Retiring employee has no root session")
        return self.prepare_handoff(
            session_id=bundle["from_session_id"],
            rotation_id=rotation_id,
            outbox_lease=outbox_lease,
        )

    def active_role_endpoint(self, role_id: str) -> dict[str, Any]:
        connection = self._db().connection
        role = self._role_by_address(connection, role_id)
        row = connection.execute(
            """
            SELECT r.role_id, r.routing_epoch, r.active_employee_id AS employee_id,
                   e.status AS employee_status, e.kind, s.session_id, s.status AS session_status
            FROM roles r
            JOIN employees e ON e.employee_id = r.active_employee_id
            JOIN employee_sessions s ON s.employee_id = e.employee_id
            WHERE r.role_id = ? AND r.status = 'ACTIVE' AND e.status = 'ACTIVE'
              AND e.kind = 'ROOT' AND s.status = 'ACTIVE'
            ORDER BY s.created_at DESC LIMIT 1
            """,
            (role["role_id"],),
        ).fetchone()
        if row is None:
            raise WorkforceError(
                "ROLE_NOT_ROUTABLE",
                "The role has no active root-task endpoint",
                retryable=True,
                details={"role_id": role["role_id"], "status": role["status"]},
            )
        return dict(row)

    def claim_handoff(
        self,
        *,
        session_id: str,
        rotation_id: str,
        claim_token: str,
        acceptance: dict[str, Any],
    ) -> dict[str, Any]:
        verification = self.verify_handoff(rotation_id)
        if not verification["valid"]:
            raise WorkforceError(
                "HANDOFF_INVALID",
                "The sealed handoff files do not match durable state",
                details=verification,
            )
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            candidate = self._employee_for_session(connection, session_id, require_active=False)
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            if rotation is None:
                raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
            if rotation["status"] == "ACKED":
                if rotation["successor_employee_id"] == candidate["employee_id"]:
                    return {
                        "rotation_id": rotation_id,
                        "employee_id": candidate["employee_id"],
                        "status": "ACKED",
                    }
                raise WorkforceError("HANDOFF_ALREADY_CLAIMED", "Another successor already claimed this handoff")
            if rotation["status"] != "SUCCESSOR_STARTED":
                raise WorkforceError("INVALID_ROTATION_STATE", "The rotation is not accepting claims")
            if candidate["status"] != "PROVISIONING" or candidate["role_id"] != rotation["role_id"]:
                raise WorkforceError("INVALID_SUCCESSOR", "This session is not a successor candidate")
            if content_hash(claim_token) != rotation["claim_token_hash"]:
                raise WorkforceError("INVALID_CLAIM_TOKEN", "The handoff claim token is invalid")
            handoff = connection.execute(
                "SELECT * FROM handoffs WHERE rotation_id = ? AND version = ?",
                (rotation_id, rotation["handoff_version"]),
            ).fetchone()
            expected = {
                "handoff_version": handoff["version"],
                "handoff_hash": handoff["content_hash"],
                "handbook_version": rotation["handbook_version"],
                "handbook_hash": rotation["handbook_hash"],
                "work_revision": rotation["work_revision"],
                "task_set_hash": rotation["task_set_hash"],
            }
            if acceptance != expected:
                raise WorkforceError(
                    "HANDOFF_MISMATCH",
                    "Successor acceptance does not match the sealed handoff",
                    details={"expected": expected, "actual": acceptance},
                )
            connection.execute(
                """
                UPDATE rotations SET successor_employee_id = ?, status = 'ACKED', updated_at = ?
                WHERE rotation_id = ? AND status = 'SUCCESSOR_STARTED'
                  AND successor_employee_id IS NULL
                """,
                (candidate["employee_id"], now, rotation_id),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("HANDOFF_ALREADY_CLAIMED", "Another successor won the claim")
            return {
                "rotation_id": rotation_id,
                "employee_id": candidate["employee_id"],
                "status": "ACKED",
            }

    def commit_handoff(
        self,
        rotation_id: str,
        *,
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            self._assert_outbox_lease(connection, outbox_lease)
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            if rotation is None:
                raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
            if rotation["status"] in {"ARCHIVE_PENDING", "ARCHIVED"}:
                return self.role_status(rotation["role_id"])
            if rotation["status"] != "ACKED":
                raise WorkforceError("INVALID_ROTATION_STATE", "The successor has not acknowledged the handoff")
            role = connection.execute("SELECT * FROM roles WHERE role_id = ?", (rotation["role_id"],)).fetchone()
            old = connection.execute(
                "SELECT * FROM employees WHERE employee_id = ?", (rotation["from_employee_id"],)
            ).fetchone()
            successor = connection.execute(
                "SELECT * FROM employees WHERE employee_id = ?", (rotation["successor_employee_id"],)
            ).fetchone()
            successor_session = connection.execute(
                "SELECT session_id FROM employee_sessions WHERE employee_id = ? AND status = 'STARTING' ORDER BY created_at LIMIT 1",
                (rotation["successor_employee_id"],),
            ).fetchone()
            handoff = connection.execute(
                "SELECT * FROM handoffs WHERE rotation_id = ? AND version = ?",
                (rotation_id, rotation["handoff_version"]),
            ).fetchone()
            if not (
                role["status"] == "ROTATING"
                and role["active_employee_id"] == old["employee_id"]
                and role["routing_epoch"] == rotation["expected_routing_epoch"]
                and role["work_revision"] == rotation["work_revision"]
                and role["handbook_version"] == rotation["handbook_version"]
                and role["handbook_hash"] == rotation["handbook_hash"]
                and old["status"] == "QUIESCED"
                and successor["status"] == "PROVISIONING"
                and successor_session is not None
                and handoff["status"] == "SEALED"
                and handoff["content_hash"] == rotation["handoff_hash"]
            ):
                raise WorkforceError("HANDOFF_STALE", "Role, employee, or handbook changed after handoff sealing")
            task_rows = connection.execute(
                """
                SELECT * FROM tasks
                WHERE owner_role_id = ? AND current_employee_id = ?
                  AND status NOT IN ('DONE', 'CANCELLED')
                ORDER BY task_id
                """,
                (role["role_id"], old["employee_id"]),
            ).fetchall()
            current_task_set = [
                {"task_id": row["task_id"], "version": row["version"]} for row in task_rows
            ]
            if content_hash(current_task_set) != rotation["task_set_hash"]:
                raise WorkforceError("HANDOFF_STALE", "Task membership or version changed after handoff sealing")

            next_epoch = role["routing_epoch"] + 1
            connection.execute(
                """
                UPDATE employees SET status = 'RETIRED', retired_at = ?, updated_at = ?
                WHERE employee_id = ? AND status = 'QUIESCED' AND routing_epoch = ?
                """,
                (now, now, old["employee_id"], role["routing_epoch"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("HANDOFF_STALE", "Retiring employee changed during commit")
            connection.execute(
                "UPDATE employee_sessions SET status = 'CLOSED', updated_at = ? WHERE employee_id = ?",
                (now, old["employee_id"]),
            )
            connection.execute(
                """
                UPDATE employees SET status = 'ACTIVE', routing_epoch = ?, started_at = ?, updated_at = ?
                WHERE employee_id = ? AND status = 'PROVISIONING'
                """,
                (next_epoch, now, now, successor["employee_id"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("HANDOFF_STALE", "Successor changed during commit")
            connection.execute(
                "UPDATE employee_sessions SET status = 'ACTIVE', updated_at = ? WHERE employee_id = ? AND status = 'STARTING'",
                (now, successor["employee_id"]),
            )
            connection.execute(
                """
                UPDATE roles
                SET active_employee_id = ?, routing_epoch = ?, status = 'ACTIVE',
                    work_revision = work_revision + 1, updated_at = ?
                WHERE role_id = ? AND active_employee_id = ? AND routing_epoch = ?
                  AND status = 'ROTATING' AND work_revision = ?
                """,
                (
                    successor["employee_id"],
                    next_epoch,
                    now,
                    role["role_id"],
                    old["employee_id"],
                    role["routing_epoch"],
                    rotation["work_revision"],
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("HANDOFF_STALE", "Role changed during commit")

            for task in task_rows:
                next_version = task["version"] + 1
                connection.execute(
                    """
                    UPDATE tasks SET current_employee_id = ?, version = ?, updated_at = ?
                    WHERE task_id = ? AND version = ? AND current_employee_id = ?
                    """,
                    (
                        successor["employee_id"],
                        next_version,
                        now,
                        task["task_id"],
                        task["version"],
                        old["employee_id"],
                    ),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("HANDOFF_STALE", f"Task changed during commit: {task['task_id']}")
                connection.execute(
                    """
                    INSERT INTO task_events(
                        event_id, task_id, version, command_id, actor_employee_id,
                        event_type, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, 'REASSIGNED', ?, ?)
                    """,
                    (
                        new_id("event"),
                        task["task_id"],
                        next_version,
                        f"handoff:{rotation_id}:{task['task_id']}",
                        successor["employee_id"],
                        json_dumps(
                            {
                                "from_employee_id": old["employee_id"],
                                "to_employee_id": successor["employee_id"],
                                "rotation_id": rotation_id,
                            }
                        ),
                        now,
                    ),
                )
            connection.execute(
                """
                UPDATE message_deliveries
                SET leased_employee_id = NULL, attempt_token = NULL, status = 'QUEUED',
                    lease_until = NULL, delivered_at = NULL, updated_at = ?
                WHERE recipient_role_id = ? AND status != 'ACKED'
                """,
                (now, role["role_id"]),
            )
            connection.execute(
                "UPDATE messages SET status = 'QUEUED', updated_at = ? WHERE recipient_role_id = ? AND status != 'ACKED'",
                (now, role["role_id"]),
            )
            losing_candidates = connection.execute(
                """
                SELECT e.employee_id, s.session_id
                FROM employees e JOIN employee_sessions s ON s.employee_id = e.employee_id
                WHERE e.role_id = ? AND e.generation_no = ? AND e.kind = 'ROOT'
                  AND e.employee_id != ? AND e.status = 'PROVISIONING'
                  AND s.status = 'STARTING'
                ORDER BY e.attempt_no, e.employee_id
                """,
                (
                    role["role_id"],
                    rotation["successor_generation_no"],
                    successor["employee_id"],
                ),
            ).fetchall()
            for loser in losing_candidates:
                connection.execute(
                    "UPDATE employees SET status = 'FAILED', updated_at = ? WHERE employee_id = ? AND status = 'PROVISIONING'",
                    (now, loser["employee_id"]),
                )
                connection.execute(
                    "UPDATE employee_sessions SET status = 'FAILED', updated_at = ? WHERE employee_id = ? AND status = 'STARTING'",
                    (now, loser["employee_id"]),
                )
                self._enqueue_candidate_archive(
                    connection,
                    rotation_id=rotation_id,
                    employee_id=loser["employee_id"],
                    thread_id=loser["session_id"],
                    reason="lost successor claim",
                    now=now,
                )
            connection.execute(
                "UPDATE handoffs SET status = 'COMMITTED' WHERE rotation_id = ? AND version = ? AND status = 'SEALED'",
                (rotation_id, handoff["version"]),
            )
            connection.execute(
                "UPDATE rotations SET status = 'ARCHIVE_PENDING', updated_at = ? WHERE rotation_id = ? AND status = 'ACKED'",
                (now, rotation_id),
            )
            old_session = connection.execute(
                "SELECT session_id FROM employee_sessions WHERE employee_id = ? ORDER BY created_at LIMIT 1",
                (old["employee_id"],),
            ).fetchone()
            archive_id = new_id("archive")
            connection.execute(
                """
                INSERT INTO archives(
                    archive_id, employee_id, status, manifest_json, native_thread_id,
                    created_at, updated_at
                ) VALUES (?, ?, 'STAGING', '{}', ?, ?, ?)
                """,
                (archive_id, old["employee_id"], old_session["session_id"] if old_session else None, now, now),
            )
            connection.execute(
                """
                INSERT INTO outbox_actions(
                    action_id, action_type, aggregate_id, idempotency_key, payload_json,
                    status, available_at, created_at, updated_at
                ) VALUES (?, 'ARCHIVE_EMPLOYEE', ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (
                    new_id("action"),
                    archive_id,
                    f"archive:{old['employee_id']}",
                    json_dumps(
                        {
                            "archive_id": archive_id,
                            "rotation_id": rotation_id,
                            "employee_id": old["employee_id"],
                            "thread_id": old_session["session_id"] if old_session else None,
                        }
                    ),
                    now,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO outbox_actions(
                    action_id, action_type, aggregate_id, idempotency_key, payload_json,
                    status, available_at, created_at, updated_at
                ) VALUES (?, 'CONTINUE_SUCCESSOR', ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (
                    new_id("action"),
                    rotation_id,
                    f"continue-successor:{rotation_id}",
                    json_dumps(
                        {
                            "rotation_id": rotation_id,
                            "role_id": role["role_id"],
                            "employee_id": successor["employee_id"],
                            "thread_id": successor_session["session_id"],
                        }
                    ),
                    now,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE outbox_actions SET status = 'DONE', updated_at = ?
                WHERE aggregate_id = ? AND action_type IN ('PREPARE_HANDOFF', 'SPAWN_SUCCESSOR')
                """,
                (now, rotation_id),
            )
        self.render_views()
        return self.role_status(rotation["role_id"])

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
        if len(body) > MAX_BODY_CHARS or len(idempotency_key) > 256:
            raise WorkforceError("INPUT_TOO_LARGE", "message body or idempotency key exceeds its limit")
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

    @staticmethod
    def _requeue_expired_message_deliveries(
        connection: sqlite3.Connection,
        *,
        now: str,
        recipient_role_id: str | None = None,
    ) -> int:
        role_clause = " AND recipient_role_id = ?" if recipient_role_id else ""
        parameters: list[Any] = [now, now]
        if recipient_role_id:
            parameters.append(recipient_role_id)
        connection.execute(
            f"""
            UPDATE message_deliveries
            SET leased_employee_id = NULL, attempt_token = NULL, status = 'QUEUED',
                lease_until = NULL, delivered_at = NULL, updated_at = ?
            WHERE status = 'DELIVERED' AND (lease_until IS NULL OR lease_until <= ?)
            {role_clause}
            """,
            parameters,
        )
        requeued = connection.execute("SELECT changes()").fetchone()[0]
        if requeued:
            connection.execute(
                """
                UPDATE messages SET status = 'QUEUED', updated_at = ?
                WHERE status = 'DELIVERED' AND EXISTS (
                    SELECT 1 FROM message_deliveries d
                    WHERE d.message_id = messages.message_id
                      AND d.recipient_role_id = messages.recipient_role_id
                      AND d.status = 'QUEUED'
                )
                """,
                (now,),
            )
            connection.execute(
                """
                UPDATE outbox_actions
                SET status = 'PENDING', lease_token = NULL, lease_until = NULL,
                    available_at = ?, last_error_json = NULL, updated_at = ?
                WHERE action_type = 'WAKE_MESSAGE' AND status IN ('DONE', 'FAILED')
                  AND aggregate_id IN (
                      SELECT message_id FROM message_deliveries WHERE status = 'QUEUED'
                  )
                """,
                (now, now),
            )
        return int(requeued)

    def receive_messages(
        self,
        *,
        session_id: str,
        limit: int = 10,
        message_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if limit < 1 or limit > 100:
            raise WorkforceError("INVALID_LIMIT", "limit must be between 1 and 100")
        if message_id is not None and not re.fullmatch(r"msg_[0-9a-f]{32}", message_id):
            raise WorkforceError("INVALID_MESSAGE", "message_id must be canonical")
        database = self._db()
        now = utc_now()
        received: list[dict[str, Any]] = []
        with database.immediate() as connection:
            recipient = self._employee_for_session(connection, session_id)
            self._requeue_expired_message_deliveries(
                connection, now=now, recipient_role_id=recipient["role_id"]
            )
            if message_id is not None:
                existing = connection.execute(
                    """
                    SELECT m.*, d.attempt_token, d.lease_until,
                           d.leased_employee_id, d.status AS delivery_status
                    FROM messages m JOIN message_deliveries d
                      ON d.message_id = m.message_id
                     AND d.recipient_role_id = m.recipient_role_id
                    WHERE m.message_id = ? AND m.recipient_role_id = ?
                    """,
                    (message_id, recipient["role_id"]),
                ).fetchone()
                if existing is None:
                    raise WorkforceError(
                        "MESSAGE_NOT_FOUND", f"Unknown inbox message: {message_id}"
                    )
                if (
                    existing["delivery_status"] == "DELIVERED"
                    and existing["leased_employee_id"] == recipient["employee_id"]
                    and existing["lease_until"] is not None
                    and existing["lease_until"] > now
                ):
                    item = dict(existing)
                    item["status"] = "DELIVERED"
                    item.pop("delivery_status", None)
                    return [item]
                if existing["delivery_status"] == "ACKED":
                    return []
            rows = connection.execute(
                """
                SELECT m.*
                FROM messages m
                JOIN message_deliveries d
                  ON d.message_id = m.message_id AND d.recipient_role_id = m.recipient_role_id
                WHERE m.recipient_role_id = ? AND d.status = 'QUEUED'
                  AND (? IS NULL OR m.message_id = ?)
                ORDER BY m.created_at, m.message_id
                LIMIT ?
                """,
                (
                    recipient["role_id"],
                    message_id,
                    message_id,
                    1 if message_id is not None else limit,
                ),
            ).fetchall()
            for message in rows:
                attempt_token = new_id("attempt")
                lease_until = utc_after(MESSAGE_LEASE_SECONDS)
                connection.execute(
                    """
                    UPDATE message_deliveries
                    SET leased_employee_id = ?, attempt_token = ?, status = 'DELIVERED',
                        attempt_count = attempt_count + 1, lease_until = ?,
                        delivered_at = ?, updated_at = ?
                    WHERE message_id = ? AND recipient_role_id = ? AND status = 'QUEUED'
                    """,
                    (
                        recipient["employee_id"],
                        attempt_token,
                        lease_until,
                        now,
                        now,
                        message["message_id"],
                        recipient["role_id"],
                    ),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    continue
                connection.execute(
                    "UPDATE messages SET status = 'DELIVERED', updated_at = ? WHERE message_id = ?",
                    (now, message["message_id"]),
                )
                item = dict(message)
                item["status"] = "DELIVERED"
                item["attempt_token"] = attempt_token
                item["lease_until"] = lease_until
                received.append(item)
        return received

    def ack_message(
        self,
        *,
        session_id: str,
        message_id: str,
        attempt_token: str,
        handler: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        handler = handler.strip()
        if not handler:
            raise WorkforceError("INVALID_HANDLER", "handler is required")
        database = self._db()
        result_json = json_dumps(result)
        now = utc_now()
        with database.immediate() as connection:
            recipient = self._employee_for_session(connection, session_id)
            delivery = connection.execute(
                """
                SELECT d.*, m.status AS message_status
                FROM message_deliveries d JOIN messages m ON m.message_id = d.message_id
                WHERE d.message_id = ? AND d.recipient_role_id = ?
                """,
                (message_id, recipient["role_id"]),
            ).fetchone()
            if delivery is None:
                raise WorkforceError("MESSAGE_NOT_FOUND", f"Unknown inbox message: {message_id}")
            if delivery["leased_employee_id"] != recipient["employee_id"]:
                raise WorkforceError("STALE_ATTEMPT", "The delivery belongs to another employee")
            if delivery["attempt_token"] != attempt_token:
                raise WorkforceError("INVALID_ATTEMPT_TOKEN", "The delivery attempt token does not match")

            consumed = connection.execute(
                """
                SELECT result_json FROM consumed_messages
                WHERE recipient_role_id = ? AND handler = ? AND message_id = ?
                """,
                (recipient["role_id"], handler, message_id),
            ).fetchone()
            if consumed is not None:
                if consumed["result_json"] != result_json:
                    raise WorkforceError(
                        "IDEMPOTENCY_CONFLICT",
                        "The message was already consumed with a different result",
                    )
                return dict(connection.execute("SELECT * FROM messages WHERE message_id = ?", (message_id,)).fetchone())
            if delivery["status"] != "DELIVERED":
                raise WorkforceError("INVALID_DELIVERY_STATE", "The message is not awaiting acknowledgement")
            if delivery["lease_until"] is None or delivery["lease_until"] <= now:
                raise WorkforceError(
                    "STALE_ATTEMPT", "The delivery attempt expired before acknowledgement"
                )

            connection.execute(
                """
                INSERT INTO consumed_messages(
                    recipient_role_id, handler, message_id, result_json, consumed_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (recipient["role_id"], handler, message_id, result_json, now),
            )
            connection.execute(
                """
                UPDATE message_deliveries
                SET status = 'ACKED', lease_until = NULL, acked_at = ?, updated_at = ?
                WHERE message_id = ? AND recipient_role_id = ?
                  AND leased_employee_id = ? AND attempt_token = ? AND status = 'DELIVERED'
                  AND lease_until > ?
                """,
                (
                    now,
                    now,
                    message_id,
                    recipient["role_id"],
                    recipient["employee_id"],
                    attempt_token,
                    now,
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_ATTEMPT", "The delivery changed before acknowledgement")
            connection.execute(
                "UPDATE messages SET status = 'ACKED', updated_at = ? WHERE message_id = ?",
                (now, message_id),
            )
            connection.execute(
                """
                UPDATE outbox_actions
                SET status = 'DONE', lease_token = NULL, lease_until = NULL, updated_at = ?
                WHERE action_type = 'WAKE_MESSAGE' AND aggregate_id = ?
                  AND status IN ('PENDING', 'LEASED', 'DONE')
                """,
                (now, message_id),
            )
            return dict(connection.execute("SELECT * FROM messages WHERE message_id = ?", (message_id,)).fetchone())

    def message_status(self, message_id: str) -> dict[str, Any]:
        row = self._db().connection.execute(
            """
            SELECT m.*, d.status AS delivery_status, d.attempt_count,
                   d.leased_employee_id, d.attempt_token, d.lease_until
            FROM messages m JOIN message_deliveries d
              ON d.message_id = m.message_id AND d.recipient_role_id = m.recipient_role_id
            WHERE m.message_id = ?
            """,
            (message_id,),
        ).fetchone()
        if row is None:
            raise WorkforceError("MESSAGE_NOT_FOUND", f"Unknown message: {message_id}")
        return dict(row)

    def force_replace_for_test(
        self,
        role_id: str,
        *,
        successor_session_id: str,
        render_views: bool = True,
    ) -> dict[str, Any]:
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
            connection.execute(
                """
                UPDATE message_deliveries
                SET leased_employee_id = NULL, attempt_token = NULL, status = 'QUEUED',
                    lease_until = NULL, delivered_at = NULL, updated_at = ?
                WHERE recipient_role_id = ? AND status != 'ACKED'
                """,
                (now, role_id),
            )
            connection.execute(
                """
                UPDATE messages SET status = 'QUEUED', updated_at = ?
                WHERE recipient_role_id = ? AND status != 'ACKED'
                """,
                (now, role_id),
            )
        if render_views:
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

    def count_consumptions(self, message_id: str) -> int:
        return self._db().connection.execute(
            "SELECT COUNT(*) FROM consumed_messages WHERE message_id = ?", (message_id,)
        ).fetchone()[0]

    def count_rotations(self, role_id: str) -> int:
        return self._db().connection.execute(
            "SELECT COUNT(*) FROM rotations WHERE role_id = ?", (role_id,)
        ).fetchone()[0]

    def seal_employee_archive(
        self,
        *,
        employee_id: str,
        native_thread_id: str,
        thread: dict[str, Any],
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        employee = database.connection.execute(
            "SELECT * FROM employees WHERE employee_id = ?", (employee_id,)
        ).fetchone()
        if employee is None:
            raise WorkforceError("EMPLOYEE_NOT_FOUND", f"Unknown employee: {employee_id}")
        exported_at = utc_now()
        archive = PortableArchiveBuilder.build(
            thread=thread,
            employee_id=employee_id,
            exported_at=exported_at,
        )
        if archive.get("thread_id") != native_thread_id:
            raise WorkforceError(
                "ARCHIVE_THREAD_MISMATCH",
                "The portable archive thread does not match the native thread ID",
            )
        json_text = PortableArchiveBuilder.render_json(archive)
        markdown_text = PortableArchiveBuilder.render_markdown(archive)
        digest = content_hash(json_text)
        archive_root = self.state_root / "archives" / employee_id
        json_path = archive_root / "conversation.json"
        markdown_path = archive_root / "conversation.md"
        manifest = {
            "schema_version": 1,
            "employee_id": employee_id,
            "native_thread_id": native_thread_id,
            "json_path": str(json_path),
            "markdown_path": str(markdown_path),
            "message_count": archive["message_count"],
            "tool_reference_count": archive["tool_reference_count"],
            "content_hash": digest,
            "json_sha256": digest,
            "markdown_sha256": content_hash(markdown_text),
        }
        now = utc_now()
        with database.immediate() as connection:
            existing = connection.execute(
                "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
            ).fetchone()
            self._assert_archive_outbox_lease(
                connection,
                outbox_lease,
                employee_id=employee_id,
                native_thread_id=native_thread_id,
                archive_row=existing,
            )
            if existing is not None and existing["status"] in {"SEALED", "NATIVE_ARCHIVED"}:
                verification = self.verify_archive(employee_id)
                if not verification["valid"]:
                    raise WorkforceError(
                        "ARCHIVE_INVALID",
                        "The sealed archive is invalid and cannot be overwritten",
                        details=verification,
                    )
                stored_archive = json.loads(
                    Path(existing["json_path"]).read_text(encoding="utf-8")
                )
                incoming_comparable = dict(archive)
                stored_comparable = dict(stored_archive)
                incoming_comparable.pop("exported_at", None)
                stored_comparable.pop("exported_at", None)
                if incoming_comparable != stored_comparable:
                    raise WorkforceError(
                        "ARCHIVE_CONTENT_CONFLICT",
                        "The archive is already sealed with different content",
                        details={
                            "archive_id": existing["archive_id"],
                            "status": existing["status"],
                            "content_hash": existing["content_hash"],
                        },
                    )
                return {
                    "archive_id": existing["archive_id"],
                    "employee_id": employee_id,
                    "status": existing["status"],
                    "content_hash": existing["content_hash"],
                    "json_path": existing["json_path"],
                    "markdown_path": existing["markdown_path"],
                }
            # Keep the SQLite writer lock from the fencing check through both
            # replacements and the SEALED row update. A worker whose action lease
            # was replaced can therefore never overwrite files sealed by its winner.
            atomic_write_text(json_path, json_text)
            atomic_write_text(markdown_path, markdown_text)
            if existing is None:
                archive_id = new_id("archive")
                connection.execute(
                    """
                    INSERT INTO archives(
                        archive_id, employee_id, status, manifest_json, content_hash,
                        json_path, markdown_path, native_thread_id, created_at, sealed_at, updated_at
                    ) VALUES (?, ?, 'SEALED', ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        archive_id,
                        employee_id,
                        json_dumps(manifest),
                        digest,
                        str(json_path),
                        str(markdown_path),
                        native_thread_id,
                        now,
                        now,
                        now,
                    ),
                )
            else:
                archive_id = existing["archive_id"]
                connection.execute(
                    """
                    UPDATE archives
                    SET status = 'SEALED', manifest_json = ?, content_hash = ?, json_path = ?,
                        markdown_path = ?, native_thread_id = ?, error_json = NULL,
                        sealed_at = ?, updated_at = ?
                    WHERE archive_id = ?
                    """,
                    (
                        json_dumps(manifest),
                        digest,
                        str(json_path),
                        str(markdown_path),
                        native_thread_id,
                        now,
                        now,
                        archive_id,
                    ),
                )
        return {
            "archive_id": archive_id,
            "employee_id": employee_id,
            "status": "SEALED",
            "content_hash": digest,
            "json_path": str(json_path),
            "markdown_path": str(markdown_path),
        }

    def mark_archive_partial(
        self,
        *,
        employee_id: str,
        error: dict[str, Any],
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            self._assert_outbox_lease(connection, outbox_lease)
            connection.execute(
                """
                UPDATE archives SET status = 'PARTIAL', error_json = ?, updated_at = ?
                WHERE employee_id = ? AND status IN ('STAGING', 'SEALED', 'PARTIAL')
                """,
                (json_dumps(error), now, employee_id),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("ARCHIVE_NOT_FOUND", f"No pending archive exists for {employee_id}")
            return dict(
                connection.execute("SELECT * FROM archives WHERE employee_id = ?", (employee_id,)).fetchone()
            )

    def archive_status(self, employee_id: str) -> dict[str, Any]:
        row = self._db().connection.execute(
            "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
        ).fetchone()
        if row is None:
            raise WorkforceError("ARCHIVE_NOT_FOUND", f"No archive exists for {employee_id}")
        return dict(row)

    def mark_native_archived(
        self,
        *,
        employee_id: str,
        rotation_id: str,
        native_thread_id: str,
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            self._assert_outbox_lease(connection, outbox_lease)
            archive = connection.execute(
                "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
            ).fetchone()
            if archive is None or archive["status"] not in {"SEALED", "PARTIAL", "NATIVE_ARCHIVED"}:
                raise WorkforceError("ARCHIVE_NOT_SEALED", "Portable archive is not sealed or explicitly partial")
            status = "PARTIAL" if archive["status"] == "PARTIAL" else "NATIVE_ARCHIVED"
            connection.execute(
                """
                UPDATE archives SET status = ?, native_thread_id = ?, updated_at = ?
                WHERE employee_id = ?
                """,
                (status, native_thread_id, now, employee_id),
            )
            connection.execute(
                """
                UPDATE rotations SET status = 'ARCHIVED', updated_at = ?
                WHERE rotation_id = ? AND status IN ('ARCHIVE_PENDING', 'ARCHIVED')
                """,
                (now, rotation_id),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("INVALID_ROTATION_STATE", "Rotation is not awaiting archive completion")
            return {
                "employee_id": employee_id,
                "rotation_id": rotation_id,
                "status": status,
                "native_thread_id": native_thread_id,
            }

    def verify_archive(self, employee_id: str) -> dict[str, Any]:
        row = self._db().connection.execute(
            "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
        ).fetchone()
        if row is None:
            raise WorkforceError("ARCHIVE_NOT_FOUND", f"No archive exists for {employee_id}")
        problems: list[str] = []
        try:
            manifest = json.loads(row["manifest_json"])
        except (TypeError, json.JSONDecodeError):
            manifest = {}
            problems.append("archive manifest is invalid")
        if manifest.get("content_hash") != row["content_hash"]:
            problems.append("archive database/manifest hash mismatch")
        if manifest.get("json_path") != row["json_path"] or manifest.get("markdown_path") != row["markdown_path"]:
            problems.append("archive database/manifest path mismatch")
        json_path = self._state_file_path(
            row["json_path"], label="portable JSON", problems=problems
        )
        markdown_path = self._state_file_path(
            row["markdown_path"], label="portable Markdown", problems=problems
        )
        if json_path is not None:
            if not json_path.is_file():
                problems.append("portable JSON is missing")
            else:
                try:
                    text = json_path.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    problems.append("portable JSON is unreadable")
                else:
                    digest = content_hash(text)
                    if digest != row["content_hash"] or digest != manifest.get("json_sha256"):
                        problems.append("portable JSON hash mismatch")
                    else:
                        try:
                            payload = json.loads(text)
                        except json.JSONDecodeError:
                            problems.append("portable JSON is invalid")
                        else:
                            if payload.get("employee_id") != employee_id:
                                problems.append("portable JSON employee mismatch")
        if markdown_path is not None:
            if not markdown_path.is_file():
                problems.append("portable Markdown is missing")
            else:
                try:
                    markdown = markdown_path.read_text(encoding="utf-8")
                except (OSError, UnicodeError):
                    problems.append("portable Markdown is unreadable")
                else:
                    if content_hash(markdown) != manifest.get("markdown_sha256"):
                        problems.append("portable Markdown hash mismatch")
        return {"employee_id": employee_id, "valid": not problems, "problems": problems}

    def history_show(
        self,
        *,
        requester_session_id: str,
        employee_id: str,
        reason: str,
    ) -> dict[str, Any]:
        reason = reason.strip()
        if not reason:
            raise WorkforceError("HISTORY_REASON_REQUIRED", "A history access reason is required")
        if len(reason) > 2000:
            raise WorkforceError("INPUT_TOO_LARGE", "history access reason exceeds 2000 characters")
        database = self._db()
        verification = self.verify_archive(employee_id)
        if not verification["valid"]:
            raise WorkforceError("ARCHIVE_INVALID", "Archive verification failed", details=verification)
        now = utc_now()
        with database.immediate() as connection:
            requester = self._employee_for_session(connection, requester_session_id)
            archive = connection.execute(
                "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
            ).fetchone()
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, details_json, created_at
                ) VALUES (?, 'HISTORY_ACCESSED', ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    requester["role_id"],
                    requester["employee_id"],
                    json_dumps(
                        {
                            "archive_id": archive["archive_id"],
                            "archived_employee_id": employee_id,
                            "reason": reason,
                        }
                    ),
                    now,
                ),
            )
        return json.loads(Path(archive["json_path"]).read_text(encoding="utf-8"))

    def count_audit_events(self, event_type: str) -> int:
        return self._db().connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE event_type = ?", (event_type,)
        ).fetchone()[0]

    def lease_outbox(
        self,
        *,
        worker_id: str,
        limit: int = 10,
        action_types: list[str] | None = None,
        lease_seconds: int = 60,
    ) -> list[dict[str, Any]]:
        if not worker_id.strip():
            raise WorkforceError("INVALID_WORKER", "worker_id is required")
        if limit < 1 or limit > 100:
            raise WorkforceError("INVALID_LIMIT", "limit must be between 1 and 100")
        database = self._db()
        now = utc_now()
        lease_until = utc_after(lease_seconds)
        leased: list[dict[str, Any]] = []
        with database.immediate() as connection:
            connection.execute(
                """
                UPDATE outbox_actions
                SET status = 'PENDING', lease_token = NULL, lease_until = NULL, updated_at = ?
                WHERE status = 'LEASED' AND lease_until IS NOT NULL AND lease_until <= ?
                """,
                (now, now),
            )
            parameters: list[Any] = [now]
            type_filter = ""
            if action_types:
                placeholders = ",".join("?" for _ in action_types)
                type_filter = f" AND action_type IN ({placeholders})"
                parameters.extend(action_types)
            parameters.append(limit)
            rows = connection.execute(
                f"""
                SELECT * FROM outbox_actions
                WHERE status = 'PENDING' AND available_at <= ? {type_filter}
                ORDER BY available_at, created_at, action_id
                LIMIT ?
                """,
                parameters,
            ).fetchall()
            for row in rows:
                lease_token = new_id("lease")
                connection.execute(
                    """
                    UPDATE outbox_actions
                    SET status = 'LEASED', attempt_count = attempt_count + 1,
                        lease_token = ?, lease_until = ?, updated_at = ?
                    WHERE action_id = ? AND status = 'PENDING'
                    """,
                    (lease_token, lease_until, now, row["action_id"]),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    continue
                item = dict(row)
                item["status"] = "LEASED"
                item["lease_token"] = lease_token
                item["lease_until"] = lease_until
                item["worker_id"] = worker_id
                item["payload"] = json.loads(item.pop("payload_json"))
                leased.append(item)
        return leased

    def complete_outbox(self, action_id: str, *, lease_token: str) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            connection.execute(
                """
                UPDATE outbox_actions
                SET status = 'DONE', lease_token = NULL, lease_until = NULL, updated_at = ?
                WHERE action_id = ? AND status = 'LEASED' AND lease_token = ?
                  AND lease_until > ?
                """,
                (now, action_id, lease_token, now),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_LEASE", "The outbox lease is missing, expired, or replaced")
            return dict(
                connection.execute("SELECT * FROM outbox_actions WHERE action_id = ?", (action_id,)).fetchone()
            )

    def renew_outbox_lease(
        self,
        action_id: str,
        *,
        lease_token: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any]:
        if lease_seconds < 1 or lease_seconds > 3600:
            raise WorkforceError("INVALID_LEASE", "lease_seconds must be between 1 and 3600")
        database = self._db()
        now = utc_now()
        lease_until = utc_after(lease_seconds)
        with database.immediate() as connection:
            connection.execute(
                """
                UPDATE outbox_actions SET lease_until = ?, updated_at = ?
                WHERE action_id = ? AND status = 'LEASED' AND lease_token = ?
                  AND lease_until > ?
                """,
                (lease_until, now, action_id, lease_token, now),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError(
                    "STALE_LEASE", "The outbox lease is missing, expired, or replaced"
                )
            return dict(
                connection.execute(
                    "SELECT * FROM outbox_actions WHERE action_id = ?", (action_id,)
                ).fetchone()
            )

    def outbox_status(self, action_id: str) -> dict[str, Any]:
        row = self._db().connection.execute(
            "SELECT * FROM outbox_actions WHERE action_id = ?", (action_id,)
        ).fetchone()
        if row is None:
            raise WorkforceError("OUTBOX_NOT_FOUND", f"Unknown outbox action: {action_id}")
        return dict(row)

    def fail_outbox(
        self,
        action_id: str,
        *,
        lease_token: str,
        error: dict[str, Any],
        retry_delay_seconds: int = 5,
        permanent: bool = False,
    ) -> dict[str, Any]:
        if retry_delay_seconds < 0 or retry_delay_seconds > 86_400:
            raise WorkforceError("INVALID_RETRY_DELAY", "retry delay must be between 0 and 86400 seconds")
        database = self._db()
        now = utc_now()
        available_at = utc_after(retry_delay_seconds)
        next_status = "FAILED" if permanent else "PENDING"
        with database.immediate() as connection:
            connection.execute(
                """
                UPDATE outbox_actions
                SET status = ?, lease_token = NULL, lease_until = NULL,
                    available_at = ?, last_error_json = ?, updated_at = ?
                WHERE action_id = ? AND status = 'LEASED' AND lease_token = ?
                  AND lease_until > ?
                """,
                (
                    next_status,
                    available_at,
                    json_dumps(error),
                    now,
                    action_id,
                    lease_token,
                    now,
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_LEASE", "The outbox lease is missing, expired, or replaced")
            return dict(
                connection.execute("SELECT * FROM outbox_actions WHERE action_id = ?", (action_id,)).fetchone()
            )

    def acquire_coordinator_lease(
        self,
        *,
        lease_name: str,
        owner_id: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any] | None:
        lease_name = lease_name.strip()
        owner_id = owner_id.strip()
        if not lease_name or not owner_id:
            raise WorkforceError("INVALID_LEASE", "lease_name and owner_id are required")
        if lease_seconds < 1 or lease_seconds > 3600:
            raise WorkforceError("INVALID_LEASE", "lease_seconds must be between 1 and 3600")
        database = self._db()
        now = utc_now()
        expires_at = utc_after(lease_seconds)
        lease_token = new_id("lease")
        token_hash = content_hash(lease_token)
        with database.immediate() as connection:
            row = connection.execute(
                "SELECT * FROM coordinator_leases WHERE lease_name = ?", (lease_name,)
            ).fetchone()
            if row is None:
                epoch = 1
                connection.execute(
                    """
                    INSERT INTO coordinator_leases(
                        lease_name, owner_id, lease_token_hash, lease_epoch, expires_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (lease_name, owner_id, token_hash, epoch, expires_at, now),
                )
            elif row["expires_at"] <= now:
                epoch = row["lease_epoch"] + 1
                connection.execute(
                    """
                    UPDATE coordinator_leases
                    SET owner_id = ?, lease_token_hash = ?, lease_epoch = ?,
                        expires_at = ?, updated_at = ?
                    WHERE lease_name = ? AND lease_epoch = ? AND expires_at <= ?
                    """,
                    (
                        owner_id,
                        token_hash,
                        epoch,
                        expires_at,
                        now,
                        lease_name,
                        row["lease_epoch"],
                        now,
                    ),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    return None
            else:
                return None
        return {
            "lease_name": lease_name,
            "owner_id": owner_id,
            "lease_token": lease_token,
            "lease_epoch": epoch,
            "expires_at": expires_at,
        }

    def renew_coordinator_lease(
        self,
        *,
        lease_name: str,
        lease_token: str,
        lease_seconds: int = 60,
    ) -> dict[str, Any]:
        if lease_seconds < 1 or lease_seconds > 3600:
            raise WorkforceError("INVALID_LEASE", "lease_seconds must be between 1 and 3600")
        database = self._db()
        now = utc_now()
        expires_at = utc_after(lease_seconds)
        with database.immediate() as connection:
            connection.execute(
                """
                UPDATE coordinator_leases SET expires_at = ?, updated_at = ?
                WHERE lease_name = ? AND lease_token_hash = ? AND expires_at > ?
                """,
                (expires_at, now, lease_name, content_hash(lease_token), now),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_LEASE", "The coordinator lease is missing, expired, or replaced")
            row = connection.execute(
                "SELECT * FROM coordinator_leases WHERE lease_name = ?", (lease_name,)
            ).fetchone()
            return {
                "lease_name": row["lease_name"],
                "owner_id": row["owner_id"],
                "lease_epoch": row["lease_epoch"],
                "expires_at": row["expires_at"],
            }

    def release_coordinator_lease(self, *, lease_name: str, lease_token: str) -> None:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            connection.execute(
                """
                UPDATE coordinator_leases SET expires_at = ?, updated_at = ?
                WHERE lease_name = ? AND lease_token_hash = ? AND expires_at > ?
                """,
                (now, now, lease_name, content_hash(lease_token), now),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_LEASE", "The coordinator lease is missing, expired, or replaced")

    def generation_stats(self, role_id: str) -> dict[str, int]:
        row = self._db().connection.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN status = 'ACTIVE' THEN 1 ELSE 0 END) AS active,
                   SUM(CASE WHEN status = 'RETIRED' THEN 1 ELSE 0 END) AS retired,
                   SUM(CASE WHEN status = 'DRAINING' THEN 1 ELSE 0 END) AS draining,
                   SUM(CASE WHEN status = 'QUIESCED' THEN 1 ELSE 0 END) AS quiesced
            FROM employees WHERE role_id = ? AND kind = 'ROOT'
            """,
            (role_id,),
        ).fetchone()
        return {key: int(row[key] or 0) for key in row.keys()}

    def check_invariants(self) -> list[dict[str, Any]]:
        connection = self._db().connection
        violations: list[dict[str, Any]] = []
        active_role_mismatches = connection.execute(
            """
            SELECT r.role_id, r.active_employee_id, r.routing_epoch,
                   e.role_id AS employee_role_id, e.status AS employee_status,
                   e.routing_epoch AS employee_epoch, e.kind
            FROM roles r LEFT JOIN employees e ON e.employee_id = r.active_employee_id
            WHERE r.status = 'ACTIVE' AND (
                e.employee_id IS NULL OR e.role_id != r.role_id OR e.status != 'ACTIVE'
                OR e.kind != 'ROOT' OR e.routing_epoch != r.routing_epoch
            )
            """
        ).fetchall()
        violations.extend(
            {"code": "ACTIVE_ROLE_POINTER", **dict(row)} for row in active_role_mismatches
        )
        compaction_mismatches = connection.execute(
            """
            SELECT e.employee_id, e.compaction_count, COUNT(c.event_id) AS event_count
            FROM employees e LEFT JOIN compaction_events c ON c.employee_id = e.employee_id
            WHERE e.kind = 'ROOT'
            GROUP BY e.employee_id, e.compaction_count
            HAVING e.compaction_count != COUNT(c.event_id)
            """
        ).fetchall()
        violations.extend(
            {"code": "COMPACTION_COUNT", **dict(row)} for row in compaction_mismatches
        )
        task_mismatches = connection.execute(
            """
            SELECT t.task_id, t.owner_role_id, t.current_employee_id, r.active_employee_id
            FROM tasks t JOIN roles r ON r.role_id = t.owner_role_id
            WHERE r.status = 'ACTIVE' AND t.status NOT IN ('DONE', 'CANCELLED')
              AND t.current_employee_id != r.active_employee_id
            """
        ).fetchall()
        violations.extend({"code": "TASK_HOLDER", **dict(row)} for row in task_mismatches)
        ack_mismatches = connection.execute(
            """
            SELECT m.message_id, COUNT(c.message_id) AS consumed_count
            FROM messages m LEFT JOIN consumed_messages c ON c.message_id = m.message_id
            WHERE m.status = 'ACKED'
            GROUP BY m.message_id
            HAVING COUNT(c.message_id) != 1
            """
        ).fetchall()
        violations.extend({"code": "ACK_LEDGER", **dict(row)} for row in ack_mismatches)
        duplicate_active = connection.execute(
            """
            SELECT role_id, COUNT(*) AS active_count FROM employees
            WHERE status = 'ACTIVE' AND kind = 'ROOT'
            GROUP BY role_id HAVING COUNT(*) != 1
            """
        ).fetchall()
        violations.extend({"code": "ACTIVE_EMPLOYEE_COUNT", **dict(row)} for row in duplicate_active)
        return violations

    def doctor(self) -> dict[str, Any]:
        database = self._db()
        integrity = database.integrity()
        violations = self.check_invariants()
        connection = database.connection
        mode_row = connection.execute(
            "SELECT value_json FROM project_settings WHERE key = 'mode'"
        ).fetchone()
        mode = json.loads(mode_row["value_json"]) if mode_row else "unknown"
        gate_row = connection.execute(
            "SELECT value_json FROM project_settings WHERE key = 'auto_gate'"
        ).fetchone()
        auto_gate = json.loads(gate_row["value_json"]) if gate_row else "UNVERIFIED"
        database_status = (
            "PASS"
            if integrity["integrity"] == "ok"
            and not integrity["foreign_key_violations"]
            and not violations
            else "FAIL"
        )
        now = utc_now()
        pending_outbox = connection.execute(
            "SELECT COUNT(*) FROM outbox_actions WHERE status IN ('PENDING', 'LEASED')"
        ).fetchone()[0]
        runnable_outbox = connection.execute(
            "SELECT COUNT(*) FROM outbox_actions WHERE status = 'PENDING' AND available_at <= ?",
            (now,),
        ).fetchone()[0]
        next_outbox = connection.execute(
            "SELECT MIN(available_at) FROM outbox_actions WHERE status = 'PENDING'"
        ).fetchone()[0]
        failed_outbox = connection.execute(
            "SELECT COUNT(*) FROM outbox_actions WHERE status = 'FAILED'"
        ).fetchone()[0]
        return {
            "database_status": database_status,
            "mode": mode,
            "auto_gate": auto_gate,
            "integrity": integrity,
            "invariant_violations": violations,
            "pending_outbox": pending_outbox,
            "runnable_outbox": runnable_outbox,
            "next_outbox_at": next_outbox,
            "failed_outbox": failed_outbox,
            "lifecycle_status": "DEGRADED" if failed_outbox else "READY",
        }

    def reconcile(self) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            requeued_messages = self._requeue_expired_message_deliveries(
                connection, now=now
            )
            connection.execute(
                """
                UPDATE outbox_actions
                SET status = 'PENDING', lease_token = NULL, lease_until = NULL, updated_at = ?
                WHERE status = 'LEASED' AND lease_until IS NOT NULL AND lease_until <= ?
                """,
                (now, now),
            )
            staging = [
                row["rotation_id"]
                for row in connection.execute(
                    "SELECT rotation_id FROM handoffs WHERE status = 'STAGING' ORDER BY created_at"
                ).fetchall()
            ]
        sealed: list[str] = []
        errors: list[dict[str, Any]] = []
        for rotation_id in staging:
            try:
                self._seal_handoff(rotation_id)
                sealed.append(rotation_id)
            except Exception as exc:
                errors.append({"rotation_id": rotation_id, "error": str(exc)})

        repaired_handoffs: list[str] = []
        invalid_handoffs: list[str] = []
        sealed_handoffs = database.connection.execute(
            "SELECT rotation_id, status FROM handoffs WHERE status IN ('SEALED', 'COMMITTED')"
        ).fetchall()
        for handoff_row in sealed_handoffs:
            verification = self.verify_handoff(handoff_row["rotation_id"])
            if verification["valid"]:
                continue
            if handoff_row["status"] == "SEALED":
                try:
                    self._seal_handoff(handoff_row["rotation_id"], repair=True)
                    verification = self.verify_handoff(handoff_row["rotation_id"])
                except Exception as exc:
                    errors.append(
                        {"rotation_id": handoff_row["rotation_id"], "error": str(exc)}
                    )
                if verification["valid"]:
                    repaired_handoffs.append(handoff_row["rotation_id"])
                    continue
            invalid_handoffs.append(handoff_row["rotation_id"])

        invalid_archives: list[str] = []
        archive_rows = database.connection.execute(
            """
            SELECT employee_id, status, content_hash, updated_at
            FROM archives WHERE status IN ('SEALED', 'NATIVE_ARCHIVED')
            """
        ).fetchall()
        for archive_row in archive_rows:
            observed = dict(archive_row)
            for attempt in range(4):
                verification = self.verify_archive(observed["employee_id"])
                if verification["valid"]:
                    break
                with database.immediate() as connection:
                    connection.execute(
                        """
                        UPDATE archives SET status = 'PARTIAL', error_json = ?, updated_at = ?
                        WHERE employee_id = ? AND status = ?
                          AND content_hash IS ? AND updated_at = ?
                        """,
                        (
                            json_dumps(verification),
                            utc_now(),
                            observed["employee_id"],
                            observed["status"],
                            observed["content_hash"],
                            observed["updated_at"],
                        ),
                    )
                    if connection.execute("SELECT changes()").fetchone()[0] == 1:
                        invalid_archives.append(observed["employee_id"])
                        break
                    current = connection.execute(
                        """
                        SELECT employee_id, status, content_hash, updated_at
                        FROM archives WHERE employee_id = ?
                        """,
                        (observed["employee_id"],),
                    ).fetchone()
                if current is None or current["status"] not in {"SEALED", "NATIVE_ARCHIVED"}:
                    break
                observed = dict(current)
            else:
                errors.append(
                    {
                        "employee_id": observed["employee_id"],
                        "error": "archive changed repeatedly during reconciliation",
                    }
                )
        return {
            "sealed_handoffs": sealed,
            "repaired_handoffs": repaired_handoffs,
            "invalid_handoffs": invalid_handoffs,
            "invalid_archives": invalid_archives,
            "requeued_messages": requeued_messages,
            "errors": errors,
            "invariant_violations": self.check_invariants(),
        }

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
    @staticmethod
    def _assert_outbox_lease(
        connection: sqlite3.Connection,
        outbox_lease: dict[str, str] | None,
    ) -> None:
        if outbox_lease is None:
            return
        action_id = outbox_lease.get("action_id")
        lease_token = outbox_lease.get("lease_token")
        if not action_id or not lease_token:
            raise WorkforceError("STALE_LEASE", "The outbox lease context is incomplete")
        row = connection.execute(
            """
            SELECT 1 FROM outbox_actions
            WHERE action_id = ? AND status = 'LEASED' AND lease_token = ?
              AND lease_until > ?
            """,
            (action_id, lease_token, utc_now()),
        ).fetchone()
        if row is None:
            raise WorkforceError(
                "STALE_LEASE", "The outbox lease is missing, expired, or replaced"
            )

    @classmethod
    def _assert_archive_outbox_lease(
        cls,
        connection: sqlite3.Connection,
        outbox_lease: dict[str, str] | None,
        *,
        employee_id: str,
        native_thread_id: str,
        archive_row: sqlite3.Row | None,
    ) -> None:
        if outbox_lease is None:
            return
        cls._assert_outbox_lease(connection, outbox_lease)
        action = connection.execute(
            "SELECT * FROM outbox_actions WHERE action_id = ?",
            (outbox_lease["action_id"],),
        ).fetchone()
        try:
            payload = json.loads(action["payload_json"])
        except (TypeError, json.JSONDecodeError):
            payload = None
        expected_payload_fields = {
            "archive_id",
            "rotation_id",
            "employee_id",
            "thread_id",
        }
        rotation = None
        session = None
        if isinstance(payload, dict) and isinstance(payload.get("rotation_id"), str):
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?",
                (payload["rotation_id"],),
            ).fetchone()
        if isinstance(payload, dict) and isinstance(payload.get("thread_id"), str):
            session = connection.execute(
                "SELECT employee_id FROM employee_sessions WHERE session_id = ?",
                (payload["thread_id"],),
            ).fetchone()
        valid = (
            action["action_type"] == "ARCHIVE_EMPLOYEE"
            and isinstance(payload, dict)
            and set(payload) == expected_payload_fields
            and archive_row is not None
            and action["aggregate_id"] == archive_row["archive_id"]
            and payload["archive_id"] == archive_row["archive_id"]
            and payload["employee_id"] == employee_id == archive_row["employee_id"]
            and payload["thread_id"] == native_thread_id == archive_row["native_thread_id"]
            and rotation is not None
            and rotation["rotation_id"] == payload["rotation_id"]
            and rotation["from_employee_id"] == employee_id
            and rotation["status"] in {"ARCHIVE_PENDING", "ARCHIVED"}
            and session is not None
            and session["employee_id"] == employee_id
        )
        if not valid:
            raise WorkforceError(
                "OUTBOX_ACTION_MISMATCH",
                "The lease does not belong to this employee archive action",
                details={
                    "action_id": action["action_id"],
                    "action_type": action["action_type"],
                    "employee_id": employee_id,
                    "native_thread_id": native_thread_id,
                },
            )
