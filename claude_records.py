"""Native Claude record validation and recent-turn cleanup for chat_claude_session."""

from __future__ import annotations

import argparse
import copy
from typing import Any


TOOL_OUTPUT_PLACEHOLDER = "[Compacted Claude tool result"
LOCAL_COMMAND_PLACEHOLDER = "[Compacted Claude local command"
FILE_HISTORY_PLACEHOLDER = "[Compacted Claude file history"
DEFAULT_ASSISTANT_MODEL = "claude-sonnet-4-6"


def is_existing_compaction_placeholder(text: str) -> bool:
    return (
        "\n... [Compacted Claude" in text
        and "; original length=" in text
        and text.rstrip().endswith(" chars]")
    )


def shorten(text: str, max_chars: int, label: str) -> tuple[str, bool]:
    if is_existing_compaction_placeholder(text):
        return text, False
    if len(text) <= max_chars:
        return text, False
    kept = text[:max_chars].rstrip()
    compacted = f"{kept}\n... {label}; original length={len(text)} chars]"
    return compacted, True


def compact_nested_strings(value: Any, max_chars: int, label: str, state: dict[str, int], counter_key: str) -> Any:
    if isinstance(value, list):
        return [compact_nested_strings(v, max_chars, label, state, counter_key) for v in value]
    if isinstance(value, dict):
        out = {}
        for key, field in value.items():
            # Native output bodies are lossy; paths, IDs and unknown fields are not.
            if key in ("stdout", "stderr", "content", "text", "result", "originalFile", "oldString", "newString") and isinstance(field, str):
                out[key], changed = shorten(field, max_chars, label)
                if changed:
                    state[counter_key] += 1
            else:
                out[key] = compact_nested_strings(field, max_chars, label, state, counter_key)
        return out
    return value


def compact_tool_use_result(value: Any, max_chars: int, state: dict[str, int]) -> Any:
    if isinstance(value, str):
        compacted, changed = shorten(value, max_chars, TOOL_OUTPUT_PLACEHOLDER)
        if changed:
            state["tool_outputs_truncated"] += 1
        return compacted
    return compact_nested_strings(value, max_chars, TOOL_OUTPUT_PLACEHOLDER, state, "tool_outputs_truncated")


def compact_file_history_snapshot(snapshot: Any, max_entries: int, state: dict[str, int]) -> Any:
    if not isinstance(snapshot, dict):
        return snapshot
    out = copy.deepcopy(snapshot)
    tracked = out.get("trackedFileBackups")
    if not isinstance(tracked, dict):
        return out

    original_count = len(tracked)
    if original_count <= max_entries:
        return out

    kept = dict(list(tracked.items())[:max_entries])

    out["trackedFileBackups"] = kept
    out["trackedFileBackupsTruncated"] = {
        "original_count": original_count,
        "kept_count": len(kept),
        "marker": FILE_HISTORY_PLACEHOLDER,
    }
    state["file_history_snapshots_compacted"] += 1
    return out


def compact_message_content(item: dict[str, Any], args: argparse.Namespace, state: dict[str, int]) -> dict[str, Any]:
    out = copy.deepcopy(item)
    item_type = out.get("type")

    if item_type == "tool_result" and item.get("tool_use_id") not in getattr(args, "questions", ()):
        content = out.get("content")
        if isinstance(content, str):
            compacted, changed = shorten(content, args.max_tool_output_chars, TOOL_OUTPUT_PLACEHOLDER)
            out["content"] = compacted
            if changed:
                state["tool_outputs_truncated"] += 1

    return out


