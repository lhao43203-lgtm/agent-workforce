from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator


SCHEMA_VERSION = 9


SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_ownership (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    project_id TEXT NOT NULL UNIQUE,
    state TEXT NOT NULL CHECK (state IN ('ACTIVE', 'MOVING', 'EXPORTED', 'IMPORTING')),
    device_id TEXT NOT NULL,
    ownership_epoch INTEGER NOT NULL CHECK (ownership_epoch >= 1),
    active_transfer_id TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS device_transfers (
    transfer_id TEXT PRIMARY KEY,
    source_device_id TEXT NOT NULL,
    source_ownership_epoch INTEGER NOT NULL CHECK (source_ownership_epoch >= 1),
    target_device_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('PREPARING', 'EXPORTED', 'IMPORTING', 'COMMITTED', 'FAILED')),
    claim_token_hash TEXT NOT NULL,
    claimed_manifest_hash TEXT,
    requested_by_employee_id TEXT,
    created_at TEXT NOT NULL,
    exported_at TEXT,
    claimed_at TEXT,
    committed_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roles (
    role_id TEXT PRIMARY KEY,
    alias TEXT NOT NULL COLLATE NOCASE UNIQUE,
    display_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ACTIVE', 'ROTATING', 'PAUSED')),
    active_employee_id TEXT,
    routing_epoch INTEGER NOT NULL CHECK (routing_epoch >= 1),
    work_revision INTEGER NOT NULL DEFAULT 0 CHECK (work_revision >= 0),
    handbook_version INTEGER NOT NULL CHECK (handbook_version >= 1),
    handbook_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handbook_versions (
    role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    version INTEGER NOT NULL CHECK (version >= 1),
    body_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    file_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (role_id, version),
    UNIQUE (role_id, content_hash)
);

CREATE TABLE IF NOT EXISTS employees (
    employee_id TEXT PRIMARY KEY,
    role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    generation_no INTEGER NOT NULL CHECK (generation_no >= 1),
    attempt_no INTEGER NOT NULL DEFAULT 1 CHECK (attempt_no >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('ROOT', 'TEMP_SUBAGENT')),
    status TEXT NOT NULL CHECK (status IN (
        'PROVISIONING', 'ACTIVE', 'DRAINING', 'QUIESCED', 'RETIRED', 'FAILED'
    )),
    routing_epoch INTEGER NOT NULL CHECK (routing_epoch >= 1),
    compaction_count INTEGER NOT NULL DEFAULT 0 CHECK (compaction_count >= 0),
    started_at TEXT,
    retired_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (role_id, generation_no, attempt_no)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_employee_per_role
ON employees(role_id) WHERE status = 'ACTIVE' AND kind = 'ROOT';

CREATE TABLE IF NOT EXISTS employee_sessions (
    session_id TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES employees(employee_id) ON DELETE RESTRICT,
    endpoint_kind TEXT NOT NULL CHECK (endpoint_kind IN ('ROOT', 'TEMP_SUBAGENT')),
    parent_session_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('STARTING', 'ACTIVE', 'CLOSED', 'FAILED')),
    claim_token_hash TEXT,
    session_capability_hash TEXT,
    lease_until TEXT,
    compaction_baseline_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_session_per_employee
ON employee_sessions(employee_id) WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS organizations (
    organization_id TEXT PRIMARY KEY,
    template_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ONBOARDING', 'ACTIVE', 'UPGRADING', 'DEGRADED')),
    current_organization_version INTEGER NOT NULL CHECK (current_organization_version >= 1),
    pending_upgrade_id TEXT,
    ownership_status TEXT NOT NULL CHECK (ownership_status IN ('DRAFT', 'FINAL')),
    ownership_revision INTEGER NOT NULL CHECK (ownership_revision >= 1),
    agents_section_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS project_organization (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    organization_id TEXT NOT NULL UNIQUE REFERENCES organizations(organization_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS organization_versions (
    organization_id TEXT NOT NULL REFERENCES organizations(organization_id) ON DELETE RESTRICT,
    organization_version INTEGER NOT NULL CHECK (organization_version >= 1),
    template_id TEXT NOT NULL,
    template_version INTEGER NOT NULL CHECK (template_version >= 1),
    template_hash TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('STAGED', 'ACTIVE', 'SUPERSEDED')),
    created_at TEXT NOT NULL,
    activated_at TEXT,
    PRIMARY KEY (organization_id, organization_version),
    UNIQUE (organization_id, template_id, template_version)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_active_organization_version
ON organization_versions(organization_id) WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS organization_slots (
    slot_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL REFERENCES organizations(organization_id) ON DELETE RESTRICT,
    alias TEXT NOT NULL COLLATE NOCASE,
    role_id TEXT NOT NULL UNIQUE REFERENCES roles(role_id) ON DELETE RESTRICT,
    batch_no INTEGER NOT NULL CHECK (batch_no BETWEEN 1 AND 3),
    status TEXT NOT NULL CHECK (status IN ('MISSING', 'PROVISIONING', 'ACTIVE', 'UPGRADE_PENDING')),
    expected_template_version INTEGER NOT NULL CHECK (expected_template_version >= 1),
    expected_handbook_hash TEXT NOT NULL,
    current_employee_id TEXT REFERENCES employees(employee_id) ON DELETE RESTRICT,
    row_version INTEGER NOT NULL DEFAULT 1 CHECK (row_version >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (organization_id, alias)
);

CREATE TABLE IF NOT EXISTS organization_command_results (
    scope_id TEXT NOT NULL,
    command_id TEXT NOT NULL,
    command_type TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (scope_id, command_id)
);

CREATE TABLE IF NOT EXISTS organization_onboarding_jobs (
    onboarding_job_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL REFERENCES organizations(organization_id) ON DELETE RESTRICT,
    slot_id TEXT NOT NULL UNIQUE REFERENCES organization_slots(slot_id) ON DELETE RESTRICT,
    batch_no INTEGER NOT NULL CHECK (batch_no BETWEEN 1 AND 3),
    status TEXT NOT NULL CHECK (status IN (
        'BLOCKED', 'PENDING', 'PROVISIONING', 'WAITING_MANUAL', 'ACTIVE', 'FAILED'
    )),
    claim_token_hash TEXT,
    candidate_employee_id TEXT REFERENCES employees(employee_id) ON DELETE RESTRICT,
    candidate_session_id TEXT REFERENCES employee_sessions(session_id) ON DELETE RESTRICT,
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    ticket_expires_at TEXT,
    last_error_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS organization_upgrades (
    upgrade_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL REFERENCES organizations(organization_id) ON DELETE RESTRICT,
    from_organization_version INTEGER NOT NULL CHECK (from_organization_version >= 1),
    to_organization_version INTEGER NOT NULL CHECK (to_organization_version >= 2),
    template_id TEXT NOT NULL,
    template_version INTEGER NOT NULL CHECK (template_version >= 1),
    template_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('SYNCING', 'COMMITTED', 'FAILED')),
    request_id TEXT NOT NULL,
    source_task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    initiated_by_employee_id TEXT NOT NULL REFERENCES employees(employee_id) ON DELETE RESTRICT,
    approvals_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    committed_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (organization_id, to_organization_version),
    UNIQUE (organization_id, template_id, template_version)
);

CREATE UNIQUE INDEX IF NOT EXISTS one_pending_organization_upgrade
ON organization_upgrades(organization_id) WHERE status = 'SYNCING';

CREATE TABLE IF NOT EXISTS organization_handbook_staging (
    upgrade_id TEXT NOT NULL REFERENCES organization_upgrades(upgrade_id) ON DELETE RESTRICT,
    role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    target_handbook_version INTEGER NOT NULL CHECK (target_handbook_version >= 1),
    handbook_hash TEXT NOT NULL,
    body_json TEXT NOT NULL,
    file_path TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'CONFIRMED', 'COMMITTED')),
    confirmed_employee_id TEXT REFERENCES employees(employee_id) ON DELETE RESTRICT,
    confirmed_routing_epoch INTEGER,
    confirmed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (upgrade_id, role_id)
);

CREATE TABLE IF NOT EXISTS organization_approval_evidence (
    approval_id TEXT PRIMARY KEY,
    organization_id TEXT NOT NULL REFERENCES organizations(organization_id) ON DELETE RESTRICT,
    approval_kind TEXT NOT NULL CHECK (approval_kind IN ('OWNERSHIP', 'TEMPLATE_UPGRADE')),
    request_id TEXT NOT NULL,
    target_hash TEXT NOT NULL,
    message_id TEXT NOT NULL UNIQUE REFERENCES messages(message_id) ON DELETE RESTRICT,
    approver_role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    approver_employee_id TEXT NOT NULL REFERENCES employees(employee_id) ON DELETE RESTRICT,
    evidence_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (organization_id, approval_kind, request_id, approver_role_id)
);

CREATE TABLE IF NOT EXISTS organization_ownership_policies (
    organization_id TEXT NOT NULL REFERENCES organizations(organization_id) ON DELETE RESTRICT,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    status TEXT NOT NULL CHECK (status IN ('DRAFT', 'FINAL')),
    body_json TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    adr_task_id TEXT REFERENCES tasks(task_id) ON DELETE RESTRICT,
    approvals_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    finalized_at TEXT,
    PRIMARY KEY (organization_id, revision),
    UNIQUE (organization_id, content_hash)
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    objective TEXT NOT NULL,
    acceptance_json TEXT NOT NULL,
    owner_role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    current_employee_id TEXT NOT NULL REFERENCES employees(employee_id) ON DELETE RESTRICT,
    status TEXT NOT NULL CHECK (status IN (
        'BACKLOG', 'READY', 'IN_PROGRESS', 'BLOCKED', 'DONE', 'CANCELLED'
    )),
    version INTEGER NOT NULL CHECK (version >= 1),
    checkpoint TEXT,
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    verification_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS employee_task_assignments (
    employee_id TEXT NOT NULL REFERENCES employees(employee_id) ON DELETE RESTRICT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    assigned_at TEXT NOT NULL,
    released_at TEXT,
    PRIMARY KEY (employee_id, task_id)
);

CREATE TABLE IF NOT EXISTS subagent_runs (
    run_id TEXT PRIMARY KEY,
    parent_session_id TEXT NOT NULL REFERENCES employee_sessions(session_id) ON DELETE RESTRICT,
    turn_id TEXT NOT NULL,
    tool_use_id TEXT UNIQUE,
    agent_id TEXT UNIQUE,
    task_id TEXT REFERENCES tasks(task_id) ON DELETE RESTRICT,
    employee_id TEXT UNIQUE REFERENCES employees(employee_id) ON DELETE RESTRICT,
    status TEXT NOT NULL CHECK (status IN ('AUTHORIZED', 'ACTIVE', 'CLOSED')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS subagent_runs_parent_turn
ON subagent_runs(parent_session_id, turn_id, status, created_at);

CREATE TABLE IF NOT EXISTS task_events (
    event_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    version INTEGER NOT NULL CHECK (version >= 1),
    command_id TEXT NOT NULL,
    actor_employee_id TEXT NOT NULL REFERENCES employees(employee_id) ON DELETE RESTRICT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (task_id, version),
    UNIQUE (task_id, command_id)
);

CREATE TABLE IF NOT EXISTS command_results (
    actor_role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    command_id TEXT NOT NULL,
    command_type TEXT NOT NULL CHECK (command_type IN ('TASK_CREATE', 'TASK_UPDATE')),
    payload_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (actor_role_id, command_id)
);

CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    sender_role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    sender_employee_id TEXT NOT NULL REFERENCES employees(employee_id) ON DELETE RESTRICT,
    recipient_role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    task_id TEXT REFERENCES tasks(task_id) ON DELETE RESTRICT,
    body TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('QUEUED', 'DELIVERED', 'ACKED', 'DEAD_LETTER')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (sender_role_id, idempotency_key)
);

CREATE TABLE IF NOT EXISTS message_deliveries (
    message_id TEXT NOT NULL REFERENCES messages(message_id) ON DELETE RESTRICT,
    recipient_role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    leased_employee_id TEXT REFERENCES employees(employee_id) ON DELETE RESTRICT,
    attempt_token TEXT,
    status TEXT NOT NULL CHECK (status IN ('QUEUED', 'LEASED', 'DELIVERED', 'ACKED')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    lease_until TEXT,
    delivered_at TEXT,
    acked_at TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (message_id, recipient_role_id)
);

CREATE TABLE IF NOT EXISTS consumed_messages (
    recipient_role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    handler TEXT NOT NULL,
    message_id TEXT NOT NULL REFERENCES messages(message_id) ON DELETE RESTRICT,
    result_json TEXT NOT NULL,
    consumed_at TEXT NOT NULL,
    PRIMARY KEY (recipient_role_id, handler, message_id)
);

CREATE TABLE IF NOT EXISTS compaction_events (
    event_id TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES employees(employee_id) ON DELETE RESTRICT,
    source_item_id TEXT,
    provisional_key TEXT,
    trigger TEXT NOT NULL CHECK (trigger IN ('manual', 'auto', 'unknown')),
    status TEXT NOT NULL CHECK (status IN ('PROVISIONAL', 'CONFIRMED')),
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    UNIQUE (employee_id, source_item_id),
    UNIQUE (employee_id, provisional_key)
);

CREATE TABLE IF NOT EXISTS rotations (
    rotation_id TEXT PRIMARY KEY,
    role_id TEXT NOT NULL REFERENCES roles(role_id) ON DELETE RESTRICT,
    from_employee_id TEXT NOT NULL UNIQUE REFERENCES employees(employee_id) ON DELETE RESTRICT,
    successor_employee_id TEXT REFERENCES employees(employee_id) ON DELETE RESTRICT,
    successor_generation_no INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'PREPARING', 'HANDOFF_READY', 'SUCCESSOR_STARTED', 'ACKED',
        'COMMITTED', 'ARCHIVE_PENDING', 'ARCHIVED', 'FAILED'
    )),
    claim_token_hash TEXT NOT NULL,
    expected_routing_epoch INTEGER NOT NULL,
    work_revision INTEGER,
    task_set_hash TEXT,
    handbook_version INTEGER,
    handbook_hash TEXT,
    handoff_version INTEGER,
    handoff_hash TEXT,
    cause TEXT NOT NULL DEFAULT 'CONTEXT_COMPACTION'
        CHECK (cause IN ('CONTEXT_COMPACTION', 'DEVICE_MOVE')),
    transfer_id TEXT REFERENCES device_transfers(transfer_id) ON DELETE RESTRICT,
    error_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (role_id, successor_generation_no)
);

CREATE TABLE IF NOT EXISTS rotation_task_baselines (
    rotation_id TEXT NOT NULL REFERENCES rotations(rotation_id) ON DELETE RESTRICT,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    task_version INTEGER NOT NULL CHECK (task_version >= 1),
    created_at TEXT NOT NULL,
    PRIMARY KEY (rotation_id, task_id)
);

CREATE TABLE IF NOT EXISTS handoffs (
    rotation_id TEXT NOT NULL REFERENCES rotations(rotation_id) ON DELETE RESTRICT,
    version INTEGER NOT NULL CHECK (version >= 1),
    status TEXT NOT NULL CHECK (status IN ('STAGING', 'SEALED', 'COMMITTED')),
    snapshot_json TEXT NOT NULL,
    content_hash TEXT,
    json_path TEXT NOT NULL,
    markdown_path TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sealed_at TEXT,
    PRIMARY KEY (rotation_id, version)
);

CREATE TABLE IF NOT EXISTS handoff_tasks (
    rotation_id TEXT NOT NULL REFERENCES rotations(rotation_id) ON DELETE RESTRICT,
    handoff_version INTEGER NOT NULL,
    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE RESTRICT,
    task_version INTEGER NOT NULL,
    snapshot_json TEXT NOT NULL,
    PRIMARY KEY (rotation_id, handoff_version, task_id),
    FOREIGN KEY (rotation_id, handoff_version)
        REFERENCES handoffs(rotation_id, version) ON DELETE RESTRICT
);

CREATE TABLE IF NOT EXISTS archives (
    archive_id TEXT PRIMARY KEY,
    employee_id TEXT NOT NULL UNIQUE REFERENCES employees(employee_id) ON DELETE RESTRICT,
    status TEXT NOT NULL CHECK (status IN ('STAGING', 'SEALED', 'NATIVE_ARCHIVED', 'PARTIAL')),
    manifest_json TEXT NOT NULL,
    content_hash TEXT,
    json_path TEXT,
    markdown_path TEXT,
    native_thread_id TEXT,
    error_json TEXT,
    created_at TEXT NOT NULL,
    sealed_at TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox_actions (
    action_id TEXT PRIMARY KEY,
    action_type TEXT NOT NULL,
    aggregate_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('PENDING', 'LEASED', 'DONE', 'FAILED')),
    attempt_count INTEGER NOT NULL DEFAULT 0,
    lease_token TEXT,
    lease_until TEXT,
    available_at TEXT NOT NULL,
    last_error_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS outbox_pending
ON outbox_actions(status, available_at);

CREATE TABLE IF NOT EXISTS coordinator_leases (
    lease_name TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    lease_token_hash TEXT NOT NULL,
    lease_epoch INTEGER NOT NULL CHECK (lease_epoch >= 1),
    expires_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    audit_id TEXT PRIMARY KEY,
    event_type TEXT NOT NULL,
    role_id TEXT REFERENCES roles(role_id) ON DELETE RESTRICT,
    employee_id TEXT REFERENCES employees(employee_id) ON DELETE RESTRICT,
    task_id TEXT REFERENCES tasks(task_id) ON DELETE RESTRICT,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class SchemaVersionError(RuntimeError):
    def __init__(self, current_version: int, supported_version: int):
        super().__init__(
            f"Database schema version {current_version} is newer than supported version "
            f"{supported_version}"
        )
        self.current_version = current_version
        self.supported_version = supported_version


class Database:
    def __init__(self, path: Path):
        self.path = path
        self.write_guard: Callable[[sqlite3.Connection], None] | None = None
        self.connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA busy_timeout = 5000")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA synchronous = FULL")

    def current_schema_version(self) -> int:
        migrations_table = self.connection.execute(
            """
            SELECT 1 FROM sqlite_master
            WHERE type = 'table' AND name = 'schema_migrations'
            """
        ).fetchone()
        if migrations_table is None:
            return 0
        row = self.connection.execute(
            "SELECT COALESCE(MAX(version), 0) FROM schema_migrations"
        ).fetchone()
        return int(row[0])

    def migrate(self, now: str) -> int:
        previous_version = self.current_schema_version()
        if previous_version > SCHEMA_VERSION:
            raise SchemaVersionError(previous_version, SCHEMA_VERSION)
        if previous_version < SCHEMA_VERSION:
            self.initialize(now)
        return previous_version

    def initialize(self, now: str) -> None:
        current_version = self.current_schema_version()
        if current_version > SCHEMA_VERSION:
            raise SchemaVersionError(current_version, SCHEMA_VERSION)
        self.connection.executescript(SCHEMA)
        session_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(employee_sessions)")
        }
        if "compaction_baseline_json" not in session_columns:
            self.connection.execute(
                "ALTER TABLE employee_sessions ADD COLUMN compaction_baseline_json TEXT"
            )
        if "session_capability_hash" not in session_columns:
            self.connection.execute(
                "ALTER TABLE employee_sessions ADD COLUMN session_capability_hash TEXT"
            )
            # Schema v7 used claim_token_hash for both trusted successor
            # enrollment and active-session authentication. Preserve active
            # credentials while leaving in-flight successor capabilities empty
            # so the next exact claim rotates them away from the handoff token.
            self.connection.execute(
                """
                UPDATE employee_sessions
                SET session_capability_hash = claim_token_hash
                WHERE status = 'ACTIVE' AND claim_token_hash IS NOT NULL
                """
            )
        rotation_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(rotations)")
        }
        if "cause" not in rotation_columns:
            self.connection.execute(
                "ALTER TABLE rotations ADD COLUMN cause TEXT NOT NULL DEFAULT 'CONTEXT_COMPACTION'"
            )
        if "transfer_id" not in rotation_columns:
            self.connection.execute("ALTER TABLE rotations ADD COLUMN transfer_id TEXT")
        # Version 1 used an index predicate that also included temporary
        # subagents. Rebuild it deterministically so existing projects can
        # register temporary employees without weakening the one-root-holder
        # invariant.
        self.connection.execute("DROP INDEX IF EXISTS one_active_employee_per_role")
        self.connection.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_employee_per_role
            ON employees(role_id) WHERE status = 'ACTIVE' AND kind = 'ROOT'
            """
        )
        self.connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (SCHEMA_VERSION, now),
        )

    @contextmanager
    def immediate(self, *, bypass_guard: bool = False) -> Iterator[sqlite3.Connection]:
        delay = 0.01
        for attempt in range(6):
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 5:
                    raise
                time.sleep(delay)
                delay *= 2
        try:
            if self.write_guard is not None and not bypass_guard:
                self.write_guard(self.connection)
            yield self.connection
        except Exception:
            self.connection.rollback()
            raise
        else:
            self.connection.commit()

    def close(self) -> None:
        self.connection.close()

    def integrity(self) -> dict[str, object]:
        foreign_keys = [dict(row) for row in self.connection.execute("PRAGMA foreign_key_check")]
        integrity = self.connection.execute("PRAGMA integrity_check").fetchone()[0]
        return {"foreign_key_violations": foreign_keys, "integrity": integrity}


def json_dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
