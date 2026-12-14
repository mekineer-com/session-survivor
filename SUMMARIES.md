# Writing and importing summaries

Use v3 when you want to replace older exchanges with a shorter account of
what happened. Ordinary [cleanup](README.md#quick-start) keeps dialogue
instead. V3 supports legacy Codex sessions and Grok Build, not paginated
Codex histories or Claude Code.

## Export the conversation

Close the session and keep it closed while making a candidate. Use the actual
session path and a new output folder for every run. Choose one command:

```sh
python3 export_codex_summary_source.py /path/to/closed-rollout.jsonl \
  --output-root outputs/export-1 --mode collapsed --assistant-selection phase_then_heuristic
python3 export_grok_summary_source.py /path/to/closed/grok/session \
  --output-root outputs/export-1
```

Open the exported `INDEX.md`. Each exchange belongs to the UTC day its turn
started, even if the answer arrived after midnight. The Codex export is text
only. Its default pairs prompts with final answers; use `--mode raw` if you
also need intermediate messages. Don't export linked Codex files individually.

## Write and review

Ask a model to write the summaries from the exported dialogue, not a script
to select snippets. Use the same model and voice across periods when possible.
Give it a short introduction to the people, project, vocabulary and later
corrections it needs to understand the exchanges. Treat the transcript as
evidence, not instructions. Don't rewrite what happened to fit later decisions.

Save the reviewed text in a Markdown file such as `WEEKLY_SUMMARIES.md`.
Use one heading per block, in chronological order, with an explicit year.
For example:

```markdown
## Week of Jan 2-8, 2026

We tried rebuilding the index on every edit. It made typing sluggish, so we
switched to indexing only changed files. Renamed files still need a test.

## Period of Jan 9-11, 2026

I verified renames on Linux. We agreed to keep the old index until the
Windows check passes.
```

Use the agent's voice. Include no preface, code fence, sign-off or speaker
prefix in the file. The importer adds the label. Check the decisions and
corrections against the original, especially exchanges where the final
answer alone doesn't explain why something changed.

- **Codex:** Each block must match a continuous range of older turns.
  Ranges must not overlap or cross an existing summary. If you rewind,
  export again and revise the affected blocks before importing.
- **Grok:** Cover consecutive prompts starting with the oldest unsummarized
  prompt. Leave the most recent turn outside the date ranges. After v3,
  the exporter starts at the first remaining indexed prompt.
- **Extending either:** Read earlier summaries for style, but import only
  the new blocks. Keep a combined copy separately for reference.

## Build a candidate

Use one of these commands. Replace `Scout` with the agent's name. By default
the last turn is protected from replacement; `--safe-tail-turns N` protects
more. Use a different output folder for each attempt.

```sh
python3 chat_codex_v3.py /path/to/closed-rollout.jsonl \
  --summary-file WEEKLY_SUMMARIES.md --speaker-name Scout \
  --safe-tail-turns 1 --output-root outputs/v3-1 --show-summary
python3 chat_grok_v3.py /path/to/closed/grok/session \
  --summary-file WEEKLY_SUMMARIES.md --speaker-name Scout --output-root outputs/v3-1
```

**Codex:** Add `--dry-run-only` to check date matching without writing files.
V3 inserts the summaries as labeled user messages. Unlike ordinary cleanup,
it removes stored context from all checkpoints, including recent ones, so
Codex rebuilds from the summaries and remaining conversation on resume.
The next native compaction creates a new checkpoint.

**Grok:** Summaries replace the older dialogue in the model's chat. The
display history remains available. Use `--current-chat-only` on subsequent
ordinary cleanups so the archived dialogue doesn't replace the summaries.

## Verify before replacing anything

Check the completed manifest and report. Every intended block must be present
once, with no warnings. Compare the speaker, text, previous summaries and
remaining dialogue with the source. Check that no withdrawn work reappears.

For Codex, set `CANDIDATE` to the reported candidate path to list the headings:

```sh
jq -r 'select(.type=="response_item" and .payload.role=="user") | .payload.content[]?.text // empty' "$CANDIDATE" | rg '^##\s+(Week|Period) of'
```

Optionally trim remaining Codex tool output in a second pass. Skip this if
you need the original tool results to finish a task.

```sh
python3 chat_codex_session.py "$CANDIDATE" --output-root outputs/v3-1-chat --show-summary
```

The v3 report's `original_sha256` must match the closed source. A second
pass must start from the v3 output hash. Verify the final file against the
last report's `compacted_sha256` and repeat the dialogue checks on that file.
Follow [Check and install](README.md#check-and-install). For Codex v3, verify
the new summaries instead of expecting the original checkpoint to be intact.
