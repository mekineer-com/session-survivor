#!/usr/bin/env python3

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import pathlib
import re
import sys
from types import SimpleNamespace
from typing import Any

from artifact_publish import OUTPUTS, publish_candidate, validate_jsonl_bytes
from claude_records import (
    backfill_assistant_models,
    compact_file_history_snapshot,
    compact_record as compact_native_record,
    replay_ids,
    validate_claude_records,
)


DEFAULT_OUTPUT_ROOT = OUTPUTS / "claude-chat-resume"
# Independent indexes: collapse repeated values; retain unrecognized metadata
# in order, as Claude's transcript rewriter does.
SESSION_STATE = {
    "ai-title", "tag", "relocated", "agent-name", "agent-color", "mode",
    "permission-mode", "session-owner", "isolation-latch", "dev-mods", "atis-latch",
    "worktree-state", "bridge-session", "tools-used", "pr-link", "repl-mode",
    "cost-state", "history-suppression", "ended-by-model", "last-prompt",
    "artifact-autoreact-ledger", "attribution-snapshot", "observer-ref",
}
DISPOSABLE = {"api-request", "api-request-shape", "api-request-blob", "queue-operation", "progress"}
FILE_HISTORY = {"file-history-snapshot", "file-history-delta"}
COMMAND_WRAPPER_RE = re.compile(
    r"^\s*<command-name>.*?</command-name>\s*"
    r"<command-message>.*?</command-message>\s*"
    r"<command-args>.*?</command-args>\s*$",
    re.DOTALL,
)
CONTINUATION_SUMMARY_PREFIX = "This session is being continued from a previous conversation that ran out of context."


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Create a Claude chat-resume copy: user/assistant dialogue only, "
            "with resume-safe envelope fields."
        )
    )
    parser.add_argument("session", help="Path to a Claude session JSONL file.")
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for original/compacted/report outputs.",
    )
    parser.add_argument(
        "--safe-tail-turns",
        type=int,
        default=0,
        help="Keep trimmed tool detail for this many recent user turns (default: none).",
    )
    parser.add_argument(
        "--max-tail-tool-output-chars",
        type=int,
        default=400,
        help="Keep at most this many chars of bulky tool output in the native safe tail.",
    )
    parser.add_argument(
        "--max-tail-file-history-entries",
        type=int,
        default=8,
        help="Keep at most this many tracked files per retained rewind snapshot.",
    )
    parser.add_argument(
        "--show-summary",
        action="store_true",
        help="Print only a compact summary JSON to stdout.",
    )
    return parser.parse_args()


def relative_output_path(path: pathlib.Path) -> pathlib.Path:
    parts = path.resolve().parts
    if ".claude" in parts:
        idx = parts.index(".claude")
        return pathlib.Path(*parts[idx + 1 :])
    return pathlib.Path(path.name)


def dialogue_content(content: Any) -> tuple[Any, str]:
    # Normalize only for classification, never for the saved dialogue.
    if isinstance(content, str):
        return content, content.strip()
    if not isinstance(content, list):
        return None, ""
    blocks = [item for item in content if isinstance(item, dict)
              and item.get("type") == "text" and isinstance(item.get("text"), str)]
    return blocks, "\n\n".join(block["text"].strip() for block in blocks).strip()


def is_meta_noise(obj: dict[str, Any], text: str) -> bool:
    if obj.get("type") != "user" or obj.get("isCompactSummary"):
        return False
    origin = obj.get("origin")
    if text.startswith("<task-notification>") and text.endswith("</task-notification>"):
        return obj.get("isMeta") is True or (isinstance(origin, dict) and origin.get("kind") == "task-notification")
    generated = obj.get("isMeta") is True or obj.get("localCommandOutput") in ("stdout", "stderr", "terminal-hint")
    return generated and (
        bool(COMMAND_WRAPPER_RE.match(text))
        or any(text.startswith(f"<{tag}>") and text.endswith(f"</{tag}>")
               for tag in ("local-command-caveat", "local-command-stdout", "local-command-stderr"))
    )


def is_continuation_summary(obj: dict, text: str) -> bool:
    # Early imports can lack the summary flag. A connected user paste isn't one.
    return obj.get("type") == "user" and (
        obj.get("isCompactSummary") or (
            (not obj.get("parentUuid") or obj.get("isVisibleInTranscriptOnly"))
            and text.startswith(CONTINUATION_SUMMARY_PREFIX) and "\n\nSummary:" in text
        )
    )


