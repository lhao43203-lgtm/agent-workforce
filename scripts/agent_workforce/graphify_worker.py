from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import math
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import uuid
from collections import deque
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Mapping


PINNED_VERSION = "0.9.35"
MAX_GRAPH_BYTES = 128 * 1024 * 1024
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MAX_STATE_BYTES = 64 * 1024
MAX_QUERY_LENGTH = 4096
MAX_RESULT_NODES = 50
MAX_RESULT_EDGES = 100
MAX_SOURCE_FILES = 50_000
MAX_SOURCE_BYTES = 512 * 1024 * 1024
MAX_IGNORE_BYTES = 4 * 1024 * 1024
MAX_VCS_PARENT_LEVELS = 16
_VCS_MARKERS = (".git", ".hg", ".svn", "_darcs", ".fossil")
_SOURCE_EXCLUDED_DIRS = {
    ".agent-workforce",
    ".angular",
    ".cache",
    ".eggs",
    ".git",
    ".graphify",
    ".idea",
    ".mypy_cache",
    ".next",
    ".nox",
    ".nuxt",
    ".parcel-cache",
    ".pytest_cache",
    ".ruff_cache",
    ".serverless",
    ".svelte-kit",
    ".terraform",
    ".tox",
    ".turbo",
    ".venv",
    ".worktrees",
    "__pycache__",
    "__snapshots__",
    "build",
    "capabilities",
    "dist",
    "dist-protected",
    "graphify-out",
    "lcov-report",
    "lib64",
    "node_modules",
    "out",
    "site-packages",
    "storybook-static",
    "target",
    "venv",
    "visual-test",
    "visual-tests",
}
_CODE_SUFFIXES = {
    ".astro", ".bash", ".c", ".cc", ".cjs", ".cls", ".cpp", ".cs",
    ".cshtml", ".csproj", ".cts", ".cu", ".cuh", ".cxx", ".dart",
    ".dfm", ".dm", ".dme", ".dmf", ".dmi", ".dmm", ".dpk", ".dpr",
    ".ejs", ".ets", ".ex", ".exs", ".f", ".f03", ".f08", ".f90",
    ".f95", ".fsproj", ".go", ".gradle", ".groovy",
    ".h", ".hcl", ".hpp", ".inc", ".java", ".jl", ".js", ".json",
    ".jsx", ".kt", ".kts", ".lfm", ".lpk", ".lpr", ".lua", ".luau",
    ".m", ".metal", ".mjs", ".mm", ".mts", ".pas", ".php", ".pp",
    ".ps1", ".psd1", ".psm1", ".py", ".r", ".rake", ".razor",
    ".rb", ".rs", ".scala", ".sh", ".sln", ".slnx", ".sql", ".sv",
    ".svelte", ".svh", ".swift", ".tf", ".tfvars", ".toc", ".trigger",
    ".ts", ".tsx", ".v", ".vbproj", ".vue", ".xaml", ".zig",
}
_PACKAGE_MANIFEST_NAMES = {"apm.yml", "apm.yaml", "go.mod", "pom.xml", "pyproject.toml"}
_SOURCE_CONTROL_NAMES = {".gitignore", ".graphifyignore"}
_SOURCE_SKIPPED_FILES = {
    ".graphifyinclude",
    "Cargo.lock",
    "Gemfile.lock",
    "composer.lock",
    "go.sum",
    "go.work.sum",
    "package-lock.json",
    "pnpm-lock.yaml",
    "poetry.lock",
    "yarn.lock",
}
_CODE_SHEBANG_MARKERS = {
    "bash", "dash", "fish", "julia", "ksh", "lua", "node", "nodejs",
    "perl", "php", "python", "python2", "python3", "rscript", "ruby",
    "sh", "tcsh", "zsh",
}
_SAFE_CHILD_ENV_KEYS = {
    "COMSPEC",
    "LANG",
    "LC_ALL",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "PROCESSOR_IDENTIFIER",
    "PROCESSOR_LEVEL",
    "PROCESSOR_REVISION",
    "PYTHONIOENCODING",
    "PYTHONUTF8",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "TMPDIR",
    "WINDIR",
}


def _runtime_site_packages(executable: Path | None = None) -> Path:
    executable = Path(sys.executable) if executable is None else executable
    if sys.platform == "win32":
        return executable.parent.parent / "Lib" / "site-packages"
    return (
        executable.parent.parent
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )


def _authorize_workforce(
    project_root: Path, action: str, payload: dict[str, Any]
) -> None:
    authorization = payload.pop("_workforce_authorization", None)
    if not isinstance(authorization, dict) or set(authorization) != {
        "session_id",
        "session_capability",
    }:
        raise WorkerError(
            "GRAPHIFY_AUTHORIZATION_REQUIRED",
            "The Graphify worker requires an authenticated Workforce session",
        )
    session_id = authorization.get("session_id")
    session_capability = authorization.get("session_capability")
    if (
        not isinstance(session_id, str)
        or not session_id
        or len(session_id) > 512
        or not isinstance(session_capability, str)
        or not session_capability
        or len(session_capability) > 512
    ):
        raise WorkerError(
            "GRAPHIFY_AUTHORIZATION_REQUIRED",
            "The Graphify worker requires an authenticated Workforce session",
        )

    scripts_root = Path(__file__).resolve().parents[1]
    if str(scripts_root) not in sys.path:
        sys.path.insert(0, str(scripts_root))
    from agent_workforce.service import Workforce, WorkforceError

    workforce = Workforce(project_root)
    try:
        authenticated = workforce.authenticate_session(session_id, session_capability)
        employee = workforce._employee_for_session(
            workforce.database.connection, session_id, require_active=True
        )
        role = workforce.database.connection.execute(
            "SELECT alias, status, active_employee_id FROM roles WHERE role_id = ?",
            (authenticated["role_id"],),
        ).fetchone()
        if (
            role is None
            or role["status"] != "ACTIVE"
            or role["active_employee_id"] != employee["employee_id"]
        ):
            raise WorkerError(
                "GRAPHIFY_AUTHORIZATION_DENIED",
                "The Workforce employee is no longer active",
            )
        if action in {"build-code", "refresh-code"}:
            try:
                ownership_status = workforce.organization_status()["ownership"]["status"]
            except WorkforceError as exc:
                raise WorkerError(
                    "GRAPHIFY_AUTHORIZATION_DENIED",
                    "Graphify map writes require a governed organization",
                ) from exc
            if role["alias"] != "engineering-orchestrator" or ownership_status != "FINAL":
                raise WorkerError(
                    "GRAPHIFY_AUTHORIZATION_DENIED",
                    "Graphify map writes require the active engineering-orchestrator and FINAL ownership",
                )
    except WorkforceError as exc:
        raise WorkerError(
            "GRAPHIFY_AUTHORIZATION_DENIED",
            "The Workforce session could not be authenticated",
        ) from exc
    finally:
        workforce.close()


def _attest_graphify_runtime(payload: dict[str, Any]) -> Path:
    raw_path = payload.pop("_graphify_runtime_python", None)
    if not isinstance(raw_path, str) or not raw_path or len(raw_path) > 4096:
        raise WorkerError(
            "GRAPHIFY_RUNTIME_INVALID",
            "The pinned Graphify runtime path is missing",
        )
    candidate = Path(raw_path)
    if not candidate.is_absolute() or not candidate.is_file():
        raise WorkerError(
            "GRAPHIFY_RUNTIME_INVALID",
            "The pinned Graphify runtime path is invalid",
        )
    scripts_root = Path(__file__).resolve().parents[1]
    if str(scripts_root) not in sys.path:
        sys.path.insert(0, str(scripts_root))
    from agent_workforce.graphify_adapter import inspect_graphify_runtime

    status = inspect_graphify_runtime(environ=os.environ, candidates=[candidate])
    if status.get("state") != "READY" or Path(str(status.get("_python", ""))) != candidate:
        raise WorkerError(
            "GRAPHIFY_RUNTIME_INVALID",
            "The optional Graphify runtime failed pinned integrity verification",
        )
    return candidate


class WorkerError(Exception):
    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


def _success(code: str, data: Any) -> dict[str, Any]:
    return {"ok": True, "code": code, "data": data, "nextActions": []}


