#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


SCRIPT_ROOT = Path(__file__).resolve().parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

from agent_workforce.coordinator import Coordinator
from agent_workforce.service import WorkforceError


def _retry_delay(result: dict) -> float | None:
    if result.get("status") == "ALREADY_RUNNING" or result.get("remaining", 0) <= 0:
        return None
    if result.get("runnable", 0) > 0:
        return 0.0
    raw = result.get("next_available_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        available = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    delay = max(0.0, (available - datetime.now(timezone.utc)).total_seconds())
    # Normal transient backoff is five seconds. Long-dated actions are explicit
    # lifecycle gates and must wait for a Hook/reconcile release, not a process chain.
    return delay if delay <= 60 else None


def _spawn_continuation(
    *, project: str, max_actions: int, retry_rounds: int, delay_seconds: float
) -> bool:
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--project",
        project,
        "--max-actions",
        str(max_actions),
        "--retry-rounds",
        str(retry_rounds),
        "--delay-seconds",
        str(delay_seconds),
    ]
    options = {
        "cwd": project,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
    else:
        options["start_new_session"] = True
    try:
        subprocess.Popen(command, **options)
    except (OSError, ValueError):
        return False
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="Drain Agent Workforce durable actions")
    parser.add_argument("--project", required=True)
    parser.add_argument("--max-actions", type=int, default=100)
    parser.add_argument("--retry-rounds", type=int, default=6, help=argparse.SUPPRESS)
    parser.add_argument("--delay-seconds", type=float, default=0.0, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.retry_rounds < 1 or args.retry_rounds > 100:
        parser.error("--retry-rounds must be between 1 and 100")
    if args.delay_seconds < 0 or args.delay_seconds > 60:
        parser.error("--delay-seconds must be between 0 and 60")
    project = str(Path(args.project).resolve())
    if args.delay_seconds:
        time.sleep(args.delay_seconds)

    aggregate = {"processed": 0, "failed": 0, "errors": []}
    result = None
    try:
        for round_index in range(args.retry_rounds):
            result = Coordinator(project).run_until_idle(max_actions=args.max_actions)
            aggregate["processed"] += result.get("processed", 0)
            aggregate["failed"] += result.get("failed", 0)
            aggregate["errors"].extend(result.get("errors", []))
            delay = _retry_delay(result)
            if delay is None:
                break
            if delay:
                time.sleep(delay)
    except WorkforceError as exc:
        result = {"ok": False, "error": exc.as_dict()}
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 2
    assert result is not None
    rescheduled = False
    delay = _retry_delay(result)
    if delay is not None:
        rescheduled = _spawn_continuation(
            project=project,
            max_actions=args.max_actions,
            retry_rounds=args.retry_rounds,
            delay_seconds=max(0.1, delay),
        )
    result = {
        **result,
        "processed": aggregate["processed"],
        "failed": aggregate["failed"],
        "errors": aggregate["errors"],
        "rescheduled": rescheduled,
    }
    print(json.dumps({"ok": True, "data": result}, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] != "DEGRADED" else 3


if __name__ == "__main__":
    raise SystemExit(main())
