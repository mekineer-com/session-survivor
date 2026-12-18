#!/usr/bin/env python3

from collections import defaultdict
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from chat_codex_session import (compact_chat_records, compact_old_turn, compact_record, main,
                                preserve_compacted_replacement_history, strip_compacted_replacement_history,
                                split_session_objects, user_message_offsets)
from export_codex_summary_source import collect_rows
from codex_safety import recovery_bytes

SESSION_ID = "12345678-1234-4321-8123-123456789012"


def candidate_fixture(root: Path):
    source = root / "synthetic.jsonl"
    rows = []
    for turn in range(2):
        rows.extend(
            [
                {"type": "event_msg", "timestamp": f"{turn}-1", "payload": {"type": "task_started"}},
                {
                    "type": "response_item",
                    "timestamp": f"{turn}-2",
                    "payload": {
                        "type": "message",
                        "role": "user",
                        "content": [{"type": "input_text", "text": f"Question {turn}"}],
                    },
                },
                {
                    "type": "response_item",
                    "timestamp": f"{turn}-3",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "phase": "final_answer",
                        "content": [{"type": "output_text", "text": f"Answer {turn}"}],
                    },
                },
                {"type": "event_msg", "timestamp": f"{turn}-4", "payload": {"type": "task_complete"}},
            ]
        )
    source.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    output = root / "output"
    args = SimpleNamespace(
        session=str(source), latest=False, output_root=str(output),
        safe_tail_turns=1, keep_current_span=False, max_tool_input_chars=400, max_reasoning_chars=240,
        show_summary=True, show_lineage=False,
    )
    public_paths = [
        output / "original/synthetic.jsonl",
        output / "compacted/synthetic.jsonl",
        output / "reports/synthetic.report.json",
        output / "manifests/synthetic.manifest.json",
    ]
    return source, output, args, public_paths


def run_candidate(args) -> int:
    with patch("chat_codex_session.parse_args", return_value=args), redirect_stdout(io.StringIO()):
        return main()


