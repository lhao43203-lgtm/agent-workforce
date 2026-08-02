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
IGNORED_PARTS = {".git", "__pycache__", ".pytest_cache"}
IGNORED_NAMES = {MANIFEST_NAME, ".coverage"}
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


def _iter_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for current, directory_names, file_names in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        if _is_reparse(current_path):
            raise PublishError("REPARSE_POINT", f"Reparse points are not publishable: {current_path}")
        kept_directories = []
        for name in directory_names:
            child = current_path / name
            if name in IGNORED_PARTS:
                continue
            if _is_reparse(child):
                raise PublishError("REPARSE_POINT", f"Reparse points are not publishable: {child}")
            kept_directories.append(name)
        directory_names[:] = kept_directories
        for name in file_names:
            path = current_path / name
            if name in IGNORED_NAMES or name.endswith((".pyc", ".pyo")):
                continue
            if _is_reparse(path):
                raise PublishError("REPARSE_POINT", f"Links are not publishable: {path}")
            files.append(path)
    return sorted(files, key=lambda value: value.relative_to(root).as_posix())


def _inventory(root: Path) -> dict[str, str]:
    return {path.relative_to(root).as_posix(): _sha256(path) for path in _iter_files(root)}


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
    if target.exists() and _is_reparse(target):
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
    if name != source.name or not isinstance(version, str) or not SEMVER.fullmatch(version):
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
    _iter_files(source)
    return {"name": name, "version": version}


def verify_mirror(target: str | Path) -> dict[str, Any]:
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
    return {
        "valid": not problems,
        "plugin_name": manifest.get("plugin_name"),
        "version": manifest.get("version"),
        "file_count": len(expected),
        "problems": problems,
    }


def _assert_existing_mirror_clean(target: Path) -> None:
    manifest_path = target / MANIFEST_NAME
    if not manifest_path.is_file():
        raise PublishError(
            "UNMANAGED_TARGET",
            "Existing target has no publisher manifest and will not be overwritten",
        )
    verification = verify_mirror(target)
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


def _safe_remove_tree(path: Path, allowed_parent: Path) -> None:
    if not path.exists():
        return
    resolved = path.resolve()
    parent = allowed_parent.resolve()
    try:
        relative = resolved.relative_to(parent)
    except ValueError as exc:
        raise PublishError("UNSAFE_TARGET", f"Refusing to remove path outside staging parent: {path}") from exc
    if len(relative.parts) != 1 or not relative.name.startswith(".agent-workforce.stage-"):
        raise PublishError("UNSAFE_TARGET", f"Refusing to remove non-staging path: {path}")
    shutil.rmtree(path)


def publish(
    source: str | Path,
    target: str | Path,
    *,
    allowed_parent: str | Path,
) -> dict[str, Any]:
    source_path = Path(source).resolve()
    target_path = Path(target).resolve(strict=False)
    allowed_path = Path(allowed_parent).resolve()
    plugin = _validate_source(source_path)
    _assert_safe_target(target_path, allowed_path, plugin["name"])
    allowed_path.mkdir(parents=True, exist_ok=True)
    if target_path.exists():
        _assert_existing_mirror_clean(target_path)

    inventory = _inventory(source_path)
    stage = allowed_path / f".agent-workforce.stage-{uuid.uuid4().hex}"
    backup: Path | None = None
    try:
        stage.mkdir()
        for relative in inventory:
            source_file = source_path / Path(relative)
            destination = stage / Path(relative)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source_file, destination)
        publish_manifest = {
            "schema_version": 1,
            "plugin_name": plugin["name"],
            "version": plugin["version"],
            "published_at": _utc_now(),
            "source_root": str(source_path),
            "files": inventory,
        }
        (stage / MANIFEST_NAME).write_text(
            json.dumps(publish_manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        staged_verification = verify_mirror(stage)
        if not staged_verification["valid"]:
            raise PublishError("STAGE_VERIFICATION_FAILED", "Staged mirror hash verification failed", details=staged_verification)

        if target_path.exists():
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            backup = allowed_path / f"agent-workforce.backup-{plugin['version']}-{stamp}-{uuid.uuid4().hex[:8]}"
            os.replace(target_path, backup)
        try:
            os.replace(stage, target_path)
        except Exception:
            if backup is not None and backup.exists() and not target_path.exists():
                os.replace(backup, target_path)
            raise
        final_verification = verify_mirror(target_path)
        if not final_verification["valid"]:
            raise PublishError("PUBLISH_VERIFICATION_FAILED", "Published mirror hash verification failed", details=final_verification)
        _set_files_read_only(target_path)
        return {
            "plugin_name": plugin["name"],
            "version": plugin["version"],
            "source": str(source_path),
            "target": str(target_path),
            "file_count": len(inventory),
            "backup": str(backup) if backup else None,
            "verified": True,
        }
    finally:
        if stage.exists():
            _safe_remove_tree(stage, allowed_path)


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
            result = verify_mirror(args.target)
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