def _error(error: WorkerError) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": error.code,
            "message": error.message,
            "retryable": error.retryable,
            "details": {},
        },
    }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _bounded_regular_artifact_stat(path: Path, *, max_bytes: int) -> os.stat_result:
    try:
        observed = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_UNREADABLE", "A Graphify artifact could not be read"
        ) from exc
    if _is_reparse_point(path) or not stat.S_ISREG(observed.st_mode):
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_UNSAFE",
            "A Graphify artifact must be a regular file inside graphify-out",
        )
    if observed.st_size > max_bytes:
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_TOO_LARGE",
            "A Graphify artifact exceeds its safe size limit",
        )
    return observed


def _open_bounded_artifact(path: Path, *, max_bytes: int):
    expected = _bounded_regular_artifact_stat(path, max_bytes=max_bytes)
    handle = None
    try:
        handle = path.open("rb")
        opened = os.fstat(handle.fileno())
    except FileNotFoundError:
        if handle is not None:
            handle.close()
        raise
    except OSError as exc:
        if handle is not None:
            handle.close()
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_UNREADABLE", "A Graphify artifact could not be read"
        ) from exc
    if not stat.S_ISREG(opened.st_mode) or (
        expected.st_ino
        and opened.st_ino
        and (expected.st_dev, expected.st_ino) != (opened.st_dev, opened.st_ino)
    ):
        handle.close()
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_UNSAFE",
            "A Graphify artifact changed identity before it could be read",
        )
    if opened.st_size > max_bytes:
        handle.close()
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_TOO_LARGE",
            "A Graphify artifact exceeds its safe size limit",
        )
    return handle


def _bounded_file_sha256(path: Path, *, max_bytes: int) -> str:
    try:
        digest = hashlib.sha256()
        with _open_bounded_artifact(path, max_bytes=max_bytes) as handle:
            total = 0
            while chunk := handle.read(1024 * 1024):
                total += len(chunk)
                if total > max_bytes:
                    raise WorkerError(
                        "GRAPHIFY_ARTIFACT_TOO_LARGE",
                        "A Graphify artifact exceeds its safe integrity limit",
                    )
                digest.update(chunk)
        return digest.hexdigest()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_UNREADABLE", "A Graphify artifact could not be read"
        ) from exc


def _read_bounded_json(path: Path, *, max_bytes: int) -> Any:
    try:
        with _open_bounded_artifact(path, max_bytes=max_bytes) as handle:
            raw = handle.read(max_bytes + 1)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_UNREADABLE", "A Graphify artifact could not be read"
        ) from exc
    if len(raw) > max_bytes:
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_TOO_LARGE",
            "A Graphify artifact exceeds its safe parsing limit",
        )
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_UNREADABLE", "A Graphify artifact is invalid"
        ) from exc


