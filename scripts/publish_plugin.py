#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


MANIFEST_NAME = ".publish-manifest.json"
OPERATION_MARKER_NAME = ".publish-operation.json"
PLUGIN_NAME = "agent-workforce"
JOURNAL_NAME = ".agent-workforce.publish-journal.json"
JOURNAL_PHASES = {"PREPARED", "OLD_BACKED_UP", "NEW_INSTALLED"}
OPERATION_ID = re.compile(r"^[0-9a-f]{32}$")
IGNORED_PARTS = {".git", "__pycache__", ".pytest_cache"}
SOURCE_IGNORED_NAMES = {".coverage"}
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")


class PublishError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": self.details}


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _is_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    attributes = getattr(path.lstat(), "st_file_attributes", 0)
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & flag)


def _iter_files(root: Path, *, source_filter: bool = False) -> list[Path]:
    files: list[Path] = []
    for current, directory_names, file_names in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        if _is_reparse(current_path):
            raise PublishError("REPARSE_POINT", f"Reparse points are not publishable: {current_path}")
        kept_directories = []
        for name in directory_names:
            child = current_path / name
            if source_filter and name in IGNORED_PARTS:
                continue
            if _is_reparse(child):
                raise PublishError("REPARSE_POINT", f"Reparse points are not publishable: {child}")
            kept_directories.append(name)
        directory_names[:] = kept_directories
        for name in file_names:
            path = current_path / name
            if path == root / MANIFEST_NAME:
                continue
            if source_filter and path == root / OPERATION_MARKER_NAME:
                continue
            if source_filter and (
                name in SOURCE_IGNORED_NAMES or name.endswith((".pyc", ".pyo"))
            ):
                continue
            if _is_reparse(path):
                raise PublishError("REPARSE_POINT", f"Links are not publishable: {path}")
            files.append(path)
    return sorted(files, key=lambda value: value.relative_to(root).as_posix())


def _inventory(root: Path, *, source_filter: bool = False) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): _sha256(path)
        for path in _iter_files(root, source_filter=source_filter)
    }


def _operation_marker_matches(root: Path, operation_id: str) -> bool:
    marker_path = root / OPERATION_MARKER_NAME
    try:
        if not root.is_dir() or _is_reparse(root):
            return False
        if not marker_path.is_file() or _is_reparse(marker_path):
            return False
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return False
    return marker == {
        "schema_version": 1,
        "plugin_name": PLUGIN_NAME,
        "operation_id": operation_id,
    }


def _installed_artifact_matches(root: Path, operation_id: str) -> bool:
    if not _operation_marker_matches(root, operation_id):
        return False
    try:
        manifest = json.loads((root / MANIFEST_NAME).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError):
        return False
    return (
        isinstance(manifest, dict)
        and manifest.get("plugin_name") == PLUGIN_NAME
        and manifest.get("operation_id") == operation_id
    )


def _operation_mirror_is_valid(root: Path, operation_id: str) -> bool:
    return _installed_artifact_matches(root, operation_id) and _mirror_is_valid(root)


def _assert_safe_target(target: Path, allowed_parent: Path, plugin_name: str) -> None:
    parent = allowed_parent.resolve()
    resolved = target.resolve(strict=False)
    try:
        relative = resolved.relative_to(parent)
    except ValueError as exc:
        raise PublishError("UNSAFE_TARGET", f"Target escapes allowed plugin directory: {target}") from exc
    if len(relative.parts) != 1 or relative.name != plugin_name:
        raise PublishError(
            "UNSAFE_TARGET",
            "Target must be the named plugin directly under the allowed plugin directory",
            details={"target": str(resolved), "allowed_parent": str(parent)},
        )
    if (target.exists() or target.is_symlink()) and _is_reparse(target):
        raise PublishError("REPARSE_POINT", f"Target cannot be a reparse point: {target}")


