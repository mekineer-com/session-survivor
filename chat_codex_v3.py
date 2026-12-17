#!/usr/bin/env python3

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from artifact_publish import OUTPUTS, publish_candidate, validate_jsonl_bytes
from chat_codex_session import (SESSION_ROOT, dialogue_rows, latest_session, message_text_parts,
                                relative_output_path, split_session_objects)
from codex_safety import V3_PROFILE, codex_history_mode, core_format_warnings, display_index_id, validate_paginated
from lineage import describe_lineage


DEFAULT_OUTPUT_ROOT = OUTPUTS / "codex-chat-v3-weekly"
DEFAULT_SAFE_TAIL_TURNS = 1
MONTHS = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}
SUMMARY_HEADER_RE = re.compile(r"^##\s+(?:Week|Period) of\s+(.+?)\s*$")
WEEK_RANGE_RE = re.compile(
    r"^\s*([A-Za-z]{3})\s+(\d{1,2})(?:\s*[–-]\s*(?:([A-Za-z]{3})\s+)?(\d{1,2}))?(?:,\s*(\d{4}))?\s*$"
)


@dataclass
class WeekBlock:
    heading: str
    body: str
    start: date
    end: date

    @property
    def key(self) -> str:
        return f"{self.start.isoformat()}..{self.end.isoformat()}"

    def as_markdown(self) -> str:
        return f"{self.heading}\n\n{self.body}"

    def includes_month_day(self, day: date) -> bool:
        start = self.start.month, self.start.day
        end = self.end.month, self.end.day
        value = day.month, day.day
        if self.start.year != self.end.year:
            return value >= start or value <= end
        return start <= value <= end


@dataclass
class OldUnit:
    rows: list[dict[str, Any]]
    matchable: bool
    start_dt: datetime | None
    end_dt: datetime | None

    @property
    def start_day(self) -> date | None:
        if self.start_dt is None:
            return None
        return self.start_dt.date()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rebuild a single-file Codex session from reviewed summaries and remaining dialogue."
    )
    parser.add_argument("session", nargs="?", help="Path to Codex rollout JSONL.")
    parser.add_argument(
        "--latest",
        action="store_true",
        help="Use the latest rollout under CODEX_HOME/sessions (default ~/.codex/sessions).",
    )
    parser.add_argument(
        "--summary-file",
        help="Path to the reviewed summaries (required unless using --show-lineage).",
    )
    parser.add_argument(
        "--speaker-name",
        default="Codex",
        help="Name prefixed to inserted continuity summaries (default: Codex).",
    )
    parser.add_argument(
        "--output-root",
        default=str(DEFAULT_OUTPUT_ROOT),
        help="Root directory for original/compacted/report outputs.",
    )
    parser.add_argument(
        "--safe-tail-turns",
        type=int,
        default=DEFAULT_SAFE_TAIL_TURNS,
        help="Protect this many recent turns from summarization (dialogue only).",
    )
    parser.add_argument(
        "--replace-summaries", action="store_true",
        help="Replace prior summaries fully covered by a new dated block.",
    )
    parser.add_argument(
        "--dry-run-only",
        action="store_true",
        help="Do not write compacted/manifests; print report only.",
    )
    parser.add_argument(
        "--show-summary",
        action="store_true",
        help="Print compact summary JSON to stdout.",
    )
    parser.add_argument(
        "--show-lineage",
        action="store_true",
        help="Print lineage for source session and exit.",
    )
    return parser.parse_args()


def parse_iso_timestamp(ts: str | None) -> datetime | None:
    if not isinstance(ts, str) or not ts:
        return None
    raw = ts
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def dt_to_iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def extract_turn_info(turn: list[dict[str, Any]], fallback_dt: datetime) -> OldUnit:
    dts = [dt for row in turn if (dt := parse_iso_timestamp(row.get("timestamp")))]
    start_dt = dts[0] if dts else fallback_dt
    end_dt = max(dts, default=start_dt)
    return OldUnit(
        rows=turn,
        matchable=not any(summary_heading(row) for row in turn),
        start_dt=start_dt,
        end_dt=end_dt,
    )


