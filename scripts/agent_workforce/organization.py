from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .db import json_dumps


TEMPLATE_ID_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
ROLE_ALIAS_PATTERN = TEMPLATE_ID_PATTERN
AGENTS_SECTION_PATTERN = re.compile(
    r"(?ms)^<!-- agent-workforce:enterprise-policy:start "
    r"template=(?P<template>[a-z0-9-]+) version=(?P<version>[1-9][0-9]*) "
    r"hash=(?P<hash>[0-9a-f]{64}) -->\n"
    r"(?P<body>.*?)\n"
    r"<!-- agent-workforce:enterprise-policy:end -->$"
)

REQUIRED_TEMPLATE_KEYS = {
    "template_id",
    "version",
    "display_name",
    "description",
    "project_profile",
    "batches",
    "roles",
    "default_ownership",
    "quality_gates",
    "message_protocol",
    "shared_engineering_policy",
    "approvals",
}
REQUIRED_ROLE_KEYS = {
    "alias",
    "display_name",
    "batch",
    "mission",
    "responsibilities",
    "decision_rights",
    "boundaries",
    "write_scopes",
    "collaboration",
    "quality_gates",
    "handoff_requirements",
}
REQUIRED_GATE_IDS = {"qa", "security", "platform", "reliability", "compliance", "docs"}
V3_RUNTIME_POLICY_KEYS = {
    "controller",
    "luna",
    "dispatch_only_alias",
    "execution_skill",
    "orchestration_skill",
    "luna_enabled_aliases",
}
V3_LUNA_ENABLED_ALIASES = (
    "frontend-engineer",
    "backend-engineer",
    "data-engineer",
    "platform-engineer",
    "qa-automation-engineer",
    "site-reliability-engineer",
)
V3_DISPATCH_ONLY_ALIAS = "engineering-orchestrator"
V3_CONTROLLER_PROFILE = {"model": "gpt-5.6-sol", "effort": "ultra"}
V3_LUNA_PROFILE = {"model": "gpt-5.6-luna", "effort": "max"}
V3_EXECUTION_SKILL = "agent-workforce:execute-sol-luna-work"
V3_ORCHESTRATION_SKILL = "agent-workforce:orchestrate-workforce-skills"


class OrganizationTemplateError(RuntimeError):
    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key}")
        value[key] = item
    return value


@dataclass(frozen=True)
class LoadedTemplate:
    template_id: str
    version: int
    template_hash: str
    snapshot: dict[str, Any]
    path: Path


def _nonempty_string(value: Any, label: str, *, max_chars: int = 20_000) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_chars:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", f"{label} must be a non-empty string"
        )
    return value


def _string_list(value: Any, label: str, *, allow_empty: bool = False) -> list[str]:
    if (
        not isinstance(value, list)
        or (not value and not allow_empty)
        or any(not isinstance(item, str) or not item.strip() for item in value)
    ):
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID",
            f"{label} must be a list of non-empty strings",
        )
    return value