def compact_record(obj: dict[str, Any], args: argparse.Namespace, state: dict[str, int]) -> dict[str, Any]:
    item = copy.deepcopy(obj)
    item_type = item.get("type")

    if item_type in ("assistant", "user"):
        message = item.get("message")
        if isinstance(message, dict):
            content = message.get("content")
            if isinstance(content, list):
                compacted_content: list[Any] = []
                for entry in content:
                    if isinstance(entry, dict) and entry.get("type") in ("thinking", "redacted_thinking"):
                        state["thinking_blocks_removed"] += 1
                        continue
                    if isinstance(entry, dict):
                        compacted_content.append(compact_message_content(entry, args, state))
                    else:
                        compacted_content.append(entry)
                message["content"] = compacted_content
            # Plain user/assistant strings are dialogue, not tool output.

            # Usage describes the old context. Replaying it can immediately
            # trigger another automatic compaction in an otherwise small file.
            if "usage" in message:
                del message["usage"]
                state["message_usage_compacted"] += 1

        if "toolUseResult" in item:
            item["toolUseResult"] = compact_tool_use_result(item.get("toolUseResult"), args.max_tool_output_chars, state)

    elif item_type == "system" and item.get("subtype") == "local_command":
        content = item.get("content")
        if isinstance(content, str):
            compacted, changed = shorten(content, args.max_tool_output_chars, LOCAL_COMMAND_PLACEHOLDER)
            item["content"] = compacted
            if changed:
                state["local_command_truncated"] += 1
    elif item_type == "file-history-snapshot":
        item["snapshot"] = compact_file_history_snapshot(item.get("snapshot"), args.max_file_history_entries, state)

    return item


def replay_ids(metadata: dict, by_id: dict) -> list[str]:
    # The explicit list defines replay order, not physical file order or allUuids.
    preserved = metadata.get("preservedMessages") or {}
    if "uuids" in preserved:
        return preserved["uuids"]
    segment = metadata.get("preservedSegment")
    if not segment:
        return []
    path = []
    current = segment.get("tailUuid")
    while current in by_id and len(path) < len(by_id):
        path.append(current)
        if current == segment.get("headUuid"):
            return path[::-1]
        current = by_id[current].get("parentUuid")
    raise ValueError("Broken Claude compact segment.")


