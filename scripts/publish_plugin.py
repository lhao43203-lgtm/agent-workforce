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
        f"agent-workforce-publish-cache-{os.getpid()}-{os.urandom(16).hex()}",
    )
    os.mkdir(cache_prefix, 0o700)
    sys.pycache_prefix = cache_prefix


_bootstrap_isolated_entry()

import argparse
import hashlib
import importlib.util
import json
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

MANIFEST_NAME = ".publish-manifest.json"
OPERATION_MARKER_NAME = ".publish-operation.json"
PLUGIN_NAME = "agent-workforce"
JOURNAL_NAME = ".agent-workforce.publish-journal.json"
PORTABLE_MANIFEST_NAME = "PORTABLE-MANIFEST.sha256"
JOURNAL_PHASES = {"PREPARED", "OLD_BACKED_UP", "NEW_INSTALLED"}
OPERATION_ID = re.compile(r"^[0-9a-f]{32}$")
IGNORED_PARTS = {".agent-workforce", ".git", "__pycache__", ".pytest_cache"}
SOURCE_IGNORED_NAMES = {".coverage"}
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
DERIVED_PYTHON_CACHE = re.compile(
    r"^(?P<stem>[^/\\:\x00-\x1f\x7f]+)\.cpython-\d+(?:\.opt-\d+)?\.pyc$"
)
V030_CORE_RUNTIME_PATHS = {
    "agent_workforce/__init__.py",
    "hooks/hooks.json",
    "scripts/agent_workforce/__init__.py",
    "scripts/agent_workforce/appserver.py",
    "scripts/agent_workforce/archive.py",
    "scripts/agent_workforce/cli.py",
    "scripts/agent_workforce/coordinator.py",
    "scripts/agent_workforce/db.py",
    "scripts/agent_workforce/graphify_adapter.py",
    "scripts/agent_workforce/graphify_worker.py",
    "scripts/agent_workforce/hooks.py",
    "scripts/agent_workforce/organization.py",
    "scripts/agent_workforce/platform_doctor.py",
    "scripts/agent_workforce/service.py",
    "scripts/graphify_adapter.py",
    "scripts/hook_dispatch.py",
    "scripts/workforce.py",
    "scripts/workforce_worker.py",
}
V030_INTEGRITY_PATHS = {
    ".codex-plugin/plugin.json",
    ".gitattributes",
    "LICENSE",
    "README.md",
    "README.zh-CN.md",
    "START_HERE_NEW_DEVICE.txt",
    "portable/NEW_PROJECT_AGENTS.md",
    "portable/marketplace-template.json",
    "resources/graphify/LICENSE",
    "resources/graphify/LICENSE-MIT",
    "resources/graphify/NOTICE",
    "resources/graphify/graphify-lock.json",
    "resources/graphify/provenance.json",
    "resources/graphify/requirements.in",
    "scripts/build_portable.py",
    "scripts/install_personal_marketplace.py",
    "scripts/publish_plugin.py",
    "skills/manage-agent-workforce/SKILL.md",
    "skills/manage-agent-workforce/agents/openai.yaml",
    "skills/manage-agent-workforce/references/architecture.md",
    "skills/manage-agent-workforce/references/cli-protocol.md",
    "skills/manage-agent-workforce/references/lifecycle-protocol.md",
    "skills/manage-agent-workforce/references/organization-protocol.md",
    "skills/orchestrate-workforce-skills/SKILL.md",
    "skills/orchestrate-workforce-skills/agents/openai.yaml",
    "skills/orchestrate-workforce-skills/references/graphify-policy.md",
    "skills/orchestrate-workforce-skills/references/orchestration-contract.md",
    "skills/orchestrate-workforce-skills/references/skill-discovery-policy.md",
    "skills/orchestrate-workforce-skills/references/vendor/vercel-find-skills/LICENSE.txt",
    "skills/orchestrate-workforce-skills/references/vendor/vercel-find-skills/find-skills.txt",
    "skills/orchestrate-workforce-skills/references/vendor/vercel-find-skills/provenance.json",
    "templates/enterprise-web-saas-14/v1.json",
    "templates/enterprise-web-saas-14/v2.json",
} | V030_CORE_RUNTIME_PATHS
V030_REQUIRED_PATHS = V030_INTEGRITY_PATHS | {".codex-plugin/release-integrity.json"}
V040_PLUGIN_VERSION = "0.5.16"
V040_INTEGRITY_PATHS = V030_INTEGRITY_PATHS | {
    "NEW_DEVICE_TOOLS.md",
    "scripts/agent_workforce/git_broker.py",
    "skills/execute-sol-luna-work/SKILL.md",
    "skills/execute-sol-luna-work/agents/openai.yaml",
    "skills/orchestrate-workforce-skills/references/vendor/grill-me/grill-me-reference.md",
    "skills/orchestrate-workforce-skills/references/vendor/grill-me/grill-me-openai-reference.txt",
    "skills/orchestrate-workforce-skills/references/vendor/grill-me/grilling-reference.md",
    "skills/orchestrate-workforce-skills/references/vendor/grill-me/grilling-openai-reference.txt",
    "skills/orchestrate-workforce-skills/references/vendor/grill-me/LICENSE.txt",
    "skills/orchestrate-workforce-skills/references/vendor/grill-me/provenance.json",
    "templates/enterprise-web-saas-14/v3.json",
}
V040_REQUIRED_PATHS = V040_INTEGRITY_PATHS | {".codex-plugin/release-integrity.json"}
GRAPHIFY_RESOURCE_PATHS = {
    relative
    for relative in V030_INTEGRITY_PATHS
    if relative.startswith("resources/graphify/")
}
V030_EXACT_NAMESPACE_ROOTS = {
    ".codex-plugin",
    "agent_workforce",
    "hooks",
    "portable",
    "resources",
    "scripts",
    "skills",
    "templates",
}
V030_SOURCE_ONLY_ROOTS = {"tasks", "tests"}
V030_ROOT_FILES = {
    ".gitattributes",
    ".gitignore",
    "LICENSE",
    "README.md",
    "README.zh-CN.md",
    "START_HERE_NEW_DEVICE.txt",
}
V040_EXACT_NAMESPACE_ROOTS = V030_EXACT_NAMESPACE_ROOTS
V040_SOURCE_ONLY_ROOTS = V030_SOURCE_ONLY_ROOTS
V040_ROOT_FILES = V030_ROOT_FILES | {"NEW_DEVICE_TOOLS.md"}
FIND_SKILLS_SHA256 = "c00eeea0e13e74fe4a9d84ba0a8542205a1b736d65f13134fe1a6647eb14976f"
FIND_SKILLS_LICENSE_SHA256 = "661142e53c313d2bb5e1b055f5c0a39001450ff1b5e27b89dc4bc7de9a6352ca"
GRAPHIFY_WHEEL_SHA256 = "97f5aa68a2779fe0bf14ce0419c3bfa42afeca2f4dc0c3db93b922c191f6967f"
GRAPHIFY_SKILL_SHA256 = "973adef5ea6b52ba5b2fa05947a1c06abbc96c2b75dada3b14917c864dbee4d9"
GRAPHIFY_COMMIT = "9f25a3aaa1050913c2d8a1b9f0b0f0ed18296abd"
GRAPHIFY_LOCK_SHA256 = "2df8a5eb0c99ab96b731253932ab47dcc0f8efc23931a41d21eacedd3b4ea931"
GRAPHIFY_LICENSE_SHA256 = {
    "LICENSE": "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
    "LICENSE-MIT": "36ecff6bbb97aca1be64e95f42538cf796adde5864edac583e620643c096931a",
    "NOTICE": "3448ea175bba09f6fed8a743000139fb4c7112de83f164355b5540b158576621",
}
ROOT_LICENSE_SHA256 = "953eb9ec8b54729e89deb790368d2dbb221419163c3d89a86c8e2c47b8be6027"
V1_TEMPLATE_SHA256 = "77e2e51de495074d3bb556b4c0e3e39f5eab5015cf44288fdac7bd2abdf9d5e4"
V2_TEMPLATE_SHA256 = "02a0b2202275141d74145b9424f7f44c788a849e83f53088bce7390e7adf006f"
V3_TEMPLATE_SHA256 = "e88ab691d71aadb7efe22b447b33f3e182da120b96c912dc6783bae3d2f063a2"
V1_TEMPLATE_FILE_SHA256 = "9072461acb425099695773497bfd55bc2880f0619961c4638d159e634a14de71"
V2_TEMPLATE_FILE_SHA256 = "a17ec946ca0eacce35924858b246894ecaacf19505c91bc1ae54f142ec326245"
V3_TEMPLATE_FILE_SHA256 = "dd876140e4dcb337009dcc23d65af8c9959102367fb6bb1e5cfe926d33aacd76"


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