def validate_runtime_policy(
    project_profile: Any, *, role_aliases: set[str], expected_version: int
) -> dict[str, Any] | None:
    """Validate the opt-in v3 runtime policy without changing legacy semantics."""

    if expected_version != 3:
        return None
    required_profile_keys = {
        "deployment",
        "operator_model",
        "product",
        "repository",
        "security_baseline",
        "technology_selection",
        "tenancy",
        "workspace_model",
        "runtime_policy",
    }
    if not isinstance(project_profile, dict) or set(project_profile) != required_profile_keys:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID",
            "v3 project_profile must contain the exact enterprise runtime policy shape",
        )
    policy = project_profile["runtime_policy"]
    if not isinstance(policy, dict) or set(policy) != V3_RUNTIME_POLICY_KEYS:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID",
            "v3 runtime_policy has an invalid shape",
        )
    for name, expected in (("controller", V3_CONTROLLER_PROFILE), ("luna", V3_LUNA_PROFILE)):
        value = policy[name]
        if not isinstance(value, dict) or set(value) != {"model", "effort"} or value != expected:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID",
                f"v3 runtime_policy.{name} must use the exact model and effort",
            )
    if policy["dispatch_only_alias"] != V3_DISPATCH_ONLY_ALIAS:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID",
            "v3 runtime_policy.dispatch_only_alias is invalid",
        )
    if policy["execution_skill"] != V3_EXECUTION_SKILL:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID",
            "v3 runtime_policy.execution_skill is invalid",
        )
    if policy["orchestration_skill"] != V3_ORCHESTRATION_SKILL:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID",
            "v3 runtime_policy.orchestration_skill is invalid",
        )
    enabled = policy["luna_enabled_aliases"]
    if (
        not isinstance(enabled, list)
        or enabled != list(V3_LUNA_ENABLED_ALIASES)
        or len(enabled) != len(set(enabled))
        or not set(enabled).issubset(role_aliases)
        or policy["dispatch_only_alias"] not in role_aliases
    ):
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID",
            "v3 runtime_policy.luna_enabled_aliases is invalid",
            details={"expected": list(V3_LUNA_ENABLED_ALIASES), "actual": enabled},
        )
    return policy


def runtime_profile_for_alias(snapshot: dict[str, Any], alias: str) -> dict[str, Any] | None:
    """Return the validated v3 controller profile for one role, or None for v1/v2."""

    if snapshot.get("version") != 3:
        return None
    policy = snapshot["project_profile"]["runtime_policy"]
    if alias in policy["luna_enabled_aliases"]:
        execution_mode = "SOL_LUNA"
        execution_skill_state = "AVAILABLE"
        skills = ["manage-agent-workforce", "execute-sol-luna-work"]
    elif alias == policy["dispatch_only_alias"]:
        execution_mode = "DISPATCH_ONLY"
        execution_skill_state = "NOT_APPLICABLE"
        skills = ["manage-agent-workforce", "orchestrate-workforce-skills"]
    else:
        execution_mode = "SOL_DIRECT"
        execution_skill_state = "NOT_APPLICABLE"
        skills = ["manage-agent-workforce"]
    return {
        "model": policy["controller"]["model"],
        "effort": policy["controller"]["effort"],
        "execution_mode": execution_mode,
        "execution_skill_state": execution_skill_state,
        "skills": skills,
    }


def _ownership_base(raw_path: str) -> tuple[str, bool]:
    if (
        not isinstance(raw_path, str)
        or not raw_path
        or "\\" in raw_path
        or ":" in raw_path
        or raw_path.startswith("/")
    ):
        raise OrganizationTemplateError(
            "ORGANIZATION_OWNERSHIP_INVALID", "Ownership paths must be project-relative POSIX paths"
        )
    is_tree = raw_path.endswith("/**")
    base = raw_path[:-3] if is_tree else raw_path
    path = PurePosixPath(base)
    if any(part in {"", ".", "..", "*", "**"} for part in path.parts):
        raise OrganizationTemplateError(
            "ORGANIZATION_OWNERSHIP_INVALID", f"Ownership path is not canonical: {raw_path}"
        )
    if path.parts and path.parts[0] == ".agent-workforce":
        raise OrganizationTemplateError(
            "ORGANIZATION_OWNERSHIP_INVALID", ".agent-workforce is system-managed"
        )
    return path.as_posix(), is_tree