def is_user_assistant_message_row(row: dict[str, Any]) -> bool:
    if row.get("type") != "response_item":
        return False
    payload = row.get("payload")
    if not isinstance(payload, dict):
        return False
    if payload.get("type") != "message":
        return False
    role = str(payload.get("role") or "").strip()
    return role in {"user", "assistant"}


def summary_heading(row: dict[str, Any]) -> str | None:
    if not is_user_assistant_message_row(row) or row["payload"].get("role") != "user":
        return None
    text = "\n".join(message_text_parts(row["payload"].get("content")))
    prefix = re.match(r"^\[[^\]\r\n]+\]\s*\n", text)
    if prefix and (match := SUMMARY_HEADER_RE.match(text[prefix.end():].lstrip().split("\n", 1)[0])):
        return match.group(1)
    return None


def make_old_units(
    header_rows: list[dict[str, Any]],
    old_turns: list[list[dict[str, Any]]],
    all_turn_dts: list[datetime],
) -> list[OldUnit]:
    units: list[OldUnit] = []
    fallback_dt = min(all_turn_dts)

    for row in header_rows:
        if is_user_assistant_message_row(row):
            dt = parse_iso_timestamp(row.get("timestamp")) or fallback_dt
            units.append(
                OldUnit(
                    rows=[row],
                    matchable=not summary_heading(row),
                    start_dt=dt,
                    end_dt=dt,
                )
            )
            fallback_dt = dt
            continue
        static_dt = parse_iso_timestamp(row.get("timestamp"))
        units.append(
            OldUnit(
                rows=[row],
                matchable=False,
                start_dt=static_dt,
                end_dt=static_dt,
            )
        )

    for turn in old_turns:
        unit = extract_turn_info(turn, fallback_dt=fallback_dt)
        units.append(unit)
        fallback_dt = unit.end_dt
    return units


def parse_week_range(raw: str, current_year: int, previous_start: date | None) -> tuple[date, date, int]:
    m = WEEK_RANGE_RE.match(raw.strip())
    if not m:
        raise ValueError(f"Unsupported week heading format: {raw!r}")
    m1_name, d1_raw, m2_name, d2_raw, year_raw = m.groups()
    if m1_name not in MONTHS or (m2_name and m2_name not in MONTHS):
        raise ValueError(f"Unknown month in week heading: {raw!r}")
    month1 = MONTHS[m1_name]
    day1 = int(d1_raw)
    month2 = MONTHS[m2_name] if m2_name else month1
    day2 = int(d2_raw) if d2_raw else day1

    year = int(year_raw) if year_raw else current_year
    if year_raw is None and previous_start is not None:
        # Infer the year before validating Feb 29 against it.
        tentative = date(year, month1, 1) + timedelta(days=day1 - 1)
        if (previous_start - tentative).days > 180:
            year += 1
    start = date(year, month1, day1)
    end_year = year + 1 if month2 < month1 else year
    end = date(end_year, month2, day2)
    if end < start:
        raise ValueError(f"Invalid week heading range: {raw!r}")
    return start, end, year


def parse_weekly_summaries(summary_text: str, anchor_year: int) -> list[WeekBlock]:
    lines = summary_text.removeprefix("\ufeff").splitlines()
    blocks: list[tuple[str, list[str]]] = []
    current_heading: str | None = None
    current_lines: list[str] = []

    for line in lines:
        m = SUMMARY_HEADER_RE.match(line)
        if not m and re.match(r"^##\s*(?:Week|Period) of\b", line):
            raise ValueError(f"Invalid summary heading: {line!r}. Expected e.g. '## Week of May 1, 2026'.")
        if m:
            if current_heading is not None:
                blocks.append((current_heading, current_lines))
            current_heading = line.strip()
            current_lines = []
            continue
        if current_heading is not None:
            current_lines.append(line)
    if current_heading is not None:
        blocks.append((current_heading, current_lines))

    weeks: list[WeekBlock] = []
    current_year = anchor_year
    previous_start: date | None = None
    previous_end: date | None = None
    for heading, body_lines in blocks:
        raw = SUMMARY_HEADER_RE.match(heading).group(1)
        start, end, current_year = parse_week_range(raw, current_year, previous_start)
        body = "\n".join(body_lines).strip()
        if not body:
            raise ValueError(f"Summary block must have a non-empty body: {heading}")
        if previous_end is not None and start <= previous_end:
            raise ValueError(f"Summary ranges overlap or are out of order at: {heading}")
        previous_start = start
        previous_end = end
        weeks.append(
            WeekBlock(
                heading=heading,
                body=body,
                start=start,
                end=end,
            )
        )
    return weeks


