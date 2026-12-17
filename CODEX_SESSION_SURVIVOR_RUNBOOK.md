# Codex Session Survivor Runbook

This is the canonical runbook for normal Codex session maintenance. It does not cover leaked-thought scrubbing or backups to
MEGA.

## Normal Chat Maintenance

Use `chat_codex_session.py` unless reviewed, authored summaries require the v3
flow in [Writing and importing summaries](SUMMARIES.md).

**Linked histories:** For a paginated revert or fork, use only the current
`threads.rollout_path` from Codex's `state_5.sqlite`, in the original store.
Keep earlier files and their display rows intact. The cleaner checks incoming
links in `sessions/` and `archived_sessions/` (compressed headers require
`zstd`). If another file depends on the target, skip it. Linked cleanup
requires the original state and display databases in the rollout store
(normally `$CODEX_HOME`). Linked histories with a separate SQLite directory
are unsupported. A new store can omit earlier messages on screen even if
the model still receives them.

- **Moving on to a different task:** the default keeps the last turn's encrypted
  reasoning. Even in that turn it can shorten displayed reasoning and custom
  tool inputs (such as patches) and replace plain-text tool results with
  placeholders. The active span keeps its setup
  records so Codex can tell which tools and instructions it already sent.
  Older counted rewinds are applied before filtering. The candidate omits
  the withdrawn turns and undo markers; the original backup keeps both.
- **Continuing unfinished work:** add `--keep-current-span` to step 3. It preserves
  the newest checkpoint turn through the end, byte for byte. After a rewind or
  if the newest checkpoint is missing or unusable, it keeps the entire file.
  If the hashes match, skip both the swap and the display-index reset.

1. For ordinary cleanup, compact if needed, finish the task, then `/exit`. A completed
   compact-only turn is supported; no extra message is required with the current
   checkpoint-metadata fix.
2. Confirm the session process is gone. Never transform or swap an open session.
3. Run from this repository with the exact session path and a new output folder:

```sh
TARGET="${CODEX_HOME:-$HOME/.codex}/sessions/<...>/rollout-...jsonl"
STAMP="$(date +%Y%m%d-%H%M%S)"
RUN="outputs/codex-chat-maintenance-$STAMP"

python3 chat_codex_session.py "$TARGET" --output-root "$RUN" --show-summary
```

4. Use the paths printed by the script. Require all of these before replacement:
   - the manifest exists; it is the completion seal
   - dialogue remains in order, except for exchanges deliberately replaced by v3 summaries
   - the live source hash still equals `manifest.source.sha256`
   - candidate hash and line count equal `manifest.result`
   - candidate parses line by line as JSON
   - its first row retains the target session ID
   - earlier authored summaries remain unless explicitly consolidated with
     `--replace-summaries`; check each replacement against the intended dates
   - for ordinary cleanup, the latest surviving native checkpoint payload is unchanged, including all messages, encrypted memory and paired metadata
5. Keep the full original in the run's `original/` tree. Copy the candidate to a
   temporary file beside the live target, validate it again, then rename it over
   the target. Just before renaming, recheck the live hash and, for paginated
   histories, run the ID check below. Stop on any change. Never copy an
   offline candidate over an earlier file.
6. Verify the installed hash and JSON again. Resume by session ID and ask one
   ordinary continuity question before considering maintenance accepted.

### Paginated Display Index

The commands below use `jq` and `sqlite3`. For paginated histories,
check the file ID before replacement, then reset its
index **after replacement and before resuming**. The report/manifest and
`--show-summary` output flag this as
`display_index_reset_required_after_swap`. The CLI caches byte positions, so
even a correct replacement file can otherwise leave a stale display index.
Reset it after every paginated replacement, including repeated cleanup.
Codex can open without an error and still show the old conversation while
the model receives the new one. This can also happen when the file grows.

