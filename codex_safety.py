#!/usr/bin/env python3

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import sqlite3
import subprocess
from uuid import UUID

V3_PROFILE = "codex-chat-v3-weekly-summary"


def _is_plan(row: dict) -> bool:
    return (row["payload"].get("collaboration_mode") or {}).get("mode") == "plan"


def recovery_bytes(manifest: dict) -> bytes:
    """Restore the exact original prefix, retaining only proven append-only work."""
    target = Path(manifest["source"]["path"])
    paginated = manifest["policy"].get("history_mode") == "paginated"
    if paginated and display_index_id(target, recovery=True) != manifest["policy"]["display_index_id"]:
        raise SystemExit("Display index changed; stop recovery.")
    artifacts = manifest["artifacts"]
    original = Path(artifacts["original_copy"]).read_bytes()
    candidate = Path(artifacts["compacted_copy"]).read_bytes()
    if (sha256(original).hexdigest() != manifest["source"]["sha256"] or
            sha256(candidate).hexdigest() != manifest["result"]["compacted_sha256"]):
        raise SystemExit("Backup or candidate hash mismatch; stop recovery.")
    live = target.read_bytes()
    if not live.startswith(candidate):
        raise SystemExit("History is not an append to this candidate; stop recovery.")
    if len(live) == len(candidate):
        return original
    if not all(data.endswith(b"\n") for data in (original, candidate, live)):
        raise SystemExit("Incomplete record boundary; stop recovery.")
    if paginated:
        last = original.rfind(b"\n", 0, -1) + 1
        ordinal = json.loads(original[last:])["ordinal"]
    suffix = live[len(candidate):]
    # Compare against the restored baseline, not the setup regenerated after v3.
    setup = plan_baseline = False
    if manifest.get("profile") == V3_PROFILE:
        for line in BytesIO(original):
            row = json.loads(line)
            if row["type"] == "turn_context":
                setup = True
                plan_baseline = _is_plan(row)
            elif row["type"] == "compacted":
                setup = True
    kept = []
    for line in suffix.splitlines(keepends=True):
        row = json.loads(line)
        if row["type"] in ("session_meta", "compacted") or (
            row["type"] == "event_msg" and row["payload"].get("type") == "thread_rolled_back"
        ):
            raise SystemExit("New history boundary after cleanup; stop recovery.")
        if paginated:
            if type(row.get("ordinal")) is not int or row["ordinal"] <= ordinal:
                raise SystemExit("Appended records overlap the original; stop recovery.")
            ordinal = row["ordinal"]
        if row["type"] == "turn_context":
            # Don't mask the restored Plan baseline before Codex sends Default instructions.
            plan_baseline = plan_baseline and not _is_plan(row)
            if setup or plan_baseline:
                setup = False
                continue
        if setup:
            if row["type"] == "world_state":
                continue
            if row["type"] == "response_item":
                payload = row["payload"]
                if payload.get("role") == "developer":
                    continue
                origin = payload.get("internal_chat_message_metadata_passthrough") or {}
                kinds = origin.get("content_item_kinds") or []
                if (payload.get("role") == "user" and kinds
                        and set(kinds) <= {"agents_md.instructions", "environments.environment_context"}):
                    continue
        kept.append(line)
    return original + b"".join(kept)


def _rollout_header(path: Path) -> dict:
    if path.suffix == ".zst":
        with subprocess.Popen(["zstd", "-qdc", str(path)], stdout=subprocess.PIPE) as proc:
            line = proc.stdout.readline()
    else:
        with path.open("rb") as source:
            line = source.readline()
    try:
        row = json.loads(line)
        if row["type"] == "session_meta" and isinstance(row["payload"], dict):
            return row["payload"]
    except (ValueError, KeyError, TypeError):
        pass
    raise SystemExit(f"Cannot check rollout links in {path}")


def _covers_prefix(path: Path, size: int) -> bool:
    if path.suffix != ".zst":
        return path.stat().st_size >= size
    # Link offsets refer to the uncompressed file. Don't load the whole archive into memory.
    with subprocess.Popen(["zstd", "-qdc", str(path)], stdout=subprocess.PIPE) as proc:
        while size > 0:
            chunk = proc.stdout.read(min(size, 65536))
            if not chunk:
                return False
            size -= len(chunk)
    return True


