#!/usr/bin/env python3
from __future__ import annotations

import argparse
import codecs
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, TextIO


PLUGIN_NAME = "agent-workforce"
MARKETPLACE_NAME = "personal"
PLUGIN_SOURCE_PATH = "./plugins/agent-workforce"
ALLOWED_INSTALLATION_POLICIES = {
    "AVAILABLE",
    "INSTALLED_BY_DEFAULT",
    "NOT_AVAILABLE",
}
ALLOWED_AUTHENTICATION_POLICIES = {"ON_INSTALL", "ON_USE"}


class MarketplaceInstallError(RuntimeError):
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


def canonical_plugin_entry() -> dict[str, Any]:
    return {
        "name": PLUGIN_NAME,
        "source": {"source": "local", "path": PLUGIN_SOURCE_PATH},
        "policy": {
            "installation": "AVAILABLE",
            "authentication": "ON_INSTALL",
        },
        "category": "Productivity",
    }


def default_marketplace_path(environ: dict[str, str] | None = None) -> Path:
    values = os.environ if environ is None else environ
    profile = values.get("USERPROFILE")
    root = Path(profile) if profile else Path.home()
    return root / ".agents" / "plugins" / "marketplace.json"


def _object_without_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise MarketplaceInstallError(
                "MARKETPLACE_DUPLICATE_JSON_KEY",
                f"marketplace.json contains a duplicate JSON key: {key}",
                details={"key": key},
            )
        result[key] = value
    return result


def _read_marketplace(path: Path) -> tuple[bytes, dict[str, Any], bool]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise MarketplaceInstallError(
            "MARKETPLACE_READ_FAILED",
            f"Cannot read the personal marketplace: {path}",
            details={"path": str(path), "error": str(exc)},
        ) from exc
    has_bom = raw.startswith(codecs.BOM_UTF8)
    try:
        text = raw.decode("utf-8-sig")
        document = json.loads(text, object_pairs_hook=_object_without_duplicate_keys)
    except MarketplaceInstallError:
        raise
    except (UnicodeError, json.JSONDecodeError, RecursionError) as exc:
        raise MarketplaceInstallError(
            "MARKETPLACE_INVALID_JSON",
            "The existing personal marketplace is not valid UTF-8 JSON",
            details={"path": str(path), "error": str(exc)},
        ) from exc
    if not isinstance(document, dict):
        raise MarketplaceInstallError(
            "MARKETPLACE_INVALID_STRUCTURE",
            "The personal marketplace root must be a JSON object",
            details={"path": str(path)},
        )
    return raw, document, has_bom


def _validate_existing_document(document: dict[str, Any]) -> list[dict[str, Any]]:
    if document.get("name") != MARKETPLACE_NAME:
        raise MarketplaceInstallError(
            "MARKETPLACE_NOT_PERSONAL",
            "Refusing to modify a marketplace whose top-level name is not personal",
            details={"actual_name": document.get("name")},
        )
    if "plugins" not in document:
        plugins = []
        document["plugins"] = plugins
    else:
        plugins = document["plugins"]
    if not isinstance(plugins, list):
        raise MarketplaceInstallError(
            "MARKETPLACE_INVALID_STRUCTURE",
            "The personal marketplace plugins field must be an array",
        )

    names: dict[str, str] = {}
    normalized_plugins: list[dict[str, Any]] = []
    for index, plugin in enumerate(plugins):
        if not isinstance(plugin, dict) or not isinstance(plugin.get("name"), str):
            raise MarketplaceInstallError(
                "MARKETPLACE_INVALID_STRUCTURE",
                "Every marketplace plugin entry must be an object with a string name",
                details={"index": index},
            )
        name = plugin["name"]
        folded = name.casefold()
        if folded in names:
            raise MarketplaceInstallError(
                "MARKETPLACE_DUPLICATE_PLUGIN",
                f"The personal marketplace contains duplicate plugin entries for {name}",
                details={"name": name, "first_name": names[folded]},
            )
        names[folded] = name
        normalized_plugins.append(plugin)
    return normalized_plugins


def _validate_workforce_entry(entry: dict[str, Any]) -> None:
    source = entry.get("source")
    if (
        entry.get("name") != PLUGIN_NAME
        or not isinstance(source, dict)
        or source.get("source") != "local"
        or source.get("path") != PLUGIN_SOURCE_PATH
    ):
        raise MarketplaceInstallError(
            "MARKETPLACE_ENTRY_CONFLICT",
            "The existing agent-workforce entry does not point to the approved local source",
            details={"required_path": PLUGIN_SOURCE_PATH},
        )
    policy = entry.get("policy")
    if (
        not isinstance(policy, dict)
        or policy.get("installation") not in ALLOWED_INSTALLATION_POLICIES
        or policy.get("authentication") not in ALLOWED_AUTHENTICATION_POLICIES
        or not isinstance(entry.get("category"), str)
        or not entry["category"].strip()
    ):
        raise MarketplaceInstallError(
            "MARKETPLACE_ENTRY_INVALID",
            "The existing agent-workforce entry is missing valid policy or category metadata",
        )


