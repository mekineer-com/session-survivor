#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import pathlib
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import groupby

from artifact_publish import OUTPUTS
from chat_codex_session import (SESSION_ROOT, dialogue_rows, latest_session, message_text_parts,
                                relative_output_path, split_session_objects, turn_start_timestamp)
from codex_safety import display_index_id

DEFAULT_OUTPUT_ROOT = OUTPUTS / "codex-summary-source"


@dataclass
class ChatRow:
    ts: datetime
    role: str
    turn_id: int
    exchange_id: int
    phase: str
    text: str
    turn_start: datetime | None = None


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Export Codex user/assistant history into ordered daily markdown files "
            "for model-authored continuity summaries."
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
        help="Root output directory.",
    )
    parser.add_argument(
        "--mode",
        choices=("collapsed", "raw"),
        default="collapsed",
        help=(
            "Export mode: 'collapsed' prefers the marked final answer in each exchange "
            "(default), 'raw' keeps every user/assistant message row."
        ),
    )
    parser.add_argument(
        "--assistant-selection",
        choices=("phase_only", "phase_then_heuristic"),
        default="phase_then_heuristic",
        help=(
            "When mode=collapsed: 'phase_only' keeps only assistant rows with phase=final_answer; "
            "'phase_then_heuristic' keeps all replies when no final_answer exists."
        ),
    )
    return parser.parse_args()


def parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    value = ts.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def collect_rows(source: pathlib.Path) -> list[ChatRow]:
    rows: list[ChatRow] = []
    with source.open("r", encoding="utf-8") as handle:
        # Resolve undos before dating exchanges, without retaining tool outputs.
        records = (obj for obj in map(json.loads, handle) if obj.get("type") == "session_meta"
                   or obj.get("payload", {}).get("type") in {
                       "task_started", "thread_rolled_back", "user_message", "agent_message",
                       "item_completed", "message", "context_compacted",
                   })
        header, turns, _, _ = split_session_objects(records, apply_rewinds=True)
    for obj in header:
        if obj.get("type") == "session_meta":
            meta = obj["payload"]
            if meta.get("history_base"):
                raise SystemExit("Cannot export a linked history one file at a time.")
            if meta.get("history_mode") == "paginated":
                display_index_id(source)
    for turn_id, turn in enumerate([header, *turns]):
        turn_start = parse_ts(turn_start_timestamp(turn)) if turn_id else None
        for obj in dialogue_rows(turn):
            if obj["type"] != "response_item":
                continue
            payload = obj["payload"]
            role = payload["role"]
            ts = parse_ts(str(obj.get("timestamp") or ""))
            if ts is None:
                continue
            text = "".join(message_text_parts(payload.get("content")))
            if not text.strip():
                continue
            phase = str(payload.get("phase") or "")
            rows.append(
                ChatRow(
                    ts=ts,
                    role=role,
                    turn_id=turn_id,
                    exchange_id=0,
                    phase=phase,
                    text=text,
                    turn_start=turn_start,
                )
            )
    assign_exchange_ids(rows)
    return rows


def assign_exchange_ids(rows: list[ChatRow]) -> None:
    exchange_id = 0
    previous_turn = None
    for row in rows:
        if row.role == "user" or row.turn_id != previous_turn:
            exchange_id += 1
        row.exchange_id = exchange_id
        previous_turn = row.turn_id


def collapse_rows(rows: list[ChatRow], assistant_selection: str) -> tuple[list[ChatRow], dict[str, int]]:
    collapsed: list[ChatRow] = []
    assistant_rows_dropped = 0
    exchanges_without_final_answer = 0
    phase_only_assistant_rows_dropped = 0

    for _, exchange in groupby(rows, key=lambda row: row.exchange_id):
        items = list(exchange)
        assistants = [r for r in items if r.role == "assistant"]
        final = next((row for row in reversed(assistants) if row.phase == "final_answer"), None)
        if final is not None:
            assistant_rows_dropped += len(assistants) - 1
        elif assistants:
            exchanges_without_final_answer += 1
            if assistant_selection != "phase_only":
                collapsed.extend(items)
                continue
            phase_only_assistant_rows_dropped += len(assistants)
        collapsed.extend(row for row in items if row.role == "user" or row is final)

    return collapsed, {
        "assistant_rows_dropped": assistant_rows_dropped,
        "exchanges_without_final_answer": exchanges_without_final_answer,
        "phase_only_assistant_rows_dropped": phase_only_assistant_rows_dropped,
    }


