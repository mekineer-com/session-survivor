#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import sys
from collections.abc import Iterable
from itertools import chain
from typing import Any

from artifact_publish import OUTPUTS, publish_candidate, validate_jsonl_bytes
from codex_safety import codex_history_mode, core_format_warnings, display_index_id, validate_paginated
from lineage import describe_lineage


SESSION_ROOT = pathlib.Path(os.environ.get("CODEX_HOME", pathlib.Path.home() / ".codex")) / "sessions"
DEFAULT_OUTPUT_ROOT = OUTPUTS / "codex-chat-resume-hybrid-safe-tail"
PATCH_PLACEHOLDER = "[Compacted tool input"
OUTPUT_PLACEHOLDER = "[Tool output"
REASONING_PLACEHOLDER = "[Compacted agent reasoning"
MAX_PRE_BOUNDARY_HEADER_BYTES = 512_000
MAX_PRE_BOUNDARY_HEADER_RECORDS = 128


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Create a Codex hybrid chat-resume copy: keep conversation text "
            "for old turns and preserve a native safe tail for continuity."
        )
    )
    parser.add_argument("session", nargs="?", help="Path to a Codex rollout JSONL file.")
    parser.add_argument(
        "--latest",
        action="store_true",
        help="Use the latest rollout under CODEX_HOME/sessions (default ~/.codex/sessions).",
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for original/compacted/report outputs.",
    )
    tail = parser.add_mutually_exclusive_group()
    tail.add_argument(
        "--safe-tail-turns",
        type=int,
        default=1,
        help="Keep this many most recent turns in native safe-compacted Codex schema.",
    )
    tail.add_argument(
        "--keep-current-span",
        action="store_true",
        help="Keep the latest checkpoint turn and all later records verbatim, or the whole file if none.",
    )
    parser.add_argument(
        "--max-tool-input-chars",
        type=int,
        default=400,
        help="Keep at most this many chars of bulky function/custom tool inputs in safe tail.",
    )
    parser.add_argument(
        "--max-reasoning-chars",
        type=int,
        default=240,
        help="Keep at most this many chars of agent reasoning text in safe tail.",
    )
    parser.add_argument(
        "--show-summary",
        action="store_true",
        help="Print only a compact summary JSON to stdout.",
    )
    parser.add_argument(
        "--show-lineage",
        action="store_true",
        help="Show provenance markers written by the retired Codex cleaner and exit.",
    )
    return parser.parse_args()


def latest_session(root: pathlib.Path) -> pathlib.Path:
    files = sorted(root.rglob("rollout-*.jsonl"))
    if not files:
        raise SystemExit(f"No rollout JSONL files found under {root}")
    return max(files, key=lambda p: p.stat().st_mtime)


def shorten(text: str, max_chars: int, label: str) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    kept = text[:max_chars].rstrip()
    compacted = f"{kept}\n... {label}; original length={len(text)} chars]"
    return compacted, True


def remove_text(text: str, label: str) -> str:
    return f"{label} compacted to marker; original length={len(text)} chars]"


def compact_record(obj: dict, args: argparse.Namespace, state: dict[str, int]) -> dict:
    """Keep dialogue and encrypted reasoning intact when trimming the recent tail."""
    payload = obj.get("payload")
    if not isinstance(payload, dict):
        return obj
    payload = payload.copy()
    kind = (obj.get("type"), payload.get("type"))
    if kind in (("response_item", "function_call_output"), ("response_item", "custom_tool_call_output")):
        output = payload.get("output")
        if isinstance(output, str):
            payload["output"] = remove_text(output, OUTPUT_PLACEHOLDER)
            state["tool_outputs_truncated"] += 1
    elif kind == ("response_item", "custom_tool_call"):
        tool_input = payload.get("input")
        if isinstance(tool_input, str):
            tool_input, changed = shorten(tool_input, args.max_tool_input_chars, PATCH_PLACEHOLDER)
            payload["input"] = tool_input
            if changed:
                state["tool_inputs_truncated"] += 1
    elif kind == ("event_msg", "token_count"):
        payload.pop("rate_limits", None)
    elif kind == ("event_msg", "agent_reasoning"):
        text = payload.get("text")
        if isinstance(text, str):
            text, changed = shorten(text, args.max_reasoning_chars, REASONING_PLACEHOLDER)
            payload["text"] = text
            if changed:
                state["agent_reasoning_truncated"] += 1
    elif kind == ("event_msg", "exec_command_end"):
        for field in ("aggregated_output", "stdout", "stderr", "formatted_output"):
            value = payload.get(field)
            if isinstance(value, str) and value:
                payload[field] = remove_text(value, OUTPUT_PLACEHOLDER)
                state["tool_outputs_truncated"] += 1
    else:
        return obj
    return dict(obj, payload=payload)