def build_synthetic_week_turn(
    week: WeekBlock,
    matched_units: list[OldUnit],
    source: pathlib.Path,
    sequence: int,
    speaker_name: str,
    thread_id: str | None = None,
) -> list[dict[str, Any]]:
    first = matched_units[0]
    last = matched_units[-1]
    if first.start_dt is None or last.end_dt is None:
        raise SystemExit("Internal error: matched weekly units missing timestamps.")
    start_dt = first.start_dt
    end_dt = last.end_dt
    summary_markdown = f"[{speaker_name}]\n\n{week.as_markdown()}"
    turn_id = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            f"{source.resolve()}::{week.key}::{sequence}::{summary_markdown}",
        )
    )
    started_at = int(start_dt.timestamp())
    completed_at = int(end_dt.timestamp())
    duration_ms = max(0, int((end_dt - start_dt).total_seconds() * 1000))
    completion_preview = f"Inserted weekly continuity summary for {week.heading[3:]}."
    display = {"type": "user_message", "message": summary_markdown}
    if thread_id:
        display = {
            "type": "item_completed", "thread_id": thread_id, "turn_id": turn_id,
            "item": {"type": "UserMessage", "id": str(uuid.uuid5(uuid.UUID(turn_id), "display")),
                     "content": [{"type": "text", "text": summary_markdown, "text_elements": []}]},
        }

    started_payload: dict[str, Any] = {
        "type": "task_started",
        "turn_id": turn_id,
        "started_at": started_at,
    }

    return [
        {
            "timestamp": dt_to_iso_z(start_dt),
            "type": "event_msg",
            "payload": started_payload,
        },
        {
            "timestamp": dt_to_iso_z(start_dt),
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": summary_markdown}],
            },
        },
        {
            "timestamp": dt_to_iso_z(start_dt),
            "type": "event_msg",
            "payload": display,
        },
        {
            "timestamp": dt_to_iso_z(end_dt),
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": turn_id,
                "last_agent_message": completion_preview,
                "started_at": started_at,
                "completed_at": completed_at,
                "duration_ms": duration_ms,
            },
        },
    ]


def replacement_day(unit: OldUnit, weeks: list[WeekBlock], replace: bool) -> date | None:
    """Match an existing summary by coverage, not by its import timestamp."""
    messages = [r for r in unit.rows if is_user_assistant_message_row(r)]
    if len(messages) != 1 or not summary_heading(messages[0]):
        return None
    text = "\n".join(message_text_parts(messages[0]["payload"]["content"]))
    blocks = parse_weekly_summaries(text.lstrip(), unit.start_day.year)
    for prior in blocks:
        if "," not in prior.heading:
            if any(w.includes_month_day(prior.start) or prior.includes_month_day(w.start) for w in weeks):
                raise SystemExit(f"Ambiguous prior summary year: {prior.heading}")
            continue
        for week in weeks:
            if week.start > prior.end or prior.start > week.end:
                continue
            if not replace:
                raise SystemExit(f"New block overlaps an existing authored summary: {prior.heading}")
            if len(blocks) != 1:
                raise SystemExit("Only standalone summaries can be replaced.")
            if not any(
                r["payload"].get("type") == "task_complete"
                and (r["payload"].get("last_agent_message") or "").startswith("Inserted weekly continuity summary for ")
                for r in unit.rows
            ):
                raise SystemExit(f"Cannot verify this was an authored summary: {prior.heading}")
            if prior.start < week.start or prior.end > week.end:
                raise SystemExit(f"New dates partially cover an existing summary: {prior.heading}")
            unit.start_dt = datetime.combine(prior.start, datetime.min.time(), UTC)
            unit.end_dt = datetime.combine(prior.end, datetime.min.time(), UTC)
            return prior.start
    return None


