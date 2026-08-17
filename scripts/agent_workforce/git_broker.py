from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

from .hooks import _active_code_git_lease, _active_code_write_inflight
from .service import Workforce, WorkforceError, content_hash, json_dumps, new_id, utc_now


_CODE_ALIASES = {
    "frontend-engineer",
    "backend-engineer",
    "data-engineer",
    "platform-engineer",
    "qa-automation-engineer",
    "site-reliability-engineer",
}
_MUTATIONS = {"INIT", "ADD_PATHS", "COMMIT", "REVERT"}
_OPERATIONS = _MUTATIONS | {"STATUS", "DIFF", "RECOVER"}
_ACTIVE_SETTING = "git_broker_active_v1"
_MAX_OUTPUT_BYTES = 524_288
_MAX_EVIDENCE_BYTES = 64 * 1024 * 1024
_MAX_RECEIPT_BYTES = 1_048_576
_MAX_PATHS = 256
_MAX_PATH_BYTES = 512
_MAX_ARGV_BYTES = 24_000
_COMMAND_ID = re.compile(r"^[^\x00-\x1f]{1,256}$")
_BRANCH = re.compile(
    r"^(?![./])(?!.*(?:\.\.|//|@\{|[~^:?*\[\\]))(?!.*[/.]$)[A-Za-z0-9._/-]{1,200}$"
)
_FULL_SHA = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_CANONICAL_TASK = re.compile(r"^task_[0-9a-f]{32}$")
_WINDOWS_RESERVED = re.compile(r"^(?:con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\..*)?$", re.I)


def _fail(code: str, message: str, *, retryable: bool = False, **details: Any) -> None:
    raise WorkforceError(code, message, retryable=retryable, details=details)


def _exact_object(value: Any, fields: set[str], *, label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        _fail(
            "INVALID_GIT_BROKER_REQUEST",
            f"{label} fields do not match the exact managed Git contract",
            expected=sorted(fields),
            actual=sorted(value) if isinstance(value, dict) else None,
        )
    return value


def _is_reparse(metadata: os.stat_result) -> bool:
    return bool(
        getattr(metadata, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def _ordinary_directory(path: Path, *, label: str) -> Path:
    try:
        metadata = path.lstat()
        resolved = path.resolve(strict=True)
    except OSError:
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", f"{label} is missing or unreadable")
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or path.is_symlink()
        or _is_reparse(metadata)
        or not _same_path(resolved, path)
    ):
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", f"{label} is linked or reparse-backed")
    return resolved


def _bounded_regular_bytes(
    path: Path,
    *,
    label: str,
    limit: int = 1_048_576,
    missing_ok: bool = True,
) -> bytes:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        if missing_ok:
            return b""
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", f"{label} is missing")
    except OSError:
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", f"{label} is unreadable")
    if (
        not stat.S_ISREG(metadata.st_mode)
        or path.is_symlink()
        or _is_reparse(metadata)
        or metadata.st_nlink != 1
        or metadata.st_size > limit
    ):
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", f"{label} is unsafe or oversized")
    try:
        with path.open("rb") as handle:
            data = handle.read(limit + 1)
    except OSError:
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", f"{label} is unreadable")
    if len(data) > limit:
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", f"{label} is oversized")
    return data


def _hash_regular_file(path: Path, *, label: str) -> str:
    try:
        metadata = path.lstat()
    except OSError:
        _fail("GIT_BROKER_UNAVAILABLE", f"{label} is unreadable")
    if (
        not stat.S_ISREG(metadata.st_mode)
        or path.is_symlink()
        or _is_reparse(metadata)
    ):
        _fail("GIT_BROKER_UNAVAILABLE", f"{label} is not an ordinary file")
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(1_048_576)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        _fail("GIT_BROKER_UNAVAILABLE", f"{label} changed while being attested")
    return digest.hexdigest()


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.resolve(strict=True))
    except (OSError, ValueError):
        return False
    return True


def _trusted_git() -> tuple[Path, str]:
    discovered = shutil.which("git.exe" if os.name == "nt" else "git")
    if not discovered:
        _fail("GIT_BROKER_UNAVAILABLE", "A trusted Git executable is not available")
    try:
        executable = Path(discovered).resolve(strict=True)
    except OSError:
        _fail("GIT_BROKER_UNAVAILABLE", "The Git executable cannot be resolved")
    executable_sha256 = _hash_regular_file(executable, label="Git executable")
    if os.name == "nt":
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows")).resolve()
        roots = (
            system_root,
            Path(system_root.anchor) / "Program Files",
            Path(system_root.anchor) / "Program Files (x86)",
        )
        if not any(_is_within(executable, root) for root in roots if root.exists()):
            _fail("GIT_BROKER_UNAVAILABLE", "Git is outside a trusted installation root")
    else:
        for component in (executable, *executable.parents):
            metadata = component.stat(follow_symlinks=False)
            if metadata.st_uid != 0 or metadata.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                _fail("GIT_BROKER_UNAVAILABLE", "Git is not rooted in an administrator-owned path")
    return executable, executable_sha256


def _sterile_environment(git: Path, home: Path) -> dict[str, str]:
    environment: dict[str, str] = {
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_OPTIONAL_LOCKS": "0",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Agent Workforce Release Manager",
        "GIT_AUTHOR_EMAIL": "agent-workforce@local.invalid",
        "GIT_COMMITTER_NAME": "Agent Workforce Release Manager",
        "GIT_COMMITTER_EMAIL": "agent-workforce@local.invalid",
        "GCM_INTERACTIVE": "Never",
        "HOME": str(home),
        "USERPROFILE": str(home),
        "TEMP": str(home),
        "TMP": str(home),
        "LC_ALL": "C",
        "LANG": "C",
    }
    for name in ("SystemRoot", "WINDIR", "COMSPEC", "PATHEXT"):
        value = os.environ.get(name)
        if value:
            environment[name] = value
    path_parts = [str(git.parent)]
    if os.name == "nt":
        path_parts.append(str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"))
    environment["PATH"] = os.pathsep.join(path_parts)
    return environment


def _fixed_git_prefix(git: Path, project: Path) -> list[str]:
    safe_project = _ordinary_directory(project, label="Workforce project root").as_posix()
    return [
        str(git),
        "-c",
        f"safe.directory={safe_project}",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        "-c",
        "core.pager=cat",
        "-c",
        "pager.status=false",
        "-c",
        "pager.diff=false",
        "-c",
        "submodule.recurse=false",
        "-c",
        "commit.gpgSign=false",
        "-c",
        "tag.gpgSign=false",
        "-c",
        "credential.helper=",
        "-c",
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
        "--no-optional-locks",
    ]


def _run_bounded(
    git: Path,
    project: Path,
    arguments: list[str],
    *,
    timeout: float = 30.0,
    max_output_bytes: int = _MAX_OUTPUT_BYTES,
) -> tuple[int, bytes, bytes]:
    if not 0 < max_output_bytes <= _MAX_EVIDENCE_BYTES:
        raise ValueError("max_output_bytes exceeds the managed Git evidence bound")
    argv = [*_fixed_git_prefix(git, project), *arguments]
    if sum(len(value.encode("utf-8")) + 1 for value in argv) > _MAX_ARGV_BYTES:
        _fail("INVALID_GIT_BROKER_REQUEST", "Managed Git arguments exceed the platform-safe bound")
    with tempfile.TemporaryDirectory(prefix="agent-workforce-git-home-") as directory:
        creationflags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        if os.name == "nt":
            creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            process = subprocess.Popen(
                argv,
                cwd=project,
                env=_sterile_environment(git, Path(directory)),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
                start_new_session=os.name != "nt",
            )
        except OSError as exc:
            _fail("GIT_BROKER_UNAVAILABLE", "Managed Git could not start", os_error=type(exc).__name__)
        outputs = [bytearray(), bytearray()]
        exceeded = threading.Event()

        def collect(index: int, stream: Any) -> None:
            try:
                while True:
                    chunk = stream.read(65_536)
                    if not chunk:
                        return
                    remaining = max_output_bytes - len(outputs[index])
                    if len(chunk) > remaining:
                        outputs[index].extend(chunk[: max(0, remaining)])
                        exceeded.set()
                        try:
                            process.kill()
                        except OSError:
                            pass
                        return
                    outputs[index].extend(chunk)
            finally:
                stream.close()

        assert process.stdout is not None and process.stderr is not None
        readers = [
            threading.Thread(target=collect, args=(0, process.stdout), daemon=True),
            threading.Thread(target=collect, args=(1, process.stderr), daemon=True),
        ]
        for reader in readers:
            reader.start()
        try:
            return_code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
            for reader in readers:
                reader.join(timeout=1)
            _fail("GIT_BROKER_TIMEOUT", "Managed Git exceeded its bounded execution time")
        for reader in readers:
            reader.join(timeout=1)
            if reader.is_alive():
                process.kill()
                _fail("GIT_BROKER_OUTPUT_UNCERTAIN", "A managed Git output reader did not stop")
        if exceeded.is_set():
            _fail(
                "GIT_BROKER_OUTPUT_TOO_LARGE",
                "Managed Git output exceeded the bounded response limit",
                max_bytes=max_output_bytes,
            )
        return return_code, bytes(outputs[0]), bytes(outputs[1])


def _git_bytes(
    git: Path,
    project: Path,
    arguments: list[str],
    *,
    allow_failure: bool = False,
    max_output_bytes: int = _MAX_OUTPUT_BYTES,
) -> bytes:
    status, stdout, stderr = _run_bounded(
        git,
        project,
        arguments,
        max_output_bytes=max_output_bytes,
    )
    if status and not allow_failure:
        _fail(
            "GIT_BROKER_COMMAND_FAILED",
            "Managed Git rejected the fixed operation",
            exit_code=status,
            stderr_sha256=hashlib.sha256(stderr).hexdigest(),
        )
    return stdout if not status else b""


def _git_text(git: Path, project: Path, arguments: list[str], *, allow_failure: bool = False) -> str:
    try:
        return _git_bytes(git, project, arguments, allow_failure=allow_failure).decode("utf-8", "strict")
    except UnicodeError:
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Managed Git returned invalid UTF-8 evidence")


def _assert_path_chain(project: Path, target: Path) -> None:
    try:
        relative = target.relative_to(project)
    except ValueError:
        _fail("GIT_BROKER_PATH_INVALID", "Git Broker path escapes the project")
    current = project
    for part in relative.parts:
        current = current / part
        try:
            metadata = current.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            _fail("GIT_BROKER_PATH_INVALID", "Git Broker path is unreadable")
        if current != target and not stat.S_ISDIR(metadata.st_mode):
            _fail("GIT_BROKER_PATH_INVALID", "Git Broker path has a non-directory ancestor")
        if current.is_symlink() or _is_reparse(metadata):
            _fail("GIT_BROKER_PATH_INVALID", "Git Broker paths cannot traverse links or reparse points")
        if current == target and stat.S_ISREG(metadata.st_mode) and metadata.st_nlink != 1:
            _fail("GIT_BROKER_PATH_INVALID", "Git Broker paths cannot target hard-linked files")


def _canonical_path(project: Path, raw: Any) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw.encode("utf-8")) > _MAX_PATH_BYTES
        or "\\" in raw
        or ":" in raw
        or any(ord(character) < 32 for character in raw)
        or any(marker in raw for marker in ("*", "?", "[", "]"))
    ):
        _fail("GIT_BROKER_PATH_INVALID", "Git Broker paths must be bounded canonical POSIX paths")
    relative = PurePosixPath(raw)
    if relative.is_absolute() or any(part in {"", ".", ".."} for part in relative.parts):
        _fail("GIT_BROKER_PATH_INVALID", "Git Broker paths must stay inside the project")
    for part in relative.parts:
        if part.endswith((".", " ")) or _WINDOWS_RESERVED.fullmatch(part):
            _fail("GIT_BROKER_PATH_INVALID", "Git Broker paths are not portable")
    rendered = relative.as_posix()
    key = rendered.casefold() if os.name == "nt" else rendered
    if key in {".git", ".agent-workforce"} or key.startswith((".git/", ".agent-workforce/")):
        _fail("GIT_BROKER_PATH_INVALID", "Git Broker cannot target Git or Workforce state")
    target = project.joinpath(*relative.parts)
    _assert_path_chain(project, target)
    try:
        target.resolve(strict=False).relative_to(project.resolve(strict=True))
    except (OSError, RuntimeError, ValueError):
        _fail("GIT_BROKER_PATH_INVALID", "Git Broker path escapes the project")
    if target.exists() and target.is_dir():
        _fail("GIT_BROKER_PATH_INVALID", "Git Broker requires explicit leaf paths")
    return rendered