def display_index_id(source: Path, *, recovery: bool = False) -> str:
    """Check the local store before a swap. Reverts keep the session ID but get a new file ID."""
    source = source.resolve()
    store = next((p.parent for p in source.parents if p.name in ("sessions", "archived_sessions")), None)
    meta = _rollout_header(source)
    if not meta.get("id"):
        raise SystemExit("Missing paginated session ID.")
    sid = str(UUID(meta["id"]))
    named = source.name.startswith("rollout-")
    if meta.get("history_base") and (store is None or not named):
        raise SystemExit("Check a linked rollout in its original Codex store, not a detached copy.")
    if not named or (store is None and f"{sid}_" not in source.stem):
        return sid
    try:
        index_id = str(UUID(source.stem[-36:]))
    except ValueError:
        raise SystemExit(f"Invalid file ID in {source.name}. Use the original Codex filename.") from None
    if store is None:
        return index_id
    bases = {}
    for directory in (store / "sessions", store / "archived_sessions"):
        for path in directory.rglob("rollout-*.jsonl*"):
            if not path.name.endswith((".jsonl", ".jsonl.zst")):
                continue
            key = path.name.removesuffix(".zst").removesuffix(".jsonl")[-36:].lower()
            base = _rollout_header(path).get("history_base")
            if base and base["thread_id"].lower() == index_id:
                raise SystemExit(f"Cannot clean a file referenced by {path}. Leave the earlier file intact.")
            bases[key] = path, base

    current = None
    if (store / "state_5.sqlite").exists():
        with sqlite3.connect((store / "state_5.sqlite").as_uri() + "?mode=ro", uri=True) as db:
            current = db.execute("SELECT rollout_path FROM threads WHERE id = ?", (sid,)).fetchone()
    if current and Path(current[0]).resolve() != source:
        raise SystemExit("Not the current file for this session.")
    if meta.get("history_base") and not recovery:
        # Codex cannot rebuild missing ancestor display rows by resuming the newest file.
        index = store / "thread_history_1.sqlite"
        if not current or not index.is_file():
            raise SystemExit("Linked cleanup requires the original Codex store and display index.")
        with sqlite3.connect(index.as_uri() + "?mode=ro", uri=True) as db:
            base = meta["history_base"]
            while base:
                parent = base["thread_id"].lower()
                row = db.execute("SELECT next_rollout_byte_offset FROM thread_history_projection_state "
                                 "WHERE thread_id = ?", (parent,)).fetchone()
                size = base["end_byte_offset"]
                if parent not in bases or not row or row[0] < size:
                    raise SystemExit("An earlier rollout or its display index is incomplete. Do not swap.")
                path, base = bases.pop(parent)
                if not _covers_prefix(path, size):
                    raise SystemExit(f"Earlier rollout is incomplete: {path}")
    return index_id


def codex_history_mode(records: list[dict]) -> str:
    meta = next((row.get("payload") for row in records if row.get("type") == "session_meta"), {})
    if not isinstance(meta, dict):
        raise SystemExit("Invalid session_meta payload")
    mode = meta.get("history_mode", "legacy")
    if mode not in ("legacy", "paginated"):
        raise SystemExit(f"Unsupported history_mode: {mode!r}")
    return mode


def validate_paginated(records: list[dict]) -> None:
    previous = -1
    for index, row in enumerate(records, 1):
        ordinal = row.get("ordinal")
        if type(ordinal) is not int or ordinal <= previous:
            raise SystemExit(
                f"Invalid paginated ordinal at line {index}; preserve the source and repair from a verified backup."
            )
        previous = ordinal
        payload = row.get("payload", {})
        if row.get("type") == "event_msg" and not isinstance(payload, dict):
            raise SystemExit(f"Invalid event payload at line {index}")
        if (row.get("type") == "event_msg" and payload.get("type") == "item_completed"
                and not isinstance(payload.get("item"), dict)):
            raise SystemExit(f"Invalid canonical item at line {index}")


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
