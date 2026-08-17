#!/usr/bin/env python3
from __future__ import annotations

import os
import sys


def _bootstrap_isolated_entry() -> None:
    if __name__ != "__main__":
        return
    if not sys.flags.isolated or not sys.dont_write_bytecode:
        script = os.path.abspath(__file__)
        arguments = [sys.executable, "-I", "-B", script, *sys.argv[1:]]
        if os.name == "nt":
            status = os.spawnv(os.P_WAIT, sys.executable, arguments)
            os._exit(status)
        os.execv(sys.executable, arguments)
    cache_root = os.environ.get("TEMP") or os.environ.get("TMP") or os.getcwd()
    cache_prefix = os.path.join(
        cache_root,
        f"agent-workforce-portable-cache-{os.getpid()}-{os.urandom(16).hex()}",
    )
    os.mkdir(cache_prefix, 0o700)
    sys.pycache_prefix = cache_prefix


_bootstrap_isolated_entry()

import argparse
import hashlib
import importlib.util
import json
import subprocess
import unicodedata
import tempfile
import zipfile
from pathlib import Path, PurePosixPath
from typing import Iterable


def _load_publisher_module():
    publisher_path = Path(__file__).resolve().with_name("publish_plugin.py")
    module_spec = importlib.util.spec_from_file_location(
        "_agent_workforce_portable_publisher",
        publisher_path,
    )
    if module_spec is None or module_spec.loader is None:
        raise ImportError("Agent Workforce publisher module is unavailable")
    previous_cache_prefix = sys.pycache_prefix
    try:
        with tempfile.TemporaryDirectory(
            prefix="agent-workforce-publisher-cache-"
        ) as cache_prefix:
            sys.pycache_prefix = cache_prefix
            module = importlib.util.module_from_spec(module_spec)
            module_spec.loader.exec_module(module)
            return module
    finally:
        sys.pycache_prefix = previous_cache_prefix


_PUBLISHER = _load_publisher_module()
PublishError = _PUBLISHER.PublishError
V030_REQUIRED_PATHS = _PUBLISHER.V030_REQUIRED_PATHS
V040_REQUIRED_PATHS = _PUBLISHER.V040_REQUIRED_PATHS
_read_json_for_integrity = _PUBLISHER._read_json_for_integrity
_validate_source = _PUBLISHER._validate_source


