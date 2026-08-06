#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Iterable


PLUGIN_NAME = "agent-workforce"
INCLUDED_TOP_LEVEL = {
    ".codex-plugin",
    ".gitignore",
    "LICENSE",
    "README.md",
    "README.zh-CN.md",
    "START_HERE_NEW_DEVICE.txt",
    "agent_workforce",
    "hooks",
    "portable",
    "scripts",
    "skills",
    "templates",
    "tests",
}
REQUIRED_PATHS = {
    ".codex-plugin/plugin.json",
    "LICENSE",
    "README.zh-CN.md",
    "START_HERE_NEW_DEVICE.txt",
    "hooks/hooks.json",
    "portable/NEW_PROJECT_AGENTS.md",
    "portable/marketplace-template.json",
    "scripts/install_personal_marketplace.py",
    "scripts/publish_plugin.py",
    "scripts/workforce.py",
    "skills/manage-agent-workforce/SKILL.md",
    "templates/enterprise-web-saas-14/v1.json",
}
FIXED_ZIP_TIME = (2020, 1, 1, 0, 0, 0)


class PortableBuildError(RuntimeError):
    pass


def _run_git(plugin_root: Path, *args: str) -> bytes:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=plugin_root,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise PortableBuildError(f"Git metadata is unavailable: {exc}") from exc
    return completed.stdout


def tracked_portable_files(plugin_root: Path) -> list[str]:
    raw = _run_git(plugin_root, "ls-files", "-z")
    paths = [item.decode("utf-8") for item in raw.split(b"\0") if item]
    selected: list[str] = []
    for value in paths:
        path = PurePosixPath(value)
        if not path.parts or path.parts[0] not in INCLUDED_TOP_LEVEL:
            continue
        if any(part in {".git", "__pycache__", ".pytest_cache"} for part in path.parts):
            continue
        if path.name.endswith((".pyc", ".pyo")) or path.name == ".publish-manifest.json":
            continue
        selected.append(path.as_posix())
    missing = sorted(REQUIRED_PATHS - set(selected))
    if missing:
        raise PortableBuildError("Portable source is missing required tracked files: " + ", ".join(missing))
    return sorted(set(selected))


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def build_portable(
    plugin_root: str | Path,
    output_dir: str | Path,
    *,
    revision: str,
    relative_files: Iterable[str],
) -> dict[str, str | int]:
    root = Path(plugin_root).resolve()
    if root.name != PLUGIN_NAME:
        raise PortableBuildError(f"Plugin directory must be named {PLUGIN_NAME}")
    manifest_path = root / ".codex-plugin" / "plugin.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise PortableBuildError("plugin.json is missing or invalid") from exc
    if manifest.get("name") != PLUGIN_NAME or not isinstance(manifest.get("version"), str):
        raise PortableBuildError("plugin.json name/version is invalid")
    if not revision or any(character not in "0123456789abcdef" for character in revision.lower()):
        raise PortableBuildError("revision must be a hexadecimal Git revision")

    files: list[tuple[str, Path]] = []
    for raw in sorted(set(relative_files)):
        relative = PurePosixPath(raw)
        if relative.is_absolute() or ".." in relative.parts or not relative.parts:
            raise PortableBuildError(f"Unsafe portable path: {raw}")
        if relative.parts[0] not in INCLUDED_TOP_LEVEL:
            raise PortableBuildError(f"Unapproved portable path: {raw}")
        source = (root / Path(*relative.parts)).resolve()
        try:
            source.relative_to(root)
        except ValueError as exc:
            raise PortableBuildError(f"Portable path escapes plugin root: {raw}") from exc
        if not source.is_file() or source.is_symlink():
            raise PortableBuildError(f"Portable path is not a regular file: {raw}")
        files.append((relative.as_posix(), source))
    missing = sorted(REQUIRED_PATHS - {relative for relative, _ in files})
    if missing:
        raise PortableBuildError("Portable archive is missing required files: " + ", ".join(missing))

    destination = Path(output_dir).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    version = manifest["version"]
    archive_name = f"{PLUGIN_NAME}-new-device-v{version}-{revision}.zip"
    archive_path = destination / archive_name
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{archive_name}.", suffix=".tmp", dir=destination
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        with zipfile.ZipFile(
            temporary_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=9,
            strict_timestamps=True,
        ) as archive:
            for relative, source in files:
                info = zipfile.ZipInfo(
                    filename=f"{PLUGIN_NAME}/{relative}",
                    date_time=FIXED_ZIP_TIME,
                )
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                info.create_system = 3
                archive.writestr(info, source.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
        os.replace(temporary_path, archive_path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    digest = _sha256(archive_path)
    checksum_path = destination / f"{archive_name}.sha256"
    checksum_path.write_text(f"{digest}  {archive_name}\n", encoding="ascii", newline="\n")
    guide_copy = destination / f"START_HERE_NEW_DEVICE-v{version}.txt"
    guide_copy.write_bytes((root / "START_HERE_NEW_DEVICE.txt").read_bytes())
    return {
        "ok": True,
        "archive": str(archive_path),
        "checksum": str(checksum_path),
        "guide": str(guide_copy),
        "sha256": digest,
        "version": version,
        "revision": revision,
        "file_count": len(files),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Build a deterministic Agent Workforce new-device ZIP")
    parser.add_argument("--output-dir", help="Destination directory (default: workspace dist)")
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="Allow building from a dirty checkout (never use for a release)",
    )
    args = parser.parse_args()
    plugin_root = Path(__file__).resolve().parents[1]
    if not args.allow_dirty and _run_git(plugin_root, "status", "--porcelain", "--untracked-files=all").strip():
        raise PortableBuildError("Refusing to build a release ZIP from a dirty checkout")
    revision = _run_git(plugin_root, "rev-parse", "--short=7", "HEAD").decode("ascii").strip()
    output_dir = Path(args.output_dir).resolve() if args.output_dir else plugin_root.parents[1] / "dist"
    result = build_portable(
        plugin_root,
        output_dir,
        revision=revision,
        relative_files=tracked_portable_files(plugin_root),
    )
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
