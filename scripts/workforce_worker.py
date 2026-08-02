#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


SCRIPT_ROOT = Path(__file__).resolve().parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

from agent_workforce.coordinator import Coordinator
from agent_workforce.service import WorkforceError


def main() -> int:
    parser = argparse.ArgumentParser(description="Drain Agent Workforce durable actions")
    parser.add_argument("--project", required=True)
    parser.add_argument("--max-actions", type=int, default=100)
    args = parser.parse_args()
    try:
        result = Coordinator(args.project).run_until_idle(max_actions=args.max_actions)
    except WorkforceError as exc:
        result = {"ok": False, "error": exc.as_dict()}
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 2
    print(json.dumps({"ok": True, "data": result}, ensure_ascii=False, sort_keys=True))
    return 0 if result["status"] != "DEGRADED" else 3


if __name__ == "__main__":
    raise SystemExit(main())