def validate_ownership_entries(
    entries: Any, *, role_aliases: set[str], require_every_role: bool
) -> list[dict[str, Any]]:
    if not isinstance(entries, list) or not entries:
        raise OrganizationTemplateError(
            "ORGANIZATION_OWNERSHIP_INVALID", "Ownership must be a non-empty array"
        )
    normalized: list[dict[str, Any]] = []
    owners: set[str] = set()
    claimed: list[tuple[str, bool, str]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != {"owner_role", "paths"}:
            raise OrganizationTemplateError(
                "ORGANIZATION_OWNERSHIP_INVALID", f"Ownership entry {index} has an invalid shape"
            )
        owner = entry["owner_role"]
        if owner not in role_aliases or owner in owners:
            raise OrganizationTemplateError(
                "ORGANIZATION_OWNERSHIP_INVALID", f"Ownership role is unknown or duplicated: {owner}"
            )
        owners.add(owner)
        paths = _string_list(entry["paths"], f"default_ownership[{index}].paths")
        normalized_paths: list[str] = []
        for raw_path in paths:
            base, is_tree = _ownership_base(raw_path)
            for prior_base, prior_tree, prior_owner in claimed:
                overlaps = base == prior_base or (
                    prior_tree and base.startswith(prior_base + "/")
                ) or (is_tree and prior_base.startswith(base + "/"))
                if overlaps:
                    raise OrganizationTemplateError(
                        "ORGANIZATION_OWNERSHIP_CONFLICT",
                        f"Ownership path overlaps between {prior_owner} and {owner}",
                        details={"path": raw_path, "other_path": prior_base},
                    )
            claimed.append((base, is_tree, owner))
            normalized_paths.append(raw_path)
        normalized.append({"owner_role": owner, "paths": normalized_paths})
    if require_every_role and owners != role_aliases:
        raise OrganizationTemplateError(
            "ORGANIZATION_OWNERSHIP_INVALID",
            "Default ownership must contain exactly one entry for every role",
            details={"missing": sorted(role_aliases - owners), "extra": sorted(owners - role_aliases)},
        )
    return normalized


def validate_template(snapshot: Any, *, expected_id: str, expected_version: int) -> dict[str, Any]:
    if not isinstance(snapshot, dict) or set(snapshot) != REQUIRED_TEMPLATE_KEYS:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", "Organization template has an invalid top-level shape"
        )
    if snapshot["template_id"] != expected_id or snapshot["version"] != expected_version:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", "Organization template identity does not match its path"
        )
    if TEMPLATE_ID_PATTERN.fullmatch(expected_id) is None or type(expected_version) is not int or expected_version < 1:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", "Organization template identity is invalid"
        )
    _nonempty_string(snapshot["display_name"], "display_name", max_chars=256)
    _nonempty_string(snapshot["description"], "description")
    if not isinstance(snapshot["project_profile"], dict) or not snapshot["project_profile"]:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", "project_profile must be a non-empty object"
        )

    roles = snapshot["roles"]
    minimum_roles = 14
    if (
        not isinstance(roles, list)
        or len(roles) < minimum_roles
        or (expected_version == 1 and len(roles) != minimum_roles)
    ):
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID",
            "enterprise-web-saas-14 v1 must contain exactly 14 roles; later versions may only add roles",
        )
    aliases: list[str] = []
    for index, role in enumerate(roles):
        if not isinstance(role, dict) or set(role) != REQUIRED_ROLE_KEYS:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", f"roles[{index}] has an invalid shape"
            )
        alias = role["alias"]
        if not isinstance(alias, str) or ROLE_ALIAS_PATTERN.fullmatch(alias) is None:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", f"roles[{index}].alias is invalid"
            )
        aliases.append(alias)
        _nonempty_string(role["display_name"], f"roles[{index}].display_name", max_chars=256)
        _nonempty_string(role["mission"], f"roles[{index}].mission")
        if type(role["batch"]) is not int or role["batch"] not in {1, 2, 3}:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", f"roles[{index}].batch is invalid"
            )
        for field in (
            "responsibilities",
            "decision_rights",
            "boundaries",
            "write_scopes",
            "collaboration",
            "handoff_requirements",
        ):
            _string_list(role[field], f"roles[{index}].{field}")
        gates = _string_list(role["quality_gates"], f"roles[{index}].quality_gates", allow_empty=True)
        if any(gate not in REQUIRED_GATE_IDS for gate in gates):
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", f"roles[{index}] references an unknown quality gate"
            )
    if len(set(aliases)) != len(aliases):
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", "Role aliases must be unique"
        )
    validate_runtime_policy(
        snapshot["project_profile"], role_aliases=set(aliases), expected_version=expected_version
    )

    batches = snapshot["batches"]
    if not isinstance(batches, list) or len(batches) != 3:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", "Organization template must contain three batches"
        )
    flattened: list[str] = []
    for expected_batch, batch in enumerate(batches, start=1):
        if not isinstance(batch, dict) or set(batch) != {"batch", "name", "aliases"}:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", "Batch has an invalid shape"
            )
        if batch["batch"] != expected_batch:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", "Batches must be ordered 1, 2, 3"
            )
        _nonempty_string(batch["name"], f"batches[{expected_batch}].name", max_chars=128)
        batch_aliases = _string_list(batch["aliases"], f"batches[{expected_batch}].aliases")
        for alias in batch_aliases:
            role = roles[aliases.index(alias)] if alias in aliases else None
            if role is None or role["batch"] != expected_batch:
                raise OrganizationTemplateError(
                    "ORGANIZATION_TEMPLATE_INVALID", f"Batch contains an unknown or misplaced role: {alias}"
                )
        flattened.extend(batch_aliases)
    if expected_version == 1:
        if flattened != aliases or len(set(flattened)) != len(aliases):
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", "Batch aliases must match role order exactly"
            )
    elif (
        len(flattened) != len(aliases)
        or len(set(flattened)) != len(flattened)
        or set(flattened) != set(aliases)
    ):
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID",
            "Batch aliases must cover every role exactly once",
        )

    gates = snapshot["quality_gates"]
    if not isinstance(gates, dict) or set(gates) != REQUIRED_GATE_IDS:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", "quality_gates must define the six required gates"
        )
    for gate_id, gate in gates.items():
        if not isinstance(gate, dict) or set(gate) != {"owner_role", "required_for", "evidence"}:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", f"quality_gates.{gate_id} has an invalid shape"
            )
        if gate["owner_role"] not in aliases:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", f"quality_gates.{gate_id} owner is unknown"
            )
        _string_list(gate["required_for"], f"quality_gates.{gate_id}.required_for")
        _string_list(gate["evidence"], f"quality_gates.{gate_id}.evidence")

    validate_ownership_entries(
        snapshot["default_ownership"], role_aliases=set(aliases), require_every_role=True
    )
    policy = snapshot["shared_engineering_policy"]
    if not isinstance(policy, dict) or set(policy) != {"section_title", "max_parallel_writers", "rules"}:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", "shared_engineering_policy has an invalid shape"
        )
    _nonempty_string(policy["section_title"], "shared_engineering_policy.section_title")
    if policy["max_parallel_writers"] != 3:
        raise OrganizationTemplateError(
            "ORGANIZATION_TEMPLATE_INVALID", "max_parallel_writers must be 3"
        )
    _string_list(policy["rules"], "shared_engineering_policy.rules")
    for field in ("message_protocol", "approvals"):
        if not isinstance(snapshot[field], dict) or not snapshot[field]:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", f"{field} must be a non-empty object"
            )
    return snapshot