def _render_marketplace(document: dict[str, Any], *, with_bom: bool) -> bytes:
    encoded = (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    return codecs.BOM_UTF8 + encoded if with_bom else encoded


@contextmanager
def _exclusive_install_lock(path: Path) -> Iterator[None]:
    lock_path = path.with_name(f".{path.name}.agent-workforce.lock")
    try:
        lock_path.mkdir()
    except FileExistsError as exc:
        raise MarketplaceInstallError(
            "MARKETPLACE_BUSY",
            "Another agent-workforce marketplace installation may still be running",
            retryable=True,
            details={"lock_path": str(lock_path)},
        ) from exc
    except OSError as exc:
        raise MarketplaceInstallError(
            "MARKETPLACE_LOCK_FAILED",
            "Cannot acquire the personal marketplace installation lock",
            details={"lock_path": str(lock_path), "error": str(exc)},
        ) from exc
    try:
        yield
    finally:
        try:
            lock_path.rmdir()
        except OSError:
            pass


def _atomic_replace(path: Path, content: bytes) -> None:
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
    except OSError as exc:
        raise MarketplaceInstallError(
            "MARKETPLACE_WRITE_FAILED",
            "A temporary personal marketplace file could not be created",
            details={"path": str(path), "error": str(exc)},
        ) from exc
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    except OSError as exc:
        raise MarketplaceInstallError(
            "MARKETPLACE_WRITE_FAILED",
            "The personal marketplace could not be replaced atomically",
            details={"path": str(path), "error": str(exc)},
        ) from exc
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass


def install_personal_marketplace(path: str | Path | None = None) -> dict[str, Any]:
    target = Path(path) if path is not None else default_marketplace_path()
    target = target.expanduser().absolute()
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise MarketplaceInstallError(
            "MARKETPLACE_DIRECTORY_FAILED",
            "Cannot create the personal marketplace directory",
            details={"path": str(target.parent), "error": str(exc)},
        ) from exc

    with _exclusive_install_lock(target):
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise MarketplaceInstallError(
                "MARKETPLACE_UNSAFE_PATH",
                "The personal marketplace target must be a regular non-symlink file",
                details={"path": str(target)},
            )

        if target.exists():
            original, document, with_bom = _read_marketplace(target)
            plugins = _validate_existing_document(document)
            matching = [
                plugin for plugin in plugins if plugin["name"].casefold() == PLUGIN_NAME
            ]
            if matching:
                _validate_workforce_entry(matching[0])
                return _success_result(
                    "MARKETPLACE_UNCHANGED", target, plugin_count=len(plugins), changed=False
                )
            document["plugins"].append(canonical_plugin_entry())
            rendered = _render_marketplace(document, with_bom=with_bom)
            # The lock serializes this installer. Re-read immediately before
            # replacement so non-cooperating edits are also detected.
            try:
                if target.read_bytes() != original:
                    raise MarketplaceInstallError(
                        "MARKETPLACE_CHANGED",
                        "The personal marketplace changed during installation",
                        retryable=True,
                    )
            except OSError as exc:
                raise MarketplaceInstallError(
                    "MARKETPLACE_READ_FAILED",
                    "Cannot verify the personal marketplace before replacement",
                    details={"path": str(target), "error": str(exc)},
                ) from exc
            _atomic_replace(target, rendered)
            return _success_result(
                "MARKETPLACE_UPDATED",
                target,
                plugin_count=len(document["plugins"]),
                changed=True,
            )

        document = {
            "name": MARKETPLACE_NAME,
            "interface": {"displayName": "Personal"},
            "plugins": [canonical_plugin_entry()],
        }
        if target.exists() or target.is_symlink():
            raise MarketplaceInstallError(
                "MARKETPLACE_CHANGED",
                "The personal marketplace appeared during installation",
                retryable=True,
            )
        _atomic_replace(target, _render_marketplace(document, with_bom=False))
        return _success_result("MARKETPLACE_CREATED", target, plugin_count=1, changed=True)


def _success_result(
    code: str, path: Path, *, plugin_count: int, changed: bool
) -> dict[str, Any]:
    return {
        "ok": True,
        "code": code,
        "data": {
            "marketplace_path": str(path),
            "marketplace_name": MARKETPLACE_NAME,
            "plugin_name": PLUGIN_NAME,
            "source_path": PLUGIN_SOURCE_PATH,
            "plugin_count": plugin_count,
            "changed": changed,
        },
        "nextActions": [
            "Run `codex plugin add agent-workforce@personal --json`.",
            "Restart Codex Desktop and review/trust the Agent Workforce Hooks in a new task.",
        ],
    }


def _error_result(error: MarketplaceInstallError) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": error.code,
            "message": error.message,
            "retryable": error.retryable,
            "details": error.details,
        },
    }


def main(argv: list[str] | None = None, *, stdout: TextIO | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Safely install agent-workforce into the personal Codex marketplace"
    )
    parser.add_argument(
        "--marketplace-path",
        help="Override the default %%USERPROFILE%%/.agents/plugins/marketplace.json path",
    )
    args = parser.parse_args(argv)
    output = stdout if stdout is not None else sys.stdout
    try:
        result = install_personal_marketplace(args.marketplace_path)
    except MarketplaceInstallError as exc:
        print(json.dumps(_error_result(exc), ensure_ascii=False, sort_keys=True), file=output)
        return 2
    print(json.dumps(result, ensure_ascii=False, sort_keys=True), file=output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
