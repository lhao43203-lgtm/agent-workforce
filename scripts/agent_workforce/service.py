from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from .archive import PortableArchiveBuilder
from .db import Database, SCHEMA_VERSION, SchemaVersionError, json_dumps
from .organization import (
    OrganizationTemplateError,
    TemplateRepository,
    merge_shared_policy,
    runtime_profile_for_alias,
    validate_ownership_entries,
)


TASK_STATUSES = {"BACKLOG", "READY", "IN_PROGRESS", "BLOCKED", "DONE", "CANCELLED"}
TERMINAL_TASK_STATUSES = {"DONE", "CANCELLED"}
MAX_HANDBOOK_BYTES = 1_048_576
MAX_OBJECTIVE_CHARS = 20_000
MAX_BODY_CHARS = 100_000
MAX_STATE_JSON_BYTES = 1_048_576
MAX_NEXT_ACTION_CHARS = 4_096
MAX_COMMAND_ID_CHARS = 256
MAX_LEGACY_WORK_REQUEST_BINDINGS = 100
LEGACY_WORK_REQUEST_RECEIPT_PREFIX = "legacy_work_request_binding_v1:"
WORK_REQUEST_CHECKPOINT_CUTOVER_KEY = "work_request_checkpoint_contract_v1"
MESSAGE_LEASE_SECONDS = 300
CONTINUATION_HOLD_AT = "9999-12-31T23:59:59.999999Z"
AUTO_GATE_STATUSES = {"UNVERIFIED", "READY", "DEGRADED", "DISABLED"}
DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{3,128}$")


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


class _OrganizationCommandReplay(Exception):
    """Move a durable organization-command replay outside the SQL transaction."""

    def __init__(self, result: dict[str, Any]):
        super().__init__("organization command replay")
        self.result = result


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


def _file_content_state(path: Path) -> tuple[bool, str | None]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return False, None
    except IsADirectoryError:
        return True, None
    return True, hashlib.sha256(raw).hexdigest()