def _paths(project: Path, values: Any) -> list[str]:
    if not isinstance(values, list) or not values or len(values) > _MAX_PATHS:
        _fail("INVALID_GIT_BROKER_REQUEST", "paths must be a bounded non-empty array")
    normalized = [_canonical_path(project, value) for value in values]
    if len(set(normalized)) != len(normalized):
        _fail("INVALID_GIT_BROKER_REQUEST", "paths cannot contain duplicates")
    if sum(len(value.encode("utf-8")) + 1 for value in normalized) > _MAX_ARGV_BYTES // 2:
        _fail("INVALID_GIT_BROKER_REQUEST", "path arguments exceed the platform-safe bound")
    return normalized


def _policy(connection: Any) -> tuple[int, list[dict[str, Any]]]:
    row = connection.execute(
        """
        SELECT version.template_version, policy.body_json
        FROM project_organization AS project
        JOIN organizations AS organization ON organization.organization_id = project.organization_id
        JOIN organization_versions AS version
          ON version.organization_id = organization.organization_id
         AND version.organization_version = organization.current_organization_version
        JOIN organization_ownership_policies AS policy
          ON policy.organization_id = organization.organization_id
         AND policy.revision = organization.ownership_revision
        WHERE project.singleton_id = 1
        """
    ).fetchone()
    if row is None:
        _fail("GIT_BROKER_POLICY_UNAVAILABLE", "The organization Git policy is unavailable")
    try:
        entries = json.loads(row["body_json"])
    except (TypeError, json.JSONDecodeError):
        entries = None
    if not isinstance(entries, list):
        _fail("GIT_BROKER_POLICY_UNAVAILABLE", "The organization ownership policy is invalid")
    return int(row["template_version"]), entries


def _path_owner(entries: list[dict[str, Any]], path: str) -> str | None:
    candidate = path.casefold() if os.name == "nt" else path
    owner: str | None = None
    for entry in entries:
        alias = entry.get("owner_role") if isinstance(entry, dict) else None
        scopes = entry.get("paths") if isinstance(entry, dict) else None
        if not isinstance(alias, str) or not isinstance(scopes, list):
            return None
        for scope in scopes:
            if not isinstance(scope, str):
                return None
            tree = scope.endswith("/**")
            base = (scope[:-3] if tree else scope).rstrip("/")
            base_key = base.casefold() if os.name == "nt" else base
            if candidate == base_key or (tree and candidate.startswith(base_key + "/")):
                if owner is not None and owner != alias:
                    return None
                owner = alias
    return owner


