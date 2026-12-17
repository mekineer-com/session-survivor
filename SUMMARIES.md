# Writing and importing summaries

## Correct Claude's summary

Claude Code stores its summary as readable text. If it says a fix shipped
when you only tested it, for example, you can correct that sentence.
Ordinary [cleanup](README.md#quick-start) keeps the existing summary.

[Stop Claude](CLAUDE_SESSION_ANALYSIS.md#closed-means-no-process) and back
up the session file. In a working copy, find the latest active summary
(`"isCompactSummary": true`). Compare it with the conversation and project
records. Use a JSON editor to change only the summary text, keeping each
record on one line. Leave the message IDs, links and [messages carried
forward separately](CLAUDE_SESSION_ANALYSIS.md#what-reaches-claude-on-resume)
intact. Check the changes before replacing the closed session file, then
resume and ask about the corrected fact.

## Rebuild Codex or Grok memory

Use v3 to replace older exchanges with a shorter account of what happened.
Both Codex history formats work. If a fork or rewind links your conversation
to an earlier file, use [ordinary cleanup](README.md#codex) instead.

## Export the conversation

Close the session and keep it closed while making a candidate. Use the actual
session path and a new, private output folder for every run. Choose one command:

```sh
python3 export_codex_summary_source.py /path/to/closed-rollout.jsonl \
  --output-root outputs/export-1 --mode collapsed --assistant-selection phase_then_heuristic
python3 export_grok_summary_source.py /path/to/closed/grok/session \
  --output-root outputs/export-1
```

Open the exported `INDEX.md`. Each exchange belongs to the UTC day its turn
started, even if the answer arrived after midnight. The Codex export is text
only. Read in index order, not filename order. The default prefers marked
final answers and keeps all replies if none is marked. Use `--mode raw`
to review intermediate messages too. Don't export linked files individually.

## Write and review

Review the export before sharing it. Use a model to write the summaries,
not a script to select snippets. Keep the same model and voice when possible.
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

- **Codex:** Use nonoverlapping blocks matching continuous ranges of older
  turns. Compactions and helper replies don't use up protected prompt slots.
  If you rewind, export again and revise the affected blocks before importing.
- **Grok:** Cover consecutive prompts starting with the oldest unsummarized
  prompt. Leave the most recent turn outside the date ranges. After v3,
  the exporter starts at the first remaining indexed prompt.
- **Extending either:** Import only the new blocks. Keep a combined copy
  separately. Existing summaries stay in place by default.

To consolidate Codex weeks into a dossier, keep the dated weeks as evidence.
Write a current account by topic, including decisions, reasons and corrections.
Keep citations and a timeline in your archive. Import the concise version
under one dated `## Period of` heading with `--replace-summaries`. The importer
uses each prior block's heading, not its import time. Specify years on both
the old and new blocks and cover each replaced block in full. For a range
like `Dec 28-Jan 3, 2026`, the year describes December, not January.
If a block lacks the importer's completion marker, v3 refuses to replace it:
the heading alone could be pasted text.

## Build a candidate

Choose one command. Specify your reviewed file with `--summary-file` and
replace `Scout` with your agent's name. End your summaries before the
last turn's UTC day. If you protect more
turns with `--safe-tail-turns N`, leave all their dates out of the summaries.
Use a different output folder for each attempt.

```sh
python3 chat_codex_v3.py /path/to/closed-rollout.jsonl \
  --summary-file /path/to/WEEKLY_SUMMARIES.md --speaker-name Scout \
  --safe-tail-turns 1 --output-root outputs/v3-1 --show-summary
python3 chat_grok_v3.py /path/to/closed/grok/session \
  --summary-file /path/to/WEEKLY_SUMMARIES.md --speaker-name Scout --output-root outputs/v3-1
```

**Codex:** Add `--dry-run-only` to check the dates before writing files.
V3 rebuilds the same session from labeled summaries and remaining dialogue.
It drops every checkpoint, rendered setup, reasoning and tool exchanges in
one pass. Protected turns keep dialogue, not tool results. If you still
need those results, use [ordinary cleanup](README.md#codex) instead.
Compacting before exit is optional. If v3 reports missing thread settings,
resume the original with its usual model and effort. Check both before
completing one turn, then close the session and retry.
Setup comes from the current configuration. App-server clients must
resupply any custom developer instructions on resume.

**Grok:** Summaries replace the older dialogue in the model's chat. The
display history remains available. Use `--current-chat-only` on subsequent
ordinary cleanups so the archived dialogue doesn't replace the summaries.

## Verify before replacing anything

Check the completed manifest and report. Every intended block must be present
once, with no warnings. Compare the speaker, text, previous summaries and
remaining dialogue with the source. Check that no withdrawn work reappears.

For Codex, compare `estimated_dialogue_tokens` (UTF-8 text bytes divided
by four) with the last recorded `model_context_window` and the model
you intend to use. It excludes setup, tools and images. If close, cover
more history with summaries. Check the headings and absence of checkpoints
with `jq` and `rg`:

```sh
CANDIDATE=/path/to/candidate.jsonl
jq -r 'select(.type=="response_item" and .payload.role=="user") | .payload.content[]?.text // empty' "$CANDIDATE" | rg '^##\s+(Week|Period) of'
jq -r 'select(.type=="compacted") | .type' "$CANDIDATE"  # expect no output
```

The summaries and remaining dialogue must fit together in the model's
context. [Install](README.md#check-and-install) the verified candidate.
If the report says `display_index_reset_required_after_swap: true`, follow
the [display index reset](CODEX_SESSION_SURVIVOR_RUNBOOK.md#paginated-display-index)
before reopening Codex. After resume, ask about one earlier decision and the last
unfinished task. The next native compaction creates a fresh checkpoint.