def restore_settings(records: list[dict[str, Any]], header: list[dict[str, Any]]) -> None:
    # Keeping turn_context would suppress fresh setup. Save the tool version
    # in session metadata and retain the thread's own settings snapshot.
    meta = next((r["payload"] for r in header if r["type"] == "session_meta"), None)
    if meta is None:
        return
    version = meta.get("multi_agent_version")
    settings = tools = None
    for row in reversed(records):
        payload = row["payload"]
        if row["type"] == "compacted":
            payload = payload.get("resume_metadata") or {}
            if tools is None:
                tools = payload.get("dynamic_tools")
        elif row["type"] == "dynamic_tools_updated" and tools is None:
            tools = payload
        elif (row["type"] == "event_msg" and payload.get("type") == "thread_settings_applied"
              and payload.get("thread_id") == meta.get("id") and settings is None):
            settings = row
        if version is None and row["type"] in {"turn_context", "compacted"}:
            version = payload.get("multi_agent_version")
        if tools and tools.get("thread_id") != meta.get("id"):
            tools = None
    if version is not None:
        meta["multi_agent_version"] = version
    if settings:
        header.append(settings)
    elif any(r["type"] == "turn_context" and r["payload"].get("model") for r in records):
        raise SystemExit("No saved thread settings. Resume the original with its usual model and effort. "
                         "Check both before completing one turn, then close it and retry.")
    if tools:
        meta["dynamic_tools"] = tools["tools"]


