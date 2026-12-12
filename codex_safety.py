#!/usr/bin/env python3

from __future__ import annotations


def codex_history_mode(records: list[dict]) -> str:
    meta = next((row.get("payload") for row in records if row.get("type") == "session_meta"), {})
    if not isinstance(meta, dict):
        raise SystemExit("Invalid session_meta payload")
    mode = meta.get("history_mode", "legacy")
    if mode not in ("legacy", "paginated"):
        raise SystemExit(f"Unsupported history_mode: {mode!r}")
    return mode


def core_format_warnings(records: list[dict]) -> list[str]:
    has_event_msg = False
    has_task_started = False
    has_response_item = False
    has_message_item = False

    for obj in records:
        item_type = obj.get("type")
        if item_type == "event_msg":
            has_event_msg = True
            payload = obj.get("payload")
            if isinstance(payload, dict) and payload.get("type") == "task_started":
                has_task_started = True
        elif item_type == "response_item":
            has_response_item = True
            payload = obj.get("payload")
            if isinstance(payload, dict) and payload.get("type") == "message":
                has_message_item = True

    warnings: list[str] = []
    if not has_event_msg:
        warnings.append("Missing top-level type=event_msg records (possible Codex format drift).")
    if not has_task_started:
        warnings.append("Missing event_msg payload.type=task_started records (turn boundary parsing may degrade).")
    if not has_response_item:
        warnings.append("Missing top-level type=response_item records (message/tool compaction may degrade).")
    if not has_message_item:
        warnings.append("Missing response_item payload.type=message records (no dialogue available).")
    return warnings
