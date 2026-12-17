import copy
import unittest
from collections import defaultdict
from types import SimpleNamespace

from claude_records import compact_record, compact_tool_use_result, validate_claude_records
from test_claude_chat_preservation import candidate, checkpoint


def row(kind, uuid, parent, content):
    return {"type": kind, "uuid": uuid, "parentUuid": parent,
            "message": {"role": kind, "content": content}}


class ClaudeRecordPreservationTest(unittest.TestCase):
    def test_older_boundary_removal_does_not_shift_support_guard(self):
        records = [row("user", "u", None, "Task"), *checkpoint("u", [], summary="first"),
                   *checkpoint("first", [], summary="second"), *checkpoint("second", []),
                   {"type": "system", "uuid": "notice", "parentUuid": "a", "subtype": "turn_duration"},
                   row("assistant", "a", "s", "Reply")]
        with self.assertRaisesRegex(ValueError, "post-leaf support"):
            candidate(records, 0)

    def test_only_carried_history_survives_from_before_the_boundary(self):
        records = [row("user", "u", None, "Task"),
                   {"type": "file-history-snapshot", "messageId": "u", "snapshot": {}},
                   row("assistant", "a", "u", "Done"),
                   {"type": "file-history-snapshot", "messageId": "a", "snapshot": {}},
                   *checkpoint("a", ["a"])]
        for turns in (0, 1):
            output, _ = candidate(records, turns)
            self.assertEqual([r["messageId"] for r in output if r["type"] == "file-history-snapshot"], ["a"])

    def test_result_across_compaction_requires_a_carried_call(self):
        u = row("user", "u", None, "Check")
        a = row("assistant", "a", "u", [{"type": "tool_use", "id": "read"}])
        result = row("user", "r", "s", [{"type": "tool_result", "tool_use_id": "read", "content": "ok"}])
        done = row("assistant", "z", "r", "Checked")
        for shape in ("list", "segment", "both"):
            records = [u, a, *checkpoint("a", ["a"], shape=shape), result, done]
            output, _ = candidate(records, 0)
            self.assertEqual([r["uuid"] for r in output], ["u", "cb-s", "s", "z"])
            self.assertNotIn("preservedMessages", output[1]["compactMetadata"])
            self.assertNotIn("preservedSegment", output[1]["compactMetadata"])
        with self.assertRaisesRegex(ValueError, "parent chain"):
            candidate([u, a, *checkpoint("a", []), result, done], 0)

    def test_result_awaiting_continuation_is_not_a_finished_exchange(self):
        u = row("user", "u", None, "Read both")
        a = row("assistant", "a", "u", [{"type": "tool_use", "id": "one"}])
        b = row("assistant", "b", "a", [{"type": "tool_use", "id": "two"}])
        a["message"]["id"] = b["message"]["id"] = "batch"
        r = row("user", "r", "a", [{"type": "tool_result", "tool_use_id": "one", "content": "first"}])
        for source in ([u, a, r], [u, a, b, r]):
            for n in (0, 1):
                with self.subTest(n=n, parallel=b in source), self.assertRaisesRegex(ValueError, "unfinished|without a result"):
                    candidate(source, n)

    def test_ordinary_rewind_records_survive_and_literal_summary_stays_a_prompt(self):
        literal = "This session is being continued from a previous conversation that ran out of context.\n\nSummary:\nExplain?"
        snap = {"type": "file-history-snapshot", "messageId": "u", "snapshot": {"messageId": "u"}}
        delta = {"type": "file-history-delta", "messageId": "u", "snapshotMessageId": "u"}
        records = [row("user", "old", None, "Earlier"), *checkpoint("old", []),
                   row("user", "u", "s", literal), snap, delta, row("assistant", "a", "u", "Answer")]
        for _ in range(2):
            records, _ = candidate(records, 0)
            self.assertIn(snap, records)
            self.assertIn(delta, records)
            prompt = next(r for r in records if r.get("uuid") == "u")
            self.assertFalse(prompt.get("isCompactSummary"))
            self.assertEqual(prompt["parentUuid"], "s")

    def test_wide_retention_does_not_restore_obsolete_replay_maps(self):
        records = [row("user", "u", None, "Start"), row("assistant", "a", "u", "First"),
                   *checkpoint("a", ["a"], summary="old"), row("user", "v", "old", "Next"),
                   row("assistant", "b", "v", "Second"), *checkpoint("b", ["b"])]
        output, _ = candidate(records, 4)
        self.assertEqual([r["uuid"] for r in output if r.get("subtype") == "compact_boundary"], ["cb-s"])
        self.assertEqual(candidate(output, 4)[0], output)

    def test_unfinished_tool_is_not_a_completed_task(self):
        records = [row("user", "u", None, "Inspect"),
                   row("assistant", "a", "u", [{"type": "tool_use", "id": "read"}])]
        with self.assertRaisesRegex(ValueError, "without a result"):
            candidate(records, 0)

    def test_preserve_tool_question_and_answer_not_ordinary_reads(self):
        records = [row("user", "u", None, "Choose a river"),
                   row("assistant", "a", "u", [
                       {"type": "tool_use", "name": "AskUserQuestion", "id": "ask", "input": {"question": "Which?"}},
                       {"type": "tool_use", "name": "Read", "id": "read"}]),
                   row("user", "r", "a", [{"type": "tool_result", "tool_use_id": "ask", "content": "Amazon" * 100},
                                         {"type": "tool_result", "tool_use_id": "read", "content": "Old map"}]),
                   row("assistant", "reply", "r", "Selected")]
        cleaned, _ = candidate(records, 0)
        for before, after in zip(records[1:3], cleaned[1:3], strict=True):
            self.assertEqual(after["message"]["content"], before["message"]["content"][:1])
        detailed, _ = candidate(records, 1)
        self.assertEqual(detailed[2]["message"]["content"][0], records[2]["message"]["content"][0])

    def test_carried_reply_keeps_history_reference_not_thinking(self):
        reply = row("assistant", "a", "u", [{"type": "thinking", "thinking": "fixture", "signature": "dummy"},
                                             {"type": "text", "text": "River"}])
        snap = {"type": "file-history-snapshot", "messageId": "a", "snapshot": {"messageId": "a"}}
        delta = {"type": "file-history-delta", "messageId": "a", "snapshotMessageId": "a"}
        records = [row("user", "u", None, "Select"), reply, snap, delta, *checkpoint("a", ["a"])]
        output, _ = candidate(records, 0)
        self.assertEqual(output[1]["message"]["content"], [{"type": "text", "text": "River"}])
        self.assertEqual(output[2:4], [snap, delta])

    def test_omitted_media_keeps_initial_user_role(self):
        records = [row("user", "u", None, [{"type": "image", "source": "fixture"}]),
                   row("assistant", "a", "u", "This is a river.")]
        cleaned, _ = candidate(records, 0)
        self.assertEqual(cleaned[0]["type"], "user")
        self.assertIn("omitted", cleaned[0]["message"]["content"])

    def test_agent_settings_are_preserved_unchanged(self):
        for selection in ("fictional-alpha", "fictional-beta", ""):
            record = {"type": "agent-setting", "agentSetting": selection,
                      "sessionId": "fictional"}
            output = compact_record(record, SimpleNamespace(), defaultdict(int))
            self.assertEqual(output, record)
            self.assertIsNot(output, record)

    def test_invocation_families_require_ids_and_ancestry(self):
        for family in ("tool_use", "server_tool_use", "mcp_tool_use"):
            records = [row("user", "u", None, "fictional question"),
                       row("assistant", "a", "u", [{"type": family, "id": "call"}]),
                       row("user", "r", "a", [{"type": "tool_result", "tool_use_id": "call"}])]
            validate_claude_records(records)
            for block, key in ((records[1]["message"]["content"][0], "id"),
                               (records[2]["message"]["content"][0], "tool_use_id")):
                for invalid in (None, "", " ", 42):
                    with self.subTest(family=family, key=key, invalid=invalid):
                        block[key] = invalid
                        with self.assertRaisesRegex(ValueError, "ID"):
                            validate_claude_records(records)
                del block[key]
                with self.assertRaisesRegex(ValueError, "ID"):
                    validate_claude_records(records)
                block[key] = "call"
            records[2]["parentUuid"] = "u"
            with self.assertRaisesRegex(ValueError, "parent chain"):
                validate_claude_records(records)

    def test_identity_and_role_without_rejecting_shells(self):
        prompt = row("user", "u", None, "fictional question")
        shell = row("assistant", "shell", "u", [])
        validate_claude_records([prompt, shell])
        shell["message"]["content"] = [{"type": "thinking", "thinking": "fictional", "signature": "fake"}]
        validate_claude_records([prompt, shell])
        for invalid in (None, "", " ", 42):
            bad = copy.deepcopy(prompt)
            bad["uuid"] = invalid
            with self.assertRaisesRegex(ValueError, "UUID"):
                validate_claude_records([bad])
        bad.pop("uuid")
        with self.assertRaisesRegex(ValueError, "UUID"):
            validate_claude_records([bad])
        for invalid in (None, {}, {"role": "assistant", "content": "fictional"}):
            bad = dict(prompt, message=invalid)
            with self.assertRaisesRegex(ValueError, "role"):
                validate_claude_records([bad])

    def test_replay_shape_and_missing_advisory_refs(self):
        prompt = row("user", "u", None, "fictional question")
        preserved = {"uuids": ["u"], "allUuids": ["absent-advisory"]}
        boundary = {"type": "system", "subtype": "compact_boundary", "uuid": "b",
                    "parentUuid": None, "logicalParentUuid": "u",
                    "compactMetadata": {"preservedMessages": preserved}}
        summary = row("user", "summary", "b", "fictional complete summary")
        summary["isCompactSummary"] = True
        records = [prompt, boundary, summary]
        validate_claude_records(records)
        for key in ("uuids", "allUuids"):
            for invalid in (None, "u", {}, [None], [42], [""], [" "]):
                with self.subTest(key=key, invalid=invalid):
                    preserved[key] = invalid
                    with self.assertRaisesRegex(ValueError, "list of nonempty strings"):
                        validate_claude_records(records)
            preserved[key] = []
            validate_claude_records(records)
            del preserved[key]
            validate_claude_records(records)
        preserved["uuids"] = ["missing-replay"]
        with self.assertRaisesRegex(ValueError, "compact UUID references"):
            validate_claude_records(records)

    def test_payload_trimming_preserves_metadata_and_is_idempotent(self):
        long = "fictional-" * 100
        result = {"stdout": long, "stderr": long, "rawOutputPath": long,
                  "file": {"filePath": long, "content": long, "backupFileName": long},
                  "content": [{"type": "text", "text": long},
                              {"type": "image", "data": long}],
                  "originalFile": long, "oldString": long, "newString": long, "result": long,
                  "filenames": [long], "tool_use_id": long, "unknown": long}
        original = copy.deepcopy(result)
        args = SimpleNamespace(max_tool_output_chars=80, max_file_history_entries=8)
        source = row("user", "u", None, "fictional dialogue")
        source["toolUseResult"] = result
        state = defaultdict(int)
        output = compact_record(source, args, state)["toolUseResult"]
        for key in ("stdout", "stderr", "originalFile", "oldString", "newString", "result"):
            self.assertIn("original length=", output[key])
        self.assertIn("original length=", output["file"]["content"])
        self.assertIn("original length=", output["content"][0]["text"])
        for key in ("rawOutputPath", "filenames", "tool_use_id", "unknown"):
            self.assertEqual(output[key], original[key])
        self.assertEqual(output["file"]["filePath"], long)
        self.assertEqual(output["file"]["backupFileName"], long)
        self.assertEqual(output["content"][1], original["content"][1])
        self.assertEqual(result, original)
        self.assertEqual(state["tool_outputs_truncated"], 8)
        self.assertEqual(compact_tool_use_result(output, 80, state), output)
        self.assertEqual(state["tool_outputs_truncated"], 8)
        self.assertIn("original length=", compact_tool_use_result(long, 80, state))


if __name__ == "__main__":
    unittest.main()