def run(args: argparse.Namespace) -> dict[str, Any]:
    if args.safe_tail_turns < 1:
        raise SystemExit("safe-tail-turns must be >= 1.")
    if args.latest and args.session:
        raise SystemExit("Use either --latest or a session path, not both.")

    if args.latest:
        source = latest_session(SESSION_ROOT)
    elif args.session:
        source = pathlib.Path(args.session).expanduser().resolve()
    else:
        raise SystemExit("Provide a session path or use --latest.")

    if not source.exists():
        raise SystemExit(f"Session file not found: {source}")

    if args.show_lineage:
        print(json.dumps(describe_lineage(source), indent=2, ensure_ascii=False))
        raise SystemExit(0)

    if not args.summary_file:
        raise SystemExit("Codex v3 requires --summary-file pointing to the reviewed summaries.")
    summary_file = pathlib.Path(args.summary_file).expanduser().resolve()
    if not summary_file.exists():
        raise SystemExit(f"Summary file not found: {summary_file}")

    output_root = pathlib.Path(args.output_root).expanduser().resolve()
    rel = relative_output_path(source)
    original_copy = output_root / "original" / rel
    compacted_copy = output_root / "compacted" / rel
    report_path = output_root / "reports" / rel.with_suffix(".report.json")
    manifest_path = output_root / "manifests" / rel.with_suffix(".manifest.json")
    if source in {original_copy, compacted_copy, report_path, manifest_path}:
        raise ValueError("Source and output paths collide; use a fresh output root.")

    original_bytes = source.read_bytes()
    original_sha256 = hashlib.sha256(original_bytes).hexdigest()
    records = [json.loads(line) for line in original_bytes.splitlines()]
    original_lines = len(records)
    history_mode = codex_history_mode(records)
    paginated = history_mode == "paginated"
    thread_id = index_id = None
    if paginated:
        validate_paginated(records)
        meta = records[0]["payload"]
        if records[0]["type"] != "session_meta" or not meta.get("id"):
            raise SystemExit("Missing paginated session ID.")
        if meta.get("history_base"):
            raise SystemExit("Cannot rebuild a linked history one file at a time.")
        thread_id = meta["id"]
        index_id = display_index_id(source)

    warnings = core_format_warnings(records)
    if warnings:
        raise SystemExit("Input session format drift: " + " | ".join(warnings))

    header_rows, turns, withdrawn = split_session_objects(records, apply_rewinds=True)
    if not turns:
        raise SystemExit("Input session has no task_started turns.")

    all_turn_dts: list[datetime] = []
    for turn in turns:
        for row in turn:
            dt = parse_iso_timestamp(row.get("timestamp"))
            if dt is not None:
                all_turn_dts.append(dt)
    if not all_turn_dts:
        raise SystemExit("Could not infer session timeline from timestamps.")
    anchor_year = min(all_turn_dts).year

    summary_text = summary_file.read_text(encoding="utf-8")
    weeks = parse_weekly_summaries(summary_text, anchor_year=anchor_year)
    if not weeks:
        raise SystemExit(f"No week blocks parsed from summary file: {summary_file}")

    header_rows = dialogue_rows(header_rows, paginated=paginated)
    restore_settings(records, header_rows)
    units = make_old_units(header_rows, [dialogue_rows(turn, paginated=paginated) for turn in turns], all_turn_dts)
    # A trailing /compact or interrupted empty turn must not consume a protected slot.
    exchanges = [i for i, unit in enumerate(units) if any(map(is_user_assistant_message_row, unit.rows))]
    prompts = [i for i in exchanges if units[i].matchable and any(
        r["type"] == "response_item" and r["payload"].get("role") == "user" for r in units[i].rows
    )]
    safe_tail_turns = min(args.safe_tail_turns, len(prompts))
    split = prompts[-safe_tail_turns] if prompts else 0
    old_units = units[:split]
    days = {}
    replaced = 0
    if args.replace_summaries and any("," not in week.heading for week in weeks):
        raise SystemExit("Replacement summaries require explicit years.")
    for pos in exchanges:
        unit = units[pos]
        if unit.matchable:
            days[pos] = unit.start_day
        else:
            day = replacement_day(unit, weeks, args.replace_summaries)
            if day is not None:
                unit.matchable = True
                days[pos] = day
                replaced += 1

    week_matches: list[dict[str, Any]] = []
    matched_positions: set[int] = set()
    week_by_start_position: dict[int, tuple[WeekBlock, int, int]] = {}
    for week in weeks:
        week_positions = [pos for pos, day in days.items() if week.start <= day <= week.end]
        if not week_positions:
            week_matches.append(
                {
                    "week": week.heading,
                    "start_date": week.start.isoformat(),
                    "end_date": week.end.isoformat(),
                    "matched_turns": 0,
                    "rows_removed": 0,
                }
            )
            continue
        first_pos = min(week_positions)
        last_pos = max(week_positions)
        if "," not in week.heading and any(week.includes_month_day(day) and not week.start <= day <= week.end
                                            for day in days.values()):
            raise SystemExit(f"Ambiguous summary dates; specify the year: {week.heading}")
        if last_pos >= len(old_units):
            raise SystemExit(f"Summary overlaps a protected turn: {week.heading}. End the summary earlier.")
        covered_positions = []
        for pos in range(first_pos, last_pos + 1):
            unit = old_units[pos]
            if pos in days:
                covered_positions.append(pos)
            elif any(summary_heading(row) for row in unit.rows):
                raise SystemExit(f"Summary range crosses an existing authored summary: {week.heading}")
        if covered_positions != week_positions:
            raise SystemExit(f"Summary range is not contiguous in session order: {week.heading}")
        rows_removed = sum(len(old_units[pos].rows) for pos in week_positions)
        week_matches.append(
            {
                "week": week.heading,
                "start_date": week.start.isoformat(),
                "end_date": week.end.isoformat(),
                "matched_turns": len(week_positions),
                "rows_removed": rows_removed,
            }
        )
        week_by_start_position[first_pos] = (week, first_pos, last_pos)
        matched_positions.update(week_positions)

    if not matched_positions:
        raise SystemExit("No old-history turns matched summary week ranges.")

    rebuilt_old_rows: list[dict[str, Any]] = []
    i = 0
    inserted_week_summaries = 0
    while i < len(old_units):
        start_mapping = week_by_start_position.get(i)
        if start_mapping is None:
            rebuilt_old_rows.extend(old_units[i].rows)
            i += 1
            continue
        week, first_pos, last_pos = start_mapping
        matched = [old_units[pos] for pos in range(first_pos, last_pos + 1) if old_units[pos].matchable]
        synthetic = build_synthetic_week_turn(week, matched, source, inserted_week_summaries,
                                              args.speaker_name, thread_id)
        rebuilt_old_rows.extend(synthetic)
        for pos in range(first_pos, last_pos + 1):
            if not old_units[pos].matchable:
                rebuilt_old_rows.extend(old_units[pos].rows)
        inserted_week_summaries += 1
        i = last_pos + 1

    tail_rows = [row for unit in units[split:] for row in unit.rows]
    out_rows = [*rebuilt_old_rows, *tail_rows]
    if not out_rows:
        raise SystemExit("Refusing to write empty output.")
    if inserted_week_summaries != sum(match["matched_turns"] > 0 for match in week_matches):
        raise SystemExit("Parsed summary mappings were not inserted exactly once.")

    if paginated:
        # Settings moved to the header. Keep surviving positions where possible,
        # and start future appends beyond the backup's last row for recovery.
        previous = -1
        last = records[-1]["ordinal"]
        for row in out_rows:
            moved = row["payload"].get("type") == "thread_settings_applied"
            previous = max(previous + 1, 0 if moved else row.get("ordinal", 0))
            row["ordinal"] = previous
        out_rows[-1]["ordinal"] = max(previous, last)
        validate_paginated(out_rows)

    compacted_bytes = b"".join(
        (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        for row in out_rows
    )
    compacted_validation = validate_jsonl_bytes(compacted_bytes)
    compacted_sha256 = hashlib.sha256(compacted_bytes).hexdigest()

    generated_at = None
    for row in reversed(out_rows):
        ts = row.get("timestamp")
        if isinstance(ts, str) and ts:
            generated_at = ts
            break

    text_bytes = sum(len(part.encode("utf-8")) for row in out_rows if is_user_assistant_message_row(row)
                     for part in message_text_parts(row["payload"].get("content")))
    window = next((r["payload"]["model_context_window"] for r in reversed(records)
                   if r["payload"].get("type") == "task_started" and r["payload"].get("model_context_window")), None)
    report = {
        "estimated_dialogue_tokens": (text_bytes + 3) // 4,
        "model_context_window": window,
        "source": str(source),
        "summary_file": str(summary_file),
        "original_copy": str(original_copy),
        "compacted_copy": str(compacted_copy),
        "report_path": str(report_path),
        "original_sha256": original_sha256,
        "compacted_sha256": compacted_sha256,
        "original_bytes": len(original_bytes),
        "compacted_bytes": len(compacted_bytes),
        "bytes_saved": len(original_bytes) - len(compacted_bytes),
        "original_lines": original_lines,
        "compacted_lines": compacted_validation["line_count"],
        "manifest_path": None,
        "changes": {
            "rewound_user_messages_removed": withdrawn,
            "parsed_weeks": len(weeks),
            "inserted_week_summaries": inserted_week_summaries,
            "matched_old_turns": len(matched_positions),
            "replaced_prior_summaries": replaced,
            "removed_checkpoints": sum(row["type"] == "compacted" for row in records),
        },
        "week_matches": week_matches,
        "warnings": [],
        "policy": {
            "profile": V3_PROFILE,
            "history_mode": history_mode,
            "display_index_reset_required_after_swap": paginated,
            "display_index_id": index_id,
            "speaker_name": args.speaker_name,
            "safe_tail_turns": safe_tail_turns,
        },
    }

    for match in week_matches:
        if match["matched_turns"] == 0:
            report["warnings"].append(
                f"Unmapped week range: {match['week']} ({match['start_date']}..{match['end_date']})"
            )

    if not args.dry_run_only:
        report["manifest_path"] = str(manifest_path)
        publish_candidate(report, output_root, original_bytes, compacted_bytes, generated_at)
    return report


def main() -> int:
    args = parse_args()
    try:
        report = run(args)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    if args.show_summary:
        print(
            json.dumps(
                {
                    "source": report["source"],
                    "display_index_reset_required_after_swap": report["policy"]["display_index_reset_required_after_swap"],
                    "display_index_id": report["policy"]["display_index_id"],
                    "estimated_dialogue_tokens": report["estimated_dialogue_tokens"],
                    "model_context_window": report["model_context_window"],
                    "summary_file": report["summary_file"],
                    "bytes_saved": report["bytes_saved"],
                    "inserted_week_summaries": report["changes"]["inserted_week_summaries"],
                    "matched_old_turns": report["changes"]["matched_old_turns"],
                    "warnings": report["warnings"],
                    "report_path": report["report_path"],
                    "manifest_path": report["manifest_path"],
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