def _validate_source(source: Path) -> dict[str, Any]:
    if not source.is_dir() or _is_reparse(source):
        raise PublishError("INVALID_SOURCE", f"Plugin source is not a regular directory: {source}")
    manifest_path = source / ".codex-plugin" / "plugin.json"
    skill_path = source / "skills" / "manage-agent-workforce" / "SKILL.md"
    try:
        plugin = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PublishError("INVALID_PLUGIN", "plugin.json is missing or invalid") from exc
    name = plugin.get("name")
    version = plugin.get("version")
    if (
        name != PLUGIN_NAME
        or name != source.name
        or not isinstance(version, str)
        or not SEMVER.fullmatch(version)
    ):
        raise PublishError(
            "INVALID_PLUGIN",
            "Plugin name must match its directory and version must be SemVer",
        )
    try:
        skill_text = skill_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise PublishError("INVALID_PLUGIN", "manage-agent-workforce SKILL.md is missing") from exc
    if "[TODO" in skill_text or "name: manage-agent-workforce" not in skill_text:
        raise PublishError("INVALID_PLUGIN", "Skill metadata is incomplete")
    _iter_files(source, source_filter=True)
    return {"name": name, "version": version}


def _verify_mirror_no_recovery(target: str | Path) -> dict[str, Any]:
    root = Path(target).resolve()
    manifest_path = root / MANIFEST_NAME
    problems: list[str] = []
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {"valid": False, "problems": ["publish manifest is missing or invalid"]}
    expected = manifest.get("files")
    if not isinstance(expected, dict):
        return {"valid": False, "problems": ["publish manifest file inventory is invalid"]}
    actual = _inventory(root)
    unmanaged = sorted(set(actual) - set(expected))
    missing = sorted(set(expected) - set(actual))
    modified = sorted(path for path in set(actual) & set(expected) if actual[path] != expected[path])
    if unmanaged:
        problems.append("unmanaged files: " + ", ".join(unmanaged))
    if missing:
        problems.append("missing files: " + ", ".join(missing))
    if modified:
        problems.append("modified files: " + ", ".join(modified))
    operation_id = manifest.get("operation_id")
    if operation_id is not None and (
        not isinstance(operation_id, str)
        or not OPERATION_ID.fullmatch(operation_id)
        or not _operation_marker_matches(root, operation_id)
    ):
        problems.append("publish operation provenance is invalid")
    return {
        "valid": not problems,
        "plugin_name": manifest.get("plugin_name"),
        "version": manifest.get("version"),
        "operation_id": operation_id,
        "file_count": len(expected),
        "problems": problems,
    }


def verify_mirror(
    target: str | Path,
    *,
    allowed_parent: str | Path | None = None,
) -> dict[str, Any]:
    requested = Path(target)
    allowed = (
        Path(allowed_parent).resolve()
        if allowed_parent is not None
        else requested.parent.resolve()
    )
    _assert_safe_target(requested, allowed, PLUGIN_NAME)
    root = requested.resolve(strict=False)
    _recover_publish(allowed, root)
    return _verify_mirror_no_recovery(root)


def _assert_existing_mirror_clean(target: Path) -> None:
    manifest_path = target / MANIFEST_NAME
    if not manifest_path.is_file():
        raise PublishError(
            "UNMANAGED_TARGET",
            "Existing target has no publisher manifest and will not be overwritten",
        )
    verification = _verify_mirror_no_recovery(target)
    if verification["valid"]:
        return
    unmanaged = [item for item in verification["problems"] if item.startswith("unmanaged files:")]
    code = "UNMANAGED_FILES" if unmanaged else "MIRROR_MODIFIED"
    raise PublishError(code, "Existing mirror does not match its managed manifest", details=verification)


def _set_files_read_only(root: Path) -> None:
    for path in _iter_files(root):
        path.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
    manifest = root / MANIFEST_NAME
    if manifest.is_file():
        manifest.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)