def _integrity_error(message: str, *, path: str | None = None) -> None:
    details = {"path": path} if path is not None else {}
    raise PublishError("PACKAGE_INTEGRITY_FAILED", message, details=details)


def _read_json_for_integrity(source: Path, relative: str) -> Any:
    path = source / relative
    try:
        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            value: dict[str, Any] = {}
            for key, item in pairs:
                if key in value:
                    raise ValueError(f"duplicate JSON key: {key}")
                value[key] = item
            return value

        def reject_constant(value: str) -> Any:
            raise ValueError(f"non-finite JSON number: {value}")

        return json.loads(
            path.read_bytes().decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_constant=reject_constant,
        )
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        _integrity_error(f"Required JSON is missing or invalid: {relative}", path=relative)
        raise AssertionError("unreachable") from exc


def _canonical_sha256(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _version_at_least(version: str, minimum: tuple[int, int, int]) -> bool:
    match = SEMVER.fullmatch(version)
    assert match is not None
    return tuple(int(match.group(index)) for index in (1, 2, 3)) >= minimum


def _skill_integrity_paths(
    source: Path,
    *,
    expected_inventory: set[str] | None = None,
) -> set[str]:
    root = source / "skills"
    if not root.is_dir() or _is_reparse(root):
        _integrity_error("Required Skills directory is missing", path="skills")
    inventory = expected_inventory or V030_INTEGRITY_PATHS
    expected = {relative for relative in inventory if relative.startswith("skills/")}
    actual = {
        path.relative_to(source).as_posix()
        for path in _iter_files(root, source_filter=True)
    }
    missing = sorted(expected - actual)
    if missing:
        _integrity_error("Required Skill file is missing", path=missing[0])
    unexpected = sorted(actual - expected)
    if unexpected:
        _integrity_error("Unexpected Skill file is not publishable", path=unexpected[0])
    return expected


def _validate_namespace_inventory(
    source: Path,
    *,
    expected_files: set[str],
    exact_namespace_roots: set[str],
    source_only_roots: set[str],
    root_files: set[str],
    release_label: str,
) -> None:
    actual_top_level_directories = {
        path.name
        for path in source.iterdir()
        if path.name not in IGNORED_PARTS and path.is_dir()
    }
    unexpected_top_level_directories = sorted(
        actual_top_level_directories
        - exact_namespace_roots
        - source_only_roots
    )
    if unexpected_top_level_directories:
        _integrity_error(
            f"Unexpected {release_label} top-level directory is not publishable",
            path=unexpected_top_level_directories[0],
        )
    for namespace in sorted(exact_namespace_roots):
        root = source / namespace
        if not root.is_dir() or _is_reparse(root):
            _integrity_error(
                f"Required {release_label} namespace is missing",
                path=namespace,
            )
        actual = {
            path.relative_to(source).as_posix()
            for path in _iter_files(root, source_filter=True)
        }
        expected = {
            relative
            for relative in expected_files
            if relative.startswith(f"{namespace}/")
        }
        unexpected = sorted(actual - expected)
        if unexpected:
            _integrity_error(
                f"Unexpected {release_label} namespace file is not publishable",
                path=unexpected[0],
            )
        missing = sorted(expected - actual)
        if missing:
            _integrity_error(
                f"Required {release_label} namespace file is missing",
                path=missing[0],
            )

    actual_root_files = {
        path.relative_to(source).as_posix()
        for path in _iter_files(source, source_filter=True)
        if path.parent == source
    }
    allowed_root_files = root_files | {PORTABLE_MANIFEST_NAME}
    unexpected_root_files = sorted(actual_root_files - allowed_root_files)
    if unexpected_root_files:
        _integrity_error(
            f"Unexpected {release_label} root file is not publishable",
            path=unexpected_root_files[0],
        )


def _validate_v030_namespace_inventory(source: Path) -> None:
    _validate_namespace_inventory(
        source,
        expected_files=V030_REQUIRED_PATHS,
        exact_namespace_roots=V030_EXACT_NAMESPACE_ROOTS,
        source_only_roots=V030_SOURCE_ONLY_ROOTS,
        root_files=V030_ROOT_FILES,
        release_label="v0.3",
    )


def _validate_v040_namespace_inventory(source: Path) -> None:
    _validate_namespace_inventory(
        source,
        expected_files=V040_REQUIRED_PATHS,
        exact_namespace_roots=V040_EXACT_NAMESPACE_ROOTS,
        source_only_roots=V040_SOURCE_ONLY_ROOTS,
        root_files=V040_ROOT_FILES,
        release_label="v0.5",
    )


def _validate_plugin_surfaces(source: Path, *, version: str = "0.3.0") -> None:
    inventory = V040_INTEGRITY_PATHS if version == V040_PLUGIN_VERSION else V030_INTEGRITY_PATHS
    _skill_integrity_paths(source, expected_inventory=inventory)
    plugin_path = ".codex-plugin/plugin.json"
    plugin = _read_json_for_integrity(source, plugin_path)
    if (
        not isinstance(plugin, dict)
        or plugin.get("skills") != "./skills/"
        or any(field in plugin for field in ("mcpServers", "apps", "hooks"))
    ):
        _integrity_error(
            f"Plugin capability declarations do not match the approved {version} surfaces",
            path=plugin_path,
        )

    hooks_root = source / "hooks"
    if not hooks_root.is_dir() or _is_reparse(hooks_root):
        _integrity_error("Required Hooks directory is missing", path="hooks")
    expected_hooks = {"hooks/hooks.json"}
    actual_hooks = {
        path.relative_to(source).as_posix()
        for path in _iter_files(hooks_root, source_filter=True)
    }
    unexpected_hooks = sorted(actual_hooks - expected_hooks)
    if unexpected_hooks:
        _integrity_error("Unexpected Hook file is not publishable", path=unexpected_hooks[0])
    missing_hooks = sorted(expected_hooks - actual_hooks)
    if missing_hooks:
        _integrity_error("Required Hook file is missing", path=missing_hooks[0])

    for relative in (".mcp.json", ".app.json"):
        path = source / relative
        if path.exists() or path.is_symlink():
            _integrity_error(
                "Unapproved plugin execution surface is not publishable",
                path=relative,
            )


def _validate_release_integrity(source: Path, version: str) -> None:
    relative = ".codex-plugin/release-integrity.json"
    document = _read_json_for_integrity(source, relative)
    if not isinstance(document, dict):
        _integrity_error("Release integrity manifest must be an object", path=relative)
    files = document.get("files")
    if version == V040_PLUGIN_VERSION:
        inventory = V040_INTEGRITY_PATHS
    else:
        inventory = V030_INTEGRITY_PATHS
    expected_paths = inventory | _skill_integrity_paths(
        source,
        expected_inventory=inventory,
    )
    if (
        document.get("schema_version") != 1
        or document.get("plugin_name") != PLUGIN_NAME
        or document.get("plugin_version") != version
        or not isinstance(files, dict)
    ):
        _integrity_error("Release integrity manifest metadata is invalid", path=relative)
    manifest_paths = set(files)
    missing = sorted(expected_paths - manifest_paths)
    if missing:
        _integrity_error(
            "Release integrity manifest omits required files: " + ", ".join(missing),
            path=missing[0],
        )
    unexpected = sorted(manifest_paths - expected_paths)
    if unexpected:
        _integrity_error(
            "Release integrity manifest contains unexpected files: " + ", ".join(unexpected),
            path=unexpected[0],
        )
    for item in sorted(expected_paths):
        expected_hash = files.get(item)
        path = source / item
        if not isinstance(expected_hash, str) or not SHA256.fullmatch(expected_hash):
            _integrity_error("Release integrity hash is invalid", path=item)
        if not path.is_file() or _is_reparse(path) or _sha256(path) != expected_hash:
            _integrity_error("Release integrity hash mismatch", path=item)


def _validate_find_skills_provenance(source: Path) -> None:
    base = "skills/orchestrate-workforce-skills/references/vendor/vercel-find-skills"
    snapshot = f"{base}/find-skills.txt"
    license_path = f"{base}/LICENSE.txt"
    provenance_path = f"{base}/provenance.json"
    provenance = _read_json_for_integrity(source, provenance_path)
    expected = {
        "active_skill": False,
        "repository": "vercel-labs/skills",
        "repository_url": "https://github.com/vercel-labs/skills",
        "repository_commit": "a4d243c3d4f86cdf9385dd1b6a0733f6937e70b5",
        "path": "skills/find-skills/SKILL.md",
        "blob": "a41bdd074bb587afd861332cf2f473f3154de4d7b",
        "last_change_commit": "773fb2c7bbf16781670a3520affc4abd0c6151ae",
        "content_sha256": FIND_SKILLS_SHA256,
        "license": "MIT",
        "license_path": "LICENSE",
        "license_sha256": FIND_SKILLS_LICENSE_SHA256,
        "retrieved_from": "https://raw.githubusercontent.com/vercel-labs/skills/a4d243c3d4f86cdf9385dd1b6a0733f6937e70b5/skills/find-skills/SKILL.md",
    }
    if not isinstance(provenance, dict) or any(
        provenance.get(key) != value for key, value in expected.items()
    ):
        _integrity_error("find-skills provenance does not match the pinned source", path=provenance_path)
    for relative, expected_hash in (
        (snapshot, FIND_SKILLS_SHA256),
        (license_path, FIND_SKILLS_LICENSE_SHA256),
    ):
        path = source / relative
        if not path.is_file() or _is_reparse(path) or _sha256(path) != expected_hash:
            _integrity_error("Pinned find-skills artifact hash mismatch", path=relative)


def _validate_grill_provenance(source: Path) -> None:
    base = "skills/orchestrate-workforce-skills/references/vendor/grill-me"
    expected_files = {
        f"{base}/grill-me-reference.md": "6189dfceb7304a6e5558f75d87e68fa3bc7fcf7ba120e44f21f8a61fe01eba54",
        f"{base}/grill-me-openai-reference.txt": "c061e39c3e0f9d865fb1b97556d485704af2a8a58f4b8221a8917a5c2074a32b",
        f"{base}/grilling-reference.md": "fa5c1e5ee76b1c8f1ae56101f52c9e239de75d5c578adc61227b92d10b7e52ef",
        f"{base}/grilling-openai-reference.txt": "1411d7df7d99b7e621a1ff8283c8133cc2464be63d064e52d8ce169c6800ee9b",
        f"{base}/LICENSE.txt": "0e7ac423bf2c6e223b7c5b156f8cf72da49d748e56a1641402c31f22ad07dbb5",
        f"{base}/provenance.json": "",
    }
    root = source / base
    if not root.is_dir() or _is_reparse(root):
        _integrity_error("Pinned grill dependency directory is missing", path=base)
    actual = {
        path.relative_to(source).as_posix()
        for path in _iter_files(root, source_filter=True)
    }
    unexpected = sorted(actual - set(expected_files))
    if unexpected:
        _integrity_error(
            "Unexpected grill dependency file is not publishable",
            path=unexpected[0],
        )
    missing = sorted(set(expected_files) - actual)
    if missing:
        _integrity_error("Pinned grill dependency file is missing", path=missing[0])

    provenance_path = source / f"{base}/provenance.json"
    provenance = _read_json_for_integrity(source, f"{base}/provenance.json")
    expected_provenance = {
        "schema_version": 1,
        "active_skill": False,
        "repository": "mattpocock/skills",
        "repository_url": "https://github.com/mattpocock/skills",
        "repository_commit": "84fdeffd12f2ee307994d1eb6feb48173b6e0502",
        "dependency_closure": ["grill-me", "grilling"],
        "issue": "https://github.com/mattpocock/skills/issues/685",
        "license": {
            "expression": "MIT",
            "copyright": "Copyright (c) 2026 Matt Pocock",
            "path": "LICENSE",
            "sha256": "0e7ac423bf2c6e223b7c5b156f8cf72da49d748e56a1641402c31f22ad07dbb5",
        },
        "artifacts": {
            "grill-me-reference.md": {
                "source_path": "skills/productivity/grill-me/SKILL.md",
                "sha256": "6189dfceb7304a6e5558f75d87e68fa3bc7fcf7ba120e44f21f8a61fe01eba54",
            },
            "grill-me-openai-reference.txt": {
                "source_path": "skills/productivity/grill-me/agents/openai.yaml",
                "sha256": "c061e39c3e0f9d865fb1b97556d485704af2a8a58f4b8221a8917a5c2074a32b",
            },
            "grilling-reference.md": {
                "source_path": "skills/productivity/grilling/SKILL.md",
                "sha256": "fa5c1e5ee76b1c8f1ae56101f52c9e239de75d5c578adc61227b92d10b7e52ef",
            },
            "grilling-openai-reference.txt": {
                "source_path": "skills/productivity/grilling/agents/openai.yaml",
                "sha256": "1411d7df7d99b7e621a1ff8283c8133cc2464be63d064e52d8ce169c6800ee9b",
            },
        },
    }
    if provenance != expected_provenance:
        _integrity_error(
            "Pinned grill dependency provenance does not match the fixed snapshot",
            path=f"{base}/provenance.json",
        )
    for relative, expected_hash in expected_files.items():
        if relative.endswith("provenance.json"):
            expected_hash = ""
        path = source / relative
        if relative.endswith("provenance.json"):
            expected_hash = _sha256(path)
        if not path.is_file() or _is_reparse(path) or (
            relative.endswith("provenance.json") is False
            and _sha256(path) != expected_hash
        ):
            _integrity_error("Pinned grill dependency artifact hash mismatch", path=relative)


def _validate_graphify_supply_chain(source: Path) -> None:
    base = "resources/graphify"
    resource_root = source / base
    if not resource_root.is_dir() or _is_reparse(resource_root):
        _integrity_error("Required Graphify resource directory is missing", path=base)
    actual_resources = {
        path.relative_to(source).as_posix()
        for path in _iter_files(resource_root, source_filter=True)
    }
    unexpected_resources = sorted(actual_resources - GRAPHIFY_RESOURCE_PATHS)
    if unexpected_resources:
        _integrity_error(
            "Unexpected Graphify resource is not publishable",
            path=unexpected_resources[0],
        )
    missing_resources = sorted(GRAPHIFY_RESOURCE_PATHS - actual_resources)
    if missing_resources:
        _integrity_error(
            "Required Graphify resource is missing",
            path=missing_resources[0],
        )
    provenance_path = f"{base}/provenance.json"
    lock_path = f"{base}/graphify-lock.json"
    if _sha256(source / lock_path) != GRAPHIFY_LOCK_SHA256:
        _integrity_error("Graphify lock does not match the pinned release", path=lock_path)
    adapter_path = "scripts/agent_workforce/graphify_adapter.py"
    try:
        adapter = (source / adapter_path).read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        _integrity_error("Graphify adapter is unreadable", path=adapter_path)
        raise AssertionError("unreachable") from exc
    if GRAPHIFY_LOCK_SHA256 not in adapter:
        _integrity_error("Graphify adapter and dependency lock disagree", path=adapter_path)
    provenance = _read_json_for_integrity(source, provenance_path)
    requirements_path = source / base / "requirements.in"
    try:
        requirements = requirements_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        _integrity_error("Graphify requirements pin is unreadable", path=f"{base}/requirements.in")
        raise AssertionError("unreachable") from exc
    if requirements != "graphifyy==0.9.35\n":
        _integrity_error("Graphify requirements pin is invalid", path=f"{base}/requirements.in")
    if not isinstance(provenance, dict):
        _integrity_error("Graphify provenance must be an object", path=provenance_path)
    wheel = provenance.get("wheel")
    skill = provenance.get("skill")
    license_data = provenance.get("license")
    if (
        provenance.get("schema_version") != 1
        or provenance.get("package") != "graphifyy"
        or provenance.get("version") != "0.9.35"
        or provenance.get("repository") != "https://github.com/Graphify-Labs/graphify"
        or provenance.get("tag") != "v0.9.35"
        or provenance.get("commit") != GRAPHIFY_COMMIT
        or provenance.get("commit_signature") != "UNSIGNED"
        or provenance.get("reviewed_scope")
        != "local code AST only; no remote backend, document/media extraction, install hook, MCP, watch, global graph, URL, or database access"
        or provenance.get("runtime_bundle_included") is not False
        or not isinstance(wheel, dict)
        or wheel.get("filename") != "graphifyy-0.9.35-py3-none-any.whl"
        or wheel.get("source") != "https://pypi.org/project/graphifyy/0.9.35/"
        or wheel.get("sha256") != GRAPHIFY_WHEEL_SHA256
        or not isinstance(skill, dict)
        or skill.get("source") != "graphifyy-0.9.35/graphify/skills/codex/SKILL.md"
        or skill.get("sha256") != GRAPHIFY_SKILL_SHA256
        or not isinstance(license_data, dict)
        or license_data.get("expression") != "Apache-2.0"
    ):
        _integrity_error("Graphify provenance does not match the pinned release", path=provenance_path)
    license_files = license_data.get("files")
    if not isinstance(license_files, dict) or set(license_files) != set(GRAPHIFY_LICENSE_SHA256):
        _integrity_error("Graphify license inventory is invalid", path=provenance_path)
    for name in sorted(license_files):
        entry = license_files[name]
        relative = f"{base}/{name}"
        expected_hash = entry.get("sha256") if isinstance(entry, dict) else None
        pinned_hash = GRAPHIFY_LICENSE_SHA256[name]
        if (
            not isinstance(expected_hash, str)
            or not SHA256.fullmatch(expected_hash)
            or expected_hash != pinned_hash
            or not (source / relative).is_file()
            or _is_reparse(source / relative)
            or _sha256(source / relative) != pinned_hash
        ):
            _integrity_error("Graphify license hash mismatch", path=relative)

    lock = _read_json_for_integrity(source, lock_path)
    if not isinstance(lock, dict):
        _integrity_error("Graphify lock must be an object", path=lock_path)
    target = lock.get("target")
    root = lock.get("root")
    dependencies = lock.get("dependencies")
    bootstrap_files = lock.get("bootstrap_files")
    if (
        lock.get("schema_version") != 1
        or target != {"os": "windows", "arch": "x86_64", "python": "3.12"}
        or not isinstance(root, dict)
        or root.get("name") != "graphifyy"
        or root.get("version") != "0.9.35"
        or root.get("filename") != "graphifyy-0.9.35-py3-none-any.whl"
        or root.get("wheel_sha256") != GRAPHIFY_WHEEL_SHA256
        or not isinstance(root.get("record_sha256"), str)
        or not SHA256.fullmatch(root["record_sha256"])
        or not isinstance(root.get("payload_manifest_sha256"), str)
        or not SHA256.fullmatch(root["payload_manifest_sha256"])
        or not isinstance(bootstrap_files, list)
        or not isinstance(dependencies, list)
        or not dependencies
    ):
        _integrity_error("Graphify lock metadata is invalid", path=lock_path)
    bootstrap_paths: set[str] = set()
    for entry in bootstrap_files:
        path = entry.get("path") if isinstance(entry, dict) else None
        digest = entry.get("sha256") if isinstance(entry, dict) else None
        if (
            not isinstance(path, str)
            or not path
            or path in bootstrap_paths
            or PurePosixPath(path).is_absolute()
            or ".." in PurePosixPath(path).parts
            or not isinstance(digest, str)
            or not SHA256.fullmatch(digest)
        ):
            _integrity_error("Graphify bootstrap file pin is invalid", path=lock_path)
        bootstrap_paths.add(path)
    names: set[str] = set()
    for dependency in dependencies:
        if not isinstance(dependency, dict):
            _integrity_error("Graphify lock dependency is invalid", path=lock_path)
        name = dependency.get("name")
        dependency_version = dependency.get("version")
        hashes = dependency.get("sha256")
        record_hash = dependency.get("record_sha256")
        payload_hash = dependency.get("payload_manifest_sha256")
        if (
            not isinstance(name, str)
            or not name
            or name in names
            or not isinstance(dependency_version, str)
            or not dependency_version
            or not isinstance(hashes, list)
            or not hashes
            or any(not isinstance(value, str) or not SHA256.fullmatch(value) for value in hashes)
            or not isinstance(record_hash, str)
            or not SHA256.fullmatch(record_hash)
            or not isinstance(payload_hash, str)
            or not SHA256.fullmatch(payload_hash)
        ):
            _integrity_error("Graphify lock dependency is invalid", path=lock_path)
        names.add(name)


def _validate_templates_with_verified_runtime(
    source: Path,
    v1: dict[str, Any],
    v2: dict[str, Any],
    v3: dict[str, Any] | None = None,
) -> None:
    runtime_root = source / "scripts" / "agent_workforce"
    package_name = f"_agent_workforce_publish_validator_{uuid.uuid4().hex}"
    loaded_names: list[str] = []
    previous_cache_prefix = sys.pycache_prefix
    try:
        with tempfile.TemporaryDirectory(
            prefix="agent-workforce-validator-cache-"
        ) as cache_prefix:
            sys.pycache_prefix = cache_prefix
            package_spec = importlib.util.spec_from_file_location(
                package_name,
                runtime_root / "__init__.py",
                submodule_search_locations=[str(runtime_root)],
            )
            if package_spec is None:
                raise ImportError("validator package specification is unavailable")
            package = importlib.util.module_from_spec(package_spec)
            sys.modules[package_name] = package
            loaded_names.append(package_name)

            modules: dict[str, Any] = {}
            for component in ("db", "organization"):
                qualified_name = f"{package_name}.{component}"
                module_spec = importlib.util.spec_from_file_location(
                    qualified_name,
                    runtime_root / f"{component}.py",
                )
                if module_spec is None or module_spec.loader is None:
                    raise ImportError(
                        f"validator component specification is unavailable: {component}"
                    )
                module = importlib.util.module_from_spec(module_spec)
                sys.modules[qualified_name] = module
                loaded_names.append(qualified_name)
                module_spec.loader.exec_module(module)
                modules[component] = module

            organization = modules["organization"]
            template_error = organization.OrganizationTemplateError
            try:
                organization.validate_template(
                    v1,
                    expected_id="enterprise-web-saas-14",
                    expected_version=1,
                )
                organization.validate_template(
                    v2,
                    expected_id="enterprise-web-saas-14",
                    expected_version=2,
                )
                if v3 is not None:
                    organization.validate_template(
                        v3,
                        expected_id="enterprise-web-saas-14",
                        expected_version=3,
                    )
            except template_error as exc:
                _integrity_error(
                    f"Enterprise template validation failed: {exc.message}",
                    path=(
                        "templates/enterprise-web-saas-14/v3.json"
                        if v3 is not None
                        else "templates/enterprise-web-saas-14/v2.json"
                    ),
                )
    except PublishError:
        raise
    except Exception as exc:
        _integrity_error(
            "Enterprise template validator could not be loaded",
            path="scripts/agent_workforce/organization.py",
        )
        raise AssertionError("unreachable") from exc
    finally:
        sys.pycache_prefix = previous_cache_prefix
        for loaded_name in reversed(loaded_names):
            sys.modules.pop(loaded_name, None)


def _validate_template_compatibility(
    source: Path,
    *,
    include_v3: bool = False,
) -> None:
    v1_path = "templates/enterprise-web-saas-14/v1.json"
    v2_path = "templates/enterprise-web-saas-14/v2.json"
    v1 = _read_json_for_integrity(source, v1_path)
    v2 = _read_json_for_integrity(source, v2_path)
    v3_path = "templates/enterprise-web-saas-14/v3.json"
    v3 = _read_json_for_integrity(source, v3_path) if include_v3 else None
    if _sha256(source / v1_path) != V1_TEMPLATE_FILE_SHA256:
        _integrity_error("The immutable v1 template bytes changed", path=v1_path)
    if _sha256(source / v2_path) != V2_TEMPLATE_FILE_SHA256:
        _integrity_error("The immutable v2 template bytes changed", path=v2_path)
    if _canonical_sha256(v1) != V1_TEMPLATE_SHA256:
        _integrity_error("The immutable v1 template hash changed", path=v1_path)
    if not isinstance(v1, dict) or not isinstance(v2, dict):
        _integrity_error("Enterprise templates must be objects", path=v2_path)
    if include_v3 and not isinstance(v3, dict):
        _integrity_error("Enterprise templates must be objects", path=v3_path)
    if include_v3 and _sha256(source / v3_path) != V3_TEMPLATE_FILE_SHA256:
        _integrity_error("The pinned v3 template bytes changed", path=v3_path)
    _validate_templates_with_verified_runtime(source, v1, v2, v3)
    if _canonical_sha256(v2) != V2_TEMPLATE_SHA256:
        _integrity_error("The immutable v2 template hash changed", path=v2_path)
    if include_v3 and _canonical_sha256(v3) != V3_TEMPLATE_SHA256:
        _integrity_error("The pinned v3 template hash changed", path=v3_path)
    roles_v1 = v1.get("roles")
    roles_v2 = v2.get("roles")
    batches = v2.get("batches")
    if (
        v1.get("template_id") != "enterprise-web-saas-14"
        or v1.get("version") != 1
        or v2.get("template_id") != "enterprise-web-saas-14"
        or v2.get("version") != 2
        or not isinstance(roles_v1, list)
        or len(roles_v1) != 14
        or not isinstance(roles_v2, list)
        or len(roles_v2) != 15
        or roles_v2[:14] != roles_v1
        or not isinstance(roles_v2[-1], dict)
        or roles_v2[-1].get("alias") != "engineering-orchestrator"
        or not isinstance(batches, list)
        or [len(batch.get("aliases", [])) for batch in batches if isinstance(batch, dict)]
        != [7, 4, 4]
    ):
        _integrity_error("The v1/v2 enterprise template compatibility contract failed", path=v2_path)
    if include_v3:
        assert isinstance(v3, dict)
        if (
            v3.get("template_id") != "enterprise-web-saas-14"
            or v3.get("version") != 3
            or v3.get("roles") != roles_v2
            or v3.get("batches") != v2.get("batches")
            or v3.get("default_ownership") != v2.get("default_ownership")
            or any(v3.get(key) != v2.get(key) for key in (
                "quality_gates",
                "message_protocol",
                "shared_engineering_policy",
                "approvals",
            ))
        ):
            _integrity_error(
                "The v1/v2/v3 enterprise template compatibility contract failed",
                path=v3_path,
            )


def _validate_portable_manifest(source: Path) -> None:
    manifest_path = source / PORTABLE_MANIFEST_NAME
    if not manifest_path.exists():
        return
    if not manifest_path.is_file() or _is_reparse(manifest_path):
        _integrity_error("Portable manifest must be a regular file", path=PORTABLE_MANIFEST_NAME)
    try:
        lines = manifest_path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        _integrity_error("Portable manifest is unreadable", path=PORTABLE_MANIFEST_NAME)
        raise AssertionError("unreachable") from exc
    expected: dict[str, str] = {}
    prefix = f"{PLUGIN_NAME}/"
    for line in lines:
        if len(line) < 67 or line[64:66] != "  ":
            _integrity_error("Portable manifest line is invalid", path=PORTABLE_MANIFEST_NAME)
        digest = line[:64]
        archive_path = line[66:]
        if not SHA256.fullmatch(digest) or not archive_path.startswith(prefix):
            _integrity_error("Portable manifest line is invalid", path=PORTABLE_MANIFEST_NAME)
        relative = PurePosixPath(archive_path[len(prefix) :])
        if (
            relative.is_absolute()
            or not relative.parts
            or ".." in relative.parts
            or relative.as_posix() == PORTABLE_MANIFEST_NAME
        ):
            _integrity_error("Portable manifest path is unsafe", path=PORTABLE_MANIFEST_NAME)
        key = relative.as_posix()
        if key in expected:
            _integrity_error("Portable manifest contains duplicate paths", path=key)
        expected[key] = digest
    actual = {
        path.relative_to(source).as_posix(): _sha256(path)
        for path in _iter_files(source, source_filter=True)
        if path != manifest_path
    }
    if set(expected) != set(actual):
        difference = sorted(set(expected) ^ set(actual))
        _integrity_error(
            "Portable manifest inventory does not match extracted files",
            path=difference[0] if difference else PORTABLE_MANIFEST_NAME,
        )
    for relative in sorted(actual):
        if expected[relative] != actual[relative]:
            _integrity_error("Portable manifest hash mismatch", path=relative)


def _validate_v030_bundle(source: Path, version: str) -> None:
    for relative in sorted(V030_REQUIRED_PATHS):
        path = source / relative
        if not path.is_file() or _is_reparse(path):
            _integrity_error("Required v0.3 bundle file is missing", path=relative)
    if _sha256(source / "LICENSE") != ROOT_LICENSE_SHA256:
        _integrity_error("The plugin MIT license does not match the pinned release", path="LICENSE")
    orchestrator_path = source / "skills" / "orchestrate-workforce-skills" / "SKILL.md"
    try:
        orchestrator_text = orchestrator_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        _integrity_error("orchestrate-workforce-skills SKILL.md is unreadable", path=orchestrator_path.relative_to(source).as_posix())
        raise AssertionError("unreachable") from exc
    if "[TODO" in orchestrator_text or "name: orchestrate-workforce-skills" not in orchestrator_text:
        _integrity_error(
            "orchestrate-workforce-skills metadata is incomplete",
            path="skills/orchestrate-workforce-skills/SKILL.md",
        )
    _validate_v030_namespace_inventory(source)
    _validate_plugin_surfaces(source)
    _validate_release_integrity(source, version)
    _validate_find_skills_provenance(source)
    _validate_graphify_supply_chain(source)
    _validate_template_compatibility(source)
    _validate_portable_manifest(source)


def _validate_skill_metadata(source: Path, relative: str, expected_name: str) -> None:
    path = source / relative
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        _integrity_error("Skill metadata is unreadable", path=relative)
        raise AssertionError("unreachable") from exc
    if "[TODO" in text or f"name: {expected_name}" not in text:
        _integrity_error("Skill metadata is incomplete", path=relative)


def _validate_v040_bundle(source: Path, version: str) -> None:
    for relative in sorted(V040_REQUIRED_PATHS):
        path = source / relative
        if not path.is_file() or _is_reparse(path):
            _integrity_error("Required v0.5 bundle file is missing", path=relative)
    if _sha256(source / "LICENSE") != ROOT_LICENSE_SHA256:
        _integrity_error("The plugin MIT license does not match the pinned release", path="LICENSE")
    _validate_skill_metadata(
        source,
        "skills/manage-agent-workforce/SKILL.md",
        "manage-agent-workforce",
    )
    _validate_skill_metadata(
        source,
        "skills/orchestrate-workforce-skills/SKILL.md",
        "orchestrate-workforce-skills",
    )
    _validate_skill_metadata(
        source,
        "skills/execute-sol-luna-work/SKILL.md",
        "execute-sol-luna-work",
    )
    _validate_v040_namespace_inventory(source)
    _validate_plugin_surfaces(source, version=version)
    _validate_release_integrity(source, version)
    _validate_find_skills_provenance(source)
    _validate_grill_provenance(source)
    _validate_graphify_supply_chain(source)
    _validate_template_compatibility(source, include_v3=True)
    _validate_portable_manifest(source)


def _is_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    attributes = getattr(path.lstat(), "st_file_attributes", 0)
    flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & flag)


