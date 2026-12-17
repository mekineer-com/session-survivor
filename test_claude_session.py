import fcntl
import json
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest

from artifact_publish import publish_artifacts
from chat_claude_session import (
    active_branch_records,
    compact_chat_records,
    conversation_roots,
    is_user_turn_start,
    safe_tail_start_index,
)
from claude_records import (
    backfill_assistant_models,
    compact_file_history_snapshot,
    compact_record,
    validate_claude_records,
)
from test_claude_chat_preservation import candidate


def row(kind, row_uuid, parent, content, **extra):
    message = {"role": kind, "content": content}
    message.update(extra.pop("message_extra", {}))
    return {"type": kind, "uuid": row_uuid, "parentUuid": parent,
            "timestamp": "2026-01-01T00:00:00Z", "message": message, **extra}


def tool_task():
    return [row("user", "u", None, "Check the map"),
            row("assistant", "a", "u", [{"type": "tool_use", "id": "read", "name": "Read", "input": {}}]),
            row("user", "r", "a", [{"type": "tool_result", "tool_use_id": "read", "content": "Coast"}])]


class ClaudeSessionTest(unittest.TestCase):
    def test_only_human_queued_prompts_survive_once_in_order(self):
        prompt = "Include the islands"
        for provenance, human in [({}, True), ({"humanTurn": True, "origin": {"kind": "human"}}, True),
                                  ({"origin": {"kind": "task-notification"}}, False)]:
            with self.subTest(provenance=provenance):
                records = [*tool_task(),
                           {"type": "queue-operation", "operation": "remove", "reason": "absorbed_mid_turn",
                            "commandUuid": "source", "deliveryId": "delivery", "content": prompt},
                           {"type": "attachment", "uuid": "q", "parentUuid": "r",
                            "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": prompt,
                                           "source_uuid": "source", "delivery_id": "delivery", **provenance}},
                           row("assistant", "reply", "q", "Map checked")]
                output, _ = candidate(records, turns=0)
                dialogue = []
                for r in output:
                    if "message" in r:
                        dialogue.append((r["type"], r["message"]["content"]))
                    elif r.get("attachment", {}).get("type") == "queued_command":
                        dialogue.append(("user", r["attachment"]["prompt"]))
                follow_up = [("user", prompt)] if human else []
                self.assertEqual(dialogue, [("user", "Check the map"), *follow_up, ("assistant", "Map checked")])
                self.assertEqual(json.dumps(output).count(prompt), int(human))
                if human:
                    detailed, _ = candidate(records, turns=1)
                    self.assertEqual(json.dumps(detailed).count(prompt), 1)
                    self.assertIn("a", [r.get("uuid") for r in detailed])

    def test_title_lookup_after_cleanup(self):
        generated = {"type": "ai-title", "sessionId": "fictional", "aiTitle": "Coastal charts"}
        custom = {"type": "custom-title", "sessionId": "fictional", "customTitle": "Atlas"}
        older = dict(generated, aiTitle="Draft")
        for titles, expected in [([older, generated], "Coastal charts"), ([custom, generated], "Atlas")]:
            with self.subTest(title=expected):
                output, _ = candidate([*titles, row("user", "u", None, "Check the map"),
                                       row("assistant", "a", "u", "Map checked")], turns=0)
                lookup = {r["type"]: r for r in output if r.get("sessionId") == "fictional"}
                title = lookup.get("custom-title", {}).get("customTitle") or lookup.get("ai-title", {}).get("aiTitle")
                self.assertEqual(title, expected)

    def test_rename_does_not_start_a_turn_but_pasted_wrapper_does(self):
        wrapper = ("<command-name>/rename</command-name>\n<command-message>rename</command-message>\n"
                   "<command-args>Atlas</command-args>")
        task = [*tool_task(), row("assistant", "reply", "r", "Map checked")]
        command = [row("user", "hint", "reply", "<local-command-caveat>Local</local-command-caveat>", isMeta=True),
                   row("user", "cmd", "hint", wrapper),
                   row("user", "out", "cmd", "<local-command-stdout>Renamed</local-command-stdout>",
                       localCommandOutput="stdout")]
        with self.subTest("command"):
            output, _ = candidate([*task, *command], turns=1)
            self.assertIn("r", [r.get("uuid") for r in output])
        with self.subTest("paste"):
            output, _ = candidate([*task, row("user", "paste", "reply", wrapper)], turns=1)
            self.assertNotIn("r", [r.get("uuid") for r in output])
            self.assertEqual(output[-1]["message"]["content"], wrapper)

    def test_active_branch_and_duplicate_refusal(self):
        records = [row("user", "u", None, "question"),
                   row("assistant", "abandoned", "u", "wrong branch"),
                   row("assistant", "active", "u", "chosen branch")]
        selected = active_branch_records(records, defaultdict(int))
        self.assertEqual([item["uuid"] for item in selected], ["u", "active"])
        with self.assertRaisesRegex(ValueError, "Duplicate Claude UUID"):
            active_branch_records([records[0], records[0]], defaultdict(int))
        sidechain = row("assistant", "side", None, "side task", isSidechain=True)
        selected = active_branch_records([*records, sidechain], defaultdict(int))
        self.assertEqual([item["uuid"] for item in selected], ["u", "active"])

    def test_compact_boundary_preserves_logical_history_not_abandoned_branch(self):
        records = [row("user", "u", None, "question"),
                   row("assistant", "a", "u", "answer"),
                   row("assistant", "abandoned", "u", "wrong branch"),
                   {"type": "system", "subtype": "compact_boundary", "uuid": "boundary",
                    "parentUuid": None, "logicalParentUuid": "a"},
                   row("user", "summary", "boundary", "continuity", isCompactSummary=True),
                   row("user", "next", "summary", "continue")]
        selected = active_branch_records(records, defaultdict(int))
        self.assertEqual([item["uuid"] for item in selected],
                         ["u", "a", "boundary", "summary", "next"])
        records[3]["logicalParentUuid"] = "missing"
        with self.assertRaisesRegex(ValueError, "logical parent"):
            active_branch_records(records, defaultdict(int))
        records[3]["logicalParentUuid"] = "summary"
        with self.assertRaisesRegex(ValueError, "cycle"):
            active_branch_records(records, defaultdict(int))
        with self.assertRaisesRegex(ValueError, "cycle"):
            validate_claude_records(records)

    def test_imported_archival_summary_cannot_be_discarded_silently(self):
        archive = row("user", "archive", None, "older history", isCompactSummary=True)
        archive.pop("parentUuid")
        records = [archive, row("assistant", "old", "archive", "older reply"),
                   row("user", "current", None, "current conversation")]
        self.assertEqual(active_branch_records(records, defaultdict(int)), records)
        archive["parentUuid"] = None
        self.assertEqual(active_branch_records(records, defaultdict(int)), records)

    def test_retained_compact_references_must_resolve(self):
        records = [row("user", "u", None, "question"),
                   row("assistant", "a", "u", "answer"),
                   {"type": "system", "subtype": "compact_boundary", "uuid": "boundary",
                    "parentUuid": None, "logicalParentUuid": "a",
                    "compactMetadata": {"preservedMessages": {
                        "uuids": ["a"], "allUuids": ["a", "missing-advisory"]}}},
                   row("user", "summary", "boundary", "continuity", isCompactSummary=True)]
        validate_claude_records(records)
        records[2]["compactMetadata"]["preservedMessages"]["uuids"] = ["discarded-tool"]
        with self.assertRaisesRegex(ValueError, "compact UUID references"):
            validate_claude_records(records)
        preserved = records[2]["compactMetadata"]["preservedMessages"]
        preserved["uuids"] = ["a"]
        for invalid in (None, "not-an-array", [""], [42]):
            preserved["allUuids"] = invalid
            with self.assertRaisesRegex(ValueError, "advisory allUuids"):
                validate_claude_records(records)

    def test_summary_dialogue_and_model_identity_are_preserved(self):
        summary = "This session is being continued from a previous conversation that ran out of context.\n\nSummary:" + "x" * 5000
        records = [row("assistant", "a", None, "prior", message_extra={"model": "claude-opus-4-6"}),
                   row("user", "s", "a", summary, isCompactSummary=True),
                   row("assistant", "b", "s", "reply", isMeta=True)]
        output = compact_chat_records(records, records, Path("session.jsonl"), defaultdict(int), conversation_roots(records))
        backfill_assistant_models(output, records)
        self.assertEqual(output[1]["message"]["content"], summary)
        self.assertEqual(output[2]["message"]["model"], "claude-opus-4-6")
        self.assertTrue(output[2]["isMeta"])

    def test_native_dialogue_and_tool_boundary(self):
        args = SimpleNamespace(max_tool_output_chars=80, max_file_history_entries=8)
        state = defaultdict(int)
        prompt = "final constraint " + "x" * 500
        self.assertEqual(compact_record(row("user", "u", None, prompt), args, state)["message"]["content"], prompt)
        mixed = row("user", "r", "a", [
            {"type": "tool_result", "tool_use_id": "call", "content": "result"},
            {"type": "text", "text": "continue"},
        ])
        self.assertFalse(is_user_turn_start(mixed))
        tool_use = row("assistant", "a", "u", [
            {"type": "tool_use", "id": "call", "name": "Bash", "input": {}}
        ])
        self.assertEqual(safe_tail_start_index([tool_use, mixed], 1), 0)

    def test_semantic_validation(self):
        with self.assertRaisesRegex(ValueError, "meaningful"):
            validate_claude_records([])
        orphan = row("user", "r", None, [
            {"type": "tool_result", "tool_use_id": "missing", "content": "result"}
        ])
        with self.assertRaisesRegex(ValueError, "parent chain"):
            validate_claude_records([orphan])
        with self.assertRaisesRegex(ValueError, "parent cycle"):
            validate_claude_records([row("user", "u", "a", "question"),
                                     row("assistant", "a", "u", "answer")])
        sibling_tool = [
            row("user", "u", None, "question"),
            row("assistant", "a", "u", [{"type": "tool_use", "id": "call"}]),
            row("user", "b", "u", [{"type": "tool_result", "tool_use_id": "call"}]),
        ]
        with self.assertRaisesRegex(ValueError, "parent chain"):
            validate_claude_records(sibling_tool)
        models = [row("assistant", "a", None, "real", message_extra={"model": "claude-opus-4-6"}),
                  row("assistant", "s", "a", "generated", message_extra={"model": "<synthetic>"}),
                  row("assistant", "m", "s", "missing")]
        backfill_assistant_models(models)
        self.assertEqual(models[-1]["message"]["model"], "claude-opus-4-6")

    def test_file_history_keeps_complete_retained_metadata(self):
        tracked = {f"file-{i}": {"version": i, "backupFileName": f"backup-{i}", "realParentDir": "/tmp"}
                   for i in range(9)}
        output = compact_file_history_snapshot({"trackedFileBackups": tracked}, 8, defaultdict(int))
        self.assertEqual(output["trackedFileBackups"]["file-0"], tracked["file-0"])

    def test_publication_refuses_source_collision(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "compacted" / "session.jsonl"
            source.parent.mkdir()
            source.write_text('{}\n')
            with self.assertRaisesRegex(ValueError, "collide"):
                publish_artifacts(source, source.read_bytes(), root,
                                  [(source, b'{}\n')], source)
            self.assertEqual(source.read_text(), '{}\n')

    def test_changed_source_publishes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text('{"new":true}\n')
            paths = [root / name for name in ("original.jsonl", "candidate.jsonl", "report.json", "manifest.json")]
            with self.assertRaisesRegex(RuntimeError, "Source changed"):
                publish_artifacts(source, b'{"old":true}\n', root,
                                  [(path, b'{}\n') for path in paths], paths[-1])
            self.assertFalse(any(path.exists() for path in paths))

    def test_publication_lock_refuses_overlap(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.jsonl"
            source.write_text('{}\n')
            manifest = root / "manifest.json"
            lock = (root / ".session-survivor-publish.lock").open("w")
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with self.assertRaisesRegex(RuntimeError, "publication is running"):
                    publish_artifacts(source, source.read_bytes(), root,
                                      [(manifest, b'{}\n')], manifest)
            finally:
                lock.close()


if __name__ == "__main__":
    unittest.main()