def write_exports(
    rows: list[ChatRow],
    source: pathlib.Path,
    output_root: pathlib.Path,
    mode: str,
    assistant_selection: str,
) -> tuple[pathlib.Path, int]:
    if not rows:
        raise SystemExit("No user/assistant rows found in source session.")

    export_rows = rows
    if mode == "collapsed":
        export_rows, mode_stats = collapse_rows(rows, assistant_selection)

    rel = relative_output_path(source)
    dest_dir = output_root / rel.with_suffix("")
    try:
        dest_dir.mkdir(mode=0o700, parents=True)
    except FileExistsError:
        raise SystemExit(f"Export directory already exists: {dest_dir}. Use a fresh --output-root.") from None

    group_starts: dict[int, datetime] = {}
    for row in export_rows:
        if row.turn_id > 0:
            start = row.turn_start or row.ts
            group_starts[row.turn_id] = min(group_starts.get(row.turn_id, start), start)

    def export_day(row: ChatRow) -> str:
        start = group_starts[row.turn_id] if row.turn_id > 0 else row.ts
        return start.date().isoformat()

    day_groups = [(day, list(group)) for day, group in groupby(export_rows, key=export_day)]
    index_lines: list[str] = []
    index_lines.append("# Codex Summary Source Index")
    index_lines.append("")
    index_lines.append(f"- Source: `{source}`")
    index_lines.append(f"- Export root: `{dest_dir}`")
    index_lines.append(f"- Mode: `{mode}`")
    index_lines.append(f"- Assistant selection: `{assistant_selection}`")
    index_lines.append(f"- Total days: `{len({day for day, _ in day_groups})}`")
    index_lines.append(f"- Total messages: `{len(export_rows)}`")
    if mode == "collapsed":
        index_lines.append(f"- Assistant intermediate rows dropped: `{mode_stats['assistant_rows_dropped']}`")
        index_lines.append(f"- Exchanges without final_answer marker: `{mode_stats['exchanges_without_final_answer']}`")
        if assistant_selection == "phase_only":
            index_lines.append(
                f"- phase_only assistant rows dropped: `{mode_stats['phase_only_assistant_rows_dropped']}`"
            )
    index_lines.append("- Day policy: keep each native turn together under its start day (UTC).")
    index_lines.append("- Files follow rollout order. A day that recurs later gets another file.")
    index_lines.append("- Turn labels count turns in file order. Pre-turn messages use their exchange number.")
    index_lines.append("")
    index_lines.append("## Read Order")
    index_lines.append("")

    day_parts: dict[str, int] = {}
    for day, items in day_groups:
        first_ts = min(row.ts for row in items).isoformat()
        last_ts = max(row.ts for row in items).isoformat()
        char_count = sum(len(i.text) for i in items)
        part = day_parts.get(day, 0) + 1
        day_parts[day] = part
        file_name = f"{day}.md" if part == 1 else f"{day}-part-{part}.md"
        file_path = dest_dir / file_name

        with file_path.open("w", encoding="utf-8") as out:
            out.write(f"# Codex Conversation Source: {day} (UTC)\n\n")
            out.write(f"- Messages: `{len(items)}`\n")
            out.write(f"- Time range: `{first_ts}` to `{last_ts}`\n")
            out.write(f"- Character volume: `{char_count}`\n\n")
            for row in items:
                display_turn = row.turn_id if row.turn_id > 0 else row.exchange_id
                out.write(
                    f"## {row.ts.isoformat()} | exchange {row.exchange_id} | turn {display_turn} | {row.role}\n\n"
                )
                out.write(row.text)
                out.write("\n\n")

        index_lines.append(
            f"- `{day}`: [{file_name}]({file_name}) | msgs `{len(items)}` | chars `{char_count}` | `{first_ts}` -> `{last_ts}`"
        )

    index_lines.append("")
    index_lines.append("## Summary notes")
    index_lines.append("")
    index_lines.append("- Read files in listed order.")
    index_lines.append("- Stop and summarize at natural day/week boundaries.")
    index_lines.append("- Keep both work outcomes and collaboration tone.")
    index_lines.append("- Separate observed facts from interpretation.")

    (dest_dir / "INDEX.md").write_text("\n".join(index_lines) + "\n", encoding="utf-8")
    return dest_dir, len(export_rows)


def main() -> int:
    args = parse_args()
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

    output_root = pathlib.Path(args.output_root).expanduser().resolve()
    rows = collect_rows(source)
    dest_dir, count = write_exports(rows, source, output_root, args.mode, args.assistant_selection)
    print(
        json.dumps(
            {
                "source": str(source),
                "export_dir": str(dest_dir),
                "messages": count,
                "mode": args.mode,
                "assistant_selection": args.assistant_selection,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