def _iter_files(root: Path, *, source_filter: bool = False) -> list[Path]:
    def inventory_error(error: OSError) -> None:
        unreadable = (
            os.fsdecode(error.filename) if error.filename is not None else str(root)
        )
        raise PublishError(
            "INVENTORY_UNREADABLE",
            "A plugin directory could not be read while building its inventory",
            details={"path": unreadable},
        ) from error

    files: list[Path] = []
    for current, directory_names, file_names in os.walk(
        root,
        topdown=True,
        onerror=inventory_error,
        followlinks=False,
    ):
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
            if source_filter and name in IGNORED_PARTS:
                continue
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


def _strict_derived_python_cache_files(
    root: Path,
    expected: dict[str, Any],
    actual: dict[str, str],
) -> set[str]:
    derived: set[str] = set()
    for relative in set(actual) - set(expected):
        portable = PurePosixPath(relative)
        if (
            portable.is_absolute()
            or portable.as_posix() != relative
            or len(portable.parts) < 2
            or portable.parts[-2] != "__pycache__"
            or any(part in {"", ".", ".."} for part in portable.parts)
        ):
            continue
        match = DERIVED_PYTHON_CACHE.fullmatch(portable.name)
        if match is None:
            continue
        source_relative = PurePosixPath(
            *portable.parts[:-2], f"{match.group('stem')}.py"
        ).as_posix()
        expected_digest = expected.get(source_relative)
        if (
            not isinstance(expected_digest, str)
            or SHA256.fullmatch(expected_digest) is None
            or actual.get(source_relative) != expected_digest
        ):
            continue
        source = root.joinpath(*PurePosixPath(source_relative).parts)
        try:
            if _is_reparse(source) or _sha256(source) != expected_digest:
                continue
        except OSError:
            continue
        derived.add(relative)
    return derived


