import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from chat_codex_v3 import build_synthetic_week_turn, make_old_units, parse_weekly_summaries, run
from codex_safety import display_index_id, recovery_bytes
from export_codex_summary_source import ChatRow, collect_rows, write_exports


def turn(day: str, label: str):
    return [
        {"type": "event_msg", "timestamp": f"{day}T01:00:00Z",
         "payload": {"type": "task_started", "turn_id": label}},
        {"type": "response_item", "timestamp": f"{day}T01:00:01Z",
         "payload": {"type": "message", "role": "user",
                     "content": [{"type": "input_text", "text": f"question {label}"}]}},
        {"type": "response_item", "timestamp": f"{day}T01:00:02Z",
         "payload": {"type": "message", "role": "assistant", "phase": "final_answer",
                     "content": [{"type": "output_text", "text": f"answer {label}"}]}},
        {"type": "event_msg", "timestamp": f"{day}T01:00:03Z",
         "payload": {"type": "task_complete", "turn_id": label}},
    ]


def fixture(root: Path, days=("2026-05-01", "2026-05-08")):
    source = root / "session.jsonl"
    rows = [row for index, day in enumerate(days) for row in turn(day, str(index))]
    source.write_text("".join(json.dumps(row) + "\n" for row in rows))
    summary = root / "summaries.md"
    summary.write_text("## Week of May 1\n\nA real summary.\n")
    args = SimpleNamespace(session=str(source), latest=False, summary_file=str(summary),
                           speaker_name="Codex", output_root=str(root / "output"), safe_tail_turns=1,
                           dry_run_only=False, show_summary=False, show_lineage=False, replace_summaries=False)
    return source, summary, args


