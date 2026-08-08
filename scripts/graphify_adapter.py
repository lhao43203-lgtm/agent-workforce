#!/usr/bin/env python3
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Mapping, TextIO


SCRIPT_ROOT = Path(__file__).resolve().parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

from agent_workforce.graphify_adapter import GraphifyAdapter


_ACTIONS = {
    "status",
    "build-code",
    "refresh-code",
    "query",
    "path",
    "affected",
    "explain",
}
_MAX_INPUT_BYTES = 64 * 1024


def _error(code: str, message: str) -> dict[str, Any]:
    return {
        "ok": False,
        "error": {
            "code": code,
            "message": message,
            "retryable": False,
            "details": {},
        },
    }


def _arguments(argv: list[str]) -> tuple[Path, str, Path | None] | dict[str, Any]:
    project_root: Path | None = None
    input_path: Path | None = None
    action: str | None = None
    cursor = 0
    while cursor < len(argv):
        token = argv[cursor]
        if token == "--project-root" and cursor + 1 < len(argv):
            if project_root is not None:
                return _error("GRAPHIFY_CLI_USAGE", "--project-root may be specified once")
            project_root = Path(argv[cursor + 1])
            cursor += 2
            continue
        if token == "--input" and cursor + 1 < len(argv):
            if input_path is not None:
                return _error("GRAPHIFY_CLI_USAGE", "--input may be specified once")
            input_path = Path(argv[cursor + 1])
            cursor += 2
            continue
        if token in _ACTIONS and action is None:
            action = token
            cursor += 1
            continue
        return _error("GRAPHIFY_CLI_USAGE", "Unsupported or incomplete adapter argument")
    if project_root is None or action is None:
        return _error(
            "GRAPHIFY_CLI_USAGE",
            "Usage: graphify_adapter.py --project-root PATH ACTION [--input JSON_FILE]",
        )
    if not project_root.is_absolute():
        return _error("GRAPHIFY_CLI_USAGE", "--project-root must be absolute")
    return project_root, action, input_path


def _body(
    *, project_root: Path, input_path: Path | None, stdin: TextIO
) -> Mapping[str, Any] | dict[str, Any]:
    if input_path is not None:
        if not input_path.is_absolute():
            input_path = project_root / input_path
        try:
            resolved_input = input_path.resolve()
            resolved_input.relative_to(project_root)
            if resolved_input.stat().st_size > _MAX_INPUT_BYTES:
                return _error("GRAPHIFY_INPUT_TOO_LARGE", "Input exceeds 64 KiB")
            raw = resolved_input.read_text(encoding="utf-8")
        except (OSError, RuntimeError, UnicodeError, ValueError):
            return _error("GRAPHIFY_INPUT_INVALID", "Input must be a readable project file")
        if stdin.isatty() is False:
            piped = stdin.read(_MAX_INPUT_BYTES + 1)
            if piped.strip():
                return _error(
                    "GRAPHIFY_CLI_USAGE", "Use either stdin or --input, not both"
                )
    else:
        raw = stdin.read(_MAX_INPUT_BYTES + 1)
        if len(raw.encode("utf-8")) > _MAX_INPUT_BYTES:
            return _error("GRAPHIFY_INPUT_TOO_LARGE", "Input exceeds 64 KiB")
    if not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return _error("GRAPHIFY_INPUT_INVALID", "Input must be one JSON object")
    if not isinstance(value, dict):
        return _error("GRAPHIFY_INPUT_INVALID", "Input must be one JSON object")
    return value


def main(
    argv: list[str] | None = None,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    arguments = _arguments(list(sys.argv[1:] if argv is None else argv))
    output = sys.stdout if stdout is None else stdout
    if isinstance(arguments, dict):
        response = arguments
    else:
        project_root, action, input_path = arguments
        try:
            resolved_root = project_root.resolve()
        except (OSError, RuntimeError):
            response = _error("GRAPHIFY_PROJECT_NOT_FOUND", "Project root is invalid")
        else:
            if not resolved_root.is_dir():
                response = _error(
                    "GRAPHIFY_PROJECT_NOT_FOUND", "Project root is not a directory"
                )
            else:
                body = _body(
                    project_root=resolved_root,
                    input_path=input_path,
                    stdin=sys.stdin if stdin is None else stdin,
                )
                if isinstance(body, dict) and body.get("ok") is False:
                    response = body
                else:
                    response = GraphifyAdapter(
                        project_root=resolved_root,
                        environ=os.environ if environ is None else environ,
                    ).execute(action, body)
    output.write(json.dumps(response, ensure_ascii=False, sort_keys=True))
    output.write("\n")
    return 0 if response.get("ok") is True else 2


if __name__ == "__main__":
    raise SystemExit(main())