def validate_claude_records(records: list[dict[str, Any]], *, require_complete: bool = True) -> None:
    uuids: set[str] = set()
    tool_uses: dict[str, set[str]] = {}
    tool_results: list[tuple[str, str]] = []
    meaningful = False

    for row in records:
        if not isinstance(row, dict) or not isinstance(row.get("type"), str):
            raise ValueError("Claude record has no valid type.")
        row_uuid = row.get("uuid")
        if isinstance(row_uuid, str) and row_uuid:
            if row_uuid in uuids:
                raise ValueError(f"Duplicate Claude UUID: {row_uuid}")
            uuids.add(row_uuid)
            if row.get("parentUuid") == row_uuid:
                raise ValueError(f"Claude row is its own parent: {row_uuid}")

        if row.get("type") not in ("user", "assistant"):
            continue
        if not isinstance(row_uuid, str) or not row_uuid.strip():
            raise ValueError("Claude dialogue has no valid row UUID.")
        message = row.get("message")
        if not isinstance(message, dict) or message.get("role") != row["type"]:
            raise ValueError("Claude dialogue role must match its record type.")
        content = message.get("content")
        if isinstance(content, str):
            meaningful = meaningful or bool(content.strip())
            continue
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") == "thinking":
                continue
            block_type = block.get("type")
            if block_type == "text":
                meaningful = meaningful or bool(str(block.get("text", "")).strip())
            else:
                meaningful = True
            if block_type in ("tool_use", "server_tool_use", "mcp_tool_use"):
                if not isinstance(block.get("id"), str) or not block["id"].strip():
                    raise ValueError("Claude tool invocation has no valid ID.")
                tool_uses.setdefault(row_uuid, set()).add(block["id"])
            if block_type == "tool_result" or (
                isinstance(block_type, str) and block_type.endswith("_tool_result") and "tool_use_id" in block
            ):
                if not isinstance(block.get("tool_use_id"), str) or not block["tool_use_id"].strip():
                    raise ValueError("Claude tool result has no valid invocation ID.")
                tool_results.append((row_uuid, block["tool_use_id"]))

    if not meaningful:
        raise ValueError("No meaningful Claude dialogue survived filtering.")
    missing_parents = {
        row["parentUuid"] for row in records
        if isinstance(row.get("parentUuid"), str) and row["parentUuid"] and row["parentUuid"] not in uuids
    }
    if missing_parents:
        raise ValueError(f"Claude output has unresolved parent UUIDs: {len(missing_parents)}")
    by_uuid = {row["uuid"]: row for row in records if isinstance(row.get("uuid"), str) and row["uuid"]}
    replay_calls: dict[str, dict[str, str]] = {}
    for row in records:
        if row.get("type") != "system" or row.get("subtype") != "compact_boundary":
            continue
        metadata = row.get("compactMetadata") or {}
        if not isinstance(metadata, dict):
            raise ValueError("Invalid Claude compact metadata.")
        segment = metadata.get("preservedSegment") or {}
        preserved = metadata.get("preservedMessages") or {}
        if not isinstance(segment, dict) or not isinstance(preserved, dict):
            raise ValueError("Invalid Claude compact replay metadata.")
        if segment and not all(isinstance(segment.get(k), str) for k in ("headUuid", "tailUuid", "anchorUuid")):
            raise ValueError("Incomplete Claude compact segment.")
        for key in ("uuids", "allUuids"):
            refs = preserved.get(key)
            if key in preserved and (not isinstance(refs, list)
                                     or any(not isinstance(ref, str) or not ref.strip() for ref in refs)):
                label = "advisory allUuids" if key == "allUuids" else "replay uuids"
                raise ValueError(f"Claude compact {label} must be a list of nonempty strings.")
        references = [row.get("logicalParentUuid"), preserved.get("anchorUuid")]
        references.extend(segment.get(key) for key in ("headUuid", "anchorUuid", "tailUuid"))
        references.extend(preserved.get("uuids", []))
        # Native replay filters missing advisory allUuids; uuids/anchors must resolve.
        if any(ref is not None and (not isinstance(ref, str) or ref not in uuids) for ref in references):
            raise ValueError("Claude output has unresolved compact UUID references; retain a larger native tail.")
        # Results after a compaction can answer listed calls, not arbitrary
        # calls from the older history behind logicalParentUuid.
        anchor = preserved.get("anchorUuid") or segment.get("anchorUuid")
        if anchor:
            replay_calls[anchor] = {call: uid for uid in replay_ids(metadata, by_uuid)
                                    for call in tool_uses.get(uid, ())}
    checked: set[str] = set()
    for start in by_uuid:
        if start in checked:
            continue
        seen: set[str] = set()
        current: str | None = start
        while current in by_uuid and current not in checked:
            if current in seen:
                raise ValueError("Claude output has a parent cycle.")
            seen.add(current)
            row = by_uuid[current]
            parent = row.get("parentUuid")
            if parent is None and row.get("type") == "system" and row.get("subtype") == "compact_boundary":
                parent = row.get("logicalParentUuid")
            current = parent if isinstance(parent, str) and parent else None
        checked.update(seen)
    pending = {(uid, call) for uid, calls in tool_uses.items() for call in calls}
    for row_uuid, tool_id in tool_results:
        # Provider tool results can share the assistant row with their invocation.
        if by_uuid[row_uuid]["type"] == "assistant" and tool_id in tool_uses.get(row_uuid, ()):
            pending.discard((row_uuid, tool_id))
            continue
        parent = by_uuid[row_uuid].get("parentUuid")
        while isinstance(parent, str) and parent in by_uuid:
            if tool_id in tool_uses.get(parent, set()):
                pending.discard((parent, tool_id))
                break
            if tool_id in replay_calls.get(parent, {}):
                pending.discard((replay_calls[parent][tool_id], tool_id))
                break
            parent = by_uuid[parent].get("parentUuid")
        else:
            raise ValueError("Claude output has a tool result without an invocation in its parent chain.")
    if require_complete and pending:
        raise ValueError("Claude tool call without a result. Finish the exchange before cleanup.")


def backfill_assistant_models(
    records: list[dict[str, Any]], reference_records: list[dict[str, Any]] | None = None
) -> int:
    fallback = next(
        (
            row["message"]["model"]
            for row in reversed(reference_records or records)
            if row.get("type") == "assistant"
            and isinstance(row.get("message"), dict)
            and isinstance(row["message"].get("model"), str)
            and row["message"]["model"]
            and "synthetic" not in row["message"]["model"].casefold()
            and not row["message"]["model"].startswith("<")
        ),
        DEFAULT_ASSISTANT_MODEL,
    )
    changed = 0
    for row in records:
        if row.get("type") != "assistant" or not isinstance(row.get("message"), dict):
            continue
        if not isinstance(row["message"].get("model"), str) or not row["message"]["model"]:
            row["message"]["model"] = fallback
            changed += 1
    return changed