class TemplateRepository:
    def __init__(self, root: str | Path):
        self.root = Path(root).resolve()

    @classmethod
    def default(cls) -> "TemplateRepository":
        return cls(Path(__file__).resolve().parents[2] / "templates")

    def _template_path(self, template_id: str, version: int) -> Path:
        if TEMPLATE_ID_PATTERN.fullmatch(template_id) is None or type(version) is not int or version < 1:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_NOT_FOUND", "Organization template identity is invalid"
            )
        return self.root / template_id / f"v{version}.json"

    def load(self, template_id: str, version: int) -> LoadedTemplate:
        path = self._template_path(template_id, version)
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8")
            snapshot = json.loads(
                text,
                parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
                object_pairs_hook=_unique_json_object,
            )
        except FileNotFoundError as exc:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_NOT_FOUND",
                f"Unknown organization template: {template_id} v{version}",
            ) from exc
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", "Organization template is unreadable or invalid JSON"
            ) from exc
        validate_template(snapshot, expected_id=template_id, expected_version=version)
        canonical = json_dumps(snapshot)
        if len(canonical.encode("utf-8")) > 1_048_576:
            raise OrganizationTemplateError(
                "ORGANIZATION_TEMPLATE_INVALID", "Organization template exceeds 1 MiB"
            )
        return LoadedTemplate(
            template_id=template_id,
            version=version,
            template_hash=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
            snapshot=snapshot,
            path=path,
        )

    def list_templates(self) -> list[dict[str, Any]]:
        grouped: dict[str, list[int]] = {}
        if not self.root.is_dir():
            return []
        for path in self.root.glob("*/v*.json"):
            match = re.fullmatch(r"v([1-9][0-9]*)\.json", path.name)
            if match is None or TEMPLATE_ID_PATTERN.fullmatch(path.parent.name) is None:
                continue
            version = int(match.group(1))
            self.load(path.parent.name, version)
            grouped.setdefault(path.parent.name, []).append(version)
        return [
            {
                "template_id": template_id,
                "versions": sorted(set(versions)),
                "latest_version": max(versions),
            }
            for template_id, versions in sorted(grouped.items())
        ]

    def show(self, template_id: str, version: int) -> dict[str, Any]:
        loaded = self.load(template_id, version)
        return {
            "template_id": loaded.template_id,
            "version": loaded.version,
            "template_hash": loaded.template_hash,
            "snapshot": loaded.snapshot,
        }


