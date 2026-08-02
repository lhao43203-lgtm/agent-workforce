from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping

from .appserver import AppServerClient, discover_codex_executable


HARD_CODEX_CHECKS = (
    "auth.credentials",
    "config.load",
    "state.paths",
    "network.provider_reachability",
)


def _creation_flags() -> int:
    if os.name != "nt":
        return 0
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def run_platform_doctor(
    *,
    discover: Callable[[], Path] = discover_codex_executable,
    client_factory: Callable[[Path], Any] = AppServerClient,
    runner: Callable[..., Any] = subprocess.run,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Check only the layers required for automatic workforce coordination."""

    failures: list[str] = []
    result: dict[str, Any] = {
        "automatic_mode": "DEGRADED",
        "cli": {"usable": False, "path": None, "version": None},
        "app_server": {
            "initialized": False,
            "authenticated": False,
            "config_loaded": False,
            "requirements_read": False,
        },
        "checks": {},
        "failures": failures,
    }
    try:
        executable = discover()
    except Exception as exc:
        failures.append(getattr(exc, "code", "cli.executable"))
        return result
    result["cli"].update({"usable": True, "path": str(executable)})

    client = client_factory(executable)
    try:
        client.start()
        result["app_server"]["initialized"] = True
        account = client.request("account/read", {})
        if isinstance(account, Mapping):
            requires_auth = bool(account.get("requiresOpenaiAuth"))
            result["app_server"]["authenticated"] = (
                not requires_auth or account.get("account") is not None
            )
        config = client.request("config/read", {})
        result["app_server"]["config_loaded"] = bool(
            isinstance(config, Mapping) and isinstance(config.get("config"), Mapping)
        )
        requirements = client.request("configRequirements/read")
        result["app_server"]["requirements_read"] = bool(
            isinstance(requirements, Mapping) and "requirements" in requirements
        )
    except Exception as exc:
        failures.append(getattr(exc, "code", "app_server.handshake"))
    finally:
        try:
            client.close()
        except Exception:
            pass
    for field, code in (
        ("initialized", "app_server.initialize"),
        ("authenticated", "app_server.account"),
        ("config_loaded", "app_server.config"),
        ("requirements_read", "app_server.requirements"),
    ):
        if not result["app_server"][field] and code not in failures:
            failures.append(code)

    options: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": timeout,
        "check": False,
    }
    flags = _creation_flags()
    if flags:
        options["creationflags"] = flags
    try:
        completed = runner([str(executable), "doctor", "--json"], **options)
        payload = json.loads(getattr(completed, "stdout", ""))
        if not isinstance(payload, Mapping):
            raise ValueError("doctor output is not an object")
        result["cli"]["version"] = payload.get("codexVersion")
        checks = payload.get("checks") if isinstance(payload.get("checks"), Mapping) else {}
        for check_id in HARD_CODEX_CHECKS:
            raw = checks.get(check_id) if isinstance(checks, Mapping) else None
            status = raw.get("status") if isinstance(raw, Mapping) else "missing"
            summary = raw.get("summary") if isinstance(raw, Mapping) else "check missing"
            result["checks"][check_id] = {
                "status": status,
                "summary": str(summary)[:500],
            }
            if status != "ok":
                failures.append(check_id)
    except (OSError, subprocess.SubprocessError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
        failures.append("codex.doctor")
        result["checks"]["codex.doctor"] = {
            "status": "fail",
            "summary": f"{type(exc).__name__}: {str(exc)[:300]}",
        }

    result["failures"] = list(dict.fromkeys(failures))
    if not result["failures"]:
        result["automatic_mode"] = "READY"
    return result


__all__ = ["HARD_CODEX_CHECKS", "run_platform_doctor"]
