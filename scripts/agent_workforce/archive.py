from __future__ import annotations

import hashlib
import json
from typing import Any


class PortableArchiveBuilder:
    """Build a portable history from an explicit allowlist of App Server items."""

    @classmethod
    def build(
        cls,
        *,
        thread: dict[str, Any],
        employee_id: str,
        exported_at: str,
    ) -> dict[str, Any]:
        turns: list[dict[str, Any]] = []
        message_count = 0
        tool_reference_count = 0
        for raw_turn in thread.get("turns") or []:
            items: list[dict[str, Any]] = []
            for raw_item in raw_turn.get("items") or []:
                item = cls._filter_item(raw_item)
                if item is None:
                    continue
                items.append(item)
                if item["type"] in {"userMessage", "agentMessage", "plan"}:
                    message_count += 1
                else:
                    tool_reference_count += 1
            turns.append(
                {
                    "id": raw_turn.get("id"),
                    "status": raw_turn.get("status"),
                    "items": items,
                }
            )
        return {
            "schema_version": 1,
            "employee_id": employee_id,
            "thread_id": thread.get("id"),
            "exported_at": exported_at,
            "message_count": message_count,
            "tool_reference_count": tool_reference_count,
            "turns": turns,
        }

    @staticmethod
    def _filter_item(item: dict[str, Any]) -> dict[str, Any] | None:
        item_type = item.get("type")
        item_id = item.get("id")
        if item_type == "userMessage":
            content = []
            for part in item.get("content") or []:
                part_type = part.get("type")
                if part_type == "text":
                    content.append({"type": "text", "text": part.get("text", "")})
                elif part_type == "image":
                    content.append({"type": "image", "url": part.get("url")})
                elif part_type == "localImage":
                    content.append({"type": "localImage", "path": part.get("path")})
            return {"type": item_type, "id": item_id, "content": content}
        if item_type == "agentMessage":
            return {
                "type": item_type,
                "id": item_id,
                "phase": item.get("phase"),
                "text": item.get("text", ""),
            }
        if item_type == "plan":
            return {"type": item_type, "id": item_id, "text": item.get("text", "")}
        if item_type == "commandExecution":
            summary: dict[str, Any] = {
                "type": item_type,
                "id": item_id,
                "status": item.get("status"),
                "exit_code": item.get("exitCode"),
                "duration_ms": item.get("durationMs"),
            }
            command = item.get("command")
            if isinstance(command, str):
                encoded = command.encode("utf-8")
                summary["command_sha256"] = hashlib.sha256(encoded).hexdigest()
                summary["command_bytes"] = len(encoded)
            output = item.get("aggregatedOutput")
            if isinstance(output, str):
                encoded = output.encode("utf-8")
                summary["output_sha256"] = hashlib.sha256(encoded).hexdigest()
                summary["output_bytes"] = len(encoded)
            return summary
        if item_type == "mcpToolCall":
            refs = PortableArchiveBuilder._resource_refs(item)
            return {
                "type": item_type,
                "id": item_id,
                "server": item.get("server"),
                "tool": item.get("tool"),
                "status": item.get("status"),
                "resource_refs": refs,
            }
        if item_type == "dynamicToolCall":
            return {
                "type": item_type,
                "id": item_id,
                "tool": item.get("tool"),
                "status": item.get("status"),
                "success": item.get("success"),
                "duration_ms": item.get("durationMs"),
                "resource_refs": PortableArchiveBuilder._resource_refs(item.get("contentItems") or []),
            }
        if item_type == "collabToolCall":
            return {
                "type": item_type,
                "id": item_id,
                "tool": item.get("tool"),
                "status": item.get("status"),
                "sender_thread_id": item.get("senderThreadId"),
                "receiver_thread_id": item.get("receiverThreadId"),
                "new_thread_id": item.get("newThreadId"),
            }
        if item_type == "webSearch":
            summary = {
                "type": item_type,
                "id": item_id,
                "action_type": (item.get("action") or {}).get("type"),
            }
            query = item.get("query")
            if isinstance(query, str):
                encoded = query.encode("utf-8")
                summary["query_sha256"] = hashlib.sha256(encoded).hexdigest()
                summary["query_bytes"] = len(encoded)
            return summary
        if item_type == "fileChange":
            return {
                "type": item_type,
                "id": item_id,
                "status": item.get("status"),
                "changes": [
                    {"path": change.get("path"), "kind": change.get("kind")}
                    for change in item.get("changes") or []
                ],
            }
        if item_type == "imageView":
            return {"type": item_type, "id": item_id, "path": item.get("path")}
        return None

    @staticmethod
    def _resource_refs(value: Any) -> list[str]:
        found: set[str] = set()

        def walk(current: Any) -> None:
            if isinstance(current, dict):
                for key, child in current.items():
                    if key in {"uri", "resourceUri"} and isinstance(child, str):
                        found.add(child)
                    elif key not in {
                        "arguments",
                        "text",
                        "summary",
                        "encrypted_content",
                        "aggregatedOutput",
                        "command",
                        "cwd",
                    }:
                        walk(child)
            elif isinstance(current, list):
                for child in current:
                    walk(child)

        walk(value)
        return sorted(found)

    @staticmethod
    def render_json(archive: dict[str, Any]) -> str:
        return json.dumps(archive, ensure_ascii=False, sort_keys=True, indent=2) + "\n"

    @staticmethod
    def render_markdown(archive: dict[str, Any]) -> str:
        lines = [
            f"# Archived conversation: {archive['employee_id']}",
            "",
            f"- Thread: `{archive.get('thread_id')}`",
            f"- Exported: {archive['exported_at']}",
            f"- Visible messages: {archive['message_count']}",
            f"- Tool references: {archive['tool_reference_count']}",
            "",
        ]
        for turn in archive["turns"]:
            lines.extend([f"## Turn {turn.get('id')}", ""])
            for item in turn["items"]:
                if item["type"] == "userMessage":
                    text = " ".join(part.get("text", "") for part in item["content"] if part["type"] == "text")
                    lines.append(f"**User:** {text}")
                elif item["type"] in {"agentMessage", "plan"}:
                    lines.append(f"**Agent ({item['type']}):** {item.get('text', '')}")
                else:
                    lines.append(f"- Tool reference `{item['type']}` / `{item.get('id')}`")
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"