def relative_output_path(path: pathlib.Path) -> pathlib.Path:
    try:
        return path.resolve().relative_to(SESSION_ROOT.resolve())
    except Exception:
        return pathlib.Path(path.name)


def is_meta_noise(text: str) -> bool:
    s = text.strip()
    if not s:
        return True
    if s.startswith("<subagent_notification>"):
        return True
    if s.startswith("{\"agent_id\":"):
        return True
    if s.startswith("\"status\":{\"completed\":"):
        return True
    return False


def is_bootstrap_noise(role: str, text: str) -> bool:
    if role != "user":
        return False
    s = text.strip()
    if not s:
        return False
    if s.startswith("[Compacted duplicate AGENTS instructions."):
        return True
    if rewind_context(s):
        return True
    if "[Compacted duplicate AGENTS instructions." in s and "<environment_context>" in s:
        return True
    return False


def _extract_entry_text(entry: dict[str, Any]) -> str:
    for key in ("text", "input_text", "output_text"):
        value = entry.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def message_text_parts(content: Any) -> Iterable[str]:
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for item in content:
            if isinstance(item, dict):
                yield _extract_entry_text(item)


def extract_message_text(content: Any) -> str:
    return "\n\n".join(part.strip() for part in message_text_parts(content) if part.strip())


def preserve_compacted_replacement_history(obj: dict[str, Any]) -> dict[str, Any]:
    payload = obj.get("payload")
    if not isinstance(payload, dict):
        return obj
    history = payload.get("replacement_history")
    if not isinstance(history, list):
        return obj
    metadata = payload.get("replacement_history_metadata")
    if metadata is not None and (
        not isinstance(metadata, list) or len(metadata) != len(history)
    ):
        raise ValueError("replacement_history_metadata must match replacement_history")

    return obj


def turn_boundary_type(obj: dict[str, Any]) -> str:
    """Return boundary event type that shapes turn timeline, else empty string."""
    if obj.get("type") != "event_msg":
        return ""
    ptype = obj.get("payload", {}).get("type", "")
    if ptype in ("task_started", "task_complete", "turn_aborted"):
        return ptype
    return ""


def rewind_context(content: Any) -> bool:
    """Codex excludes complete context fragments, not plain headings or open tags."""
    if isinstance(content, list):
        return any(rewind_context(_extract_entry_text(part)) for part in content if isinstance(part, dict))
    text = extract_message_text(content).lower()
    return any(text.startswith(start) and text.endswith(end) for start, end in (
        ("# agents.md instructions", "</instructions>"),
        ("<skill>", "</skill>"),
        ("<environment_context>", "</environment_context>"),
        ("<user_shell_command>", "</user_shell_command>"),
        ("<turn_aborted>", "</turn_aborted>"),
        ("<subagent_notification>", "</subagent_notification>"),
    ))


LEGACY_DISPLAY_EVENTS = ("user_message", "agent_message", "entered_review_mode", "exited_review_mode")


def display_item_types(paginated: bool) -> tuple[str, ...]:
    # Legacy uses events for messages and reviews, but plans are completed items in both modes.
    if not paginated:
        return ("Plan",)
    return ("UserMessage", "AgentMessage", "ContextCompaction", "Plan", "EnteredReviewMode", "ExitedReviewMode")


def is_display_item(row: dict[str, Any], *, paginated: bool = True) -> bool:
    if row["type"] != "event_msg":
        return False
    payload = row["payload"]
    if payload.get("type") == "item_completed":
        return payload.get("item", {}).get("type") in display_item_types(paginated)
    return not paginated and payload.get("type") in LEGACY_DISPLAY_EVENTS