def _reproducible_python_cache_files(
    root: Path,
    expected: dict[str, Any],
    actual: dict[str, str],
) -> set[str]:
    unmanaged = set(actual) - set(expected)
    if not unmanaged:
        return set()

    optimization = "" if sys.flags.optimize == 0 else str(sys.flags.optimize)
    cache_sources: dict[str, tuple[Path, str]] = {}
    for relative, expected_digest in expected.items():
        if (
            not isinstance(relative, str)
            or not relative.endswith(".py")
            or not isinstance(expected_digest, str)
            or SHA256.fullmatch(expected_digest) is None
            or actual.get(relative) != expected_digest
            or "\\" in relative
            or ":" in relative
            or any(ord(character) < 32 or ord(character) == 127 for character in relative)
        ):
            continue
        portable = PurePosixPath(relative)
        if (
            portable.is_absolute()
            or portable.as_posix() != relative
            or any(part in {"", ".", ".."} for part in portable.parts)
        ):
            continue
        source = root.joinpath(*portable.parts)
        try:
            cache = Path(
                importlib.util.cache_from_source(
                    str(source), optimization=optimization
                )
            )
            cache_relative = cache.relative_to(root).as_posix()
        except (NotImplementedError, ValueError):
            continue
        if cache_relative in unmanaged:
            cache_sources[cache_relative] = (source, expected_digest)

    derived: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="agent-workforce-pyc-") as temporary:
        temporary_root = Path(temporary)
        for index, (relative, (source, expected_digest)) in enumerate(
            sorted(cache_sources.items())
        ):
            cache = root.joinpath(*PurePosixPath(relative).parts)
            compiled = temporary_root / f"{index}.pyc"
            try:
                if _is_reparse(source) or _is_reparse(cache):
                    continue
                if _sha256(source) != expected_digest:
                    continue
                completed = subprocess.run(
                    [
                        sys.executable,
                        "-I",
                        "-c",
                        (
                            "import py_compile,sys;"
                            "py_compile.compile(sys.argv[1],cfile=sys.argv[2],"
                            "dfile=sys.argv[1],doraise=True,optimize=int(sys.argv[3]),"
                            "invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)"
                        ),
                        str(source),
                        str(compiled),
                        str(sys.flags.optimize),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=False,
                )
                if completed.returncode != 0 or not compiled.is_file():
                    continue
                if _sha256(source) != expected_digest:
                    continue
                if (
                    _sha256(compiled) == actual[relative]
                    and _sha256(cache) == actual[relative]
                ):
                    derived.add(relative)
            except (OSError, subprocess.TimeoutExpired, ValueError):
                continue
    return derived


def _operation_marker_matches(root: Path, operation_id: str) -> bool:
    marker_path = root / OPERATION_MARKER_NAME
    try:
        if not root.is_dir() or _is_reparse(root):
            return False
        if not marker_path.is_file() or _is_reparse(marker_path):
            return False
        marker = _read_strict_json(marker_path)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError, RecursionError):
        return False
    return (
        isinstance(marker, dict)
        and set(marker) == {"schema_version", "plugin_name", "operation_id"}
        and type(marker.get("schema_version")) is int
        and marker["schema_version"] == 1
        and type(marker.get("plugin_name")) is str
        and marker["plugin_name"] == PLUGIN_NAME
        and type(marker.get("operation_id")) is str
        and type(operation_id) is str
        and marker["operation_id"] == operation_id
    )