def _safe_remove_tree(path: Path, allowed_parent: Path, *, operation_id: str) -> None:
    if not path.exists():
        return
    resolved = path.resolve()
    parent = allowed_parent.resolve()
    try:
        relative = resolved.relative_to(parent)
    except ValueError as exc:
        raise PublishError("UNSAFE_TARGET", f"Refusing to remove path outside staging parent: {path}") from exc
    if (
        len(relative.parts) != 1
        or relative.name != f".agent-workforce.stage-{operation_id}"
        or not _operation_marker_matches(path, operation_id)
    ):
        raise PublishError("UNSAFE_TARGET", f"Refusing to remove non-staging path: {path}")

    def make_writable_and_retry(function, failed_path, _error_info):
        Path(failed_path).chmod(stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
        function(failed_path)

    shutil.rmtree(path, onerror=make_writable_and_retry)


def _journal_path(allowed_parent: Path) -> Path:
    return allowed_parent / JOURNAL_NAME


def _validate_journal(journal: Any) -> dict[str, Any]:
    required = {"schema_version", "plugin_name", "operation_id", "phase", "had_target"}
    if not isinstance(journal, dict) or set(journal) != required:
        raise PublishError("PUBLISH_JOURNAL_INVALID", "Publish journal has an invalid shape")
    operation_id = journal.get("operation_id")
    if (
        journal.get("schema_version") != 1
        or journal.get("plugin_name") != PLUGIN_NAME
        or not isinstance(operation_id, str)
        or not OPERATION_ID.fullmatch(operation_id)
        or journal.get("phase") not in JOURNAL_PHASES
        or type(journal.get("had_target")) is not bool
    ):
        raise PublishError("PUBLISH_JOURNAL_INVALID", "Publish journal contains invalid values")
    return journal


def _write_publish_journal(allowed_parent: Path, journal: dict[str, Any]) -> None:
    payload = _validate_journal(journal)
    destination = _journal_path(allowed_parent)
    if destination.exists() and _is_reparse(destination):
        raise PublishError("PUBLISH_JOURNAL_INVALID", "Publish journal cannot be a reparse point")
    temporary = allowed_parent / f".agent-workforce.publish-journal.tmp-{uuid.uuid4().hex}"
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary.exists():
            temporary.unlink()


def _load_publish_journal(allowed_parent: Path) -> dict[str, Any] | None:
    path = _journal_path(allowed_parent)
    if not path.exists() and not path.is_symlink():
        return None
    if _is_reparse(path):
        raise PublishError("PUBLISH_JOURNAL_INVALID", "Publish journal cannot be a reparse point")
    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PublishError("PUBLISH_JOURNAL_INVALID", "Publish journal is unreadable") from exc
    return _validate_journal(journal)


def _operation_paths(
    allowed_parent: Path,
    journal: dict[str, Any],
) -> tuple[Path, Path | None]:
    operation_id = journal["operation_id"]
    stage = allowed_parent / f".agent-workforce.stage-{operation_id}"
    backup = (
        allowed_parent / f"agent-workforce.backup-{operation_id}"
        if journal["had_target"]
        else None
    )
    for path in (stage, backup):
        if path is None:
            continue
        resolved = path.resolve(strict=False)
        if resolved.parent != allowed_parent or resolved.name != path.name:
            raise PublishError("PUBLISH_JOURNAL_INVALID", "Publish journal path escapes the allowed parent")
        if path.exists() and _is_reparse(path):
            raise PublishError("PUBLISH_JOURNAL_INVALID", "Publish journal path cannot be a reparse point")
    return stage, backup


def _clear_publish_journal(allowed_parent: Path) -> None:
    path = _journal_path(allowed_parent)
    if path.exists():
        if _is_reparse(path):
            raise PublishError("PUBLISH_JOURNAL_INVALID", "Publish journal cannot be a reparse point")
        path.unlink()


def _mirror_is_valid(path: Path) -> bool:
    try:
        verification = _verify_mirror_no_recovery(path)
    except (OSError, PublishError):
        return False
    return verification["valid"] and verification.get("plugin_name") == PLUGIN_NAME


def _raise_recovery_conflict(message: str) -> None:
    raise PublishError("PUBLISH_RECOVERY_CONFLICT", message)


def _restore_backup(
    allowed_parent: Path,
    target: Path,
    stage: Path,
    backup: Path,
    *,
    operation_id: str,
) -> None:
    if not backup.exists() or not _mirror_is_valid(backup):
        _raise_recovery_conflict("The previous mirror backup is missing or invalid")
    if target.exists():
        if stage.exists():
            _raise_recovery_conflict("Both the installed target and rollback stage exist")
        if not _installed_artifact_matches(target, operation_id):
            _raise_recovery_conflict(
                "The installed target does not belong to the interrupted publish operation"
            )
        os.replace(target, stage)
    os.replace(backup, target)
    if not _mirror_is_valid(target):
        _raise_recovery_conflict("The restored mirror failed verification")
    if stage.exists():
        _safe_remove_tree(stage, allowed_parent, operation_id=operation_id)
    _clear_publish_journal(allowed_parent)


def _discard_new_install(
    allowed_parent: Path,
    target: Path,
    stage: Path,
    *,
    operation_id: str,
) -> None:
    if target.exists():
        if stage.exists():
            _raise_recovery_conflict("Both the installed target and rollback stage exist")
        if not _installed_artifact_matches(target, operation_id):
            _raise_recovery_conflict(
                "The installed target does not belong to the interrupted publish operation"
            )
        os.replace(target, stage)
    if stage.exists():
        _safe_remove_tree(stage, allowed_parent, operation_id=operation_id)
    _clear_publish_journal(allowed_parent)


def _recover_publish(
    allowed_parent: Path,
    target: Path,
    *,
    prefer_rollback: bool = False,
) -> None:
    journal = _load_publish_journal(allowed_parent)
    if journal is None:
        return
    _assert_safe_target(target, allowed_parent, PLUGIN_NAME)
    stage, backup = _operation_paths(allowed_parent, journal)
    operation_id = journal["operation_id"]
    target_exists = target.exists()
    stage_exists = stage.exists()
    backup_exists = backup is not None and backup.exists()

    if stage_exists:
        if not _operation_mirror_is_valid(stage, operation_id):
            _raise_recovery_conflict(
                "The staging directory does not belong to the interrupted publish operation"
            )
        if target_exists and backup_exists:
            _raise_recovery_conflict("Target, stage, and backup all exist")
        if not target_exists and backup_exists:
            _restore_backup(
                allowed_parent,
                target,
                stage,
                backup,
                operation_id=operation_id,
            )
            return
        if target_exists and not backup_exists:
            if (
                journal["had_target"]
                and _mirror_is_valid(target)
                and not _installed_artifact_matches(target, operation_id)
            ):
                _safe_remove_tree(stage, allowed_parent, operation_id=operation_id)
                _clear_publish_journal(allowed_parent)
                return
            _raise_recovery_conflict("Recovery cannot identify a valid previous mirror")
        if not journal["had_target"]:
            _safe_remove_tree(stage, allowed_parent, operation_id=operation_id)
            _clear_publish_journal(allowed_parent)
            return
        _raise_recovery_conflict("The previous mirror backup is missing")

    if not target_exists:
        if backup_exists:
            _restore_backup(
                allowed_parent,
                target,
                stage,
                backup,
                operation_id=operation_id,
            )
            return
        if not journal["had_target"]:
            _clear_publish_journal(allowed_parent)
            return
        _raise_recovery_conflict("Both the target and previous mirror backup are missing")

    if not _installed_artifact_matches(target, operation_id):
        if journal["had_target"] and not backup_exists and _mirror_is_valid(target):
            _clear_publish_journal(allowed_parent)
            return
        _raise_recovery_conflict(
            "The installed target does not belong to the interrupted publish operation"
        )

    if prefer_rollback:
        if backup_exists:
            _restore_backup(
                allowed_parent,
                target,
                stage,
                backup,
                operation_id=operation_id,
            )
            return
        if not journal["had_target"]:
            _discard_new_install(
                allowed_parent,
                target,
                stage,
                operation_id=operation_id,
            )
            return
        _raise_recovery_conflict("The previous mirror backup is missing")

    if _mirror_is_valid(target):
        try:
            _set_files_read_only(target)
        except Exception:
            if backup_exists:
                _restore_backup(
                    allowed_parent,
                    target,
                    stage,
                    backup,
                    operation_id=operation_id,
                )
                return
            if not journal["had_target"]:
                _discard_new_install(
                    allowed_parent,
                    target,
                    stage,
                    operation_id=operation_id,
                )
                return
            raise
        if not _mirror_is_valid(target):
            _raise_recovery_conflict("The installed mirror changed during recovery")
        _clear_publish_journal(allowed_parent)
        return

    if backup_exists:
        _restore_backup(
            allowed_parent,
            target,
            stage,
            backup,
            operation_id=operation_id,
        )
        return
    if not journal["had_target"]:
        _discard_new_install(
            allowed_parent,
            target,
            stage,
            operation_id=operation_id,
        )
        return
    _raise_recovery_conflict("Neither the installed target nor previous backup is valid")


def publish(
    source: str | Path,
    target: str | Path,
    *,
    allowed_parent: str | Path,
) -> dict[str, Any]:
    requested_target = Path(target)
    allowed_path = Path(allowed_parent).resolve()
    _assert_safe_target(requested_target, allowed_path, PLUGIN_NAME)
    target_path = requested_target.resolve(strict=False)
    allowed_path.mkdir(parents=True, exist_ok=True)
    _recover_publish(allowed_path, target_path)

    source_path = Path(source).resolve()
    plugin = _validate_source(source_path)
    if target_path.exists():
        _assert_existing_mirror_clean(target_path)

    source_inventory = _inventory(source_path, source_filter=True)
    operation_id = uuid.uuid4().hex
    stage = allowed_path / f".agent-workforce.stage-{operation_id}"
    had_target = target_path.exists()
    backup = (
        allowed_path / f"agent-workforce.backup-{operation_id}"
        if had_target
        else None
    )
    journal = {
        "schema_version": 1,
        "plugin_name": PLUGIN_NAME,
        "operation_id": operation_id,
        "phase": "PREPARED",
        "had_target": had_target,
    }
    finalizing = False
    stage_created = False
    try:
        stage.mkdir()
        stage_created = True
        (stage / OPERATION_MARKER_NAME).write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "plugin_name": PLUGIN_NAME,
                    "operation_id": operation_id,
                },
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        for relative in source_inventory:
            source_file = source_path / Path(relative)
            destination = stage / Path(relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_file, destination)
        inventory = dict(source_inventory)
        inventory[OPERATION_MARKER_NAME] = _sha256(stage / OPERATION_MARKER_NAME)
        publish_manifest = {
            "schema_version": 1,
            "plugin_name": plugin["name"],
            "version": plugin["version"],
            "operation_id": operation_id,
            "published_at": _utc_now(),
            "source_root": str(source_path),
            "files": inventory,
        }
        (stage / MANIFEST_NAME).write_text(
            json.dumps(publish_manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        staged_verification = _verify_mirror_no_recovery(stage)
        if not staged_verification["valid"]:
            raise PublishError("STAGE_VERIFICATION_FAILED", "Staged mirror hash verification failed", details=staged_verification)

        _write_publish_journal(allowed_path, journal)
        if had_target:
            assert backup is not None
            os.replace(target_path, backup)
        journal["phase"] = "OLD_BACKED_UP"
        _write_publish_journal(allowed_path, journal)
        os.replace(stage, target_path)
        journal["phase"] = "NEW_INSTALLED"
        _write_publish_journal(allowed_path, journal)

        finalizing = True
        final_verification = _verify_mirror_no_recovery(target_path)
        if not final_verification["valid"]:
            raise PublishError(
                "PUBLISH_VERIFICATION_FAILED",
                "Published mirror hash verification failed",
                details=final_verification,
            )
        _set_files_read_only(target_path)
        if not _mirror_is_valid(target_path):
            raise PublishError(
                "PUBLISH_VERIFICATION_FAILED",
                "Published mirror changed during read-only finalization",
            )
        _clear_publish_journal(allowed_path)
        return {
            "plugin_name": plugin["name"],
            "version": plugin["version"],
            "source": str(source_path),
            "target": str(target_path),
            "file_count": len(inventory),
            "backup": str(backup) if backup else None,
            "verified": True,
        }
    except Exception as publish_error:
        if _journal_path(allowed_path).exists():
            try:
                _recover_publish(
                    allowed_path,
                    target_path,
                    prefer_rollback=finalizing,
                )
            except Exception as recovery_error:
                raise PublishError(
                    "PUBLISH_ROLLBACK_FAILED",
                    "Publishing failed and its journal could not be recovered",
                    details={
                        "publish_error": repr(publish_error),
                        "recovery_error": repr(recovery_error),
                        "backup": str(backup) if backup else None,
                    },
                ) from recovery_error
        raise
    finally:
        if stage_created and stage.exists() and not _journal_path(allowed_path).exists():
            if _operation_marker_matches(stage, operation_id):
                _safe_remove_tree(stage, allowed_path, operation_id=operation_id)


def main() -> int:
    plugin_root = Path(__file__).resolve().parents[1]
    user_profile = Path(os.environ.get("USERPROFILE", Path.home()))
    default_parent = user_profile / "plugins"
    parser = argparse.ArgumentParser(description="Safely publish Agent Workforce to the personal plugin mirror")
    parser.add_argument("--source", default=str(plugin_root))
    parser.add_argument("--target", default=str(default_parent / "agent-workforce"))
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args()
    try:
        if args.verify_only:
            result = verify_mirror(args.target, allowed_parent=default_parent)
            if not result["valid"]:
                raise PublishError("MIRROR_INVALID", "Mirror verification failed", details=result)
        else:
            result = publish(args.source, args.target, allowed_parent=default_parent)
    except PublishError as exc:
        print(json.dumps({"ok": False, "error": exc.as_dict()}, ensure_ascii=False, sort_keys=True))
        return 2
    print(json.dumps({"ok": True, "data": result}, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