def _validate_owned_paths(
    entries: list[dict[str, Any]],
    paths: list[str],
    alias: str,
    *,
    mutation: bool,
) -> None:
    for path in paths:
        owner = _path_owner(entries, path)
        if owner is None:
            _fail("GIT_BROKER_OWNERSHIP_VIOLATION", "A Git Broker path is unowned", path=path)
        if not mutation and alias != "release-manager" and owner != alias:
            _fail(
                "GIT_BROKER_OWNERSHIP_VIOLATION",
                "A Git Broker read crosses the employee ownership boundary",
                path=path,
                owner=owner,
            )


def _dangerous_attribute_data(data: bytes, *, label: str) -> None:
    try:
        text = data.decode("utf-8", "strict")
    except UnicodeError:
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Git attributes must be valid UTF-8", path=label)
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        for token in stripped.split()[1:]:
            name = token.lstrip("-!").split("=", 1)[0].casefold()
            if name in {"filter", "diff", "merge", "working-tree-encoding"}:
                _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Executable Git attributes are not allowed", path=label)


def _attribute_paths(project: Path, paths: list[str]) -> list[Path]:
    found = {project / ".gitattributes"}
    for raw in paths:
        parent = project.joinpath(*PurePosixPath(raw).parts).parent
        while _is_within(parent, project) and parent != project:
            found.add(parent / ".gitattributes")
            parent = parent.parent
    return sorted(found, key=lambda value: value.as_posix())


def _parse_local_config(data: bytes) -> None:
    try:
        text = data.decode("utf-8", "strict")
    except UnicodeError:
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", "The local Git configuration is not UTF-8")
    current = ""
    dangerous_sections = {"alias", "credential", "diff", "filter", "include", "includeif", "merge", "pager", "url"}
    dangerous_keys = {
        "core.attributesfile",
        "core.editor",
        "core.excludesfile",
        "core.fsmonitor",
        "core.hookspath",
        "core.pager",
        "core.sshcommand",
        "core.worktree",
        "extensions.worktreeconfig",
        "gpg.program",
        "sequence.editor",
    }
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip().casefold()
            section_root = re.split(r"[ .\t\"]", current, 1)[0]
            if section_root in dangerous_sections:
                _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Executable local Git configuration is not allowed", section=current)
            continue
        if "=" not in line or not current:
            _fail("GIT_BROKER_REPOSITORY_UNSAFE", "The local Git configuration is invalid")
        option, raw_value = line.split("=", 1)
        option = option.strip().casefold()
        value = raw_value.strip().casefold()
        section_root = re.split(r"[ .\t\"]", current, 1)[0]
        key = f"{section_root}.{option}"
        if key == "core.bare" and value not in {"false", "no", "off", "0"}:
            _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Bare Git repositories are not supported", key=key)
        if key in dangerous_keys:
            _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Executable local Git configuration is not allowed", key=key)


def _repository_controls(project: Path, paths: list[str]) -> dict[str, str]:
    git_dir = project / ".git"
    _ordinary_directory(project, label="Workforce project root")
    _ordinary_directory(git_dir, label="Git control directory")
    config = _bounded_regular_bytes(git_dir / "config", label=".git/config", missing_ok=False)
    _parse_local_config(config)
    if (git_dir / "config.worktree").exists():
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Per-worktree Git configuration is not supported")
    controls: dict[str, str] = {".git/config": hashlib.sha256(config).hexdigest()}
    for path, label in (
        (git_dir / "info" / "attributes", ".git/info/attributes"),
        (git_dir / "info" / "exclude", ".git/info/exclude"),
    ):
        data = _bounded_regular_bytes(path, label=label)
        controls[label] = hashlib.sha256(data).hexdigest()
        if label.endswith("attributes"):
            _dangerous_attribute_data(data, label=label)
    for path in _attribute_paths(project, paths):
        relative = path.relative_to(project).as_posix()
        data = _bounded_regular_bytes(path, label=relative)
        controls[relative] = hashlib.sha256(data).hexdigest()
        _dangerous_attribute_data(data, label=relative)
    return controls


def _repository_identity(git: Path, project: Path) -> dict[str, str]:
    expected_project = _ordinary_directory(project, label="Workforce project root")
    expected_git = _ordinary_directory(project / ".git", label="Git control directory")
    top = Path(_git_text(git, project, ["rev-parse", "--show-toplevel"]).strip()).resolve(strict=True)
    git_dir = Path(_git_text(git, project, ["rev-parse", "--absolute-git-dir"]).strip()).resolve(strict=True)
    common_raw = _git_text(git, project, ["rev-parse", "--git-common-dir"]).strip()
    common = Path(common_raw)
    if not common.is_absolute():
        common = project / common
    common = common.resolve(strict=True)
    bare = _git_text(git, project, ["rev-parse", "--is-bare-repository"]).strip()
    if top != expected_project or git_dir != expected_git or common != expected_git or bare != "false":
        _fail(
            "GIT_BROKER_REPOSITORY_UNSAFE",
            "Git Broker supports only the canonical main project worktree",
        )
    tracked = _git_bytes(git, project, ["ls-files", "-z", "--", ".agent-workforce"])
    ignored_status, _, _ = _run_bounded(
        git,
        project,
        ["check-ignore", "-q", "--", ".agent-workforce/workforce.sqlite3"],
    )
    if tracked or ignored_status != 0:
        _fail(
            "GIT_BROKER_REPOSITORY_UNSAFE",
            "Workforce state must be untracked and ignored before managed Git runs",
        )
    return {
        "top_level": expected_project.as_posix(),
        "git_dir": expected_git.as_posix(),
        "common_dir": expected_git.as_posix(),
    }