def render_shared_policy_section(template: LoadedTemplate) -> tuple[str, str]:
    policy = template.snapshot["shared_engineering_policy"]
    body_lines = [f"## {policy['section_title']}", ""]
    body_lines.extend(f"{index}. {rule}" for index, rule in enumerate(policy["rules"], start=1))
    body = "\n".join(body_lines)
    body_hash = hashlib.sha256(body.encode("utf-8")).hexdigest()
    section = (
        "<!-- agent-workforce:enterprise-policy:start "
        f"template={template.template_id} version={template.version} hash={body_hash} -->\n"
        f"{body}\n"
        "<!-- agent-workforce:enterprise-policy:end -->"
    )
    return section, body_hash


def merge_shared_policy(
    existing: str,
    template: LoadedTemplate,
    *,
    expected_previous_hash: str | None,
    expected_previous_template_id: str | None = None,
    expected_previous_template_version: int | None = None,
) -> tuple[str, str]:
    matches = list(AGENTS_SECTION_PATTERN.finditer(existing.rstrip("\n")))
    if len(matches) > 1:
        raise OrganizationTemplateError(
            "AGENTS_POLICY_MODIFIED", "AGENTS.md contains more than one managed policy section"
        )
    replacement, replacement_hash = render_shared_policy_section(template)
    if not matches:
        if expected_previous_hash is not None:
            raise OrganizationTemplateError(
                "AGENTS_POLICY_MODIFIED", "The managed AGENTS.md policy section is missing"
            )
        prefix = existing.rstrip("\n")
        return ((prefix + "\n\n") if prefix else "") + replacement + "\n", replacement_hash
    match = matches[0]
    observed_hash = hashlib.sha256(match.group("body").encode("utf-8")).hexdigest()
    declared_hash = match.group("hash")
    if (
        expected_previous_template_id is not None
        and match.group("template") != expected_previous_template_id
    ) or (
        expected_previous_template_version is not None
        and int(match.group("version")) != expected_previous_template_version
    ):
        raise OrganizationTemplateError(
            "AGENTS_POLICY_MODIFIED",
            "The managed AGENTS.md policy provenance was edited manually",
        )
    if observed_hash != declared_hash or (
        expected_previous_hash is not None and observed_hash != expected_previous_hash
    ):
        raise OrganizationTemplateError(
            "AGENTS_POLICY_MODIFIED", "The managed AGENTS.md policy section was edited manually"
        )
    before = existing.rstrip("\n")[: match.start()]
    after = existing.rstrip("\n")[match.end() :]
    return before + replacement + after + "\n", replacement_hash


__all__ = [
    "LoadedTemplate",
    "OrganizationTemplateError",
    "TemplateRepository",
    "merge_shared_policy",
    "render_shared_policy_section",
    "runtime_profile_for_alias",
    "validate_ownership_entries",
    "validate_runtime_policy",
]