class ChatCodexV3Test(unittest.TestCase):
    def test_cleanup_and_v3_preserve_image_plan_and_inline_review(self):
        def item(kind, **data):
            return {"type": "item_completed", "item": {"type": kind, **data}}

        for mode in ("legacy", "paginated"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, _, args = fixture(root)
                sid = "12345678-1234-4321-8123-123456789012"
                rows = [{"type": "session_meta", "payload": {"id": sid, "history_mode": mode}}]
                rows.extend(turn("2026-05-01", "summarized"))
                review = turn("2026-05-08", "review")
                start, prompt, reply, end = turn("2026-05-08", "plan")
                prompt["payload"]["content"].append({"type": "input_image", "image_url": "data:image/png;base64,AA=="})
                reply["payload"]["content"][0]["text"] = "<proposed_plan>Keep me</proposed_plan>"
                enter = item("EnteredReviewMode", review="Check this")
                leave = item("ExitedReviewMode", review_output="Reviewed")
                if mode == "legacy":
                    enter = {"type": "entered_review_mode", "review": "Check this"}
                    leave = {"type": "exited_review_mode", "review_output": "Reviewed"}
                plan = item("Plan", text="Keep me")
                def event(payload):
                    return {"type": "event_msg", "timestamp": start["timestamp"], "payload": payload}

                rows.extend([event(enter), *review[:2], event(leave), *review[2:],
                             start, prompt, event(plan), reply, end])
                rows.extend(turn("2026-05-09", "tail"))  # Exercise cleaning, not just untouched tail data.
                if mode == "paginated":
                    rows = [dict(r, ordinal=i) for i, r in enumerate(rows)]
                source.write_text("".join(json.dumps(r) + "\n" for r in rows))
                subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("chat_codex_session.py")),
                                str(source), "--output-root", str(root / "chat")], check=True, stdout=subprocess.DEVNULL)
                for candidate in (root / "chat/compacted/session.jsonl", Path(run(args)["compacted_copy"])):
                    payloads = [json.loads(line)["payload"] for line in candidate.read_text().splitlines()]
                    expected = [enter, leave, prompt["payload"], plan, reply["payload"]]
                    self.assertEqual([p for p in payloads if p in expected], expected, candidate)
                    self.assertFalse(any(p.get("type") == "agent_message" and
                                         "<proposed_plan>" in p["message"] for p in payloads))

    def test_paginated_summary_display_extension_and_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, summary, args = fixture(root, ("2026-05-01", "2026-05-08", "2026-05-15"))
            sid = "12345678-1234-4321-8123-123456789012"
            rows = [{"type": "session_meta", "payload": {"id": sid, "history_mode": "paginated"}}]
            for row in map(json.loads, source.read_text().splitlines()):
                rows.append(row)
                if row["type"] == "response_item":
                    payload = row["payload"]
                    text = payload["content"][0]["text"]
                    user = payload["role"] == "user"
                    rows.append({"type": "event_msg", "timestamp": row["timestamp"], "payload": {
                        "thread_id": sid, "turn_id": text[-1], "type": "item_completed", "item": {
                            "type": "UserMessage" if user else "AgentMessage", "id": text,
                            "content": [{"type": "text" if user else "Text", "text": text}]}}})
            rows.append({"type": "token_usage_record", "payload": {}})
            for n, row in enumerate(rows):
                row["ordinal"] = n * 3
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            for i, (date, body, expected) in enumerate((
                ("1", "First", ["First", "question 1", "answer 1"]),
                ("8", "Second", ["First", "Second"]),
                ("1-8", "Dossier", ["Dossier"]),
            )):
                summary.write_text(f"## Period of May {date}, 2026\n\n{body}")
                args.output_root = str(root / str(i))
                args.replace_summaries = i == 2
                report = run(args)
                self.assertEqual(report["policy"]["display_index_id"], sid)
                self.assertTrue(report["policy"]["display_index_reset_required_after_swap"])
                source.write_bytes(Path(report["compacted_copy"]).read_bytes())
                output = list(map(json.loads, source.read_text().splitlines()))
                ordinals = [row["ordinal"] for row in output]
                self.assertEqual(ordinals, sorted(set(ordinals)))
                self.assertGreaterEqual(ordinals[-1], rows[-1]["ordinal"])
                display = [r["payload"]["item"] for r in output if r["payload"].get("type") == "item_completed"]
                messages = [r.text for r in collect_rows(source)]
                self.assertEqual([item["content"][0]["text"] for item in display], messages)
                self.assertEqual([text.splitlines()[-1] for text in messages], expected + ["question 2", "answer 2"])
                self.assertEqual([x["id"] for x in display[-2:]], ["question 2", "answer 2"])
                self.assertEqual(len({x["id"] for x in display}), len(display))

    def test_paginated_v3_rejects_damaged_or_linked_history(self):
        with tempfile.TemporaryDirectory() as directory:
            source, _, args = fixture(Path(directory))
            meta = {"history_mode": "paginated", "id": "12345678-1234-4321-8123-123456789012"}
            rows = [{"type": "session_meta", "payload": meta}, *map(json.loads, source.read_text().splitlines())]
            for n, row in enumerate(rows):
                row["ordinal"] = n
            for problem, header, last in (
                ("ordinal", meta, 1),
                ("session ID", {"history_mode": "paginated"}, len(rows)),
                ("Cannot rebuild a linked history", dict(meta, history_base={"thread_id": "earlier"}), len(rows)),
            ):
                rows[0]["payload"] = header
                rows[-1]["ordinal"] = last
                source.write_text("".join(json.dumps(row) + "\n" for row in rows))
                with self.assertRaisesRegex(SystemExit, problem):
                    run(args)
                self.assertFalse(Path(args.output_root).exists())

    def test_detached_revert_keeps_the_file_id_for_the_display_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            source, _, args = fixture(Path(directory))
            sid = "12345678-1234-4321-8123-123456789012"
            file_id = "98765432-1234-4321-8123-123456789012"
            rows = [{"type": "session_meta", "payload": {"id": sid, "history_mode": "paginated"}},
                    *map(json.loads, source.read_text().splitlines())]
            detached = source.with_name(f"rollout-2026-05-08T01-00-00-{sid}_{file_id}.jsonl")
            detached.write_text("".join(json.dumps(dict(r, ordinal=i)) + "\n" for i, r in enumerate(rows)))
            args.session = str(detached)
            self.assertEqual(run(args)["policy"]["display_index_id"], file_id)

            malformed = detached.with_name(detached.name.replace(file_id, "not-a-uuid"))
            detached.rename(malformed)
            with self.assertRaisesRegex(SystemExit, "file ID"):
                display_index_id(malformed)

            rows[0]["payload"]["history_base"] = {"thread_id": "earlier"}
            source.write_text(json.dumps(rows[0]) + "\n")
            with self.assertRaisesRegex(SystemExit, "original Codex store"):
                display_index_id(source)

    def test_review_across_midnight_uses_the_review_turn_date(self):
        with tempfile.TemporaryDirectory() as directory:
            source, _, args = fixture(Path(directory))
            rows = list(map(json.loads, source.read_text().splitlines()))
            marker = {"type": "event_msg", "timestamp": "2026-05-01T23:59:59Z",
                      "payload": {"type": "entered_review_mode", "turn_id": "review"}}
            rows.insert(4, marker)
            source.write_text("".join(json.dumps(r) + "\n" for r in rows))
            self.assertEqual(collect_rows(source)[-1].turn_start.day, 8)
            candidate = Path(run(args)["compacted_copy"])
            self.assertIn(marker, list(map(json.loads, candidate.read_text().splitlines())))

    def test_infer_new_year_before_validating_leap_day(self):
        weeks = parse_weekly_summaries("## Week of Dec 28-Jan 3\n\nA\n## Week of Feb 28-29\n\nB", 2027)
        self.assertEqual(weeks[-1].end.isoformat(), "2028-02-29")

    def test_settings_and_size_follow_the_thread_not_the_imported_week(self):
        with tempfile.TemporaryDirectory() as directory:
            source, summary, args = fixture(Path(directory))
            rows = [json.loads(line) for line in source.read_text().splitlines()]
            rows[0]["payload"]["model_context_window"] = 100
            rows[4]["payload"]["model_context_window"] = 9000
            rows.insert(0, {"type": "session_meta", "payload": {"id": "mine", "dynamic_tools": [{"name": "stale"}]}})
            rows.insert(-1, {"type": "compacted", "payload": {"resume_metadata": {
                "dynamic_tools": {"thread_id": "mine", "tools": []}}}})
            rows.insert(-1, {"type": "turn_context", "payload": {"model": "source"}})
            snapshots = [{"type": "event_msg", "payload": {"type": "thread_settings_applied",
                          "thread_id": owner, "thread_settings": {"model": name}}}
                         for owner, name in (("mine", "old"), ("mine", "new"), ("other", "foreign"))]
            source.write_text("".join(json.dumps(row) + "\n" for row in rows + snapshots[-1:]))
            with self.assertRaisesRegex(SystemExit, "settings.*model and effort"):
                run(args)
            source.write_text("".join(json.dumps(row) + "\n" for row in rows + snapshots))
            result = run(args)
            out = [json.loads(line) for line in Path(result["compacted_copy"]).read_text().splitlines()]
            self.assertEqual([r for r in out if r in snapshots], snapshots[1:2])
            self.assertEqual(out[0]["payload"]["dynamic_tools"], [])
            self.assertEqual(result["model_context_window"], 9000)
            text = "[Codex]\n\n" + summary.read_text().strip() + "question 1answer 1"
            self.assertEqual(result["estimated_dialogue_tokens"], (len(text) + 3) // 4)

    def test_bom_and_trailing_helper_do_not_hide_the_first_block_or_last_prompt(self):
        self.assertEqual(len(parse_weekly_summaries("\ufeff## Week of May 1\nA\n## Week of May 8\nB", 2026)), 2)
        with tempfile.TemporaryDirectory() as directory:
            source, summary, args = fixture(Path(directory))
            helper = turn("2026-05-10", "helper")
            helper[1]["payload"]["content"][0]["text"] = "<subagent_notification>done</subagent_notification>"
            with source.open("a") as f:
                f.writelines(json.dumps(r) + "\n" for r in helper)
            summary.write_text("## Period of May 1-8, 2026\nAll")
            with self.assertRaisesRegex(SystemExit, "protected turn"):
                run(args)

    def test_repeated_date_needs_explicit_year(self):
        with tempfile.TemporaryDirectory() as directory:
            days = ("2026-05-01", "2027-05-01", "2027-05-08")
            _, summary, args = fixture(Path(directory), days)
            with self.assertRaisesRegex(SystemExit, "year"):
                run(args)
            self.assertFalse(Path(args.output_root).exists())
            summary.write_text("## Period of May 1, 2027\n\nLater memory.\n")
            candidate = Path(run(args)["compacted_copy"])
            self.assertEqual([r.text for r in collect_rows(candidate)],
                             ["question 0", "answer 0", "[Codex]\n\n" + summary.read_text().strip(),
                              "question 2", "answer 2"])

    def test_refuses_to_span_an_authored_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            source, summary, args = fixture(Path(directory))
            old = turn("2026-05-02", "old")
            old[1]["payload"]["content"][0]["text"] = "[Codex]\n\n## Week of Apr 25, 2026\n\nRed."
            rows = turn("2026-05-01", "start") + old + turn("2026-05-03", "update") + turn("2026-05-10", "tail")
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            summary.write_text("## Week of May 1-7, 2026\n\nChanged to blue.\n")
            with self.assertRaisesRegex(SystemExit, "authored summary"):
                run(args)
            self.assertFalse(Path(args.output_root).exists())

    def test_rewind_crossing_summary_week_applies_before_export_and_import(self):
        with tempfile.TemporaryDirectory() as directory:
            source, summary, args = fixture(Path(directory))
            undo = {"type": "event_msg", "payload": {"type": "thread_rolled_back", "num_turns": 2}}
            rows = (turn("2026-05-01", "removed") + turn("2026-05-08", "also removed") + [undo] +
                    turn("2026-05-09", "keep") + turn("2026-05-16", "latest"))
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            summary.write_text("## Week of May 8-14, 2026\n\nRemember this.\n")
            candidate = Path(run(args)["compacted_copy"])
            self.assertNotIn("removed", candidate.read_text())
            self.assertEqual([r.text for r in collect_rows(source)],
                             ["question keep", "answer keep", "question latest", "answer latest"])
            events = [json.loads(line)["payload"] for line in candidate.read_text().splitlines()]
            self.assertEqual([e["message"] for e in events if e["type"] == "user_message"],
                             [collect_rows(candidate)[0].text])

    def test_extension_preserves_authored_summaries_with_import_timestamps(self):
        for position, heading in ((p, h) for p in ("header", "turn") for h in (
            "## Period of Apr 1-7, 2026", "##  Period of Apr 1-7, 2026",
            "##\tWeek of Apr 1-7, 2026", "## Week of\tApr 1-7, 2026",
        )):
            with self.subTest(position=position, heading=heading), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                source, summary, args = fixture(root, ("2026-05-08", "2026-05-15"))
                rows = [json.loads(line) for line in source.read_text().splitlines()]
                week = parse_weekly_summaries(heading + "\n\nOriginal authored memory.", 2026)[0]
                units = make_old_units([], [rows[:4]], [datetime(2026, 5, 8, tzinfo=timezone.utc)])
                generated = build_synthetic_week_turn(week, units, source, 0, "Aster")
                original = [generated[1]] if position == "header" else generated
                rows[0:0] = original
                source.write_text("".join(json.dumps(row) + "\n" for row in rows))
                summary.write_text("## Week of May 8, 2026\n\nNew authored memory.\n")
                args.speaker_name = "Aster"
                report = run(args)
                output = [json.loads(line) for line in Path(report["compacted_copy"]).read_text().splitlines()]
                self.assertEqual(output[:len(original)], original)
                self.assertEqual(report["warnings"], [])
                self.assertEqual(report["changes"]["inserted_week_summaries"], 1)
                self.assertFalse(any("question 0" in json.dumps(row) for row in output))
                self.assertTrue(any("question 1" in json.dumps(row) for row in output))

    def test_clean_reconstruction_keeps_dialogue_not_checkpoint_or_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            source, _, args = fixture(Path(directory))
            rows = [json.loads(line) for line in source.read_text().splitlines()]
            anchor = {"type": "compacted", "payload": {
                "message": "Fictional readable summary",
                "replacement_history": [{"type": "compaction", "encrypted_content": "fictional-memory"}],
                "replacement_history_metadata": [{"marker": 0}],
                "future_field": 7,
            }}
            rows.insert(0, {"type": "session_meta", "payload": {"id": "fictional"}})
            marker = {"type": "event_msg", "payload": {"type": "context_compacted"}}
            rows[-2:-2] = [
                dict(turn("2026-05-08", "internal")[2], metadata={"compaction_output": True}),
                anchor, marker, {"type": "world_state", "payload": {"full": True}},
                {"type": "turn_context", "payload": {"multi_agent_version": "v2"}},
                {"type": "response_item", "payload": {"type": "function_call_output", "output": "old"}},
                {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": "old"}},
                {"type": "response_item", "payload": {"type": "message", "role": "user",
                 "content": "<environment_context>old</environment_context>"}},
            ]
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            before = source.read_bytes()
            report = run(args)
            output = [json.loads(line) for line in Path(report["compacted_copy"]).read_text().splitlines()]
            self.assertEqual(output[0]["payload"], {"id": "fictional", "multi_agent_version": "v2"})
            expected = turn("2026-05-08", "1")
            expected.insert(2, marker)
            self.assertEqual(output[5:], expected)
            self.assertEqual(source.read_bytes(), before)

    def test_dossier_replaces_only_whole_periods_using_heading_dates(self):
        with tempfile.TemporaryDirectory() as directory:
            source, summary, args = fixture(Path(directory))
            rows = [json.loads(line) for line in source.read_text().splitlines()]
            week = parse_weekly_summaries("## Week of Apr 1-7, 2026\n\nPrior week.", 2026)[0]
            units = make_old_units([], [rows[:4]], [datetime(2026, 5, 1, tzinfo=timezone.utc)])
            old = build_synthetic_week_turn(week, units, source, 0, "Scout")
            for row in old:
                row["timestamp"] = "2026-06-01T00:00:00Z"
            source.write_text("".join(json.dumps(row) + "\n" for row in old + rows))
            args.replace_summaries = True
            summary.write_text("## Period of Apr 1-May 1\n\nDossier.")
            with self.assertRaisesRegex(SystemExit, "year"):
                run(args)
            summary.write_text("## Period of Apr 4-May 1, 2026\n\nDossier.")
            with self.assertRaisesRegex(SystemExit, "partially"):
                run(args)
            summary.write_text("## Period of Apr 1-May 1, 2026\n\nDossier.")
            source.write_text(source.read_text().replace("Apr 1-7, 2026", "Apr 1-7"))
            with self.assertRaisesRegex(SystemExit, "Ambiguous prior summary year"):
                run(args)
            combined = json.loads(json.dumps(old))
            combined[1]["payload"]["content"][0]["text"] += "\n## Week of May 2, 2026\n\nLater."
            source.write_text("".join(json.dumps(row) + "\n" for row in combined + rows))
            with self.assertRaisesRegex(SystemExit, "standalone"):
                run(args)
            source.write_text("".join(json.dumps(row) + "\n" for row in old + rows))
            result = run(args)
            self.assertEqual([row.text for row in collect_rows(Path(result["compacted_copy"]))],
                             ["[Codex]\n\n" + summary.read_text(), "question 1", "answer 1"])
            self.assertIn("Prior week.", Path(result["original_copy"]).read_text())
            rebuilt = [json.loads(line) for line in Path(result["compacted_copy"]).read_text().splitlines()]
            self.assertLessEqual(rebuilt[0]["timestamp"], rebuilt[3]["timestamp"])

    def test_summary_coverage_and_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            source, summary, args = fixture(Path(directory))
            week = parse_weekly_summaries("## Week of May 8, 2026\n\nEarlier.", 2026)[0]
            units = make_old_units([], [turn("2026-05-08", "old")], [datetime(2026, 5, 8, tzinfo=timezone.utc)])
            old = build_synthetic_week_turn(week, units, source, 0, "Scout")
            rows = turn("2026-05-01", "first") + old
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            summary.write_text("## Period of May 1-8, 2026\n\nDossier.")
            args.dry_run_only = True
            with self.assertRaisesRegex(SystemExit, "overlaps"):
                run(args)
            args.safe_tail_turns = 2
            rows.extend(turn("2026-05-10", "latest"))
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            summary.write_text("## Week of May 1, 2026\n\nFirst")
            with self.assertRaisesRegex(SystemExit, "protected turn"):
                run(args)
            args.safe_tail_turns = 1
            summary.write_text("## Period of May 1-8, 2026\n\nDossier.")
            old[-1]["payload"] = {"type": "turn_aborted"}
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            args.replace_summaries = True
            with self.assertRaisesRegex(SystemExit, "authored"):
                run(args)
            args.dry_run_only = False
            source.write_text("".join(json.dumps(row) + "\n" for row in old[1:3] + turn("2026-05-10", "keep")))
            with self.assertRaisesRegex(SystemExit, "authored"):
                run(args)
            self.assertFalse(Path(args.output_root).exists())

    def test_hidden_setup_and_compactor_output_are_not_recent_dialogue(self):
        with tempfile.TemporaryDirectory() as directory:
            source, _, args = fixture(Path(directory))
            msgs = turn("2026-05-08", "keep")
            pasted = "<environment_context>pasted</environment_context>"
            msgs[1]["payload"]["content"][0]["text"] = pasted
            msgs.insert(2, {"type": "event_msg", "payload": {"type": "user_message", "message": pasted}})
            compact = turn("2026-05-07", "internal")
            compact[1]["payload"]["content"][0]["text"] = "[Compacted duplicate AGENTS instructions.]"
            compact.insert(2, {"type": "event_msg", "payload": {"type": "context_compacted"}})
            mixed = turn("2026-05-09", "mixed")
            mixed[1]["payload"]["content"].append({"type": "input_text", "text": "<skill>extra</skill>"})
            rows = turn("2026-05-01", "old") + compact + msgs + mixed
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            self.assertEqual([row.text for row in collect_rows(source)][2:],
                             [pasted, "answer keep", "question mixed<skill>extra</skill>", "answer mixed"])
            out = [json.loads(s) for s in Path(run(args)["compacted_copy"]).read_text().splitlines()]
            self.assertEqual([r for r in out[4:] if r["type"] == "response_item"],
                             [msgs[1], msgs[3], mixed[1], mixed[2]])

    def test_wrapper_origin_when_display_event_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            source, _, args = fixture(Path(directory))
            rows = turn("2026-05-01", "old")
            for kind in ("environments.environment_context", "user.text", "ordered"):
                message = turn("2026-05-08", kind)
                payload = message[1]["payload"]
                payload["content"][0]["text"] = f"<environment_context>{kind}</environment_context>"
                if kind == "ordered":
                    message[1]["metadata"] = {"user_input_order": 0}
                else:
                    payload["internal_chat_message_metadata_passthrough"] = {"content_item_kinds": [kind]}
                rows.extend(message)
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            for path in (source, Path(run(args)["compacted_copy"])):
                self.assertEqual([r.text for r in collect_rows(path) if r.text.startswith("<environment_context>")],
                                 ["<environment_context>user.text</environment_context>",
                                  "<environment_context>ordered</environment_context>"])

    def test_rejects_empty_and_overlapping_summaries(self):
        for heading in ("##Week of May 8", "## Week of", "## Period of May 8-Xyz 10"):
            with self.subTest(heading=heading), self.assertRaisesRegex(ValueError, "heading"):
                parse_weekly_summaries(f"## Week of May 1\nfirst\n{heading}\nsecond", 2026)
        with self.assertRaisesRegex(ValueError, "non-empty body"):
            parse_weekly_summaries("## Week of May 1\n", 2026)
        with self.assertRaisesRegex(ValueError, "overlap"):
            parse_weekly_summaries("## Week of May 1-7\nfirst\n## Period of May 7-8\nsecond", 2026)

    def test_compaction_is_not_a_protected_or_summarizable_exchange(self):
        with tempfile.TemporaryDirectory() as directory:
            source, summary, args = fixture(Path(directory))
            marker = turn("2026-05-10", "compact")
            marker[1:3] = [{"type": "event_msg", "payload": {"type": "context_compacted"}}]
            with source.open("a") as f:
                f.writelines(json.dumps(row) + "\n" for row in marker)
            args.dry_run_only = True
            for day, error in ((8, "protected turn"), (10, "No old-history")):
                summary.write_text(f"## Week of May {day}, 2026\n\nOne decision.")
                with self.assertRaisesRegex(SystemExit, error):
                    run(args)
            with source.open("a") as f:
                f.writelines(json.dumps(row) + "\n" for day in (11, 12) for row in turn(f"2026-05-{day}", str(day)))
            summary.write_text("## Period of May 8-11, 2026\n\nTwo exchanges.")
            self.assertEqual(run(args)["changes"]["matched_old_turns"], 2)

    def test_rejects_noncontiguous_date_mapping(self):
        with tempfile.TemporaryDirectory() as directory:
            _, _, args = fixture(Path(directory), ("2026-05-01", "2026-05-08", "2026-05-02", "2026-05-10"))
            args.summary_file = str(Path(directory) / "summaries.md")
            Path(args.summary_file).write_text("## Week of May 1-2\n\nSummary.\n")
            with self.assertRaisesRegex(SystemExit, "not contiguous"):
                run(args)

    def test_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            _, summary, args = fixture(Path(directory))
            args.dry_run_only = True
            report = run(args)
            self.assertIsNone(report["manifest_path"])
            summary.write_text("## Week of May 1-8, 2026\n\nIncludes the protected turn.\n")
            with self.assertRaisesRegex(SystemExit, "protected turn"):
                run(args)
            args.summary_file = None
            with self.assertRaisesRegex(SystemExit, "requires --summary-file"):
                run(args)
            self.assertFalse(Path(args.output_root).exists())

    def test_refuses_empty_map_and_source_collision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            _, summary, args = fixture(root)
            summary.write_text("## Week of Apr 1\n\nWrong period.\n")
            with self.assertRaisesRegex(SystemExit, "No old-history turns matched"):
                run(args)

            summary.write_text("## Week of May 1\n\nA real summary.\n")
            report = run(args)
            candidate = Path(report["compacted_copy"])
            before = candidate.read_bytes()
            args.session = str(candidate)
            with self.assertRaisesRegex(ValueError, "collide"):
                run(args)
            self.assertEqual(candidate.read_bytes(), before)

    def test_cross_midnight_turn_stays_in_start_day(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rows = [
                ChatRow(datetime(2026, 5, 1, 23, 59, tzinfo=timezone.utc), "user", 1, 1, "", "question"),
                ChatRow(datetime(2026, 5, 2, 0, 1, tzinfo=timezone.utc), "assistant", 1, 1, "final_answer", "answer"),
            ]
            output, count = write_exports(rows, root / "source.jsonl", root / "export", "raw", "phase_then_heuristic")
            self.assertEqual(count, 2)
            may1 = (output / "2026-05-01.md").read_text()
            self.assertIn("question", may1)
            self.assertIn("answer", may1)
            self.assertFalse((output / "2026-05-02.md").exists())

    def test_export_uses_task_started_day(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "session.jsonl"
            rows = turn("2026-05-02", "late")
            rows[0]["timestamp"] = "2026-05-01T23:59:59Z"
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            exported = collect_rows(source)
            self.assertTrue(all(row.turn_start.date().isoformat() == "2026-05-01" for row in exported))

    def test_hidden_followup_does_not_replace_the_previous_days_answer(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "session.jsonl"
            followup = turn("2026-05-02", "helper")
            followup[1]["payload"]["content"][0]["text"] = "<subagent_notification>done</subagent_notification>"
            rows = turn("2026-05-01", "real") + followup
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            output, _ = write_exports(collect_rows(source), source, root / "out", "collapsed", "phase_then_heuristic")
            self.assertIn("answer real", (output / "2026-05-01.md").read_text())
            self.assertIn("answer helper", (output / "2026-05-02.md").read_text())

    def test_export_preserves_message_whitespace(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "session.jsonl"
            rows = turn("2026-05-01", "code")
            rows[1]["payload"]["content"] = [{"type": "input_text", "text": "    return False\n"},
                                             {"type": "input_text", "text": "    return True  \n"}]
            rows[2]["payload"]["content"] = "\tanswer  \n"
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            for mode in ("raw", "collapsed"):
                output, _ = write_exports(collect_rows(source), source, root / mode, mode, "phase_only")
                day = (output / "2026-05-01.md").read_text()
                self.assertIn("| user\n\n    return False\n    return True  \n\n\n## ", day)
                self.assertTrue(day.endswith("| assistant\n\n\tanswer  \n\n\n"))

    def test_export_refuses_to_mix_daily_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, _, _ = fixture(root)
            rows = collect_rows(source)
            output, _ = write_exports(rows, source, root, "raw", "phase_only")
            self.assertEqual(output.stat().st_mode & 0o077, 0)
            before = (output / "INDEX.md").read_bytes()
            with self.assertRaisesRegex(SystemExit, "already exists"):
                write_exports(rows[:2], source, root, "collapsed", "phase_only")
            self.assertEqual((output / "INDEX.md").read_bytes(), before)

    def test_recovery_has_one_setup_and_preserves_later_work(self):
        shell = (b'{"type":"response_item","payload":{"type":"message","role":"user",'
                 b'"content":"<user_shell_command>echo first</user_shell_command>"}}\n')
        setup = (b'{"type":"response_item","payload":{"type":"additional_tools","role":"developer"}}\n'
                 b'{"type":"world_state","payload":{"full":true}}\n'
                 b'{"type":"turn_context","payload":{"multi_agent_version":"v2"}}\n')
        later = b'{"type":"response_item","payload":{"role":"user","type":"message","content":"new"}}\n'
        for existing in (False, True):
            with self.subTest(existing=existing), tempfile.TemporaryDirectory() as directory:
                source, _, args = fixture(Path(directory))
                if existing:
                    source.write_bytes(setup + source.read_bytes())
                original = source.read_bytes()
                report = run(args)
                manifest = json.loads(Path(report["manifest_path"]).read_text())
                source.write_bytes(Path(report["compacted_copy"]).read_bytes() + shell + setup + later)
                self.assertEqual(recovery_bytes(manifest), original + shell + (b"" if existing else setup) + later)

    def test_recovery_preserves_plan_baseline_until_explicit_mode_change(self):
        plan = b'{"type":"turn_context","payload":{"collaboration_mode":{"mode":"plan"}}}\n'
        default = b'{"type":"turn_context","payload":{"model":"example"}}\n'
        first = b'{"type":"response_item","payload":{"role":"user","type":"message","content":"one"}}\n'
        second = first.replace(b"one", b"two")
        explicit = plan.replace(b'"plan"', b'"default"')
        for baseline, resumed, retained in ((plan, default, b""), (plan, explicit, b""),
                                            (plan + default, default, default)):
            with self.subTest(baseline=baseline), tempfile.TemporaryDirectory() as directory:
                source, _, args = fixture(Path(directory))
                original = baseline + source.read_bytes()
                source.write_bytes(original)
                report = run(args)
                manifest = json.loads(Path(report["manifest_path"]).read_text())
                candidate = Path(report["compacted_copy"]).read_bytes()
                source.write_bytes(candidate + resumed + first + resumed + second + plan)
                self.assertEqual(recovery_bytes(manifest), original + first + retained + second + plan)

    def test_export_preserves_corrections_and_assistant_only_replies_in_source_order(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "session.jsonl"
            first = turn("2026-05-08", "first")
            first[2]["timestamp"] = first[0]["timestamp"]
            correction = turn("2026-05-02", "correction")
            correction[2]["payload"].pop("phase")
            text = "The correction is BELL. I'll check the schedule tomorrow."
            correction[2]["payload"]["content"][0]["text"] = text
            reply = turn("2026-05-08", "helper")
            reply[1]["payload"]["content"][0]["text"] = "<subagent_notification>done</subagent_notification>"
            for event in ({"type": "context_compacted"}, {"type": "agent_message", "message": "answer helper"}):
                reply.insert(-1, {"type": "event_msg", "payload": event})
            rows = first + correction + reply
            source.write_text("".join(json.dumps(row) + "\n" for row in rows))
            collected = collect_rows(source)
            for mode in ("raw", "collapsed"):
                with self.subTest(mode=mode):
                    output, count = write_exports(collected, source, root / mode, mode, "phase_then_heuristic")
                    self.assertEqual(count, 5)
                    index = (output / "INDEX.md").read_text().split("## Read Order\n", 1)[1]
                    files = [line.split("](", 1)[1].split(")", 1)[0] for line in index.splitlines() if "](" in line]
                    self.assertEqual(len(files), 3)
                    pages = [(output / name).read_text() for name in files]
                    self.assertLess(pages[0].index("question first"), pages[0].index("answer first"))
                    self.assertIn(text, pages[1])
                    self.assertLess(pages[1].index("question correction"), pages[1].index(text))
                    self.assertIn("answer helper", pages[2])


if __name__ == "__main__":
    unittest.main()