def atomic_write_text(
    path: Path,
    text: str,
    *,
    expected_state: tuple[bool, str | None] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(8):
            if expected_state is not None:
                observed_state = _file_content_state(path)
                if observed_state != expected_state:
                    raise WorkforceError(
                        "AGENTS_POLICY_CONCURRENT_MODIFICATION",
                        "AGENTS.md changed after it was read; the managed policy was not overwritten",
                        details={
                            "path": str(path),
                            "expected_exists": expected_state[0],
                            "expected_sha256": expected_state[1],
                            "observed_exists": observed_state[0],
                            "observed_sha256": observed_state[1],
                        },
                    )
            try:
                os.replace(temp_name, path)
                break
            except PermissionError:
                if attempt == 7:
                    raise
                time.sleep(min(0.025 * (2**attempt), 0.2))
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def _file_sha256_bytes(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_reparse_path(path: Path) -> bool:
    try:
        stat_result = path.lstat()
    except OSError:
        return False
    if path.is_symlink():
        return True
    attributes = getattr(stat_result, "st_file_attributes", 0)
    reparse_flag = getattr(stat_result, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_flag)


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _validate_device_state_root(project_root: Path, configured_root: str | Path) -> Path:
    expanded = Path(configured_root).expanduser()
    lexical = expanded.absolute()
    resolved = lexical.resolve(strict=False)
    project_lexical = project_root.absolute()
    project_resolved = project_root.resolve(strict=False)
    if any(
        _is_within(candidate, project)
        for candidate in (lexical, resolved)
        for project in (project_lexical, project_resolved)
    ):
        raise WorkforceError(
            "DEVICE_STATE_UNSAFE",
            "Device-private capability state must be outside the project tree",
            details={"path": str(lexical), "project_root": str(project_resolved)},
        )
    for candidate in (lexical, *lexical.parents):
        if _is_reparse_path(candidate):
            raise WorkforceError(
                "DEVICE_STATE_UNSAFE",
                "Device-private capability state cannot traverse a reparse point",
                details={"path": str(lexical), "reparse_point": str(candidate)},
            )
    return resolved


def _validate_device_capability_path(
    project_root: Path, device_state_root: Path, capability_path: Path
) -> Path:
    root = device_state_root.resolve(strict=False)
    lexical = capability_path.absolute()
    resolved = lexical.resolve(strict=False)
    project = project_root.resolve(strict=False)
    if not _is_within(lexical, root) or not _is_within(resolved, root):
        raise WorkforceError(
            "DEVICE_STATE_UNSAFE",
            "Device capability path escapes its private state root",
            details={"path": str(lexical), "device_state_root": str(root)},
        )
    if _is_within(lexical, project) or _is_within(resolved, project):
        raise WorkforceError(
            "DEVICE_STATE_UNSAFE",
            "Device capability path resolves inside the project tree",
            details={"path": str(lexical), "project_root": str(project)},
        )
    for candidate in (lexical, *lexical.parents):
        if _is_reparse_path(candidate):
            raise WorkforceError(
                "DEVICE_STATE_UNSAFE",
                "Device capability path cannot traverse a reparse point",
                details={"path": str(lexical), "reparse_point": str(candidate)},
            )
        if candidate == root:
            break
    return resolved


def _preflight_sealed_export(
    state_root: Path, *, device_state_root: Path, device_id: str
) -> None:
    """Reject a copied WAL and verify sealed bytes before SQLite can recover it."""

    marker_path = state_root / "project.json"
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return
    if marker.get("ownership_state") != "EXPORTED":
        return
    transfer_id = marker.get("active_transfer_id")
    if not isinstance(transfer_id, str) or re.fullmatch(r"xfer_[0-9a-f]{32}", transfer_id) is None:
        raise WorkforceError("PROJECT_MARKER_INVALID", "Sealed export transfer ID is invalid")
    project_id = marker.get("project_id")
    source_recovery = False
    if (
        isinstance(project_id, str)
        and marker.get("device_id") == device_id
        and re.fullmatch(r"project_[0-9a-f]{32}", project_id) is not None
    ):
        device_key = hashlib.sha256(device_id.encode("utf-8")).hexdigest()
        capability_path = _validate_device_capability_path(
            state_root.parent,
            device_state_root,
            device_state_root
            / "source-capabilities"
            / device_key
            / project_id
            / f"{transfer_id}.json",
        )
        try:
            capability = json.loads(capability_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
            capability = None
        source_recovery = (
            isinstance(capability, dict)
            and capability.get("transfer_id") == transfer_id
            and isinstance(capability.get("transfer_token"), str)
            and capability.get("manifest_hash") is None
        )
    if source_recovery:
        return
    sidecars = [
        state_root / "workforce.sqlite3-wal",
        state_root / "workforce.sqlite3-shm",
    ]
    present_sidecars = [str(path) for path in sidecars if path.exists()]
    if present_sidecars:
        raise WorkforceError(
            "DEVICE_EXPORT_SIDECAR_PRESENT",
            "A sealed project copy contains SQLite WAL/SHM sidecars; close the source and copy it again",
            details={"paths": present_sidecars},
        )
    manifest_path = state_root / "transfers" / transfer_id / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
        raise WorkforceError("MANIFEST_INVALID", "Sealed export manifest is unreadable") from exc
    declared = manifest.get("files")
    if not isinstance(declared, list) or any(not isinstance(item, dict) for item in declared):
        raise WorkforceError("MANIFEST_INVALID", "Sealed export file list is invalid")
    paths: set[str] = set()
    for item in declared:
        raw_path = item.get("path")
        if (
            not isinstance(raw_path, str)
            or not raw_path
            or "\\" in raw_path
            or ":" in raw_path
        ):
            raise WorkforceError("MANIFEST_INVALID", "Sealed export path is invalid")
        relative = PurePosixPath(raw_path)
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise WorkforceError("MANIFEST_INVALID", "Sealed export path is not canonical")
        if raw_path in paths:
            raise WorkforceError("MANIFEST_INVALID", "Sealed export path is duplicated")
        paths.add(raw_path)
        path = (state_root / Path(*relative.parts)).resolve(strict=False)
        try:
            path.relative_to(state_root.resolve())
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkforceError("MANIFEST_INVALID", "Sealed export path escapes project state") from exc
        if path.is_symlink() or not path.is_file():
            raise WorkforceError(
                "MANIFEST_FILE_MISMATCH",
                "A sealed export file is missing or linked",
                details={"path": raw_path},
            )
        if (
            type(item.get("size")) is not int
            or item["size"] != path.stat().st_size
            or not isinstance(item.get("sha256"), str)
            or item["sha256"] != _file_sha256_bytes(path)
        ):
            raise WorkforceError(
                "MANIFEST_FILE_MISMATCH",
                "A sealed export file changed before SQLite was opened",
                details={"path": raw_path},
            )
    if not {"project.json", "workforce.sqlite3"}.issubset(paths):
        raise WorkforceError("MANIFEST_INVALID", "Sealed export manifest is incomplete")


def local_device_id() -> str:
    override = os.environ.get("AGENT_WORKFORCE_DEVICE_ID", "").strip()
    if override:
        if DEVICE_ID_PATTERN.fullmatch(override) is None:
            raise WorkforceError(
                "INVALID_DEVICE_ID", "AGENT_WORKFORCE_DEVICE_ID is invalid"
            )
        return override
    configured_path = os.environ.get("AGENT_WORKFORCE_DEVICE_FILE", "").strip()
    identity_path = (
        Path(configured_path).expanduser()
        if configured_path
        else Path.home() / ".agents" / "agent-workforce" / "device.json"
    )
    def read_identity() -> str:
        try:
            payload = json.loads(identity_path.read_text(encoding="utf-8"))
            value = payload.get("device_id")
        except (OSError, UnicodeError, json.JSONDecodeError, AttributeError) as exc:
            raise WorkforceError(
                "DEVICE_ID_INVALID",
                "The installation device identity is unreadable",
                details={"path": str(identity_path)},
            ) from exc
        if not isinstance(value, str) or DEVICE_ID_PATTERN.fullmatch(value) is None:
            raise WorkforceError(
                "DEVICE_ID_INVALID",
                "The installation device identity is invalid",
                details={"path": str(identity_path)},
            )
        return value

    identity_path.parent.mkdir(parents=True, exist_ok=True)
    last_read_error: WorkforceError | None = None
    for attempt in range(100):
        if identity_path.exists():
            try:
                return read_identity()
            except WorkforceError as exc:
                last_read_error = exc
                if attempt < 99:
                    time.sleep(0.01)
                    continue
                raise
        value = new_id("dev")
        body = (
            json.dumps(
                {"device_id": value, "created_at": utc_now()},
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        try:
            descriptor = os.open(identity_path, flags, 0o600)
        except FileExistsError:
            time.sleep(0.01)
            continue
        except OSError as exc:
            raise WorkforceError(
                "DEVICE_ID_CREATE_FAILED",
                "The installation device identity could not be created",
                retryable=True,
                details={"path": str(identity_path)},
            ) from exc
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(body)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            try:
                identity_path.unlink()
            except OSError:
                pass
            raise
        return value
    if last_read_error is not None:
        raise last_read_error
    raise WorkforceError(
        "DEVICE_ID_CREATE_BUSY",
        "Another process is still creating the installation device identity",
        retryable=True,
        details={"path": str(identity_path)},
    )


class Workforce:
    def __init__(
        self,
        project_root: str | Path,
        *,
        device_id: str | None = None,
        device_state_root: str | Path | None = None,
        template_root: str | Path | None = None,
    ):
        self.project_root = Path(project_root).resolve()
        self.state_root = self.project_root / ".agent-workforce"
        self.device_id = device_id or local_device_id()
        if DEVICE_ID_PATTERN.fullmatch(self.device_id) is None:
            raise WorkforceError("INVALID_DEVICE_ID", "device_id is invalid")
        configured_device_state = os.environ.get(
            "AGENT_WORKFORCE_DEVICE_STATE_DIR", ""
        ).strip()
        configured_device_state_root = (
            device_state_root
            or configured_device_state
            or (Path.home() / ".agents" / "agent-workforce")
        )
        self.device_state_root = _validate_device_state_root(
            self.project_root, configured_device_state_root
        )
        self.template_repository = (
            TemplateRepository(template_root)
            if template_root is not None
            else TemplateRepository.default()
        )
        self.database: Database | None = None
        self._ownership_bypass_depth = 0
        database_path = self.state_root / "workforce.sqlite3"
        if database_path.is_file():
            _preflight_sealed_export(
                self.state_root,
                device_state_root=self.device_state_root,
                device_id=self.device_id,
            )
            database = Database(database_path)
            ownership_table = database.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'project_ownership'"
            ).fetchone()
            preflight_ownership = (
                database.connection.execute(
                    "SELECT * FROM project_ownership WHERE singleton_id = 1"
                ).fetchone()
                if ownership_table is not None
                else None
            )
            sealed_export = (
                preflight_ownership is not None
                and preflight_ownership["state"] == "EXPORTED"
            )
            try:
                previous_schema_version = database.current_schema_version()
                if sealed_export and previous_schema_version != SCHEMA_VERSION:
                    raise WorkforceError(
                        "DEVICE_PLUGIN_VERSION_MISMATCH",
                        "A sealed export must be claimed with the exact plugin schema version used to create it",
                        details={
                            "database_version": previous_schema_version,
                            "required_version": SCHEMA_VERSION,
                        },
                    )
                if not sealed_export:
                    previous_schema_version = database.migrate(utc_now())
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
            except Exception:
                database.close()
                raise
            self.database = database
            try:
                database.write_guard = self._assert_project_writable
                self._bootstrap_project_ownership()
                # The database migration and its JSON marker cannot be committed
                # atomically.  Check the marker on every open so a process that
                # crashed after the SQLite commit but before the marker replace is
                # repaired by the next process.
                if not sealed_export:
                    marker_path = self.state_root / "project.json"
                    try:
                        marker = json.loads(marker_path.read_text(encoding="utf-8"))
                    except (OSError, UnicodeError, json.JSONDecodeError, TypeError) as exc:
                        raise WorkforceError(
                            "PROJECT_MARKER_INVALID",
                            "project.json is unreadable after the database schema upgrade",
                            details={"path": str(marker_path)},
                        ) from exc
                    if not isinstance(marker, dict):
                        raise WorkforceError(
                            "PROJECT_MARKER_INVALID",
                            "project.json must contain an object",
                            details={"path": str(marker_path)},
                        )
                    if marker.get("schema_version") != SCHEMA_VERSION:
                        marker["schema_version"] = SCHEMA_VERSION
                        marker["updated_at"] = utc_now()
                        atomic_write_text(
                            marker_path,
                            json.dumps(marker, ensure_ascii=False, indent=2) + "\n",
                        )
                if sealed_export:
                    try:
                        marker_state = json.loads(
                            (self.state_root / "project.json").read_text(encoding="utf-8")
                        ).get("ownership_state")
                    except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
                        marker_state = None
                    if marker_state != "EXPORTED":
                        sealed_transfer = database.connection.execute(
                            "SELECT exported_at FROM device_transfers WHERE transfer_id = ?",
                            (preflight_ownership["active_transfer_id"],),
                        ).fetchone()
                        if sealed_transfer is None or not sealed_transfer["exported_at"]:
                            raise WorkforceError(
                                "DEVICE_EXPORT_STATE_INVALID",
                                "A sealed export has no deterministic marker timestamp",
                            )
                        self._write_ownership_marker(
                            updated_at=sealed_transfer["exported_at"]
                        )
                managed_paths_version = database.connection.execute(
                    "SELECT value_json FROM project_settings WHERE key = 'managed_paths_version'"
                ).fetchone()
                managed_paths_current = (
                    managed_paths_version is not None
                    and managed_paths_version["value_json"] == json_dumps(7)
                )
                if sealed_export and not managed_paths_current:
                    raise WorkforceError(
                        "DEVICE_EXPORT_STATE_INVALID",
                        "A sealed export is missing its managed-path migration marker",
                    )
                if not sealed_export and (
                    previous_schema_version < 7 or not managed_paths_current
                ):
                    self._migrate_managed_paths()
            except Exception:
                self.database = None
                database.close()
                raise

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
        marker["device_id"] = self.device_id
        marker["updated_at"] = utc_now()
        marker_text = json.dumps(marker, ensure_ascii=False, indent=2) + "\n"

        if self.database is not None:
            with self.database.immediate() as connection:
                atomic_write_text(marker_path, marker_text)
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
                self._ensure_work_request_checkpoint_cutover(
                    connection, now=utc_now()
                )
            self.render_views()
            return {
                "project_id": marker["project_id"],
                "mode": mode,
                "auto_gate": auto_gate,
                "schema_version": SCHEMA_VERSION,
                "device_id": self.device_id,
            }

        atomic_write_text(marker_path, marker_text)
        self.database = Database(self.state_root / "workforce.sqlite3")
        self.database.write_guard = self._assert_project_writable
        self.database.initialize(utc_now())
        with self.database.immediate() as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO project_ownership(
                    singleton_id, project_id, state, device_id, ownership_epoch, updated_at
                ) VALUES (1, ?, 'ACTIVE', ?, 1, ?)
                """,
                (marker["project_id"], self.device_id, utc_now()),
            )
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
            self._ensure_work_request_checkpoint_cutover(connection, now=utc_now())
        self._migrate_managed_paths()
        self.render_views()
        return {
            "project_id": marker["project_id"],
            "mode": mode,
            "auto_gate": auto_gate,
            "schema_version": SCHEMA_VERSION,
            "device_id": self.device_id,
        }

    @staticmethod
    def _work_request_checkpoint_cutover(
        connection: sqlite3.Connection,
    ) -> tuple[bool, str | None]:
        row = connection.execute(
            "SELECT value_json FROM project_settings WHERE key = ?",
            (WORK_REQUEST_CHECKPOINT_CUTOVER_KEY,),
        ).fetchone()
        if row is None:
            return False, None
        try:
            value = json.loads(row["value_json"])
        except (TypeError, json.JSONDecodeError):
            return True, None
        if (
            not isinstance(value, dict)
            or set(value) != {"schema_version", "cutover_at"}
            or value.get("schema_version") != 1
            or not isinstance(value.get("cutover_at"), str)
            or not value["cutover_at"].endswith("Z")
        ):
            return True, None
        return True, value["cutover_at"]

    def _ensure_work_request_checkpoint_cutover(
        self,
        connection: sqlite3.Connection,
        *,
        now: str,
    ) -> str:
        exists, cutover_at = self._work_request_checkpoint_cutover(connection)
        if exists:
            if cutover_at is None:
                raise WorkforceError(
                    "WORK_REQUEST_CHECKPOINT_CUTOVER_INVALID",
                    "The durable WORK_REQUEST checkpoint cutover is invalid",
                )
            return cutover_at
        details = {"schema_version": 1, "cutover_at": now}
        connection.execute(
            "INSERT INTO project_settings(key, value_json, updated_at) VALUES (?, ?, ?)",
            (WORK_REQUEST_CHECKPOINT_CUTOVER_KEY, json_dumps(details), now),
        )
        connection.execute(
            "INSERT INTO audit_events(audit_id, event_type, details_json, created_at) "
            "VALUES (?, 'WORK_REQUEST_CHECKPOINT_CONTRACT_ACTIVATED', ?, ?)",
            (new_id("audit"), json_dumps(details), now),
        )
        return now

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
            atomic_write_text(
                marker_path, json.dumps(marker, ensure_ascii=False, indent=2) + "\n"
            )
            if status == "READY":
                organization = connection.execute(
                    "SELECT organization_id FROM project_organization WHERE singleton_id = 1"
                ).fetchone()
                if organization is not None:
                    self._unlock_next_organization_batch(
                        connection,
                        organization_id=organization["organization_id"],
                        now=now,
                    )
        return {"status": status, "details": details}

    def close(self) -> None:
        if self.database is not None:
            self.database.close()
            self.database = None

    @contextmanager
    def _bypass_project_fence(self):
        self._ownership_bypass_depth += 1
        try:
            yield
        finally:
            self._ownership_bypass_depth -= 1

    def _assert_project_writable(self, connection: sqlite3.Connection) -> None:
        if self._ownership_bypass_depth:
            return
        table = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'project_ownership'"
        ).fetchone()
        if table is None:
            return
        ownership = connection.execute(
            "SELECT * FROM project_ownership WHERE singleton_id = 1"
        ).fetchone()
        if ownership is None:
            return
        if ownership["device_id"] != self.device_id:
            raise WorkforceError(
                "DEVICE_MISMATCH",
                "This project belongs to another device; use device prepare on the source and device claim here",
                details={
                    "owner_device_id": ownership["device_id"],
                    "current_device_id": self.device_id,
                    "state": ownership["state"],
                },
            )
        if ownership["state"] == "EXPORTED":
            raise WorkforceError(
                "PROJECT_MOVED",
                "This source project was sealed for another device and is read-only",
                details={"transfer_id": ownership["active_transfer_id"]},
            )
        if ownership["state"] != "ACTIVE":
            raise WorkforceError(
                "PROJECT_TRANSFER_IN_PROGRESS",
                f"Project writes are frozen while device transfer state is {ownership['state']}",
                retryable=ownership["state"] == "IMPORTING",
                details={
                    "state": ownership["state"],
                    "transfer_id": ownership["active_transfer_id"],
                },
            )

    def _bootstrap_project_ownership(self) -> None:
        database = self._db()
        marker_path = self.state_root / "project.json"
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            project_id = marker["project_id"]
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise WorkforceError(
                "PROJECT_MARKER_INVALID",
                "The initialized project marker is unreadable",
                details={"path": str(marker_path)},
            ) from exc
        if not isinstance(project_id, str) or re.fullmatch(r"project_[0-9a-f]{32}", project_id) is None:
            raise WorkforceError("PROJECT_MARKER_INVALID", "The project ID is invalid")
        existing = database.connection.execute(
            "SELECT project_id FROM project_ownership WHERE singleton_id = 1"
        ).fetchone()
        if existing is not None:
            if existing["project_id"] != project_id:
                raise WorkforceError(
                    "PROJECT_MARKER_INVALID", "The marker and database project IDs differ"
                )
            return
        now = utc_now()
        with database.immediate(bypass_guard=True) as connection:
            connection.execute(
                """
                INSERT OR IGNORE INTO project_ownership(
                    singleton_id, project_id, state, device_id, ownership_epoch, updated_at
                ) VALUES (1, ?, 'ACTIVE', ?, 1, ?)
                """,
                (project_id, self.device_id, now),
            )

    def project_ownership_status(self) -> dict[str, Any]:
        row = self._db().connection.execute(
            "SELECT * FROM project_ownership WHERE singleton_id = 1"
        ).fetchone()
        if row is None:
            raise WorkforceError("OWNERSHIP_NOT_FOUND", "Project ownership is not initialized")
        result = dict(row)
        result["current_device_id"] = self.device_id
        result["device_matches"] = row["device_id"] == self.device_id
        return result

    def _relative_state_path(self, path: Path) -> str:
        try:
            relative = path.resolve(strict=False).relative_to(self.state_root.resolve())
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkforceError(
                "MANAGED_PATH_INVALID", "Managed file path escapes project state"
            ) from exc
        return relative.as_posix()

    def _managed_path(self, raw_path: Any, *, label: str) -> Path:
        if not isinstance(raw_path, str) or not raw_path or "\\" in raw_path or ":" in raw_path:
            raise WorkforceError("MANAGED_PATH_INVALID", f"{label} path is not project-relative")
        relative = PurePosixPath(raw_path)
        if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
            raise WorkforceError("MANAGED_PATH_INVALID", f"{label} path is not canonical")
        resolved = (self.state_root / Path(*relative.parts)).resolve(strict=False)
        try:
            resolved.relative_to(self.state_root.resolve())
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkforceError("MANAGED_PATH_INVALID", f"{label} path escapes project state") from exc
        return resolved

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def _migrate_managed_paths(self) -> None:
        """Canonicalize legacy absolute managed paths without trusting old drive prefixes."""

        database = self._db()
        with database.immediate(bypass_guard=True) as connection:
            for row in connection.execute(
                "SELECT role_id, version, body_json, content_hash, file_path FROM handbook_versions"
            ).fetchall():
                relative = f"handbooks/{row['role_id']}/v{row['version']}.json"
                path = self._managed_path(relative, label="handbook")
                if not path.is_file():
                    raise WorkforceError(
                        "MANAGED_FILE_MISSING", "A versioned handbook file is missing",
                        details={"path": str(path)},
                    )
                try:
                    body = json.loads(path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                    raise WorkforceError("MANAGED_FILE_INVALID", "A handbook file is invalid") from exc
                if content_hash(body) != row["content_hash"] or content_hash(
                    json.loads(row["body_json"])
                ) != row["content_hash"]:
                    raise WorkforceError("MANAGED_FILE_INVALID", "A handbook hash does not match")
                if row["file_path"] != relative:
                    connection.execute(
                        "UPDATE handbook_versions SET file_path = ? WHERE role_id = ? AND version = ?",
                        (relative, row["role_id"], row["version"]),
                    )

            handoff_rows = connection.execute(
                """
                SELECT handoff.rotation_id, handoff.version, handoff.status,
                       handoff.content_hash, handoff.json_path, handoff.markdown_path,
                       rotation.role_id, employee.generation_no
                FROM handoffs AS handoff
                JOIN rotations AS rotation ON rotation.rotation_id = handoff.rotation_id
                JOIN employees AS employee ON employee.employee_id = rotation.from_employee_id
                """
            ).fetchall()
            handoff_paths: dict[str, str] = {}
            for row in handoff_rows:
                json_relative = (
                    f"handoffs/{row['role_id']}/generation-{row['generation_no']}.json"
                )
                markdown_relative = json_relative[:-5] + ".md"
                json_path = self._managed_path(json_relative, label="handoff JSON")
                markdown_path = self._managed_path(markdown_relative, label="handoff Markdown")
                if row["status"] in {"SEALED", "COMMITTED"}:
                    if not json_path.is_file() or not markdown_path.is_file():
                        raise WorkforceError("MANAGED_FILE_MISSING", "A sealed handoff file is missing")
                    if self._file_sha256(json_path) != row["content_hash"]:
                        raise WorkforceError("MANAGED_FILE_INVALID", "A sealed handoff hash does not match")
                if row["json_path"] != json_relative or row["markdown_path"] != markdown_relative:
                    connection.execute(
                        """
                        UPDATE handoffs SET json_path = ?, markdown_path = ?
                        WHERE rotation_id = ? AND version = ?
                        """,
                        (json_relative, markdown_relative, row["rotation_id"], row["version"]),
                    )
                handoff_paths[row["rotation_id"]] = json_relative

            for row in connection.execute("SELECT * FROM archives").fetchall():
                json_relative = f"archives/{row['employee_id']}/conversation.json"
                markdown_relative = f"archives/{row['employee_id']}/conversation.md"
                json_path = self._managed_path(json_relative, label="archive JSON")
                markdown_path = self._managed_path(markdown_relative, label="archive Markdown")
                try:
                    manifest = json.loads(row["manifest_json"] or "{}")
                except (TypeError, json.JSONDecodeError) as exc:
                    raise WorkforceError("MANAGED_FILE_INVALID", "An archive manifest is invalid") from exc
                if row["status"] in {"SEALED", "NATIVE_ARCHIVED"}:
                    if not json_path.is_file() or not markdown_path.is_file():
                        raise WorkforceError("MANAGED_FILE_MISSING", "A sealed archive file is missing")
                    if self._file_sha256(json_path) != row["content_hash"]:
                        raise WorkforceError("MANAGED_FILE_INVALID", "A sealed archive hash does not match")
                    if self._file_sha256(markdown_path) != manifest.get("markdown_sha256"):
                        raise WorkforceError("MANAGED_FILE_INVALID", "An archive Markdown hash does not match")
                manifest["json_path"] = json_relative
                manifest["markdown_path"] = markdown_relative
                normalized_manifest = json_dumps(manifest)
                if (
                    row["json_path"] != json_relative
                    or row["markdown_path"] != markdown_relative
                    or row["manifest_json"] != normalized_manifest
                ):
                    connection.execute(
                        """
                        UPDATE archives SET json_path = ?, markdown_path = ?, manifest_json = ?
                        WHERE archive_id = ?
                        """,
                        (json_relative, markdown_relative, normalized_manifest, row["archive_id"]),
                    )

            for row in connection.execute(
                "SELECT action_id, aggregate_id, payload_json FROM outbox_actions WHERE action_type = 'SPAWN_SUCCESSOR'"
            ).fetchall():
                try:
                    payload = json.loads(row["payload_json"])
                except (TypeError, json.JSONDecodeError) as exc:
                    raise WorkforceError("OUTBOX_INVALID", "A successor outbox payload is invalid") from exc
                expected_path = handoff_paths.get(row["aggregate_id"])
                if expected_path and payload.get("handoff_path") != expected_path:
                    payload["handoff_path"] = expected_path
                    connection.execute(
                        "UPDATE outbox_actions SET payload_json = ? WHERE action_id = ?",
                        (json_dumps(payload), row["action_id"]),
                    )
            connection.execute(
                """
                INSERT INTO project_settings(key, value_json, updated_at)
                VALUES ('managed_paths_version', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,
                                               updated_at = excluded.updated_at
                """,
                (json_dumps(7), utc_now()),
            )

    def _write_ownership_marker_locked(
        self, connection: sqlite3.Connection, *, updated_at: str | None = None
    ) -> None:
        marker_path = self.state_root / "project.json"
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise WorkforceError("PROJECT_MARKER_INVALID", "project.json is unreadable") from exc
        ownership = connection.execute(
            "SELECT * FROM project_ownership WHERE singleton_id = 1"
        ).fetchone()
        gate = connection.execute(
            "SELECT value_json FROM project_settings WHERE key = 'auto_gate'"
        ).fetchone()
        if ownership is None or gate is None:
            raise WorkforceError(
                "OWNERSHIP_NOT_FOUND", "Project ownership marker cannot be updated"
            )
        marker.update(
            {
                "schema_version": SCHEMA_VERSION,
                "device_id": ownership["device_id"],
                "ownership_epoch": ownership["ownership_epoch"],
                "ownership_state": ownership["state"],
                "active_transfer_id": ownership["active_transfer_id"],
                "auto_gate": json.loads(gate["value_json"]),
                "updated_at": updated_at or utc_now(),
            }
        )
        atomic_write_text(
            marker_path, json.dumps(marker, ensure_ascii=False, indent=2) + "\n"
        )

    def _write_ownership_marker(self, *, updated_at: str | None = None) -> None:
        with self._db().immediate(bypass_guard=True) as connection:
            self._write_ownership_marker_locked(connection, updated_at=updated_at)

    def _transfer_managed_files(self) -> list[Path]:
        files: list[Path] = []
        roots = ["handbooks", "handoffs", "archives", "views"]
        for name in ("project.json", "workforce.sqlite3"):
            path = self.state_root / name
            if not path.is_file() or path.is_symlink():
                raise WorkforceError(
                    "MANAGED_FILE_MISSING", f"Required transfer file is missing: {name}"
                )
            files.append(path)
        for root_name in roots:
            root = self.state_root / root_name
            if not root.is_dir() or root.is_symlink():
                raise WorkforceError(
                    "MANAGED_FILE_MISSING", f"Managed transfer directory is missing: {root_name}"
                )
            for path in sorted(root.rglob("*")):
                if path.is_symlink():
                    raise WorkforceError(
                        "MANAGED_PATH_INVALID",
                        "Symlinks are not allowed in portable workforce state",
                        details={"path": str(path)},
                    )
                if path.is_file():
                    self._relative_state_path(path)
                    files.append(path)
        return sorted(files, key=lambda item: self._relative_state_path(item))

    def _verify_device_transfer_seals(self, transfer_id: str) -> None:
        rows = self._db().connection.execute(
            """
            SELECT rotation.rotation_id, rotation.from_employee_id,
                   archive.status AS archive_status
            FROM rotations AS rotation
            LEFT JOIN archives AS archive
              ON archive.employee_id = rotation.from_employee_id
            WHERE rotation.transfer_id = ? AND rotation.cause = 'DEVICE_MOVE'
            ORDER BY rotation.role_id
            """,
            (transfer_id,),
        ).fetchall()
        if not rows:
            raise WorkforceError("DEVICE_TRANSFER_INVALID", "Device transfer has no roles")
        for row in rows:
            handoff = self.verify_handoff(row["rotation_id"])
            if not handoff["valid"]:
                raise WorkforceError(
                    "HANDOFF_INVALID",
                    "A transferred handoff is invalid",
                    details=handoff,
                )
            if row["archive_status"] != "NATIVE_ARCHIVED":
                raise WorkforceError(
                    "ARCHIVE_INVALID",
                    "A source task archive is not durably sealed",
                    details={
                        "employee_id": row["from_employee_id"],
                        "status": row["archive_status"],
                    },
                )
            archive = self.verify_archive(row["from_employee_id"])
            if not archive["valid"]:
                raise WorkforceError(
                    "ARCHIVE_INVALID",
                    "A source archive is invalid",
                    details=archive,
                )

    def _build_transfer_manifest(
        self, *, transfer_id: str, source_ownership_epoch: int
    ) -> tuple[dict[str, Any], str, Path]:
        self._verify_device_transfer_seals(transfer_id)
        ownership = self.project_ownership_status()
        manifest = {
            "schema_version": 1,
            "database_schema_version": SCHEMA_VERSION,
            "project_id": ownership["project_id"],
            "transfer_id": transfer_id,
            "source_device_id": self.device_id,
            "source_ownership_epoch": source_ownership_epoch,
            "files": [
                {
                    "path": self._relative_state_path(path),
                    "size": path.stat().st_size,
                    "sha256": self._file_sha256(path),
                }
                for path in self._transfer_managed_files()
            ],
        }
        manifest_path = self._managed_path(
            f"transfers/{transfer_id}/manifest.json", label="device transfer manifest"
        )
        manifest_text = (
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        )
        manifest_hash = content_hash(manifest_text)
        atomic_write_text(manifest_path, manifest_text)
        return manifest, manifest_hash, manifest_path

    def _verify_transfer_manifest(
        self, *, transfer: sqlite3.Row, manifest_hash: str
    ) -> dict[str, Any]:
        if re.fullmatch(r"[0-9a-f]{64}", manifest_hash) is None:
            raise WorkforceError("MANIFEST_HASH_MISMATCH", "Manifest hash is invalid")
        manifest_path = self._managed_path(
            f"transfers/{transfer['transfer_id']}/manifest.json",
            label="device transfer manifest",
        )
        try:
            manifest_text = manifest_path.read_text(encoding="utf-8")
            manifest = json.loads(manifest_text)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise WorkforceError("MANIFEST_INVALID", "Transfer manifest is unreadable") from exc
        if content_hash(manifest_text) != manifest_hash:
            raise WorkforceError("MANIFEST_HASH_MISMATCH", "Transfer manifest hash does not match")
        ownership = self.project_ownership_status()
        expected_header = {
            "schema_version": 1,
            "database_schema_version": SCHEMA_VERSION,
            "project_id": ownership["project_id"],
            "transfer_id": transfer["transfer_id"],
            "source_device_id": transfer["source_device_id"],
            "source_ownership_epoch": transfer["source_ownership_epoch"],
        }
        if any(manifest.get(key) != value for key, value in expected_header.items()):
            raise WorkforceError("MANIFEST_INVALID", "Transfer manifest identity does not match")
        declared = manifest.get("files")
        if not isinstance(declared, list) or any(not isinstance(item, dict) for item in declared):
            raise WorkforceError("MANIFEST_INVALID", "Transfer manifest file list is invalid")
        actual_paths = {
            self._relative_state_path(path): path for path in self._transfer_managed_files()
        }
        declared_paths = [item.get("path") for item in declared]
        if len(set(declared_paths)) != len(declared_paths) or set(declared_paths) != set(
            actual_paths
        ):
            raise WorkforceError("MANIFEST_FILE_MISMATCH", "Managed transfer file set changed")
        for item in declared:
            path = actual_paths[item["path"]]
            if (
                type(item.get("size")) is not int
                or item["size"] != path.stat().st_size
                or not isinstance(item.get("sha256"), str)
                or item["sha256"] != self._file_sha256(path)
            ):
                raise WorkforceError(
                    "MANIFEST_FILE_MISMATCH",
                    "A managed transfer file changed",
                    details={"path": item.get("path")},
                )
        self._verify_device_transfer_seals(transfer["transfer_id"])
        return manifest

    def _device_capability_path(self, transfer_id: str) -> Path:
        if re.fullmatch(r"xfer_[0-9a-f]{32}", transfer_id) is None:
            raise WorkforceError("DEVICE_TRANSFER_INVALID", "Device transfer ID is invalid")
        ownership = self._db().connection.execute(
            "SELECT project_id FROM project_ownership WHERE singleton_id = 1"
        ).fetchone()
        if ownership is None:
            raise WorkforceError("OWNERSHIP_NOT_FOUND", "Project ownership is not initialized")
        device_key = hashlib.sha256(self.device_id.encode("utf-8")).hexdigest()
        return _validate_device_capability_path(
            self.project_root,
            self.device_state_root,
            self.device_state_root
            / "source-capabilities"
            / device_key
            / ownership["project_id"]
            / f"{transfer_id}.json",
        )

    def _write_device_capability(
        self,
        *,
        transfer_id: str,
        transfer_token: str,
        manifest_hash: str | None = None,
    ) -> None:
        capability_path = self._device_capability_path(transfer_id)
        capability_path.parent.mkdir(parents=True, exist_ok=True)
        capability_path = self._device_capability_path(transfer_id)
        body = {"transfer_id": transfer_id, "transfer_token": transfer_token}
        if manifest_hash is not None:
            body["manifest_hash"] = manifest_hash
        atomic_write_text(
            capability_path,
            json.dumps(
                body,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
        )
        try:
            capability_path.chmod(0o600)
        except OSError:
            pass

    def _read_device_capability(self, transfer: sqlite3.Row) -> dict[str, str]:
        try:
            body = json.loads(
                self._device_capability_path(transfer["transfer_id"]).read_text(
                    encoding="utf-8"
                )
            )
            token = body["transfer_token"]
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise WorkforceError(
                "DEVICE_CAPABILITY_MISSING",
                "The source transfer capability is unavailable",
            ) from exc
        if not isinstance(token, str) or content_hash(token) != transfer["claim_token_hash"]:
            raise WorkforceError("DEVICE_CAPABILITY_INVALID", "Transfer capability is invalid")
        manifest_hash = body.get("manifest_hash")
        if manifest_hash is not None and (
            not isinstance(manifest_hash, str)
            or re.fullmatch(r"[0-9a-f]{64}", manifest_hash) is None
        ):
            raise WorkforceError("DEVICE_CAPABILITY_INVALID", "Transfer manifest capability is invalid")
        result = {"transfer_token": token}
        if manifest_hash is not None:
            result["manifest_hash"] = manifest_hash
        return result

    @staticmethod
    def _contains_absolute_path(value: str) -> bool:
        return bool(
            re.search(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]", value)
            or re.search(r"(^|\s)\\\\[^\\\s]+\\", value)
            or re.search(r"(^|[\s\"'(])/(?!/)", value)
        )

    def _task_portability_warnings(self) -> list[dict[str, str]]:
        warnings: list[dict[str, str]] = []

        def inspect(task_id: str, field: str, value: Any) -> None:
            if len(warnings) >= 100:
                return
            if isinstance(value, str):
                if self._contains_absolute_path(value):
                    warnings.append(
                        {
                            "task_id": task_id,
                            "field": field,
                            "value_preview": value[:240],
                            "message": "Absolute paths are not rewritten; migrate the referenced artifact or replace it with a project-relative path.",
                        }
                    )
                return
            if isinstance(value, list):
                for item in value:
                    inspect(task_id, field, item)
                return
            if isinstance(value, dict):
                for item in value.values():
                    inspect(task_id, field, item)

        rows = self._db().connection.execute(
            """
            SELECT task_id, checkpoint, artifacts_json, verification_json
            FROM tasks WHERE status NOT IN ('DONE', 'CANCELLED')
            ORDER BY task_id
            """
        ).fetchall()
        for row in rows:
            inspect(row["task_id"], "checkpoint", row["checkpoint"] or "")
            for field in ("artifacts_json", "verification_json"):
                try:
                    value = json.loads(row[field] or "null")
                except (TypeError, json.JSONDecodeError):
                    continue
                inspect(row["task_id"], field, value)
        return warnings

    def _resume_exported_device_prepare(self, transfer: sqlite3.Row) -> dict[str, Any]:
        """Return the one sealed export without mutating any project-managed file."""

        capability = self._read_device_capability(transfer)
        transfer_id = transfer["transfer_id"]
        manifest_path = self._managed_path(
            f"transfers/{transfer_id}/manifest.json", label="device transfer manifest"
        )
        stored_hash = capability.get("manifest_hash")
        if manifest_path.is_file():
            try:
                manifest_text = manifest_path.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as exc:
                raise WorkforceError("MANIFEST_INVALID", "Transfer manifest is unreadable") from exc
            manifest_hash = content_hash(manifest_text)
            if stored_hash is not None and stored_hash != manifest_hash:
                raise WorkforceError(
                    "MANIFEST_HASH_MISMATCH", "The sealed source manifest changed"
                )
            self._verify_transfer_manifest(transfer=transfer, manifest_hash=manifest_hash)
            if stored_hash is None:
                self._write_device_capability(
                    transfer_id=transfer_id,
                    transfer_token=capability["transfer_token"],
                    manifest_hash=manifest_hash,
                )
        elif stored_hash is not None:
            raise WorkforceError(
                "MANIFEST_INVALID", "The sealed source manifest is missing"
            )
        else:
            # The export transaction committed but the command crashed before it
            # produced copy_ready. Finish that first seal exactly once.
            self._write_ownership_marker(updated_at=transfer["exported_at"])
            checkpoint = self._db().connection.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)"
            ).fetchone()
            if checkpoint is None or checkpoint[0] != 0:
                raise WorkforceError(
                    "DEVICE_EXPORT_BUSY",
                    "SQLite WAL could not be sealed; close other project processes and rerun device prepare",
                    retryable=True,
                    details={"checkpoint": list(checkpoint) if checkpoint else None},
                )
            _, manifest_hash, manifest_path = self._build_transfer_manifest(
                transfer_id=transfer_id,
                source_ownership_epoch=transfer["source_ownership_epoch"],
            )
            self._write_device_capability(
                transfer_id=transfer_id,
                transfer_token=capability["transfer_token"],
                manifest_hash=manifest_hash,
            )

        rotations = self._db().connection.execute(
            """
            SELECT role_id, rotation_id FROM rotations
            WHERE transfer_id = ? AND cause = 'DEVICE_MOVE'
            ORDER BY role_id
            """,
            (transfer_id,),
        ).fetchall()
        if not rotations:
            raise WorkforceError("DEVICE_TRANSFER_INVALID", "Device transfer has no roles")
        return {
            "transfer_id": transfer_id,
            "transfer_token": capability["transfer_token"],
            "manifest_hash": manifest_hash,
            "manifest_path": self._relative_state_path(manifest_path),
            "copy_ready": True,
            "roles": [dict(row) for row in rotations],
            "portability_warnings": self._task_portability_warnings(),
        }

    def _finish_device_prepare(
        self, *, transfer: sqlite3.Row, transfer_token: str, platform: Any
    ) -> dict[str, Any]:
        database = self._db()
        transfer_id = transfer["transfer_id"]
        rotations = [
            dict(row)
            for row in database.connection.execute(
                """
                SELECT rotation.role_id, rotation.rotation_id, rotation.status,
                       rotation.from_employee_id, session.session_id
                FROM rotations AS rotation
                JOIN employee_sessions AS session
                  ON session.employee_id = rotation.from_employee_id
                WHERE rotation.transfer_id = ? AND rotation.cause = 'DEVICE_MOVE'
                ORDER BY rotation.role_id
                """,
                (transfer_id,),
            ).fetchall()
        ]
        if not rotations:
            raise WorkforceError("DEVICE_TRANSFER_INVALID", "Device transfer has no roles")
        with self._bypass_project_fence():
            for rotation in rotations:
                current = self.rotation_bundle(rotation["rotation_id"])
                if current["status"] == "PREPARING":
                    self.prepare_handoff(
                        session_id=rotation["session_id"],
                        rotation_id=rotation["rotation_id"],
                        notes={
                            "decisions": ["Move this permanent role to a new device"],
                            "assumptions": ["The source is sealed before the project is copied"],
                            "risks": [
                                "This is offline transfer, not concurrent multi-device sync"
                            ],
                        },
                    )
                elif current["status"] not in {"HANDOFF_READY", "SUCCESSOR_STARTED"}:
                    raise WorkforceError(
                        "DEVICE_TRANSFER_INVALID",
                        f"Transferred role is in unexpected state {current['status']}",
                    )
                self._archive_device_source_employee(
                    transfer_id=transfer_id,
                    rotation_id=rotation["rotation_id"],
                    employee_id=rotation["from_employee_id"],
                    session_id=rotation["session_id"],
                    platform=platform,
                )
            now = utc_now()
            with database.immediate(bypass_guard=True) as connection:
                current_transfer = connection.execute(
                    "SELECT * FROM device_transfers WHERE transfer_id = ?",
                    (transfer_id,),
                ).fetchone()
                if current_transfer is None:
                    raise WorkforceError(
                        "DEVICE_TRANSFER_NOT_FOUND", f"Unknown transfer: {transfer_id}"
                    )
                if current_transfer["status"] == "EXPORTED":
                    raise WorkforceError(
                        "DEVICE_EXPORT_FINALIZED",
                        "Another device prepare call finalized this export; rerun to read the sealed receipt",
                        retryable=True,
                    )
                if current_transfer["status"] != "PREPARING":
                    raise WorkforceError(
                        "DEVICE_TRANSFER_INVALID",
                        f"Device transfer is in unexpected state {current_transfer['status']}",
                    )
                for rotation in rotations:
                    action = connection.execute(
                        """
                        SELECT action_id, payload_json, status FROM outbox_actions
                        WHERE action_type = 'SPAWN_SUCCESSOR' AND aggregate_id = ?
                        """,
                        (rotation["rotation_id"],),
                    ).fetchone()
                    if action is None:
                        raise WorkforceError("OUTBOX_MISSING", "Device successor job is missing")
                    payload = json.loads(action["payload_json"])
                    payload["device_transfer_id"] = transfer_id
                    connection.execute(
                        """
                        UPDATE outbox_actions SET payload_json = ?, available_at = ?, updated_at = ?
                        WHERE action_id = ? AND status = 'PENDING'
                        """,
                        (json_dumps(payload), CONTINUATION_HOLD_AT, now, action["action_id"]),
                    )
                connection.execute(
                    """
                    UPDATE message_deliveries
                    SET status = 'QUEUED', leased_employee_id = NULL, attempt_token = NULL,
                        lease_until = NULL, delivered_at = NULL, updated_at = ?
                    WHERE status = 'DELIVERED'
                    """,
                    (now,),
                )
                connection.execute(
                    "UPDATE messages SET status = 'QUEUED', updated_at = ? WHERE status = 'DELIVERED'",
                    (now,),
                )
                connection.execute("DELETE FROM coordinator_leases")
                connection.execute(
                    """
                    UPDATE device_transfers SET status = 'EXPORTED', exported_at = COALESCE(exported_at, ?),
                                                updated_at = ?
                    WHERE transfer_id = ? AND status = 'PREPARING'
                    """,
                    (now, now, transfer_id),
                )
                connection.execute(
                    """
                    UPDATE project_ownership SET state = 'EXPORTED', updated_at = ?
                    WHERE singleton_id = 1 AND state = 'MOVING'
                      AND active_transfer_id = ? AND device_id = ?
                    """,
                    (now, transfer_id, self.device_id),
                )
                connection.execute(
                    """
                    INSERT INTO project_settings(key, value_json, updated_at)
                    VALUES ('auto_gate', ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,
                                                   updated_at = excluded.updated_at
                    """,
                    (json_dumps("UNVERIFIED"), now),
                )

        sealed_transfer = database.connection.execute(
            "SELECT * FROM device_transfers WHERE transfer_id = ?", (transfer_id,)
        ).fetchone()
        self._write_ownership_marker(updated_at=sealed_transfer["exported_at"])
        checkpoint = database.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        if checkpoint is None or checkpoint[0] != 0:
            raise WorkforceError(
                "DEVICE_EXPORT_BUSY",
                "SQLite WAL could not be sealed; close other project processes and rerun device prepare",
                retryable=True,
                details={"checkpoint": list(checkpoint) if checkpoint else None},
            )
        _, manifest_hash, manifest_path = self._build_transfer_manifest(
            transfer_id=transfer_id,
            source_ownership_epoch=transfer["source_ownership_epoch"],
        )
        self._write_device_capability(
            transfer_id=transfer_id,
            transfer_token=transfer_token,
            manifest_hash=manifest_hash,
        )
        return {
            "transfer_id": transfer_id,
            "transfer_token": transfer_token,
            "manifest_hash": manifest_hash,
            "manifest_path": self._relative_state_path(manifest_path),
            "copy_ready": True,
            "roles": [
                {"role_id": row["role_id"], "rotation_id": row["rotation_id"]}
                for row in rotations
            ],
            "portability_warnings": self._task_portability_warnings(),
        }

    def _archive_device_source_employee(
        self,
        *,
        transfer_id: str,
        rotation_id: str,
        employee_id: str,
        session_id: str,
        platform: Any,
    ) -> None:
        database = self._db()
        archive = database.connection.execute(
            "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
        ).fetchone()
        if archive is None or archive["status"] not in {"SEALED", "NATIVE_ARCHIVED"}:
            try:
                thread = platform.read_thread(thread_id=session_id, include_turns=True)
            except Exception as exc:
                raise WorkforceError(
                    "DEVICE_SOURCE_ARCHIVE_READ_FAILED",
                    "Could not read a source task before device export",
                    retryable=True,
                    details={
                        "rotation_id": rotation_id,
                        "employee_id": employee_id,
                        "thread_id": session_id,
                        "cause": str(exc),
                    },
                ) from exc
            self.seal_employee_archive(
                employee_id=employee_id,
                native_thread_id=session_id,
                thread=thread,
            )
            archive = database.connection.execute(
                "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
            ).fetchone()
        if archive is not None and archive["status"] == "NATIVE_ARCHIVED":
            verification = self.verify_archive(employee_id)
            if not verification["valid"]:
                raise WorkforceError(
                    "ARCHIVE_INVALID",
                    "A source archive is invalid and the project cannot be exported",
                    details=verification,
                )
            return
        try:
            platform.archive_thread(thread_id=session_id)
        except Exception as exc:
            checker = getattr(platform, "is_thread_archived", None)
            try:
                archive_committed = bool(
                    callable(checker) and checker(thread_id=session_id)
                )
            except Exception:
                archive_committed = False
            if not archive_committed:
                raise WorkforceError(
                    "DEVICE_SOURCE_NATIVE_ARCHIVE_FAILED",
                    "Could not archive a source task before device export",
                    retryable=True,
                    details={
                        "rotation_id": rotation_id,
                        "employee_id": employee_id,
                        "thread_id": session_id,
                        "cause": str(exc),
                    },
                ) from exc
        now = utc_now()
        with database.immediate(bypass_guard=True) as connection:
            transfer = connection.execute(
                "SELECT * FROM device_transfers WHERE transfer_id = ?", (transfer_id,)
            ).fetchone()
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?", (rotation_id,)
            ).fetchone()
            archive = connection.execute(
                "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
            ).fetchone()
            if not (
                transfer is not None
                and transfer["source_device_id"] == self.device_id
                and transfer["status"] == "PREPARING"
                and rotation is not None
                and rotation["transfer_id"] == transfer_id
                and rotation["cause"] == "DEVICE_MOVE"
                and rotation["from_employee_id"] == employee_id
                and rotation["status"] in {"HANDOFF_READY", "SUCCESSOR_STARTED"}
                and archive is not None
                and archive["native_thread_id"] == session_id
                and archive["status"] == "SEALED"
            ):
                raise WorkforceError(
                    "DEVICE_SOURCE_ARCHIVE_STALE",
                    "Source archive state changed before device export",
                )
            connection.execute(
                "UPDATE archives SET status = 'NATIVE_ARCHIVED', updated_at = ? WHERE archive_id = ? AND status = 'SEALED'",
                (now, archive["archive_id"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError(
                    "DEVICE_SOURCE_ARCHIVE_STALE",
                    "Source archive state changed before device export",
                )
        verification = self.verify_archive(employee_id)
        if not verification["valid"]:
            raise WorkforceError(
                "ARCHIVE_INVALID",
                "A source archive is invalid and the project cannot be exported",
                details=verification,
            )

    def device_prepare(self, *, session_id: str, platform: Any | None = None) -> dict[str, Any]:
        """Fence this source project and seal one device-move handoff per active role."""

        database = self._db()
        ownership_status = self.project_ownership_status()
        if (
            ownership_status["device_matches"]
            and ownership_status["state"] in {"MOVING", "EXPORTED"}
            and ownership_status["active_transfer_id"]
        ):
            transfer = database.connection.execute(
                "SELECT * FROM device_transfers WHERE transfer_id = ?",
                (ownership_status["active_transfer_id"],),
            ).fetchone()
            requester = database.connection.execute(
                "SELECT employee_id FROM employee_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if transfer is None or requester is not None:
                raise WorkforceError(
                    "UNAUTHORIZED_DEVICE_TRANSFER",
                    "Resume device export from an unbound migration controller task",
                )
            if ownership_status["state"] == "EXPORTED":
                return self._resume_exported_device_prepare(transfer)
            if platform is None or not all(
                callable(getattr(platform, method, None))
                for method in ("read_thread", "archive_thread")
            ):
                raise WorkforceError(
                    "DEVICE_ARCHIVE_PLATFORM_REQUIRED",
                    "Device export requires source task read/archive access",
                    retryable=True,
                )
            capability = self._read_device_capability(transfer)
            return self._finish_device_prepare(
                transfer=transfer,
                transfer_token=capability["transfer_token"],
                platform=platform,
            )
        if platform is None or not all(
            callable(getattr(platform, method, None))
            for method in ("read_thread", "archive_thread")
        ):
            raise WorkforceError(
                "DEVICE_ARCHIVE_PLATFORM_REQUIRED",
                "Device export requires source task read/archive access",
                retryable=True,
            )
        if database.connection.execute(
            "SELECT 1 FROM employee_sessions WHERE session_id = ?", (session_id,)
        ).fetchone() is not None:
            raise WorkforceError(
                "DEVICE_PREPARE_REQUIRES_CONTROLLER",
                "Run device prepare from a fresh task that is not registered as a workforce employee",
            )
        if database.connection.execute("SELECT COUNT(*) FROM roles").fetchone()[0] == 0:
            raise WorkforceError(
                "DEVICE_ROLES_NOT_READY",
                "Register at least one permanent role before moving devices",
            )
        now = utc_now()
        transfer_id = new_id("xfer")
        transfer_token = new_id("transfer")
        self._write_device_capability(
            transfer_id=transfer_id, transfer_token=transfer_token
        )
        rotations: list[dict[str, str]] = []
        with database.immediate() as connection:
            bound_controller = connection.execute(
                "SELECT employee_id FROM employee_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if bound_controller is not None:
                raise WorkforceError(
                    "DEVICE_PREPARE_REQUIRES_CONTROLLER",
                    "Run device prepare from a fresh task that is not registered as a workforce employee",
                )
            ownership = connection.execute(
                "SELECT * FROM project_ownership WHERE singleton_id = 1"
            ).fetchone()
            if ownership["active_transfer_id"] is not None:
                raise WorkforceError(
                    "DEVICE_TRANSFER_EXISTS",
                    "A device transfer is already active",
                    details={"transfer_id": ownership["active_transfer_id"]},
                )
            active_subagents = connection.execute(
                "SELECT COUNT(*) FROM subagent_runs WHERE status IN ('AUTHORIZED', 'ACTIVE')"
            ).fetchone()[0]
            if active_subagents:
                raise WorkforceError(
                    "ACTIVE_SUBAGENTS",
                    "Finish all temporary subagents before moving devices",
                    retryable=True,
                    details={"count": active_subagents},
                )
            unfinished_rotations = connection.execute(
                "SELECT rotation_id, status FROM rotations WHERE status NOT IN ('ARCHIVED', 'FAILED')"
            ).fetchall()
            if unfinished_rotations:
                raise WorkforceError(
                    "ROTATION_IN_PROGRESS",
                    "Finish and archive existing rotations before moving devices",
                    retryable=True,
                    details={"rotations": [dict(row) for row in unfinished_rotations]},
                )
            leased = connection.execute(
                "SELECT COUNT(*) FROM outbox_actions WHERE status = 'LEASED'"
            ).fetchone()[0]
            machine_actions = connection.execute(
                """
                SELECT action_id, action_type FROM outbox_actions
                WHERE status IN ('PENDING', 'LEASED') AND action_type != 'WAKE_MESSAGE'
                """
            ).fetchall()
            active_workers = connection.execute(
                "SELECT COUNT(*) FROM coordinator_leases WHERE expires_at > ?",
                (now,),
            ).fetchone()[0]
            if leased or machine_actions or active_workers:
                raise WorkforceError(
                    "DEVICE_TRANSFER_BUSY",
                    "Reconcile machine-bound work before moving devices",
                    retryable=True,
                    details={
                        "leased_actions": leased,
                        "machine_actions": [dict(row) for row in machine_actions],
                        "active_workers": active_workers,
                    },
                )
            missing = connection.execute(
                """
                SELECT task_id, owner_role_id, version FROM tasks
                WHERE status NOT IN ('DONE', 'CANCELLED')
                  AND (checkpoint IS NULL OR TRIM(checkpoint) = '')
                ORDER BY owner_role_id, task_id
                """
            ).fetchall()
            if missing:
                raise WorkforceError(
                    "DEVICE_CHECKPOINTS_REQUIRED",
                    "Every unfinished task needs a durable checkpoint before device export",
                    retryable=True,
                    details={"tasks": [dict(row) for row in missing]},
                )
            role_rows = connection.execute(
                """
                SELECT role.*, employee.generation_no, employee.routing_epoch AS employee_epoch,
                       employee.status AS employee_status, employee.kind,
                       session.session_id, session.status AS session_status
                FROM roles AS role
                JOIN employees AS employee ON employee.employee_id = role.active_employee_id
                JOIN employee_sessions AS session ON session.employee_id = employee.employee_id
                WHERE session.status = 'ACTIVE'
                ORDER BY role.role_id
                """
            ).fetchall()
            total_roles = connection.execute("SELECT COUNT(*) FROM roles").fetchone()[0]
            if len(role_rows) != total_roles or any(
                not (
                    row["status"] == "ACTIVE"
                    and row["employee_status"] == "ACTIVE"
                    and row["kind"] == "ROOT"
                    and row["employee_epoch"] == row["routing_epoch"]
                )
                for row in role_rows
            ):
                raise WorkforceError(
                    "DEVICE_ROLES_NOT_READY",
                    "Every permanent role must have one active root session before export",
                    retryable=True,
                )
            connection.execute(
                """
                INSERT INTO device_transfers(
                    transfer_id, source_device_id, source_ownership_epoch, status,
                    claim_token_hash, requested_by_employee_id, created_at, updated_at
                ) VALUES (?, ?, ?, 'PREPARING', ?, ?, ?, ?)
                """,
                (
                    transfer_id,
                    self.device_id,
                    ownership["ownership_epoch"],
                    content_hash(transfer_token),
                    None,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE project_ownership
                SET state = 'MOVING', active_transfer_id = ?, updated_at = ?
                WHERE singleton_id = 1 AND state = 'ACTIVE' AND device_id = ?
                  AND ownership_epoch = ? AND active_transfer_id IS NULL
                """,
                (transfer_id, now, self.device_id, ownership["ownership_epoch"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("DEVICE_TRANSFER_CONFLICT", "Project ownership changed")

            for role in role_rows:
                rotation_id = new_id("rot")
                claim_token = new_id("claim")
                connection.execute(
                    """
                    UPDATE roles SET status = 'ROTATING', updated_at = ?
                    WHERE role_id = ? AND status = 'ACTIVE' AND active_employee_id = ?
                      AND routing_epoch = ?
                    """,
                    (
                        now,
                        role["role_id"],
                        role["active_employee_id"],
                        role["routing_epoch"],
                    ),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("DEVICE_TRANSFER_CONFLICT", "A role changed during export")
                connection.execute(
                    """
                    UPDATE employees SET status = 'DRAINING', updated_at = ?
                    WHERE employee_id = ? AND status = 'ACTIVE' AND routing_epoch = ?
                    """,
                    (now, role["active_employee_id"], role["routing_epoch"]),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("DEVICE_TRANSFER_CONFLICT", "An employee changed during export")
                connection.execute(
                    """
                    INSERT INTO rotations(
                        rotation_id, role_id, from_employee_id, successor_generation_no,
                        status, claim_token_hash, expected_routing_epoch, cause, transfer_id,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, 'PREPARING', ?, ?, 'DEVICE_MOVE', ?, ?, ?)
                    """,
                    (
                        rotation_id,
                        role["role_id"],
                        role["active_employee_id"],
                        role["generation_no"] + 1,
                        content_hash(claim_token),
                        role["routing_epoch"],
                        transfer_id,
                        now,
                        now,
                    ),
                )
                task_rows = connection.execute(
                    """
                    SELECT * FROM tasks WHERE owner_role_id = ? AND current_employee_id = ?
                      AND status NOT IN ('DONE', 'CANCELLED') ORDER BY task_id
                    """,
                    (role["role_id"], role["active_employee_id"]),
                ).fetchall()
                for task in task_rows:
                    connection.execute(
                        """
                        INSERT INTO rotation_task_baselines(
                            rotation_id, task_id, task_version, created_at
                        ) VALUES (?, ?, ?, ?)
                        """,
                        (rotation_id, task["task_id"], task["version"], now),
                    )
                    next_version = task["version"] + 1
                    connection.execute(
                        "UPDATE tasks SET version = ?, updated_at = ? WHERE task_id = ? AND version = ?",
                        (next_version, now, task["task_id"], task["version"]),
                    )
                    connection.execute(
                        """
                        INSERT INTO task_events(
                            event_id, task_id, version, command_id, actor_employee_id,
                            event_type, payload_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, 'DEVICE_TRANSFER_CHECKPOINT', ?, ?)
                        """,
                        (
                            new_id("event"),
                            task["task_id"],
                            next_version,
                            f"device:{transfer_id}:{task['task_id']}",
                            role["active_employee_id"],
                            json_dumps({"transfer_id": transfer_id}),
                            now,
                        ),
                    )
                if task_rows:
                    connection.execute(
                        "UPDATE roles SET work_revision = work_revision + ?, updated_at = ? WHERE role_id = ?",
                        (len(task_rows), now, role["role_id"]),
                    )
                continuation_payload = {
                    "rotation_id": rotation_id,
                    "role_id": role["role_id"],
                    "from_employee_id": role["active_employee_id"],
                    "claim_token": claim_token,
                    "device_transfer_id": transfer_id,
                    "continuation_authorized_at": now,
                    "continuation_source": "device_prepare",
                    "continuation_released_at": now,
                }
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
                        json_dumps(continuation_payload),
                        now,
                        now,
                        now,
                    ),
                )
                rotations.append(
                    {
                        "role_id": role["role_id"],
                        "rotation_id": rotation_id,
                        "session_id": role["session_id"],
                    }
                )

        transfer = database.connection.execute(
            "SELECT * FROM device_transfers WHERE transfer_id = ?", (transfer_id,)
        ).fetchone()
        return self._finish_device_prepare(
            transfer=transfer, transfer_token=transfer_token, platform=platform
        )

    def _finish_device_import(self, transfer_id: str) -> str:
        database = self._db()
        now = utc_now()
        with database.immediate(bypass_guard=True) as connection:
            remaining = connection.execute(
                """
                SELECT COUNT(*) FROM rotations
                WHERE transfer_id = ? AND status != 'ARCHIVED'
                """,
                (transfer_id,),
            ).fetchone()[0]
            ownership = connection.execute(
                "SELECT * FROM project_ownership WHERE singleton_id = 1"
            ).fetchone()
            if remaining == 0 and ownership["state"] == "IMPORTING":
                connection.execute(
                    """
                    UPDATE project_ownership
                    SET state = 'ACTIVE', active_transfer_id = NULL, updated_at = ?
                    WHERE singleton_id = 1 AND state = 'IMPORTING' AND device_id = ?
                      AND active_transfer_id = ?
                    """,
                    (now, self.device_id, transfer_id),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("DEVICE_TRANSFER_CONFLICT", "Import ownership changed")
                connection.execute(
                    """
                    UPDATE device_transfers
                    SET status = 'COMMITTED', committed_at = COALESCE(committed_at, ?), updated_at = ?
                    WHERE transfer_id = ? AND status = 'IMPORTING' AND target_device_id = ?
                    """,
                    (now, now, transfer_id, self.device_id),
                )
                return "ACTIVE"
            return ownership["state"]

    def device_claim(
        self,
        *,
        session_id: str,
        transfer_id: str,
        transfer_token: str,
        manifest_hash: str,
        role: str,
    ) -> dict[str, Any]:
        """Claim or idempotently resume one transferred role on the target device."""

        database = self._db()
        connection = database.connection
        transfer = connection.execute(
            "SELECT * FROM device_transfers WHERE transfer_id = ?", (transfer_id,)
        ).fetchone()
        if transfer is None:
            raise WorkforceError("DEVICE_TRANSFER_NOT_FOUND", f"Unknown transfer: {transfer_id}")
        if content_hash(transfer_token) != transfer["claim_token_hash"]:
            raise WorkforceError("INVALID_TRANSFER_TOKEN", "Device transfer token is invalid")
        role_row = self._role_by_address(connection, role)
        rotation = connection.execute(
            """
            SELECT * FROM rotations
            WHERE transfer_id = ? AND role_id = ? AND cause = 'DEVICE_MOVE'
            """,
            (transfer_id, role_row["role_id"]),
        ).fetchone()
        if rotation is None:
            raise WorkforceError("ROTATION_NOT_FOUND", "Transferred role handoff is missing")
        existing_session = connection.execute(
            """
            SELECT e.*, s.status AS session_status, s.session_capability_hash
            FROM employee_sessions AS s JOIN employees AS e ON e.employee_id = s.employee_id
            WHERE s.session_id = ?
            """,
            (session_id,),
        ).fetchone()
        if existing_session is not None and not (
            existing_session["employee_id"] == rotation["successor_employee_id"]
            and existing_session["role_id"] == rotation["role_id"]
            and existing_session["generation_no"] == rotation["successor_generation_no"]
            and existing_session["kind"] == "ROOT"
            and existing_session["routing_epoch"] == rotation["expected_routing_epoch"] + 1
        ):
            raise WorkforceError(
                "DEVICE_CLAIM_REQUIRES_FRESH_SESSION",
                "Each transferred role must start from a fresh root task",
            )

        ownership = connection.execute(
            "SELECT * FROM project_ownership WHERE singleton_id = 1"
        ).fetchone()
        if ownership["state"] == "EXPORTED":
            if ownership["device_id"] == self.device_id:
                raise WorkforceError(
                    "SAME_DEVICE_TRANSFER", "Claim the copied project from a different device"
                )
            self._verify_transfer_manifest(transfer=transfer, manifest_hash=manifest_hash)
            now = utc_now()
            with database.immediate(bypass_guard=True) as tx:
                tx.execute(
                    """
                    UPDATE project_ownership
                    SET state = 'IMPORTING', device_id = ?, ownership_epoch = ownership_epoch + 1,
                        updated_at = ?
                    WHERE singleton_id = 1 AND state = 'EXPORTED' AND device_id = ?
                      AND active_transfer_id = ? AND ownership_epoch = ?
                    """,
                    (
                        self.device_id,
                        now,
                        ownership["device_id"],
                        transfer_id,
                        ownership["ownership_epoch"],
                    ),
                )
                won_ownership = tx.execute("SELECT changes()").fetchone()[0] == 1
                if won_ownership:
                    tx.execute(
                        """
                        UPDATE device_transfers
                        SET status = 'IMPORTING', target_device_id = ?, claimed_manifest_hash = ?,
                            claimed_at = COALESCE(claimed_at, ?), updated_at = ?
                        WHERE transfer_id = ? AND status = 'EXPORTED'
                        """,
                        (self.device_id, manifest_hash, now, now, transfer_id),
                    )
                    tx.execute(
                        "UPDATE employee_sessions SET status = 'CLOSED', updated_at = ? WHERE status IN ('ACTIVE', 'STARTING')",
                        (now,),
                    )
                    tx.execute(
                        """
                        UPDATE outbox_actions
                        SET status = 'PENDING', lease_token = NULL, lease_until = NULL, updated_at = ?
                        WHERE status = 'LEASED'
                        """,
                        (now,),
                    )
                    tx.execute(
                        """
                        UPDATE message_deliveries
                        SET status = 'QUEUED', leased_employee_id = NULL, attempt_token = NULL,
                            lease_until = NULL, delivered_at = NULL, updated_at = ?
                        WHERE status = 'DELIVERED'
                        """,
                        (now,),
                    )
                    tx.execute("DELETE FROM coordinator_leases")
                    tx.execute(
                        """
                        INSERT INTO project_settings(key, value_json, updated_at)
                        VALUES ('auto_gate', ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,
                                                       updated_at = excluded.updated_at
                        """,
                        (json_dumps("UNVERIFIED"), now),
                    )
                else:
                    current_ownership = tx.execute(
                        "SELECT * FROM project_ownership WHERE singleton_id = 1"
                    ).fetchone()
                    current_transfer = tx.execute(
                        "SELECT * FROM device_transfers WHERE transfer_id = ?",
                        (transfer_id,),
                    ).fetchone()
                    if not (
                        current_ownership["state"] == "IMPORTING"
                        and current_ownership["device_id"] == self.device_id
                        and current_ownership["active_transfer_id"] == transfer_id
                        and current_transfer["status"] == "IMPORTING"
                        and current_transfer["target_device_id"] == self.device_id
                        and current_transfer["claimed_manifest_hash"] == manifest_hash
                    ):
                        raise WorkforceError(
                            "DEVICE_TRANSFER_CONFLICT", "Another target claimed first"
                        )
                self._write_ownership_marker_locked(tx)
        elif ownership["state"] == "IMPORTING":
            if not (
                ownership["device_id"] == self.device_id
                and transfer["status"] == "IMPORTING"
                and transfer["target_device_id"] == self.device_id
                and transfer["claimed_manifest_hash"] == manifest_hash
            ):
                raise WorkforceError("DEVICE_TRANSFER_STATE", "Project is owned by another target")
        elif not (
            ownership["state"] == "ACTIVE"
            and transfer["status"] == "COMMITTED"
            and ownership["device_id"] == self.device_id
            and existing_session is not None
            and rotation["status"] in {"ARCHIVE_PENDING", "ARCHIVED"}
        ):
            raise WorkforceError("DEVICE_TRANSFER_STATE", "Project is not claimable on this device")

        bundle = self.rotation_bundle(rotation["rotation_id"])
        device_session_capability = "session_" + hmac.new(
            transfer_token.encode("utf-8"),
            json_dumps(
                {
                    "purpose": "device-role-session",
                    "transfer_id": transfer_id,
                    "manifest_hash": manifest_hash,
                    "target_device_id": self.device_id,
                    "rotation_id": rotation["rotation_id"],
                    "session_id": session_id,
                }
            ).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        with self._bypass_project_fence():
            if bundle["status"] in {"HANDOFF_READY", "SUCCESSOR_STARTED", "ACKED"}:
                prepare_action = connection.execute(
                    """
                    SELECT payload_json FROM outbox_actions
                    WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
                    """,
                    (rotation["rotation_id"],),
                ).fetchone()
                if prepare_action is None:
                    raise WorkforceError("OUTBOX_MISSING", "Transferred role token is missing")
                try:
                    role_claim_token = json.loads(prepare_action["payload_json"])["claim_token"]
                except (TypeError, KeyError, json.JSONDecodeError) as exc:
                    raise WorkforceError("OUTBOX_INVALID", "Transferred role token is invalid") from exc
                if bundle["acceptance"] is None:
                    raise WorkforceError("HANDOFF_NOT_SEALED", "Transferred handoff is not sealed")
                if bundle["status"] == "HANDOFF_READY":
                    if existing_session is not None:
                        raise WorkforceError(
                            "DEVICE_TRANSFER_CONFLICT",
                            "A candidate exists before trusted target binding",
                        )
                    self.create_successor_candidate(
                        rotation_id=rotation["rotation_id"], session_id=session_id
                    )
                elif existing_session is None:
                    raise WorkforceError(
                        "DEVICE_ROLE_ALREADY_CLAIMED",
                        "Another target task owns this role claim",
                    )
                if bundle["status"] in {"HANDOFF_READY", "SUCCESSOR_STARTED"}:
                    with database.immediate(bypass_guard=True) as tx:
                        tx.execute(
                            """
                            UPDATE employee_sessions
                            SET session_capability_hash = ?, updated_at = ?
                            WHERE session_id = ? AND status = 'STARTING'
                              AND employee_id IN (
                                  SELECT employee_id FROM employees
                                  WHERE role_id = ? AND generation_no = ?
                                    AND kind = 'ROOT' AND status = 'PROVISIONING'
                              )
                            """,
                            (
                                content_hash(device_session_capability),
                                utc_now(),
                                session_id,
                                rotation["role_id"],
                                rotation["successor_generation_no"],
                            ),
                        )
                        if tx.execute("SELECT changes()").fetchone()[0] != 1:
                            raise WorkforceError(
                                "DEVICE_TRANSFER_CONFLICT",
                                "The target candidate changed before capability binding",
                            )
                elif not hmac.compare_digest(
                    existing_session["session_capability_hash"] or "",
                    content_hash(device_session_capability),
                ):
                    raise WorkforceError(
                        "DEVICE_TRANSFER_CONFLICT",
                        "The acknowledged target capability does not match this device claim",
                    )
                claimed = self.claim_handoff(
                    session_id=session_id,
                    rotation_id=rotation["rotation_id"],
                    claim_token=role_claim_token,
                    session_capability=device_session_capability,
                    acceptance=bundle["acceptance"],
                )
            elif bundle["status"] in {"ARCHIVE_PENDING", "ARCHIVED"} and existing_session is not None:
                claimed = {
                    "employee_id": existing_session["employee_id"],
                    "status": bundle["status"],
                }
            else:
                raise WorkforceError(
                    "DEVICE_ROLE_ALREADY_CLAIMED", "Another target task owns this role claim"
                )

            if bundle["status"] in {"HANDOFF_READY", "SUCCESSOR_STARTED", "ACKED"}:
                committed = self.commit_handoff(
                    rotation["rotation_id"],
                    session_id=session_id,
                    session_capability=device_session_capability,
                )
            else:
                committed = self.role_status(rotation["role_id"])
            project_state = self._finish_device_import(transfer_id)

        self._write_ownership_marker()
        with self._bypass_project_fence():
            self.render_views()
        session_capability = device_session_capability
        onboarding_bundle = self.rotation_bundle(rotation["rotation_id"])
        handbook = connection.execute(
            """
            SELECT file_path, content_hash FROM handbook_versions
            WHERE role_id = ? AND version = ?
            """,
            (rotation["role_id"], rotation["handbook_version"]),
        ).fetchone()
        if onboarding_bundle["handoff"] is None or handbook is None:
            raise WorkforceError(
                "DEVICE_TRANSFER_INVALID", "Transferred onboarding files are missing"
            )
        return {
            "transfer_id": transfer_id,
            "role_id": committed["role_id"],
            "employee_id": claimed["employee_id"],
            "routing_epoch": committed["routing_epoch"],
            "project_state": project_state,
            "auto_gate": "UNVERIFIED",
            "session_capability": session_capability,
            "onboarding": {
                "handoff_path": onboarding_bundle["handoff"]["json_path"],
                "handoff_markdown_path": onboarding_bundle["handoff"]["markdown_path"],
                "handoff_hash": onboarding_bundle["handoff"]["content_hash"],
                "handbook_path": str(
                    self._managed_path(handbook["file_path"], label="handbook")
                ),
                "handbook_hash": handbook["content_hash"],
                "acceptance": onboarding_bundle["acceptance"],
            },
        }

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

    @staticmethod
    def _translate_template_error(error: OrganizationTemplateError) -> WorkforceError:
        return WorkforceError(error.code, error.message, details=error.details)

    def organization_template_list(self) -> list[dict[str, Any]]:
        try:
            return self.template_repository.list_templates()
        except OrganizationTemplateError as exc:
            raise self._translate_template_error(exc) from exc

    def organization_template_show(
        self, template_id: str, template_version: int
    ) -> dict[str, Any]:
        try:
            return self.template_repository.show(template_id, template_version)
        except OrganizationTemplateError as exc:
            raise self._translate_template_error(exc) from exc

    @staticmethod
    def _replay_organization_command(
        connection: sqlite3.Connection,
        *,
        scope_id: str,
        command_id: str,
        command_type: str,
        payload_hash: str,
    ) -> dict[str, Any] | None:
        existing = connection.execute(
            """
            SELECT command_type, payload_hash, result_json
            FROM organization_command_results
            WHERE scope_id = ? AND command_id = ?
            """,
            (scope_id, command_id),
        ).fetchone()
        if existing is None:
            return None
        if existing["command_type"] != command_type or existing["payload_hash"] != payload_hash:
            raise WorkforceError(
                "IDEMPOTENCY_CONFLICT",
                "The command_id was already used with a different organization command or payload",
                details={
                    "command_id": command_id,
                    "existing_command_type": existing["command_type"],
                    "requested_command_type": command_type,
                },
            )
        try:
            result = json.loads(existing["result_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise WorkforceError(
                "COMMAND_RESULT_CORRUPT",
                "The persisted organization command result is invalid",
                details={"command_id": command_id},
            ) from exc
        if not isinstance(result, dict):
            raise WorkforceError(
                "COMMAND_RESULT_CORRUPT",
                "The persisted organization command result is invalid",
                details={"command_id": command_id},
            )
        return result

    @staticmethod
    def _store_organization_command(
        connection: sqlite3.Connection,
        *,
        scope_id: str,
        command_id: str,
        command_type: str,
        payload_hash: str,
        result: dict[str, Any],
        created_at: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO organization_command_results(
                scope_id, command_id, command_type, payload_hash, result_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                scope_id,
                command_id,
                command_type,
                payload_hash,
                json_dumps(result),
                created_at,
            ),
        )

    @staticmethod
    def _template_handbook(
        role: dict[str, Any],
        *,
        template_id: str,
        template_version: int,
        template_hash: str,
        organization_role_count: int,
    ) -> dict[str, Any]:
        mission = role["mission"]
        if (
            template_version >= 2
            and organization_role_count == 15
            and role["alias"] == "delivery-manager"
        ):
            mission = mission.replace("十四个岗位", "十五个岗位")
        template_provenance = {
            "template_id": template_id,
            "template_version": template_version,
            "template_hash": template_hash,
            "role_alias": role["alias"],
        }
        if template_version >= 2:
            template_provenance["organization_role_count"] = organization_role_count
        return {
            "template_provenance": template_provenance,
            "mission": mission,
            "responsibilities": role["responsibilities"],
            "decision_rights": role["decision_rights"],
            "boundaries": role["boundaries"],
            "write_scopes": role["write_scopes"],
            "collaboration": role["collaboration"],
            "quality_gates": role["quality_gates"],
            "handoff_requirements": role["handoff_requirements"],
        }

    def _organization_derivation_context(self) -> tuple[sqlite3.Row, Any] | None:
        row = self._db().connection.execute(
            """
            SELECT organization.organization_id, organization.current_organization_version,
                   organization.agents_section_hash,
                   version.template_id, version.template_version, version.template_hash
            FROM project_organization AS project
            JOIN organizations AS organization
              ON organization.organization_id = project.organization_id
            JOIN organization_versions AS version
              ON version.organization_id = organization.organization_id
             AND version.organization_version = organization.current_organization_version
            WHERE project.singleton_id = 1
            """
        ).fetchone()
        if row is None:
            return None
        try:
            template = self.template_repository.load(
                row["template_id"], row["template_version"]
            )
        except OrganizationTemplateError as exc:
            raise self._translate_template_error(exc) from exc
        if template.template_hash != row["template_hash"]:
            raise WorkforceError(
                "ORGANIZATION_TEMPLATE_DRIFT",
                "The installed template does not match the organization snapshot",
                details={
                    "template_id": row["template_id"],
                    "template_version": row["template_version"],
                    "expected_hash": row["template_hash"],
                    "observed_hash": template.template_hash,
                },
            )
        return row, template

    def _organization_agents_base_state(self) -> tuple[bool, str | None] | None:
        setting = self._db().connection.execute(
            """
            SELECT value_json FROM project_settings
            WHERE key = 'organization_agents_base_state'
            """
        ).fetchone()
        if setting is None:
            return None
        try:
            value = json.loads(setting["value_json"])
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(value, dict) or type(value.get("exists")) is not bool:
            return None
        digest = value.get("sha256")
        if digest is not None and (
            not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        ):
            return None
        if value["exists"] != (digest is not None):
            return None
        return value["exists"], digest

    def _organization_agents_upgrade_state(self) -> dict[str, Any] | None:
        setting = self._db().connection.execute(
            """
            SELECT value_json FROM project_settings
            WHERE key = 'organization_agents_upgrade_state'
            """
        ).fetchone()
        if setting is None:
            return None
        try:
            value = json.loads(setting["value_json"])
        except (TypeError, json.JSONDecodeError):
            return None
        required = {
            "organization_id",
            "from_organization_version",
            "to_organization_version",
            "from_template_id",
            "from_template_version",
            "from_agents_section_hash",
            "to_template_id",
            "to_template_version",
            "to_agents_section_hash",
            "base_exists",
            "base_sha256",
        }
        if not isinstance(value, dict) or set(value) != required:
            return None
        string_fields = {
            "organization_id",
            "from_template_id",
            "from_agents_section_hash",
            "to_template_id",
            "to_agents_section_hash",
        }
        if any(not isinstance(value[field], str) or not value[field] for field in string_fields):
            return None
        if any(
            type(value[field]) is not int or value[field] < 1
            for field in (
                "from_organization_version",
                "to_organization_version",
                "from_template_version",
                "to_template_version",
            )
        ):
            return None
        if type(value["base_exists"]) is not bool:
            return None
        digest = value["base_sha256"]
        if digest is not None and (
            not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None
        ):
            return None
        if value["base_exists"] != (digest is not None):
            return None
        return value

    def _repair_organization_derived_files(self) -> list[str]:
        """Materialize DB-authoritative organization files without rewriting user text."""

        context = self._organization_derivation_context()
        if context is None:
            return []
        organization, template = context
        connection = self._db().connection
        repaired: list[str] = []
        handbook_rows = connection.execute(
            """
            SELECT handbook.role_id, handbook.version, handbook.body_json,
                   handbook.content_hash, handbook.file_path
            FROM organization_slots AS slot
            JOIN handbook_versions AS handbook ON handbook.role_id = slot.role_id
            WHERE slot.organization_id = ?
            ORDER BY handbook.role_id, handbook.version
            """,
            (organization["organization_id"],),
        ).fetchall()
        for row in handbook_rows:
            try:
                body = json.loads(row["body_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise WorkforceError(
                    "ORGANIZATION_DERIVED_SOURCE_INVALID",
                    "A database handbook body is invalid",
                    details={"role_id": row["role_id"], "version": row["version"]},
                ) from exc
            if content_hash(body) != row["content_hash"]:
                raise WorkforceError(
                    "ORGANIZATION_DERIVED_SOURCE_INVALID",
                    "A database handbook hash is invalid",
                    details={"role_id": row["role_id"], "version": row["version"]},
                )
            path = self._managed_path(row["file_path"], label="handbook")
            valid = False
            try:
                observed = json.loads(path.read_text(encoding="utf-8"))
                valid = content_hash(observed) == row["content_hash"]
            except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
                valid = False
            if not valid:
                atomic_write_text(
                    path,
                    json.dumps(body, ensure_ascii=False, indent=2) + "\n",
                )
                repaired.append(row["file_path"])

        agents_path = self.project_root / "AGENTS.md"
        if _is_reparse_path(agents_path):
            raise WorkforceError(
                "AGENTS_POLICY_UNSAFE",
                "AGENTS.md cannot be a symlink or reparse point",
                details={"path": str(agents_path)},
            )
        current_state = _file_content_state(agents_path)
        if current_state[0] and current_state[1] is None:
            raise WorkforceError(
                "AGENTS_POLICY_UNREADABLE",
                "AGENTS.md is not a regular UTF-8 file",
                details={"path": str(agents_path)},
            )
        try:
            current_agents = (
                agents_path.read_bytes().decode("utf-8") if current_state[0] else ""
            )
        except (OSError, UnicodeError) as exc:
            raise WorkforceError(
                "AGENTS_POLICY_UNREADABLE",
                "AGENTS.md could not be read",
                details={"path": str(agents_path)},
            ) from exc

        try:
            merge_shared_policy(
                current_agents,
                template,
                expected_previous_hash=organization["agents_section_hash"],
                expected_previous_template_id=organization["template_id"],
                expected_previous_template_version=organization["template_version"],
            )
        except OrganizationTemplateError:
            transition = self._organization_agents_upgrade_state()
            transition_matches = transition is not None and (
                transition["organization_id"] == organization["organization_id"]
                and transition["to_organization_version"]
                == organization["current_organization_version"]
                and transition["to_template_id"] == organization["template_id"]
                and transition["to_template_version"] == organization["template_version"]
                and transition["to_agents_section_hash"]
                == organization["agents_section_hash"]
            )
            if transition_matches:
                try:
                    merged_agents, rendered_hash = merge_shared_policy(
                        current_agents,
                        template,
                        expected_previous_hash=transition["from_agents_section_hash"],
                        expected_previous_template_id=transition["from_template_id"],
                        expected_previous_template_version=transition["from_template_version"],
                    )
                except OrganizationTemplateError as exc:
                    raise self._translate_template_error(exc) from exc
                base_state = (
                    transition["base_exists"], transition["base_sha256"]
                )
                if current_state != base_state:
                    raise WorkforceError(
                        "AGENTS_POLICY_CONCURRENT_MODIFICATION",
                        "AGENTS.md changed after the upgrade cutover was prepared; the managed policy was not overwritten",
                        details={
                            "path": str(agents_path),
                            "expected_exists": base_state[0],
                            "expected_sha256": base_state[1],
                            "observed_exists": current_state[0],
                            "observed_sha256": current_state[1],
                        },
                    )
            else:
                # A bootstrap section is recoverable only while AGENTS.md is
                # byte-for-byte the file observed before the SQL commit.  A
                # malformed or foreign managed section is never overwritten.
                try:
                    merged_agents, rendered_hash = merge_shared_policy(
                        current_agents,
                        template,
                        expected_previous_hash=None,
                        expected_previous_template_id=organization["template_id"],
                        expected_previous_template_version=organization["template_version"],
                    )
                except OrganizationTemplateError as exc:
                    raise self._translate_template_error(exc) from exc
                base_state = self._organization_agents_base_state()
                if base_state is None:
                    raise WorkforceError(
                        "AGENTS_POLICY_RECOVERY_UNSAFE",
                        "The managed AGENTS.md section is missing and no bootstrap base fingerprint exists",
                        details={"path": str(agents_path)},
                    )
                if current_state != base_state:
                    raise WorkforceError(
                        "AGENTS_POLICY_CONCURRENT_MODIFICATION",
                        "AGENTS.md changed after bootstrap read it; the managed policy was not overwritten",
                        details={
                            "path": str(agents_path),
                            "expected_exists": base_state[0],
                            "expected_sha256": base_state[1],
                            "observed_exists": current_state[0],
                            "observed_sha256": current_state[1],
                        },
                    )
            if rendered_hash != organization["agents_section_hash"]:
                raise WorkforceError(
                    "ORGANIZATION_DERIVED_SOURCE_INVALID",
                    "The stored organization policy hash does not match its template",
                )
            atomic_write_text(
                agents_path,
                merged_agents,
                expected_state=current_state,
            )
            repaired.append("AGENTS.md")
        return repaired

    def _organization_derived_file_issues(self) -> list[dict[str, Any]]:
        context = self._organization_derivation_context()
        if context is None:
            return []
        organization, template = context
        connection = self._db().connection
        issues: list[dict[str, Any]] = []
        rows = connection.execute(
            """
            SELECT handbook.role_id, handbook.version, handbook.body_json,
                   handbook.content_hash, handbook.file_path
            FROM organization_slots AS slot
            JOIN handbook_versions AS handbook ON handbook.role_id = slot.role_id
            WHERE slot.organization_id = ?
            ORDER BY handbook.role_id, handbook.version
            """,
            (organization["organization_id"],),
        ).fetchall()
        for row in rows:
            path = self._managed_path(row["file_path"], label="handbook")
            try:
                source = json.loads(row["body_json"])
                source_valid = content_hash(source) == row["content_hash"]
            except (TypeError, json.JSONDecodeError):
                source_valid = False
            if not source_valid:
                issues.append(
                    {
                        "code": "ORGANIZATION_DERIVED_SOURCE_INVALID",
                        "path": row["file_path"],
                        "role_id": row["role_id"],
                        "version": row["version"],
                    }
                )
                continue
            try:
                observed = json.loads(path.read_text(encoding="utf-8"))
                file_valid = content_hash(observed) == row["content_hash"]
            except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
                file_valid = False
            if not file_valid:
                issues.append(
                    {
                        "code": "ORGANIZATION_HANDBOOK_MISSING_OR_INVALID",
                        "path": row["file_path"],
                        "role_id": row["role_id"],
                        "version": row["version"],
                    }
                )

        agents_path = self.project_root / "AGENTS.md"
        try:
            agents = agents_path.read_text(encoding="utf-8")
            merge_shared_policy(
                agents,
                template,
                expected_previous_hash=organization["agents_section_hash"],
                expected_previous_template_id=organization["template_id"],
                expected_previous_template_version=organization["template_version"],
            )
        except (OSError, UnicodeError, OrganizationTemplateError) as exc:
            issues.append(
                {
                    "code": "ORGANIZATION_AGENTS_POLICY_MISSING_OR_INVALID",
                    "path": "AGENTS.md",
                    "error": str(exc),
                }
            )

        view_expectations = {
            "views/employee-registry.md": ("# Employee Registry",),
            "views/task-table.md": ("# Task Table",),
            "views/organization-status.md": (
                "# Organization Status",
                organization["organization_id"],
                organization["template_hash"],
            ),
        }
        for relative, expected_tokens in view_expectations.items():
            path = self._managed_path(relative, label="view")
            try:
                text = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                text = ""
            if any(token not in text for token in expected_tokens):
                issues.append(
                    {"code": "ORGANIZATION_VIEW_MISSING_OR_STALE", "path": relative}
                )
        return issues

    def organization_bootstrap(
        self,
        *,
        template_id: str,
        template_version: int,
        command_id: str,
        session_id: str,
        controller_session_capability: str | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        command_id = self._normalize_command_id(command_id)
        if not isinstance(session_id, str) or not session_id.strip():
            raise WorkforceError("IDENTITY_REQUIRED", "A current root task identity is required")
        if controller_session_capability is not None and re.fullmatch(
            r"session_[0-9a-f]{32}", controller_session_capability
        ) is None:
            raise WorkforceError(
                "INVALID_SESSION_CAPABILITY",
                "A caller-provided controller capability must be a session_ UUID4 token",
            )
        try:
            template = self.template_repository.load(template_id, template_version)
        except OrganizationTemplateError as exc:
            raise self._translate_template_error(exc) from exc

        ownership = database.connection.execute(
            "SELECT project_id FROM project_ownership WHERE singleton_id = 1"
        ).fetchone()
        if ownership is None:
            raise WorkforceError("PROJECT_OWNERSHIP_INVALID", "Project ownership is missing")
        scope_id = ownership["project_id"]
        payload_digest = content_hash(
            {
                "template_id": template_id,
                "template_version": template_version,
                "template_hash": template.template_hash,
                "session_id": session_id,
            }
        )
        now = utc_now()
        issued_controller_capability = controller_session_capability or new_id("session")
        controller_capability_issued = False

        agents_path = self.project_root / "AGENTS.md"
        try:
            agents_state = _file_content_state(agents_path)
            if agents_state[0] and agents_state[1] is None:
                raise OSError("AGENTS.md is not a regular UTF-8 file")
            existing_agents = agents_path.read_bytes().decode("utf-8") if agents_state[0] else ""
            _merged_agents, agents_section_hash = merge_shared_policy(
                existing_agents, template, expected_previous_hash=None
            )
        except OrganizationTemplateError as exc:
            raise self._translate_template_error(exc) from exc
        except (OSError, UnicodeError) as exc:
            raise WorkforceError(
                "AGENTS_POLICY_UNREADABLE",
                "AGENTS.md could not be read",
                details={"path": str(agents_path)},
            ) from exc

        role_records: list[dict[str, Any]] = []
        for role in template.snapshot["roles"]:
            role_id = new_id("role")
            handbook = self._template_handbook(
                role,
                template_id=template_id,
                template_version=template_version,
                template_hash=template.template_hash,
                organization_role_count=len(template.snapshot["roles"]),
            )
            handbook_body = json_dumps(handbook)
            role_records.append(
                {
                    "role": role,
                    "role_id": role_id,
                    "slot_id": new_id("slot"),
                    "job_id": new_id("job"),
                    "handbook_body": handbook_body,
                    "handbook_hash": content_hash(handbook_body),
                    "handbook_relative": f"handbooks/{role_id}/v1.json",
                }
            )

        try:
            with database.immediate() as connection:
                replay = self._replay_organization_command(
                    connection,
                    scope_id=scope_id,
                    command_id=command_id,
                    command_type="ORG_BOOTSTRAP",
                    payload_hash=payload_digest,
                )
                if replay is not None:
                    raise _OrganizationCommandReplay(replay)
                if connection.execute(
                    "SELECT 1 FROM employee_sessions WHERE session_id = ?", (session_id,)
                ).fetchone() is not None:
                    raise WorkforceError(
                        "SESSION_ALREADY_BOUND",
                        "Organization bootstrap requires an unbound root task",
                    )
                configured = connection.execute(
                    "SELECT organization_id FROM project_organization WHERE singleton_id = 1"
                ).fetchone()
                if configured is not None:
                    raise WorkforceError(
                        "ORGANIZATION_TEMPLATE_CONFLICT",
                        "This project already adopted an organization template",
                        details={"organization_id": configured["organization_id"]},
                    )
                counts = {
                    table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("roles", "employees", "tasks")
                }
                if any(counts.values()):
                    raise WorkforceError(
                        "ORGANIZATION_NOT_EMPTY",
                        "Organization bootstrap requires a project with no existing workforce records",
                        details=counts,
                    )

                organization_id = new_id("org")
                connection.execute(
                    """
                    INSERT INTO organizations(
                        organization_id, template_id, status, current_organization_version,
                        ownership_status, ownership_revision, agents_section_hash, created_at, updated_at
                    ) VALUES (?, ?, 'ONBOARDING', 1, 'DRAFT', 1, ?, ?, ?)
                    """,
                    (organization_id, template_id, agents_section_hash, now, now),
                )
                connection.execute(
                    """
                    INSERT INTO project_organization(singleton_id, organization_id, created_at, updated_at)
                    VALUES (1, ?, ?, ?)
                    """,
                    (organization_id, now, now),
                )
                for key, value in (
                    ("organization_controller_session_id", session_id),
                    (
                        "organization_controller_session_capability_hash",
                        content_hash(issued_controller_capability),
                    ),
                    (
                        "organization_agents_base_state",
                        {"exists": agents_state[0], "sha256": agents_state[1]},
                    ),
                ):
                    connection.execute(
                        """
                        INSERT INTO project_settings(key, value_json, updated_at)
                        VALUES (?, ?, ?)
                        ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,
                                                       updated_at = excluded.updated_at
                        """,
                        (key, json_dumps(value), now),
                    )
                connection.execute(
                    """
                    INSERT INTO organization_versions(
                        organization_id, organization_version, template_id, template_version,
                        template_hash, snapshot_json, status, created_at, activated_at
                    ) VALUES (?, 1, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                    """,
                    (
                        organization_id,
                        template_id,
                        template_version,
                        template.template_hash,
                        json_dumps(template.snapshot),
                        now,
                        now,
                    ),
                )
                ownership_body = template.snapshot["default_ownership"]
                connection.execute(
                    """
                    INSERT INTO organization_ownership_policies(
                        organization_id, revision, status, body_json, content_hash,
                        approvals_json, created_at
                    ) VALUES (?, 1, 'DRAFT', ?, ?, '[]', ?)
                    """,
                    (
                        organization_id,
                        json_dumps(ownership_body),
                        content_hash(ownership_body),
                        now,
                    ),
                )
                mode_row = connection.execute(
                    "SELECT value_json FROM project_settings WHERE key = 'mode'"
                ).fetchone()
                mode = json.loads(mode_row["value_json"]) if mode_row is not None else "fallback"
                for record in role_records:
                    role = record["role"]
                    connection.execute(
                        """
                        INSERT INTO roles(
                            role_id, alias, display_name, status, active_employee_id,
                            routing_epoch, work_revision, handbook_version, handbook_hash,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, 'PAUSED', NULL, 1, 0, 1, ?, ?, ?)
                        """,
                        (
                            record["role_id"],
                            role["alias"],
                            role["display_name"],
                            record["handbook_hash"],
                            now,
                            now,
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO handbook_versions(
                            role_id, version, body_json, content_hash, file_path, created_at
                        ) VALUES (?, 1, ?, ?, ?, ?)
                        """,
                        (
                            record["role_id"],
                            record["handbook_body"],
                            record["handbook_hash"],
                            record["handbook_relative"],
                            now,
                        ),
                    )
                    connection.execute(
                        """
                        INSERT INTO organization_slots(
                            slot_id, organization_id, alias, role_id, batch_no, status,
                            expected_template_version, expected_handbook_hash,
                            row_version, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'MISSING', ?, ?, 1, ?, ?)
                        """,
                        (
                            record["slot_id"],
                            organization_id,
                            role["alias"],
                            record["role_id"],
                            role["batch"],
                            template_version,
                            record["handbook_hash"],
                            now,
                            now,
                        ),
                    )
                    job_status = (
                        "WAITING_MANUAL"
                        if mode != "auto"
                        else ("PENDING" if role["batch"] == 1 else "BLOCKED")
                    )
                    connection.execute(
                        """
                        INSERT INTO organization_onboarding_jobs(
                            onboarding_job_id, organization_id, slot_id, batch_no, status,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            record["job_id"],
                            organization_id,
                            record["slot_id"],
                            role["batch"],
                            job_status,
                            now,
                            now,
                        ),
                    )
                    if mode == "auto" and role["batch"] == 1:
                        connection.execute(
                            """
                            INSERT INTO outbox_actions(
                                action_id, action_type, aggregate_id, idempotency_key,
                                payload_json, status, available_at, created_at, updated_at
                            ) VALUES (?, 'ONBOARD_ROLE_SLOT', ?, ?, ?, 'PENDING', ?, ?, ?)
                            """,
                            (
                                new_id("action"),
                                record["slot_id"],
                                f"organization-onboard:{record['slot_id']}",
                                json_dumps(
                                    {
                                        "organization_id": organization_id,
                                        "slot_id": record["slot_id"],
                                        "onboarding_job_id": record["job_id"],
                                    }
                                ),
                                now,
                                now,
                                now,
                            ),
                        )

                result = {
                    "organization_id": organization_id,
                    "template_id": template_id,
                    "template_version": template_version,
                    "template_hash": template.template_hash,
                    "status": "ONBOARDING",
                    "ownership_status": "DRAFT",
                    "missing_roles": len(role_records),
                    "slots": [
                        {
                            "slot_id": record["slot_id"],
                            "role_id": record["role_id"],
                            "alias": record["role"]["alias"],
                            "batch": record["role"]["batch"],
                        }
                        for record in role_records
                    ],
                }
                self._store_organization_command(
                    connection,
                    scope_id=scope_id,
                    command_id=command_id,
                    command_type="ORG_BOOTSTRAP",
                    payload_hash=payload_digest,
                    result=result,
                    created_at=now,
                )
                connection.execute(
                    """
                    INSERT INTO audit_events(audit_id, event_type, details_json, created_at)
                    VALUES (?, 'ORGANIZATION_BOOTSTRAPPED', ?, ?)
                    """,
                    (
                        new_id("audit"),
                        json_dumps(
                            {
                                "organization_id": organization_id,
                                "template_id": template_id,
                                "template_version": template_version,
                                "template_hash": template.template_hash,
                                "command_id": command_id,
                            }
                        ),
                        now,
                    ),
                )
                controller_capability_issued = True
        except _OrganizationCommandReplay as replayed:
            result = replayed.result
            if controller_session_capability is not None:
                replayed_at = utc_now()
                issued_controller_capability = new_id("session")
                with database.immediate() as connection:
                    revalidated = self._replay_organization_command(
                        connection,
                        scope_id=scope_id,
                        command_id=command_id,
                        command_type="ORG_BOOTSTRAP",
                        payload_hash=payload_digest,
                    )
                    if revalidated is None:
                        raise WorkforceError(
                            "IDEMPOTENCY_CONFLICT",
                            "The organization bootstrap replay disappeared during capability recovery",
                            retryable=True,
                        )
                    controller = connection.execute(
                        "SELECT value_json FROM project_settings WHERE key = 'organization_controller_session_id'"
                    ).fetchone()
                    saved_capability = connection.execute(
                        "SELECT value_json FROM project_settings WHERE key = 'organization_controller_session_capability_hash'"
                    ).fetchone()
                    expected_hash = (
                        json.loads(saved_capability["value_json"])
                        if saved_capability is not None
                        else None
                    )
                    if controller is None or json.loads(controller["value_json"]) != session_id:
                        raise WorkforceError(
                            "ORGANIZATION_CONTROLLER_REQUIRED",
                            "The bootstrap replay does not belong to the saved controller task",
                        )
                    if not isinstance(expected_hash, str) or not hmac.compare_digest(
                        expected_hash, content_hash(controller_session_capability)
                    ):
                        raise WorkforceError(
                            "INVALID_SESSION_CAPABILITY",
                            "The bootstrap controller identity and capability do not match",
                        )
                    connection.execute(
                        """
                        UPDATE project_settings SET value_json = ?, updated_at = ?
                        WHERE key = 'organization_controller_session_capability_hash'
                        """,
                        (json_dumps(content_hash(issued_controller_capability)), replayed_at),
                    )
                    connection.execute(
                        """
                        INSERT INTO audit_events(audit_id, event_type, details_json, created_at)
                        VALUES (?, 'ORGANIZATION_CONTROLLER_CAPABILITY_ROTATED', ?, ?)
                        """,
                        (
                            new_id("audit"),
                            json_dumps({"command_id": command_id, "session_id": session_id}),
                            replayed_at,
                        ),
                    )
                controller_capability_issued = True

        # SQLite is authoritative.  Files are published only after commit, so a
        # rollback cannot leave a phantom organization on disk.  The same step is
        # deliberately run for an idempotent replay to finish an interrupted
        # publication.
        self._repair_organization_derived_files()
        self.render_views()
        if controller_capability_issued:
            return {**result, "session_capability": issued_controller_capability}
        return result

    def organization_status(self) -> dict[str, Any]:
        connection = self._db().connection
        organization = connection.execute(
            """
            SELECT organization.*, version.template_version, version.template_hash,
                   version.snapshot_json
            FROM project_organization AS project
            JOIN organizations AS organization ON organization.organization_id = project.organization_id
            JOIN organization_versions AS version
              ON version.organization_id = organization.organization_id
             AND version.organization_version = organization.current_organization_version
            WHERE project.singleton_id = 1
            """
        ).fetchone()
        if organization is None:
            raise WorkforceError("ORGANIZATION_NOT_CONFIGURED", "No organization template is configured")
        try:
            snapshot = json.loads(organization["snapshot_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise WorkforceError(
                "ORGANIZATION_TEMPLATE_DRIFT",
                "The active organization template snapshot is invalid",
            ) from exc
        runtime_policy = (
            snapshot.get("project_profile", {}).get("runtime_policy")
            if organization["template_version"] == 3
            else None
        )
        slots = connection.execute(
            """
            SELECT slot.slot_id, slot.alias, slot.batch_no, slot.status AS slot_status,
                   slot.expected_template_version, slot.expected_handbook_hash, slot.row_version,
                   role.role_id, role.status AS role_status, role.active_employee_id,
                   role.handbook_version, role.handbook_hash, role.routing_epoch,
                   employee.status AS employee_status
            FROM organization_slots AS slot
            JOIN roles AS role ON role.role_id = slot.role_id
            LEFT JOIN employees AS employee ON employee.employee_id = role.active_employee_id
            WHERE slot.organization_id = ?
            ORDER BY slot.batch_no, role.created_at, slot.slot_id
            """,
            (organization["organization_id"],),
        ).fetchall()
        rendered_slots: list[dict[str, Any]] = []
        missing = 0
        for row in slots:
            active = (
                row["slot_status"] == "ACTIVE"
                and row["role_status"] == "ACTIVE"
                and row["active_employee_id"] is not None
                and row["employee_status"] == "ACTIVE"
            )
            if active:
                state = "ACTIVE"
            elif row["slot_status"] == "PROVISIONING":
                state = "PROVISIONING"
            else:
                state = "MISSING"
            if state != "ACTIVE":
                missing += 1
            rendered = {
                "slot_id": row["slot_id"],
                "alias": row["alias"],
                "batch": row["batch_no"],
                "state": state,
                "role_id": row["role_id"],
                "employee_id": row["active_employee_id"],
                "routing_epoch": row["routing_epoch"],
                "handbook_version": row["handbook_version"],
                "handbook_hash": row["handbook_hash"],
                "template_drift": row["handbook_hash"] != row["expected_handbook_hash"],
                "row_version": row["row_version"],
            }
            if runtime_policy is not None:
                profile = runtime_profile_for_alias(snapshot, row["alias"])
                if profile is None:
                    raise WorkforceError(
                        "ORGANIZATION_TEMPLATE_INVALID",
                        "A v3 role has no runtime profile",
                        details={"alias": row["alias"]},
                    )
                rendered.update(
                    {
                        "controller_model": profile["model"],
                        "controller_effort": profile["effort"],
                        "execution_mode": profile["execution_mode"],
                        "execution_skill_state": profile["execution_skill_state"],
                        "runtime_profile": profile,
                    }
                )
            rendered_slots.append(rendered)
        ownership = connection.execute(
            """
            SELECT revision, status, content_hash, body_json
            FROM organization_ownership_policies
            WHERE organization_id = ? AND revision = ?
            """,
            (organization["organization_id"], organization["ownership_revision"]),
        ).fetchone()
        upgrade = (
            connection.execute(
                "SELECT * FROM organization_upgrades WHERE upgrade_id = ?",
                (organization["pending_upgrade_id"],),
            ).fetchone()
            if organization["pending_upgrade_id"]
            else None
        )
        result = {
            "organization_id": organization["organization_id"],
            "template_id": organization["template_id"],
            "template_version": organization["template_version"],
            "template_hash": organization["template_hash"],
            "organization_version": organization["current_organization_version"],
            "status": organization["status"],
            "ownership": {
                "status": organization["ownership_status"],
                "revision": organization["ownership_revision"],
                "hash": ownership["content_hash"] if ownership is not None else None,
                "entries": json.loads(ownership["body_json"]) if ownership is not None else [],
            },
            "agents_section_hash": organization["agents_section_hash"],
            "missing_roles": missing,
            "current_batch": min(
                (slot["batch"] for slot in rendered_slots if slot["state"] != "ACTIVE"),
                default=None,
            ),
            "upgrade": dict(upgrade) if upgrade is not None else None,
            "slots": rendered_slots,
        }
        if runtime_policy is not None:
            result["runtime_policy"] = runtime_policy
        return result

    def runtime_profile_for_role(self, address: str) -> dict[str, Any] | None:
        """Return the v3 Sol controller profile for a role without changing legacy behavior."""

        context = self._organization_derivation_context()
        if context is None:
            return None
        _organization, template = context
        role = self._role_by_address(self._db().connection, address)
        profile = runtime_profile_for_alias(template.snapshot, role["alias"])
        if profile is None:
            return None
        return {"role_alias": role["alias"], **profile}

    @staticmethod
    def _validate_organization_approval_messages(
        connection: sqlite3.Connection,
        *,
        organization_id: str,
        approval_kind: str,
        request_id: str,
        source_task_id: str,
        target_hash: str,
        requester_role_id: str,
        requester_employee_id: str,
        required_approver_aliases: set[str],
        message_ids: list[str],
        now: str,
    ) -> list[dict[str, Any]]:
        if not isinstance(message_ids, list) or any(
            not isinstance(item, str) or re.fullmatch(r"msg_[0-9a-f]{32}", item) is None
            for item in message_ids
        ):
            raise WorkforceError(
                "ORGANIZATION_APPROVAL_INVALID",
                "approval_message_ids must contain canonical message IDs",
            )
        if len(message_ids) != len(set(message_ids)):
            raise WorkforceError(
                "ORGANIZATION_APPROVAL_INVALID", "Approval message IDs must be unique"
            )
        approvals: dict[str, dict[str, Any]] = {}
        for message_id in message_ids:
            row = connection.execute(
                """
                SELECT message.*, delivery.status AS delivery_status,
                       delivery.leased_employee_id, consumed.result_json,
                       recipient.alias AS approver_alias,
                       recipient.active_employee_id AS current_approver_employee_id,
                       recipient.status AS approver_role_status,
                       employee.role_id AS approver_employee_role_id,
                       employee.status AS approver_employee_status,
                       employee.routing_epoch AS approver_employee_epoch,
                       recipient.routing_epoch AS approver_role_epoch
                FROM messages AS message
                JOIN message_deliveries AS delivery
                  ON delivery.message_id = message.message_id
                 AND delivery.recipient_role_id = message.recipient_role_id
                JOIN consumed_messages AS consumed
                  ON consumed.message_id = message.message_id
                 AND consumed.recipient_role_id = message.recipient_role_id
                JOIN roles AS recipient ON recipient.role_id = message.recipient_role_id
                JOIN employees AS employee ON employee.employee_id = delivery.leased_employee_id
                WHERE message.message_id = ?
                ORDER BY consumed.consumed_at DESC LIMIT 1
                """,
                (message_id,),
            ).fetchone()
            if row is None or row["delivery_status"] != "ACKED":
                raise WorkforceError(
                    "ORGANIZATION_APPROVAL_INVALID",
                    "Every approval message must be durably ACKed",
                    details={"message_id": message_id},
                )
            if (
                row["sender_role_id"] != requester_role_id
                or row["sender_employee_id"] != requester_employee_id
                or row["task_id"] != source_task_id
            ):
                raise WorkforceError(
                    "ORGANIZATION_APPROVAL_INVALID",
                    "Approval request identity or source task does not match the current requester",
                    details={"message_id": message_id},
                )
            approver_alias = row["approver_alias"]
            if approver_alias not in required_approver_aliases or approver_alias in approvals:
                raise WorkforceError(
                    "ORGANIZATION_APPROVAL_INVALID",
                    "Approval came from an unexpected or duplicated role",
                    details={"message_id": message_id, "approver": approver_alias},
                )
            if row["recipient_role_id"] == requester_role_id:
                raise WorkforceError(
                    "SELF_APPROVAL_FORBIDDEN", "An organization role cannot approve itself"
                )
            if not (
                row["approver_role_status"] == "ACTIVE"
                and row["approver_employee_status"] == "ACTIVE"
                and row["leased_employee_id"] == row["current_approver_employee_id"]
                and row["approver_employee_role_id"] == row["recipient_role_id"]
                and row["approver_employee_epoch"] == row["approver_role_epoch"]
            ):
                raise WorkforceError(
                    "STALE_EMPLOYEE",
                    "The approval was not ACKed by the current employee for that role",
                    details={"message_id": message_id, "approver": approver_alias},
                )
            try:
                body = json.loads(row["body"])
                result = json.loads(row["result_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise WorkforceError(
                    "ORGANIZATION_APPROVAL_INVALID",
                    "Approval body and ACK result must be JSON objects",
                    details={"message_id": message_id},
                ) from exc
            required_fields = {
                "request_id", "source_task_id", "target_hash", "decision", "evidence"
            }
            if not isinstance(body, dict) or not isinstance(result, dict):
                raise WorkforceError(
                    "ORGANIZATION_APPROVAL_INVALID",
                    "Approval body and ACK result must be JSON objects",
                    details={"message_id": message_id},
                )
            if not required_fields.issubset(body) or not required_fields.issubset(result):
                raise WorkforceError(
                    "ORGANIZATION_APPROVAL_INVALID",
                    "Approval evidence is missing required protocol fields",
                    details={"message_id": message_id},
                )
            expected = {
                "request_id": request_id,
                "source_task_id": source_task_id,
                "target_hash": target_hash,
                "decision": "APPROVED",
            }
            if any(body.get(key) != value or result.get(key) != value for key, value in expected.items()):
                raise WorkforceError(
                    "ORGANIZATION_APPROVAL_INVALID",
                    "Approval request and ACK do not bind the exact request, task, hash, and decision",
                    details={"message_id": message_id},
                )
            if body.get("evidence") != result.get("evidence") or not isinstance(result["evidence"], list):
                raise WorkforceError(
                    "ORGANIZATION_APPROVAL_INVALID",
                    "Approval evidence must match between the message body and ACK result",
                    details={"message_id": message_id},
                )
            approval = {
                "message_id": message_id,
                "approver_role_id": row["recipient_role_id"],
                "approver_alias": approver_alias,
                "approver_employee_id": row["leased_employee_id"],
                "evidence": result["evidence"],
            }
            approvals[approver_alias] = approval

        missing = sorted(required_approver_aliases - approvals.keys())
        if missing:
            raise WorkforceError(
                "ORGANIZATION_APPROVAL_MISSING",
                "Required organization approvals are missing",
                details={"missing": missing},
            )
        for approval in approvals.values():
            connection.execute(
                """
                INSERT OR IGNORE INTO organization_approval_evidence(
                    approval_id, organization_id, approval_kind, request_id,
                    target_hash, message_id, approver_role_id, approver_employee_id,
                    evidence_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id("approval"),
                    organization_id,
                    approval_kind,
                    request_id,
                    target_hash,
                    approval["message_id"],
                    approval["approver_role_id"],
                    approval["approver_employee_id"],
                    json_dumps(approval["evidence"]),
                    now,
                ),
            )
        return [approvals[alias] for alias in sorted(approvals)]

    def organization_ownership_finalize(
        self,
        *,
        session_id: str,
        command_id: str,
        request_id: str,
        adr_task_id: str,
        ownership: list[dict[str, Any]],
        approval_message_ids: list[str],
    ) -> dict[str, Any]:
        command_id = self._normalize_command_id(command_id)
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 256:
            raise WorkforceError("INVALID_REQUEST_ID", "request_id must be 1-256 characters")
        connection = self._db().connection
        aliases = {row["alias"] for row in connection.execute("SELECT alias FROM roles")}
        try:
            normalized = validate_ownership_entries(
                ownership, role_aliases=aliases, require_every_role=True
            )
        except OrganizationTemplateError as exc:
            raise self._translate_template_error(exc) from exc
        target_hash = content_hash(normalized)
        payload_hash = content_hash(
            {
                "request_id": request_id,
                "adr_task_id": adr_task_id,
                "ownership": normalized,
                "approval_message_ids": approval_message_ids,
            }
        )
        now = utc_now()
        database = self._db()
        with database.immediate() as connection:
            actor = self._employee_for_session(connection, session_id)
            actor_role = connection.execute(
                "SELECT alias FROM roles WHERE role_id = ?", (actor["role_id"],)
            ).fetchone()
            if actor_role is None or actor_role["alias"] != "solution-architect":
                raise WorkforceError(
                    "UNAUTHORIZED_ROLE", "Only solution-architect may finalize ownership"
                )
            organization = connection.execute(
                """
                SELECT organization.* FROM project_organization AS project
                JOIN organizations AS organization
                  ON organization.organization_id = project.organization_id
                WHERE project.singleton_id = 1
                """
            ).fetchone()
            if organization is None:
                raise WorkforceError(
                    "ORGANIZATION_NOT_CONFIGURED", "No organization template is configured"
                )
            replay = self._replay_organization_command(
                connection,
                scope_id=organization["organization_id"],
                command_id=command_id,
                command_type="ORG_OWNERSHIP_FINALIZE",
                payload_hash=payload_hash,
            )
            if replay is not None:
                return replay
            if organization["ownership_status"] == "FINAL":
                raise WorkforceError(
                    "ORGANIZATION_OWNERSHIP_ALREADY_FINAL",
                    "Organization ownership was already finalized",
                )
            task = connection.execute(
                "SELECT owner_role_id, status FROM tasks WHERE task_id = ?", (adr_task_id,)
            ).fetchone()
            if task is None:
                raise WorkforceError("TASK_NOT_FOUND", f"Unknown ADR task: {adr_task_id}")
            if task["owner_role_id"] != actor["role_id"] or task["status"] == "CANCELLED":
                raise WorkforceError(
                    "UNAUTHORIZED_ROLE", "The ADR task must be owned by solution-architect"
                )
            approvals = self._validate_organization_approval_messages(
                connection,
                organization_id=organization["organization_id"],
                approval_kind="OWNERSHIP",
                request_id=request_id,
                source_task_id=adr_task_id,
                target_hash=target_hash,
                requester_role_id=actor["role_id"],
                requester_employee_id=actor["employee_id"],
                required_approver_aliases={"platform-engineer", "security-engineer"},
                message_ids=approval_message_ids,
                now=now,
            )
            current = connection.execute(
                """
                SELECT * FROM organization_ownership_policies
                WHERE organization_id = ? AND revision = ?
                """,
                (organization["organization_id"], organization["ownership_revision"]),
            ).fetchone()
            if current is not None and current["content_hash"] == target_hash:
                revision = current["revision"]
                connection.execute(
                    """
                    UPDATE organization_ownership_policies
                    SET status = 'FINAL', adr_task_id = ?, approvals_json = ?, finalized_at = ?
                    WHERE organization_id = ? AND revision = ? AND status = 'DRAFT'
                    """,
                    (
                        adr_task_id,
                        json_dumps(approvals),
                        now,
                        organization["organization_id"],
                        revision,
                    ),
                )
            else:
                revision = int(organization["ownership_revision"]) + 1
                connection.execute(
                    """
                    INSERT INTO organization_ownership_policies(
                        organization_id, revision, status, body_json, content_hash,
                        adr_task_id, approvals_json, created_at, finalized_at
                    ) VALUES (?, ?, 'FINAL', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        organization["organization_id"],
                        revision,
                        json_dumps(normalized),
                        target_hash,
                        adr_task_id,
                        json_dumps(approvals),
                        now,
                        now,
                    ),
                )
            connection.execute(
                """
                UPDATE organizations
                SET ownership_status = 'FINAL', ownership_revision = ?, updated_at = ?
                WHERE organization_id = ? AND ownership_status = 'DRAFT'
                """,
                (revision, now, organization["organization_id"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "Organization ownership changed concurrently")
            result = {
                "organization_id": organization["organization_id"],
                "status": "FINAL",
                "revision": revision,
                "ownership_hash": target_hash,
                "adr_task_id": adr_task_id,
                "request_id": request_id,
                "approved_by": sorted(item["approver_alias"] for item in approvals),
            }
            self._store_organization_command(
                connection,
                scope_id=organization["organization_id"],
                command_id=command_id,
                command_type="ORG_OWNERSHIP_FINALIZE",
                payload_hash=payload_hash,
                result=result,
                created_at=now,
            )
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, task_id, details_json, created_at
                ) VALUES (?, 'ORGANIZATION_OWNERSHIP_FINALIZED', ?, ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    actor["role_id"],
                    actor["employee_id"],
                    adr_task_id,
                    json_dumps(result),
                    now,
                ),
            )
        self.render_views()
        return result

    @staticmethod
    def _validate_organization_upgrade_compatibility(
        *, current_snapshot: dict[str, Any], target_snapshot: dict[str, Any]
    ) -> None:
        if not isinstance(current_snapshot, dict) or not isinstance(target_snapshot, dict):
            raise WorkforceError(
                "ORGANIZATION_UPGRADE_INCOMPATIBLE", "Organization snapshots must be objects"
            )
        current_aliases = [role.get("alias") for role in current_snapshot.get("roles", [])]
        target_aliases = [role.get("alias") for role in target_snapshot.get("roles", [])]
        missing = sorted(set(current_aliases) - set(target_aliases))
        if missing:
            raise WorkforceError(
                "ORGANIZATION_UPGRADE_INCOMPATIBLE",
                "Organization template upgrades cannot remove or rename existing role aliases",
                details={"missing_aliases": missing},
            )
        if target_aliases[: len(current_aliases)] != current_aliases:
            raise WorkforceError(
                "ORGANIZATION_UPGRADE_INCOMPATIBLE",
                "Existing role aliases must retain their stable order; additions are append-only",
            )

    def _resolve_organization_upgrade_ownership(
        self,
        connection: sqlite3.Connection,
        *,
        organization: sqlite3.Row,
        target_snapshot: dict[str, Any],
        added_aliases: set[str],
    ) -> tuple[list[dict[str, Any]], sqlite3.Row | None]:
        current_ownership = connection.execute(
            """
            SELECT status, body_json, content_hash FROM organization_ownership_policies
            WHERE organization_id = ? AND revision = ?
            """,
            (organization["organization_id"], organization["ownership_revision"]),
        ).fetchone()
        target_ownership = target_snapshot["default_ownership"]
        if organization["ownership_status"] != "FINAL":
            return target_ownership, current_ownership
        if current_ownership is None or current_ownership["status"] != "FINAL":
            raise WorkforceError(
                "ORGANIZATION_UPGRADE_CORRUPT",
                "Final organization ownership policy is missing during upgrade",
            )
        target_ownership = json.loads(current_ownership["body_json"]) + [
            entry
            for entry in target_snapshot["default_ownership"]
            if entry["owner_role"] in added_aliases
        ]
        try:
            target_ownership = validate_ownership_entries(
                target_ownership,
                role_aliases={role["alias"] for role in target_snapshot["roles"]},
                require_every_role=True,
            )
        except OrganizationTemplateError as exc:
            raise self._translate_template_error(exc) from exc
        return target_ownership, current_ownership

    def organization_upgrade(
        self,
        *,
        session_id: str,
        template_id: str,
        template_version: int,
        command_id: str,
        request_id: str,
        source_task_id: str,
        approval_message_ids: list[str],
    ) -> dict[str, Any]:
        command_id = self._normalize_command_id(command_id)
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 256:
            raise WorkforceError("INVALID_REQUEST_ID", "request_id must be 1-256 characters")
        try:
            target = self.template_repository.load(template_id, template_version)
        except OrganizationTemplateError as exc:
            raise self._translate_template_error(exc) from exc
        now = utc_now()
        database = self._db()
        with database.immediate() as connection:
            actor = self._employee_for_session(connection, session_id)
            actor_role = connection.execute(
                "SELECT alias FROM roles WHERE role_id = ?", (actor["role_id"],)
            ).fetchone()
            if actor_role is None or actor_role["alias"] != "delivery-manager":
                raise WorkforceError(
                    "UNAUTHORIZED_ROLE", "Only delivery-manager may initiate a template upgrade"
                )
            organization = connection.execute(
                """
                SELECT organization.*, version.template_id AS current_template_id,
                       version.template_version AS current_template_version,
                       version.template_hash AS current_template_hash,
                       version.snapshot_json AS current_snapshot_json
                FROM project_organization AS project
                JOIN organizations AS organization
                  ON organization.organization_id = project.organization_id
                JOIN organization_versions AS version
                  ON version.organization_id = organization.organization_id
                 AND version.organization_version = organization.current_organization_version
                WHERE project.singleton_id = 1
                """
            ).fetchone()
            if organization is None:
                raise WorkforceError(
                    "ORGANIZATION_NOT_CONFIGURED", "No organization template is configured"
                )
            payload_hash = content_hash(
                {
                    "template_id": template_id,
                    "template_version": template_version,
                    "template_hash": target.template_hash,
                    "request_id": request_id,
                    "source_task_id": source_task_id,
                    "approval_message_ids": approval_message_ids,
                }
            )
            replay = self._replay_organization_command(
                connection,
                scope_id=organization["organization_id"],
                command_id=command_id,
                command_type="ORG_TEMPLATE_UPGRADE",
                payload_hash=payload_hash,
            )
            if replay is not None:
                return replay
            if organization["pending_upgrade_id"] is not None:
                raise WorkforceError(
                    "ORGANIZATION_UPGRADE_IN_PROGRESS", "Another organization upgrade is syncing"
                )
            if organization["status"] != "ACTIVE":
                raise WorkforceError(
                    "ORGANIZATION_NOT_READY",
                    "Every existing organization slot must be ACTIVE before an upgrade",
                )
            if template_id != organization["current_template_id"]:
                raise WorkforceError(
                    "ORGANIZATION_TEMPLATE_CONFLICT", "An organization cannot switch template IDs"
                )
            if template_version <= organization["current_template_version"]:
                raise WorkforceError(
                    "ORGANIZATION_UPGRADE_INVALID_VERSION",
                    "The target template version must be newer than the active version",
                )
            current_snapshot = json.loads(organization["current_snapshot_json"])
            self._validate_organization_upgrade_compatibility(
                current_snapshot=current_snapshot, target_snapshot=target.snapshot
            )
            current_aliases = {role["alias"] for role in current_snapshot["roles"]}
            target_aliases = {role["alias"] for role in target.snapshot["roles"]}
            self._resolve_organization_upgrade_ownership(
                connection,
                organization=organization,
                target_snapshot=target.snapshot,
                added_aliases=target_aliases - current_aliases,
            )
            task = connection.execute(
                "SELECT owner_role_id, status FROM tasks WHERE task_id = ?", (source_task_id,)
            ).fetchone()
            if task is None:
                raise WorkforceError("TASK_NOT_FOUND", f"Unknown upgrade task: {source_task_id}")
            if task["owner_role_id"] != actor["role_id"] or task["status"] == "CANCELLED":
                raise WorkforceError(
                    "UNAUTHORIZED_ROLE", "The upgrade task must be owned by delivery-manager"
                )
            approvals = self._validate_organization_approval_messages(
                connection,
                organization_id=organization["organization_id"],
                approval_kind="TEMPLATE_UPGRADE",
                request_id=request_id,
                source_task_id=source_task_id,
                target_hash=target.template_hash,
                requester_role_id=actor["role_id"],
                requester_employee_id=actor["employee_id"],
                required_approver_aliases={
                    "product-manager", "solution-architect", "compliance-auditor"
                },
                message_ids=approval_message_ids,
                now=now,
            )
            upgrade_id = new_id("upgrade")
            next_organization_version = int(organization["current_organization_version"]) + 1
            connection.execute(
                """
                INSERT INTO organization_versions(
                    organization_id, organization_version, template_id, template_version,
                    template_hash, snapshot_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'STAGED', ?)
                """,
                (
                    organization["organization_id"],
                    next_organization_version,
                    template_id,
                    template_version,
                    target.template_hash,
                    json_dumps(target.snapshot),
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO organization_upgrades(
                    upgrade_id, organization_id, from_organization_version,
                    to_organization_version, template_id, template_version, template_hash,
                    status, request_id, source_task_id, initiated_by_employee_id,
                    approvals_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'SYNCING', ?, ?, ?, ?, ?, ?)
                """,
                (
                    upgrade_id,
                    organization["organization_id"],
                    organization["current_organization_version"],
                    next_organization_version,
                    template_id,
                    template_version,
                    target.template_hash,
                    request_id,
                    source_task_id,
                    actor["employee_id"],
                    json_dumps(approvals),
                    now,
                    now,
                ),
            )
            target_roles = {role["alias"]: role for role in target.snapshot["roles"]}
            incumbent_rows = connection.execute(
                """
                SELECT role.*, slot.slot_id FROM organization_slots AS slot
                JOIN roles AS role ON role.role_id = slot.role_id
                WHERE slot.organization_id = ?
                ORDER BY role.created_at, role.role_id
                """,
                (organization["organization_id"],),
            ).fetchall()
            for role in incumbent_rows:
                target_handbook = self._template_handbook(
                    target_roles[role["alias"]],
                    template_id=template_id,
                    template_version=template_version,
                    template_hash=target.template_hash,
                    organization_role_count=len(target.snapshot["roles"]),
                )
                body_json = json_dumps(target_handbook)
                handbook_hash = content_hash(body_json)
                handbook_version = (
                    role["handbook_version"]
                    if handbook_hash == role["handbook_hash"]
                    else int(role["handbook_version"]) + 1
                )
                file_path = f"handbooks/{role['role_id']}/v{handbook_version}.json"
                connection.execute(
                    """
                    INSERT INTO organization_handbook_staging(
                        upgrade_id, role_id, target_handbook_version, handbook_hash,
                        body_json, file_path, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
                    """,
                    (
                        upgrade_id,
                        role["role_id"],
                        handbook_version,
                        handbook_hash,
                        body_json,
                        file_path,
                        now,
                        now,
                    ),
                )
            connection.execute(
                """
                UPDATE organizations
                SET status = 'UPGRADING', pending_upgrade_id = ?, updated_at = ?
                WHERE organization_id = ? AND status = 'ACTIVE' AND pending_upgrade_id IS NULL
                """,
                (upgrade_id, now, organization["organization_id"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "Organization changed during upgrade staging")
            result = {
                "organization_id": organization["organization_id"],
                "upgrade_id": upgrade_id,
                "template_id": template_id,
                "template_version": template_version,
                "template_hash": target.template_hash,
                "status": "SYNCING",
                "required_confirmations": len(incumbent_rows),
                "confirmed": 0,
                "approved_by": sorted(item["approver_alias"] for item in approvals),
            }
            self._store_organization_command(
                connection,
                scope_id=organization["organization_id"],
                command_id=command_id,
                command_type="ORG_TEMPLATE_UPGRADE",
                payload_hash=payload_hash,
                result=result,
                created_at=now,
            )
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, task_id, details_json, created_at
                ) VALUES (?, 'ORGANIZATION_UPGRADE_STAGED', ?, ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    actor["role_id"],
                    actor["employee_id"],
                    source_task_id,
                    json_dumps(result),
                    now,
                ),
            )
        self.render_views()
        return result

    def _commit_organization_upgrade(
        self,
        connection: sqlite3.Connection,
        *,
        organization: sqlite3.Row,
        upgrade: sqlite3.Row,
        now: str,
    ) -> bool:
        confirmations = connection.execute(
            """
            SELECT staging.*, role.alias, role.active_employee_id, role.routing_epoch,
                   role.handbook_version AS current_handbook_version,
                   role.handbook_hash AS current_handbook_hash,
                   employee.status AS current_employee_status
            FROM organization_handbook_staging AS staging
            JOIN roles AS role ON role.role_id = staging.role_id
            LEFT JOIN employees AS employee ON employee.employee_id = role.active_employee_id
            WHERE staging.upgrade_id = ?
            ORDER BY role.created_at, role.role_id
            """,
            (upgrade["upgrade_id"],),
        ).fetchall()
        if not confirmations or any(
            row["status"] != "CONFIRMED"
            or row["confirmed_employee_id"] != row["active_employee_id"]
            or row["confirmed_routing_epoch"] != row["routing_epoch"]
            or row["current_employee_status"] != "ACTIVE"
            for row in confirmations
        ):
            return False
        version = connection.execute(
            """
            SELECT * FROM organization_versions
            WHERE organization_id = ? AND organization_version = ? AND status = 'STAGED'
            """,
            (organization["organization_id"], upgrade["to_organization_version"]),
        ).fetchone()
        if version is None:
            raise WorkforceError("ORGANIZATION_UPGRADE_CORRUPT", "Staged organization version is missing")
        active_version = connection.execute(
            """
            SELECT template_id, template_version FROM organization_versions
            WHERE organization_id = ? AND organization_version = ? AND status = 'ACTIVE'
            """,
            (organization["organization_id"], organization["current_organization_version"]),
        ).fetchone()
        if active_version is None:
            raise WorkforceError("ORGANIZATION_UPGRADE_CORRUPT", "Active organization version is missing")
        snapshot = json.loads(version["snapshot_json"])
        role_templates = {role["alias"]: role for role in snapshot["roles"]}
        agents_path = self.project_root / "AGENTS.md"
        try:
            agents_state = _file_content_state(agents_path)
            if agents_state[0] and agents_state[1] is None:
                raise OSError("AGENTS.md is not a regular UTF-8 file")
            existing_agents = (
                agents_path.read_bytes().decode("utf-8") if agents_state[0] else ""
            )
            loaded_template = self.template_repository.load(
                version["template_id"], version["template_version"]
            )
            if loaded_template.template_hash != version["template_hash"]:
                raise WorkforceError(
                    "ORGANIZATION_TEMPLATE_DRIFT",
                    "The installed target template changed while the upgrade was awaiting confirmation",
                    details={
                        "expected_hash": version["template_hash"],
                        "observed_hash": loaded_template.template_hash,
                    },
                )
            _merged_agents, agents_hash = merge_shared_policy(
                existing_agents,
                loaded_template,
                expected_previous_hash=organization["agents_section_hash"],
                expected_previous_template_id=active_version["template_id"],
                expected_previous_template_version=active_version["template_version"],
            )
        except OrganizationTemplateError as exc:
            raise self._translate_template_error(exc) from exc
        except (OSError, UnicodeError) as exc:
            raise WorkforceError("AGENTS_POLICY_UNREADABLE", "AGENTS.md could not be read") from exc

        connection.execute(
            """
            INSERT INTO project_settings(key, value_json, updated_at)
            VALUES ('organization_agents_upgrade_state', ?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json,
                                           updated_at = excluded.updated_at
            """,
            (
                json_dumps(
                    {
                        "organization_id": organization["organization_id"],
                        "from_organization_version": organization[
                            "current_organization_version"
                        ],
                        "to_organization_version": upgrade["to_organization_version"],
                        "from_template_id": active_version["template_id"],
                        "from_template_version": active_version["template_version"],
                        "from_agents_section_hash": organization["agents_section_hash"],
                        "to_template_id": version["template_id"],
                        "to_template_version": version["template_version"],
                        "to_agents_section_hash": agents_hash,
                        "base_exists": agents_state[0],
                        "base_sha256": agents_state[1],
                    }
                ),
                now,
            ),
        )

        for row in confirmations:
            if row["handbook_hash"] != row["current_handbook_hash"]:
                connection.execute(
                    """
                    INSERT INTO handbook_versions(
                        role_id, version, body_json, content_hash, file_path, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["role_id"],
                        row["target_handbook_version"],
                        row["body_json"],
                        row["handbook_hash"],
                        row["file_path"],
                        now,
                    ),
                )
                connection.execute(
                    """
                    UPDATE roles SET handbook_version = ?, handbook_hash = ?, updated_at = ?
                    WHERE role_id = ? AND active_employee_id = ? AND routing_epoch = ?
                    """,
                    (
                        row["target_handbook_version"],
                        row["handbook_hash"],
                        now,
                        row["role_id"],
                        row["confirmed_employee_id"],
                        row["confirmed_routing_epoch"],
                    ),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("STALE_EMPLOYEE", "Role changed during handbook cutover")
            connection.execute(
                """
                UPDATE organization_slots
                SET expected_template_version = ?, expected_handbook_hash = ?,
                    row_version = row_version + 1, updated_at = ?
                WHERE organization_id = ? AND role_id = ? AND status = 'ACTIVE'
                """,
                (
                    version["template_version"],
                    row["handbook_hash"],
                    now,
                    organization["organization_id"],
                    row["role_id"],
                ),
            )

        existing_aliases = {row["alias"] for row in confirmations}
        added_roles = [role for role in snapshot["roles"] if role["alias"] not in existing_aliases]
        for role_template in added_roles:
            role_id = new_id("role")
            slot_id = new_id("slot")
            handbook = self._template_handbook(
                role_template,
                template_id=version["template_id"],
                template_version=version["template_version"],
                template_hash=version["template_hash"],
                organization_role_count=len(snapshot["roles"]),
            )
            handbook_body = json_dumps(handbook)
            handbook_hash = content_hash(handbook_body)
            handbook_path = f"handbooks/{role_id}/v1.json"
            connection.execute(
                """
                INSERT INTO roles(
                    role_id, alias, display_name, status, active_employee_id,
                    routing_epoch, work_revision, handbook_version, handbook_hash,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 'PAUSED', NULL, 1, 0, 1, ?, ?, ?)
                """,
                (role_id, role_template["alias"], role_template["display_name"], handbook_hash, now, now),
            )
            connection.execute(
                """
                INSERT INTO handbook_versions(
                    role_id, version, body_json, content_hash, file_path, created_at
                ) VALUES (?, 1, ?, ?, ?, ?)
                """,
                (role_id, handbook_body, handbook_hash, handbook_path, now),
            )
            connection.execute(
                """
                INSERT INTO organization_slots(
                    slot_id, organization_id, alias, role_id, batch_no, status,
                    expected_template_version, expected_handbook_hash,
                    row_version, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'MISSING', ?, ?, 1, ?, ?)
                """,
                (
                    slot_id,
                    organization["organization_id"],
                    role_template["alias"],
                    role_id,
                    role_template["batch"],
                    version["template_version"],
                    handbook_hash,
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO organization_onboarding_jobs(
                    onboarding_job_id, organization_id, slot_id, batch_no,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'BLOCKED', ?, ?)
                """,
                (new_id("job"), organization["organization_id"], slot_id, role_template["batch"], now, now),
            )

        ownership_status = organization["ownership_status"]
        ownership_revision = organization["ownership_revision"]
        target_ownership, current_ownership = self._resolve_organization_upgrade_ownership(
            connection,
            organization=organization,
            target_snapshot=snapshot,
            added_aliases={role["alias"] for role in added_roles},
        )
        target_ownership_hash = content_hash(target_ownership)
        if current_ownership is None or current_ownership["content_hash"] != target_ownership_hash:
            ownership_revision = int(ownership_revision) + 1
            ownership_status = "DRAFT"
            connection.execute(
                """
                INSERT INTO organization_ownership_policies(
                    organization_id, revision, status, body_json, content_hash,
                    approvals_json, created_at
                ) VALUES (?, ?, 'DRAFT', ?, ?, '[]', ?)
                """,
                (
                    organization["organization_id"],
                    ownership_revision,
                    json_dumps(target_ownership),
                    target_ownership_hash,
                    now,
                ),
            )

        connection.execute(
            """
            UPDATE organization_versions SET status = 'SUPERSEDED'
            WHERE organization_id = ? AND organization_version = ? AND status = 'ACTIVE'
            """,
            (organization["organization_id"], organization["current_organization_version"]),
        )
        connection.execute(
            """
            UPDATE organization_versions SET status = 'ACTIVE', activated_at = ?
            WHERE organization_id = ? AND organization_version = ? AND status = 'STAGED'
            """,
            (now, organization["organization_id"], upgrade["to_organization_version"]),
        )
        connection.execute(
            """
            UPDATE organization_handbook_staging SET status = 'COMMITTED', updated_at = ?
            WHERE upgrade_id = ? AND status = 'CONFIRMED'
            """,
            (now, upgrade["upgrade_id"]),
        )
        connection.execute(
            """
            UPDATE organization_upgrades
            SET status = 'COMMITTED', committed_at = ?, updated_at = ?
            WHERE upgrade_id = ? AND status = 'SYNCING'
            """,
            (now, now, upgrade["upgrade_id"]),
        )
        connection.execute(
            """
            UPDATE organizations
            SET status = ?, current_organization_version = ?, pending_upgrade_id = NULL,
                ownership_status = ?, ownership_revision = ?, agents_section_hash = ?, updated_at = ?
            WHERE organization_id = ? AND pending_upgrade_id = ? AND status = 'UPGRADING'
            """,
            (
                "ONBOARDING" if added_roles else "ACTIVE",
                upgrade["to_organization_version"],
                ownership_status,
                ownership_revision,
                agents_hash,
                now,
                organization["organization_id"],
                upgrade["upgrade_id"],
            ),
        )
        if connection.execute("SELECT changes()").fetchone()[0] != 1:
            raise WorkforceError("STALE_EMPLOYEE", "Organization changed during upgrade cutover")
        if added_roles:
            self._unlock_next_organization_batch(
                connection, organization_id=organization["organization_id"], now=now
            )
        return True

    def role_handbook_sync_template(
        self, *, session_id: str, command_id: str
    ) -> dict[str, Any]:
        result = self._role_handbook_sync_template_transaction(
            session_id=session_id, command_id=command_id
        )
        # A committed SQLite cutover is authoritative.  Materialization runs
        # after the transaction and is repeated for a durable command replay.
        self._repair_organization_derived_files()
        self.render_views()
        return result

    def _role_handbook_sync_template_transaction(
        self, *, session_id: str, command_id: str
    ) -> dict[str, Any]:
        command_id = self._normalize_command_id(command_id)
        now = utc_now()
        database = self._db()
        with database.immediate() as connection:
            actor = self._employee_for_session(connection, session_id)
            organization = connection.execute(
                """
                SELECT organization.* FROM project_organization AS project
                JOIN organizations AS organization
                  ON organization.organization_id = project.organization_id
                WHERE project.singleton_id = 1
                """
            ).fetchone()
            if organization is None:
                raise WorkforceError(
                    "ORGANIZATION_NOT_CONFIGURED", "No organization template is configured"
                )
            if organization["pending_upgrade_id"] is None:
                existing = connection.execute(
                    """
                    SELECT command_type, result_json FROM organization_command_results
                    WHERE scope_id = ? AND command_id = ?
                    """,
                    (organization["organization_id"], command_id),
                ).fetchone()
                if existing is not None and existing["command_type"] == "ROLE_HANDBOOK_SYNC":
                    result = json.loads(existing["result_json"])
                    if result.get("employee_id") == actor["employee_id"]:
                        return result
                raise WorkforceError(
                    "ORGANIZATION_UPGRADE_NOT_FOUND", "No organization upgrade is awaiting confirmation"
                )
            upgrade = connection.execute(
                "SELECT * FROM organization_upgrades WHERE upgrade_id = ? AND status = 'SYNCING'",
                (organization["pending_upgrade_id"],),
            ).fetchone()
            if upgrade is None:
                raise WorkforceError("ORGANIZATION_UPGRADE_CORRUPT", "Pending upgrade is missing")
            payload_hash = content_hash(
                {
                    "upgrade_id": upgrade["upgrade_id"],
                    "role_id": actor["role_id"],
                    "employee_id": actor["employee_id"],
                    "routing_epoch": actor["routing_epoch"],
                }
            )
            replay = self._replay_organization_command(
                connection,
                scope_id=organization["organization_id"],
                command_id=command_id,
                command_type="ROLE_HANDBOOK_SYNC",
                payload_hash=payload_hash,
            )
            if replay is not None:
                return replay
            staging = connection.execute(
                """
                SELECT * FROM organization_handbook_staging
                WHERE upgrade_id = ? AND role_id = ?
                """,
                (upgrade["upgrade_id"], actor["role_id"]),
            ).fetchone()
            if staging is None:
                raise WorkforceError(
                    "ORGANIZATION_ROLE_NOT_IN_UPGRADE",
                    "This role is not an incumbent in the pending organization upgrade",
                )
            connection.execute(
                """
                UPDATE organization_handbook_staging
                SET status = 'CONFIRMED', confirmed_employee_id = ?,
                    confirmed_routing_epoch = ?, confirmed_at = ?, updated_at = ?
                WHERE upgrade_id = ? AND role_id = ? AND status IN ('PENDING', 'CONFIRMED')
                """,
                (
                    actor["employee_id"],
                    actor["routing_epoch"],
                    now,
                    now,
                    upgrade["upgrade_id"],
                    actor["role_id"],
                ),
            )
            committed = self._commit_organization_upgrade(
                connection, organization=organization, upgrade=upgrade, now=now
            )
            confirmed = connection.execute(
                """
                SELECT COUNT(*) FROM organization_handbook_staging
                WHERE upgrade_id = ? AND status IN ('CONFIRMED', 'COMMITTED')
                """,
                (upgrade["upgrade_id"],),
            ).fetchone()[0]
            total = connection.execute(
                "SELECT COUNT(*) FROM organization_handbook_staging WHERE upgrade_id = ?",
                (upgrade["upgrade_id"],),
            ).fetchone()[0]
            result = {
                "organization_id": organization["organization_id"],
                "upgrade_id": upgrade["upgrade_id"],
                "role_id": actor["role_id"],
                "employee_id": actor["employee_id"],
                "routing_epoch": actor["routing_epoch"],
                "handbook_version": staging["target_handbook_version"],
                "handbook_hash": staging["handbook_hash"],
                "status": "COMMITTED" if committed else "CONFIRMED",
                "confirmed": confirmed,
                "required_confirmations": total,
                "organization_committed": committed,
            }
            self._store_organization_command(
                connection,
                scope_id=organization["organization_id"],
                command_id=command_id,
                command_type="ROLE_HANDBOOK_SYNC",
                payload_hash=payload_hash,
                result=result,
                created_at=now,
            )
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, details_json, created_at
                ) VALUES (?, 'ORGANIZATION_HANDBOOK_CONFIRMED', ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    actor["role_id"],
                    actor["employee_id"],
                    json_dumps(result),
                    now,
                ),
            )
        return result

    @staticmethod
    def _organization_acceptance(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "organization_id": row["organization_id"],
            "template_id": row["template_id"],
            "template_version": row["template_version"],
            "template_hash": row["template_hash"],
            "slot_id": row["slot_id"],
            "role_id": row["role_id"],
            "handbook_version": row["handbook_version"],
            "handbook_hash": row["handbook_hash"],
            "agents_section_hash": row["agents_section_hash"],
        }

    @staticmethod
    def _organization_slot_for_claim(
        connection: sqlite3.Connection, slot_id: str
    ) -> sqlite3.Row:
        if re.fullmatch(r"slot_[0-9a-f]{32}", slot_id) is None:
            raise WorkforceError("ORGANIZATION_SLOT_NOT_FOUND", f"Unknown organization slot: {slot_id}")
        row = connection.execute(
            """
            SELECT slot.*, slot.status AS slot_status,
                   role.display_name, role.status AS role_status,
                   role.active_employee_id, role.routing_epoch, role.handbook_version,
                   role.handbook_hash, organization.template_id, organization.status AS organization_status,
                   organization.agents_section_hash, version.template_version,
                   version.template_hash, job.onboarding_job_id, job.status AS job_status,
                   job.claim_token_hash, job.candidate_employee_id,
                   job.candidate_session_id, job.ticket_expires_at, job.attempt_count
            FROM organization_slots AS slot
            JOIN roles AS role ON role.role_id = slot.role_id
            JOIN organizations AS organization ON organization.organization_id = slot.organization_id
            JOIN organization_versions AS version
              ON version.organization_id = organization.organization_id
             AND version.organization_version = organization.current_organization_version
            JOIN organization_onboarding_jobs AS job ON job.slot_id = slot.slot_id
            WHERE slot.slot_id = ?
            """,
            (slot_id,),
        ).fetchone()
        if row is None:
            raise WorkforceError("ORGANIZATION_SLOT_NOT_FOUND", f"Unknown organization slot: {slot_id}")
        return row

    @staticmethod
    def _assert_organization_batch_unlocked(
        connection: sqlite3.Connection, row: sqlite3.Row
    ) -> None:
        if row["batch_no"] == 1:
            return
        blocked = connection.execute(
            """
            SELECT COUNT(*)
            FROM organization_slots AS prior
            JOIN roles AS role ON role.role_id = prior.role_id
            LEFT JOIN employees AS employee ON employee.employee_id = role.active_employee_id
            WHERE prior.organization_id = ? AND prior.batch_no < ? AND (
                prior.status != 'ACTIVE' OR role.status != 'ACTIVE'
                OR role.active_employee_id IS NULL OR employee.status != 'ACTIVE'
                OR role.handbook_hash != prior.expected_handbook_hash
            )
            """,
            (row["organization_id"], row["batch_no"]),
        ).fetchone()[0]
        if blocked:
            raise WorkforceError(
                "ORGANIZATION_BATCH_LOCKED",
                "Every earlier onboarding batch must be ACTIVE with matching handbooks",
                details={"slot_id": row["slot_id"], "batch": row["batch_no"]},
            )

    def organization_onboarding_bundle(self, slot_id: str) -> dict[str, Any]:
        """Return non-secret state needed by the durable onboarding coordinator."""

        connection = self._db().connection
        row = self._organization_slot_for_claim(connection, slot_id)
        handbook = connection.execute(
            """
            SELECT file_path FROM handbook_versions
            WHERE role_id = ? AND version = ? AND content_hash = ?
            """,
            (row["role_id"], row["handbook_version"], row["handbook_hash"]),
        ).fetchone()
        candidate = None
        if row["candidate_employee_id"] is not None:
            candidate_row = connection.execute(
                """
                SELECT employee.employee_id, employee.status AS employee_status,
                       session.session_id, session.status AS session_status
                FROM employees AS employee
                LEFT JOIN employee_sessions AS session ON session.employee_id = employee.employee_id
                WHERE employee.employee_id = ?
                ORDER BY session.created_at LIMIT 1
                """,
                (row["candidate_employee_id"],),
            ).fetchone()
            candidate = dict(candidate_row) if candidate_row is not None else None
        return {
            "organization_id": row["organization_id"],
            "slot_id": row["slot_id"],
            "alias": row["alias"],
            "display_name": row["display_name"],
            "batch": row["batch_no"],
            "role_id": row["role_id"],
            "slot_status": row["slot_status"],
            "role_status": row["role_status"],
            "job_status": row["job_status"],
            "candidate": candidate,
            "handbook_path": str(
                self._managed_path(handbook["file_path"], label="handbook")
            ) if handbook is not None else None,
            "acceptance": self._organization_acceptance(row),
        }

    def create_organization_candidate(
        self,
        *,
        slot_id: str,
        session_id: str,
        outbox_lease: dict[str, str] | None,
    ) -> dict[str, Any]:
        """Prebind one fresh App Server root task to a vacant organization slot."""

        if outbox_lease is None:
            raise WorkforceError(
                "UNAUTHORIZED_ORGANIZATION_ONBOARDING",
                "Only the leased organization coordinator may create an automatic candidate",
            )
        if not isinstance(session_id, str) or not session_id.strip():
            raise WorkforceError("IDENTITY_REQUIRED", "A fresh root task identity is required")
        database = self._db()
        now = utc_now()
        employee_id = new_id("emp")
        claim_token = new_id("claim")
        session_capability = new_id("session")
        ticket_expires_at = utc_after(600)
        with database.immediate() as connection:
            self._assert_outbox_lease(
                connection,
                outbox_lease,
                expected_action_type="ONBOARD_ROLE_SLOT",
                expected_aggregate_id=slot_id,
                expected_payload={"slot_id": slot_id},
            )
            if connection.execute(
                "SELECT 1 FROM employee_sessions WHERE session_id = ?", (session_id,)
            ).fetchone() is not None:
                raise WorkforceError("SESSION_ALREADY_BOUND", "The App Server task is already bound")
            row = self._organization_slot_for_claim(connection, slot_id)
            self._assert_organization_batch_unlocked(connection, row)
            if not (
                row["slot_status"] == "MISSING"
                and row["role_status"] == "PAUSED"
                and row["active_employee_id"] is None
                and row["job_status"] == "PENDING"
            ):
                raise WorkforceError(
                    "ORGANIZATION_SLOT_NOT_AVAILABLE",
                    "The automatic onboarding slot is not vacant and pending",
                    retryable=row["job_status"] == "PROVISIONING",
                )
            attempt_no = int(row["attempt_count"]) + 1
            connection.execute(
                """
                INSERT INTO employees(
                    employee_id, role_id, generation_no, attempt_no, kind, status,
                    routing_epoch, compaction_count, created_at, updated_at
                ) VALUES (?, ?, 1, ?, 'ROOT', 'PROVISIONING', ?, 0, ?, ?)
                """,
                (employee_id, row["role_id"], attempt_no, row["routing_epoch"], now, now),
            )
            connection.execute(
                """
                INSERT INTO employee_sessions(
                    session_id, employee_id, endpoint_kind, status,
                    claim_token_hash, session_capability_hash, created_at, updated_at
                ) VALUES (?, ?, 'ROOT', 'STARTING', ?, ?, ?, ?)
                """,
                (
                    session_id,
                    employee_id,
                    content_hash(claim_token),
                    content_hash(session_capability),
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE organization_slots
                SET status = 'PROVISIONING', row_version = row_version + 1, updated_at = ?
                WHERE slot_id = ? AND status = 'MISSING' AND row_version = ?
                """,
                (now, slot_id, row["row_version"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError(
                    "ORGANIZATION_ONBOARDING_IN_PROGRESS", "The slot was claimed concurrently"
                )
            connection.execute(
                """
                UPDATE organization_onboarding_jobs
                SET status = 'PROVISIONING', claim_token_hash = ?,
                    candidate_employee_id = ?, candidate_session_id = ?,
                    attempt_count = ?, ticket_expires_at = ?, last_error_json = NULL,
                    updated_at = ?
                WHERE onboarding_job_id = ? AND status = 'PENDING'
                """,
                (
                    content_hash(claim_token),
                    employee_id,
                    session_id,
                    attempt_no,
                    ticket_expires_at,
                    now,
                    row["onboarding_job_id"],
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_LEASE", "The onboarding job changed concurrently")
            acceptance = self._organization_acceptance(row)
        return {
            "organization_id": row["organization_id"],
            "slot_id": slot_id,
            "role_id": row["role_id"],
            "alias": row["alias"],
            "batch": row["batch_no"],
            "employee_id": employee_id,
            "session_id": session_id,
            "claim_token": claim_token,
            "session_capability": session_capability,
            "acceptance": acceptance,
            "expires_at": ticket_expires_at,
        }

    def issue_organization_candidate_credentials(
        self,
        *,
        slot_id: str,
        session_id: str,
        outbox_lease: dict[str, str] | None,
    ) -> dict[str, str]:
        """Rotate response-loss-safe credentials for the current automatic candidate."""

        if outbox_lease is None:
            raise WorkforceError(
                "UNAUTHORIZED_CAPABILITY_ISSUANCE",
                "Only the leased organization coordinator may reissue candidate credentials",
            )
        claim_token = new_id("claim")
        session_capability = new_id("session")
        expires_at = utc_after(600)
        now = utc_now()
        with self._db().immediate() as connection:
            self._assert_outbox_lease(
                connection,
                outbox_lease,
                expected_action_type="ONBOARD_ROLE_SLOT",
                expected_aggregate_id=slot_id,
                expected_payload={"slot_id": slot_id},
            )
            row = self._organization_slot_for_claim(connection, slot_id)
            if not (
                row["slot_status"] == "PROVISIONING"
                and row["job_status"] == "PROVISIONING"
                and row["candidate_session_id"] == session_id
            ):
                raise WorkforceError("STALE_EMPLOYEE", "The onboarding candidate is no longer current")
            connection.execute(
                """
                UPDATE employee_sessions
                SET claim_token_hash = ?, session_capability_hash = ?, updated_at = ?
                WHERE session_id = ? AND employee_id = ? AND status = 'STARTING'
                """,
                (
                    content_hash(claim_token),
                    content_hash(session_capability),
                    now,
                    session_id,
                    row["candidate_employee_id"],
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "The onboarding candidate is no longer current")
            connection.execute(
                """
                UPDATE organization_onboarding_jobs
                SET claim_token_hash = ?, ticket_expires_at = ?, updated_at = ?
                WHERE onboarding_job_id = ? AND status = 'PROVISIONING'
                """,
                (content_hash(claim_token), expires_at, now, row["onboarding_job_id"]),
            )
        return {
            "claim_token": claim_token,
            "session_capability": session_capability,
            "expires_at": expires_at,
        }

    def fail_organization_candidate(
        self,
        *,
        slot_id: str,
        employee_id: str,
        reason: str,
        outbox_lease: dict[str, str] | None,
    ) -> dict[str, Any]:
        if outbox_lease is None:
            raise WorkforceError(
                "UNAUTHORIZED_ORGANIZATION_ONBOARDING",
                "Only the leased organization coordinator may fail a candidate",
            )
        now = utc_now()
        with self._db().immediate() as connection:
            self._assert_outbox_lease(
                connection,
                outbox_lease,
                expected_action_type="ONBOARD_ROLE_SLOT",
                expected_aggregate_id=slot_id,
                expected_payload={"slot_id": slot_id},
            )
            row = self._organization_slot_for_claim(connection, slot_id)
            candidate = connection.execute(
                """
                SELECT employee.*, session.session_id, session.status AS session_status
                FROM employees AS employee
                JOIN employee_sessions AS session ON session.employee_id = employee.employee_id
                WHERE employee.employee_id = ?
                ORDER BY session.created_at LIMIT 1
                """,
                (employee_id,),
            ).fetchone()
            if candidate is None or candidate["role_id"] != row["role_id"]:
                raise WorkforceError("INVALID_SUCCESSOR", "Employee is not this slot's candidate")
            if row["candidate_employee_id"] != employee_id:
                raise WorkforceError("STALE_EMPLOYEE", "The slot candidate changed concurrently")
            if candidate["status"] == "PROVISIONING":
                connection.execute(
                    "UPDATE employees SET status = 'FAILED', updated_at = ? WHERE employee_id = ? AND status = 'PROVISIONING'",
                    (now, employee_id),
                )
                connection.execute(
                    "UPDATE employee_sessions SET status = 'FAILED', claim_token_hash = NULL, session_capability_hash = NULL, updated_at = ? WHERE employee_id = ? AND status = 'STARTING'",
                    (now, employee_id),
                )
            connection.execute(
                """
                UPDATE organization_slots
                SET status = 'MISSING', current_employee_id = NULL,
                    row_version = row_version + 1, updated_at = ?
                WHERE slot_id = ? AND status = 'PROVISIONING'
                  AND current_employee_id IS NULL AND row_version = ?
                """,
                (now, slot_id, row["row_version"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "The organization slot changed concurrently")
            connection.execute(
                """
                UPDATE organization_onboarding_jobs
                SET status = 'PENDING', claim_token_hash = NULL,
                    candidate_employee_id = NULL, candidate_session_id = NULL,
                    ticket_expires_at = NULL, last_error_json = ?, updated_at = ?
                WHERE onboarding_job_id = ? AND status = 'PROVISIONING'
                """,
                (json_dumps({"reason": reason[:2000]}), now, row["onboarding_job_id"]),
            )
            self._enqueue_candidate_archive(
                connection,
                rotation_id=f"organization:{slot_id}",
                employee_id=employee_id,
                thread_id=candidate["session_id"],
                reason=reason[:2000],
                now=now,
            )
            return {
                "slot_id": slot_id,
                "employee_id": employee_id,
                "session_id": candidate["session_id"],
                "status": "FAILED",
            }

    def organization_onboarding_ticket(
        self,
        *,
        slot_id: str,
        command_id: str,
        issuer_session_id: str,
        issuer_session_capability: str | None,
        target_session_id: str,
    ) -> dict[str, Any]:
        database = self._db()
        command_id = self._normalize_command_id(command_id)
        if not isinstance(issuer_session_id, str) or not issuer_session_id.strip():
            raise WorkforceError("IDENTITY_REQUIRED", "The organization controller identity is required")
        if not isinstance(issuer_session_capability, str) or not issuer_session_capability.strip():
            raise WorkforceError(
                "SESSION_CAPABILITY_REQUIRED",
                "The ticket issuer session capability is required",
            )
        if not isinstance(target_session_id, str) or not target_session_id.strip():
            raise WorkforceError("IDENTITY_REQUIRED", "A fresh target root task identity is required")
        if issuer_session_id == target_session_id:
            raise WorkforceError(
                "ORGANIZATION_CONTROLLER_REQUIRED",
                "The controller must issue the ticket to a separate fresh root task",
            )
        now = utc_now()
        payload = {
            "slot_id": slot_id,
            "issuer_session_id": issuer_session_id,
            "target_session_id": target_session_id,
        }
        payload_digest = content_hash(payload)
        with database.immediate() as connection:
            pointer = connection.execute(
                "SELECT organization_id FROM project_organization WHERE singleton_id = 1"
            ).fetchone()
            if pointer is None:
                raise WorkforceError("ORGANIZATION_NOT_CONFIGURED", "No organization template is configured")
            controller = connection.execute(
                "SELECT value_json FROM project_settings WHERE key = 'organization_controller_session_id'"
            ).fetchone()
            controller_session_id = json.loads(controller["value_json"]) if controller else None
            supplied_capability_hash = content_hash(issuer_session_capability)
            if issuer_session_id == controller_session_id:
                controller_capability = connection.execute(
                    "SELECT value_json FROM project_settings WHERE key = 'organization_controller_session_capability_hash'"
                ).fetchone()
                expected_capability_hash = (
                    json.loads(controller_capability["value_json"])
                    if controller_capability is not None
                    else None
                )
                if not isinstance(expected_capability_hash, str) or not hmac.compare_digest(
                    expected_capability_hash, supplied_capability_hash
                ):
                    raise WorkforceError(
                        "INVALID_SESSION_CAPABILITY",
                        "The bootstrap controller identity and capability do not match",
                    )
            else:
                try:
                    issuer = self._employee_for_session(connection, issuer_session_id)
                except WorkforceError as exc:
                    if exc.code == "UNBOUND_SESSION":
                        raise WorkforceError(
                            "ORGANIZATION_CONTROLLER_REQUIRED",
                            "Only the bootstrap controller or current delivery-manager may issue manual tickets",
                        ) from exc
                    raise
                issuer_role = connection.execute(
                    "SELECT alias FROM roles WHERE role_id = ?", (issuer["role_id"],)
                ).fetchone()
                if issuer_role is None or issuer_role["alias"].casefold() != "delivery-manager":
                    raise WorkforceError(
                        "ORGANIZATION_CONTROLLER_REQUIRED",
                        "Only the bootstrap controller or current delivery-manager may issue manual tickets",
                    )
                issuer_session = connection.execute(
                    "SELECT session_capability_hash FROM employee_sessions WHERE session_id = ? AND employee_id = ? AND status = 'ACTIVE'",
                    (issuer_session_id, issuer["employee_id"]),
                ).fetchone()
                if (
                    issuer_session is None
                    or not isinstance(issuer_session["session_capability_hash"], str)
                    or not hmac.compare_digest(
                        issuer_session["session_capability_hash"], supplied_capability_hash
                    )
                ):
                    raise WorkforceError(
                        "INVALID_SESSION_CAPABILITY",
                        "The delivery-manager identity and capability do not match",
                    )
                self._consume_hook_session_capability(
                    connection,
                    session_id=issuer_session_id,
                    session_capability_hash=supplied_capability_hash,
                    employee_id=issuer["employee_id"],
                    role_id=issuer["role_id"],
                    now=now,
                )
            if issuer_session_id == target_session_id:
                raise WorkforceError(
                    "ORGANIZATION_CONTROLLER_REQUIRED",
                    "The ticket issuer must use a separate fresh target root task",
                )
            replay = self._replay_organization_command(
                connection,
                scope_id=pointer["organization_id"],
                command_id=command_id,
                command_type="ORG_ONBOARDING_TICKET",
                payload_hash=payload_digest,
            )
            if replay is not None:
                row = self._organization_slot_for_claim(connection, slot_id)
                if not (
                    row["slot_status"] == "PROVISIONING"
                    and row["job_status"] == "PROVISIONING"
                    and row["candidate_session_id"] == target_session_id
                    and row["candidate_employee_id"] == replay.get("employee_id")
                ):
                    raise WorkforceError(
                        "ONE_TIME_TICKET_ALREADY_USED",
                        "The one-time onboarding ticket is no longer reissuable",
                    )
                claim_token = new_id("claim")
                session_capability = new_id("session")
                ticket_expires_at = utc_after(1800)
                connection.execute(
                    """
                    UPDATE employee_sessions
                    SET claim_token_hash = ?, session_capability_hash = ?, updated_at = ?
                    WHERE session_id = ? AND employee_id = ? AND status = 'STARTING'
                    """,
                    (
                        content_hash(claim_token),
                        content_hash(session_capability),
                        now,
                        target_session_id,
                        row["candidate_employee_id"],
                    ),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError("STALE_EMPLOYEE", "The ticket candidate is no longer current")
                connection.execute(
                    """
                    UPDATE organization_onboarding_jobs
                    SET claim_token_hash = ?, ticket_expires_at = ?, updated_at = ?
                    WHERE onboarding_job_id = ? AND status = 'PROVISIONING'
                    """,
                    (
                        content_hash(claim_token),
                        ticket_expires_at,
                        now,
                        row["onboarding_job_id"],
                    ),
                )
                return {
                    **replay,
                    "claim_token": claim_token,
                    "session_capability": session_capability,
                    "expires_at": ticket_expires_at,
                }
            if connection.execute(
                "SELECT 1 FROM employee_sessions WHERE session_id = ?", (target_session_id,)
            ).fetchone() is not None:
                raise WorkforceError(
                    "SESSION_ALREADY_BOUND", "A manual onboarding ticket requires an unbound root task"
                )
            row = self._organization_slot_for_claim(connection, slot_id)
            self._assert_organization_batch_unlocked(connection, row)
            mode_row = connection.execute(
                "SELECT value_json FROM project_settings WHERE key = 'mode'"
            ).fetchone()
            gate_row = connection.execute(
                "SELECT value_json FROM project_settings WHERE key = 'auto_gate'"
            ).fetchone()
            mode = json.loads(mode_row["value_json"]) if mode_row else "fallback"
            auto_gate = json.loads(gate_row["value_json"]) if gate_row else "UNVERIFIED"
            if mode == "auto" and auto_gate == "READY":
                raise WorkforceError(
                    "MANUAL_ONBOARDING_DISABLED",
                    "Manual tickets are disabled while automatic onboarding is healthy",
                )
            if row["slot_status"] == "ACTIVE" or row["role_status"] == "ACTIVE":
                raise WorkforceError(
                    "ORGANIZATION_SLOT_ALREADY_ACTIVE", "This organization slot is already active"
                )
            if row["slot_status"] == "PROVISIONING" or row["job_status"] == "PROVISIONING":
                raise WorkforceError(
                    "ORGANIZATION_ONBOARDING_IN_PROGRESS",
                    "Another root task already holds the onboarding ticket for this slot",
                )
            if not (
                row["slot_status"] == "MISSING"
                and row["role_status"] == "PAUSED"
                and row["active_employee_id"] is None
                and row["job_status"] in {"WAITING_MANUAL", "PENDING", "BLOCKED", "FAILED"}
            ):
                raise WorkforceError(
                    "ORGANIZATION_SLOT_NOT_AVAILABLE", "This organization slot cannot issue a ticket"
                )

            employee_id = new_id("emp")
            claim_token = new_id("claim")
            session_capability = new_id("session")
            attempt_no = int(row["attempt_count"]) + 1
            ticket_expires_at = utc_after(1800)
            connection.execute(
                """
                INSERT INTO employees(
                    employee_id, role_id, generation_no, attempt_no, kind, status,
                    routing_epoch, compaction_count, created_at, updated_at
                ) VALUES (?, ?, 1, ?, 'ROOT', 'PROVISIONING', ?, 0, ?, ?)
                """,
                (
                    employee_id,
                    row["role_id"],
                    attempt_no,
                    row["routing_epoch"],
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                INSERT INTO employee_sessions(
                    session_id, employee_id, endpoint_kind, status,
                    claim_token_hash, session_capability_hash, created_at, updated_at
                ) VALUES (?, ?, 'ROOT', 'STARTING', ?, ?, ?, ?)
                """,
                (
                    target_session_id,
                    employee_id,
                    content_hash(claim_token),
                    content_hash(session_capability),
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE organization_slots
                SET status = 'PROVISIONING', row_version = row_version + 1, updated_at = ?
                WHERE slot_id = ? AND status = 'MISSING' AND row_version = ?
                """,
                (now, slot_id, row["row_version"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError(
                    "ORGANIZATION_ONBOARDING_IN_PROGRESS", "The slot was claimed concurrently"
                )
            connection.execute(
                """
                UPDATE organization_onboarding_jobs
                SET status = 'PROVISIONING', claim_token_hash = ?,
                    candidate_employee_id = ?, candidate_session_id = ?,
                    attempt_count = ?, ticket_expires_at = ?, last_error_json = NULL,
                    updated_at = ?
                WHERE onboarding_job_id = ?
                """,
                (
                    content_hash(claim_token),
                    employee_id,
                    target_session_id,
                    attempt_no,
                    ticket_expires_at,
                    now,
                    row["onboarding_job_id"],
                ),
            )
            acceptance = self._organization_acceptance(row)
            persisted_result = {
                "organization_id": row["organization_id"],
                "slot_id": slot_id,
                "role_id": row["role_id"],
                "employee_id": employee_id,
                "acceptance": acceptance,
                "expires_at": ticket_expires_at,
            }
            self._store_organization_command(
                connection,
                scope_id=row["organization_id"],
                command_id=command_id,
                command_type="ORG_ONBOARDING_TICKET",
                payload_hash=payload_digest,
                result=persisted_result,
                created_at=now,
            )
            connection.execute(
                """
                UPDATE outbox_actions SET status = 'DONE', updated_at = ?
                WHERE action_type = 'ONBOARD_ROLE_SLOT' AND aggregate_id = ?
                  AND status = 'PENDING'
                """,
                (now, slot_id),
            )
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, details_json, created_at
                ) VALUES (?, 'ORGANIZATION_TICKET_ISSUED', ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    row["role_id"],
                    employee_id,
                    json_dumps({"slot_id": slot_id, "command_id": command_id}),
                    now,
                ),
            )
        self.render_views()
        return {
            **persisted_result,
            "claim_token": claim_token,
            "session_capability": session_capability,
        }

    def _unlock_next_organization_batch(
        self, connection: sqlite3.Connection, *, organization_id: str, now: str
    ) -> None:
        incomplete = connection.execute(
            """
            SELECT slot.batch_no
            FROM organization_slots AS slot
            JOIN roles AS role ON role.role_id = slot.role_id
            LEFT JOIN employees AS employee ON employee.employee_id = role.active_employee_id
            WHERE slot.organization_id = ? AND (
                slot.status != 'ACTIVE' OR role.status != 'ACTIVE'
                OR role.active_employee_id IS NULL OR employee.status != 'ACTIVE'
                OR role.handbook_hash != slot.expected_handbook_hash
            )
            ORDER BY slot.batch_no LIMIT 1
            """,
            (organization_id,),
        ).fetchone()
        if incomplete is None:
            connection.execute(
                "UPDATE organizations SET status = 'ACTIVE', updated_at = ? WHERE organization_id = ?",
                (now, organization_id),
            )
            return
        next_batch = incomplete["batch_no"]
        prior_incomplete = connection.execute(
            """
            SELECT COUNT(*) FROM organization_slots
            WHERE organization_id = ? AND batch_no < ? AND status != 'ACTIVE'
            """,
            (organization_id, next_batch),
        ).fetchone()[0]
        if prior_incomplete:
            return
        mode_row = connection.execute(
            "SELECT value_json FROM project_settings WHERE key = 'mode'"
        ).fetchone()
        mode = json.loads(mode_row["value_json"]) if mode_row else "fallback"
        if mode != "auto":
            return
        gate_row = connection.execute(
            "SELECT value_json FROM project_settings WHERE key = 'auto_gate'"
        ).fetchone()
        auto_gate = json.loads(gate_row["value_json"]) if gate_row else "UNVERIFIED"
        if auto_gate != "READY":
            return
        jobs = connection.execute(
            """
            SELECT job.onboarding_job_id, job.slot_id
            FROM organization_onboarding_jobs AS job
            WHERE job.organization_id = ? AND job.batch_no = ? AND job.status = 'BLOCKED'
            ORDER BY job.created_at, job.slot_id
            """,
            (organization_id, next_batch),
        ).fetchall()
        for job in jobs:
            connection.execute(
                """
                UPDATE organization_onboarding_jobs SET status = 'PENDING', updated_at = ?
                WHERE onboarding_job_id = ? AND status = 'BLOCKED'
                """,
                (now, job["onboarding_job_id"]),
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO outbox_actions(
                    action_id, action_type, aggregate_id, idempotency_key,
                    payload_json, status, available_at, created_at, updated_at
                ) VALUES (?, 'ONBOARD_ROLE_SLOT', ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (
                    new_id("action"),
                    job["slot_id"],
                    f"organization-onboard:{job['slot_id']}",
                    json_dumps(
                        {
                            "organization_id": organization_id,
                            "slot_id": job["slot_id"],
                            "onboarding_job_id": job["onboarding_job_id"],
                        }
                    ),
                    now,
                    now,
                    now,
                ),
            )

    def _reclaim_expired_organization_candidates(
        self, connection: sqlite3.Connection, *, now: str
    ) -> list[str]:
        settings = {
            row["key"]: json.loads(row["value_json"])
            for row in connection.execute(
                "SELECT key, value_json FROM project_settings WHERE key IN ('mode', 'auto_gate')"
            ).fetchall()
        }
        automatic_retry = settings.get("mode") == "auto" and settings.get("auto_gate") == "READY"
        next_job_status = "PENDING" if automatic_retry else "WAITING_MANUAL"
        expired = connection.execute(
            """
            SELECT job.onboarding_job_id, job.organization_id, job.slot_id,
                   job.candidate_employee_id, job.candidate_session_id,
                   job.ticket_expires_at, slot.role_id, slot.row_version
            FROM organization_onboarding_jobs AS job
            JOIN organization_slots AS slot ON slot.slot_id = job.slot_id
            WHERE job.status = 'PROVISIONING'
              AND job.ticket_expires_at IS NOT NULL
              AND job.ticket_expires_at <= ?
              AND slot.status = 'PROVISIONING'
            ORDER BY job.ticket_expires_at, job.slot_id
            """,
            (now,),
        ).fetchall()
        reclaimed: list[str] = []
        for candidate in expired:
            employee_id = candidate["candidate_employee_id"]
            session_id = candidate["candidate_session_id"]
            if employee_id is not None:
                connection.execute(
                    """
                    UPDATE employees SET status = 'FAILED', updated_at = ?
                    WHERE employee_id = ? AND role_id = ? AND status = 'PROVISIONING'
                    """,
                    (now, employee_id, candidate["role_id"]),
                )
                connection.execute(
                    """
                    UPDATE employee_sessions
                    SET status = 'FAILED', claim_token_hash = NULL,
                        session_capability_hash = NULL, lease_until = NULL, updated_at = ?
                    WHERE employee_id = ? AND session_id = ? AND status = 'STARTING'
                    """,
                    (now, employee_id, session_id),
                )
            connection.execute(
                """
                UPDATE organization_slots
                SET status = 'MISSING', current_employee_id = NULL,
                    row_version = row_version + 1, updated_at = ?
                WHERE slot_id = ? AND status = 'PROVISIONING' AND row_version = ?
                """,
                (now, candidate["slot_id"], candidate["row_version"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                continue
            failure = {
                "code": "ORGANIZATION_TICKET_EXPIRED",
                "reason": "The onboarding candidate did not claim before its ticket expired",
                "employee_id": employee_id,
                "session_id": session_id,
                "expired_at": candidate["ticket_expires_at"],
            }
            connection.execute(
                """
                UPDATE organization_onboarding_jobs
                SET status = ?, claim_token_hash = NULL,
                    candidate_employee_id = NULL, candidate_session_id = NULL,
                    ticket_expires_at = NULL, last_error_json = ?, updated_at = ?
                WHERE onboarding_job_id = ? AND status = 'PROVISIONING'
                  AND candidate_employee_id IS ? AND candidate_session_id IS ?
                """,
                (
                    next_job_status,
                    json_dumps(failure),
                    now,
                    candidate["onboarding_job_id"],
                    employee_id,
                    session_id,
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError(
                    "STALE_EMPLOYEE", "The expired organization candidate changed concurrently"
                )
            if automatic_retry:
                connection.execute(
                    """
                    UPDATE outbox_actions
                    SET status = 'PENDING', lease_token = NULL, lease_until = NULL,
                        available_at = ?, last_error_json = NULL, updated_at = ?
                    WHERE action_type = 'ONBOARD_ROLE_SLOT' AND aggregate_id = ?
                    """,
                    (now, now, candidate["slot_id"]),
                )
                if connection.execute("SELECT changes()").fetchone()[0] == 0:
                    connection.execute(
                        """
                        INSERT INTO outbox_actions(
                            action_id, action_type, aggregate_id, idempotency_key,
                            payload_json, status, available_at, created_at, updated_at
                        ) VALUES (?, 'ONBOARD_ROLE_SLOT', ?, ?, ?, 'PENDING', ?, ?, ?)
                        """,
                        (
                            new_id("action"),
                            candidate["slot_id"],
                            f"organization-onboard:{candidate['slot_id']}",
                            json_dumps(
                                {
                                    "organization_id": candidate["organization_id"],
                                    "slot_id": candidate["slot_id"],
                                    "onboarding_job_id": candidate["onboarding_job_id"],
                                }
                            ),
                            now,
                            now,
                            now,
                        ),
                    )
            else:
                connection.execute(
                    """
                    UPDATE outbox_actions
                    SET status = 'DONE', lease_token = NULL, lease_until = NULL, updated_at = ?
                    WHERE action_type = 'ONBOARD_ROLE_SLOT' AND aggregate_id = ?
                    """,
                    (now, candidate["slot_id"]),
                )
            if employee_id is not None and session_id is not None:
                self._enqueue_candidate_archive(
                    connection,
                    rotation_id=f"organization:{candidate['slot_id']}",
                    employee_id=employee_id,
                    thread_id=session_id,
                    reason=failure["reason"],
                    now=now,
                )
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, details_json, created_at
                ) VALUES (?, 'ORGANIZATION_TICKET_RECLAIMED', ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    candidate["role_id"],
                    employee_id,
                    json_dumps(
                        {
                            "slot_id": candidate["slot_id"],
                            "next_job_status": next_job_status,
                            "expired_at": candidate["ticket_expires_at"],
                        }
                    ),
                    now,
                ),
            )
            reclaimed.append(candidate["slot_id"])
        return reclaimed

    def claim_template_role(
        self,
        *,
        slot_id: str,
        session_id: str,
        claim_token: str,
        session_capability: str,
        acceptance: dict[str, Any],
        command_id: str,
    ) -> dict[str, Any]:
        database = self._db()
        command_id = self._normalize_command_id(command_id)
        for label, value in (
            ("session_id", session_id),
            ("claim_token", claim_token),
            ("session_capability", session_capability),
        ):
            if not isinstance(value, str) or not value:
                raise WorkforceError(f"INVALID_{label.upper()}", f"{label} is required")
        if not isinstance(acceptance, dict):
            raise WorkforceError("ORGANIZATION_CLAIM_MISMATCH", "acceptance must be an object")
        now = utc_now()
        payload_digest = content_hash(
            {
                "slot_id": slot_id,
                "session_id": session_id,
                "claim_token_hash": content_hash(claim_token),
                "session_capability_hash": content_hash(session_capability),
                "acceptance": acceptance,
            }
        )
        with database.immediate() as connection:
            row = self._organization_slot_for_claim(connection, slot_id)
            if row["candidate_session_id"] != session_id:
                raise WorkforceError(
                    "ORGANIZATION_CLAIM_SESSION_MISMATCH",
                    "The ticket is bound to a different root task",
                )
            session = connection.execute(
                """
                SELECT session.status AS session_status, session.claim_token_hash,
                       session.session_capability_hash, employee.status AS employee_status,
                       employee.employee_id, employee.generation_no, employee.routing_epoch
                FROM employee_sessions AS session
                JOIN employees AS employee ON employee.employee_id = session.employee_id
                WHERE session.session_id = ? AND employee.employee_id = ?
                """,
                (session_id, row["candidate_employee_id"]),
            ).fetchone()
            if session is None:
                raise WorkforceError("ORGANIZATION_CLAIM_SESSION_MISMATCH", "The ticket session is missing")
            if not hmac.compare_digest(
                session["session_capability_hash"] or "", content_hash(session_capability)
            ):
                raise WorkforceError(
                    "INVALID_SESSION_CAPABILITY", "The onboarding session capability is invalid"
                )
            replay = self._replay_organization_command(
                connection,
                scope_id=row["organization_id"],
                command_id=command_id,
                command_type="ROLE_TEMPLATE_CLAIM",
                payload_hash=payload_digest,
            )
            current_active = (
                session["employee_status"] == "ACTIVE"
                and session["session_status"] == "ACTIVE"
                and row["slot_status"] == "ACTIVE"
                and row["role_status"] == "ACTIVE"
                and row["active_employee_id"] == session["employee_id"]
                and session["routing_epoch"] == row["routing_epoch"]
            )
            if replay is not None:
                if not current_active:
                    raise WorkforceError("STALE_EMPLOYEE", "The claiming employee is no longer current")
                return replay
            supplied_claim_hash = content_hash(claim_token)
            expected_claim_hash = row["claim_token_hash"] or session["claim_token_hash"] or ""
            if not hmac.compare_digest(expected_claim_hash, supplied_claim_hash):
                raise WorkforceError("INVALID_CLAIM_TOKEN", "The onboarding claim token is invalid")
            if row["ticket_expires_at"] is not None and row["ticket_expires_at"] <= now:
                raise WorkforceError("ORGANIZATION_TICKET_EXPIRED", "The onboarding ticket expired")
            expected_acceptance = self._organization_acceptance(row)
            if acceptance != expected_acceptance:
                raise WorkforceError(
                    "ORGANIZATION_CLAIM_MISMATCH",
                    "The organization template or handbook acceptance does not match",
                    details={"expected": expected_acceptance},
                )
            if not (
                session["employee_status"] == "PROVISIONING"
                and session["session_status"] == "STARTING"
                and row["slot_status"] == "PROVISIONING"
                and row["job_status"] == "PROVISIONING"
                and row["role_status"] == "PAUSED"
                and row["active_employee_id"] is None
            ):
                raise WorkforceError(
                    "ORGANIZATION_SLOT_ALREADY_ACTIVE" if current_active else "ORGANIZATION_SLOT_NOT_AVAILABLE",
                    "The organization slot cannot be activated from its current state",
                )
            employee_id = session["employee_id"]
            connection.execute(
                """
                UPDATE employees SET status = 'ACTIVE', started_at = ?, updated_at = ?
                WHERE employee_id = ? AND status = 'PROVISIONING' AND routing_epoch = ?
                """,
                (now, now, employee_id, row["routing_epoch"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "The onboarding employee changed concurrently")
            connection.execute(
                """
                UPDATE employee_sessions SET status = 'ACTIVE', claim_token_hash = NULL, updated_at = ?
                WHERE session_id = ? AND employee_id = ? AND status = 'STARTING'
                """,
                (now, session_id, employee_id),
            )
            connection.execute(
                """
                UPDATE roles SET status = 'ACTIVE', active_employee_id = ?, updated_at = ?
                WHERE role_id = ? AND status = 'PAUSED' AND active_employee_id IS NULL
                  AND routing_epoch = ? AND handbook_hash = ?
                """,
                (
                    employee_id,
                    now,
                    row["role_id"],
                    row["routing_epoch"],
                    row["expected_handbook_hash"],
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "The organization role changed concurrently")
            connection.execute(
                """
                UPDATE organization_slots
                SET status = 'ACTIVE', current_employee_id = ?, row_version = row_version + 1,
                    updated_at = ?
                WHERE slot_id = ? AND status = 'PROVISIONING' AND row_version = ?
                """,
                (employee_id, now, slot_id, row["row_version"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError("STALE_EMPLOYEE", "The organization slot changed concurrently")
            connection.execute(
                """
                UPDATE organization_onboarding_jobs
                SET status = 'ACTIVE', claim_token_hash = NULL, ticket_expires_at = NULL,
                    updated_at = ?
                WHERE onboarding_job_id = ? AND status = 'PROVISIONING'
                  AND candidate_employee_id = ? AND candidate_session_id = ?
                """,
                (now, row["onboarding_job_id"], employee_id, session_id),
            )
            result = {
                "organization_id": row["organization_id"],
                "slot_id": slot_id,
                "role_id": row["role_id"],
                "employee_id": employee_id,
                "generation_no": session["generation_no"],
                "routing_epoch": session["routing_epoch"],
                "status": "ACTIVE",
                "acceptance": expected_acceptance,
            }
            self._store_organization_command(
                connection,
                scope_id=row["organization_id"],
                command_id=command_id,
                command_type="ROLE_TEMPLATE_CLAIM",
                payload_hash=payload_digest,
                result=result,
                created_at=now,
            )
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, details_json, created_at
                ) VALUES (?, 'ORGANIZATION_SLOT_ACTIVATED', ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    row["role_id"],
                    employee_id,
                    json_dumps({"slot_id": slot_id, "command_id": command_id}),
                    now,
                ),
            )
            self._unlock_next_organization_batch(
                connection, organization_id=row["organization_id"], now=now
            )
        self.render_views()
        return result

    def register_role(
        self,
        *,
        alias: str,
        display_name: str,
        handbook: dict[str, Any],
        session_id: str,
    ) -> dict[str, Any]:
        database = self._db()
        if database.connection.execute(
            "SELECT 1 FROM project_organization WHERE singleton_id = 1"
        ).fetchone() is not None:
            raise WorkforceError(
                "ORGANIZATION_TEMPLATE_ENFORCED",
                "Template projects must fill approved organization slots; ordinary role registration is disabled",
            )
        alias = self._validate_alias(alias)
        display_name = display_name.strip()
        if not display_name or len(display_name) > 256:
            raise WorkforceError("INVALID_DISPLAY_NAME", "display_name must be 1-256 characters")
        if not isinstance(handbook, dict) or not handbook:
            raise WorkforceError("INVALID_HANDBOOK", "handbook must be a non-empty object")

        role_id = new_id("role")
        employee_id = new_id("emp")
        session_capability = new_id("session")
        now = utc_now()
        handbook_body = json_dumps(handbook)
        if len(handbook_body.encode("utf-8")) > MAX_HANDBOOK_BYTES:
            raise WorkforceError("INPUT_TOO_LARGE", "handbook exceeds 1 MiB")
        handbook_digest = content_hash(handbook_body)
        handbook_relative = f"handbooks/{role_id}/v1.json"
        handbook_path = self._managed_path(handbook_relative, label="handbook")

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
                    (role_id, handbook_body, handbook_digest, handbook_relative, now),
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
                        session_id, employee_id, endpoint_kind, status,
                        session_capability_hash, created_at, updated_at
                    ) VALUES (?, ?, 'ROOT', 'ACTIVE', ?, ?, ?)
                    """,
                    (
                        session_id,
                        employee_id,
                        content_hash(session_capability),
                        now,
                        now,
                    ),
                )
                connection.execute(
                    "UPDATE roles SET active_employee_id = ? WHERE role_id = ?",
                    (employee_id, role_id),
                )
                atomic_write_text(
                    handbook_path,
                    json.dumps(handbook, ensure_ascii=False, indent=2) + "\n",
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
            "session_capability": session_capability,
        }

    @staticmethod
    def _consume_hook_session_capability(
        connection: sqlite3.Connection,
        *,
        session_id: str,
        session_capability_hash: str,
        employee_id: str,
        role_id: str,
        now: str,
    ) -> bool:
        setting_key = "hook_session_capability_v1:" + content_hash(session_id)
        setting = connection.execute(
            "SELECT value_json FROM project_settings WHERE key = ?",
            (setting_key,),
        ).fetchone()
        if setting is None:
            return False
        try:
            record = json.loads(setting["value_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise WorkforceError(
                "INVALID_SESSION_CAPABILITY",
                "The Hook-scoped session capability record is invalid",
            ) from exc
        expected_keys = {
            "schema_version",
            "session_id_hash",
            "capability_hash",
            "turn_id_hash",
            "tool_use_id_hash",
            "command_sha256",
        }
        if (
            not isinstance(record, dict)
            or set(record) != expected_keys
            or record.get("schema_version") != 1
            or record.get("session_id_hash") != content_hash(session_id)
            or record.get("capability_hash") != session_capability_hash
            or any(
                re.fullmatch(r"[0-9a-f]{64}", record.get(field, "")) is None
                for field in (
                    "turn_id_hash",
                    "tool_use_id_hash",
                    "command_sha256",
                )
            )
        ):
            raise WorkforceError(
                "INVALID_SESSION_CAPABILITY",
                "The Hook-scoped session capability record does not match this call",
            )
        retired_hash = content_hash(new_id("consumed"))
        connection.execute(
            """
            UPDATE employee_sessions
            SET session_capability_hash = ?, updated_at = ?
            WHERE session_id = ? AND employee_id = ? AND status = 'ACTIVE'
              AND session_capability_hash = ?
            """,
            (retired_hash, now, session_id, employee_id, session_capability_hash),
        )
        if connection.execute("SELECT changes()").fetchone()[0] != 1:
            raise WorkforceError(
                "INVALID_SESSION_CAPABILITY",
                "The Hook-scoped session capability was already consumed",
            )
        connection.execute("DELETE FROM project_settings WHERE key = ?", (setting_key,))
        connection.execute(
            """
            INSERT INTO audit_events(
                audit_id, event_type, role_id, employee_id, details_json, created_at
            ) VALUES (?, 'SESSION_CAPABILITY_CONSUMED', ?, ?, ?, ?)
            """,
            (
                new_id("audit"),
                role_id,
                employee_id,
                json_dumps(
                    {
                        "source": "TRUSTED_PRETOOL",
                        "session_id_hash": record["session_id_hash"],
                        "turn_id_hash": record["turn_id_hash"],
                        "tool_use_id_hash": record["tool_use_id_hash"],
                        "command_sha256": record["command_sha256"],
                    }
                ),
                now,
            ),
        )
        return True

    def authenticate_session(self, session_id: str, session_capability: str) -> dict[str, Any]:
        if not isinstance(session_capability, str) or not session_capability:
            raise WorkforceError(
                "SESSION_CAPABILITY_REQUIRED",
                "The current employee session capability is required",
            )
        supplied_hash = content_hash(session_capability)
        now = utc_now()
        with self._db().immediate() as connection:
            row = connection.execute(
                """
                SELECT session.employee_id, session.session_capability_hash,
                       employee.role_id, employee.status AS employee_status,
                       session.status AS session_status
                FROM employee_sessions AS session
                JOIN employees AS employee ON employee.employee_id = session.employee_id
                WHERE session.session_id = ?
                """,
                (session_id,),
            ).fetchone()
            if (
                row is None
                or not isinstance(row["session_capability_hash"], str)
                or not hmac.compare_digest(row["session_capability_hash"], supplied_hash)
            ):
                raise WorkforceError(
                    "INVALID_SESSION_CAPABILITY",
                    "The session identity and capability do not match",
                )
            self._consume_hook_session_capability(
                connection,
                session_id=session_id,
                session_capability_hash=supplied_hash,
                employee_id=row["employee_id"],
                role_id=row["role_id"],
                now=now,
            )
            return {
                "employee_id": row["employee_id"],
                "role_id": row["role_id"],
                "employee_status": row["employee_status"],
                "session_status": row["session_status"],
            }

    def issue_hook_session_capability(
        self,
        *,
        session_id: str,
        turn_id: str,
        tool_use_id: str,
        command_sha256: str,
    ) -> str:
        """Rotate a root capability for one trusted, exact PreToolUse call."""

        for field, value in (("turn_id", turn_id), ("tool_use_id", tool_use_id)):
            if (
                not isinstance(value, str)
                or not value
                or len(value) > 512
                or re.search(r"[\x00-\x1f]", value)
            ):
                raise WorkforceError(
                    "SESSION_REAUTHORIZATION_CONTEXT_REQUIRED",
                    f"{field} must be a bounded host-supplied identifier",
                )
        if not isinstance(command_sha256, str) or re.fullmatch(
            r"[0-9a-f]{64}", command_sha256
        ) is None:
            raise WorkforceError(
                "SESSION_REAUTHORIZATION_CONTEXT_REQUIRED",
                "The trusted Hook command fingerprint is invalid",
            )

        capability = new_id("session")
        now = utc_now()
        with self._db().immediate() as connection:
            employee = self._employee_for_session(connection, session_id)
            if employee["kind"] != "ROOT":
                raise WorkforceError(
                    "SESSION_REAUTHORIZATION_FORBIDDEN",
                    "Only the current permanent root may receive a Hook-scoped capability",
                )
            subagent_turn = connection.execute(
                """
                SELECT 1 FROM subagent_runs
                WHERE parent_session_id = ? AND turn_id = ?
                  AND status IN ('AUTHORIZED', 'ACTIVE')
                LIMIT 1
                """,
                (session_id, turn_id),
            ).fetchone()
            if subagent_turn is not None:
                raise WorkforceError(
                    "SESSION_REAUTHORIZATION_FORBIDDEN",
                    "Temporary subagent turns cannot receive the permanent root capability",
                )
            connection.execute(
                """
                INSERT INTO project_settings(key, value_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value_json = excluded.value_json,
                    updated_at = excluded.updated_at
                """,
                (
                    "hook_session_capability_v1:" + content_hash(session_id),
                    json_dumps(
                        {
                            "schema_version": 1,
                            "session_id_hash": content_hash(session_id),
                            "capability_hash": content_hash(capability),
                            "turn_id_hash": content_hash(turn_id),
                            "tool_use_id_hash": content_hash(tool_use_id),
                            "command_sha256": command_sha256,
                        }
                    ),
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE employee_sessions
                SET session_capability_hash = ?, updated_at = ?
                WHERE session_id = ? AND employee_id = ? AND status = 'ACTIVE'
                """,
                (content_hash(capability), now, session_id, employee["employee_id"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError(
                    "STALE_EMPLOYEE",
                    "The root session changed before Hook reauthorization",
                )
            connection.execute(
                """
                INSERT INTO audit_events(
                    audit_id, event_type, role_id, employee_id, details_json, created_at
                ) VALUES (?, 'SESSION_CAPABILITY_REAUTHORIZED', ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    employee["role_id"],
                    employee["employee_id"],
                    json_dumps(
                        {
                            "source": "TRUSTED_PRETOOL",
                            "session_id_hash": content_hash(session_id),
                            "turn_id_hash": content_hash(turn_id),
                            "tool_use_id_hash": content_hash(tool_use_id),
                            "command_sha256": command_sha256,
                        }
                    ),
                    now,
                ),
            )
        return capability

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
                return {
                    "counted": False,
                    "duplicate": True,
                    "compaction_count": employee["compaction_count"],
                    "rotation_triggered": rotation is not None,
                    "rotation_id": rotation["rotation_id"] if rotation else None,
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
                    INSERT INTO rotation_task_baselines(
                        rotation_id, task_id, task_version, created_at
                    )
                    SELECT ?, task_id, version, ?
                    FROM tasks
                    WHERE owner_role_id = ? AND current_employee_id = ?
                      AND status NOT IN ('DONE', 'CANCELLED')
                    """,
                    (
                        rotation_id,
                        now,
                        employee["role_id"],
                        employee["employee_id"],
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
            }

    def request_rotation_continuation(
        self,
        *,
        session_id: str,
        rotation_id: str | None = None,
        source: str = "stop_hook",
    ) -> dict[str, Any]:
        """Persist that the retiring root received its one checkpoint continuation."""

        if source not in {"stop_hook", "manual_prepare"}:
            raise WorkforceError("INVALID_CONTINUATION_SOURCE", "Unsupported continuation source")
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            employee = self._employee_for_session(
                connection, session_id, require_active=False
            )
            if not (
                employee["kind"] == "ROOT"
                and employee["status"] == "DRAINING"
                and employee["role_status"] == "ROTATING"
                and employee["active_employee_id"] == employee["employee_id"]
                and employee["role_routing_epoch"] == employee["routing_epoch"]
            ):
                raise WorkforceError(
                    "INVALID_ROTATION_STATE",
                    "Only the current draining root can request its checkpoint continuation",
                )
            parameters: list[Any] = [employee["employee_id"]]
            predicate = "from_employee_id = ? AND status = 'PREPARING'"
            if rotation_id is not None:
                predicate += " AND rotation_id = ?"
                parameters.append(rotation_id)
            rotation = connection.execute(
                f"SELECT * FROM rotations WHERE {predicate} ORDER BY created_at DESC LIMIT 1",
                parameters,
            ).fetchone()
            if rotation is None:
                raise WorkforceError(
                    "INVALID_ROTATION_STATE", "No preparing rotation is awaiting continuation"
                )
            action = connection.execute(
                """
                SELECT * FROM outbox_actions
                WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
                """,
                (rotation["rotation_id"],),
            ).fetchone()
            if action is None:
                raise WorkforceError("OUTBOX_MISSING", "The continuation gate is missing")
            try:
                payload = json.loads(action["payload_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise WorkforceError("OUTBOX_INVALID", "The continuation gate is invalid") from exc
            if not isinstance(payload, dict):
                raise WorkforceError("OUTBOX_INVALID", "The continuation gate is invalid")
            newly_authorized = "continuation_authorized_at" not in payload
            if newly_authorized:
                payload["continuation_authorized_at"] = now
                payload["continuation_source"] = source
                connection.execute(
                    """
                    UPDATE outbox_actions SET payload_json = ?, updated_at = ?
                    WHERE action_id = ? AND action_type = 'PREPARE_HANDOFF'
                      AND aggregate_id = ? AND status IN ('PENDING', 'LEASED')
                    """,
                    (json_dumps(payload), now, action["action_id"], rotation["rotation_id"]),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError(
                        "CONTINUATION_CONFLICT", "The continuation gate changed concurrently"
                    )
                connection.execute(
                    """
                    INSERT INTO audit_events(
                        audit_id, event_type, role_id, employee_id, details_json, created_at
                    ) VALUES (?, 'RETIREMENT_CONTINUATION_AUTHORIZED', ?, ?, ?, ?)
                    """,
                    (
                        new_id("audit"),
                        employee["role_id"],
                        employee["employee_id"],
                        json_dumps({"rotation_id": rotation["rotation_id"], "source": source}),
                        now,
                    ),
                )
            return {
                "rotation_id": rotation["rotation_id"],
                "newly_authorized": newly_authorized,
                "authorized_at": payload["continuation_authorized_at"],
            }

    def release_rotation_continuation(self, *, session_id: str) -> dict[str, Any]:
        """Release the prepare job after the retiring root's one Stop continuation."""

        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            employee = self._employee_for_session(
                connection,
                session_id,
                require_active=False,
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
            action = connection.execute(
                """
                SELECT * FROM outbox_actions
                WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
                """,
                (rotation["rotation_id"],),
            ).fetchone()
            if action is None:
                raise WorkforceError("OUTBOX_MISSING", "The continuation gate is missing")
            try:
                payload = json.loads(action["payload_json"])
            except (TypeError, json.JSONDecodeError) as exc:
                raise WorkforceError("OUTBOX_INVALID", "The continuation gate is invalid") from exc
            if not isinstance(payload, dict) or "continuation_authorized_at" not in payload:
                raise WorkforceError(
                    "CONTINUATION_NOT_AUTHORIZED",
                    "The checkpoint continuation was never requested",
                )
            payload["continuation_released_at"] = now
            connection.execute(
                """
                UPDATE outbox_actions
                SET payload_json = ?, available_at = ?, updated_at = ?
                WHERE action_id = ? AND action_type = 'PREPARE_HANDOFF'
                  AND aggregate_id = ? AND status = 'PENDING' AND available_at > ?
                """,
                (
                    json_dumps(payload),
                    now,
                    now,
                    action["action_id"],
                    rotation["rotation_id"],
                    now,
                ),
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
            employee = self._employee_for_session(
                connection,
                session_id,
                require_active=False,
            )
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
            database.connection,
            session_id,
            require_active=False,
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
        after_task_id: str | None = None,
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
        if after_task_id is not None:
            if re.fullmatch(r"task_[0-9a-f]{32}", after_task_id) is None:
                raise WorkforceError("INVALID_TASK", "after_task_id must be canonical")
            cursor = connection.execute(
                "SELECT task_id, created_at FROM tasks WHERE task_id = ?",
                (after_task_id,),
            ).fetchone()
            if cursor is None:
                raise WorkforceError("TASK_NOT_FOUND", f"Unknown task: {after_task_id}")
            clauses.append("(created_at > ? OR (created_at = ? AND task_id > ?))")
            parameters.extend(
                [cursor["created_at"], cursor["created_at"], cursor["task_id"]]
            )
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

    @staticmethod
    def _normalize_handoff_notes(
        notes: dict[str, Any] | None,
        *,
        tasks: list[dict[str, Any]],
    ) -> dict[str, list[Any]]:
        if notes is None:
            notes = {}
        if not isinstance(notes, dict):
            raise WorkforceError("INVALID_HANDOFF_NOTES", "handoff notes must be an object")
        fields = {"decisions", "assumptions", "blockers", "risks", "next_actions"}
        unexpected = sorted(set(notes) - fields)
        if unexpected:
            raise WorkforceError(
                "INVALID_HANDOFF_NOTES",
                "handoff notes contain unsupported fields",
                details={"unexpected": unexpected},
            )
        defaults: dict[str, list[Any]] = {
            "decisions": [],
            "assumptions": [],
            "blockers": [
                {"task_id": item["task_id"], "checkpoint": item["checkpoint"]}
                for item in tasks
                if item["status"] == "BLOCKED"
            ],
            "risks": [],
            "next_actions": [
                {"task_id": item["task_id"], "checkpoint": item["checkpoint"]}
                for item in tasks
            ],
        }
        normalized: dict[str, list[Any]] = {}
        for field in sorted(fields):
            value = notes.get(field, defaults[field])
            if not isinstance(value, list) or len(value) > 500:
                raise WorkforceError(
                    "INVALID_HANDOFF_NOTES",
                    f"{field} must be an array with at most 500 entries",
                    details={"field": field},
                )
            clean: list[Any] = []
            for item in value:
                if isinstance(item, str):
                    item = item.strip()
                    if not item or len(item) > 20_000:
                        raise WorkforceError(
                            "INVALID_HANDOFF_NOTES",
                            f"{field} string entries must contain 1-20000 characters",
                            details={"field": field},
                        )
                elif isinstance(item, dict):
                    if not all(isinstance(key, str) and key for key in item):
                        raise WorkforceError(
                            "INVALID_HANDOFF_NOTES",
                            f"{field} object keys must be non-empty strings",
                            details={"field": field},
                        )
                    try:
                        encoded_item = json.dumps(
                            item,
                            ensure_ascii=False,
                            sort_keys=True,
                            allow_nan=False,
                        )
                    except (TypeError, ValueError, RecursionError) as exc:
                        raise WorkforceError(
                            "INVALID_HANDOFF_NOTES",
                            f"{field} entries must be finite JSON objects",
                            details={"field": field},
                        ) from exc
                    if len(encoded_item.encode("utf-8")) > 100_000:
                        raise WorkforceError(
                            "INPUT_TOO_LARGE",
                            f"{field} contains an entry larger than 100000 bytes",
                        )
                else:
                    raise WorkforceError(
                        "INVALID_HANDOFF_NOTES",
                        f"{field} entries must be strings or JSON objects",
                        details={"field": field},
                    )
                clean.append(item)
            normalized[field] = clean
        if len(json_dumps(normalized).encode("utf-8")) > MAX_STATE_JSON_BYTES:
            raise WorkforceError("INPUT_TOO_LARGE", "handoff notes exceed 1 MiB")
        return normalized

    def prepare_handoff(
        self,
        *,
        session_id: str,
        rotation_id: str,
        notes: dict[str, Any] | None = None,
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        preexisting = database.connection.execute(
            "SELECT 1 FROM handoffs WHERE rotation_id = ? LIMIT 1", (rotation_id,)
        ).fetchone()
        if preexisting is None and outbox_lease is None:
            try:
                continuation = self.request_rotation_continuation(
                    session_id=session_id,
                    rotation_id=rotation_id,
                    source="manual_prepare",
                )
            except WorkforceError as exc:
                concurrent_handoff = database.connection.execute(
                    "SELECT 1 FROM handoffs WHERE rotation_id = ? LIMIT 1", (rotation_id,)
                ).fetchone()
                if exc.code != "INVALID_ROTATION_STATE" or concurrent_handoff is None:
                    raise
            else:
                if continuation["newly_authorized"]:
                    raise WorkforceError(
                        "CONTINUATION_REQUIRED",
                        "The checkpoint continuation is now authorized; checkpoint every unfinished task and retry handoff prepare",
                        retryable=True,
                        details={"rotation_id": rotation_id},
                    )
        now = utc_now()
        with database.immediate() as connection:
            self._assert_outbox_lease(
                connection,
                outbox_lease,
                expected_action_type="PREPARE_HANDOFF",
                expected_aggregate_id=rotation_id,
                expected_payload={"rotation_id": rotation_id},
            )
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
                if notes is not None:
                    existing_snapshot = json.loads(existing["snapshot_json"])
                    normalized_notes = self._normalize_handoff_notes(
                        notes, tasks=existing_snapshot["tasks"]
                    )
                    if any(
                        existing_snapshot.get(field) != value
                        for field, value in normalized_notes.items()
                    ):
                        raise WorkforceError(
                            "HANDOFF_NOTES_CONFLICT",
                            "The handoff was already frozen with different structured notes",
                        )
            else:
                continuation_action = connection.execute(
                    """
                    SELECT payload_json FROM outbox_actions
                    WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
                    """,
                    (rotation_id,),
                ).fetchone()
                try:
                    continuation_payload = json.loads(
                        continuation_action["payload_json"] if continuation_action else "{}"
                    )
                except (TypeError, json.JSONDecodeError) as exc:
                    raise WorkforceError(
                        "OUTBOX_INVALID", "The continuation gate is invalid"
                    ) from exc
                if not isinstance(continuation_payload, dict) or not continuation_payload.get(
                    "continuation_authorized_at"
                ):
                    raise WorkforceError(
                        "CONTINUATION_NOT_AUTHORIZED",
                        "The retiring root has not received its checkpoint continuation",
                    )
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
                stale_task_versions = [
                    row["task_id"]
                    for row in connection.execute(
                        """
                        SELECT baseline.task_id
                        FROM rotation_task_baselines AS baseline
                        JOIN tasks AS task ON task.task_id = baseline.task_id
                        WHERE baseline.rotation_id = ?
                          AND task.version <= baseline.task_version
                        ORDER BY baseline.task_id
                        """,
                        (rotation_id,),
                    ).fetchall()
                ]
                missing_checkpoints = sorted(
                    set(stale_task_versions)
                    | {
                    row["task_id"]
                    for row in task_rows
                    if not isinstance(row["checkpoint"], str)
                    or not row["checkpoint"].strip()
                    }
                )
                if missing_checkpoints:
                    raise WorkforceError(
                        "HANDOFF_CHECKPOINTS_REQUIRED",
                        "Every unfinished task needs a checkpoint update after rotation started",
                        retryable=True,
                        details={"task_ids": missing_checkpoints},
                    )
                tasks = [self._task_snapshot(row) for row in task_rows]
                normalized_notes = self._normalize_handoff_notes(notes, tasks=tasks)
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
                json_relative = (
                    f"handoffs/{role['role_id']}/generation-{employee['generation_no']}.json"
                )
                markdown_relative = json_relative[:-5] + ".md"
                json_path = self._managed_path(json_relative, label="handoff JSON")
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
                    **normalized_notes,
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
                        json_relative,
                        markdown_relative,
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
        sealed = self._seal_handoff(rotation_id, outbox_lease=outbox_lease)
        with database.immediate() as connection:
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?", (rotation_id,)
            ).fetchone()
            prepare_action = connection.execute(
                """
                SELECT payload_json FROM outbox_actions
                WHERE action_type = 'PREPARE_HANDOFF' AND aggregate_id = ?
                """,
                (rotation_id,),
            ).fetchone()
            if prepare_action is None:
                raise WorkforceError("OUTBOX_MISSING", "Rotation claim token is unavailable")
            try:
                claim_token = json.loads(prepare_action["payload_json"])["claim_token"]
            except (KeyError, TypeError, json.JSONDecodeError) as exc:
                raise WorkforceError("OUTBOX_INVALID", "Rotation claim token is invalid") from exc
            if not isinstance(claim_token, str) or content_hash(claim_token) != rotation[
                "claim_token_hash"
            ]:
                raise WorkforceError("OUTBOX_INVALID", "Rotation claim token hash does not match")
        acceptance = {
            key: sealed[key]
            for key in (
                "handoff_version",
                "handoff_hash",
                "handbook_version",
                "handbook_hash",
                "work_revision",
                "task_set_hash",
            )
        }
        sealed["fallback_onboarding"] = {
            "rotation_id": rotation_id,
            "role_id": employee["role_id"],
            "handoff_path": sealed["json_path"],
            "handoff_hash": sealed["handoff_hash"],
            "acceptance": acceptance,
            "requires_trusted_prebinding": True,
        }
        return sealed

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
        for field, title in (
            ("decisions", "Decisions"),
            ("assumptions", "Assumptions"),
            ("blockers", "Blockers"),
            ("risks", "Risks"),
            ("next_actions", "Next actions"),
        ):
            lines.extend(["", f"## {title}", ""])
            entries = snapshot.get(field) or []
            if not entries:
                lines.append("None recorded.")
                continue
            for entry in entries:
                rendered = (
                    entry
                    if isinstance(entry, str)
                    else json.dumps(entry, ensure_ascii=False, sort_keys=True)
                )
                lines.append(f"- {rendered}")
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
            self._assert_outbox_lease(
                connection,
                outbox_lease,
                expected_action_type="PREPARE_HANDOFF",
                expected_aggregate_id=rotation_id,
                expected_payload={"rotation_id": rotation_id},
            )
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
                json_path = self._managed_path(row["json_path"], label="handoff JSON")
                markdown_path = self._managed_path(
                    row["markdown_path"], label="handoff Markdown"
                )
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
                                "handoff_path": row["json_path"],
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
            "json_path": str(self._managed_path(sealed["json_path"], label="handoff JSON")),
            "markdown_path": str(
                self._managed_path(sealed["markdown_path"], label="handoff Markdown")
            ),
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
            resolved = self._managed_path(raw_path, label=label)
        except WorkforceError:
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
        session_capability = new_id("session")
        with database.immediate() as connection:
            self._assert_outbox_lease(
                connection,
                outbox_lease,
                expected_action_type="SPAWN_SUCCESSOR",
                expected_aggregate_id=rotation_id,
                expected_payload={"rotation_id": rotation_id},
            )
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
                    session_capability_hash, created_at, updated_at
                ) VALUES (?, ?, 'ROOT', 'STARTING', ?, ?, ?, ?)
                """,
                (
                    session_id,
                    employee_id,
                    rotation["claim_token_hash"],
                    content_hash(session_capability),
                    now,
                    now,
                ),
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
            "session_capability": session_capability,
        }

    def issue_provisioning_capability(
        self,
        *,
        rotation_id: str,
        session_id: str,
        outbox_lease: dict[str, str] | None = None,
    ) -> str:
        """Issue a recoverable pre-claim capability for one trusted candidate."""

        if outbox_lease is None:
            raise WorkforceError(
                "UNAUTHORIZED_CAPABILITY_ISSUANCE",
                "Only the leased lifecycle coordinator may reissue a successor capability",
            )
        database = self._db()
        now = utc_now()
        session_capability = new_id("session")
        with database.immediate() as connection:
            self._assert_outbox_lease(
                connection,
                outbox_lease,
                expected_action_type="SPAWN_SUCCESSOR",
                expected_aggregate_id=rotation_id,
                expected_payload={"rotation_id": rotation_id},
            )
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?", (rotation_id,)
            ).fetchone()
            if rotation is None:
                raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
            if rotation["status"] not in {"HANDOFF_READY", "SUCCESSOR_STARTED"}:
                raise WorkforceError(
                    "INVALID_ROTATION_STATE",
                    "A successor capability cannot be issued after acknowledgement",
                )
            connection.execute(
                """
                UPDATE employee_sessions
                SET session_capability_hash = ?, updated_at = ?
                WHERE session_id = ? AND status = 'STARTING'
                  AND employee_id IN (
                      SELECT employee_id FROM employees
                      WHERE role_id = ? AND generation_no = ? AND kind = 'ROOT'
                        AND status = 'PROVISIONING'
                        AND routing_epoch = ?
                  )
                """,
                (
                    content_hash(session_capability),
                    now,
                    session_id,
                    rotation["role_id"],
                    rotation["successor_generation_no"],
                    rotation["expected_routing_epoch"] + 1,
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError(
                    "SUCCESSOR_NOT_PREBOUND",
                    "The current task is not this rotation's provisioning successor",
                    retryable=True,
                )
        return session_capability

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
            self._assert_outbox_lease(
                connection,
                outbox_lease,
                expected_action_type="SPAWN_SUCCESSOR",
                expected_aggregate_id=rotation_id,
                expected_payload={"rotation_id": rotation_id},
            )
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
        if handoff is not None:
            result_handoff = dict(handoff)
            result_handoff["json_path"] = str(
                self._managed_path(handoff["json_path"], label="handoff JSON")
            )
            result_handoff["markdown_path"] = str(
                self._managed_path(handoff["markdown_path"], label="handoff Markdown")
            )
            result["handoff"] = result_handoff
        else:
            result["handoff"] = None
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

    @staticmethod
    def _validate_successor_acceptance(
        acceptance: dict[str, Any], expected: dict[str, Any]
    ) -> None:
        integer_fields = {"handoff_version", "handbook_version", "work_revision"}
        string_fields = {"handoff_hash", "handbook_hash", "task_set_hash"}
        if set(acceptance) != integer_fields | string_fields or any(
            type(acceptance.get(field)) is not int for field in integer_fields
        ) or any(
            type(acceptance.get(field)) is not str
            or re.fullmatch(r"[0-9a-f]{64}", acceptance[field]) is None
            for field in string_fields
        ) or acceptance["handoff_version"] < 1 or acceptance["handbook_version"] < 1 or acceptance[
            "work_revision"
        ] < 0:
            raise WorkforceError(
                "HANDOFF_MISMATCH",
                "Successor acceptance must contain the exact six typed handoff fields",
                details={"expected": expected, "actual": acceptance},
            )
        if acceptance != expected:
            raise WorkforceError(
                "HANDOFF_MISMATCH",
                "Successor acceptance does not match the sealed handoff",
                details={"expected": expected, "actual": acceptance},
            )

    @staticmethod
    def _validate_successor_lineage(candidate: sqlite3.Row, rotation: sqlite3.Row) -> None:
        if not (
            candidate["status"] == "PROVISIONING"
            and candidate["role_id"] == rotation["role_id"]
            and candidate["kind"] == "ROOT"
            and candidate["generation_no"] == rotation["successor_generation_no"]
            and candidate["routing_epoch"] == rotation["expected_routing_epoch"] + 1
            and candidate["session_status"] == "STARTING"
            and candidate["endpoint_kind"] == "ROOT"
            and candidate["session_claim_token_hash"] == rotation["claim_token_hash"]
        ):
            raise WorkforceError(
                "INVALID_SUCCESSOR",
                "This session is not the exact successor candidate for the rotation",
            )

    def claim_handoff(
        self,
        *,
        session_id: str,
        rotation_id: str,
        claim_token: str,
        session_capability: str,
        acceptance: dict[str, Any],
    ) -> dict[str, Any]:
        session_id = session_id.strip() if isinstance(session_id, str) else ""
        if not session_id or len(session_id) > 512 or re.search(r"[\x00-\x1f]", session_id):
            raise WorkforceError("INVALID_SESSION", "session_id must be 1-512 printable characters")
        if not isinstance(claim_token, str) or not claim_token.strip() or len(claim_token) > 512:
            raise WorkforceError("INVALID_CLAIM_TOKEN", "The handoff claim token is invalid")
        if (
            not isinstance(session_capability, str)
            or not session_capability.strip()
            or len(session_capability) > 512
        ):
            raise WorkforceError(
                "INVALID_SESSION_CAPABILITY",
                "The pre-bound successor session capability is required",
            )
        if not isinstance(acceptance, dict):
            raise WorkforceError("HANDOFF_MISMATCH", "Successor acceptance must be an object")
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
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            if rotation is None:
                raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
            candidate = connection.execute(
                """
                SELECT e.*, s.session_id, s.status AS session_status,
                       s.endpoint_kind, s.claim_token_hash AS session_claim_token_hash,
                       s.session_capability_hash
                FROM employee_sessions s JOIN employees e ON e.employee_id = s.employee_id
                WHERE s.session_id = ?
                """,
                (session_id,),
            ).fetchone()
            if rotation["status"] not in {"HANDOFF_READY", "SUCCESSOR_STARTED", "ACKED"}:
                raise WorkforceError("INVALID_ROTATION_STATE", "The rotation is not accepting claims")
            if not hmac.compare_digest(
                content_hash(claim_token), rotation["claim_token_hash"]
            ):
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
            self._validate_successor_acceptance(acceptance, expected)
            if candidate is None:
                raise WorkforceError(
                    "SUCCESSOR_NOT_PREBOUND",
                    "The current task was not pre-bound as this rotation's successor",
                    retryable=True,
                    details={"rotation_id": rotation_id},
                )
            if (
                not isinstance(candidate["session_capability_hash"], str)
                or not hmac.compare_digest(
                    candidate["session_capability_hash"],
                    content_hash(session_capability),
                )
            ):
                raise WorkforceError(
                    "INVALID_SESSION_CAPABILITY",
                    "The successor task identity and capability do not match",
                )
            if rotation["status"] == "ACKED":
                if rotation["successor_employee_id"] == candidate["employee_id"]:
                    self._validate_successor_lineage(candidate, rotation)
                    return {
                        "rotation_id": rotation_id,
                        "employee_id": candidate["employee_id"],
                        "status": "ACKED",
                        "enrolled": False,
                        "session_capability": session_capability,
                    }
                raise WorkforceError("HANDOFF_ALREADY_CLAIMED", "Another successor already claimed this handoff")
            self._validate_successor_lineage(candidate, rotation)
            if rotation["status"] == "HANDOFF_READY":
                connection.execute(
                    """
                    UPDATE rotations SET status = 'SUCCESSOR_STARTED', updated_at = ?
                    WHERE rotation_id = ? AND status = 'HANDOFF_READY'
                    """,
                    (now, rotation_id),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError(
                        "HANDOFF_ALREADY_CLAIMED", "Another successor changed the rotation"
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
                "enrolled": False,
                "session_capability": session_capability,
            }

    def commit_handoff(
        self,
        rotation_id: str,
        *,
        session_id: str | None = None,
        session_capability: str | None = None,
        outbox_lease: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            self._assert_outbox_lease(
                connection,
                outbox_lease,
                expected_action_type="SPAWN_SUCCESSOR",
                expected_aggregate_id=rotation_id,
                expected_payload={"rotation_id": rotation_id},
            )
            rotation = connection.execute(
                "SELECT * FROM rotations WHERE rotation_id = ?",
                (rotation_id,),
            ).fetchone()
            if rotation is None:
                raise WorkforceError("ROTATION_NOT_FOUND", f"Unknown rotation: {rotation_id}")
            if outbox_lease is None:
                if not session_id:
                    raise WorkforceError(
                        "UNBOUND_SESSION",
                        "A manual handoff commit requires the acknowledged successor session",
                    )
                caller = connection.execute(
                    """
                    SELECT e.employee_id, e.role_id, e.generation_no, e.kind,
                           e.routing_epoch, e.status AS employee_status,
                           s.status AS session_status, s.session_capability_hash
                    FROM employee_sessions AS s
                    JOIN employees AS e ON e.employee_id = s.employee_id
                    WHERE s.session_id = ?
                    """,
                    (session_id,),
                ).fetchone()
                supplied_capability_hash = (
                    content_hash(session_capability)
                    if isinstance(session_capability, str) and session_capability
                    else None
                )
                if (
                    caller is None
                    or supplied_capability_hash is None
                    or not isinstance(caller["session_capability_hash"], str)
                    or not hmac.compare_digest(
                        caller["session_capability_hash"], supplied_capability_hash
                    )
                ):
                    raise WorkforceError(
                        "INVALID_SESSION_CAPABILITY",
                        "The successor session identity and capability do not match",
                    )
                if not (
                    caller["employee_id"] == rotation["successor_employee_id"]
                    and caller["role_id"] == rotation["role_id"]
                    and caller["generation_no"] == rotation["successor_generation_no"]
                    and caller["kind"] == "ROOT"
                    and caller["routing_epoch"] == rotation["expected_routing_epoch"] + 1
                    and caller["employee_status"] in {"PROVISIONING", "ACTIVE"}
                    and caller["session_status"] in {"STARTING", "ACTIVE"}
                ):
                    raise WorkforceError(
                        "UNAUTHORIZED_HANDOFF",
                        "Only the acknowledged successor may manually commit this handoff",
                    )
            if rotation["status"] in {"ARCHIVE_PENDING", "ARCHIVED"}:
                return self.role_status(rotation["role_id"])
            if rotation["status"] != "ACKED":
                raise WorkforceError("INVALID_ROTATION_STATE", "The successor has not acknowledged the handoff")
            role = connection.execute("SELECT * FROM roles WHERE role_id = ?", (rotation["role_id"],)).fetchone()
            old = connection.execute(
                "SELECT * FROM employees WHERE employee_id = ?", (rotation["from_employee_id"],)
            ).fetchone()
            successor = connection.execute(
                """
                SELECT e.*, s.session_id, s.status AS session_status,
                       s.endpoint_kind, s.claim_token_hash AS session_claim_token_hash,
                       s.session_capability_hash
                FROM employees e JOIN employee_sessions s ON s.employee_id = e.employee_id
                WHERE e.employee_id = ? ORDER BY s.created_at LIMIT 1
                """,
                (rotation["successor_employee_id"],),
            ).fetchone()
            if successor is None:
                raise WorkforceError("HANDOFF_STALE", "The successor session is missing")
            if not isinstance(successor["session_capability_hash"], str):
                raise WorkforceError("HANDOFF_STALE", "The successor capability is missing")
            try:
                self._validate_successor_lineage(successor, rotation)
            except WorkforceError as exc:
                raise WorkforceError(
                    "HANDOFF_STALE", "The successor lineage changed after acknowledgement"
                ) from exc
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
                and handoff["status"] == "SEALED"
                and handoff["content_hash"] == rotation["handoff_hash"]
            ):
                raise WorkforceError("HANDOFF_STALE", "Role, employee, or handbook changed after handoff sealing")
            if rotation["cause"] == "DEVICE_MOVE":
                handoff_verification = self.verify_handoff(rotation_id)
                archive_verification = self.verify_archive(old["employee_id"])
                if not handoff_verification["valid"]:
                    raise WorkforceError(
                        "HANDOFF_INVALID",
                        "The transferred handoff failed verification before commit",
                        details=handoff_verification,
                    )
                if not archive_verification["valid"]:
                    raise WorkforceError(
                        "ARCHIVE_INVALID",
                        "The source archive failed verification before commit",
                        details=archive_verification,
                    )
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
            connection.execute(
                """
                UPDATE organization_slots
                SET current_employee_id = ?, row_version = row_version + 1, updated_at = ?
                WHERE role_id = ? AND status = 'ACTIVE' AND current_employee_id = ?
                """,
                (successor["employee_id"], now, role["role_id"], old["employee_id"]),
            )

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
            if rotation["cause"] == "DEVICE_MOVE":
                source_archive = connection.execute(
                    "SELECT * FROM archives WHERE employee_id = ?",
                    (old["employee_id"],),
                ).fetchone()
                if not (
                    source_archive is not None
                    and source_archive["status"] == "NATIVE_ARCHIVED"
                    and old_session is not None
                    and source_archive["native_thread_id"] == old_session["session_id"]
                ):
                    raise WorkforceError(
                        "DEVICE_SOURCE_ARCHIVE_MISSING",
                        "The source task was not portably sealed and natively archived before transfer",
                    )
                connection.execute(
                    "UPDATE rotations SET status = 'ARCHIVED', updated_at = ? WHERE rotation_id = ? AND status = 'ARCHIVE_PENDING'",
                    (now, rotation_id),
                )
                if connection.execute("SELECT changes()").fetchone()[0] != 1:
                    raise WorkforceError(
                        "INVALID_ROTATION_STATE",
                        "Device rotation is not awaiting its sealed source archive",
                    )
            else:
                archive_id = new_id("archive")
                archive_json_relative = f"archives/{old['employee_id']}/conversation.json"
                archive_markdown_relative = f"archives/{old['employee_id']}/conversation.md"
                connection.execute(
                    """
                    INSERT INTO archives(
                        archive_id, employee_id, status, manifest_json, json_path,
                        markdown_path, native_thread_id, created_at, updated_at
                    ) VALUES (?, ?, 'STAGING', ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        archive_id,
                        old["employee_id"],
                        json_dumps(
                            {
                                "json_path": archive_json_relative,
                                "markdown_path": archive_markdown_relative,
                            }
                        ),
                        archive_json_relative,
                        archive_markdown_relative,
                        old_session["session_id"] if old_session else None,
                        now,
                        now,
                    ),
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
                            "thread_id": successor["session_id"],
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
                      SELECT delivery.message_id
                      FROM message_deliveries AS delivery
                      JOIN messages AS message ON message.message_id = delivery.message_id
                      WHERE delivery.status = 'QUEUED'
                        AND message.status != 'DEAD_LETTER'
                  )
                """,
                (now, now),
            )
        return int(requeued)

    def _dead_letter_completed_legacy_work_requests(
        self,
        connection: sqlite3.Connection,
        *,
        now: str,
    ) -> list[str]:
        if self._current_organization_template_version(connection) != 3:
            return []
        rows = connection.execute(
            """
            SELECT action.action_id, action.attempt_count, action.last_error_json,
                   message.message_id, message.body,
                   message.sender_role_id AS message_sender_role_id,
                   message.recipient_role_id,
                   message.task_id AS message_task_id,
                   source_task.checkpoint AS source_task_checkpoint,
                   source_task.artifacts_json AS source_task_artifacts_json,
                   source_task.verification_json AS source_task_verification_json
            FROM outbox_actions AS action
            JOIN messages AS message ON message.message_id = action.aggregate_id
            JOIN tasks AS source_task ON source_task.task_id = message.task_id
            WHERE action.action_type = 'WAKE_MESSAGE'
              AND action.status = 'FAILED'
              AND action.attempt_count >= 3
              AND message.status IN ('QUEUED', 'DELIVERED')
              AND source_task.status = 'DONE'
            ORDER BY message.created_at, message.message_id
            """
        ).fetchall()
        dead_lettered: list[str] = []
        for row in rows:
            try:
                failure = json.loads(row["last_error_json"] or "{}")
                body = json.loads(row["body"])
                source_artifacts = json.loads(row["source_task_artifacts_json"])
                source_verification = json.loads(row["source_task_verification_json"])
            except (TypeError, json.JSONDecodeError):
                continue
            failure_details = failure.get("details") if isinstance(failure, dict) else None
            if (
                not isinstance(failure, dict)
                or failure.get("code") != "MESSAGE_CAPABILITY_RECOVERY_REQUIRED"
                or failure.get("retryable") is not False
                or not isinstance(failure_details, dict)
                or failure_details.get("message_id") != row["message_id"]
                or failure_details.get("attempt_count") != row["attempt_count"]
                or not isinstance(body, dict)
                or body.get("kind") != "WORK_REQUEST"
                or "schema_version" in body
                or not isinstance(row["source_task_checkpoint"], str)
                or not row["source_task_checkpoint"].strip()
                or not isinstance(source_artifacts, list)
                or not source_artifacts
                or not isinstance(source_verification, dict)
                or not source_verification
            ):
                continue
            candidate = dict(body)
            candidate["schema_version"] = 1
            candidate.setdefault("required_approvals", [])
            try:
                self._validate_v3_work_request_envelope(
                    connection,
                    delivery=row,
                    message_body=candidate,
                )
            except WorkforceError:
                continue

            connection.execute(
                """
                UPDATE messages
                SET status = 'DEAD_LETTER', updated_at = ?
                WHERE message_id = ? AND status IN ('QUEUED', 'DELIVERED')
                """,
                (now, row["message_id"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                continue
            connection.execute(
                """
                UPDATE message_deliveries
                SET leased_employee_id = NULL, attempt_token = NULL, status = 'QUEUED',
                    lease_until = NULL, delivered_at = NULL, updated_at = ?
                WHERE message_id = ? AND recipient_role_id = ?
                """,
                (now, row["message_id"], row["recipient_role_id"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError(
                    "LEGACY_WORK_REQUEST_DEAD_LETTER_CONFLICT",
                    "The legacy WORK_REQUEST delivery changed during reconciliation",
                )
            connection.execute(
                """
                UPDATE outbox_actions
                SET status = 'DONE', lease_token = NULL, lease_until = NULL, updated_at = ?
                WHERE action_id = ? AND status = 'FAILED'
                """,
                (now, row["action_id"]),
            )
            if connection.execute("SELECT changes()").fetchone()[0] != 1:
                raise WorkforceError(
                    "LEGACY_WORK_REQUEST_DEAD_LETTER_CONFLICT",
                    "The legacy WORK_REQUEST wake changed during reconciliation",
                )
            connection.execute(
                """
                INSERT INTO audit_events(audit_id, event_type, role_id, task_id,
                                         details_json, created_at)
                VALUES (?, 'LEGACY_WORK_REQUEST_DEAD_LETTERED', ?, ?, ?, ?)
                """,
                (
                    new_id("audit"),
                    row["recipient_role_id"],
                    row["message_task_id"],
                    json_dumps(
                        {
                            "message_id": row["message_id"],
                            "outbox_action_id": row["action_id"],
                            "previous_error_code": failure["code"],
                            "recipient_role_id": row["recipient_role_id"],
                            "reason": "LEGACY_V3_DECLARATIONS_MISSING_SOURCE_TASK_DONE",
                            "sender_role_id": row["message_sender_role_id"],
                            "source_task_id": row["message_task_id"],
                        }
                    ),
                    now,
                ),
            )
            dead_lettered.append(row["message_id"])
        return dead_lettered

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
                if existing["status"] == "DEAD_LETTER":
                    return []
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
                  AND m.status = 'QUEUED'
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

    @staticmethod
    def _current_organization_template_version(
        connection: sqlite3.Connection,
    ) -> int | None:
        row = connection.execute(
            """
            SELECT version.template_version
            FROM project_organization AS project
            JOIN organizations AS organization
              ON organization.organization_id = project.organization_id
            JOIN organization_versions AS version
              ON version.organization_id = organization.organization_id
             AND version.organization_version = organization.current_organization_version
            WHERE project.singleton_id = 1
            """
        ).fetchone()
        return int(row["template_version"]) if row is not None else None

    @staticmethod
    def _validate_v3_work_request_envelope(
        connection: sqlite3.Connection,
        *,
        delivery: sqlite3.Row,
        message_body: dict[str, Any],
    ) -> None:
        schema_version = message_body.get("schema_version")
        if type(schema_version) is not int or schema_version != 1:
            raise WorkforceError(
                "WORK_REQUEST_SCHEMA_INVALID",
                "A v3 WORK_REQUEST must declare schema_version 1",
            )
        sender_role_id = message_body.get("sender_role_id")
        if sender_role_id != delivery["message_sender_role_id"]:
            raise WorkforceError(
                "WORK_REQUEST_SENDER_MISMATCH",
                "The WORK_REQUEST sender_role_id does not match its durable message envelope",
            )
        request_id = message_body.get("request_id")
        if (
            not isinstance(request_id, str)
            or not request_id.strip()
            or len(request_id) > 256
            or re.search(r"[\x00-\x1f]", request_id)
        ):
            raise WorkforceError(
                "WORK_REQUEST_SCHEMA_INVALID",
                "A v3 WORK_REQUEST needs a bounded non-empty request_id",
            )
        source_task_id = message_body.get("source_task_id")
        if (
            not isinstance(source_task_id, str)
            or source_task_id != delivery["message_task_id"]
        ):
            raise WorkforceError(
                "WORK_REQUEST_SOURCE_TASK_MISMATCH",
                "The WORK_REQUEST source_task_id does not match its durable message envelope",
            )
        source_task = connection.execute(
            "SELECT owner_role_id FROM tasks WHERE task_id = ?", (source_task_id,)
        ).fetchone()
        if (
            source_task is None
            or source_task["owner_role_id"] != delivery["message_sender_role_id"]
        ):
            raise WorkforceError(
                "WORK_REQUEST_SOURCE_TASK_INVALID",
                "The WORK_REQUEST source task must exist and belong to its durable sender role",
            )
        objective = message_body.get("objective")
        if (
            not isinstance(objective, str)
            or not objective.strip()
            or len(objective) > MAX_OBJECTIVE_CHARS
        ):
            raise WorkforceError(
                "WORK_REQUEST_OBJECTIVE_INVALID",
                "A v3 WORK_REQUEST needs a bounded non-empty objective",
            )
        acceptance = message_body.get("acceptance_criteria")
        if (
            not isinstance(acceptance, list)
            or not acceptance
            or not all(isinstance(item, str) and item.strip() for item in acceptance)
        ):
            raise WorkforceError(
                "WORK_REQUEST_ACCEPTANCE_INVALID",
                "A v3 WORK_REQUEST needs non-empty acceptance_criteria strings",
            )
        approvals = message_body.get("required_approvals")
        if not isinstance(approvals, list):
            raise WorkforceError(
                "WORK_REQUEST_APPROVALS_INVALID",
                "A v3 WORK_REQUEST required_approvals field must be an array",
            )
        seen_approvals: set[tuple[str, str]] = set()
        for approval in approvals:
            if not isinstance(approval, dict) or set(approval) != {"gate", "phase", "reason"}:
                raise WorkforceError(
                    "WORK_REQUEST_APPROVALS_INVALID",
                    "Each required approval needs exactly gate, phase, and reason",
                )
            gate = approval.get("gate")
            phase = approval.get("phase")
            reason = approval.get("reason")
            if (
                not isinstance(gate, str)
                or not gate.strip()
                or phase not in {"IMPLEMENTATION", "RELEASE"}
                or not isinstance(reason, str)
                or not reason.strip()
            ):
                raise WorkforceError(
                    "WORK_REQUEST_APPROVALS_INVALID",
                    "Each required approval needs a non-empty gate/reason and a known phase",
                )
            approval_key = (gate.strip().casefold(), phase)
            if approval_key in seen_approvals:
                raise WorkforceError(
                    "WORK_REQUEST_APPROVALS_INVALID",
                    "A required approval gate/phase pair cannot be duplicated",
                )
            seen_approvals.add(approval_key)

    @staticmethod
    def _validate_v3_work_request_task_binding(
        connection: sqlite3.Connection,
        *,
        recipient: sqlite3.Row,
        message_id: str,
        message_body: dict[str, Any],
        result: dict[str, Any],
        receiver_task: sqlite3.Row,
    ) -> None:
        command_id = f"work-request-task:{message_id}"
        binding = connection.execute(
            """
            SELECT command_type, payload_hash, result_json, task_id
            FROM command_results
            WHERE actor_role_id = ? AND command_id = ?
            """,
            (recipient["role_id"], command_id),
        ).fetchone()
        expected_payload_hash = content_hash(
            {
                "objective": message_body["objective"].strip(),
                "acceptance_criteria": message_body["acceptance_criteria"],
                "status": "IN_PROGRESS",
            }
        )
        if (
            binding is None
            or binding["command_type"] != "TASK_CREATE"
            or binding["task_id"] != receiver_task["task_id"]
            or binding["payload_hash"] != expected_payload_hash
        ):
            raise WorkforceError(
                "WORK_REQUEST_TASK_BINDING_REQUIRED",
                "The receiving task must be created or recovered by the stable message command_id",
                details={"command_id": command_id},
            )
        try:
            binding_result = json.loads(binding["result_json"])
        except (TypeError, json.JSONDecodeError):
            binding_result = None
        if (
            not isinstance(binding_result, dict)
            or binding_result.get("task_id") != receiver_task["task_id"]
            or binding_result.get("objective") != message_body["objective"].strip()
            or binding_result.get("acceptance_criteria")
            != message_body["acceptance_criteria"]
        ):
            raise WorkforceError(
                "WORK_REQUEST_TASK_BINDING_REQUIRED",
                "The stable receiving task command result does not match the request contract",
                details={"command_id": command_id},
            )
        conflicting = connection.execute(
            """
            SELECT command_id FROM command_results
            WHERE actor_role_id = ? AND task_id = ?
              AND command_id LIKE 'work-request-task:%' AND command_id != ?
            ORDER BY command_id
            """,
            (recipient["role_id"], receiver_task["task_id"], command_id),
        ).fetchall()
        if conflicting:
            raise WorkforceError(
                "WORK_REQUEST_TASK_BINDING_CONFLICT",
                "One receiving task is bound to more than one WORK_REQUEST message",
                details={
                    "task_id": receiver_task["task_id"],
                    "command_ids": [command_id, *[row["command_id"] for row in conflicting]],
                },
            )

        task_status = receiver_task["status"]
        if task_status != "IN_PROGRESS":
            raise WorkforceError(
                "WORK_REQUEST_INITIAL_STATUS_REQUIRED",
                "The first v3 WORK_REQUEST ACK requires an IN_PROGRESS receiving task; only CONTINUE_TASK may reach a terminal state",
            )
        if result.get("status") != task_status:
            raise WorkforceError(
                "WORK_REQUEST_STATUS_MISMATCH",
                "The ACK result status must equal the receiving task's current status",
            )

        checkpoint_command_id = f"work-request-checkpoint:{message_id}"
        checkpoint_binding = connection.execute(
            """
            SELECT command_type, result_json, task_id
            FROM command_results
            WHERE actor_role_id = ? AND command_id = ?
            """,
            (recipient["role_id"], checkpoint_command_id),
        ).fetchone()
        try:
            checkpoint_result = (
                json.loads(checkpoint_binding["result_json"])
                if checkpoint_binding is not None
                else None
            )
        except (TypeError, json.JSONDecodeError):
            checkpoint_result = None
        checkpoint = receiver_task["checkpoint"]
        if (
            checkpoint_binding is None
            or checkpoint_binding["command_type"] != "TASK_UPDATE"
            or checkpoint_binding["task_id"] != receiver_task["task_id"]
            or not isinstance(checkpoint_result, dict)
            or checkpoint_result.get("task_id") != receiver_task["task_id"]
            or checkpoint_result.get("version") != receiver_task["version"]
            or checkpoint_result.get("status") != "IN_PROGRESS"
            or not isinstance(checkpoint, str)
            or not checkpoint.strip()
            or checkpoint_result.get("checkpoint") != checkpoint
        ):
            raise WorkforceError(
                "WORK_REQUEST_CHECKPOINT_BINDING_REQUIRED",
                "The initial non-empty checkpoint must be the current result of the stable message checkpoint command_id",
                details={"command_id": checkpoint_command_id},
            )
        next_action = result.get("next_action")
        if not isinstance(next_action, str) or not next_action.strip():
            raise WorkforceError(
                "WORK_REQUEST_NEXT_ACTION_REQUIRED",
                "An IN_PROGRESS v3 WORK_REQUEST ACK needs one exact next action",
            )
        if len(next_action) > MAX_NEXT_ACTION_CHARS:
            raise WorkforceError(
                "WORK_REQUEST_NEXT_ACTION_TOO_LARGE",
                "A WORK_REQUEST next_action exceeds the bounded continuation prompt limit",
                details={"max_chars": MAX_NEXT_ACTION_CHARS},
            )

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
        if not isinstance(result, dict):
            raise WorkforceError("INVALID_ACK_RESULT", "result must be a JSON object")
        database = self._db()
        result_json = json_dumps(result)
        if len(result_json.encode("utf-8")) > MAX_STATE_JSON_BYTES:
            raise WorkforceError(
                "MESSAGE_ACK_RESULT_TOO_LARGE",
                "The acknowledgement result exceeds the bounded durable-state limit",
                details={"max_bytes": MAX_STATE_JSON_BYTES},
            )
        now = utc_now()
        with database.immediate() as connection:
            recipient = self._employee_for_session(connection, session_id)
            delivery = connection.execute(
                """
                SELECT d.*, m.status AS message_status, m.body AS message_body,
                       m.sender_role_id AS message_sender_role_id,
                       m.sender_employee_id AS message_sender_employee_id,
                       m.task_id AS message_task_id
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

            try:
                message_body = json.loads(delivery["message_body"])
            except (TypeError, json.JSONDecodeError):
                message_body = None
            result_task_id: str | None = None
            receiver_task = None
            template_version = self._current_organization_template_version(connection)
            if isinstance(message_body, dict) and message_body.get("kind") == "WORK_REQUEST":
                if template_version == 3:
                    self._validate_v3_work_request_envelope(
                        connection,
                        delivery=delivery,
                        message_body=message_body,
                    )
                request_id = message_body.get("request_id")
                result_task_id = result.get("task_id") if isinstance(result, dict) else None
                if (
                    not isinstance(request_id, str)
                    or not request_id
                    or not isinstance(result, dict)
                    or result.get("request_id") != request_id
                    or not isinstance(result_task_id, str)
                    or re.fullmatch(r"task_[0-9a-f]{32}", result_task_id) is None
                ):
                    raise WorkforceError(
                        "WORK_REQUEST_TASK_REQUIRED",
                        "A WORK_REQUEST ACK must return its exact request_id and the receiving role's task_id",
                    )
                receiver_task = connection.execute(
                    """
                    SELECT task_id, objective, acceptance_json, owner_role_id,
                           current_employee_id, status, version, checkpoint,
                           artifacts_json, verification_json
                    FROM tasks WHERE task_id = ?
                    """,
                    (result_task_id,),
                ).fetchone()
                if (
                    receiver_task is None
                    or receiver_task["owner_role_id"] != recipient["role_id"]
                    or receiver_task["current_employee_id"] != recipient["employee_id"]
                ):
                    raise WorkforceError(
                        "WORK_REQUEST_TASK_REQUIRED",
                        "The returned task_id must be owned by the current receiving employee",
                    )
                if template_version == 3:
                    self._validate_v3_work_request_task_binding(
                        connection,
                        recipient=recipient,
                        message_id=message_id,
                        message_body=message_body,
                        result=result,
                        receiver_task=receiver_task,
                    )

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
                  AND status IN ('PENDING', 'LEASED', 'DONE', 'FAILED')
                """,
                (now, message_id),
            )
            if (
                isinstance(message_body, dict)
                and message_body.get("kind") == "WORK_REQUEST"
                and receiver_task is not None
                and template_version == 3
                and receiver_task["status"] == "IN_PROGRESS"
            ):
                connection.execute(
                    """
                    INSERT OR IGNORE INTO outbox_actions(
                        action_id, action_type, aggregate_id, idempotency_key, payload_json,
                        status, available_at, created_at, updated_at
                    ) VALUES (?, 'CONTINUE_TASK', ?, ?, ?, 'PENDING', ?, ?, ?)
                    """,
                    (
                        new_id("action"),
                        result_task_id,
                        f"continue-task:{message_id}",
                        json_dumps(
                            {
                                "task_id": result_task_id,
                                "message_id": message_id,
                                "recipient_role_id": recipient["role_id"],
                                "next_action": result["next_action"].strip(),
                                "baseline_task_version": receiver_task["version"],
                                "baseline_checkpoint": receiver_task["checkpoint"],
                            }
                        ),
                        now,
                        now,
                        now,
                    ),
                )
            return dict(connection.execute("SELECT * FROM messages WHERE message_id = ?", (message_id,)).fetchone())

    def message_status(self, message_id: str) -> dict[str, Any]:
        connection = self._db().connection
        row = connection.execute(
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
        result = dict(row)
        consumed = connection.execute(
            """
            SELECT handler, result_json, consumed_at
            FROM consumed_messages WHERE message_id = ?
            ORDER BY consumed_at, handler LIMIT 1
            """,
            (message_id,),
        ).fetchone()
        if consumed is not None:
            result["ack_handler"] = consumed["handler"]
            result["ack_result"] = json.loads(consumed["result_json"])
            result["ack_consumed_at"] = consumed["consumed_at"]
        else:
            result["ack_handler"] = None
            result["ack_result"] = None
            result["ack_consumed_at"] = None
        return result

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
        successor_session_capability = new_id("session")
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
                    session_id, employee_id, endpoint_kind, status,
                    session_capability_hash, created_at, updated_at
                ) VALUES (?, ?, 'ROOT', 'ACTIVE', ?, ?, ?)
                """,
                (
                    successor_session_id,
                    successor_id,
                    content_hash(successor_session_capability),
                    now,
                    now,
                ),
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
            connection.execute(
                """
                UPDATE organization_slots
                SET current_employee_id = ?, row_version = row_version + 1, updated_at = ?
                WHERE role_id = ? AND status = 'ACTIVE' AND current_employee_id = ?
                """,
                (successor_id, now, role_id, old_id),
            )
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
        return {
            **self.role_status(role_id),
            "session_capability": successor_session_capability,
        }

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
        json_relative = f"archives/{employee_id}/conversation.json"
        markdown_relative = f"archives/{employee_id}/conversation.md"
        archive_root = self.state_root / "archives" / employee_id
        json_path = archive_root / "conversation.json"
        markdown_path = archive_root / "conversation.md"
        manifest = {
            "schema_version": 1,
            "employee_id": employee_id,
            "native_thread_id": native_thread_id,
            "json_path": json_relative,
            "markdown_path": markdown_relative,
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
                    self._managed_path(
                        existing["json_path"], label="archive JSON"
                    ).read_text(encoding="utf-8")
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
                    "json_path": str(
                        self._managed_path(existing["json_path"], label="archive JSON")
                    ),
                    "markdown_path": str(
                        self._managed_path(
                            existing["markdown_path"], label="archive Markdown"
                        )
                    ),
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
                        json_relative,
                        markdown_relative,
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
                        json_relative,
                        markdown_relative,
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
            archive = connection.execute(
                "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
            ).fetchone()
            if archive is None:
                raise WorkforceError("ARCHIVE_NOT_FOUND", f"No pending archive exists for {employee_id}")
            self._assert_archive_outbox_lease(
                connection,
                outbox_lease,
                employee_id=employee_id,
                native_thread_id=archive["native_thread_id"],
                archive_row=archive,
            )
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
            archive = connection.execute(
                "SELECT * FROM archives WHERE employee_id = ?", (employee_id,)
            ).fetchone()
            if archive is None or archive["status"] not in {"SEALED", "PARTIAL", "NATIVE_ARCHIVED"}:
                raise WorkforceError("ARCHIVE_NOT_SEALED", "Portable archive is not sealed or explicitly partial")
            self._assert_archive_outbox_lease(
                connection,
                outbox_lease,
                employee_id=employee_id,
                native_thread_id=native_thread_id,
                archive_row=archive,
                rotation_id=rotation_id,
            )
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
        return json.loads(
            self._managed_path(archive["json_path"], label="archive JSON").read_text(
                encoding="utf-8"
            )
        )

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
        if self._current_organization_template_version(connection) == 3:
            cutover_exists, cutover_at = self._work_request_checkpoint_cutover(connection)
            if cutover_exists and cutover_at is None:
                violations.append({"code": "WORK_REQUEST_CHECKPOINT_CUTOVER_INVALID"})
            bindings_by_task: dict[str, list[dict[str, Any]]] = {}
            for binding in self._acked_work_request_bindings(connection):
                error = binding.get("invalid_error")
                if isinstance(error, dict):
                    violations.append(
                        {
                            "code": "WORK_REQUEST_BINDING_INVALID",
                            "message_id": binding["message_id"],
                            "recipient_role_id": binding["recipient_role_id"],
                            "reason_code": error.get("code"),
                        }
                    )
                elif isinstance(binding.get("task_id"), str):
                    bindings_by_task.setdefault(binding["task_id"], []).append(binding)
            for task_id, bindings in sorted(bindings_by_task.items()):
                message_ids = sorted({item["message_id"] for item in bindings})
                if len(message_ids) == 1 and bindings[0].get("canonical_continuation_payload") is not None:
                    binding = bindings[0]
                    action = connection.execute(
                        "SELECT action_type, aggregate_id, payload_json, status "
                        "FROM outbox_actions WHERE idempotency_key = ?",
                        (f"continue-task:{binding['message_id']}",),
                    ).fetchone()
                    action_matches = action is not None and (
                        self._evidenced_terminal_single_continuation_matches(
                            action, binding=binding
                        )
                        if binding["task_status"] in {"DONE", "BLOCKED"}
                        else self._legacy_single_continuation_matches(
                            action, binding=binding
                        )
                    )
                    if (binding["task_status"] == "IN_PROGRESS" and action is None) or (
                        action is not None and not action_matches
                    ):
                        violations.append(
                            {
                                "code": "WORK_REQUEST_CONTINUATION_INVALID",
                                "message_id": binding["message_id"],
                                "task_id": task_id,
                            }
                        )
                    continue
                group = self._legacy_work_request_binding_group(task_id, bindings)
                receipt = (
                    self._matching_legacy_work_request_resolution(
                        connection, group, binding=bindings[0]
                    )
                    if group is not None
                    else None
                )
                if receipt is not None:
                    if receipt["resolution"] == "ARCHIVED_NO_CONTINUATION":
                        continue
                    action = connection.execute(
                        "SELECT action_type, aggregate_id, payload_json, status "
                        "FROM outbox_actions WHERE idempotency_key = ?",
                        (f"continue-task:legacy:{task_id}:{group['binding_group_hash']}",),
                    ).fetchone()
                    if action is not None and self._legacy_grouped_continuation_matches(
                        action,
                        group=group,
                        receipt=receipt,
                        task_status=bindings[0]["task_status"],
                    ):
                        continue
                violations.append(
                    {
                        "code": "WORK_REQUEST_TASK_BINDING_CONFLICT",
                        "task_id": task_id,
                        "message_count": len(message_ids),
                        "message_ids": message_ids[:MAX_LEGACY_WORK_REQUEST_BINDINGS],
                        "truncated": len(message_ids) > MAX_LEGACY_WORK_REQUEST_BINDINGS,
                    }
                )
        duplicate_active = connection.execute(
            """
            SELECT role_id, COUNT(*) AS active_count FROM employees
            WHERE status = 'ACTIVE' AND kind = 'ROOT'
            GROUP BY role_id HAVING COUNT(*) != 1
            """
        ).fetchall()
        violations.extend({"code": "ACTIVE_EMPLOYEE_COUNT", **dict(row)} for row in duplicate_active)
        rotation_cause_mismatches = connection.execute(
            """
            SELECT rotation.rotation_id, rotation.cause, rotation.transfer_id
            FROM rotations AS rotation
            LEFT JOIN device_transfers AS transfer
              ON transfer.transfer_id = rotation.transfer_id
            WHERE rotation.cause NOT IN ('CONTEXT_COMPACTION', 'DEVICE_MOVE')
               OR (rotation.cause = 'CONTEXT_COMPACTION' AND rotation.transfer_id IS NOT NULL)
               OR (rotation.cause = 'DEVICE_MOVE' AND (
                    rotation.transfer_id IS NULL OR transfer.transfer_id IS NULL
               ))
            """
        ).fetchall()
        violations.extend(
            {"code": "ROTATION_CAUSE", **dict(row)}
            for row in rotation_cause_mismatches
        )
        return violations

    def doctor(self) -> dict[str, Any]:
        database = self._db()
        integrity = database.integrity()
        violations = self.check_invariants()
        try:
            organization_derived_file_issues = self._organization_derived_file_issues()
        except WorkforceError as exc:
            organization_derived_file_issues = [
                {"code": exc.code, "message": exc.message, "details": exc.details}
            ]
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
        ownership = self.project_ownership_status()
        ownership_ready = ownership["state"] == "ACTIVE" and ownership["device_matches"]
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
            "ownership": ownership,
            "organization_derived_file_issues": organization_derived_file_issues,
            "lifecycle_status": (
                "READY"
                if ownership_ready
                and not failed_outbox
                and not organization_derived_file_issues
                else "DEGRADED"
            ),
        }

    @staticmethod
    def _acked_work_request_bindings(
        connection: sqlite3.Connection,
    ) -> list[dict[str, Any]]:
        cutover_exists, cutover_at = Workforce._work_request_checkpoint_cutover(
            connection
        )
        rows = connection.execute(
            """
            SELECT m.message_id, m.recipient_role_id, m.body, c.result_json,
                   c.consumed_at, create_cmd.command_type AS create_type,
                   create_cmd.task_id AS create_task_id,
                   create_cmd.result_json AS create_result,
                   create_cmd.created_at AS create_at,
                   checkpoint_cmd.command_type AS checkpoint_type,
                   checkpoint_cmd.task_id AS checkpoint_task_id,
                   checkpoint_cmd.result_json AS checkpoint_result,
                   checkpoint_cmd.created_at AS checkpoint_at
            FROM messages m
            JOIN consumed_messages c ON c.message_id = m.message_id
             AND c.recipient_role_id = m.recipient_role_id
            LEFT JOIN command_results create_cmd
              ON create_cmd.actor_role_id = m.recipient_role_id
             AND create_cmd.command_id = 'work-request-task:' || m.message_id
            LEFT JOIN command_results checkpoint_cmd
              ON checkpoint_cmd.actor_role_id = m.recipient_role_id
             AND checkpoint_cmd.command_id = 'work-request-checkpoint:' || m.message_id
            WHERE m.status = 'ACKED'
            ORDER BY m.created_at, m.message_id, c.handler
            """
        ).fetchall()
        bindings: list[dict[str, Any]] = []

        def reject(row: sqlite3.Row, code: str, message: str, **extra: Any) -> None:
            bindings.append(
                {
                    "message_id": row["message_id"],
                    "recipient_role_id": row["recipient_role_id"],
                    **extra,
                    "invalid_error": WorkforceError(
                        code, message, retryable=False
                    ).as_dict(),
                }
            )

        for row in rows:
            try:
                body = json.loads(row["body"])
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(body, dict) or body.get("kind") != "WORK_REQUEST":
                continue
            request_id = body.get("request_id")
            has_legacy_schema = "schema_version" not in body
            if not isinstance(request_id, str) or not request_id:
                reject(row, "WORK_REQUEST_LEGACY_ENVELOPE_INVALID", "A WORK_REQUEST requires its original non-empty request_id")
                continue
            if not has_legacy_schema and body.get("schema_version") != 1:
                reject(row, "WORK_REQUEST_LEGACY_ENVELOPE_INVALID", "An acknowledged WORK_REQUEST has an unsupported durable schema")
                continue
            raw_result = row["result_json"]
            if not isinstance(raw_result, str) or len(raw_result.encode()) > MAX_STATE_JSON_BYTES:
                reject(row, "MESSAGE_ACK_RESULT_TOO_LARGE", "A legacy acknowledgement is too large to resume safely")
                continue
            try:
                result = json.loads(raw_result)
            except (TypeError, json.JSONDecodeError):
                reject(row, "WORK_REQUEST_LEGACY_ACK_INVALID", "A legacy WORK_REQUEST acknowledgement is not valid JSON")
                continue
            if not isinstance(result, dict):
                reject(row, "WORK_REQUEST_LEGACY_ACK_INVALID", "A legacy WORK_REQUEST acknowledgement must be an object")
                continue
            task_id = result.get("task_id")
            if result.get("request_id") != request_id or not isinstance(task_id, str) or re.fullmatch(r"task_[0-9a-f]{32}", task_id) is None:
                reject(row, "WORK_REQUEST_LEGACY_ACK_INVALID", "A legacy WORK_REQUEST acknowledgement must bind its exact request and receiving task")
                continue
            task = connection.execute(
                "SELECT owner_role_id, status, version, checkpoint, artifacts_json, "
                "verification_json "
                "FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if task is None or task["owner_role_id"] != row["recipient_role_id"]:
                reject(row, "WORK_REQUEST_LEGACY_TASK_INVALID", "A legacy WORK_REQUEST acknowledgement references an unavailable receiving task", task_id=task_id)
                continue
            next_action = result.get("next_action")
            if isinstance(next_action, str) and len(next_action) > MAX_NEXT_ACTION_CHARS:
                reject(row, "WORK_REQUEST_NEXT_ACTION_TOO_LARGE", "A legacy next_action is too large to resume safely", task_id=task_id)
                continue
            try:
                verification = json.loads(task["verification_json"])
            except (TypeError, json.JSONDecodeError):
                verification = {}
            try:
                artifacts = json.loads(task["artifacts_json"])
            except (TypeError, json.JSONDecodeError):
                artifacts = []
            try:
                create_result = json.loads(row["create_result"])
                checkpoint_result = json.loads(row["checkpoint_result"])
            except (TypeError, json.JSONDecodeError):
                create_result = checkpoint_result = None
            canonical = None
            if (
                row["create_type"] == "TASK_CREATE"
                and row["create_task_id"] == task_id
                and row["checkpoint_type"] == "TASK_UPDATE"
                and row["checkpoint_task_id"] == task_id
                and isinstance(create_result, dict)
                and create_result.get("task_id") == task_id
                and isinstance(body.get("objective"), str)
                and create_result.get("objective") == body["objective"].strip()
                and create_result.get("acceptance_criteria") == body.get("acceptance_criteria")
                and isinstance(checkpoint_result, dict)
                and checkpoint_result.get("task_id") == task_id
                and checkpoint_result.get("status") == "IN_PROGRESS"
                and type(checkpoint_result.get("version")) is int
                and checkpoint_result["version"] >= 1
                and isinstance(checkpoint_result.get("checkpoint"), str)
                and checkpoint_result["checkpoint"].strip()
                and result.get("status") == "IN_PROGRESS"
                and isinstance(next_action, str) and next_action.strip()
                and row["create_at"] <= row["consumed_at"]
                and row["checkpoint_at"] <= row["consumed_at"]
            ):
                canonical = {
                    "task_id": task_id,
                    "message_id": row["message_id"],
                    "recipient_role_id": row["recipient_role_id"],
                    "next_action": next_action.strip(),
                    "baseline_task_version": checkpoint_result["version"],
                    "baseline_checkpoint": checkpoint_result["checkpoint"],
                }
            no_checkpoint_ledgers = (
                row["create_type"] is None and row["checkpoint_type"] is None
            )
            consumed_at = row["consumed_at"]
            pre_cutover = (
                no_checkpoint_ledgers
                and isinstance(consumed_at, str)
                and (
                    not cutover_exists
                    or (isinstance(cutover_at, str) and consumed_at <= cutover_at)
                )
            )
            if canonical is None and not pre_cutover:
                reject(row, "WORK_REQUEST_CHECKPOINT_BINDING_REQUIRED", "A v0.5 WORK_REQUEST acknowledgement requires its exact durable task and checkpoint ledgers", task_id=task_id)
                continue
            bindings.append(
                {
                    "message_id": row["message_id"],
                    "recipient_role_id": row["recipient_role_id"],
                    "task_id": task_id,
                    "task_status": task["status"],
                    "ack_status": result.get("status"),
                    "baseline_task_version": task["version"],
                    "baseline_checkpoint": task["checkpoint"],
                    "task_artifacts": artifacts if isinstance(artifacts, list) else [],
                    "task_verification": verification if isinstance(verification, dict) else {},
                    "canonical_continuation_payload": canonical,
                }
            )
        return bindings

    @staticmethod
    def _legacy_work_request_binding_group(
        task_id: str,
        bindings: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        message_ids = sorted(
            {
                binding["message_id"]
                for binding in bindings
                if isinstance(binding.get("message_id"), str)
            }
        )
        recipient_role_ids = {
            binding["recipient_role_id"]
            for binding in bindings
            if isinstance(binding.get("recipient_role_id"), str)
        }
        present_ack_statuses = {
            binding["ack_status"]
            for binding in bindings
            if binding.get("ack_status") is not None
        }
        task_status = bindings[0].get("task_status") if bindings else None
        if (
            len(message_ids) < 1
            or len(message_ids) > MAX_LEGACY_WORK_REQUEST_BINDINGS
            or len(recipient_role_ids) != 1
            or any(binding.get("task_id") != task_id for binding in bindings)
            or any(
                not isinstance(binding.get("ack_status"), str)
                or binding["ack_status"]
                not in {"IN_PROGRESS", "DONE", "BLOCKED", "CANCELLED"}
                for binding in bindings
                if binding.get("ack_status") is not None
            )
            or any(binding.get("task_status") != task_status for binding in bindings)
            or (
                task_status not in TERMINAL_TASK_STATUSES
                and len(present_ack_statuses) > 1
            )
            or (
                task_status not in TERMINAL_TASK_STATUSES
                and present_ack_statuses
                and next(iter(present_ack_statuses))
                not in {"IN_PROGRESS", bindings[0].get("task_status")}
            )
        ):
            return None
        return {
            "task_id": task_id,
            "recipient_role_id": next(iter(recipient_role_ids)),
            "message_ids": message_ids,
            "binding_group_hash": content_hash(
                {
                    "message_ids": message_ids,
                    "recipient_role_id": next(iter(recipient_role_ids)),
                    "task_id": task_id,
                }
            ),
        }

    @staticmethod
    def _legacy_work_request_receipt_key(group: dict[str, Any]) -> str:
        return (
            f"{LEGACY_WORK_REQUEST_RECEIPT_PREFIX}{group['task_id']}:"
            f"{group['binding_group_hash']}"
        )

    @staticmethod
    def _matching_legacy_work_request_resolution(
        connection: sqlite3.Connection,
        group: dict[str, Any],
        *,
        binding: dict[str, Any],
    ) -> dict[str, Any] | None:
        receipt_key = Workforce._legacy_work_request_receipt_key(group)
        receipt_prefix = f"{LEGACY_WORK_REQUEST_RECEIPT_PREFIX}{group['task_id']}:"
        receipt_keys = connection.execute(
            "SELECT key FROM project_settings WHERE substr(key, 1, ?) = ?",
            (len(receipt_prefix), receipt_prefix),
        ).fetchall()
        if len(receipt_keys) != 1 or receipt_keys[0]["key"] != receipt_key:
            return None
        receipt_row = connection.execute(
            "SELECT value_json FROM project_settings WHERE key = ?",
            (receipt_key,),
        ).fetchone()
        if receipt_row is None:
            return None
        raw_receipt = receipt_row["value_json"]
        if (
            not isinstance(raw_receipt, str)
            or len(raw_receipt.encode("utf-8")) > MAX_STATE_JSON_BYTES
        ):
            return None
        try:
            receipt = json.loads(raw_receipt)
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(receipt, dict):
            return None
        required_keys = {
            "schema_version",
            "resolution",
            "task_id",
            "recipient_role_id",
            "message_ids",
            "binding_group_hash",
            "task_status",
            "task_version",
            "checkpoint_hash",
            "state_fingerprint",
        }
        if set(receipt) != required_keys:
            return None
        resolution = receipt.get("resolution")
        if resolution not in {"ARCHIVED_NO_CONTINUATION", "TASK_CONTINUATION"}:
            return None
        receipt_status = receipt.get("task_status")
        if (
            resolution == "TASK_CONTINUATION"
            and receipt_status != "IN_PROGRESS"
        ) or (
            resolution == "ARCHIVED_NO_CONTINUATION"
            and receipt_status not in {"DONE", "CANCELLED", "BLOCKED"}
        ):
            return None
        if (
            receipt.get("schema_version") != 1
            or receipt.get("task_id") != group["task_id"]
            or receipt.get("recipient_role_id") != group["recipient_role_id"]
            or receipt.get("message_ids") != group["message_ids"]
            or receipt.get("binding_group_hash") != group["binding_group_hash"]
            or re.fullmatch(r"[0-9a-f]{64}", receipt.get("binding_group_hash", ""))
            is None
            or re.fullmatch(r"[0-9a-f]{64}", receipt.get("checkpoint_hash", ""))
            is None
            or re.fullmatch(r"[0-9a-f]{64}", receipt.get("state_fingerprint", ""))
            is None
            or type(receipt.get("task_version")) is not int
            or receipt["task_version"] < 0
        ):
            return None
        checkpoint = binding.get("baseline_checkpoint")
        current_checkpoint_hash = hashlib.sha256(
            (checkpoint if isinstance(checkpoint, str) else "").encode("utf-8")
        ).hexdigest()
        if resolution == "ARCHIVED_NO_CONTINUATION":
            if (
                binding["task_status"] != receipt["task_status"]
                or binding["baseline_task_version"] != receipt["task_version"]
                or current_checkpoint_hash != receipt["checkpoint_hash"]
            ):
                return None
        elif (
            binding["task_status"] in {"BACKLOG", "READY"}
            or binding["baseline_task_version"] < receipt["task_version"]
            or (
                binding["baseline_task_version"] == receipt["task_version"]
                and current_checkpoint_hash != receipt["checkpoint_hash"]
            )
        ):
            return None
        expected_fingerprint = content_hash(
            {
                "checkpoint_hash": receipt["checkpoint_hash"],
                "status": receipt["task_status"],
                "task_version": receipt["task_version"],
            }
        )
        if receipt["state_fingerprint"] != expected_fingerprint:
            return None
        rows = connection.execute(
            "SELECT role_id, details_json FROM audit_events "
            "WHERE event_type = 'WORK_REQUEST_LEGACY_BINDING_RESOLVED' "
            "AND task_id = ? ORDER BY created_at, audit_id",
            (group["task_id"],),
        ).fetchall()
        for row in rows:
            raw = row["details_json"]
            if (
                row["role_id"] != group["recipient_role_id"]
                or not isinstance(raw, str)
                or len(raw.encode("utf-8")) > MAX_STATE_JSON_BYTES
            ):
                continue
            try:
                details = json.loads(raw)
            except (TypeError, json.JSONDecodeError):
                continue
            if details == receipt:
                return receipt
        return None

    def _resolve_legacy_work_request_binding(
        self,
        connection: sqlite3.Connection,
        *,
        group: dict[str, Any],
        binding: dict[str, Any],
        now: str,
    ) -> dict[str, Any] | None:
        task_status = binding["task_status"]
        existing = self._matching_legacy_work_request_resolution(
            connection, group, binding=binding
        )
        if existing is not None:
            return existing
        receipt_key = self._legacy_work_request_receipt_key(group)
        receipt_prefix = f"{LEGACY_WORK_REQUEST_RECEIPT_PREFIX}{group['task_id']}:"
        existing_receipt_keys = connection.execute(
            "SELECT key FROM project_settings WHERE substr(key, 1, ?) = ?",
            (len(receipt_prefix), receipt_prefix),
        ).fetchall()
        if any(row["key"] != receipt_key for row in existing_receipt_keys):
            return None
        if connection.execute(
            "SELECT 1 FROM project_settings WHERE key = ?", (receipt_key,)
        ).fetchone() is not None:
            return None
        for message_id in group["message_ids"]:
            live_action = connection.execute(
                "SELECT status FROM outbox_actions WHERE action_type = 'CONTINUE_TASK' "
                "AND idempotency_key = ?",
                (f"continue-task:{message_id}",),
            ).fetchone()
            if live_action is not None and live_action["status"] == "LEASED":
                return None
        checkpoint = binding.get("baseline_checkpoint")
        checkpoint_text = checkpoint if isinstance(checkpoint, str) else ""
        if task_status == "IN_PROGRESS":
            active_holder = connection.execute(
                """
                SELECT 1 FROM tasks AS task
                JOIN roles AS role ON role.role_id = task.owner_role_id
                JOIN employees AS employee
                  ON employee.employee_id = task.current_employee_id
                WHERE task.task_id = ? AND task.owner_role_id = ?
                  AND role.status = 'ACTIVE'
                  AND role.active_employee_id = task.current_employee_id
                  AND employee.status = 'ACTIVE' AND employee.kind = 'ROOT'
                  AND employee.routing_epoch = role.routing_epoch
                """,
                (group["task_id"], group["recipient_role_id"]),
            ).fetchone()
            if not checkpoint_text.strip():
                return None
            if active_holder is None:
                return None
            resolution = "TASK_CONTINUATION"
        elif task_status == "BLOCKED":
            verification = binding.get("task_verification")
            next_action = (
                verification.get("next_action")
                if isinstance(verification, dict)
                else None
            )
            if not (isinstance(next_action, str) and next_action.strip()) and isinstance(
                verification, dict
            ):
                next_action = verification.get("exact_next_action")
            if not checkpoint_text.strip() or not (
                isinstance(next_action, str) and next_action.strip()
            ) or len(next_action) > MAX_NEXT_ACTION_CHARS:
                return None
            resolution = "ARCHIVED_NO_CONTINUATION"
        elif task_status in {"DONE", "CANCELLED"}:
            resolution = "ARCHIVED_NO_CONTINUATION"
        else:
            return None
        checkpoint_hash = hashlib.sha256(checkpoint_text.encode("utf-8")).hexdigest()
        state_fingerprint = content_hash(
            {
                "checkpoint_hash": checkpoint_hash,
                "status": task_status,
                "task_version": binding["baseline_task_version"],
            }
        )
        details = {
            "schema_version": 1,
            "resolution": resolution,
            "task_id": group["task_id"],
            "recipient_role_id": group["recipient_role_id"],
            "message_ids": group["message_ids"],
            "binding_group_hash": group["binding_group_hash"],
            "task_status": task_status,
            "task_version": binding["baseline_task_version"],
            "checkpoint_hash": checkpoint_hash,
            "state_fingerprint": state_fingerprint,
        }
        connection.execute(
            "INSERT INTO project_settings(key, value_json, updated_at) VALUES (?, ?, ?)",
            (receipt_key, json_dumps(details), now),
        )
        connection.execute(
            "INSERT INTO audit_events(audit_id, event_type, role_id, task_id, "
            "details_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                new_id("audit"),
                "WORK_REQUEST_LEGACY_BINDING_RESOLVED",
                group["recipient_role_id"],
                group["task_id"],
                json_dumps(details),
                now,
            ),
        )
        return details

    @staticmethod
    def _supersede_legacy_message_continuations(
        connection: sqlite3.Connection,
        *,
        message_ids: list[str],
        now: str,
    ) -> None:
        for message_id in message_ids:
            connection.execute(
                "UPDATE outbox_actions SET status = 'DONE', lease_token = NULL, "
                "lease_until = NULL, updated_at = ? WHERE action_type = 'CONTINUE_TASK' "
                "AND idempotency_key = ? AND status != 'DONE'",
                (now, f"continue-task:{message_id}"),
            )

    @staticmethod
    def _legacy_grouped_continuation_matches(
        row: sqlite3.Row,
        *,
        group: dict[str, Any],
        receipt: dict[str, Any],
        task_status: str,
        allow_failed: bool = False,
    ) -> bool:
        raw_payload = row["payload_json"]
        allowed_statuses = {"PENDING", "LEASED", "DONE"}
        if allow_failed:
            allowed_statuses.add("FAILED")
        if (
            row["action_type"] != "CONTINUE_TASK"
            or row["aggregate_id"] != group["task_id"]
            or row["status"] not in allowed_statuses
            or (task_status == "IN_PROGRESS" and row["status"] == "DONE")
            or not isinstance(raw_payload, str)
            or len(raw_payload.encode("utf-8")) > MAX_STATE_JSON_BYTES
        ):
            return False
        try:
            payload = json.loads(raw_payload)
        except (TypeError, json.JSONDecodeError):
            return False
        if not isinstance(payload, dict) or set(payload) != {
            "task_id",
            "recipient_role_id",
            "baseline_task_version",
            "baseline_checkpoint",
            "next_action",
            "legacy_binding_group",
        }:
            return False
        checkpoint = payload.get("baseline_checkpoint")
        checkpoint_hash = hashlib.sha256(
            (checkpoint if isinstance(checkpoint, str) else "").encode("utf-8")
        ).hexdigest()
        return (
            payload.get("task_id") == group["task_id"]
            and payload.get("recipient_role_id") == group["recipient_role_id"]
            and payload.get("baseline_task_version") == receipt["task_version"]
            and checkpoint_hash == receipt["checkpoint_hash"]
            and payload.get("next_action")
            == "Resume the exact task from its durable checkpoint."
            and payload.get("legacy_binding_group")
            == {
                "hash": group["binding_group_hash"],
                "message_ids": group["message_ids"],
            }
        )

    @staticmethod
    def _legacy_group_collision_failure_matches(
        row: sqlite3.Row, *, task_id: str
    ) -> bool:
        raw_error = row["last_error_json"]
        if (
            not isinstance(raw_error, str)
            or len(raw_error.encode("utf-8")) > MAX_STATE_JSON_BYTES
        ):
            return False
        try:
            error = json.loads(raw_error)
        except (TypeError, json.JSONDecodeError):
            return False
        return error == WorkforceError(
            "WORK_REQUEST_LEGACY_GROUP_COLLISION",
            "A grouped legacy continuation does not match its exact durable resolution",
            retryable=False,
            details={"task_id": task_id},
        ).as_dict()

    @staticmethod
    def _legacy_single_continuation_matches(
        row: sqlite3.Row,
        *,
        binding: dict[str, Any],
        allow_failed: bool = False,
    ) -> bool:
        raw_payload = row["payload_json"]
        allowed_statuses = {"PENDING", "LEASED", "DONE"}
        if allow_failed:
            allowed_statuses.add("FAILED")
        if (
            row["action_type"] != "CONTINUE_TASK"
            or row["aggregate_id"] != binding["task_id"]
            or row["status"] not in allowed_statuses
            or (binding["task_status"] == "IN_PROGRESS" and row["status"] == "DONE")
            or not isinstance(raw_payload, str)
            or len(raw_payload.encode("utf-8")) > MAX_STATE_JSON_BYTES
        ):
            return False
        try:
            payload = json.loads(raw_payload)
        except (TypeError, json.JSONDecodeError):
            return False
        expected = binding.get("canonical_continuation_payload")
        return isinstance(expected, dict) and payload in (
            expected,
            {**expected, "task_status": "IN_PROGRESS", "ack_status": "IN_PROGRESS"},
        )

    @staticmethod
    def _legacy_single_continuation_has_obsolete_shape(
        row: sqlite3.Row,
        *,
        binding: dict[str, Any],
    ) -> bool:
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError):
            return False
        expected = binding.get("canonical_continuation_payload")
        return isinstance(expected, dict) and payload == {
            **expected,
            "task_status": "IN_PROGRESS",
            "ack_status": "IN_PROGRESS",
        }

    @classmethod
    def _evidenced_terminal_single_continuation_matches(
        cls,
        row: sqlite3.Row,
        *,
        binding: dict[str, Any],
    ) -> bool:
        if not cls._legacy_single_continuation_matches(
            row, binding=binding, allow_failed=True
        ):
            return False
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, json.JSONDecodeError):
            return False
        baseline_version = payload.get("baseline_task_version")
        baseline_checkpoint = payload.get("baseline_checkpoint")
        current_checkpoint = binding.get("baseline_checkpoint")
        if (
            type(baseline_version) is not int
            or binding.get("baseline_task_version", 0) <= baseline_version
            or not isinstance(current_checkpoint, str)
            or not current_checkpoint.strip()
            or (
                isinstance(baseline_checkpoint, str)
                and current_checkpoint.strip() == baseline_checkpoint.strip()
            )
        ):
            return False
        verification = binding.get("task_verification")
        if binding.get("task_status") == "DONE":
            return (
                isinstance(binding.get("task_artifacts"), list)
                and bool(binding["task_artifacts"])
                and isinstance(verification, dict)
                and bool(verification)
            )
        if binding.get("task_status") == "BLOCKED":
            next_action = None
            if isinstance(verification, dict):
                next_action = verification.get("next_action")
                if not isinstance(next_action, str) or not next_action.strip():
                    next_action = verification.get("exact_next_action")
            return (
                isinstance(verification, dict)
                and bool(verification)
                and isinstance(next_action, str)
                and bool(next_action.strip())
                and len(next_action) <= MAX_NEXT_ACTION_CHARS
            )
        return False

    @staticmethod
    def _legacy_group_member_action_matches(
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        binding: dict[str, Any],
        allow_done: bool = False,
    ) -> bool:
        raw_payload = row["payload_json"]
        if (
            row["action_type"] != "CONTINUE_TASK"
            or row["aggregate_id"] != binding["task_id"]
            or row["status"] not in {"PENDING", "FAILED", "DONE"}
            or (
                binding["task_status"] == "IN_PROGRESS"
                and row["status"] == "DONE"
                and not allow_done
            )
            or not isinstance(raw_payload, str)
            or len(raw_payload.encode("utf-8")) > MAX_STATE_JSON_BYTES
        ):
            return False
        try:
            payload = json.loads(raw_payload)
        except (TypeError, json.JSONDecodeError):
            return False
        if (
            row["status"] in {"FAILED", "DONE"}
            and binding.get("canonical_continuation_payload") is None
        ):
            if (
                set(payload) == {
                    "message_id",
                    "recipient_role_id",
                    "task_id",
                }
                and payload.get("message_id") == binding["message_id"]
                and payload.get("recipient_role_id") == binding["recipient_role_id"]
                and payload.get("task_id") == binding["task_id"]
            ):
                return True
        canonical_keys = {
            "task_id",
            "message_id",
            "recipient_role_id",
            "next_action",
            "baseline_task_version",
            "baseline_checkpoint",
        }
        legacy_keys = canonical_keys | {"task_status", "ack_status"}
        if not isinstance(payload, dict) or frozenset(payload) not in {
            frozenset(canonical_keys),
            frozenset(legacy_keys),
        }:
            return False
        version = payload.get("baseline_task_version")
        checkpoint = payload.get("baseline_checkpoint")
        next_action = payload.get("next_action")
        if (
            payload.get("task_id") != binding["task_id"]
            or payload.get("message_id") != binding["message_id"]
            or payload.get("recipient_role_id") != binding["recipient_role_id"]
            or type(version) is not int
            or version < 1
            or version > binding["baseline_task_version"]
            or (checkpoint is not None and not isinstance(checkpoint, str))
            or not isinstance(next_action, str)
            or not next_action.strip()
            or len(next_action) > MAX_NEXT_ACTION_CHARS
            or (
                set(payload) == legacy_keys
                and (
                    payload.get("task_status") != "IN_PROGRESS"
                    or payload.get("ack_status") != "IN_PROGRESS"
                )
            )
        ):
            return False
        event = connection.execute(
            "SELECT event_type, payload_json FROM task_events "
            "WHERE task_id = ? AND version = ?",
            (binding["task_id"], version),
        ).fetchone()
        if event is None:
            return False
        try:
            event_payload = json.loads(event["payload_json"])
        except (TypeError, json.JSONDecodeError):
            return False
        return (
            isinstance(event_payload, dict)
            and event_payload.get("status") == "IN_PROGRESS"
            and (
                event_payload.get("checkpoint") if event["event_type"] == "UPDATED" else None
            )
            == checkpoint
        )

    def _reconcile_v3_work_request_continuations(
        self,
        connection: sqlite3.Connection,
        *,
        now: str,
    ) -> tuple[list[str], list[str], list[dict[str, Any]]]:
        if self._current_organization_template_version(connection) != 3:
            return [], [], []
        all_bindings = self._acked_work_request_bindings(connection)
        failed: list[str] = []
        for binding in all_bindings:
            invalid_error = binding.get("invalid_error")
            if not isinstance(invalid_error, dict):
                continue
            existing_action = connection.execute(
                "SELECT action_type, status FROM outbox_actions WHERE idempotency_key = ?",
                (f"continue-task:{binding['message_id']}",),
            ).fetchone()
            if existing_action is not None and existing_action["status"] == "LEASED":
                continue
            aggregate_id = binding.get("task_id") or binding["message_id"]
            payload = {
                "message_id": binding["message_id"],
                "recipient_role_id": binding["recipient_role_id"],
            }
            if isinstance(binding.get("task_id"), str):
                payload["task_id"] = binding["task_id"]
            connection.execute(
                """
                INSERT OR IGNORE INTO outbox_actions(
                    action_id, action_type, aggregate_id, idempotency_key,
                    payload_json, status, available_at, last_error_json,
                    created_at, updated_at
                ) VALUES (?, 'CONTINUE_TASK', ?, ?, ?, 'FAILED', ?, ?, ?, ?)
                """,
                (
                    new_id("action"),
                    aggregate_id,
                    f"continue-task:{binding['message_id']}",
                    json_dumps(payload),
                    now,
                    json_dumps(invalid_error),
                    now,
                    now,
                ),
            )
            connection.execute(
                """
                UPDATE outbox_actions
                SET status = 'FAILED', lease_token = NULL, lease_until = NULL,
                    last_error_json = ?, updated_at = ?
                WHERE idempotency_key = ? AND status IN ('PENDING', 'FAILED')
                """,
                (
                    json_dumps(invalid_error),
                    now,
                    f"continue-task:{binding['message_id']}",
                ),
            )
            failed.append(binding["message_id"])

        bindings = [item for item in all_bindings if "invalid_error" not in item]
        by_task: dict[str, list[dict[str, Any]]] = {}
        for binding in bindings:
            by_task.setdefault(binding["task_id"], []).append(binding)

        backfilled: list[str] = []
        resolved: list[dict[str, Any]] = []
        for task_id, task_bindings in sorted(by_task.items()):
            message_ids = sorted({item["message_id"] for item in task_bindings})
            if (
                len(message_ids) > 1
                or task_bindings[0].get("canonical_continuation_payload") is None
            ):
                bindings_by_message = {
                    binding["message_id"]: binding for binding in task_bindings
                }
                message_actions = [
                    (
                        message_id,
                        connection.execute(
                            "SELECT action_type, aggregate_id, payload_json, status "
                            "FROM outbox_actions WHERE idempotency_key = ?",
                            (f"continue-task:{message_id}",),
                        ).fetchone(),
                    )
                    for message_id in message_ids
                ]
                if any(
                    row is not None and row["status"] == "LEASED"
                    for _message_id, row in message_actions
                ):
                    continue
                group = self._legacy_work_request_binding_group(task_id, task_bindings)
                grouped_action_key = (
                    f"continue-task:legacy:{task_id}:{group['binding_group_hash']}"
                    if group is not None
                    else None
                )
                grouped_action_prefix = f"continue-task:legacy:{task_id}:"
                grouped_actions = connection.execute(
                    "SELECT action_id, action_type, aggregate_id, idempotency_key, "
                    "payload_json, status FROM outbox_actions "
                    "WHERE substr(idempotency_key, 1, ?) = ?",
                    (len(grouped_action_prefix), grouped_action_prefix),
                ).fetchall()
                if any(row["status"] == "LEASED" for row in grouped_actions):
                    continue
                foreign_grouped_action = next(
                    (
                        row
                        for row in grouped_actions
                        if row["idempotency_key"] != grouped_action_key
                    ),
                    None,
                )
                existing_grouped_action = (
                    connection.execute(
                        "SELECT action_type, aggregate_id, payload_json, status, "
                        "last_error_json FROM outbox_actions WHERE idempotency_key = ?",
                        (grouped_action_key,),
                    ).fetchone()
                    if grouped_action_key is not None
                    else None
                )
                existing_resolution = (
                    self._matching_legacy_work_request_resolution(
                        connection, group, binding=task_bindings[0]
                    )
                    if group is not None
                    else None
                )
                per_message_collision = any(
                    row is not None
                    and not self._legacy_group_member_action_matches(
                        connection,
                        row,
                        binding=bindings_by_message[message_id],
                        allow_done=existing_resolution is not None,
                    )
                    for message_id, row in message_actions
                )
                if per_message_collision:
                    collision_error = json_dumps(
                        WorkforceError(
                            "WORK_REQUEST_LEGACY_GROUP_COLLISION",
                            "A per-message continuation key is occupied by another action type",
                            retryable=False,
                            details={"task_id": task_id},
                        ).as_dict()
                    )
                    for message_id in message_ids:
                        connection.execute(
                            "UPDATE outbox_actions SET status = 'FAILED', "
                            "lease_token = NULL, lease_until = NULL, last_error_json = ?, "
                            "updated_at = ? WHERE idempotency_key = ? AND status = 'PENDING'",
                            (
                                collision_error,
                                now,
                                f"continue-task:{message_id}",
                            ),
                        )
                recoverable_grouped_failure = (
                    existing_resolution is not None
                    and task_bindings[0]["task_status"] == "IN_PROGRESS"
                    and existing_grouped_action is not None
                    and existing_grouped_action["status"] == "FAILED"
                    and self._legacy_grouped_continuation_matches(
                        existing_grouped_action,
                        group=group,
                        receipt=existing_resolution,
                        task_status=task_bindings[0]["task_status"],
                        allow_failed=True,
                    )
                    and self._legacy_group_collision_failure_matches(
                        existing_grouped_action, task_id=task_id
                    )
                )
                if recoverable_grouped_failure:
                    connection.execute(
                        "UPDATE outbox_actions SET status = 'PENDING', available_at = ?, "
                        "lease_token = NULL, lease_until = NULL, updated_at = ? "
                        "WHERE idempotency_key = ? AND status = 'FAILED'",
                        (now, now, grouped_action_key),
                    )
                if per_message_collision or foreign_grouped_action is not None:
                    resolution = None
                elif existing_grouped_action is not None:
                    resolution = (
                        existing_resolution
                        if existing_resolution is not None
                        and (
                            recoverable_grouped_failure
                            or self._legacy_grouped_continuation_matches(
                                existing_grouped_action,
                                group=group,
                                receipt=existing_resolution,
                                task_status=task_bindings[0]["task_status"],
                            )
                        )
                        else None
                    )
                else:
                    resolution = (
                        self._resolve_legacy_work_request_binding(
                            connection,
                            group=group,
                            binding=task_bindings[0],
                            now=now,
                        )
                        if group is not None
                        else None
                    )
                if group is not None and resolution is not None:
                    if (
                        resolution["resolution"] == "TASK_CONTINUATION"
                        and task_bindings[0]["task_status"] == "IN_PROGRESS"
                    ):
                        if existing_grouped_action is None:
                            checkpoint = task_bindings[0]["baseline_checkpoint"]
                            checkpoint_hash = hashlib.sha256(
                                (checkpoint if isinstance(checkpoint, str) else "").encode(
                                    "utf-8"
                                )
                            ).hexdigest()
                            if (
                                task_bindings[0]["baseline_task_version"]
                                != resolution["task_version"]
                                or checkpoint_hash != resolution["checkpoint_hash"]
                            ):
                                resolution = None
                            else:
                                payload = {
                                    "task_id": task_id,
                                    "recipient_role_id": group["recipient_role_id"],
                                    "baseline_task_version": resolution["task_version"],
                                    "baseline_checkpoint": checkpoint,
                                    "next_action": (
                                        "Resume the exact task from its durable checkpoint."
                                    ),
                                    "legacy_binding_group": {
                                        "hash": group["binding_group_hash"],
                                        "message_ids": message_ids,
                                    },
                                }
                                connection.execute(
                                    """
                                    INSERT INTO outbox_actions(
                                        action_id, action_type, aggregate_id, idempotency_key,
                                        payload_json, status, available_at, created_at, updated_at
                                    ) VALUES (?, 'CONTINUE_TASK', ?, ?, ?, 'PENDING', ?, ?, ?)
                                    """,
                                    (
                                        new_id("action"),
                                        task_id,
                                        grouped_action_key,
                                        json_dumps(payload),
                                        now,
                                        now,
                                        now,
                                    ),
                                )
                    if resolution is None:
                        # A stale receipt cannot be rebound to a newer task checkpoint.
                        pass
                    else:
                        self._supersede_legacy_message_continuations(
                            connection, message_ids=message_ids, now=now
                        )
                        resolved.append(
                            {
                                "task_id": task_id,
                                "message_ids": message_ids,
                                "binding_group_hash": group["binding_group_hash"],
                                "resolution": resolution["resolution"],
                            }
                        )
                        continue
                failure = WorkforceError(
                    "WORK_REQUEST_TASK_BINDING_CONFLICT",
                    "One receiving task is bound to multiple acknowledged WORK_REQUEST messages without a safe legacy resolution",
                    retryable=False,
                    details={
                        "task_id": task_id,
                        "message_count": len(message_ids),
                        "message_ids": message_ids[:MAX_LEGACY_WORK_REQUEST_BINDINGS],
                        "truncated": len(message_ids) > MAX_LEGACY_WORK_REQUEST_BINDINGS,
                    },
                ).as_dict()
                connection.execute(
                    "UPDATE outbox_actions SET status = 'FAILED', lease_token = NULL, "
                    "lease_until = NULL, last_error_json = ?, updated_at = ? "
                    "WHERE substr(idempotency_key, 1, ?) = ? AND status = 'PENDING'",
                    (
                        json_dumps(
                            WorkforceError(
                                "WORK_REQUEST_LEGACY_GROUP_COLLISION",
                                "A grouped legacy continuation does not match its exact durable resolution",
                                retryable=False,
                                details={"task_id": task_id},
                            ).as_dict()
                        ),
                        now,
                        len(grouped_action_prefix),
                        grouped_action_prefix,
                    ),
                )
                for binding in task_bindings:
                    action_id = new_id("action")
                    connection.execute(
                        """
                        INSERT OR IGNORE INTO outbox_actions(
                            action_id, action_type, aggregate_id, idempotency_key,
                            payload_json, status, available_at, last_error_json,
                            created_at, updated_at
                        ) VALUES (?, 'CONTINUE_TASK', ?, ?, ?, 'FAILED', ?, ?, ?, ?)
                        """,
                        (
                            action_id,
                            task_id,
                            f"continue-task:{binding['message_id']}",
                            json_dumps(binding),
                            now,
                            json_dumps(failure),
                            now,
                            now,
                        ),
                    )
                    connection.execute(
                        """
                        UPDATE outbox_actions
                        SET status = 'FAILED', lease_token = NULL, lease_until = NULL,
                            last_error_json = ?, updated_at = ?
                        WHERE action_type = 'CONTINUE_TASK' AND idempotency_key = ?
                          AND status IN ('PENDING', 'FAILED')
                        """,
                        (
                            json_dumps(failure),
                            now,
                            f"continue-task:{binding['message_id']}",
                        ),
                    )
                failed.extend(message_ids)
                continue

            binding = task_bindings[0]
            continuation_key = f"continue-task:{binding['message_id']}"
            existing_action = connection.execute(
                "SELECT action_type, aggregate_id, payload_json, status "
                "FROM outbox_actions WHERE idempotency_key = ?",
                (continuation_key,),
            ).fetchone()
            if binding["task_status"] in {"DONE", "BLOCKED"}:
                if existing_action is None or existing_action["status"] == "LEASED":
                    continue
                if self._evidenced_terminal_single_continuation_matches(
                    existing_action, binding=binding
                ):
                    if (
                        existing_action["status"] == "FAILED"
                        or self._legacy_single_continuation_has_obsolete_shape(
                            existing_action, binding=binding
                        )
                    ):
                        connection.execute(
                            "UPDATE outbox_actions SET status = 'DONE', lease_token = NULL, "
                            "lease_until = NULL, last_error_json = NULL, updated_at = ? "
                            "WHERE idempotency_key = ? AND status IN ('PENDING', 'FAILED')",
                            (now, continuation_key),
                        )
                continue
            if not (
                binding["task_status"] == "IN_PROGRESS"
                and binding["ack_status"] == "IN_PROGRESS"
            ):
                continue
            if existing_action is not None:
                if existing_action["status"] == "LEASED":
                    continue
                if not self._legacy_single_continuation_matches(
                    existing_action, binding=binding
                ):
                    failure = WorkforceError(
                        "WORK_REQUEST_LEGACY_GROUP_COLLISION",
                        "A continuation key does not match its exact legacy task binding",
                        retryable=False,
                        details={"message_id": binding["message_id"]},
                    ).as_dict()
                    connection.execute(
                        "UPDATE outbox_actions SET status = 'FAILED', "
                        "lease_token = NULL, lease_until = NULL, last_error_json = ?, "
                        "updated_at = ? WHERE idempotency_key = ? AND status = 'PENDING'",
                        (json_dumps(failure), now, continuation_key),
                    )
                    failed.append(binding["message_id"])
                    continue
                continue
            connection.execute(
                """
                INSERT OR IGNORE INTO outbox_actions(
                    action_id, action_type, aggregate_id, idempotency_key, payload_json,
                    status, available_at, created_at, updated_at
                ) VALUES (?, 'CONTINUE_TASK', ?, ?, ?, 'PENDING', ?, ?, ?)
                """,
                (
                    new_id("action"),
                    task_id,
                    continuation_key,
                    json_dumps(binding["canonical_continuation_payload"]),
                    now,
                    now,
                    now,
                ),
            )
            if connection.execute("SELECT changes()").fetchone()[0] == 1:
                backfilled.append(binding["message_id"])
        return sorted(backfilled), sorted(set(failed)), resolved

    def reconcile_fast(self) -> dict[str, Any]:
        """Recover only expiring ledgers; safe for latency-bounded lifecycle Hooks."""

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
            requeued_outbox = connection.execute("SELECT changes()").fetchone()[0]
        return {
            "requeued_messages": requeued_messages,
            "requeued_outbox": requeued_outbox,
        }

    def reconcile(self) -> dict[str, Any]:
        database = self._db()
        now = utc_now()
        with database.immediate() as connection:
            self._ensure_work_request_checkpoint_cutover(connection, now=now)
            dead_lettered_messages = self._dead_letter_completed_legacy_work_requests(
                connection, now=now
            )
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
            reclaimed_organization_slots = self._reclaim_expired_organization_candidates(
                connection, now=now
            )
            (
                backfilled_task_continuations,
                failed_task_continuations,
                resolved_legacy_work_request_groups,
            ) = self._reconcile_v3_work_request_continuations(
                connection, now=now
            )
            retried_failed_outbox: list[str] = []
            failed_actions = connection.execute(
                "SELECT action_id, last_error_json FROM outbox_actions WHERE status = 'FAILED'"
            ).fetchall()
            for failed_action in failed_actions:
                try:
                    failure = json.loads(failed_action["last_error_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    failure = {}
                if not isinstance(failure, dict):
                    failure = {}
                code = failure.get("code")
                message = failure.get("message", "")
                recoverable_codes = {
                    "APP_SERVER_EXECUTABLE_NOT_FOUND",
                    "APP_SERVER_START_FAILED",
                    "APP_SERVER_NOT_STARTED",
                    "APP_SERVER_CLOSED",
                    "APP_SERVER_WRITE_FAILED",
                    "APP_SERVER_READ_FAILED",
                    "APP_SERVER_TIMEOUT",
                    "APP_SERVER_UNAVAILABLE",
                    "APP_SERVER_TURN_INCOMPLETE",
                    "AUTO_MODE_NOT_READY",
                }
                remote_recovery_tokens = {
                    "auth",
                    "credential",
                    "sign in",
                    "login",
                    "permission",
                    "access denied",
                    "temporarily unavailable",
                    "try again",
                    "busy",
                }
                externally_recoverable = bool(failure.get("retryable")) or code in recoverable_codes
                if code == "APP_SERVER_REMOTE_ERROR" and isinstance(message, str):
                    normalized_message = message.casefold()
                    legacy_workspace_write_enum = (
                        "unknown variant `workspacewrite`" in normalized_message
                        and "`workspace-write`" in normalized_message
                    )
                    externally_recoverable = externally_recoverable or any(
                        token in normalized_message for token in remote_recovery_tokens
                    ) or legacy_workspace_write_enum
                if not externally_recoverable:
                    continue
                connection.execute(
                    """
                    UPDATE outbox_actions
                    SET status = 'PENDING', lease_token = NULL, lease_until = NULL,
                        available_at = ?, updated_at = ?
                    WHERE action_id = ? AND status = 'FAILED'
                    """,
                    (now, now, failed_action["action_id"]),
                )
                if connection.execute("SELECT changes()").fetchone()[0] == 1:
                    retried_failed_outbox.append(failed_action["action_id"])
                    connection.execute(
                        """
                        INSERT INTO audit_events(audit_id, event_type, details_json, created_at)
                        VALUES (?, 'FAILED_OUTBOX_RETRIED', ?, ?)
                        """,
                        (
                            new_id("audit"),
                            json_dumps(
                                {
                                    "action_id": failed_action["action_id"],
                                    "previous_error": failure,
                                }
                            ),
                            now,
                        ),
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

        organization_repairs: list[str] = []
        try:
            initial_derived_issues = self._organization_derived_file_issues()
        except WorkforceError as exc:
            initial_derived_issues = []
            errors.append(
                {
                    "scope": "organization_derived_files",
                    "code": exc.code,
                    "error": exc.message,
                }
            )
        try:
            organization_repairs.extend(self._repair_organization_derived_files())
        except WorkforceError as exc:
            errors.append(
                {
                    "scope": "organization_derived_files",
                    "code": exc.code,
                    "error": exc.message,
                }
            )
        try:
            self.render_views()
            organization_repairs.extend(
                issue["path"]
                for issue in initial_derived_issues
                if issue.get("code") == "ORGANIZATION_VIEW_MISSING_OR_STALE"
                and isinstance(issue.get("path"), str)
            )
        except (OSError, WorkforceError) as exc:
            errors.append(
                {
                    "scope": "organization_views",
                    "code": getattr(exc, "code", "VIEW_RENDER_FAILED"),
                    "error": str(exc),
                }
            )
        try:
            remaining_derived_issues = self._organization_derived_file_issues()
        except WorkforceError as exc:
            remaining_derived_issues = [
                {"code": exc.code, "message": exc.message, "details": exc.details}
            ]
        return {
            "sealed_handoffs": sealed,
            "repaired_handoffs": repaired_handoffs,
            "invalid_handoffs": invalid_handoffs,
            "invalid_archives": invalid_archives,
            "dead_lettered_messages": dead_lettered_messages,
            "requeued_messages": requeued_messages,
            "reclaimed_organization_slots": reclaimed_organization_slots,
            "backfilled_task_continuations": backfilled_task_continuations,
            "failed_task_continuations": failed_task_continuations,
            "resolved_legacy_work_request_groups": resolved_legacy_work_request_groups,
            "retried_failed_outbox": retried_failed_outbox,
            "repaired_organization_files": sorted(set(organization_repairs)),
            "organization_derived_file_issues": remaining_derived_issues,
            "errors": errors,
            "invariant_violations": self.check_invariants(),
        }

    def render_views(self) -> None:
        database = self._db()
        with database.immediate() as connection:
            employees = connection.execute(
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

            tasks = connection.execute(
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
            atomic_write_text(
                self.state_root / "views" / "task-table.md",
                "\n".join(task_lines) + "\n",
            )

            try:
                organization = self.organization_status()
            except WorkforceError as exc:
                if exc.code != "ORGANIZATION_NOT_CONFIGURED":
                    raise
                organization_lines = [
                    "# Organization Status",
                    "",
                    "No organization template is configured.",
                ]
            else:
                organization_lines = [
                    "# Organization Status",
                    "",
                    f"- Organization ID: `{organization['organization_id']}`",
                    f"- Template: `{organization['template_id']}` v{organization['template_version']}",
                    f"- Template hash: `{organization['template_hash']}`",
                    f"- Status: `{organization['status']}`",
                    f"- Ownership: `{organization['ownership']['status']}` revision {organization['ownership']['revision']}",
                    f"- Missing roles: {organization['missing_roles']}",
                    "",
                    "| Batch | Slot ID | Alias | Role ID | Employee ID | State | Handbook | Drift |",
                    "|---:|---|---|---|---|---|---|---|",
                ]
                for slot in organization["slots"]:
                    organization_lines.append(
                        f"| {slot['batch']} | {slot['slot_id']} | {slot['alias']} | {slot['role_id']} | "
                        f"{slot['employee_id'] or ''} | {slot['state']} | v{slot['handbook_version']} | "
                        f"{'YES' if slot['template_drift'] else 'NO'} |"
                    )
            atomic_write_text(
                self.state_root / "views" / "organization-status.md",
                "\n".join(organization_lines) + "\n",
            )
    @staticmethod
    def _assert_outbox_lease(
        connection: sqlite3.Connection,
        outbox_lease: dict[str, str] | None,
        *,
        expected_action_type: str | None = None,
        expected_aggregate_id: str | None = None,
        expected_payload: dict[str, Any] | None = None,
    ) -> sqlite3.Row | None:
        if outbox_lease is None:
            return None
        action_id = outbox_lease.get("action_id")
        lease_token = outbox_lease.get("lease_token")
        if not action_id or not lease_token:
            raise WorkforceError("STALE_LEASE", "The outbox lease context is incomplete")
        row = connection.execute(
            """
            SELECT * FROM outbox_actions
            WHERE action_id = ? AND status = 'LEASED' AND lease_token = ?
              AND lease_until > ?
            """,
            (action_id, lease_token, utc_now()),
        ).fetchone()
        if row is None:
            raise WorkforceError(
                "STALE_LEASE", "The outbox lease is missing, expired, or replaced"
            )
        payload: Any = None
        if expected_payload is not None:
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, json.JSONDecodeError):
                payload = None
        if (
            (expected_action_type is not None and row["action_type"] != expected_action_type)
            or (expected_aggregate_id is not None and row["aggregate_id"] != expected_aggregate_id)
            or (
                expected_payload is not None
                and (
                    not isinstance(payload, dict)
                    or any(payload.get(key) != value for key, value in expected_payload.items())
                )
            )
        ):
            raise WorkforceError(
                "OUTBOX_ACTION_MISMATCH",
                "The lease does not belong to this lifecycle action",
                details={
                    "action_id": row["action_id"],
                    "actual_action_type": row["action_type"],
                    "actual_aggregate_id": row["aggregate_id"],
                    "expected_action_type": expected_action_type,
                    "expected_aggregate_id": expected_aggregate_id,
                },
            )
        return row

    @classmethod
    def _assert_archive_outbox_lease(
        cls,
        connection: sqlite3.Connection,
        outbox_lease: dict[str, str] | None,
        *,
        employee_id: str,
        native_thread_id: str,
        archive_row: sqlite3.Row | None,
        rotation_id: str | None = None,
    ) -> None:
        if outbox_lease is None:
            return
        action = cls._assert_outbox_lease(
            connection,
            outbox_lease,
            expected_action_type="ARCHIVE_EMPLOYEE",
            expected_aggregate_id=archive_row["archive_id"] if archive_row is not None else None,
            expected_payload={"employee_id": employee_id, "thread_id": native_thread_id},
        )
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
            and (rotation_id is None or rotation["rotation_id"] == rotation_id)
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
