from __future__ import annotations

import json
import sys
from pathlib import Path


MAX_INPUT_BYTES = 1_048_576


def main() -> int:
    result = {"continue": True}
    try:
        plugin_root = Path(__file__).resolve().parents[1]
        scripts_dir = plugin_root / "scripts"
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        from agent_workforce.hooks import handle_hook

        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) > MAX_INPUT_BYTES:
            raise ValueError("hook input exceeds limit")
        payload = json.loads(raw.decode("utf-8"))
        result = handle_hook(payload)
    except Exception as exc:
        print(f"agent-workforce hook deferred: {type(exc).__name__}", file=sys.stderr)
        result = {
            "continue": True,
            "systemMessage": "Agent Workforce hook input could not be processed; run doctor and reconcile.",
        }
    sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
