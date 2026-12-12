# Codex Session Survivor Runbook

This is the canonical runbook for normal Codex session maintenance. It does not cover leaked-thought scrubbing or backups to
MEGA.

## Normal Chat Maintenance

Use `chat_codex_session.py` unless reviewed, authored summaries require the v3
flow documented in `README.md`.

**Standalone files only.** A newer revert or fork can link files via
`session_meta.payload.history_base`. Keep the whole chain together. Do not
rewrite a referenced file or reset its index with this procedure. A parent
may look standalone; check for references from active and archived rollouts.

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

1. Compact in-session if needed, let the task finish, then `/exit`. A completed
   compact-only turn is supported; no extra message is required with the current
   checkpoint-metadata fix.
2. Confirm the session process is gone. Never transform or swap an open session.
3. Run from this repository with the exact session path and a new output folder:

```sh
TARGET="/home/marcos/.codex/sessions/<...>/rollout-...jsonl"
STAMP="$(date +%Y%m%d-%H%M%S)"
RUN="outputs/codex-chat-maintenance-$STAMP"

python3 chat_codex_session.py "$TARGET" --output-root "$RUN" --show-summary
```

4. Use the paths printed by the script. Require all of these before replacement:
   - the manifest exists; it is the completion seal
   - the candidate preserves all surviving user and assistant dialogue in order
   - the live source hash still equals `manifest.source.sha256`
   - candidate hash and line count equal `manifest.result`
   - candidate parses line by line as JSON
   - its first row retains the target session ID
   - existing authored summary rows remain
   - the latest surviving native checkpoint payload is unchanged, including all messages, encrypted memory and paired metadata
5. Keep the full original in the run's `original/` tree. Copy the candidate to a
   temporary file beside the live target, validate it again, then rename it over
   the target. A same-directory rename is the atomic swap.
6. Verify the installed hash and JSON again. Resume by session ID and ask one
   ordinary continuity question before considering maintenance accepted.

### Paginated Display Index

For paginated histories, perform this extra step **after replacement and before
resuming**. The report/manifest and `--show-summary` output flag this as
`display_index_reset_required_after_swap`. The CLI caches byte positions, so
even a correct replacement file can otherwise leave a stale display index.
This applies to every paginated replacement, including repeated cleanup.

Keep the target session closed. Other agents can remain open. Use the installed
CLI's actual derived-history database path (adjust `INDEX` for a custom SQLite
directory). Never delete the whole database or change `state_5.sqlite`.

```sh
INDEX="${CODEX_HOME:-$HOME/.codex}/thread_history_1.sqlite"
SID="$(head -n 1 "$TARGET" | jq -er 'select(.type == "session_meta") | .payload.id | select(test("^[0-9a-fA-F-]{36}$"))')" || exit 1
# RUN is the unique maintenance output directory, with the original already saved.
if test -f "$INDEX"; then
test ! -e "$RUN/display-index-before.sqlite" || exit 1
sqlite3 -bail -cmd '.timeout 5000' "$INDEX" ".backup '$RUN/display-index-before.sqlite'" || exit 1
sqlite3 -bail -cmd '.timeout 5000' "$INDEX" <<SQL
.parameter init
.parameter set @thread_id "'$SID'"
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

If any gate fails, do not swap. The run's `original/` copy is the rollback.