def _is_reparse_point(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attributes = path.stat(follow_symlinks=False).st_file_attributes
    except (AttributeError, OSError):
        return False
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _bounded_regular_source_stat(path: Path, *, max_bytes: int) -> os.stat_result:
    try:
        observed = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise WorkerError(
            "GRAPHIFY_SOURCE_UNREADABLE",
            "A code-map input file could not be read",
            retryable=True,
        ) from exc
    if _is_reparse_point(path) or not stat.S_ISREG(observed.st_mode):
        raise WorkerError(
            "GRAPHIFY_SOURCE_UNSAFE",
            "Code-map input must be a regular file without reparse points",
        )
    if observed.st_size > max_bytes:
        raise WorkerError(
            "GRAPHIFY_SOURCE_TOO_LARGE",
            "The bounded source freshness scan exceeded its safe limit",
        )
    return observed


def _source_stat_changed(
    expected: os.stat_result, observed: os.stat_result
) -> bool:
    return (
        not stat.S_ISREG(observed.st_mode)
        or expected.st_size != observed.st_size
        or (
            expected.st_ino
            and observed.st_ino
            and (expected.st_dev, expected.st_ino)
            != (observed.st_dev, observed.st_ino)
        )
    )


def _open_bounded_source(path: Path, *, max_bytes: int):
    expected = _bounded_regular_source_stat(path, max_bytes=max_bytes)
    handle = None
    try:
        handle = path.open("rb")
        opened = os.fstat(handle.fileno())
    except OSError as exc:
        if handle is not None:
            handle.close()
        raise WorkerError(
            "GRAPHIFY_SOURCE_UNREADABLE",
            "A code-map input file could not be read",
            retryable=True,
        ) from exc
    if opened.st_size > max_bytes:
        handle.close()
        raise WorkerError(
            "GRAPHIFY_SOURCE_TOO_LARGE",
            "The bounded source freshness scan exceeded its safe limit",
        )
    if _source_stat_changed(expected, opened):
        handle.close()
        raise WorkerError(
            "GRAPHIFY_SOURCE_UNSAFE",
            "A code-map input changed identity or size before it could be read",
        )
    return handle, opened


def _assert_source_unchanged(
    path: Path, handle: Any, expected: os.stat_result
) -> None:
    try:
        opened = os.fstat(handle.fileno())
        current = path.stat(follow_symlinks=False)
    except OSError as exc:
        raise WorkerError(
            "GRAPHIFY_SOURCE_UNREADABLE",
            "A code-map input file could not be read",
            retryable=True,
        ) from exc
    if (
        _source_stat_changed(expected, opened)
        or _source_stat_changed(opened, current)
        or _is_reparse_point(path)
    ):
        raise WorkerError(
            "GRAPHIFY_SOURCE_UNSAFE",
            "A code-map input changed identity or size while it was read",
        )


def _env_command_arguments(
    arguments: list[str], *, allow_split: bool = True
) -> list[str]:
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        if argument == "--":
            return arguments[index + 1 :]
        if allow_split:
            packed: str | None = None
            remainder: list[str] = []
            if argument in {"-S", "-vS"}:
                if index + 1 >= len(arguments):
                    return []
                packed = " ".join(arguments[index + 1 :])
            elif argument.startswith("-vS") and len(argument) > 3:
                packed, remainder = argument[3:], arguments[index + 1 :]
            elif argument.startswith("-S") and len(argument) > 2:
                packed, remainder = argument[2:], arguments[index + 1 :]
            elif argument.startswith("--split-string="):
                packed, remainder = argument.split("=", 1)[1], arguments[index + 1 :]
            elif argument == "--split-string":
                if index + 1 >= len(arguments):
                    return []
                packed, remainder = arguments[index + 1], arguments[index + 2 :]
            if packed is not None:
                try:
                    split = shlex.split(" ".join([packed, *remainder]).strip())
                except ValueError:
                    return []
                return _env_command_arguments(split, allow_split=False)
        if argument in {
            "-u",
            "-C",
            "-P",
            "-a",
            "--unset",
            "--chdir",
            "--argv0",
        }:
            if index + 1 >= len(arguments):
                return []
            index += 2
            continue
        if (
            argument.startswith(("-u", "-C", "-P", "-a"))
            and len(argument) > 2
            and not argument.startswith("--")
        ):
            index += 1
            continue
        if argument.startswith(("--unset=", "--chdir=", "--argv0=")):
            index += 1
            continue
        if argument in {
            "-",
            "-i",
            "-0",
            "-v",
            "--ignore-environment",
            "--null",
            "--debug",
            "--list-signal-handling",
        } or argument.startswith(
            ("--default-signal", "--ignore-signal", "--block-signal")
        ):
            index += 1
            continue
        if argument.startswith("-"):
            return []
        if "=" in argument:
            index += 1
            continue
        return arguments[index:]
    return []


def _is_code_shebang(first_line: str) -> bool:
    if not first_line.startswith("#!"):
        return False
    try:
        arguments = shlex.split(first_line[2:].strip(), posix=True)
    except ValueError:
        return False
    if not arguments:
        return False
    executable = Path(arguments.pop(0)).name
    if executable == "env":
        arguments = _env_command_arguments(arguments)
        if not arguments:
            return False
        executable = Path(arguments[0]).name
    return executable.casefold() in _CODE_SHEBANG_MARKERS


def _parse_ignore_line(raw: str) -> str:
    line = raw.rstrip("\n\r").lstrip()
    if not line or line.startswith("#"):
        return ""
    line = re.sub(r"\s+#+[^\\].*$", "", line)
    line = line.replace(r"\#", "#")
    return re.sub(r"(?<!\\) +$", "", line)


def _read_ignore_lines(path: Path) -> list[str]:
    try:
        handle, opened = _open_bounded_source(path, max_bytes=MAX_IGNORE_BYTES)
        with handle:
            raw = handle.read(MAX_IGNORE_BYTES + 1)
            _assert_source_unchanged(path, handle, opened)
    except OSError as exc:
        raise WorkerError(
            "GRAPHIFY_SOURCE_UNREADABLE",
            "A code-map ignore file could not be read",
            retryable=True,
        ) from exc
    if len(raw) > MAX_IGNORE_BYTES:
        raise WorkerError(
            "GRAPHIFY_SOURCE_TOO_LARGE",
            "A code-map ignore file exceeds the safe parsing limit",
        )
    return raw.decode("utf-8-sig", errors="ignore").splitlines()


def _load_ignore_rules(directory: Path) -> list[tuple[Path, str]]:
    rules: list[tuple[Path, str]] = []
    for name in (".gitignore", ".graphifyignore"):
        candidate = directory / name
        if not candidate.is_file():
            continue
        lines = _read_ignore_lines(candidate)
        rules.extend(
            (directory, parsed)
            for raw in lines
            if (parsed := _parse_ignore_line(raw))
        )
    return rules


def _match_relative_ignore_path(path: str, pattern: str) -> bool:
    path_parts = tuple(path.split("/"))
    pattern_parts = tuple(pattern.split("/"))

    @lru_cache(maxsize=None)
    def matches(path_index: int, pattern_index: int) -> bool:
        if pattern_index == len(pattern_parts):
            return path_index == len(path_parts)
        current = pattern_parts[pattern_index]
        if current == "**":
            if pattern_index == len(pattern_parts) - 1:
                return path_index < len(path_parts)
            return matches(path_index, pattern_index + 1) or (
                path_index < len(path_parts)
                and matches(path_index + 1, pattern_index)
            )
        return (
            path_index < len(path_parts)
            and fnmatch.fnmatchcase(path_parts[path_index], current)
            and matches(path_index + 1, pattern_index + 1)
        )

    return matches(0, 0)


def _is_ignored_source(
    candidate: Path,
    scan_root: Path,
    rules: list[tuple[Path, str]],
    cache: dict[Path, bool],
) -> bool:
    def evaluate(target: Path) -> bool:
        cached = cache.get(target)
        if cached is not None:
            return cached
        ignored = False
        for anchor, configured in rules:
            negated = configured.startswith("!")
            raw = configured[1:] if negated else configured
            directory_only = raw.endswith("/")
            normalized = raw.strip("/")
            if not normalized:
                continue
            try:
                relative = target.relative_to(anchor).as_posix()
            except ValueError:
                continue
            if relative == ".":
                continue
            path_relative = "/" in raw.rstrip("/")
            if path_relative:
                matched = _match_relative_ignore_path(relative, normalized)
            else:
                parts = relative.split("/")
                matched = (
                    fnmatch.fnmatch(relative, normalized)
                    or fnmatch.fnmatch(target.name, normalized)
                    or any(
                        fnmatch.fnmatch(part, normalized)
                        or fnmatch.fnmatch("/".join(parts[: index + 1]), normalized)
                        for index, part in enumerate(parts)
                    )
                )
            if matched and directory_only and not target.is_dir():
                matched = False
            if matched:
                ignored = not negated
        cache[target] = ignored
        return ignored

    try:
        relative_parts = candidate.relative_to(scan_root).parts
    except ValueError:
        return evaluate(candidate)
    ancestor = scan_root
    for part in relative_parts[:-1]:
        ancestor = ancestor / part
        if evaluate(ancestor):
            return True
    return evaluate(candidate)


def _has_virtual_environment_markers(directory: Path) -> bool:
    try:
        return (
            (directory / "pyvenv.cfg").is_file()
            or (directory / "bin" / "activate").is_file()
            or (directory / "Scripts" / "activate").is_file()
            or (directory / "conda-meta").is_dir()
            or next(directory.glob("lib/python*"), None) is not None
        )
    except OSError:
        return False


def _has_coverage_artifacts(directory: Path) -> bool:
    files = {
        ".coverage",
        "clover.xml",
        "cobertura-coverage.xml",
        "coverage-final.json",
        "coverage-summary.json",
        "coverage.xml",
        "index.html",
        "jacoco.xml",
        "lcov.info",
    }
    try:
        return any((directory / name).is_file() for name in files) or any(
            (directory / name).is_dir() for name in {"html-report", "lcov-report"}
        )
    except OSError:
        return False


def _is_source_noise_directory(name: str, parent: Path) -> bool:
    lowered = name.casefold()
    if lowered in _SOURCE_EXCLUDED_DIRS or lowered.endswith(".egg-info"):
        return True
    if lowered.endswith("_venv"):
        return True
    if lowered in {"env", ".env"} or lowered.endswith("_env"):
        return _has_virtual_environment_markers(parent / name)
    if lowered == "coverage":
        return _has_coverage_artifacts(parent / name)
    if lowered == "snapshots":
        snapshot_directory = parent / name
        if parent.name.casefold() in {"__test__", "__tests__"}:
            return True
        try:
            return next(snapshot_directory.glob("*.snap"), None) is not None
        except OSError:
            return False
    return lowered == "worktrees" and parent.name.startswith(".")


def _nearest_vcs_root(scan_root: Path) -> tuple[Path, str] | None:
    candidate = scan_root
    for level in range(MAX_VCS_PARENT_LEVELS + 1):
        for marker in _VCS_MARKERS:
            control = candidate / marker
            try:
                observed = control.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise WorkerError(
                    "GRAPHIFY_SOURCE_UNREADABLE",
                    "The bounded VCS-root discovery could not inspect an ancestor",
                    retryable=True,
                ) from exc
            if _is_reparse_point(control) or not (
                stat.S_ISDIR(observed.st_mode) or stat.S_ISREG(observed.st_mode)
            ):
                raise WorkerError(
                    "GRAPHIFY_SOURCE_UNSAFE",
                    "The nearest VCS control path is not a safe local file or directory",
                )
            return candidate, marker
        parent = candidate.parent
        if parent == candidate:
            return None
        if level == MAX_VCS_PARENT_LEVELS:
            break
        candidate = parent
    raise WorkerError(
        "GRAPHIFY_VCS_DISCOVERY_LIMIT",
        "VCS-root discovery exceeded its bounded ancestor limit",
    )


def _linked_git_info_exclude(project_root: Path) -> Path | None:
    dot_git = project_root / ".git"
    if dot_git.is_dir():
        git_directory = dot_git
    elif dot_git.is_file():
        try:
            if dot_git.stat().st_size > 64 * 1024:
                return None
            pointer = dot_git.read_text(
                encoding="utf-8", errors="ignore"
            ).strip()
        except OSError:
            return None
        if not pointer.startswith("gitdir:"):
            return None
        git_directory = Path(pointer.partition(":")[2].strip())
        if not git_directory.is_absolute():
            git_directory = (project_root / git_directory).resolve()
        common_directory = git_directory / "commondir"
        if common_directory.is_file():
            try:
                if common_directory.stat().st_size > 64 * 1024:
                    return None
                configured = common_directory.read_text(
                    encoding="utf-8", errors="ignore"
                ).strip()
            except OSError:
                return None
            if configured:
                common = Path(configured)
                git_directory = (
                    common if common.is_absolute() else (git_directory / common).resolve()
                )
    else:
        return None
    candidate = git_directory / "info" / "exclude"
    return candidate if candidate.is_file() else None


def _code_source_revision(project_root: Path, scan_root: Path) -> str:
    try:
        project = project_root.resolve()
        root = scan_root.resolve()
        root.relative_to(project)
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkerError(
            "GRAPHIFY_PATH_ESCAPE", "scan_root escapes the project root"
        ) from exc
    vcs = _nearest_vcs_root(root)
    vcs_root = vcs[0] if vcs is not None else root
    vcs_marker = vcs[1] if vcs is not None else None
    entries: list[tuple[str, str]] = []
    recorded: set[Path] = set()
    total_bytes = 0
    ignore_rules: list[tuple[Path, str]] = []
    ignore_cache: dict[Path, bool] = {}
    loaded_ignore_directories: set[Path] = set()

    def record(candidate: Path, portable_path: str | None = None) -> None:
        nonlocal total_bytes
        if candidate in recorded:
            return
        try:
            relative = portable_path or candidate.relative_to(project).as_posix()
            remaining = MAX_SOURCE_BYTES - total_bytes
            digest_builder = hashlib.sha256()
            handle, opened = _open_bounded_source(candidate, max_bytes=remaining)
            read_bytes = 0
            with handle:
                while chunk := handle.read(1024 * 1024):
                    read_bytes += len(chunk)
                    if read_bytes > remaining:
                        raise WorkerError(
                            "GRAPHIFY_SOURCE_TOO_LARGE",
                            "The bounded source freshness scan exceeded its safe limit",
                        )
                    digest_builder.update(chunk)
                _assert_source_unchanged(candidate, handle, opened)
            digest = digest_builder.hexdigest()
        except (OSError, ValueError) as exc:
            raise WorkerError(
                "GRAPHIFY_SOURCE_UNREADABLE",
                "A code-map input file could not be read",
                retryable=True,
            ) from exc
        recorded.add(candidate)
        total_bytes += read_bytes
        entries.append((relative, digest))
        if len(entries) > MAX_SOURCE_FILES:
            raise WorkerError(
                "GRAPHIFY_SOURCE_TOO_LARGE",
                "The bounded source freshness scan exceeded its safe limit",
            )

    rule_directories: list[Path] = []
    ancestor = root
    while True:
        rule_directories.append(ancestor)
        if ancestor == vcs_root:
            break
        ancestor = ancestor.parent
    rule_directories.reverse()

    for directory in rule_directories:
        for control_name in sorted(_SOURCE_CONTROL_NAMES):
            control = directory / control_name
            if control.is_file():
                if directory.is_relative_to(project):
                    portable_control = control.relative_to(project).as_posix()
                else:
                    portable_control = (
                        "__parent_vcs__/"
                        + control.relative_to(vcs_root).as_posix()
                    )
                record(control, portable_control)
        ignore_rules.extend(_load_ignore_rules(directory))
        loaded_ignore_directories.add(directory)

    def portable_vcs_control(candidate: Path, parent_label: str) -> str:
        try:
            return candidate.relative_to(project).as_posix()
        except ValueError:
            return parent_label

    dot_git = vcs_root / ".git"
    if vcs_marker == ".git" and dot_git.is_file():
        record(dot_git, portable_vcs_control(dot_git, "__parent_vcs__/.git"))
    git_exclude = (
        _linked_git_info_exclude(vcs_root)
        if vcs_marker == ".git"
        else None
    )
    if git_exclude is not None:
        record(
            git_exclude,
            portable_vcs_control(
                git_exclude,
                "__parent_vcs__/.git/info/exclude",
            ),
        )
        lines = _read_ignore_lines(git_exclude)
        ignore_rules[0:0] = [
            (vcs_root, parsed)
            for raw in lines
            if (parsed := _parse_ignore_line(raw))
        ]

    def walk_error(error: OSError) -> None:
        raise WorkerError(
            "GRAPHIFY_SOURCE_UNREADABLE",
            "A code-map source directory could not be enumerated",
            retryable=True,
        ) from error

    for current, directory_names, file_names in os.walk(
        root, topdown=True, followlinks=False, onerror=walk_error
    ):
        current_path = Path(current)
        if current_path not in loaded_ignore_directories:
            ignore_rules.extend(_load_ignore_rules(current_path))
            loaded_ignore_directories.add(current_path)
        kept: list[str] = []
        for name in sorted(directory_names):
            candidate = current_path / name
            if _is_source_noise_directory(name, current_path):
                continue
            if _is_ignored_source(candidate, root, ignore_rules, ignore_cache):
                continue
            if _is_reparse_point(candidate):
                continue
            kept.append(name)
        directory_names[:] = kept
        for name in sorted(file_names):
            candidate = current_path / name
            if name in _SOURCE_SKIPPED_FILES:
                continue
            suffix = candidate.suffix.casefold()
            is_control = name.casefold() in _SOURCE_CONTROL_NAMES
            if (
                not is_control
                and _is_ignored_source(candidate, root, ignore_rules, ignore_cache)
            ):
                continue
            is_code = (
                suffix in _CODE_SUFFIXES
                or name.casefold() in _PACKAGE_MANIFEST_NAMES
                or is_control
            )
            if not is_code and not suffix:
                try:
                    with candidate.open("rb") as handle:
                        first_line = handle.readline(512).decode(
                            "utf-8", errors="ignore"
                        )
                    is_code = _is_code_shebang(first_line)
                except OSError as exc:
                    raise WorkerError(
                        "GRAPHIFY_SOURCE_UNREADABLE",
                        "A code-map input file could not be read",
                        retryable=True,
                    ) from exc
            if not is_code:
                continue
            record(candidate)
    return _sha256(
        json.dumps(
            sorted(entries), ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
    )


def _ensure_safe_output(project_root: Path) -> Path:
    output = project_root / "graphify-out"
    if output.exists() and _is_reparse_point(output):
        raise WorkerError(
            "GRAPHIFY_OUTPUT_UNSAFE",
            "graphify-out cannot be a symlink or reparse point",
        )
    output.mkdir(parents=True, exist_ok=True)
    if _is_reparse_point(output):
        raise WorkerError(
            "GRAPHIFY_OUTPUT_UNSAFE",
            "graphify-out cannot be a symlink or reparse point",
        )
    return output


def _resolve_scan_root(
    project_root: Path, payload: Mapping[str, Any]
) -> tuple[Path, str]:
    relative = payload.get("scan_root", ".")
    if not isinstance(relative, str) or not relative or "\x00" in relative:
        raise WorkerError("GRAPHIFY_INVALID_INPUT", "scan_root must be a relative path")
    candidate = Path(relative)
    if candidate.is_absolute():
        raise WorkerError("GRAPHIFY_PATH_ESCAPE", "scan_root must be project-relative")
    try:
        resolved = (project_root / candidate).resolve()
        portable = resolved.relative_to(project_root).as_posix() or "."
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorkerError("GRAPHIFY_PATH_ESCAPE", "scan_root escapes the project root") from exc
    if not resolved.is_dir():
        raise WorkerError("GRAPHIFY_SCAN_ROOT_NOT_FOUND", "scan_root is not a directory")
    supplied_absolute = payload.get("_scan_root")
    if supplied_absolute is not None:
        try:
            if Path(str(supplied_absolute)).resolve() != resolved:
                raise WorkerError(
                    "GRAPHIFY_PATH_ESCAPE", "scan_root identity changed before execution"
                )
        except (OSError, RuntimeError, ValueError) as exc:
            raise WorkerError("GRAPHIFY_PATH_ESCAPE", "scan_root is invalid") from exc
    return resolved, portable


def _atomic_write(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _portable_source(value: Any) -> bool:
    if value in (None, ""):
        return True
    if not isinstance(value, str) or "\x00" in value:
        return False
    normalized = value.replace("\\", "/")
    path = Path(normalized)
    return not path.is_absolute() and ".." not in path.parts


def _canonical_source_file(value: Any) -> bool:
    if (
        not isinstance(value, str)
        or not value
        or value == "."
        or "\\" in value
        or ":" in value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        return False
    path = PurePosixPath(value)
    return (
        not path.is_absolute()
        and path.as_posix() == value
        and all(part not in {"", ".", ".."} for part in path.parts)
    )


def _contains_nonportable_value(value: Any) -> bool:
    if isinstance(value, str):
        normalized = value.replace("\\", "/")
        return (
            PurePosixPath(normalized).is_absolute()
            or PureWindowsPath(value).is_absolute()
            or re.match(r"^[a-z][a-z0-9+.-]*://", value, re.IGNORECASE) is not None
        )
    if isinstance(value, list):
        return any(_contains_nonportable_value(item) for item in value)
    if isinstance(value, dict):
        return any(
            _contains_nonportable_value(key) or _contains_nonportable_value(item)
            for key, item in value.items()
        )
    return False


def _project_relative_source(value: Any, scan_root: str) -> str:
    if not _canonical_source_file(value):
        raise WorkerError(
            "GRAPHIFY_NONPORTABLE_OUTPUT",
            "Graphify output contains a non-portable source path",
        )
    relative = PurePosixPath(value)
    if scan_root == ".":
        return relative.as_posix()
    if not _canonical_source_file(scan_root):
        raise WorkerError(
            "GRAPHIFY_NONPORTABLE_OUTPUT",
            "Graphify output contains a non-portable scan root",
        )
    prefix = PurePosixPath(scan_root)
    project_relative = (prefix / relative).as_posix()
    if not _canonical_source_file(project_relative):
        raise WorkerError(
            "GRAPHIFY_NONPORTABLE_OUTPUT",
            "Graphify output contains a non-portable source path",
        )
    return project_relative


def _normalize_graph_sources(raw: Any, scan_root: str) -> Any:
    if not isinstance(raw, dict):
        return raw
    normalized = dict(raw)
    nodes = raw.get("nodes")
    edge_key = "links" if "links" in raw else "edges"
    edges = raw.get(edge_key)
    if isinstance(nodes, list):
        normalized["nodes"] = [
            {
                **item,
                "source_file": _project_relative_source(
                    item.get("source_file"), scan_root
                ),
            }
            if isinstance(item, dict)
            else item
            for item in nodes
        ]
    if isinstance(edges, list):
        normalized[edge_key] = [
            {
                **item,
                "source_file": _project_relative_source(
                    item.get("source_file"), scan_root
                ),
            }
            if isinstance(item, dict)
            else item
            for item in edges
        ]
    return normalized


def _normalize_manifest_sources(raw: Any, scan_root: str) -> Any:
    if not isinstance(raw, dict):
        return raw
    return {
        _project_relative_source(path, scan_root): entry
        for path, entry in raw.items()
    }


def _source_within_scan_root(source_file: str, scan_root: str) -> bool:
    if scan_root == ".":
        return True
    if not _canonical_source_file(scan_root):
        return False
    try:
        relative = PurePosixPath(source_file).relative_to(PurePosixPath(scan_root))
    except ValueError:
        return False
    return relative.as_posix() != "."


def _validate_graph_manifest_contract(
    graph: Mapping[str, Any], manifest: Mapping[str, Any], scan_root: str
) -> None:
    edge_key = "links" if "links" in graph else "edges"
    entries = [*graph.get("nodes", []), *graph.get(edge_key, [])]
    manifest_paths = set(manifest)
    if any(
        entry["source_file"] not in manifest_paths
        or not _source_within_scan_root(entry["source_file"], scan_root)
        for entry in entries
    ):
        raise WorkerError(
            "GRAPHIFY_INVALID_GRAPH",
            "Graphify source files must belong to the selected scan root and manifest",
        )


def _validate_graph(
    raw: Any,
    project_root: Path,
    *,
    manifest: Mapping[str, Any] | None = None,
    scan_root: str = ".",
) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise WorkerError("GRAPHIFY_INVALID_GRAPH", "Graphify did not produce an object")
    if "links" in raw and "edges" in raw:
        raise WorkerError(
            "GRAPHIFY_INVALID_GRAPH",
            "Graphify output cannot contain both links and edges",
        )
    nodes = raw.get("nodes")
    edges = raw.get("links", raw.get("edges"))
    if not isinstance(nodes, list) or not isinstance(edges, list):
        raise WorkerError("GRAPHIFY_INVALID_GRAPH", "Graphify output is missing nodes or edges")
    if not nodes:
        raise WorkerError(
            "GRAPHIFY_NOT_READY",
            "No supported local code was found; the previous map was not replaced",
        )
    node_ids: set[str] = set()
    for item in nodes:
        node_id = item.get("id") if isinstance(item, dict) else None
        source_file = item.get("source_file") if isinstance(item, dict) else None
        if (
            not isinstance(node_id, str)
            or not node_id
            or node_id in node_ids
            or not isinstance(source_file, str)
            or not source_file
            or not _canonical_source_file(source_file)
            or _contains_nonportable_value(item)
        ):
            raise WorkerError(
                "GRAPHIFY_INVALID_GRAPH",
                "Graphify output contains an invalid or non-portable node",
            )
        node_ids.add(node_id)
    for item in edges:
        source = item.get("source") if isinstance(item, dict) else None
        target = item.get("target") if isinstance(item, dict) else None
        source_file = item.get("source_file") if isinstance(item, dict) else None
        if (
            not isinstance(source, str)
            or source not in node_ids
            or not isinstance(target, str)
            or target not in node_ids
            or not isinstance(source_file, str)
            or not source_file
            or not _canonical_source_file(source_file)
            or _contains_nonportable_value(item)
        ):
            raise WorkerError(
                "GRAPHIFY_INVALID_GRAPH",
                "Graphify output contains an invalid or non-portable edge",
            )
    if _contains_nonportable_value(
        {key: value for key, value in raw.items() if key not in {"nodes", "links", "edges"}}
    ):
        raise WorkerError(
            "GRAPHIFY_NONPORTABLE_OUTPUT",
            "Graphify output contains non-portable metadata",
        )
    if manifest is not None:
        _validate_graph_manifest_contract(raw, manifest, scan_root)
    portable = dict(raw)
    portable["directed"] = True
    encoded = json.dumps(
        portable, ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8") + b"\n"
    if len(encoded) > MAX_GRAPH_BYTES:
        raise WorkerError("GRAPHIFY_GRAPH_TOO_LARGE", "The generated graph exceeds 128 MiB")
    absolute_marker = str(project_root).replace("\\", "/").casefold().encode("utf-8")
    if absolute_marker and absolute_marker in encoded.replace(b"\\", b"/").lower():
        raise WorkerError(
            "GRAPHIFY_NONPORTABLE_OUTPUT",
            "Graphify output contains a device-absolute project path",
        )
    portable["_encoded"] = encoded
    return portable


def _validate_manifest(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict) or not raw:
        raise WorkerError(
            "GRAPHIFY_INVALID_MANIFEST",
            "Graphify did not publish a portable code manifest",
        )
    for path, entry in raw.items():
        if (
            not isinstance(path, str)
            or not path
            or not _canonical_source_file(path)
            or not isinstance(entry, dict)
            or set(entry) != {"ast_hash", "mtime", "semantic_hash"}
            or not isinstance(entry.get("ast_hash"), str)
            or re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", entry["ast_hash"])
            is None
            or not isinstance(entry.get("semantic_hash"), str)
            or re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{64}", entry["semantic_hash"])
            is None
            or not isinstance(entry.get("mtime"), (int, float))
            or not math.isfinite(entry["mtime"])
            or _contains_nonportable_value(entry)
        ):
            raise WorkerError(
                "GRAPHIFY_INVALID_MANIFEST",
                "Graphify published an invalid or non-portable code manifest",
            )
    encoded = json.dumps(
        raw, ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8") + b"\n"
    if len(encoded) > MAX_MANIFEST_BYTES:
        raise WorkerError(
            "GRAPHIFY_MANIFEST_TOO_LARGE",
            "The normalized code manifest exceeds 64 MiB",
        )
    return raw


def _load_validated_manifest_artifact(
    path: Path, *, expected_sha256: str | None = None
) -> tuple[dict[str, dict[str, Any]], str]:
    try:
        with _open_bounded_artifact(path, max_bytes=MAX_MANIFEST_BYTES) as handle:
            raw = handle.read(MAX_MANIFEST_BYTES + 1)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_UNREADABLE",
            "The Graphify manifest could not be read",
        ) from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise WorkerError(
            "GRAPHIFY_ARTIFACT_TOO_LARGE",
            "The Graphify manifest exceeds its safe parsing limit",
        )
    observed_sha256 = _sha256(raw)
    if expected_sha256 is not None and observed_sha256 != expected_sha256:
        raise WorkerError(
            "GRAPHIFY_MAP_STALE",
            "The current project manifest hash does not match",
        )

    def strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise WorkerError(
                    "GRAPHIFY_INVALID_MANIFEST",
                    "The Graphify manifest contains a duplicate key",
                )
            value[key] = item
        return value

    try:
        decoded = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_object)
    except WorkerError:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise WorkerError(
            "GRAPHIFY_INVALID_MANIFEST",
            "The Graphify manifest is not strict UTF-8 JSON",
        ) from exc
    return _validate_manifest(decoded), observed_sha256


def _valid_map_state(state: Any) -> bool:
    return (
        isinstance(state, dict)
        and state.get("schema_version") == 1
        and state.get("state") in {"READY", "STALE"}
        and state.get("graphify_version") == PINNED_VERSION
        and isinstance(state.get("graph_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", state["graph_sha256"]) is not None
        and isinstance(state.get("manifest_sha256"), str)
        and re.fullmatch(r"[0-9a-f]{64}", state["manifest_sha256"]) is not None
        and isinstance(state.get("source_revision"), str)
        and re.fullmatch(r"[0-9a-f]{64}", state["source_revision"]) is not None
        and isinstance(state.get("scan_root"), str)
        and _portable_source(state["scan_root"])
        and state.get("directed") is True
        and state.get("privacy_mode") == "LOCAL_CODE_AST_ONLY"
        and isinstance(state.get("generated_at"), str)
        and bool(state["generated_at"])
    )


def _report(
    *, nodes: int, edges: int, scan_root: str, graph_hash: str, generated_at: str
) -> bytes:
    content = f"""# Graphify local code map

- State: `READY`
- Privacy mode: local code AST only; documents, media, remote models, and databases are disabled.
- Directed: `true`
- Scan root: `{scan_root}`
- Graphify version: `{PINNED_VERSION}`
- Nodes: {nodes}
- Edges: {edges}
- Graph SHA-256: `{graph_hash}`
- Generated at: `{generated_at}`

This map is navigation evidence only. Source code, tests, migrations, approved PRD/ADR, and monitoring remain authoritative.
"""
    return content.encode("utf-8")


def _mark_stale(output: Path) -> None:
    graph = output / "graph.json"
    try:
        graph.stat(follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError:
        return
    try:
        state_path = output / "map-state.json"
        try:
            old = _read_bounded_json(state_path, max_bytes=MAX_STATE_BYTES)
        except (FileNotFoundError, WorkerError):
            old = {}
        if not isinstance(old, dict):
            old = {}
        graph_hash = old.get("graph_sha256")
        if not isinstance(graph_hash, str) or re.fullmatch(r"[0-9a-f]{64}", graph_hash) is None:
            graph_hash = "0" * 64
        try:
            graph_hash = _bounded_file_sha256(graph, max_bytes=MAX_GRAPH_BYTES)
        except WorkerError:
            pass
        old.update(
            {
                "schema_version": 1,
                "state": "STALE",
                "graph_sha256": graph_hash,
                "graphify_version": PINNED_VERSION,
                "stale_at": _utc_now(),
            }
        )
        _atomic_write(
            state_path,
            json.dumps(old, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            + b"\n",
        )
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TypeError,
        ValueError,
        WorkerError,
    ):
        pass


def _graphify_environment(sandbox: Path) -> dict[str, str]:
    child: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper in _SAFE_CHILD_ENV_KEYS or upper.startswith("LC_"):
            child[key] = value
    home = sandbox / "home"
    app_data = home / "AppData" / "Roaming"
    local_app_data = home / "AppData" / "Local"
    temporary = sandbox / "tmp"
    for directory in (home, app_data, local_app_data, temporary):
        directory.mkdir(parents=True, exist_ok=True)
    child.update(
        {
            "APPDATA": str(app_data),
            "HOME": str(home),
            "LOCALAPPDATA": str(local_app_data),
            "TEMP": str(temporary),
            "TMP": str(temporary),
            "USERPROFILE": str(home),
        }
    )
    child["GRAPHIFY_QUERY_LOG_DISABLE"] = "1"
    child["NO_PROXY"] = "*"
    child["PYTHONNOUSERSITE"] = "1"
    return child


def _validate_refresh_base(
    project_root: Path, output: Path, scan_root: str
) -> None:
    try:
        state = _read_bounded_json(
            output / "map-state.json", max_bytes=MAX_STATE_BYTES
        )
        raw_graph = _read_bounded_json(
            output / "graph.json", max_bytes=MAX_GRAPH_BYTES
        )
        manifest, observed_manifest_hash = _load_validated_manifest_artifact(
            output / "manifest.json",
            expected_sha256=(
                state.get("manifest_sha256") if isinstance(state, dict) else None
            ),
        )
    except FileNotFoundError as exc:
        raise WorkerError(
            "GRAPHIFY_MAP_STALE",
            "Refresh requires a complete, integrity-bound previous map",
        ) from exc
    if (
        not _valid_map_state(state)
        or state.get("scan_root") != scan_root
        or state.get("manifest_sha256") != observed_manifest_hash
        or state.get("graph_sha256")
        != _bounded_file_sha256(output / "graph.json", max_bytes=MAX_GRAPH_BYTES)
    ):
        raise WorkerError(
            "GRAPHIFY_MAP_STALE",
            "Refresh requires a complete, integrity-bound previous map",
        )
    _validate_graph(
        raw_graph,
        project_root,
        manifest=manifest,
        scan_root=scan_root,
    )


def _build_code_map(
    project_root: Path,
    payload: Mapping[str, Any],
    *,
    refresh: bool,
    runtime_python: Path,
) -> dict[str, Any]:
    scan_root, portable_scan_root = _resolve_scan_root(project_root, payload)
    source_revision_before = _code_source_revision(project_root, scan_root)
    output = _ensure_safe_output(project_root)
    try:
        with tempfile.TemporaryDirectory(prefix="agent-workforce-graphify-") as temporary:
            stage_root = Path(temporary)
            stage_output = stage_root / "graphify-out"
            stage_output.mkdir()
            if refresh:
                _validate_refresh_base(
                    project_root, output, portable_scan_root
                )

            bootstrap = (
                "import runpy,sys;"
                "sys.path.append(sys.argv.pop(1));"
                "sys.argv[0]='graphify';"
                "runpy.run_module('graphify',run_name='__main__')"
            )
            command = [
                str(runtime_python),
                "-I",
                "-S",
                "-X",
                f"pycache_prefix={stage_root / 'pycache'}",
                "-c",
                bootstrap,
                str(_runtime_site_packages(runtime_python)),
                "extract",
                str(scan_root),
                "--out",
                str(stage_root),
                "--code-only",
                "--no-cluster",
                "--max-workers",
                "4",
                "--exclude",
                ".agent-workforce",
                "--exclude",
                "capabilities",
                "--exclude",
                "graphify-out",
                "--exclude",
                ".git",
            ]
            try:
                completed = subprocess.run(
                    command,
                    cwd=str(project_root),
                    env=_graphify_environment(stage_root / "environment"),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=840,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise WorkerError(
                    "GRAPHIFY_BUILD_TIMEOUT",
                    "Local code extraction timed out; the previous map was preserved",
                    retryable=True,
                ) from exc
            except (OSError, ValueError) as exc:
                raise WorkerError(
                    "GRAPHIFY_BUILD_FAILED",
                    "Local code extraction could not start; the previous map was preserved",
                    retryable=True,
                ) from exc
            if completed.returncode != 0:
                raise WorkerError(
                    "GRAPHIFY_BUILD_FAILED",
                    "Local code extraction failed; the previous map was preserved",
                    retryable=True,
                )

            stage_graph = stage_output / "graph.json"
            try:
                raw_graph = _read_bounded_json(
                    stage_graph, max_bytes=MAX_GRAPH_BYTES
                )
            except FileNotFoundError as exc:
                raise WorkerError(
                    "GRAPHIFY_BUILD_FAILED", "Graphify did not publish a graph", retryable=True
                ) from exc
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise WorkerError(
                    "GRAPHIFY_INVALID_GRAPH", "Graphify published an unreadable graph"
                ) from exc
            graph = _validate_graph(
                _normalize_graph_sources(raw_graph, portable_scan_root), project_root
            )
            encoded_graph = graph.pop("_encoded")
            graph_hash = _sha256(encoded_graph)

            stage_manifest = stage_output / "manifest.json"
            try:
                manifest = _read_bounded_json(
                    stage_manifest, max_bytes=MAX_MANIFEST_BYTES
                )
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise WorkerError(
                    "GRAPHIFY_INVALID_MANIFEST",
                    "Graphify did not publish a portable code manifest",
                ) from exc
            manifest = _validate_manifest(
                _normalize_manifest_sources(manifest, portable_scan_root)
            )
            _validate_graph_manifest_contract(
                graph, manifest, portable_scan_root
            )
            encoded_manifest = json.dumps(
                manifest, ensure_ascii=False, indent=2, sort_keys=True
            ).encode("utf-8") + b"\n"
            manifest_hash = _sha256(encoded_manifest)
            source_revision = _code_source_revision(project_root, scan_root)
            if source_revision != source_revision_before:
                raise WorkerError(
                    "GRAPHIFY_SOURCE_CHANGED",
                    "Source files changed during extraction; the previous map was preserved",
                    retryable=True,
                )
            generated_at = _utc_now()
            links = graph.get("links", graph.get("edges", []))
            state = {
                "schema_version": 1,
                "state": "READY",
                "graphify_version": PINNED_VERSION,
                "graph_sha256": graph_hash,
                "manifest_sha256": manifest_hash,
                "generated_at": generated_at,
                "scan_root": portable_scan_root,
                "source_revision": source_revision,
                "directed": True,
                "privacy_mode": "LOCAL_CODE_AST_ONLY",
            }
            encoded_state = json.dumps(
                state, ensure_ascii=False, indent=2, sort_keys=True
            ).encode("utf-8") + b"\n"

            # The state file is deliberately published last. A crash between
            # earlier replacements leaves a detectable hash mismatch (STALE).
            _atomic_write(output / "graph.json", encoded_graph)
            _atomic_write(output / "manifest.json", encoded_manifest)
            _atomic_write(
                output / "GRAPH_REPORT.md",
                _report(
                    nodes=len(graph["nodes"]),
                    edges=len(links),
                    scan_root=portable_scan_root,
                    graph_hash=graph_hash,
                    generated_at=generated_at,
                ),
            )
            _atomic_write(output / "map-state.json", encoded_state)
    except WorkerError:
        _mark_stale(output)
        raise

    return _success(
        "GRAPHIFY_MAP_REFRESHED" if refresh else "GRAPHIFY_MAP_BUILT",
        {
            **state,
            "graph_path": "graphify-out/graph.json",
            "report_path": "graphify-out/GRAPH_REPORT.md",
            "state_path": "graphify-out/map-state.json",
            "nodes": len(graph["nodes"]),
            "edges": len(links),
        },
    )


class _NodeView:
    def __init__(self, values: dict[Any, dict[str, Any]]) -> None:
        self._values = values

    def __getitem__(self, node_id: Any) -> dict[str, Any]:
        return self._values[node_id]

    def __call__(self, *, data: bool = False):
        return list(self._values.items()) if data else list(self._values)


class _LocalDirectedGraph:
    def __init__(self, raw: Mapping[str, Any]) -> None:
        raw_nodes = raw.get("nodes")
        raw_edges = raw.get("links", raw.get("edges"))
        if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
            raise ValueError("node-link graph is incomplete")
        values: dict[Any, dict[str, Any]] = {}
        for entry in raw_nodes:
            if not isinstance(entry, dict) or "id" not in entry:
                raise ValueError("graph node is invalid")
            node_id = entry["id"]
            try:
                if node_id in values:
                    raise ValueError("graph node is duplicated")
            except TypeError as exc:
                raise ValueError("graph node id is not hashable") from exc
            values[node_id] = {key: value for key, value in entry.items() if key != "id"}
        edges: list[tuple[Any, Any, dict[str, Any]]] = []
        for entry in raw_edges:
            if not isinstance(entry, dict) or "source" not in entry or "target" not in entry:
                raise ValueError("graph edge is invalid")
            source, target = entry["source"], entry["target"]
            if source not in values or target not in values:
                raise ValueError("graph edge references a missing node")
            edges.append(
                (
                    source,
                    target,
                    {
                        key: value
                        for key, value in entry.items()
                        if key not in {"source", "target"}
                    },
                )
            )
        self.nodes = _NodeView(values)
        self._edges = edges
        self._successors: dict[Any, list[Any]] = {node_id: [] for node_id in values}
        self._predecessors: dict[Any, list[Any]] = {node_id: [] for node_id in values}
        self._edge_data: dict[tuple[Any, Any], dict[str, Any]] = {}
        for source, target, data in edges:
            self._successors[source].append(target)
            self._predecessors[target].append(source)
            self._edge_data.setdefault((source, target), data)

    def predecessors(self, node_id: Any) -> list[Any]:
        return list(self._predecessors[node_id])

    def successors(self, node_id: Any) -> list[Any]:
        return list(self._successors[node_id])

    def edges(self, *, data: bool = False):
        if data:
            return list(self._edges)
        return [(source, target) for source, target, _entry in self._edges]

    def in_edges(self, node_id: Any, *, data: bool = False):
        matches = [entry for entry in self._edges if entry[1] == node_id]
        return matches if data else [(source, target) for source, target, _entry in matches]

    def out_edges(self, node_id: Any, *, data: bool = False):
        matches = [entry for entry in self._edges if entry[0] == node_id]
        return matches if data else [(source, target) for source, target, _entry in matches]

    def get_edge_data(self, source: Any, target: Any) -> dict[str, Any] | None:
        return self._edge_data.get((source, target))

    def shortest_path(self, source: Any, target: Any, *, directed: bool) -> list[Any] | None:
        queue = deque([source])
        parents: dict[Any, Any | None] = {source: None}
        while queue:
            current = queue.popleft()
            if current == target:
                path: list[Any] = []
                while current is not None:
                    path.append(current)
                    current = parents[current]
                return list(reversed(path))
            neighbors = self.successors(current)
            if not directed:
                neighbors = [*neighbors, *self.predecessors(current)]
            for neighbor in neighbors:
                if neighbor not in parents:
                    parents[neighbor] = current
                    queue.append(neighbor)
        return None


def _load_graph(project_root: Path):
    graph_path = project_root / "graphify-out" / "graph.json"
    manifest_path = project_root / "graphify-out" / "manifest.json"
    state_path = project_root / "graphify-out" / "map-state.json"
    try:
        raw = _read_bounded_json(graph_path, max_bytes=MAX_GRAPH_BYTES)
        state = _read_bounded_json(state_path, max_bytes=MAX_STATE_BYTES)
    except FileNotFoundError as exc:
        raise WorkerError("GRAPHIFY_MAP_NOT_READY", "No project map is available") from exc
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WorkerError("GRAPHIFY_MAP_STALE", "The current project map is unreadable") from exc
    if not _valid_map_state(state) or state.get("state") != "READY":
        raise WorkerError("GRAPHIFY_MAP_STALE", "The current project map is not READY")
    if state.get("graph_sha256") != _bounded_file_sha256(
        graph_path, max_bytes=MAX_GRAPH_BYTES
    ):
        raise WorkerError("GRAPHIFY_MAP_STALE", "The current project map hash does not match")
    try:
        manifest, observed_manifest_hash = _load_validated_manifest_artifact(
            manifest_path, expected_sha256=state.get("manifest_sha256")
        )
    except FileNotFoundError as exc:
        _mark_stale(project_root / "graphify-out")
        raise WorkerError(
            "GRAPHIFY_MAP_STALE", "The current project manifest is missing"
        ) from exc
    except WorkerError:
        _mark_stale(project_root / "graphify-out")
        raise
    if state.get("manifest_sha256") != observed_manifest_hash:
        _mark_stale(project_root / "graphify-out")
        raise WorkerError(
            "GRAPHIFY_MAP_STALE", "The current project manifest hash does not match"
        )
    try:
        scan_root, _portable = _resolve_scan_root(
            project_root, {"scan_root": state.get("scan_root")}
        )
        current_source_revision = _code_source_revision(project_root, scan_root)
    except WorkerError:
        _mark_stale(project_root / "graphify-out")
        raise WorkerError(
            "GRAPHIFY_MAP_STALE", "The current project source revision is unavailable"
        )
    if state.get("source_revision") != current_source_revision:
        _mark_stale(project_root / "graphify-out")
        raise WorkerError(
            "GRAPHIFY_MAP_STALE", "The current project source no longer matches the map"
        )
    if "links" not in raw and "edges" in raw:
        raw = {
            **{key: value for key, value in raw.items() if key != "edges"},
            "links": raw["edges"],
        }
    try:
        validated = _validate_graph(
            raw,
            project_root,
            manifest=manifest,
            scan_root=state["scan_root"],
        )
        validated.pop("_encoded", None)
        graph = _LocalDirectedGraph(validated)
    except (KeyError, TypeError, ValueError) as exc:
        raise WorkerError("GRAPHIFY_MAP_STALE", "The current project map is malformed") from exc
    return graph, state


def _node_summary(graph, node_id: Any) -> dict[str, Any]:
    data = graph.nodes[node_id]
    return {
        "id": str(node_id),
        "label": str(data.get("label", node_id)),
        "type": data.get("type") or data.get("kind"),
        "source_file": data.get("source_file"),
        "source_location": data.get("source_location"),
    }


def _edge_summary(source: Any, target: Any, data: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "source": str(source),
        "target": str(target),
        "relation": data.get("relation"),
        "source_file": data.get("source_file"),
        "source_location": data.get("source_location"),
    }


def _text(payload: Mapping[str, Any], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > MAX_QUERY_LENGTH:
        raise WorkerError(
            "GRAPHIFY_INVALID_INPUT", f"{key} must be 1-{MAX_QUERY_LENGTH} characters"
        )
    return value.strip()


def _resolve_nodes(graph, query: str) -> list[Any]:
    folded = query.casefold()
    exact: list[Any] = []
    contains: list[Any] = []
    for node_id, data in graph.nodes(data=True):
        values = (
            str(node_id),
            str(data.get("label", "")),
            str(data.get("source_file", "")),
        )
        if any(value.casefold() == folded for value in values if value):
            exact.append(node_id)
        elif any(folded in value.casefold() for value in values if value):
            contains.append(node_id)
    return (exact or contains)[:MAX_RESULT_NODES]


def _query(project_root: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    graph, state = _load_graph(project_root)
    question = _text(payload, "text")
    tokens = [token.casefold() for token in question.replace("/", " ").split() if token]
    scored: list[tuple[int, str, Any]] = []
    for node_id, data in graph.nodes(data=True):
        haystack = " ".join(
            (str(node_id), str(data.get("label", "")), str(data.get("source_file", "")))
        ).casefold()
        score = sum(1 for token in tokens if token in haystack)
        if score:
            scored.append((-score, str(node_id), node_id))
    scored.sort()
    seeds = [node_id for _score, _stable, node_id in scored[:12]]
    selected: list[Any] = []
    seen: set[Any] = set()
    for seed in seeds:
        for node_id in [seed, *graph.predecessors(seed), *graph.successors(seed)]:
            if node_id not in seen and len(selected) < MAX_RESULT_NODES:
                seen.add(node_id)
                selected.append(node_id)
    selected_set = set(selected)
    edges = [
        _edge_summary(source, target, data)
        for source, target, data in graph.edges(data=True)
        if source in selected_set and target in selected_set
    ][:MAX_RESULT_EDGES]
    return _success(
        "GRAPHIFY_QUERY_COMPLETED",
        {
            "nodes": [_node_summary(graph, node_id) for node_id in selected],
            "edges": edges,
            "graph_sha256": state["graph_sha256"],
            "truncated": len(scored) > len(seeds),
        },
    )


def _explain(project_root: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    graph, state = _load_graph(project_root)
    query = _text(payload, "node")
    matches = _resolve_nodes(graph, query)
    if not matches:
        raise WorkerError("GRAPHIFY_NODE_NOT_FOUND", "No matching node was found")
    if len(matches) > 1:
        return _success(
            "GRAPHIFY_NODE_AMBIGUOUS",
            {"matches": [_node_summary(graph, node) for node in matches[:20]]},
        )
    node = matches[0]
    incoming = [
        _edge_summary(source, target, data)
        for source, target, data in graph.in_edges(node, data=True)
    ][:MAX_RESULT_EDGES]
    outgoing = [
        _edge_summary(source, target, data)
        for source, target, data in graph.out_edges(node, data=True)
    ][:MAX_RESULT_EDGES]
    return _success(
        "GRAPHIFY_NODE_EXPLAINED",
        {
            "node": _node_summary(graph, node),
            "incoming": incoming,
            "outgoing": outgoing,
            "graph_sha256": state["graph_sha256"],
        },
    )


def _path(project_root: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    graph, state = _load_graph(project_root)
    source_matches = _resolve_nodes(graph, _text(payload, "source"))
    target_matches = _resolve_nodes(graph, _text(payload, "target"))
    if len(source_matches) != 1 or len(target_matches) != 1:
        raise WorkerError(
            "GRAPHIFY_NODE_AMBIGUOUS",
            "source and target must each resolve to exactly one node",
        )
    source, target = source_matches[0], target_matches[0]
    nodes = graph.shortest_path(source, target, directed=True)
    if nodes is None:
        nodes = graph.shortest_path(source, target, directed=False)
    if nodes is None:
        raise WorkerError("GRAPHIFY_PATH_NOT_FOUND", "No path connects the nodes")
    if len(nodes) > MAX_RESULT_NODES:
        raise WorkerError("GRAPHIFY_RESULT_TOO_LARGE", "The shortest path exceeds 50 nodes")
    edges: list[dict[str, Any]] = []
    for left, right in zip(nodes, nodes[1:]):
        data = graph.get_edge_data(left, right)
        if data is None:
            data = graph.get_edge_data(right, left) or {}
            edges.append(_edge_summary(right, left, data))
        else:
            edges.append(_edge_summary(left, right, data))
    return _success(
        "GRAPHIFY_PATH_FOUND",
        {
            "nodes": [_node_summary(graph, node) for node in nodes],
            "edges": edges,
            "graph_sha256": state["graph_sha256"],
        },
    )


def _affected(project_root: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    graph, state = _load_graph(project_root)
    matches = _resolve_nodes(graph, _text(payload, "node"))
    if len(matches) != 1:
        raise WorkerError(
            "GRAPHIFY_NODE_AMBIGUOUS", "node must resolve to exactly one graph node"
        )
    depth = payload.get("depth", 2)
    if type(depth) is not int or depth < 1 or depth > 5:
        raise WorkerError("GRAPHIFY_INVALID_INPUT", "depth must be an integer from 1 to 5")
    seed = matches[0]
    queue: list[tuple[Any, int]] = [(seed, 0)]
    seen = {seed}
    hits: list[dict[str, Any]] = []
    while queue and len(hits) < MAX_RESULT_NODES:
        current, current_depth = queue.pop(0)
        if current_depth >= depth:
            continue
        for source, _target, data in graph.in_edges(current, data=True):
            if source in seen:
                continue
            seen.add(source)
            next_depth = current_depth + 1
            hits.append(
                {
                    **_node_summary(graph, source),
                    "depth": next_depth,
                    "via_relation": data.get("relation"),
                }
            )
            queue.append((source, next_depth))
            if len(hits) >= MAX_RESULT_NODES:
                break
    return _success(
        "GRAPHIFY_AFFECTED_COMPLETED",
        {
            "seed": _node_summary(graph, seed),
            "affected": hits,
            "graph_sha256": state["graph_sha256"],
        },
    )


def _execute(
    project_root: Path,
    action: str,
    payload: Mapping[str, Any],
    *,
    runtime_python: Path,
) -> dict[str, Any]:
    if action == "build-code":
        return _build_code_map(
            project_root, payload, refresh=False, runtime_python=runtime_python
        )
    if action == "refresh-code":
        return _build_code_map(
            project_root, payload, refresh=True, runtime_python=runtime_python
        )
    if action == "query":
        return _query(project_root, payload)
    if action == "path":
        return _path(project_root, payload)
    if action == "affected":
        return _affected(project_root, payload)
    if action == "explain":
        return _explain(project_root, payload)
    raise WorkerError("GRAPHIFY_ACTION_FORBIDDEN", "Unsupported worker action")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--action", required=True)
    try:
        args = parser.parse_args(argv)
        project_root = Path(args.project_root).resolve()
        if not project_root.is_dir():
            raise WorkerError("GRAPHIFY_PROJECT_NOT_FOUND", "project root is not a directory")
        raw = sys.stdin.read(64 * 1024 + 1)
        if len(raw.encode("utf-8")) > 64 * 1024:
            raise WorkerError("GRAPHIFY_INPUT_TOO_LARGE", "worker input exceeds 64 KiB")
        payload = json.loads(raw or "{}")
        if not isinstance(payload, dict):
            raise WorkerError("GRAPHIFY_INVALID_INPUT", "worker input must be an object")
        _authorize_workforce(project_root, args.action, payload)
        runtime_python = _attest_graphify_runtime(payload)
        response = _execute(
            project_root, args.action, payload, runtime_python=runtime_python
        )
    except WorkerError as exc:
        response = _error(exc)
    except (json.JSONDecodeError, UnicodeError):
        response = _error(WorkerError("GRAPHIFY_INVALID_INPUT", "worker input is invalid JSON"))
    except Exception as exc:
        response = _error(
            WorkerError(
                "GRAPHIFY_WORKER_FAILED",
                f"The local worker failed safely ({type(exc).__name__})",
                retryable=True,
            )
        )
    sys.stdout.write(json.dumps(response, ensure_ascii=False, sort_keys=True))
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