def is_thread_settings(row: dict[str, Any]) -> bool:
    return row["type"] == "event_msg" and row["payload"].get("type") == "thread_settings_applied"


def dialogue_rows(turn: list[dict[str, Any]], *, paginated: bool = False) -> list[dict[str, Any]]:
    """The same dialogue must be available to the summary writer and to v3."""
    visible = set()
    compacted = False
    has_dialogue = False
    for row in turn:
        if row["type"] != "event_msg":
            continue
        event = row["payload"]
        item = event.get("item", {})
        if event["type"] == "user_message":
            visible.add(event["message"])
        elif item.get("type") == "UserMessage":
            visible.add("".join(message_text_parts(item.get("content"))))
        elif event["type"] == "context_compacted" or item.get("type") == "ContextCompaction":
            compacted = True
        elif event["type"] == "agent_message" or item.get("type") == "AgentMessage":
            has_dialogue = True

    kept = []
    for row in turn:
        payload = row["payload"]
        if is_display_item(row, paginated=paginated):
            kept.append(row)
        elif row["type"] == "session_meta" or (row["type"] == "event_msg" and payload["type"] in {
            "task_started", "task_complete", "turn_aborted", "user_message", "agent_message", "context_compacted",
        }):
            kept.append(row)
        elif row["type"] == "response_item" and payload.get("type") == "message":
            metadata = row.get("metadata") or {}
            if metadata.get("compaction_output"):
                continue
            role = payload.get("role")
            if role == "user":
                parts = list(message_text_parts(payload.get("content")))
                # Native origin distinguishes a paste from identically worded setup.
                origin = payload.get("internal_chat_message_metadata_passthrough") or {}
                kinds = origin.get("content_item_kinds") or []
                if kinds and all(k in {"agents_md.instructions", "environments.environment_context"} for k in kinds):
                    continue
                if (parts and "user.text" not in kinds and metadata.get("user_input_order") is None
                        and "".join(parts) not in visible
                        and all(is_bootstrap_noise(role, p) for p in parts)):
                    continue
                has_dialogue = True
            elif role != "assistant":
                continue
            kept.append(row)
    if compacted and not (visible or has_dialogue):
        return [row for row in kept if row["type"] != "response_item"]
    return kept


def prompt_offsets(turn: list[dict[str, Any]]) -> list[int]:
    return [i for i, row in enumerate(turn)
            if row.get("type") == "response_item" and row["payload"].get("type") == "message"
            and row["payload"].get("role") == "user" and not rewind_context(row["payload"].get("content"))]


def user_message_offsets(turn: list[dict[str, Any]]) -> list[int]:
    """Count a prompt and its display event once, even when a turn contains follow-ups."""
    prompts, display = prompt_offsets(turn), []
    for i, row in enumerate(turn):
        match row:
            case {"type": "event_msg", "payload": {"type": "user_message"} as event}:
                content = event.get("message")
            case {"type": "event_msg", "payload": {"type": "item_completed", "item": {"type": "UserMessage"} as item}}:
                content = item.get("content")
            case _:
                continue
        if not rewind_context(content):
            display.append(i)
    if not display:
        return prompts
    if len(display) != len(prompts):
        raise SystemExit("Ambiguous rewind: prompt and display counts differ. Keep the original session.")
    return [min(pair) for pair in zip(prompts, display)]


def trim_rewind_context(turns: list[list[dict[str, Any]]]) -> None:
    """Codex also rolls back hidden context immediately preceding the withdrawn prompt."""
    while turns:
        turn = turns[-1]
        trimmed = False
        for i in range(len(turn) - 1, -1, -1):
            row = turn[i]
            if row.get("type") == "compacted" or row.get("payload", {}).get("type") == "context_compacted":
                return
            if row.get("type") != "response_item":
                continue
            payload = row["payload"]
            if payload.get("role") != "user" or not rewind_context(payload.get("content")):
                return
            del turn[i]
            trimmed = True
        if not trimmed:
            return
        turns.pop()