def _state(git: Path, project: Path) -> dict[str, Any]:
    head = _git_text(git, project, ["rev-parse", "--verify", "HEAD^{commit}"], allow_failure=True).strip() or None
    branch = _git_text(git, project, ["symbolic-ref", "--quiet", "--short", "HEAD"], allow_failure=True).strip() or None
    staged_raw = _git_text(git, project, ["diff", "--cached", "--name-only", "--no-renames", "-z"])
    staged = [value for value in staged_raw.split("\x00") if value]
    staged_diff = _git_bytes(
        git,
        project,
        ["diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames", "--"],
        max_output_bytes=_MAX_EVIDENCE_BYTES,
    )
    status = _git_bytes(git, project, ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=all"])
    index = _bounded_regular_bytes(project / ".git" / "index", label=".git/index", limit=64 * 1024 * 1024)
    return {
        "head": head,
        "branch": branch,
        "staged_paths": staged,
        "staged_sha256": hashlib.sha256(staged_diff).hexdigest(),
        "index_sha256": hashlib.sha256(index).hexdigest(),
        "worktree_sha256": hashlib.sha256(status).hexdigest(),
        "dirty": bool(status),
    }


def _snapshot(git: Path, project: Path, paths: list[str]) -> dict[str, Any]:
    identity = _repository_identity(git, project)
    state = _state(git, project)
    controls = _repository_controls(project, sorted(set(paths) | set(state["staged_paths"])))
    if state["branch"] is None:
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Managed Git requires a named branch")
    return {"identity": identity, "controls": controls, "state": state}


def _index_records(git: Path, project: Path) -> dict[str, list[str]]:
    raw = _git_bytes(git, project, ["ls-files", "--stage", "-z"])
    records: dict[str, list[str]] = {}
    for encoded in (value for value in raw.split(b"\x00") if value):
        if b"\t" not in encoded:
            _fail("GIT_BROKER_REPOSITORY_UNSAFE", "The Git index contains invalid records")
        _, encoded_path = encoded.split(b"\t", 1)
        try:
            path = encoded_path.decode("utf-8", "strict")
            rendered = encoded.decode("utf-8", "strict")
        except UnicodeError:
            _fail("GIT_BROKER_REPOSITORY_UNSAFE", "The Git index contains non-UTF-8 paths")
        records.setdefault(path, []).append(rendered)
    return records


def _records_outside_paths_sha256(records: dict[str, list[str]], paths: list[str]) -> str:
    excluded = set(paths)
    outside = [record for path, values in records.items() if path not in excluded for record in values]
    return content_hash(sorted(outside))


def _status_outside_paths_sha256(git: Path, project: Path, paths: list[str]) -> str:
    raw = _git_bytes(
        git,
        project,
        [
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignore-submodules=all",
        ],
    )
    excluded = set(paths)
    outside: list[str] = []
    for encoded in (value for value in raw.split(b"\x00") if value):
        if len(encoded) < 4 or encoded[2:3] != b" ":
            _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Git returned invalid worktree status evidence")
        try:
            path = encoded[3:].decode("utf-8", "strict")
            rendered = encoded.decode("utf-8", "strict")
        except UnicodeError:
            _fail("GIT_BROKER_REPOSITORY_UNSAFE", "The worktree contains non-UTF-8 paths")
        if path not in excluded:
            outside.append(rendered)
    return content_hash(sorted(outside))


def _worktree_file_fingerprint(git: Path, project: Path, path: str) -> dict[str, Any]:
    target = project.joinpath(*PurePosixPath(path).parts)
    try:
        metadata = target.lstat()
    except FileNotFoundError:
        return {"kind": "missing"}
    except OSError:
        _fail("GIT_BROKER_PATH_INVALID", "Git Broker path is unreadable", path=path)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or target.is_symlink()
        or _is_reparse(metadata)
        or metadata.st_nlink != 1
    ):
        _fail("GIT_BROKER_PATH_INVALID", "ADD_PATHS recovery requires ordinary leaf files", path=path)
    blob = _git_text(git, project, ["hash-object", f"--path={path}", "--", path]).strip()
    if _FULL_SHA.fullmatch(blob) is None:
        _fail("GIT_BROKER_REPOSITORY_UNSAFE", "Git returned an invalid blob identity", path=path)
    return {
        "kind": "file",
        "blob": blob,
        "executable": bool(metadata.st_mode & stat.S_IXUSR),
    }


def _add_completion_proof(git: Path, project: Path, paths: list[str]) -> dict[str, Any]:
    records = _index_records(git, project)
    filemode = _git_text(git, project, ["config", "--bool", "core.filemode"], allow_failure=True).strip() == "true"
    desired_entries: dict[str, str | None] = {}
    fingerprints: dict[str, dict[str, Any]] = {}
    for path in paths:
        existing = records.get(path, [])
        if len(existing) > 1:
            _fail("GIT_BROKER_RECOVERY_REQUIRED", "ADD_PATHS cannot reserve a conflicted index entry", path=path)
        fingerprint = _worktree_file_fingerprint(git, project, path)
        fingerprints[path] = fingerprint
        if fingerprint["kind"] == "missing":
            desired_entries[path] = None
            continue
        if existing:
            metadata = existing[0].split("\t", 1)[0].split()
            if len(metadata) != 3 or metadata[2] != "0":
                _fail("GIT_BROKER_RECOVERY_REQUIRED", "ADD_PATHS cannot reserve a non-stage-zero index entry", path=path)
            mode = metadata[0]
        else:
            mode = "100644"
        if filemode:
            mode = "100755" if fingerprint["executable"] else "100644"
        desired_entries[path] = f"{mode} {fingerprint['blob']} 0\t{path}"
    return {
        "version": 1,
        "desired_entries": desired_entries,
        "worktree_fingerprints": fingerprints,
        "outside_index_sha256": _records_outside_paths_sha256(records, paths),
        "outside_status_sha256": _status_outside_paths_sha256(git, project, paths),
    }


def _add_completion_is_proven(
    git: Path,
    project: Path,
    paths: list[str],
    pre: dict[str, Any],
    post: dict[str, Any],
    proof: Any,
) -> bool:
    if not isinstance(proof, dict) or proof.get("version") != 1:
        return False
    if post.get("identity") != pre.get("identity") or post.get("controls") != pre.get("controls"):
        return False
    pre_state = pre.get("state")
    post_state = post.get("state")
    if not isinstance(pre_state, dict) or not isinstance(post_state, dict):
        return False
    if post_state.get("head") != pre_state.get("head") or post_state.get("branch") != pre_state.get("branch"):
        return False
    desired_entries = proof.get("desired_entries")
    fingerprints = proof.get("worktree_fingerprints")
    if not isinstance(desired_entries, dict) or set(desired_entries) != set(paths):
        return False
    if not isinstance(fingerprints, dict) or set(fingerprints) != set(paths):
        return False
    records = _index_records(git, project)
    for path in paths:
        desired = desired_entries[path]
        actual = records.get(path, [])
        if actual != ([] if desired is None else [desired]):
            return False
        if _worktree_file_fingerprint(git, project, path) != fingerprints[path]:
            return False
    return (
        _records_outside_paths_sha256(records, paths) == proof.get("outside_index_sha256")
        and _status_outside_paths_sha256(git, project, paths) == proof.get("outside_status_sha256")
    )


def _init_completion_is_proven(
    git: Path,
    project: Path,
    post: dict[str, Any],
    branch: Any,
) -> bool:
    state = post.get("state")
    if not isinstance(state, dict) or not isinstance(branch, str):
        return False
    if (
        state.get("head") is not None
        or state.get("branch") != branch
        or state.get("staged_paths") != []
        or _index_records(git, project)
    ):
        return False
    status, refs, _ = _run_bounded(git, project, ["show-ref"])
    return status == 1 and refs == b""