def _read_strict_json(path: Path) -> Any:
    def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(f"duplicate JSON key: {key}")
            value[key] = item
        return value

    def reject_constant(value: str) -> Any:
        raise ValueError(f"non-finite JSON number: {value}")

    return json.loads(
        path.read_bytes().decode("utf-8"),
        object_pairs_hook=unique_object,
        parse_constant=reject_constant,
    )


def _is_read_only_regular_file(path: Path) -> bool:
    try:
        status = path.lstat()
        is_reparse = _is_reparse(path)
    except OSError:
        return False
    return (
        stat.S_ISREG(status.st_mode)
        and not is_reparse
        and not status.st_mode & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)
    )


def _publish_provenance(
    root: Path,
) -> tuple[dict[str, Any] | None, list[str]]:
    manifest_path = root / MANIFEST_NAME
    try:
        manifest = _read_strict_json(manifest_path)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError, RecursionError):
        return None, ["publish manifest is missing or invalid"]
    if not isinstance(manifest, dict):
        return None, ["publish manifest is missing or invalid"]

    problems: list[str] = []
    if (
        type(manifest.get("schema_version")) is not int
        or manifest.get("schema_version") != 1
        or manifest.get("plugin_name") != PLUGIN_NAME
        or not isinstance(manifest.get("version"), str)
        or SEMVER.fullmatch(manifest["version"]) is None
    ):
        problems.append("publish manifest provenance is invalid")

    operation_id = manifest.get("operation_id")
    if not isinstance(operation_id, str) or OPERATION_ID.fullmatch(operation_id) is None:
        problems.append("publish operation provenance is invalid")

    expected = manifest.get("files")
    inventory_valid = isinstance(expected, dict) and bool(expected)
    if inventory_valid:
        for relative, digest in expected.items():
            if (
                not isinstance(relative, str)
                or not isinstance(digest, str)
                or SHA256.fullmatch(digest) is None
                or relative in {MANIFEST_NAME, ""}
                or "\\" in relative
                or ":" in relative
                or any(ord(character) < 32 or ord(character) == 127 for character in relative)
            ):
                inventory_valid = False
                break
            portable = PurePosixPath(relative)
            if (
                portable.is_absolute()
                or portable.as_posix() != relative
                or any(part in {"", ".", ".."} for part in portable.parts)
            ):
                inventory_valid = False
                break
    if not inventory_valid:
        problems.append("publish manifest file inventory is invalid")
        return manifest, problems

    assert isinstance(expected, dict)
    marker_digest = expected.get(OPERATION_MARKER_NAME)
    plugin_relative = ".codex-plugin/plugin.json"
    plugin_digest = expected.get(plugin_relative)
    if (
        not isinstance(marker_digest, str)
        or SHA256.fullmatch(marker_digest) is None
        or not isinstance(plugin_digest, str)
        or SHA256.fullmatch(plugin_digest) is None
    ):
        problems.append("publish manifest provenance is incomplete")

    if (
        not isinstance(operation_id, str)
        or OPERATION_ID.fullmatch(operation_id) is None
        or not _operation_marker_matches(root, operation_id)
    ):
        if "publish operation provenance is invalid" not in problems:
            problems.append("publish operation provenance is invalid")
    else:
        marker_path = root / OPERATION_MARKER_NAME
        try:
            marker_hash_matches = _sha256(marker_path) == marker_digest
        except OSError:
            marker_hash_matches = False
        if not marker_hash_matches:
            problems.append("publish operation marker hash is invalid")

    plugin_path = root.joinpath(*PurePosixPath(plugin_relative).parts)
    try:
        plugin_hash_matches = (
            plugin_path.is_file()
            and not _is_reparse(plugin_path)
            and _sha256(plugin_path) == plugin_digest
        )
        plugin = _read_strict_json(plugin_path) if plugin_hash_matches else None
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError, RecursionError):
        plugin = None
    if (
        not isinstance(plugin, dict)
        or plugin.get("name") != PLUGIN_NAME
        or plugin.get("version") != manifest.get("version")
    ):
        problems.append("published plugin metadata provenance is invalid")

    if not (
        _is_read_only_regular_file(manifest_path)
        and _is_read_only_regular_file(root / OPERATION_MARKER_NAME)
    ):
        problems.append("publish provenance files are not read-only")
    return manifest, problems