def turn_start_timestamp(turn: list[dict[str, Any]]) -> str | None:
    return next((r.get("timestamp") for r in turn if turn_boundary_type(r) == "task_started"), None)


def split_session_objects(
    records: Iterable[dict[str, Any]], *, apply_rewinds: bool
) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]], int, dict[str | None, dict[str, Any]]]:
    """Resolve counted undos on native turns, before filtering can change what they count."""
    header: list[dict[str, Any]] = []
    turns: list[list[dict[str, Any]]] = []
    withdrawn = 0
    last_state = {}
    restored_contexts = set()
    for obj in records:
        event = obj.get("payload", {}) if obj.get("type") == "event_msg" else {}
        if obj.get("type") == "turn_context" or is_thread_settings(obj):
            # Preserve their relative order if the turn itself is withdrawn.
            key = (obj["type"], event.get("thread_id"))
            last_state.pop(key, None)
            last_state[key] = obj
        if apply_rewinds and event.get("type") == "thread_rolled_back":
            count = event.get("num_turns")
            if type(count) is not int or count < 1:
                raise SystemExit("Invalid rewind count; no cleanup candidate written.")
            withdrawn += count
            at_first_prompt = False
            while count:
                if not turns:
                    raise SystemExit("Rewind exceeds recorded user turns; no cleanup candidate written.")
                turn = turns.pop()
                offsets = user_message_offsets(turn)
                if count >= len(offsets):
                    count -= len(offsets)
                    if not count and not any(prompt_offsets(t) for t in turns):
                        # An initial shell command is a turn, but not a counted prompt.
                        at_first_prompt = True
                        prior = turns[-1] if turns else header
                        # Settings can precede turn_context. Appending them later breaks ordinal order.
                        prior.extend(row for row in turn[:offsets[0]]
                                     if row["type"] != "event_msg" or is_thread_settings(row))
                    continue
                # The undo stops mid-turn. Keep its earlier messages but not the withdrawn answer.
                kept = turn[:offsets[-count]]
                for row in turn[offsets[-count]:]:
                    if is_thread_settings(row) or row["type"] == "turn_context":
                        kept.append(row)
                        if row["type"] == "turn_context":
                            restored_contexts.add(id(row))
                    elif turn_boundary_type(row) == "task_complete":
                        kept.append(dict(row, payload=dict(row["payload"], last_agent_message=None)))
                turns.append(kept)
                break
            if not at_first_prompt:
                trim_rewind_context(turns)
            # Rewind withdraws dialogue, not settings. Restore them before any
            # later turns so paginated records stay in their original order.
            for latest in last_state.values():
                if not any(row is latest for row in chain(header, chain.from_iterable(reversed(turns)))):
                    (turns[-1] if turns else header).append(latest)
                    if latest["type"] == "turn_context":
                        restored_contexts.add(id(latest))
            continue
        if event.get("type") == "task_started":
            # Codex writes the review entry before its task_started. It belongs
            # to the review even when v3 summarizes the preceding exchange.
            prior = turns[-1] if turns else header
            last = prior[-1]["payload"] if prior and prior[-1]["type"] == "event_msg" else {}
            review = (last.get("type") == "entered_review_mode" or
                      (last.get("type") == "item_completed" and last.get("item", {}).get("type") == "EnteredReviewMode"))
            turns.append([prior.pop()] if review else [])
        (turns[-1] if turns else header).append(obj)
    if restored_contexts:
        # A subsequent turn can supersede the context rescued from an undo.
        restored_contexts.discard(id(last_state[("turn_context", None)]))
        for rows in chain([header], turns):
            rows[:] = [r for r in rows if id(r) not in restored_contexts]
    settings = {thread_id: row for (kind, thread_id), row in last_state.items() if kind == "event_msg"}
    return header, turns, withdrawn, settings