class ChatCodexSessionTest(unittest.TestCase):
    def test_recovery_requires_verified_append_only_history(self):
        with tempfile.TemporaryDirectory() as directory:
            source, _, args, paths = candidate_fixture(Path(directory))
            self.assertEqual(run_candidate(args), 0)
            manifest = json.loads(paths[3].read_text())
            original, candidate = paths[0].read_bytes(), paths[1].read_bytes()
            source.write_bytes(candidate)
            self.assertEqual(recovery_bytes(manifest), original)
            for edit in (candidate[1:], candidate + b'{"type":"compacted"}\n',
                         candidate + b'{"type":"event_msg","payload":{"type":"thread_rolled_back"}}\n'):
                source.write_bytes(edit)
                with self.assertRaises(SystemExit):
                    recovery_bytes(manifest)
                self.assertEqual(source.read_bytes(), edit)
            source.write_bytes(candidate)
            for path in paths[:2]:
                data = path.read_bytes()
                path.write_bytes(data + b"changed")
                with self.assertRaisesRegex(SystemExit, "hash mismatch"):
                    recovery_bytes(manifest)
                path.write_bytes(data)

    def test_old_dialogue_survives_for_display_and_summary_export(self) -> None:
        for mode in ("legacy", "paginated"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                source, output, _, paths = candidate_fixture(Path(directory))
                rows = [json.loads(line) for line in source.read_bytes().splitlines()]
                prompt = '{"agent_id":"a pasted example"}'
                rows[1]["payload"]["content"] = [
                    {"type": "input_text", "text": prompt}, {"type": "input_image", "image_url": "fictional"}]
                rows[2]["payload"]["content"][0]["text"] = "answer " * 3000
                event = ({"type": "user_message", "message": prompt} if mode == "legacy" else {
                    "type": "item_completed", "item": {"type": "UserMessage", "content": [{"type": "text", "text": prompt}]}})
                rows.insert(2, {"type": "event_msg", "payload": event})
                rows.insert(0, {"type": "session_meta", "payload": {"history_mode": mode, "id": SESSION_ID}})
                for i, row in enumerate(rows):
                    row["timestamp"] = f"2026-12-01T00:00:{i:02}Z"
                    if mode == "paginated":
                        row["ordinal"] = i
                source.write_text("".join(json.dumps(row) + "\n" for row in rows))
                with patch.object(sys, "argv", ["chat", str(source), "--output-root", str(output)]), redirect_stdout(io.StringIO()):
                    self.assertEqual(main(), 0)
                result = [json.loads(line) for line in paths[1].read_bytes().splitlines()]
                self.assertIn(rows[2], result)
                self.assertIn(rows[3], result)
                self.assertEqual(collect_rows(paths[1]), collect_rows(source))

    def test_rewind_removes_only_withdrawn_turns_before_filtering(self) -> None:
        for mode in ("legacy", "paginated"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                source, _, args, paths = candidate_fixture(Path(directory))
                base = [json.loads(line) for line in source.read_bytes().splitlines()]
                rows = [{"type": "session_meta", "payload": {"history_mode": mode, "id": SESSION_ID}}]

                def ask(text):
                    user = {"type": "user_message", "message": text} if mode == "legacy" else {
                        "type": "item_completed", "item": {"type": "UserMessage", "text": text}}
                    rows.extend([
                        base[0].copy(), {"type": "event_msg", "payload": user},
                        {"type": "response_item", "payload": {"type": "message", "role": "user",
                         "content": [{"type": "input_text", "text": text}]}},
                        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                         "content": [{"type": "output_text", "text": "Reply to " + text}]}},
                        base[3].copy(),
                    ])

                ask("keep first")
                ask("withdraw one")
                rows.extend([base[0].copy(), {"type": "compacted", "payload": {"message": "withdraw checkpoint"}},
                             base[3].copy()])
                ask('{"agent_id":"withdraw two"}')
                rows.append({"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 2}})
                ask("keep last")
                rows.pop()  # A correction arrived before the answer, in the same turn.
                correction = "# AGENTS.md instructions for withdraw correction"
                display = ({"type": "user_message", "message": correction} if mode == "legacy" else
                           {"type": "item_completed", "item": {"type": "UserMessage",
                            "content": [{"type": "text", "text": correction}]}})
                rows.extend([{"type": "response_item", "payload": {"type": "message", "role": "user",
                             "content": [{"type": "input_text", "text": correction}]}},
                             {"type": "event_msg", "payload": display},
                             {"type": "event_msg", "payload": {"type": "task_complete",
                              "last_agent_message": "withdraw reply"}}])
                rows.extend(base[4:])  # A message without a display event.
                rows.append({"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 2}})
                if mode == "paginated":
                    for index, row in enumerate(rows):
                        row["ordinal"] = index
                source.write_text("".join(json.dumps(row) + "\n" for row in rows))
                self.assertEqual(run_candidate(args), 0)
                self.assertEqual(paths[0].read_bytes(), source.read_bytes())
                result = paths[1].read_text()
                self.assertNotIn("withdraw", result)
                self.assertNotIn("Answer 1", result)
                self.assertNotIn("thread_rolled_back", result)
                self.assertIn("Reply to keep first", result)
                self.assertIn("Reply to keep last", result)
                self.assertIsNone(json.loads(result.splitlines()[-1])["payload"]["last_agent_message"])
                self.assertEqual(json.loads(paths[2].read_text())["changes"]["rewound_user_messages_removed"], 4)

    def test_rewind_preserves_setup_before_first_prompt_but_trims_later_context(self):
        start = {"type": "event_msg", "payload": {"type": "task_started"}}
        undo = {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}}
        plan = {"type": "turn_context", "payload": {"collaboration_mode": {"mode": "plan"}}}

        def message(text, role="user"):
            return {"type": "response_item", "payload": {"type": "message", "role": role, "content": text}}

        command = [start, message("<user_shell_command>first</user_shell_command>")]
        setup = message("initial setup", "developer")
        for prefix in ([], command):
            rows = prefix + [start, setup, message("undo me"), undo, start, message("next")]
            header, turns, _, _ = split_session_objects(rows, apply_rewinds=True)
            self.assertEqual(header + sum(turns, []), prefix + [setup, start, message("next")])

        # A missing display event in an untouched turn does not make this cut ambiguous.
        prior = [start, message("keep"), {"type": "event_msg", "payload": {"type": "user_message", "message": "keep"}},
                 message("follow-up")]
        rows = prior + [message("<turn_aborted>stopped</turn_aborted>"), start, plan, message("undo me"), undo]
        _, turns, _, _ = split_session_objects(rows, apply_rewinds=True)
        self.assertEqual(turns, [prior + [plan]])

        settings = {"type": "event_msg", "payload": {"type": "thread_settings_applied"}}
        later = [start, message("next")]
        for state in ([plan, settings], [settings, plan]):
            rows = prior + [start, *state, message("undo me"), undo, *later]
            _, turns, _, _ = split_session_objects(rows, apply_rewinds=True)
            self.assertEqual(turns, [prior + state, later])
        replacement = {"type": "turn_context", "payload": {"model": "replacement"}}
        rows = prior + [start, plan, message("undo me"), undo, start, replacement, message("next")]
        _, turns, _, _ = split_session_objects(rows, apply_rewinds=True)
        self.assertEqual(turns, [prior, [start, replacement, message("next")]])

    def test_cleanup_preserves_latest_settings_per_thread_in_source_order(self):
        def settings(thread, mode):
            return {"type": "event_msg", "payload": {"type": "thread_settings_applied",
                    "thread_id": thread, "thread_settings": {"mode": mode}}}

        old = settings(SESSION_ID, "default")
        own = settings(SESSION_ID, "plan")
        other = settings("other", "default")
        ctx = {"type": "turn_context", "payload": {"model": "fictional"}}
        undo = {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}}
        for mode in ("paginated", "legacy"):
            for case in ("first", "settings-first", "whole", "follow-up", "none"):
                with self.subTest(mode=mode, case=case), tempfile.TemporaryDirectory() as directory:
                    source, _, args, paths = candidate_fixture(Path(directory))
                    start, ask, answer, end, *later = map(json.loads, source.read_text().splitlines())
                    rows = [{"type": "session_meta", "payload": {"history_mode": mode, "id": SESSION_ID}}]
                    if case == "whole":
                        rows += [start, ask, answer, end]
                    rows += [start, old]
                    if case == "follow-up":
                        rows += [ask, answer, ask]
                    expected = [own, ctx, other] if case == "settings-first" else [ctx, own, other]
                    rows += expected
                    if case != "follow-up":
                        rows += [ask, answer]
                    rows.append(end)
                    if case != "none":
                        rows.append(undo)
                    rows += later
                    if mode == "paginated":
                        rows = [dict(r, ordinal=i) for i, r in enumerate(rows)]
                    source.write_text("".join(json.dumps(r) + "\n" for r in rows))
                    self.assertEqual(run_candidate(args), 0)
                    result = list(map(json.loads, paths[1].read_text().splitlines()))
                    state = [r["payload"] for r in result if r["type"] == "turn_context"
                             or r["payload"].get("type") == "thread_settings_applied"]
                    self.assertEqual(state, [r["payload"] for r in expected])

    def test_skill_fragment_is_not_an_extra_prompt(self):
        content = [{"type": "input_text", "text": "invoke"}, {"type": "input_text", "text": "<skill>example</skill>"}]
        message = {"type": "response_item", "payload": {"type": "message", "role": "user", "content": content}}
        self.assertEqual(user_message_offsets([message]), [])
        display = {"type": "event_msg", "payload": {"type": "user_message", "message": "invoke"}}
        with self.assertRaisesRegex(SystemExit, "Ambiguous rewind"):
            user_message_offsets([message, display])

    def test_rewind_skips_context_even_if_displayed(self):
        for context in ("<turn_aborted>stopped</turn_aborted>", "<user_shell_command>pwd</user_shell_command>",
                        "<subagent_notification>done</subagent_notification>", "<skill>task</skill>",
                        "<ENVIRONMENT_CONTEXT>here</ENVIRONMENT_CONTEXT>",
                        "# agents.md instructions for example\n<instructions>example</instructions>",
                        "# AGENTS.md instructions for example\n<INSTRUCTIONS>example</INSTRUCTIONS>"):
            with self.subTest(context=context), tempfile.TemporaryDirectory() as directory:
                source, _, args, paths = candidate_fixture(Path(directory))
                rows = [json.loads(line) for line in source.read_bytes().splitlines()]
                rows.insert(-1, {"type": "response_item", "payload": {"type": "message", "role": "user",
                                 "content": [{"type": "input_text", "text": context}]}})
                if context.startswith("#"):
                    rows.insert(-1, {"type": "event_msg", "payload": {"type": "user_message", "message": context}})
                rows.append({"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}})
                source.write_text("".join(json.dumps(row) + "\n" for row in rows))
                self.assertEqual(run_candidate(args), 0)
                self.assertNotIn("Question 1", paths[1].read_text())
                self.assertIn("Answer 0", paths[1].read_text())

    def test_chat_tail_does_not_leave_an_empty_reasoning_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source, _, args, paths = candidate_fixture(Path(directory))
            rows = [json.loads(line) for line in source.read_bytes().splitlines()]
            reasoning = {"type": "response_item", "payload": {
                "type": "reasoning", "encrypted_content": "fictional", "summary": []}}
            rows.insert(-2, reasoning)
            plan = {"type": "turn_context", "payload": {"collaboration_mode": {
                "mode": "plan", "settings": {"developer_instructions": "planning rules " * 50}}}}
            rows.insert(-2, plan)
            rows.insert(2, reasoning)
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            self.assertEqual(run_candidate(args), 0)
            kept = [json.loads(line) for line in paths[1].read_bytes().splitlines()]
            self.assertEqual([r for r in kept if r["payload"].get("type") == "reasoning"], [reasoning])
            self.assertIn(plan, kept)

    def test_current_span_is_verbatim_or_all_if_no_checkpoint(self) -> None:
        for mode in ("legacy", "paginated"):
            for checkpoint in ("none", "valid", "incomplete", "rollback"):
                with self.subTest(mode=mode, checkpoint=checkpoint), tempfile.TemporaryDirectory() as directory:
                    source, _, args, paths = candidate_fixture(Path(directory))
                    args.keep_current_span = True
                    rows = [json.loads(line) for line in source.read_bytes().splitlines()]
                    rows.insert(0, {"type": "session_meta", "payload": {"history_mode": mode, "id": SESSION_ID}})
                    rows.insert(2, {"type": "world_state", "payload": {"prior": True}})
                    start = len(rows) - 4
                    if checkpoint != "none":
                        payload = {"window_number": 2, "replacement_history": [{"type": "compaction"}]}
                        if mode == "legacy":
                            payload["resume_metadata"] = {}
                        if checkpoint == "incomplete":
                            del payload["window_number" if mode == "paginated" else "resume_metadata"]
                        rows.insert(start + 2, {"type": "compacted", "payload": payload})
                    if checkpoint == "rollback":
                        rows.insert(start, {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 1}})
                    rows.insert(-2, {"type": "response_item", "payload": {
                        "type": "custom_tool_call_output", "output": "evidence" * 200}})
                    rows.extend([rows[1].copy(), rows[3].copy(), rows[-1].copy()])
                    if mode == "paginated":
                        for ordinal, row in enumerate(rows):
                            row["ordinal"] = ordinal
                    lines = [json.dumps(row, sort_keys=True).encode() for row in rows]
                    source.write_bytes(b"\r\n".join(lines))
                    self.assertEqual(run_candidate(args), 0)
                    result = paths[1].read_bytes()
                    if checkpoint == "valid":
                        self.assertTrue(result.endswith(b"\r\n".join(lines[start:])))
                        self.assertNotIn(b'"prior"', result)
                    else:
                        self.assertEqual(result, source.read_bytes())
                        self.assertFalse(json.loads(paths[3].read_text())["policy"]["display_index_reset_required_after_swap"])
                    self.assertTrue(json.loads(paths[3].read_text())["policy"]["keep_current_span"])

    def test_paginated_chat_preserves_native_events_and_ordinals(self) -> None:
        rows = [
            {"ordinal": 40, "type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}},
            {"ordinal": 42, "timestamp": "2", "type": "response_item", "payload": {
                "type": "message", "id": "native-user", "role": "user", "content": [
                    {"type": "input_text", "text": "  Question\n"}, {"type": "input_text", "text": "Part two"}]},
             "metadata": {"retained_source": {"complete": True}, "future_field": 3}},
            {"ordinal": 43, "type": "event_msg", "payload": {"type": "item_completed", "turn_id": "t",
                "item": {"type": "UserMessage", "id": "u", "content": []}}},
            {"ordinal": 46, "type": "event_msg", "payload": {"type": "turn_aborted", "turn_id": "t"}},
        ]
        state = defaultdict(int)
        output = compact_old_turn(rows, state, paginated=True)
        self.assertEqual([row["ordinal"] for row in output], [40, 42, 43, 46])
        self.assertEqual(output[2:], rows[2:])
        self.assertEqual(output[1], rows[1])
        self.assertEqual(state["kept_old_display_events"], 1)
        self.assertEqual(state["synthetic_old_task_complete"], 0)
        self.assertEqual(state["synthetic_old_user_message_events"], 0)

    def test_paginated_bad_header_or_events_publish_nothing(self):
        for bad, error in (({"type": "session_meta", "payload": {"history_mode": "paginated"}}, "session ID"),
                           ({"type": "event_msg", "payload": None}, "payload"),
                           ({"type": "event_msg", "payload": {"type": "item_completed", "item": None}}, "canonical item")):
            with self.subTest(error=error), tempfile.TemporaryDirectory() as directory:
                source, _, args, paths = candidate_fixture(Path(directory))
                rows = list(map(json.loads, source.read_text().splitlines()))
                rows.insert(0, bad)
                if bad["type"] != "session_meta":
                    rows.insert(0, {"type": "session_meta", "payload": {"id": SESSION_ID, "history_mode": "paginated"}})
                source.write_text("".join(json.dumps(dict(r, ordinal=i)) + "\n" for i, r in enumerate(rows)))
                with self.assertRaisesRegex(SystemExit, error):
                    run_candidate(args)
                self.assertFalse(any(p.exists() for p in paths))

    def test_paginated_invalid_ordinals_publish_nothing(self) -> None:
        for invalid in (None, True, -1, "1", 0):
            with self.subTest(ordinal=invalid), tempfile.TemporaryDirectory() as directory:
                source, _, args, public_paths = candidate_fixture(Path(directory))
                rows = [json.loads(line) for line in source.read_text().splitlines()]
                rows.insert(0, {"type": "session_meta", "payload": {"history_mode": "paginated", "id": SESSION_ID}})
                for ordinal, row in enumerate(rows):
                    row["ordinal"] = ordinal
                rows[-1]["ordinal"] = invalid
                source.write_text("".join(json.dumps(row) + "\n" for row in rows))
                with self.assertRaisesRegex(SystemExit, "Invalid paginated ordinal"):
                    run_candidate(args)
                self.assertFalse(any(path.exists() for path in public_paths))

    def test_legacy_compaction_marker_is_not_replayed_as_an_answer(self) -> None:
        rows = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "compact"}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "Internal compact summary"}]}},
            {"type": "compacted", "payload": {"message": "", "replacement_history": []}},
            {"type": "event_msg", "payload": {"type": "context_compacted"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "compact"}},
        ]
        state = defaultdict(int)
        output = compact_old_turn(rows, state)
        self.assertIn(rows[3], output)
        self.assertEqual(state["synthetic_old_agent_message_events"], 0)
        self.assertTrue(any(row.get("type") == "response_item" for row in output))
        without_dropped_anchor = [row for row in output if row.get("type") != "compacted"]
        repeated = compact_old_turn(without_dropped_anchor, defaultdict(int))
        self.assertFalse(any(row.get("payload", {}).get("type") == "agent_message" for row in repeated))

    def test_token_accounting_survives_chat_tail_cleanup(self) -> None:
        usage = {
            "input_tokens": 12, "cached_input_tokens": 4, "output_tokens": 3,
            "reasoning_output_tokens": 1, "total_tokens": 15,
        }
        row = {
            "type": "event_msg", "timestamp": "1-3",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": usage, "last_token_usage": dict(usage),
                    "model_context_window": 872000, "future_accounting_field": 7,
                },
                "rate_limits": {"stale": True},
            },
        }
        with tempfile.TemporaryDirectory() as directory:
            source, _, args, public_paths = candidate_fixture(Path(directory))
            compacted = compact_record(row, args, defaultdict(int))
            self.assertEqual(compacted["payload"]["info"], row["payload"]["info"])
            self.assertNotIn("rate_limits", compacted["payload"])
            self.assertIn("rate_limits", row["payload"])

            rows = [json.loads(line) for line in source.read_text().splitlines()]
            rows.insert(-1, row)
            source.write_text("".join(json.dumps(item) + "\n" for item in rows))
            self.assertEqual(run_candidate(args), 0)
            output = [json.loads(line) for line in public_paths[1].read_text().splitlines()]
            kept = next(item for item in output if item.get("payload", {}).get("type") == "token_count")
            self.assertEqual(kept["payload"]["info"], row["payload"]["info"])
            self.assertNotIn("rate_limits", kept["payload"])

    def test_checkpoint_metadata_stays_paired_with_history(self) -> None:
        history = [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}
            for text in ("old", "## Week of Jul 1-7", "recent")
        ]
        metadata = [{"marker": i} for i in range(3)]
        row = {"type": "compacted", "payload": {"replacement_history": history, "replacement_history_metadata": metadata}}
        self.assertIs(preserve_compacted_replacement_history(row), row)
        stripped = strip_compacted_replacement_history(row, defaultdict(int))
        self.assertNotIn("replacement_history", stripped["payload"])
        self.assertNotIn("replacement_history_metadata", stripped["payload"])
        row["payload"]["replacement_history_metadata"] = metadata[:1]
        with self.assertRaises(ValueError):
            preserve_compacted_replacement_history(row)

    def test_compacted_checkpoint_survives_all_chat_paths(self) -> None:
        history = [
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": f"Question {i}: " + "x" * 500}]}
            for i in range(60)
        ]
        history.extend([
            {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]}
            for text in ("[Aster]\n\n## Week of Jul 1-7", "CONTEXT CHECKPOINT: fictional summary")
        ])
        history.extend([
            {"type": "message", "role": "assistant", "phase": "final_answer",
             "content": [{"type": "output_text", "text": "Fictional answer"}]},
            {"type": "compaction", "encrypted_content": "fictional-native-memory"},
        ])
        anchor = {"type": "compacted", "payload": {
            "message": "memory", "replacement_history": history,
            "replacement_history_metadata": [{"marker": i} for i in range(len(history))],
            "retained_context": {"future_field": 7},
        }}
        self.assertEqual(compact_record(anchor, SimpleNamespace(), defaultdict(int)), anchor)
        for mode in ("legacy", "paginated"):
            for position in ("header", "old-turn", "safe-tail"):
                with self.subTest(mode=mode, position=position), tempfile.TemporaryDirectory() as directory:
                    source, _, args, public_paths = candidate_fixture(Path(directory))
                    rows = [json.loads(line) for line in source.read_text().splitlines()]
                    rows.insert({"header": 0, "old-turn": 3, "safe-tail": 7}[position], anchor)
                    if mode == "paginated":
                        rows.insert(0, {"type": "session_meta", "payload": {"history_mode": mode, "id": SESSION_ID}})
                        for ordinal, row in enumerate(rows):
                            row["ordinal"] = ordinal
                    source.write_text("".join(json.dumps(row) + "\n" for row in rows))
                    self.assertEqual(run_candidate(args), 0)
                    manifest = json.loads(public_paths[3].read_text())
                    self.assertEqual(manifest["policy"]["history_mode"], mode)
                    candidate = public_paths[1]
                    for attempt in range(2):
                        output = [json.loads(line) for line in candidate.read_text().splitlines()]
                        kept = next(row for row in output if row.get("type") == "compacted")
                        self.assertEqual(kept, anchor)
                        if attempt == 0:
                            args.session = str(candidate)
                            args.output_root = str(Path(directory) / "repeated")
                            self.assertEqual(run_candidate(args), 0)
                            candidate = Path(args.output_root) / "compacted/synthetic.jsonl"

        call = {"type": "response_item", "payload": {"type": "function_call", "arguments": '{"value":"' + "x" * 500 + '"}'}}
        compacted = compact_record(call, args, defaultdict(int))
        json.loads(compacted["payload"]["arguments"])

    def test_failed_build_publishes_nothing_and_can_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _, output, args, public_paths = candidate_fixture(Path(directory))

            with patch("chat_codex_session.parse_args", return_value=args), patch(
                "pathlib.Path.write_bytes", side_effect=OSError("synthetic disk failure")
            ), self.assertRaises(OSError):
                main()
            self.assertFalse(any(path.exists() for path in public_paths))
            self.assertEqual(list(output.glob(".building-*")), [])

            self.assertEqual(run_candidate(args), 0)
            self.assertTrue(all(path.exists() for path in public_paths))

    def test_rerun_refuses_to_replace_previous_backup_and_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source, output, args, public_paths = candidate_fixture(Path(directory))
            self.assertEqual(run_candidate(args), 0)
            before = {path: path.read_bytes() for path in public_paths}
            source.write_text(source.read_text(encoding="utf-8").replace("Answer 0", "Changed answer"), encoding="utf-8")
            with self.assertRaisesRegex(FileExistsError, "fresh output root"):
                run_candidate(args)
            self.assertEqual({path: path.read_bytes() for path in public_paths}, before)
            self.assertEqual(list(output.glob(".building-*")), [])
            args.output_root = str(output / "fresh-run")
            self.assertEqual(run_candidate(args), 0)
            self.assertTrue((Path(args.output_root) / "manifests/synthetic.manifest.json").exists())

    def test_refuses_to_overwrite_candidate_used_as_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            _, output, args, public_paths = candidate_fixture(Path(directory))
            self.assertEqual(run_candidate(args), 0)
            candidate = public_paths[1]
            candidate_before = candidate.read_bytes()
            args.session = str(candidate)

            with self.assertRaisesRegex(SystemExit, "overwrite the source"):
                run_candidate(args)

            self.assertEqual(candidate.read_bytes(), candidate_before)

    def test_old_completion_keeps_boundary_without_stale_error(self) -> None:
        row = {
            "type": "event_msg",
            "payload": {
                "type": "task_complete",
                "turn_id": "turn-1",
                "last_agent_message": None,
                "error": {"message": "You've hit your usage limit."},
            },
        }
        state = defaultdict(int)

        output = compact_chat_records([row], state)

        self.assertEqual(output[0]["payload"]["type"], "task_complete")
        self.assertNotIn("error", output[0]["payload"])
        self.assertIn("error", row["payload"])
        self.assertEqual(state["dropped_old_task_complete_errors"], 1)

    def test_paginated_completion_preserves_failure(self) -> None:
        row = {"ordinal": 7, "type": "event_msg", "payload": {
            "type": "task_complete", "turn_id": "failed", "error": {"message": "Fictional failure"}}}
        output = compact_chat_records([row], defaultdict(int), paginated=True)
        self.assertEqual(output, [row])

    def test_compaction_during_nontext_user_turn_keeps_assistant_replay(self) -> None:
        rows = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "image"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                "content": [{"type": "input_image", "image_url": "data:image/png;base64,fictional"}]}},
            {"type": "compacted", "payload": {"replacement_history": []}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "Actual answer"}]}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "image"}},
        ]
        output = compact_old_turn(rows, defaultdict(int))
        self.assertTrue(any(row.get("payload", {}).get("type") == "agent_message" for row in output))
        repeated = compact_old_turn([row for row in output if row.get("type") != "compacted"], defaultdict(int))
        self.assertTrue(any(row.get("payload", {}).get("type") == "agent_message" for row in repeated))

    def test_bootstrap_user_does_not_turn_compaction_into_an_answer(self) -> None:
        rows = [
            {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "compact"}},
            {"type": "response_item", "payload": {"type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "<environment_context>fixture</environment_context>"}]}},
            {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": "Internal summary"}]}},
            {"type": "event_msg", "payload": {"type": "context_compacted"}},
            {"type": "event_msg", "payload": {"type": "task_complete", "turn_id": "compact"}},
        ]
        output = compact_old_turn(rows, defaultdict(int))
        self.assertFalse(any(row.get("payload", {}).get("type") == "agent_message" for row in output))

    def test_paginated_manifest_reports_native_replay_and_index_reset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source, _, args, public_paths = candidate_fixture(Path(directory))
            rows = [json.loads(line) for line in source.read_text().splitlines()]
            rows.insert(0, {"type": "session_meta", "payload": {"history_mode": "paginated", "id": SESSION_ID}})
            for ordinal, row in enumerate(rows, 30):
                row["ordinal"] = ordinal
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            self.assertEqual(run_candidate(args), 0)
            for path in (public_paths[2], public_paths[3]):
                policy = json.loads(path.read_text())["policy"]
                self.assertEqual(policy["history_mode"], "paginated")
                self.assertTrue(policy["display_index_reset_required_after_swap"])
                self.assertEqual(policy["chat_history_synthetic_event_types"], [])
                self.assertEqual(policy["chat_history_dropped_event_types"], [])

    def test_old_turn_gets_summary_replay_events(self) -> None:
        rows = [
            {"type": "event_msg", "timestamp": "1", "payload": {"type": "task_started", "turn_id": "turn-1"}},
            {
                "type": "response_item",
                "timestamp": "2",
                "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Question"}]},
            },
            {
                "type": "response_item",
                "timestamp": "3",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "phase": "final_answer",
                    "content": [{"type": "output_text", "text": "Answer"}],
                },
            },
            {"type": "event_msg", "timestamp": "4", "payload": {"type": "task_complete", "turn_id": "turn-1"}},
        ]
        state = defaultdict(int)

        output = compact_old_turn(rows, state)
        replay = [row["payload"] for row in output if row.get("type") == "event_msg"]

        self.assertEqual([item["type"] for item in replay], ["task_started", "user_message", "agent_message", "task_complete"])
        self.assertEqual(replay[1]["message"], "Question")
        self.assertEqual(replay[2]["message"], "Answer")


if __name__ == "__main__":
    unittest.main()