def _write_initial_exclude(project: Path) -> None:
    info = _ordinary_directory(project / ".git" / "info", label="Git info directory")
    exclude = info / "exclude"
    current = _bounded_regular_bytes(exclude, label=".git/info/exclude")
    lines = current.decode("utf-8", "strict").splitlines()
    if ".agent-workforce/" in {line.strip() for line in lines}:
        return
    updated = current
    if updated and not updated.endswith(b"\n"):
        updated += b"\n"
    updated += b".agent-workforce/\n"
    handle = tempfile.NamedTemporaryFile(prefix="exclude-", dir=info, delete=False)
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(updated)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, exclude)
        _bounded_regular_bytes(exclude, label=".git/info/exclude", missing_ok=False)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def _setting(connection: Any, key: str) -> dict[str, Any] | None:
    row = connection.execute("SELECT value_json FROM project_settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        value = json.loads(row["value_json"])
    except (TypeError, json.JSONDecodeError):
        _fail("GIT_BROKER_STATE_INVALID", "The durable Git Broker state is invalid")
    if not isinstance(value, dict):
        _fail("GIT_BROKER_STATE_INVALID", "The durable Git Broker state is invalid")
    return value


def _store_setting(connection: Any, key: str, value: dict[str, Any]) -> None:
    encoded = json_dumps(value)
    if len(encoded.encode("utf-8")) > _MAX_RECEIPT_BYTES:
        _fail("GIT_BROKER_OUTPUT_TOO_LARGE", "The durable Git Broker record exceeds its bound")
    connection.execute(
        """
        INSERT INTO project_settings(key, value_json, updated_at) VALUES (?, ?, ?)
        ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
        """,
        (key, encoded, utc_now()),
    )


def _receipt_key(role_id: str, command_id: str) -> str:
    digest = hashlib.sha256(f"{role_id}\0{command_id}".encode("utf-8")).hexdigest()
    return f"git_broker_receipt_v1:{digest}"


def _current_actor(connection: Any, identity: Mapping[str, Any]) -> dict[str, Any]:
    session_id = identity.get("session_id")
    row = connection.execute(
        """
        SELECT role.role_id, role.alias, role.status AS role_status,
               role.active_employee_id, role.routing_epoch AS role_epoch,
               employee.employee_id, employee.kind, employee.status AS employee_status,
               employee.routing_epoch AS employee_epoch,
               session.status AS session_status
        FROM roles AS role
        JOIN employees AS employee ON employee.role_id = role.role_id
        JOIN employee_sessions AS session ON session.employee_id = employee.employee_id
        WHERE role.role_id = ? AND employee.employee_id = ? AND session.session_id = ?
        """,
        (identity.get("role_id"), identity.get("employee_id"), session_id),
    ).fetchone()
    if (
        row is None
        or row["role_status"] != "ACTIVE"
        or row["employee_status"] != "ACTIVE"
        or row["session_status"] != "ACTIVE"
        or row["kind"] != "ROOT"
        or row["active_employee_id"] != row["employee_id"]
        or row["role_epoch"] != row["employee_epoch"]
    ):
        _fail("GIT_BROKER_ROLE_FORBIDDEN", "Only the current routed ACTIVE root employee may use Git Broker")
    return dict(row)


def _check_inflight(connection: Any) -> None:
    active, valid = _active_code_write_inflight(connection)
    if not valid:
        _fail("GIT_BROKER_INFLIGHT_INVALID", "The code-write in-flight ledger is invalid")
    if active:
        tool_ids = sorted(active)
        _fail(
            "GIT_BROKER_WORKTREE_RESERVED",
            "A code write is still in flight",
            active_count=len(tool_ids),
            tool_use_id_sample=tool_ids[:8],
            tool_use_ids_sha256=content_hash(tool_ids),
        )


def _check_writer_lease(connection: Any) -> None:
    active, invalid = _active_code_git_lease(connection)
    if invalid:
        _fail("GIT_BROKER_LEASE_INVALID", "The code-writer lease ledger is inconsistent")
    if active is None:
        return
    task_id = active.get("task_id")
    row = connection.execute("SELECT status FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        _fail("GIT_BROKER_LEASE_INVALID", "The code-writer lease references a missing task")
    if row["status"] == "IN_PROGRESS":
        _fail("GIT_BROKER_WORKTREE_RESERVED", "An active code-writer task still owns the shared root", task_id=task_id)


def _task_evidence(
    connection: Any,
    entries: list[dict[str, Any]],
    *,
    project: Path,
    task_id: Any,
    expected_version: Any,
    affected_paths: list[str],
) -> str:
    if not isinstance(task_id, str) or _CANONICAL_TASK.fullmatch(task_id) is None:
        _fail("INVALID_GIT_BROKER_REQUEST", "A canonical reviewed task_id is required")
    if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 1:
        _fail("INVALID_GIT_BROKER_REQUEST", "expected_task_version must be a positive integer")
    row = connection.execute(
        """
        SELECT task.*, role.alias AS owner_alias
        FROM tasks AS task JOIN roles AS role ON role.role_id = task.owner_role_id
        WHERE task.task_id = ?
        """,
        (task_id,),
    ).fetchone()
    if row is None or row["status"] != "DONE" or row["version"] != expected_version:
        _fail("GIT_BROKER_REVIEW_REQUIRED", "The exact reviewed task version is not DONE")
    try:
        artifacts = json.loads(row["artifacts_json"])
        verification = json.loads(row["verification_json"])
    except (TypeError, json.JSONDecodeError):
        _fail("GIT_BROKER_REVIEW_REQUIRED", "The reviewed task evidence is invalid")
    checkpoint = row["checkpoint"]
    if (
        not isinstance(checkpoint, str)
        or not checkpoint.strip()
        or not isinstance(artifacts, list)
        or not artifacts
        or not isinstance(verification, dict)
        or not verification
    ):
        _fail("GIT_BROKER_REVIEW_REQUIRED", "DONE requires checkpoint, artifacts, and verification evidence")
    artifact_paths: set[str] = set()
    for value in artifacts:
        path_value = value.get("path") if isinstance(value, dict) else value
        if not isinstance(path_value, str):
            continue
        try:
            artifact_paths.add(_canonical_path(project, path_value))
        except WorkforceError:
            continue
    if any(path not in artifact_paths for path in affected_paths):
        _fail("GIT_BROKER_REVIEW_REQUIRED", "The reviewed task does not bind every affected path")
    if any(_path_owner(entries, path) != row["owner_alias"] for path in affected_paths):
        _fail("GIT_BROKER_REVIEW_REQUIRED", "The reviewed task crosses its role ownership boundary")
    evidence = {
        "task_id": task_id,
        "version": row["version"],
        "status": row["status"],
        "checkpoint": checkpoint,
        "artifacts": artifacts,
        "verification": verification,
    }
    return content_hash(evidence)


def _receipt_replay(
    connection: Any,
    actor: dict[str, Any],
    command_id: str,
    request_hash: str,
) -> dict[str, Any] | None:
    value = _setting(connection, _receipt_key(actor["role_id"], command_id))
    if value is None:
        return None
    if (
        value.get("version") != 1
        or value.get("request_hash") != request_hash
        or value.get("employee_id") != actor["employee_id"]
        or value.get("routing_epoch") != actor["role_epoch"]
    ):
        _fail("IDEMPOTENCY_CONFLICT", "The Git Broker command_id was reused across a different request or actor")
    if value.get("outcome") == "FAILED":
        error = value.get("error")
        if not isinstance(error, dict) or not isinstance(error.get("code"), str):
            _fail("GIT_BROKER_STATE_INVALID", "The durable Git Broker failure receipt is invalid")
        _fail(error["code"], "The managed Git command previously failed", **(error.get("details") or {}))
    result = value.get("result")
    if value.get("outcome") != "COMPLETED" or not isinstance(result, dict):
        _fail("GIT_BROKER_STATE_INVALID", "The durable Git Broker receipt is invalid")
    replay = json.loads(json.dumps(result))
    replay["replayed"] = True
    replay["output_available"] = False
    return replay


def _persist_receipt(
    connection: Any,
    actor: dict[str, Any],
    *,
    command_id: str,
    request_hash: str,
    outcome: str,
    result: dict[str, Any] | None = None,
    error: dict[str, Any] | None = None,
) -> None:
    durable_result = None
    if result is not None:
        durable_result = {key: value for key, value in result.items() if key != "output"}
        durable_result["output_available"] = False
    value = {
        "version": 1,
        "request_hash": request_hash,
        "employee_id": actor["employee_id"],
        "routing_epoch": actor["role_epoch"],
        "outcome": outcome,
        "result": durable_result,
        "error": error,
    }
    key = _receipt_key(actor["role_id"], command_id)
    _store_setting(connection, key, value)
    connection.execute(
        """
        INSERT INTO audit_events(audit_id, event_type, role_id, employee_id, details_json, created_at)
        VALUES (?, 'ORGANIZATION_GIT_BROKER_RECEIPT', ?, ?, ?, ?)
        """,
        (
            new_id("audit"),
            actor["role_id"],
            actor["employee_id"],
            json_dumps(
                {
                    "receipt_key_sha256": hashlib.sha256(key.encode("utf-8")).hexdigest(),
                    "request_hash": request_hash,
                    "routing_epoch": actor["role_epoch"],
                    "outcome": outcome,
                    "result": durable_result,
                    "error": error,
                }
            ),
            utc_now(),
        ),
    )


def _affected_revert_paths(git: Path, project: Path, commit: str) -> list[str]:
    resolved = _git_text(git, project, ["rev-parse", "--verify", f"{commit}^{{commit}}"]).strip()
    if resolved != commit:
        _fail("INVALID_GIT_BROKER_REQUEST", "REVERT commit must be the exact full object id")
    body = _git_text(git, project, ["cat-file", "-p", commit])
    if sum(1 for line in body.splitlines() if line.startswith("parent ")) != 1:
        _fail("INVALID_GIT_BROKER_REQUEST", "REVERT supports only a non-root, non-merge commit")
    raw = _git_text(git, project, ["diff-tree", "--no-commit-id", "--name-only", "--no-renames", "-r", "-z", commit])
    paths = [value for value in raw.split("\x00") if value]
    if not paths:
        _fail("INVALID_GIT_BROKER_REQUEST", "REVERT commit has no bounded file changes")
    return paths


def _mutation_plan(
    connection: Any,
    git: Path,
    project: Path,
    entries: list[dict[str, Any]],
    actor: dict[str, Any],
    operation: str,
    args: dict[str, Any],
    paths: list[str],
    snapshot: dict[str, Any],
) -> tuple[list[str], list[str], str | None]:
    state = snapshot["state"]
    if operation == "ADD_PATHS":
        _validate_owned_paths(entries, paths, actor["alias"], mutation=True)
        _repository_controls(project, paths)
        return ["add", "--", *paths], list(paths), None
    if operation == "COMMIT":
        message = args["message"]
        expected_head = args["expected_head"]
        staged_sha256 = args["staged_sha256"]
        if (
            not isinstance(message, str)
            or not message.strip()
            or len(message) > 10_000
            or "\x00" in message
            or (
                expected_head is not None
                and (
                    not isinstance(expected_head, str)
                    or _FULL_SHA.fullmatch(expected_head) is None
                )
            )
            or not isinstance(staged_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", staged_sha256) is None
            or state["head"] != expected_head
            or state["staged_sha256"] != staged_sha256
            or not state["staged_paths"]
        ):
            _fail(
                "GIT_BROKER_REVIEW_REQUIRED",
                "COMMIT does not match the reviewed HEAD and staged diff",
            )
        affected_paths = [
            _canonical_path(project, value) for value in state["staged_paths"]
        ]
        _validate_owned_paths(entries, affected_paths, actor["alias"], mutation=True)
        _repository_controls(project, affected_paths)
        if expected_head is None:
            if args["task_id"] is not None or args["expected_task_version"] is not None:
                _fail(
                    "INVALID_GIT_BROKER_REQUEST",
                    "The initial baseline must not claim task review evidence",
                )
            review_sha256 = None
        else:
            review_sha256 = _task_evidence(
                connection,
                entries,
                project=project,
                task_id=args["task_id"],
                expected_version=args["expected_task_version"],
                affected_paths=affected_paths,
            )
        return ["commit", "--no-verify", "-m", message], affected_paths, review_sha256
    if operation == "REVERT":
        commit = args["commit"]
        if (
            not isinstance(commit, str)
            or _FULL_SHA.fullmatch(commit) is None
            or state["head"] != commit
            or state["dirty"]
        ):
            _fail(
                "INVALID_GIT_BROKER_REQUEST",
                "REVERT requires the current full HEAD and a clean worktree",
            )
        affected_paths = [
            _canonical_path(project, value)
            for value in _affected_revert_paths(git, project, commit)
        ]
        _validate_owned_paths(entries, affected_paths, actor["alias"], mutation=True)
        _repository_controls(project, affected_paths)
        review_sha256 = _task_evidence(
            connection,
            entries,
            project=project,
            task_id=args["task_id"],
            expected_version=args["expected_task_version"],
            affected_paths=affected_paths,
        )
        return ["revert", "--no-edit", commit], affected_paths, review_sha256
    _fail("INVALID_GIT_BROKER_REQUEST", "Unsupported managed Git mutation")


def _request_contract(project: Path, request: dict[str, Any]) -> tuple[str, str, dict[str, Any], list[str]]:
    _exact_object(request, {"command_id", "operation", "args"}, label="request")
    command_id = request["command_id"]
    operation = request["operation"]
    args = request["args"]
    if not isinstance(command_id, str) or _COMMAND_ID.fullmatch(command_id) is None:
        _fail("INVALID_GIT_BROKER_REQUEST", "command_id is invalid")
    if operation not in _OPERATIONS or not isinstance(args, dict):
        _fail("INVALID_GIT_BROKER_REQUEST", "operation or args are invalid")
    expected = {
        "INIT": {"branch"},
        "ADD_PATHS": {"paths"},
        "COMMIT": {"message", "expected_head", "staged_sha256", "task_id", "expected_task_version"},
        "REVERT": {"commit", "task_id", "expected_task_version"},
        "STATUS": set(),
        "DIFF": {"cached", "paths"},
        "RECOVER": set(),
    }[operation]
    _exact_object(args, expected, label=f"{operation} args")
    normalized = dict(args)
    paths: list[str] = []
    if operation in {"ADD_PATHS", "DIFF"}:
        paths = _paths(project, args["paths"])
        normalized["paths"] = paths
    if operation == "INIT":
        if not isinstance(args["branch"], str) or _BRANCH.fullmatch(args["branch"]) is None:
            _fail("INVALID_GIT_BROKER_REQUEST", "INIT branch is invalid")
    if operation == "DIFF" and type(args["cached"]) is not bool:
        _fail("INVALID_GIT_BROKER_REQUEST", "DIFF cached must be a boolean")
    request_hash = content_hash({"operation": operation, "args": normalized})
    return command_id, operation, normalized, paths


def _execute_read(git: Path, project: Path, operation: str, args: dict[str, Any], paths: list[str]) -> bytes:
    if operation == "STATUS":
        arguments = ["status", "--short", "--untracked-files=all"]
    else:
        arguments = ["diff", "--no-ext-diff", "--no-textconv"]
        if args["cached"]:
            arguments.append("--cached")
        arguments.extend(["--", *paths])
    status, stdout, stderr = _run_bounded(git, project, arguments)
    if status:
        _fail("GIT_BROKER_COMMAND_FAILED", "Managed Git read failed", exit_code=status, stderr_sha256=hashlib.sha256(stderr).hexdigest())
    return stdout


def _result(
    operation: str,
    request_hash: str,
    git_sha256: str,
    pre: dict[str, Any],
    post: dict[str, Any],
    paths: list[str],
    stdout: bytes,
    stderr: bytes,
    *,
    review_sha256: str | None = None,
) -> dict[str, Any]:
    receipt = {
        "request_hash": request_hash,
        "operation": operation,
        "pre": pre,
        "post": post,
        "paths": paths,
        "review_sha256": review_sha256,
        "output_sha256": hashlib.sha256(stdout).hexdigest(),
        "stderr_sha256": hashlib.sha256(stderr).hexdigest(),
        "git_sha256": git_sha256,
    }
    try:
        output = stdout.decode("utf-8", "strict")
    except UnicodeError:
        _fail("GIT_BROKER_OUTPUT_INVALID", "Managed Git output is not valid UTF-8")
    return {"operation": operation, "receipt": receipt, "output": output, "replayed": False, "output_available": True}


def _recover_reservation(
    workforce: Workforce,
    *,
    identity: Mapping[str, Any],
    command_id: str,
    request_hash: str,
    git: Path,
    git_sha256: str,
    project: Path,
) -> dict[str, Any]:
    with workforce.database.immediate() as connection:
        actor = _current_actor(connection, identity)
        template_version, _ = _policy(connection)
        if template_version != 3 or actor["alias"] != "release-manager":
            _fail("GIT_BROKER_ROLE_FORBIDDEN", "Only release-manager may recover a managed Git mutation")
        replay = _receipt_replay(connection, actor, command_id, request_hash)
        if replay is not None:
            return replay
        _check_inflight(connection)
        _check_writer_lease(connection)
        reservation = _setting(connection, _ACTIVE_SETTING)
        if reservation is None:
            _fail("GIT_BROKER_RECOVERY_NOT_REQUIRED", "No managed Git mutation requires recovery")
        required = {
            "version",
            "command_id",
            "request_hash",
            "operation",
            "args",
            "paths",
            "affected_paths",
            "review_sha256",
            "employee_id",
            "role_id",
            "routing_epoch",
            "pre",
            "precondition_sha256",
            "plan_sha256",
            "git_sha256",
            "completion_proof",
            "created_at",
        }
        if set(reservation) != required or reservation.get("version") != 2:
            _fail("GIT_BROKER_RECOVERY_REQUIRED", "The durable Git mutation reservation is not recoverable")
        if reservation.get("role_id") != actor["role_id"]:
            _fail("GIT_BROKER_ROLE_FORBIDDEN", "Only the currently routed owner role may recover this reservation")
        if reservation.get("git_sha256") != git_sha256:
            _fail("GIT_BROKER_RECOVERY_REQUIRED", "The trusted Git executable changed after reservation")

        original_request = {
            "command_id": reservation.get("command_id"),
            "operation": reservation.get("operation"),
            "args": reservation.get("args"),
        }
        stored_affected_paths = reservation.get("affected_paths")
        if (
            not isinstance(stored_affected_paths, list)
            or len(stored_affected_paths) > _MAX_PATHS
            or any(not isinstance(value, str) for value in stored_affected_paths)
        ):
            _fail("GIT_BROKER_RECOVERY_REQUIRED", "The durable Git mutation path evidence is invalid")
        try:
            original_command_id, original_operation, original_args, original_paths = _request_contract(
                project, original_request
            )
            affected_paths = [
                _canonical_path(project, value) for value in stored_affected_paths
            ]
        except WorkforceError as exc:
            _fail(
                "GIT_BROKER_RECOVERY_REQUIRED",
                "The durable Git mutation reservation failed validation",
                cause_code=exc.code,
            )
        if original_operation not in _MUTATIONS or original_paths != reservation.get("paths"):
            _fail("GIT_BROKER_RECOVERY_REQUIRED", "The durable Git mutation request changed")
        original_request_hash = content_hash({"operation": original_operation, "args": original_args})
        review_sha256 = reservation.get("review_sha256")
        if (
            original_request_hash != reservation.get("request_hash")
            or content_hash(reservation.get("pre")) != reservation.get("precondition_sha256")
            or content_hash(
                {
                    "operation": original_operation,
                    "paths": affected_paths,
                    "review_sha256": review_sha256,
                }
            )
            != reservation.get("plan_sha256")
        ):
            _fail("GIT_BROKER_RECOVERY_REQUIRED", "The durable Git mutation reservation failed integrity checks")
        if _setting(connection, _receipt_key(actor["role_id"], original_command_id)) is not None:
            _fail("GIT_BROKER_RECOVERY_REQUIRED", "A receipt and active reservation exist for the same Git command")

        pre = reservation["pre"]
        if original_operation == "INIT" and not (project / ".git").exists():
            current: dict[str, Any] = {"git_exists": False}
        else:
            try:
                current = _snapshot(git, project, affected_paths)
            except WorkforceError as exc:
                _fail(
                    "GIT_BROKER_RECOVERY_REQUIRED",
                    "Repository state cannot be safely inspected for recovery",
                    cause_code=exc.code,
                )
        precondition_restored = content_hash(current) == reservation["precondition_sha256"]
        if precondition_restored:
            recovered_outcome = "NOT_EXECUTED"
            original_result = None
        else:
            try:
                init_completed = original_operation == "INIT" and _init_completion_is_proven(
                    git,
                    project,
                    current,
                    original_args.get("branch"),
                )
                add_completed = original_operation == "ADD_PATHS" and _add_completion_is_proven(
                    git,
                    project,
                    affected_paths,
                    pre,
                    current,
                    reservation.get("completion_proof"),
                )
            except WorkforceError as exc:
                _fail(
                    "GIT_BROKER_RECOVERY_REQUIRED",
                    "Repository completion evidence cannot be safely verified",
                    cause_code=exc.code,
                )
            if not init_completed and not add_completed:
                _fail(
                    "GIT_BROKER_RECOVERY_REQUIRED",
                    "Repository state is neither the reserved precondition nor a proven completed mutation state",
                    operation=original_operation,
                    reservation_sha256=content_hash(reservation),
                )
            recovered_outcome = "COMPLETED"
            original_result = _result(
                original_operation,
                original_request_hash,
                git_sha256,
                pre,
                current,
                affected_paths,
                b"",
                b"",
                review_sha256=review_sha256,
            )
            original_result["receipt"]["recovered_from"] = {
                "employee_id": reservation["employee_id"],
                "routing_epoch": reservation["routing_epoch"],
            }
            _persist_receipt(
                connection,
                actor,
                command_id=original_command_id,
                request_hash=original_request_hash,
                outcome="COMPLETED",
                result=original_result,
            )

        result = {
            "operation": "RECOVER",
            "recovered_outcome": recovered_outcome,
            "original_operation": original_operation,
            "original_command_id_sha256": hashlib.sha256(original_command_id.encode("utf-8")).hexdigest(),
            "receipt": original_result["receipt"] if original_result is not None else None,
            "output": "",
            "replayed": False,
            "output_available": False,
        }
        connection.execute("DELETE FROM project_settings WHERE key = ?", (_ACTIVE_SETTING,))
        _persist_receipt(
            connection,
            actor,
            command_id=command_id,
            request_hash=request_hash,
            outcome="COMPLETED",
            result=result,
        )
        return result


def run_git_broker(
    workforce: Workforce,
    *,
    identity: Mapping[str, Any],
    request: dict[str, Any],
) -> dict[str, Any]:
    project = _ordinary_directory(workforce.project_root, label="Workforce project root")
    command_id, operation, args, paths = _request_contract(project, request)
    request_hash = content_hash({"operation": operation, "args": args})
    git, git_sha256 = _trusted_git()

    if operation == "RECOVER":
        return _recover_reservation(
            workforce,
            identity=identity,
            command_id=command_id,
            request_hash=request_hash,
            git=git,
            git_sha256=git_sha256,
            project=project,
        )

    if operation not in _MUTATIONS:
        with workforce.database.immediate() as connection:
            actor = _current_actor(connection, identity)
            template_version, entries = _policy(connection)
            if template_version != 3 or actor["alias"] not in _CODE_ALIASES | {"release-manager"}:
                _fail("GIT_BROKER_ROLE_FORBIDDEN", "This role cannot inspect managed Git state")
            replay = _receipt_replay(connection, actor, command_id, request_hash)
            if replay is not None:
                return replay
            _check_inflight(connection)
            _validate_owned_paths(entries, paths, actor["alias"], mutation=False)
            pre = _snapshot(git, project, paths)
            stdout = _execute_read(git, project, operation, args, paths)
            post = _snapshot(git, project, paths)
            if content_hash(pre) != content_hash(post):
                _fail("GIT_BROKER_REPOSITORY_CHANGED", "Repository state changed during managed Git read", retryable=True)
            result = _result(operation, request_hash, git_sha256, pre, post, paths, stdout, b"")
            _persist_receipt(connection, actor, command_id=command_id, request_hash=request_hash, outcome="COMPLETED", result=result)
            return result

    with workforce.database.immediate() as connection:
        actor = _current_actor(connection, identity)
        template_version, entries = _policy(connection)
        if template_version != 3 or actor["alias"] != "release-manager":
            _fail("GIT_BROKER_ROLE_FORBIDDEN", "Only release-manager may request a managed Git mutation")
        replay = _receipt_replay(connection, actor, command_id, request_hash)
        if replay is not None:
            return replay
        active = _setting(connection, _ACTIVE_SETTING)
        if active is not None:
            code = "GIT_BROKER_RECOVERY_REQUIRED" if active.get("request_hash") == request_hash else "GIT_BROKER_BUSY"
            _fail(code, "A durable Git mutation reservation already exists", reservation_sha256=content_hash(active))
        _check_inflight(connection)
        _check_writer_lease(connection)
        stdout = b""
        stderr = b""
        review_sha256: str | None = None
        affected_paths = list(paths)
        if operation == "INIT":
            if (project / ".git").exists():
                _fail("INVALID_GIT_BROKER_REQUEST", "INIT requires a project without .git")
            pre: dict[str, Any] = {"git_exists": False}
            reserved_affected_paths: list[str] = []
            completion_proof: dict[str, Any] | None = None
            plan_sha256 = content_hash(
                {"operation": operation, "paths": [], "review_sha256": None}
            )
        else:
            preliminary_pre = _snapshot(git, project, paths)
            _, planned_paths, planned_review_sha256 = _mutation_plan(
                connection,
                git,
                project,
                entries,
                actor,
                operation,
                args,
                paths,
                preliminary_pre,
            )
            pre = _snapshot(git, project, planned_paths)
            reserved_affected_paths = planned_paths
            completion_proof = (
                _add_completion_proof(git, project, planned_paths)
                if operation == "ADD_PATHS"
                else None
            )
            plan_sha256 = content_hash(
                {
                    "operation": operation,
                    "paths": planned_paths,
                    "review_sha256": planned_review_sha256,
                }
            )
        _store_setting(
            connection,
            _ACTIVE_SETTING,
            {
                "version": 2,
                "command_id": command_id,
                "request_hash": request_hash,
                "operation": operation,
                "args": args,
                "paths": paths,
                "affected_paths": reserved_affected_paths,
                "review_sha256": planned_review_sha256 if operation != "INIT" else None,
                "employee_id": actor["employee_id"],
                "role_id": actor["role_id"],
                "routing_epoch": actor["role_epoch"],
                "pre": pre,
                "precondition_sha256": content_hash(pre),
                "plan_sha256": plan_sha256,
                "git_sha256": git_sha256,
                "completion_proof": completion_proof,
                "created_at": utc_now(),
            },
        )

    failure: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    with workforce.database.immediate() as connection:
        actor = _current_actor(connection, identity)
        _, entries = _policy(connection)
        reservation = _setting(connection, _ACTIVE_SETTING)
        if (
            reservation is None
            or reservation.get("request_hash") != request_hash
            or reservation.get("employee_id") != actor["employee_id"]
            or reservation.get("routing_epoch") != actor["role_epoch"]
        ):
            _fail("GIT_BROKER_RECOVERY_REQUIRED", "The durable Git mutation reservation changed")
        _check_inflight(connection)
        _check_writer_lease(connection)
        if operation == "INIT":
            live_pre = {"git_exists": (project / ".git").exists()}
        else:
            preliminary_live_pre = _snapshot(git, project, paths)
            arguments, affected_paths, review_sha256 = _mutation_plan(
                connection,
                git,
                project,
                entries,
                actor,
                operation,
                args,
                paths,
                preliminary_live_pre,
            )
            live_pre = _snapshot(git, project, affected_paths)
        if content_hash(live_pre) != reservation["precondition_sha256"]:
            _fail("GIT_BROKER_RECOVERY_REQUIRED", "Repository preconditions changed after reservation")

        if operation == "INIT":
            live_plan_sha256 = content_hash(
                {"operation": operation, "paths": [], "review_sha256": None}
            )
        else:
            live_plan_sha256 = content_hash(
                {
                    "operation": operation,
                    "paths": affected_paths,
                    "review_sha256": review_sha256,
                }
            )
        if live_plan_sha256 != reservation.get("plan_sha256"):
            _fail(
                "GIT_BROKER_RECOVERY_REQUIRED",
                "The reviewed Git mutation plan changed after reservation",
                expected_plan_sha256=reservation.get("plan_sha256"),
                observed_plan_sha256=live_plan_sha256,
            )

        if operation == "INIT":
            status, stdout, stderr = _run_bounded(git, project, ["init", "-b", args["branch"]])
            if status == 0:
                _write_initial_exclude(project)
                post = _snapshot(git, project, [])
            else:
                post = {"git_exists": (project / ".git").exists()}
        else:
            status, stdout, stderr = _run_bounded(git, project, arguments)
            if status != 0 and operation == "REVERT":
                git_dir = project / ".git"
                recovery_markers = ("REVERT_HEAD", "sequencer", "MERGE_HEAD", "CHERRY_PICK_HEAD")
                if any((git_dir / marker).exists() for marker in recovery_markers):
                    abort_status, _, abort_stderr = _run_bounded(git, project, ["revert", "--abort"])
                    remaining = [marker for marker in recovery_markers if (git_dir / marker).exists()]
                    if abort_status != 0 or remaining:
                        _fail(
                            "GIT_BROKER_RECOVERY_REQUIRED",
                            "Managed Git revert could not be safely aborted",
                            exit_code=status,
                            abort_exit_code=abort_status,
                            abort_stderr_sha256=hashlib.sha256(abort_stderr).hexdigest(),
                            remaining_markers=remaining,
                        )
            post = _snapshot(git, project, affected_paths)

        if status != 0:
            restored = content_hash(post) == reservation["precondition_sha256"]
            if not restored:
                _fail(
                    "GIT_BROKER_RECOVERY_REQUIRED",
                    "Managed Git failed after changing repository state",
                    exit_code=status,
                    stderr_sha256=hashlib.sha256(stderr).hexdigest(),
                )
            failure = {
                "code": "GIT_BROKER_COMMAND_FAILED",
                "details": {
                    "exit_code": status,
                    "stderr_sha256": hashlib.sha256(stderr).hexdigest(),
                },
            }
            _persist_receipt(
                connection,
                actor,
                command_id=command_id,
                request_hash=request_hash,
                outcome="FAILED",
                error=failure,
            )
        else:
            if operation != "INIT" and live_pre["controls"] != post["controls"]:
                _fail("GIT_BROKER_RECOVERY_REQUIRED", "Repository controls changed during managed Git mutation")
            result = _result(
                operation,
                request_hash,
                git_sha256,
                pre,
                post,
                affected_paths,
                stdout,
                stderr,
                review_sha256=review_sha256,
            )
            _persist_receipt(
                connection,
                actor,
                command_id=command_id,
                request_hash=request_hash,
                outcome="COMPLETED",
                result=result,
            )
        connection.execute("DELETE FROM project_settings WHERE key = ?", (_ACTIVE_SETTING,))

    if failure is not None:
        _fail(failure["code"], "Managed Git failed without changing repository state", **failure["details"])
    assert result is not None
    return result