def pre_boundary_payload_rows(header: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [obj for obj in header if obj.get("type") != "session_meta"]


def closing_task_complete(turn: list[dict[str, Any]], state: dict[str, int]) -> dict[str, Any]:
    started = next((obj for obj in turn if turn_boundary_type(obj) == "task_started"), None)
    if started is None:
        raise ValueError("Cannot close turn without task_started.")
    payload = started.get("payload", {})
    turn_id = payload.get("turn_id") if isinstance(payload, dict) else None
    if not isinstance(turn_id, str) or not turn_id:
        raise ValueError("Cannot close turn without task_started turn_id.")

    timestamp = next(
        (
            obj.get("timestamp")
            for obj in reversed(turn)
            if isinstance(obj.get("timestamp"), str) and obj.get("timestamp")
        ),
        "1970-01-01T00:00:00.000Z",
    )
    state["synthetic_old_task_complete"] += 1
    return {
        "type": "event_msg",
        "timestamp": timestamp,
        "payload": {
            "type": "task_complete",
            "turn_id": turn_id,
            "last_agent_message": None,
        },
    }


def compact_chat_records(
    records: list[dict[str, Any]],
    state: dict[str, int],
    *,
    paginated: bool = False,
    keep_setup: bool = False,
) -> list[dict[str, Any]]:
    compacted: list[dict[str, Any]] = []
    for obj in records:
        boundary = turn_boundary_type(obj)
        if boundary == "turn_aborted":
            if paginated:
                compacted.append(obj)
                state["kept_old_boundary_events"] += 1
                continue
            state["dropped_old_boundary_events"] += 1
            continue
        if boundary in {"task_started", "task_complete"} or (
            obj.get("type") == "event_msg" and obj.get("payload", {}).get("type") == "context_compacted"
        ):
            if not paginated and boundary == "task_complete" and isinstance(obj.get("payload"), dict) and "error" in obj["payload"]:
                obj = dict(obj)
                obj["payload"] = dict(obj["payload"])
                obj["payload"].pop("error")
                state["dropped_old_task_complete_errors"] += 1
            # Preserve turn boundaries so resume can retain chronological
            # structure in older compacted history.
            compacted.append(obj)
            state["kept_old_boundary_events"] += 1
            continue

        # Preserve compacted records here; old-history anchor policy is applied
        # once across header + all old turns so "latest" means latest globally.
        if obj.get("type") == "compacted":
            compacted.append(obj)
            continue

        payload = obj.get("payload")
        if is_thread_settings(obj):
            compacted.append(obj)
            continue
        # Codex needs the setup and its matching state in order, or it resends tools on resume.
        if keep_setup and obj.get("type") in {"world_state", "turn_context"}:
            compacted.append(obj)
            continue
        if is_display_item(obj, paginated=paginated):
            compacted.append(obj)
            state["kept_old_display_events"] += 1
            if payload["type"] == "user_message":
                state["kept_old_user_message_events"] += 1
            continue

        if obj.get("type") != "response_item":
            state["dropped_non_response_item"] += 1
            continue

        if not isinstance(payload, dict):
            state["dropped_non_message"] += 1
            continue
        if keep_setup and (payload.get("role") == "developer" or payload.get("type") == "configuration_update"):
            compacted.append(obj)
            continue
        if payload.get("type") != "message":
            state["dropped_non_message"] += 1
            continue

        role = str(payload.get("role") or "").strip()
        if role not in {"user", "assistant"}:
            state["dropped_non_chat_role"] += 1
            continue

        # Summary export reads response items, not display events. Keep both independently.
        compacted.append(obj)
        state["kept_chat_records"] += 1

    return compacted


def current_span_start(records: Iterable[dict[str, Any]], paginated: bool) -> int:
    """Match Codex select_input_compaction, keeping the checkpoint's entire turn."""
    turn = -1
    start = 0
    for row in records:
        if turn_boundary_type(row) == "task_started":
            turn += 1
        elif row.get("type") == "event_msg" and row["payload"].get("type") == "thread_rolled_back":
            return 0  # A rewind can invalidate the checkpoint or hide earlier dialogue.
        elif row.get("type") == "compacted":
            payload = row["payload"]
            usable = (
                isinstance(payload.get("replacement_history"), list)
                and payload.get("window_number") is not None
                and (paginated or payload.get("resume_metadata") is not None)
            )
            start = max(0, turn) if usable else 0
    return start


def apply_old_compacted_anchor_policy(
    rows: list[dict[str, Any]],
    state: dict[str, int],
    *,
    keep_latest: bool = True,
) -> list[dict[str, Any]]:
    """Apply compacted-anchor policy across all old-history rows."""
    last_compacted_index = None
    for idx, obj in enumerate(rows):
        if obj.get("type") == "compacted":
            last_compacted_index = idx

    filtered: list[dict[str, Any]] = []
    for idx, obj in enumerate(rows):
        if obj.get("type") != "compacted":
            filtered.append(obj)
            continue
        if keep_latest and idx == last_compacted_index:
            filtered.append(preserve_compacted_replacement_history(obj))
            state["kept_compacted_anchor"] += 1
        else:
            append_compacted_anchor(filtered, strip_compacted_replacement_history(obj, state), state)
    return filtered


def append_compacted_anchor(
    rows: list[dict[str, Any]],
    obj: dict[str, Any],
    state: dict[str, int],
) -> None:
    payload = obj.get("payload")
    message = payload.get("message") if isinstance(payload, dict) else None
    if isinstance(message, str) and message.strip():
        rows.append(obj)
        state["kept_compacted_anchor"] += 1
        return
    state["dropped_empty_compacted_anchor"] += 1


def strip_compacted_replacement_history(obj: dict[str, Any], state: dict[str, int]) -> dict[str, Any]:
    payload = obj.get("payload")
    if not isinstance(payload, dict) or "replacement_history" not in payload:
        return obj
    new_payload = dict(payload)
    new_payload.pop("replacement_history", None)
    new_payload.pop("replacement_history_metadata", None)
    new_obj = dict(obj)
    new_obj["payload"] = new_payload
    state["stripped_compacted_replacement_history"] += 1
    return new_obj


def compact_old_turn(
    turn: list[dict[str, Any]],
    state: dict[str, int],
    *,
    paginated: bool = False,
    keep_setup: bool = False,
) -> list[dict[str, Any]]:
    rows = compact_chat_records(turn, state, paginated=paginated, keep_setup=keep_setup)
    if paginated:
        return rows
    if not any(turn_boundary_type(obj) == "task_complete" for obj in turn):
        rows.append(closing_task_complete(turn, state))

    events = {obj["payload"].get("type") for obj in rows if obj.get("type") == "event_msg"}
    # Plan is the only legacy completion we keep. Don't replay its raw markup as a second reply.
    has_reply = "agent_message" in events or "item_completed" in events
    if "user_message" in events and has_reply:
        return rows

    # Only guess what is human dialogue when reconstructing missing legacy events.
    messages = []
    for obj in rows:
        if obj.get("type") != "response_item" or obj["payload"].get("role") not in {"user", "assistant"}:
            continue
        payload = obj["payload"]
        text = extract_message_text(payload.get("content"))
        if is_bootstrap_noise(payload["role"], text) or (text and is_meta_noise(text)):
            continue
        messages.append(obj)
    user = next((obj for obj in messages if obj["payload"].get("role") == "user"), None)
    assistants = [obj for obj in messages if obj["payload"].get("role") == "assistant"]
    agent = next(
        (obj for obj in reversed(assistants) if obj["payload"].get("phase") == "final_answer"),
        assistants[-1] if assistants else None,
    )

    existing_user_event = "user_message" in events
    if user is not None and not existing_user_event:
        payload = user["payload"]
        event = {
            "type": "event_msg",
            "timestamp": user.get("timestamp"),
            "payload": {"type": "user_message", "message": extract_message_text(payload.get("content"))},
        }
        start_index = next((i for i, obj in enumerate(rows) if turn_boundary_type(obj) == "task_started"), -1)
        rows.insert(start_index + 1, event)
        state["synthetic_old_user_message_events"] += 1

    had_user_input = user is not None or existing_user_event
    compaction_only = not had_user_input and any(
        obj.get("type") == "compacted" or (
            obj.get("type") == "event_msg" and obj.get("payload", {}).get("type") == "context_compacted"
        ) for obj in turn
    )
    if agent is not None and not compaction_only and not has_reply:
        payload = agent["payload"]
        event = {
            "type": "event_msg",
            "timestamp": agent.get("timestamp"),
            "payload": {
                "type": "agent_message",
                "message": extract_message_text(payload.get("content")),
                "phase": payload.get("phase"),
            },
        }
        complete_index = next(
            (i for i, obj in enumerate(rows) if turn_boundary_type(obj) == "task_complete"),
            len(rows),
        )
        rows.insert(complete_index, event)
        state["synthetic_old_agent_message_events"] += 1
    return rows


def main() -> int:
    args = parse_args()
    if args.safe_tail_turns < 1:
        raise SystemExit("safe-tail-turns must be >= 1.")
    if args.max_tool_input_chars < 40:
        raise SystemExit("max-tool-input-chars must be >= 40.")
    if args.max_reasoning_chars < 40:
        raise SystemExit("max-reasoning-chars must be >= 40.")
    if args.latest and args.session:
        raise SystemExit("Use either --latest or a session path, not both.")

    if args.latest:
        source = latest_session(SESSION_ROOT)
    elif args.session:
        source = pathlib.Path(args.session).expanduser().resolve()
    else:
        raise SystemExit("Provide a session path or use --latest")

    if not source.exists():
        raise SystemExit(f"Session file not found: {source}")

    if args.show_lineage:
        print(json.dumps(describe_lineage(source), indent=2, ensure_ascii=False))
        return 0

    output_root = pathlib.Path(args.output_root).expanduser().resolve()
    rel = relative_output_path(source)
    original_copy = output_root / "original" / rel
    compacted_copy = output_root / "compacted" / rel
    report_path = output_root / "reports" / rel.with_suffix(".report.json")
    manifest_path = output_root / "manifests" / rel.with_suffix(".manifest.json")
    if source in {original_copy, compacted_copy, report_path, manifest_path}:
        raise SystemExit("Output path would overwrite the source; use a different --output-root.")

    original_bytes = source.read_bytes()
    original_sha256 = hashlib.sha256(original_bytes).hexdigest()
    lines = original_bytes.splitlines(keepends=True)
    records = [json.loads(line) for line in lines]
    original_lines = len(records)
    if not args.keep_current_span:
        del lines

    state = {
        "kept_chat_records": 0,
        "kept_header_records": 0,
        "kept_compacted_anchor": 0,
        "dropped_empty_compacted_anchor": 0,
        "stripped_compacted_replacement_history": 0,
        "kept_old_boundary_events": 0,
        "kept_safe_tail_turns": 0,
        "kept_safe_tail_records": 0,
        "chat_compacted_old_turns": 0,
        "dropped_non_response_item": 0,
        "dropped_non_message": 0,
        "dropped_non_chat_role": 0,
        "dropped_old_boundary_events": 0,
        "dropped_old_task_complete_errors": 0,
        "synthetic_old_task_complete": 0,
        "synthetic_old_user_message_events": 0,
        "synthetic_old_agent_message_events": 0,
        "kept_old_display_events": 0,
        "kept_old_user_message_events": 0,
    }

    format_warnings = core_format_warnings(records)
    if format_warnings:
        raise SystemExit("Input session format drift: " + " | ".join(format_warnings))

    meta = next((obj["payload"] for obj in records if obj.get("type") == "session_meta"), {})
    history_mode = codex_history_mode(records)
    paginated = history_mode == "paginated"
    index_id = display_index_id(source) if paginated else None
    if paginated:
        validate_paginated(records)

    header_rows, turns, withdrawn, latest = split_session_objects(records, apply_rewinds=not args.keep_current_span)
    state["rewound_user_messages_removed"] = withdrawn
    if not turns:
        raise SystemExit("Input session has no task_started turns; refusing chat compaction output.")
    pre_boundary_rows = pre_boundary_payload_rows(header_rows)
    pre_boundary_bytes = sum(len(json.dumps(obj, ensure_ascii=False)) + 1 for obj in pre_boundary_rows)
    if len(pre_boundary_rows) > MAX_PRE_BOUNDARY_HEADER_RECORDS or pre_boundary_bytes > MAX_PRE_BOUNDARY_HEADER_BYTES:
        raise SystemExit(
            "Pre-boundary history is too large for chat compaction "
            f"({len(pre_boundary_rows)} records, {pre_boundary_bytes} bytes before first task_started). "
            "Preserve the source and investigate this unsupported shape before compaction."
        )
    state["kept_header_records"] = len(header_rows)

    span_start = current_span_start(chain.from_iterable(turns) if withdrawn else records, paginated)
    if args.keep_current_span:
        split = span_start
    else:
        split = max(0, len(turns) - args.safe_tail_turns)
    old_turns, tail_turns = turns[:split], turns[split:]
    state["chat_compacted_old_turns"] = len(old_turns)
    state["kept_safe_tail_turns"] = len(tail_turns)

    chat_rows = []
    for index, turn in enumerate(old_turns):
        chat_rows.extend(compact_old_turn(turn, state, paginated=paginated, keep_setup=index >= span_start))

    old_history_rows = header_rows + chat_rows
    if not args.keep_current_span or split:
        # A later v3 import needs the latest snapshot, not every settings change.
        old_history_rows = [r for r in old_history_rows if not is_thread_settings(r)
                            or r is latest[r["payload"].get("thread_id")]]
        old_history_rows = apply_old_compacted_anchor_policy(
            old_history_rows, state, keep_latest=not args.keep_current_span
        )

    safe_tail_state = {
        "tool_outputs_truncated": 0,
        "tool_inputs_truncated": 0,
        "agent_reasoning_truncated": 0,
    }
    safe_tail_rows: list[dict[str, Any]] = []
    for turn in tail_turns:
        for obj in turn:
            if obj.get("type") == "compacted":
                row = preserve_compacted_replacement_history(obj)
            elif args.keep_current_span:
                row = obj
            else:
                row = compact_record(obj, args, safe_tail_state)
            safe_tail_rows.append(row)

    state["kept_safe_tail_records"] = len(safe_tail_rows)
    state.update({f"safe_tail_{key}": value for key, value in safe_tail_state.items()})

    if not old_history_rows and not safe_tail_rows:
        raise SystemExit("No records survived filtering; refusing to write empty output file.")

    output_rows = old_history_rows + safe_tail_rows
    if paginated:
        validate_paginated(output_rows)

    to_encode = old_history_rows if args.keep_current_span else output_rows
    compacted_bytes = b"".join(
        (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        for row in to_encode
    )
    if args.keep_current_span:
        compacted_bytes = compacted_bytes + b"".join(lines[-len(safe_tail_rows):]) if split else original_bytes
        del lines
    compacted_validation = validate_jsonl_bytes(compacted_bytes)
    compacted_sha256 = hashlib.sha256(compacted_bytes).hexdigest()
    generated_at = output_rows[-1].get("timestamp")
    kept_boundaries = ["task_started", "task_complete", "context_compacted"] + (["turn_aborted"] if paginated else [])
    dropped_events = [] if paginated else ["turn_aborted"]
    synthetic_events = [] if paginated else ["user_message", "agent_message"]

    reset_index = paginated and compacted_sha256 != original_sha256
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
        "warnings": [],
        "policy": {
            "history_mode": history_mode,
            "profile": "codex-chat-resume-hybrid-safe-tail",
            "safe_tail_turns": len(tail_turns),
            "keep_current_span": args.keep_current_span,
            "max_tool_input_chars": None if args.keep_current_span else args.max_tool_input_chars,
            "max_reasoning_chars": None if args.keep_current_span else args.max_reasoning_chars,
            "active_setup_from_turn": span_start + 1,
            "chat_history_kept_boundary_event_types": kept_boundaries,
            "chat_history_dropped_event_types": dropped_events,
            "chat_history_synthetic_event_types": synthetic_events,
            "chat_history_kept_display_item_types": display_item_types(paginated),
            "chat_history_kept_display_event_types": [] if paginated else LEGACY_DISPLAY_EVENTS,
            "display_index_reset_required_after_swap": reset_index,
            "display_index_id": index_id,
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
                    "report_path": str(report_path),
                    "manifest_path": str(manifest_path),
                    "session_id": meta.get("id"),
                    "display_index_id": index_id,
                    "display_index_reset_required_after_swap": reset_index,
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