def _installed_artifact_matches(root: Path, operation_id: str) -> bool:
    manifest, problems = _publish_provenance(root)
    return (
        isinstance(manifest, dict)
        and not problems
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


def _validate_source(
    source: Path,
    *,
    require_directory_name: bool = True,
) -> dict[str, Any]:
    if not source.is_dir() or _is_reparse(source):
        raise PublishError("INVALID_SOURCE", f"Plugin source is not a regular directory: {source}")
    manifest_path = source / ".codex-plugin" / "plugin.json"
    skill_path = source / "skills" / "manage-agent-workforce" / "SKILL.md"
    try:
        plugin = _read_json_for_integrity(source, ".codex-plugin/plugin.json")
    except PublishError as exc:
        raise PublishError("INVALID_PLUGIN", "plugin.json is missing or invalid") from exc
    name = plugin.get("name")
    version = plugin.get("version")
    if (
        name != PLUGIN_NAME
        or (require_directory_name and name != source.name)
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
    if version == "0.3.0":
        _validate_v030_bundle(source, version)
    elif version == V040_PLUGIN_VERSION:
        _validate_v040_bundle(source, version)
    elif _version_at_least(version, (0, 3, 0)):
        raise PublishError(
            "UNSUPPORTED_PLUGIN_VERSION",
            "Only the pinned Agent Workforce 0.3.0 and 0.5.16 bundle contracts are publishable",
            details={"version": version},
        )
    _iter_files(source, source_filter=True)
    return {"name": name, "version": version}


def _verify_mirror_no_recovery(target: str | Path) -> dict[str, Any]:
    root = Path(target).resolve()
    manifest, problems = _publish_provenance(root)
    if manifest is None:
        return {"valid": False, "problems": problems}
    expected = manifest.get("files")
    if problems or not isinstance(expected, dict):
        return {
            "valid": False,
            "plugin_name": manifest.get("plugin_name"),
            "version": manifest.get("version"),
            "operation_id": manifest.get("operation_id"),
            "file_count": len(expected) if isinstance(expected, dict) else 0,
            "derived_caches": {"reproducible": [], "requires_cleanup": []},
            "problems": problems or ["publish manifest file inventory is invalid"],
        }
    actual = _inventory(root)
    strict_derived_caches = _strict_derived_python_cache_files(root, expected, actual)
    reproducible_caches = _reproducible_python_cache_files(root, expected, actual)
    caches_requiring_cleanup = sorted(strict_derived_caches - reproducible_caches)
    unmanaged = sorted(
        set(actual) - set(expected) - strict_derived_caches - reproducible_caches
    )
    missing = sorted(set(expected) - set(actual))
    modified = sorted(path for path in set(actual) & set(expected) if actual[path] != expected[path])
    if unmanaged:
        problems.append("unmanaged files: " + ", ".join(unmanaged))
    if caches_requiring_cleanup:
        problems.append(
            "derived caches require cleanup: " + ", ".join(caches_requiring_cleanup)
        )
    if missing:
        problems.append("missing files: " + ", ".join(missing))
    if modified:
        problems.append("modified files: " + ", ".join(modified))
    return {
        "valid": not problems,
        "plugin_name": manifest.get("plugin_name"),
        "version": manifest.get("version"),
        "operation_id": manifest.get("operation_id"),
        "file_count": len(expected),
        "derived_caches": {
            "reproducible": sorted(reproducible_caches),
            "requires_cleanup": caches_requiring_cleanup,
        },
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


def _discard_strict_derived_python_caches(
    target: Path,
    expected: dict[str, Any],
) -> None:
    actual = _inventory(target)
    candidates = _strict_derived_python_cache_files(target, expected, actual)
    if not candidates:
        return

    root = target.resolve(strict=True)
    for relative in sorted(candidates):
        cache = target.joinpath(*PurePosixPath(relative).parts)
        parent = cache.parent
        try:
            resolved_parent = parent.resolve(strict=True)
            resolved_cache = cache.resolve(strict=True)
            resolved_parent.relative_to(root)
            resolved_cache.relative_to(root)
            parent_status = parent.lstat()
            cache_status = cache.lstat()
            unsafe = (
                _is_reparse(parent)
                or not stat.S_ISDIR(parent_status.st_mode)
                or _is_reparse(cache)
                or not stat.S_ISREG(cache_status.st_mode)
            )
        except (OSError, ValueError) as exc:
            raise PublishError(
                "DERIVED_CACHE_UNSAFE",
                "A derived Python cache changed before it could be discarded",
                details={"path": relative},
            ) from exc
        if unsafe:
            raise PublishError(
                "DERIVED_CACHE_UNSAFE",
                "A derived Python cache is not a regular file in the managed mirror",
                details={"path": relative},
            )
        try:
            cache.unlink()
        except OSError as exc:
            raise PublishError(
                "DERIVED_CACHE_UNSAFE",
                "A derived Python cache could not be discarded",
                details={"path": relative},
            ) from exc


def _set_files_read_only(root: Path) -> None:
    for path in _iter_files(root):
        path.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
    manifest = root / MANIFEST_NAME
    if manifest.is_file():
        manifest.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)


def _set_provenance_files_read_only(root: Path) -> None:
    for name in (OPERATION_MARKER_NAME, MANIFEST_NAME):
        path = root / name
        if not path.is_file() or _is_reparse(path):
            raise PublishError(
                "STAGE_VERIFICATION_FAILED",
                "Publish provenance file is missing or unsafe",
                details={"path": name},
            )
        path.chmod(stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)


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
        if not (target_path / MANIFEST_NAME).is_file():
            _assert_existing_mirror_clean(target_path)
        existing_manifest, provenance_problems = _publish_provenance(target_path)
        expected = (
            existing_manifest.get("files")
            if isinstance(existing_manifest, dict)
            else None
        )
        if provenance_problems or not isinstance(expected, dict):
            raise PublishError(
                "MIRROR_MODIFIED",
                "Existing mirror does not have valid publisher provenance",
                details={"valid": False, "problems": provenance_problems},
            )
        _discard_strict_derived_python_caches(target_path, expected)
        _assert_existing_mirror_clean(target_path)

    source_inventory = {
        relative: digest
        for relative, digest in _inventory(
            source_path,
            source_filter=True,
        ).items()
        if PurePosixPath(relative).parts[0] not in V030_SOURCE_ONLY_ROOTS
    }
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
        staged_plugin = _validate_source(stage, require_directory_name=False)
        if staged_plugin != plugin:
            raise PublishError(
                "PACKAGE_INTEGRITY_FAILED",
                "Staged plugin metadata changed during publication",
                details={"path": ".codex-plugin/plugin.json"},
            )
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
        _set_provenance_files_read_only(stage)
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