**Rolling back?** Keep `MANIFEST` pointing to the original cleanup manifest
for the file ID check. Before restoring the original, set `RUN` to a new
private directory so the second reset preserves the first database snapshot:

```sh
mkdir -p outputs && RUN="$(mktemp -d outputs/rollback-XXXXXXXX)" || exit 1
```

Keep the target session closed. Other agents can remain open. Use the installed
CLI's actual derived-history database path (adjust `INDEX` for a custom SQLite
directory only for unlinked histories). Never delete the whole database or
change `state_5.sqlite`.

```sh
# MANIFEST is the manifest_path printed in step 3. Recheck before the swap.
RID="$(python3 -c 'import sys; from pathlib import Path; from codex_safety import display_index_id; print(display_index_id(Path(sys.argv[1])))' "$TARGET")" || exit 1
test "$RID" = "$(jq -er .policy.display_index_id "$MANIFEST")" || exit 1
```

After the swap (or after restoring the original), use that file ID, **not**
the conversation ID. They differ after a revert. Use the same Codex home
as the target.

```sh
INDEX="${CODEX_HOME:-$HOME/.codex}/thread_history_1.sqlite"
# RUN is the fresh directory for this installation or rollback.
if test -f "$INDEX"; then
test ! -e "$RUN/display-index-before.sqlite" || exit 1
sqlite3 -bail -cmd '.timeout 5000' "$INDEX" ".backup '$RUN/display-index-before.sqlite'" || exit 1
sqlite3 -bail -cmd '.timeout 5000' "$INDEX" <<SQL
.parameter init
.parameter set @thread_id "'${RID:?}'"
BEGIN IMMEDIATE;
DELETE FROM thread_items WHERE thread_id = @thread_id;
DELETE FROM thread_realtime_items WHERE thread_id = @thread_id;
DELETE FROM thread_turns WHERE thread_id = @thread_id;
DELETE FROM thread_history_projection_state WHERE thread_id = @thread_id;
COMMIT;
SQL
test "$?" -eq 0 || exit 1
fi
```

These are only the target's derived display rows, following native deletion
semantics; its identity, JSONL and other threads remain. Native resume rebuilds
the index. If no derived-history database exists yet, no reset is needed.
Check complete older dialogue after resume, not only the newest reply. A
rollback must not overwrite a shared database with the old whole-DB snapshot
while other agents are active: restore only the target's cache rows or rebuild
that target again from its restored original JSONL.

## Recovery After New Work

Never replace a continued session with the old backup alone. Close the target
and save its current file and hash in a fresh directory. Set `TARGET` to the
live file, `MANIFEST` to the installed candidate's manifest and `RECOVERY`
to a new staging filename. Recovery retains the appended work but skips
the duplicate startup instructions and tools generated after a v3 swap.
If you switched between Plan and Default on the first turn after the swap
and later switched back, Codex resumes in the final mode. The restored
history can omit the instruction that explains the temporary switch.
Use one pass only. A later compaction or rewind closes this undo window.

```sh
python3 - "$MANIFEST" "$TARGET" "$RECOVERY" <<'PY'
import json, os, sys
from pathlib import Path
from codex_safety import recovery_bytes
manifest, target, output = map(Path, sys.argv[1:])
data = json.loads(manifest.read_text())
if Path(data["source"]["path"]) != target.resolve():
    raise SystemExit("Wrong target for this run")
restored = recovery_bytes(data)
os.umask(0o077)
with output.open("xb") as f:
    f.write(restored)
PY
```

Staging does not need a display cache. A linked replacement still needs the
earlier files and display rows intact. Stop if the file was rewritten, a new checkpoint or rewind intervened, or
the suffix is not complete. Verify identity, JSONL and retained new messages.
Repeat steps 5–6 with the recovery file and the **current** hash. For a
paginated session repeat the target-only reset with a fresh `RUN` directory.
Never restore the shared database. Check earlier and newer turns after resume.