def prepare_history(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Splice out superseded boundaries without splitting an exchange whose
    # call is before a boundary and whose result is after its summary.
    boundaries = [row for row in records if row.get("type") == "system"
                  and row.get("subtype") == "compact_boundary"]
    obsolete = {r["uuid"]: r.get("logicalParentUuid") for r in boundaries[:-1]}
    # A slash command can lack isMeta. Its parent is Claude's own command
    # caveat; matching the wrapper alone would mistake pasted text for a command.
    caveats = set()
    commands = {}
    marked = []
    for row in records:
        if row.get("uuid") in obsolete or (not row.get("uuid") and row["type"] in DISPOSABLE):
            continue
        for link in ("parentUuid", "logicalParentUuid"):
            while row.get(link) in obsolete:
                row = dict(row, **{link: obsolete[row[link]]})
        if row.get("type") == "user":
            _, text = dialogue_content(row["message"]["content"])
            if row.get("isMeta") and text.startswith("<local-command-caveat>"):
                caveats.add(row["uuid"])
            elif row.get("parentUuid") in caveats and COMMAND_WRAPPER_RE.fullmatch(text):
                commands[row["uuid"]] = row.get("promptId")
                row = dict(row, isMeta=True)
            elif (row.get("promptId") and row["promptId"] == commands.get(row.get("parentUuid"))
                  and text.startswith(("<local-command-stdout>", "<local-command-stderr>"))):
                row = dict(row, isMeta=True)
        marked.append(row)
    return marked


def queued_prompt(row: dict[str, Any]) -> dict[str, Any] | None:
    item = row.get("attachment") or {}
    if not isinstance(item, dict):
        raise ValueError("Invalid Claude attachment.")
    if item.get("type") != "queued_command" or item.get("isMeta"):
        return None
    source = item.get("origin") or {}
    if not isinstance(source, dict):
        raise ValueError("Invalid Claude queued prompt origin.")
    origin = source.get("kind")
    if origin not in (None, "human") or not (
        item.get("commandMode") == "prompt" or item.get("humanTurn") or origin == "human"
    ):
        return None
    if not isinstance(item.get("prompt"), (str, list)):
        raise ValueError("Missing Claude queued prompt.")
    return dict(row, type="user", message={"role": "user", "content": item["prompt"]})


def latest_custom_title_record(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    candidate: dict[str, Any] | None = None
    for item in records:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "custom-title":
            continue
        title = item.get("customTitle")
        if isinstance(title, str) and title.strip():
            candidate = item
    return candidate


def detect_session_defaults(records: list[dict[str, Any]], source: pathlib.Path) -> dict[str, str]:
    keys = ("sessionId", "userType", "entrypoint", "cwd", "version", "gitBranch", "slug")
    defaults: dict[str, str] = {}
    for key in keys:
        for item in records:
            if not isinstance(item, dict):
                continue
            value = item.get(key)
            if isinstance(value, str) and value:
                defaults[key] = value
                break
    defaults.setdefault("sessionId", source.stem)
    return defaults


def chat_envelope_fields(obj: dict[str, Any], defaults: dict[str, str]) -> dict[str, Any]:
    keep_fields = (
        "isSidechain",
        "sessionId",
        "userType",
        "entrypoint",
        "cwd",
        "version",
        "gitBranch",
        "slug",
        "permissionMode",
        "isVisibleInTranscriptOnly",
        "isMeta",
    )
    out: dict[str, Any] = {}
    for key in keep_fields:
        value = obj.get(key)
        if value is not None:
            out[key] = value
            continue
        if key == "permissionMode":
            continue
        fallback = defaults.get(key)
        if fallback:
            out[key] = fallback
    return out


def has_media(content: Any) -> bool:
    return isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") in ("image", "document") for block in content
    )


def is_user_turn_start(obj: dict[str, Any]) -> bool:
    if obj.get("type") != "user" or obj.get("isCompactSummary") or obj.get("isMeta"):
        return False
    message = obj.get("message")
    if not isinstance(message, dict) or message.get("role") != "user":
        return False
    content = message.get("content")
    if isinstance(content, list) and any(
        isinstance(block, dict) and block.get("type") == "tool_result" for block in content
    ):
        return False
    _, text = dialogue_content(content)
    return bool((text or has_media(content)) and not is_meta_noise(obj, text)
                and not is_continuation_summary(obj, text))


def check_finished(records: list[dict]) -> None:
    """A command, notification or thinking-only fragment isn't a final answer."""
    for row in reversed(records):
        if row.get("type") not in ("user", "assistant") or row.get("isMeta") or row.get("isSidechain"):
            continue
        content = row["message"]["content"]
        _, text = dialogue_content(content)
        if is_meta_noise(row, text) or is_continuation_summary(row, text):
            continue
        if row["type"] == "user" and text.startswith(("<local-command-stdout>", "<local-command-stderr>")):
            continue
        if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            if not row.get("toolEndsTurn"):
                raise ValueError("Claude has an unfinished tool turn. Resume the original before cleanup.")
            return
        if text or has_media(content):
            return


def conversation_roots(records: list[dict[str, Any]]) -> dict[str, str]:
    # Native compact links join history; imported parentless summaries stay separate.
    by_uuid = {row["uuid"]: row for row in records if row.get("uuid")}
    roots: dict[str, str] = {}
    for start in by_uuid:
        current = start
        path: set[str] = set()
        while current not in roots:
            if current in path:
                raise ValueError("Claude conversation ancestry has a cycle.")
            path.add(current)
            row = by_uuid[current]
            parent = row.get("parentUuid")
            compact = row.get("type") == "system" and row.get("subtype") == "compact_boundary"
            if parent is None and compact:
                parent = row.get("logicalParentUuid")
            if parent is None:
                roots[current] = current
                break
            if not isinstance(parent, str) or parent not in by_uuid:
                raise ValueError("Claude conversation has an unresolved logical parent." if compact
                                 else "Claude conversation has an unresolved parent UUID.")
            current = parent
        root = roots[current]
        roots.update((uid, root) for uid in path)
    return roots


def include_parallel_results(by_uuid: dict[str, dict[str, Any]], roots: dict[str, str], active: set[str]) -> None:
    # Each result hangs from its own call. Only the last to finish is on the
    # continuation chain, and earlier results can be off-chain with their calls.
    answered: dict[tuple[str, str], set[str]] = {}
    siblings = []
    for uid, row in by_uuid.items():
        if row.get("type") != "user" or row.get("isSidechain"):
            continue
        content = row["message"].get("content")
        if not isinstance(content, list):
            continue
        ids = {b["tool_use_id"] for b in content if isinstance(b, dict) and b.get("type") == "tool_result"}
        call = by_uuid.get(row.get("parentUuid"))
        if not ids or not call or call.get("type") != "assistant":
            continue
        message_id = call["message"].get("id")
        if not isinstance(message_id, str) or not message_id:
            continue
        batch = (roots[uid], message_id)
        if uid in active:
            answered.setdefault(batch, set()).update(ids)
        else:
            siblings.append((uid, call, batch, ids))

    for uid, call, batch, ids in reversed(siblings):
        if batch not in answered or not answered[batch].isdisjoint(ids):
            continue
        path = [uid]
        while (call and call.get("type") == "assistant" and not call.get("isSidechain")
               and call["message"].get("id") == batch[1]):
            if call["uuid"] in active:
                active.update(path)
                answered[batch].update(ids)
                break
            path.append(call["uuid"])
            call = by_uuid.get(call.get("parentUuid"))


def active_branch_records(records: list[dict[str, Any]], state: dict[str, int]) -> list[dict[str, Any]]:
    by_uuid: dict[str, dict[str, Any]] = {}
    for row in records:
        row_uuid = row.get("uuid")
        if not isinstance(row_uuid, str) or not row_uuid:
            continue
        if row_uuid in by_uuid:
            raise ValueError(f"Duplicate Claude UUID: {row_uuid}")
        by_uuid[row_uuid] = row

    roots = conversation_roots(records)
    leaves: dict[str, dict[str, Any]] = {}
    for row in reversed(records):
        if row.get("uuid") in by_uuid and row.get("type") in ("user", "assistant") and not row.get("isSidechain"):
            leaves.setdefault(roots[row["uuid"]], row)
    leaf = next(iter(leaves.values()), None)
    if leaf is None:
        if by_uuid:
            raise ValueError("Claude session has no main-conversation branch.")
        return records
    active: set[str] = set()
    for row in leaves.values():
        while row is not None and row["uuid"] not in active:
            active.add(row["uuid"])
            parent = row.get("parentUuid")
            if parent is None and row.get("type") == "system" and row.get("subtype") == "compact_boundary":
                parent = row.get("logicalParentUuid")
            row = by_uuid.get(parent)

    include_parallel_results(by_uuid, roots, active)
    children: dict[str, list[str]] = {}
    for row in records:
        parent = row.get("parentUuid")
        if isinstance(parent, str) and row.get("uuid") in by_uuid and row.get("type") not in ("user", "assistant"):
            children.setdefault(parent, []).append(row["uuid"])
    pending = [leaf["uuid"]]
    support: set[str] = set()
    while pending:
        for child in children.get(pending.pop(), []):
            if child not in active:
                active.add(child)
                support.add(child)
                pending.append(child)

    selected = [row for row in records if not row.get("uuid") or row.get("uuid") in active]
    state["_post_leaf_support"] = support
    state["dropped_inactive_branch_records"] = len(records) - len(selected)
    return selected


def restore_checkpoint(records: list[dict], boundary: dict, kept: dict) -> set[str]:
    """Rebuild the latest replay map after dialogue filtering, not from the turn count."""
    by_id = {row["uuid"]: row for row in records if row.get("uuid")}
    marker = copy.deepcopy(boundary)
    uid = marker["uuid"]
    marker["parentUuid"] = None
    parent = marker.get("logicalParentUuid")
    while parent is not None and parent not in kept:
        parent = by_id[parent].get("parentUuid")
    marker["logicalParentUuid"] = parent
    meta = marker.get("compactMetadata") or {}
    replay = meta.get("preservedMessages") or {}
    segment = meta.get("preservedSegment") or {}
    anchor = replay.get("anchorUuid") or segment.get("anchorUuid")
    position = records.index(boundary)
    prior = {row["uuid"] for row in records[:position] if row.get("uuid")}
    if not anchor:
        anchor = next((r["uuid"] for r in records[position + 1:] if r.get("isCompactSummary")), None)
    if anchor in prior or anchor not in kept or not kept[anchor].get("isCompactSummary"):
        raise ValueError("Missing Claude compact summary anchor.")
    kept[uid] = marker
    # Keep native setup between boundary and summary if the detailed tail includes it.
    summary = kept[anchor]
    if summary.get("parentUuid") not in kept or summary.get("parentUuid") in prior:
        summary["parentUuid"] = uid

    listed = replay_ids(meta, by_id)
    if len(set(listed)) != len(listed) or not set(listed) <= prior:
        raise ValueError("Invalid or inactive Claude compact replay references.")
    carried = [key for key in listed if key in kept]
    if carried:
        # Encode the exact sequence even for old segment-only checkpoints:
        # reconnecting filtered parents could otherwise replay unrelated text.
        meta["preservedMessages"] = dict(replay, anchorUuid=anchor, uuids=carried)
        if "allUuids" in replay:
            meta["preservedMessages"]["allUuids"] = [key for key in replay["allUuids"] if key in kept]
        if segment:
            segment.update(headUuid=carried[0], tailUuid=carried[-1], anchorUuid=anchor)
    else:
        meta.pop("preservedMessages", None)
        meta.pop("preservedSegment", None)
    return set(carried)


def safe_tail_start_index(records: list[dict[str, Any]], tail_turns: int) -> int:
    if tail_turns <= 0:
        for idx in range(len(records) - 1, -1, -1):
            if records[idx].get("type") in ("user", "assistant"):
                # A bare summary at EOF makes Claude synthesize an interrupted
                # turn. Keep the closing /compact command, not the previous task.
                if idx >= 2 and records[idx].get("isMeta"):
                    caveat, command, output = records[idx - 2:idx + 1]
                    _, text = dialogue_content(command.get("message", {}).get("content"))
                    if (command.get("isMeta") and text.startswith("<command-name>/compact</command-name>")
                            and command.get("parentUuid") == caveat.get("uuid")
                            and output.get("parentUuid") == command.get("uuid")):
                        return idx - 2
                return idx + 1
        return len(records)

    found = 0
    for idx in range(len(records) - 1, -1, -1):
        if is_user_turn_start(records[idx]):
            found += 1
            if found == tail_turns:
                return idx
    return 0


def compact_native_tail_records(
    records: list[dict[str, Any]],
    parent_uuid: str | None,
    args: argparse.Namespace,
    state: dict[str, int],
) -> list[dict[str, Any]]:
    tail_args = SimpleNamespace(
        max_tool_output_chars=args.max_tail_tool_output_chars,
        max_file_history_entries=args.max_tail_file_history_entries,
        questions=question_ids(records),
    )
    tail_state = {
        "thinking_blocks_removed": 0,
        "tool_outputs_truncated": 0,
        "local_command_truncated": 0,
        "message_usage_compacted": 0,
        "file_history_snapshots_compacted": 0,
    }

    compacted: list[dict[str, Any]] = []
    tail_ids = {r["uuid"] for r in records if r.get("uuid")}
    for obj in records:
        row = compact_native_record(obj, tail_args, tail_state)
        if row.get("uuid") and row.get("parentUuid") not in tail_ids and row.get("subtype") != "compact_boundary":
            if parent_uuid:
                row["parentUuid"] = parent_uuid
                state["safe_tail_parent_rewritten"] += 1
            else:
                row.pop("parentUuid", None)
        compacted.append(row)

    state["safe_tail_thinking_blocks_removed"] = tail_state["thinking_blocks_removed"]
    state["safe_tail_tool_outputs_truncated"] = tail_state["tool_outputs_truncated"]
    state["safe_tail_local_command_truncated"] = tail_state["local_command_truncated"]
    state["safe_tail_message_usage_compacted"] = tail_state["message_usage_compacted"]
    return compacted


def question_ids(records: list[dict]) -> set[str]:
    return {
        block["id"] for record in records if record.get("type") == "assistant"
        if isinstance(record["message"].get("content"), list)
        for block in record["message"]["content"] if isinstance(block, dict)
        and block.get("type") == "tool_use" and block.get("name") == "AskUserQuestion"
    }


def compact_chat_records(
    records: list[dict[str, Any]],
    session_records: list[dict[str, Any]],
    source: pathlib.Path,
    state: dict[str, int],
    roots: dict[str, str],
) -> list[dict[str, Any]]:
    compacted: list[dict[str, Any]] = []
    session_defaults = detect_session_defaults(session_records, source)
    custom_title = latest_custom_title_record(session_records)
    if custom_title is not None:
        kept_title: dict[str, Any] = {"type": "custom-title", "customTitle": custom_title["customTitle"]}
        session_id = custom_title.get("sessionId")
        if isinstance(session_id, str) and session_id:
            kept_title["sessionId"] = session_id
        elif session_defaults.get("sessionId"):
            kept_title["sessionId"] = session_defaults["sessionId"]
        compacted.append(kept_title)
        state["kept_custom_title"] += 1

    last_kept_uuids: dict[str, str] = {}
    # Interactive questions are dialogue, even though Claude stores answers
    # in tool results. Keep the original pair instead of inventing a user turn.
    questions = question_ids(session_records)

    for obj in records:
        item_type = obj.get("type")
        if item_type == "attachment":
            obj = queued_prompt(obj)
            if obj is None:
                continue
            item_type = "user"
        if item_type not in ("user", "assistant"):
            continue

        message = obj["message"]
        role = message["role"]
        raw_content = message.get("content")
        resume_content, text = dialogue_content(raw_content)
        if questions and isinstance(raw_content, list):
            resume_content = [block for block in raw_content if isinstance(block, dict) and (
                block.get("type") == "text" or block.get("id") in questions
                or block.get("tool_use_id") in questions
            )]
        if role == "user" and not text and has_media(raw_content) and is_user_turn_start(obj):
            # Retain the user's place in the exchange, not the embedded file.
            resume_content = "[Media omitted by Session Survivor]"
        if not resume_content:
            state["dropped_non_text"] += 1
            continue

        if is_meta_noise(obj, text):
            state["dropped_meta_noise"] += 1
            continue

        compact_summary = is_continuation_summary(obj, text)

        timestamp = obj.get("timestamp")
        if not isinstance(timestamp, str) or not timestamp:
            timestamp = "1970-01-01T00:00:00.000Z"
            state["synthetic_timestamp_assigned"] += 1

        message_uuid = obj["uuid"]
        root = roots.get(message_uuid, message_uuid)

        row: dict[str, Any] = {
            "type": item_type,
            "timestamp": timestamp,
            "uuid": message_uuid,
            "message": {
                "role": role,
                "content": resume_content,
            },
        }
        if role == "assistant":
            model = message.get("model")
            if isinstance(model, str) and model:
                row["message"]["model"] = model
        if compact_summary:
            row["isCompactSummary"] = True
            row["isVisibleInTranscriptOnly"] = True
        row.update(chat_envelope_fields(obj, session_defaults))
        # Reconnect within the selected chain only. restore_checkpoint
        # attaches the active summary to its own boundary.
        if root in last_kept_uuids:
            row["parentUuid"] = last_kept_uuids[root]
        else:
            row.pop("parentUuid", None)
        last_kept_uuids[root] = message_uuid

        compacted.append(row)
        state["kept_chat_records"] += 1

    return compacted


def main() -> int:
    args = parse_args()
    if args.safe_tail_turns < 0:
        raise SystemExit("safe-tail-turns must be >= 0.")
    if args.max_tail_tool_output_chars < 80:
        raise SystemExit("max-tail-tool-output-chars must be >= 80.")
    if args.max_tail_file_history_entries < 1:
        raise SystemExit("max-tail-file-history-entries must be >= 1.")

    source = pathlib.Path(args.session).expanduser().resolve()
    if not source.exists():
        raise SystemExit(f"Session file not found: {source}")

    output_root = pathlib.Path(args.output_root).expanduser().resolve()
    rel = relative_output_path(source)
    original_copy = output_root / "original" / rel
    compacted_copy = output_root / "compacted" / rel
    report_path = output_root / "reports" / rel.with_suffix(".report.json")
    manifest_path = output_root / "manifests" / rel.with_suffix(".manifest.json")

    original_bytes = source.read_bytes()
    original_sha256 = hashlib.sha256(original_bytes).hexdigest()
    records = [json.loads(line) for line in original_bytes.splitlines()]
    original_lines = len(records)
    validate_claude_records(records, require_complete=False)

    state = {
        "kept_chat_records": 0,
        "kept_custom_title": 0,
        "kept_agent_settings": 0,
        "dropped_non_chat_type": 0,
        "dropped_non_text": 0,
        "dropped_meta_noise": 0,
        "synthetic_timestamp_assigned": 0,
        "kept_safe_tail_turns": 0,
        "kept_safe_tail_records": 0,
        "safe_tail_custom_title_dropped": 0,
        "safe_tail_parent_rewritten": 0,
        "safe_tail_thinking_blocks_removed": 0,
        "safe_tail_tool_outputs_truncated": 0,
        "safe_tail_local_command_truncated": 0,
        "safe_tail_message_usage_compacted": 0,
        "safe_tail_file_history_snapshots_compacted": 0,
        "dropped_inactive_branch_records": 0,
        "assistant_models_backfilled": 0,
    }
    records = active_branch_records(records, state)
    validate_claude_records(records)
    selected_count = len(records)
    records = prepare_history(records)
    roots = conversation_roots(records)
    leaf = next(row for row in reversed(records) if row.get("type") in ("user", "assistant") and not row.get("isSidechain"))
    current_root = roots[leaf["uuid"]]
    current_records = [row for row in records if roots.get(row.get("uuid")) == current_root]
    check_finished(current_records)
    # Claude applies the last boundary in file order, even if the newest
    # dialogue belongs to a different, interleaved conversation root.
    boundary = next((row for row in reversed(records)
                     if row.get("type") == "system" and row.get("subtype") == "compact_boundary"), None)
    current_tail_start = safe_tail_start_index(current_records, args.safe_tail_turns)
    tail_start = (next(idx for idx, row in enumerate(records) if row is current_records[current_tail_start])
                  if current_tail_start < len(current_records)
                  else next(idx for idx, row in enumerate(records) if row is leaf) + 1)
    support = state.pop("_post_leaf_support")
    if any(row.get("uuid") in support for row in records[:tail_start]):
        raise ValueError("Native post-leaf support precedes the requested tail; use a larger native tail.")
    old_records = [row for idx, row in enumerate(records)
                   if idx < tail_start or (row.get("uuid") and roots[row["uuid"]] != current_root)]
    tail_records = [row for row in records[tail_start:]
                    if row.get("uuid") and roots[row["uuid"]] == current_root]
    state["kept_safe_tail_turns"] = min(args.safe_tail_turns, sum(1 for obj in current_records if is_user_turn_start(obj)))

    chat_rows = compact_chat_records(old_records, records, source, state, roots)
    tail_parent_uuid = next((row["uuid"] for row in reversed(chat_rows)
                             if row.get("uuid") and roots.get(row["uuid"]) == current_root), None)
    safe_tail = compact_native_tail_records(tail_records, tail_parent_uuid, args, state)
    state["kept_safe_tail_records"] = len(safe_tail)
    kept = {row["uuid"]: row for row in chat_rows + safe_tail if row.get("uuid")}
    history_ids = set(kept)
    if boundary:
        carried = restore_checkpoint(records, boundary, kept)
        history_ids = carried | {r["uuid"] for r in records[records.index(boundary):] if r.get("uuid") in kept}
    latest = {row["type"]: row for row in records if row["type"] in SESSION_STATE}
    state["safe_tail_custom_title_dropped"] = sum(row["type"] == "custom-title" for row in records[tail_start:])
    compacted = [row for row in chat_rows if not row.get("uuid")]
    history_stats = {"file_history_snapshots_compacted": 0}
    # Keep physical order even when archived dialogue is interleaved with the native tail.
    for source_row in records:
        if source_row.get("type") == "agent-setting":
            compacted.append(source_row)
            state["kept_agent_settings"] += 1
            continue
        kind = source_row["type"]
        if kind in FILE_HISTORY:
            if source_row.get("messageId") not in history_ids:
                continue
            if kind == "file-history-delta":
                if source_row.get("snapshotMessageId") in history_ids:
                    compacted.append(source_row)
            else:
                snapshot = compact_file_history_snapshot(source_row.get("snapshot"), args.max_tail_file_history_entries, history_stats)
                compacted.append(dict(source_row, snapshot=snapshot))
            continue
        if kind in SESSION_STATE:
            if source_row is latest[kind]:
                compacted.append(source_row)
            continue
        # Preserve independent records not understood by this version, in order.
        if not source_row.get("uuid") and kind != "custom-title":
            compacted.append(source_row)
            continue
        row = kept.get(source_row.get("uuid"))
        if row is not None:
            compacted.append(row)
    state["safe_tail_file_history_snapshots_compacted"] = history_stats["file_history_snapshots_compacted"]
    state["dropped_non_chat_type"] = (selected_count - len(compacted) - state["dropped_non_text"]
                                      - state["dropped_meta_noise"])
    state["assistant_models_backfilled"] = backfill_assistant_models(compacted, records)
    validate_claude_records(compacted)
    warnings: list[str] = []

    compacted_bytes = b"".join(
        (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        for row in compacted
    )
    compacted_validation = validate_jsonl_bytes(compacted_bytes)
    compacted_sha256 = hashlib.sha256(compacted_bytes).hexdigest()
    generated_at = compacted[-1].get("timestamp") if compacted else None

    report = {
        "source": str(source),
        "original_copy": str(original_copy),
        "compacted_copy": str(compacted_copy),
        "original_sha256": original_sha256,
        "compacted_sha256": compacted_sha256,
        "original_bytes": len(original_bytes),
        "compacted_bytes": len(compacted_bytes),
        "bytes_saved": len(original_bytes) - len(compacted_bytes),
        "original_lines": original_lines,
        "compacted_lines": compacted_validation["line_count"],
        "report_path": str(report_path),
        "manifest_path": str(manifest_path),
        "changes": state,
        "warnings": warnings,
        "policy": {
            "profile": "claude-chat-resume",
            "safe_tail_turns": state["kept_safe_tail_turns"],
            "max_tail_tool_output_chars": args.max_tail_tool_output_chars,
            "max_tail_file_history_entries": args.max_tail_file_history_entries,
            "required_resume_identity": "uuid",
            "meta_noise_filter": True,
            "safe_tail_kept_record_types": "native Claude records after tail start, safe-compacted",
        },
    }

    publish_candidate(report, output_root, original_bytes, compacted_bytes, generated_at)

    if args.show_summary:
        print(
            json.dumps(
                {
                    "source": str(source),
                    "bytes_saved": report["bytes_saved"],
                    "changes": state,
                    "warnings": warnings,
                    "report_path": str(report_path),
                    "manifest_path": str(manifest_path),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