PLUGIN_NAME = "agent-workforce"
INCLUDED_TOP_LEVEL = {
    ".codex-plugin",
    ".gitattributes",
    ".gitignore",
    "LICENSE",
    "README.md",
    "README.zh-CN.md",
    "NEW_DEVICE_TOOLS.md",
    "START_HERE_NEW_DEVICE.txt",
    "agent_workforce",
    "hooks",
    "portable",
    "resources",
    "scripts",
    "skills",
    "templates",
}
REQUIRED_PATHS = {
    ".codex-plugin/plugin.json",
    ".gitattributes",
    "LICENSE",
    "README.md",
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
PORTABLE_MANIFEST = "PORTABLE-MANIFEST.sha256"


class PortableBuildError(RuntimeError):
    pass


def _manifest(root: Path) -> dict[str, object]:
    try:
        document = _read_json_for_integrity(root, ".codex-plugin/plugin.json")
    except PublishError as exc:
        raise PortableBuildError("plugin.json is missing or invalid") from exc
    if document.get("name") != PLUGIN_NAME or not isinstance(document.get("version"), str):
        raise PortableBuildError("plugin.json name/version is invalid")
    return document


def _required_paths(root: Path, manifest: dict[str, object]) -> set[str]:
    required = set(REQUIRED_PATHS)
    version = str(manifest["version"])
    parts = version.split("-", 1)[0].split("+", 1)[0].split(".")
    if len(parts) == 3 and all(part.isdigit() for part in parts):
        version_tuple = tuple(int(part) for part in parts)
        release_label = f"v{version_tuple[0]}.{version_tuple[1]}"
        if version_tuple >= (0, 4, 0):
            required.update(V040_REQUIRED_PATHS)
            integrity_error = f"{release_label} release integrity manifest is missing or invalid"
        elif version_tuple >= (0, 3, 0):
            required.update(V030_REQUIRED_PATHS)
            integrity_error = f"{release_label} release integrity manifest is missing or invalid"
        else:
            integrity_error = "release integrity manifest is missing or invalid"
        if version_tuple >= (0, 3, 0):
            integrity_path = root / ".codex-plugin" / "release-integrity.json"
            try:
                integrity = json.loads(integrity_path.read_text(encoding="utf-8"))
                files = integrity["files"]
            except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
                raise PortableBuildError(integrity_error) from exc
            if not isinstance(files, dict) or any(not isinstance(path, str) for path in files):
                raise PortableBuildError(
                    f"{release_label} release integrity file inventory is invalid"
                )
            required.update(files)
    return required


def _validate_portable_source(root: Path) -> dict[str, object]:
    manifest = _manifest(root)
    try:
        _validate_source(root)
    except PublishError as exc:
        path = exc.details.get("path")
        suffix = f" ({path})" if path else ""
        raise PortableBuildError(f"Source package integrity failed: {exc.message}{suffix}") from exc
    return manifest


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
    manifest = _validate_portable_source(plugin_root)
    required = _required_paths(plugin_root, manifest)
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
    selected.extend(
        relative
        for relative in sorted(required)
        if relative not in selected
    )
    missing = sorted(required - set(selected))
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
    if not revision or any(character not in "0123456789abcdef" for character in revision.lower()):
        raise PortableBuildError("revision must be a hexadecimal Git revision")

    files: list[tuple[str, Path]] = []
    seen_members: dict[str, str] = {}
    for raw in relative_files:
        if (
            not isinstance(raw, str)
            or not raw
            or "\\" in raw
            or any(ord(character) < 32 or ord(character) == 127 for character in raw)
        ):
            raise PortableBuildError(f"Unsafe portable path: {raw!r}")
        relative = PurePosixPath(raw)
        canonical = relative.as_posix()
        if (
            raw != canonical
            or relative.is_absolute()
            or ".." in relative.parts
            or not relative.parts
            or any(
                ":" in part or part.endswith((" ", "."))
                for part in relative.parts
            )
        ):
            raise PortableBuildError(f"Unsafe portable path: {raw}")
        collision_key = unicodedata.normalize("NFC", canonical).casefold()
        previous = seen_members.get(collision_key)
        if previous is not None:
            raise PortableBuildError(
                f"Portable member name collision: {previous} and {canonical}"
            )
        seen_members[collision_key] = canonical
        if relative.parts[0] not in INCLUDED_TOP_LEVEL:
            raise PortableBuildError(f"Unapproved portable path: {raw}")
        source = (root / Path(*relative.parts)).resolve()
        try:
            source.relative_to(root)
        except ValueError as exc:
            raise PortableBuildError(f"Portable path escapes plugin root: {raw}") from exc
        if not source.is_file() or source.is_symlink():
            raise PortableBuildError(f"Portable path is not a regular file: {raw}")
        files.append((canonical, source))
    files.sort(key=lambda item: item[0])
    validated_snapshot = {
        relative: _sha256(source)
        for relative, source in files
    }
    manifest = _validate_portable_source(root)
    missing = sorted(_required_paths(root, manifest) - {relative for relative, _ in files})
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
            manifest_lines: list[str] = []
            for relative, source in files:
                info = zipfile.ZipInfo(
                    filename=f"{PLUGIN_NAME}/{relative}",
                    date_time=FIXED_ZIP_TIME,
                )
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                info.create_system = 3
                digest = hashlib.sha256()
                with source.open("rb") as input_handle:
                    before = os.fstat(input_handle.fileno())
                    with archive.open(info, mode="w", force_zip64=True) as output_handle:
                        while chunk := input_handle.read(1024 * 1024):
                            digest.update(chunk)
                            output_handle.write(chunk)
                    after = os.fstat(input_handle.fileno())
                if (
                    before.st_dev != after.st_dev
                    or before.st_ino != after.st_ino
                    or before.st_size != after.st_size
                    or before.st_mtime_ns != after.st_mtime_ns
                ):
                    raise PortableBuildError(
                        f"Portable source changed while it was being archived: {relative}"
                    )
                actual_digest = digest.hexdigest()
                if actual_digest != validated_snapshot[relative]:
                    raise PortableBuildError(
                        f"Portable source changed after validation: {relative}"
                    )
                manifest_lines.append(
                    f"{actual_digest}  {PLUGIN_NAME}/{relative}\n"
                )
            manifest_info = zipfile.ZipInfo(
                filename=f"{PLUGIN_NAME}/{PORTABLE_MANIFEST}",
                date_time=FIXED_ZIP_TIME,
            )
            manifest_info.compress_type = zipfile.ZIP_DEFLATED
            manifest_info.external_attr = 0o100644 << 16
            manifest_info.create_system = 3
            archive.writestr(
                manifest_info,
                "".join(manifest_lines).encode("utf-8"),
                compress_type=zipfile.ZIP_DEFLATED,
                compresslevel=9,
            )
        os.replace(temporary_path, archive_path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()

    digest = _sha256(archive_path)
    checksum_path = destination / f"{archive_name}.sha256"
    checksum_path.write_text(f"{digest}  {archive_name}\n", encoding="ascii", newline="\n")
    guide_copy = destination / f"START_HERE_NEW_DEVICE-v{version}.txt"
    with zipfile.ZipFile(archive_path) as archive:
        guide_bytes = archive.read(f"{PLUGIN_NAME}/START_HERE_NEW_DEVICE.txt")
    guide_copy.write_bytes(guide_bytes)
    return {
        "ok": True,
        "archive": str(archive_path),
        "checksum": str(checksum_path),
        "guide": str(guide_copy),
        "sha256": digest,
        "version": version,
        "revision": revision,
        "file_count": len(files) + 1,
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
