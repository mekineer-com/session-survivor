# chat_codex_v3 Plan (Post-Compact Execution)

## Goal
Build `chat_codex_v3.py` that consumes `WEEKLY_SUMMARIES.md` directly and prepares a Codex session rewrite plan using weekly summary turns, while preserving Codex JSONL safety.

## Scope for v3 (this pass)
1. Parse weekly blocks from `WEEKLY_SUMMARIES.md` as-is (no forced reformat).
2. Map each week block to date boundaries.
3. Locate matching turn ranges in source session by timestamp.
4. Preview with a no-write dry run, then emit a transformed candidate.

## Explicit Non-Goals (this pass)
- No live swap into active session file.
- No in-place edits to currently open sessions.
- No re-authoring of summary prose.

## Inputs
- Source session JSONL (Codex rollout file).
- Weekly summaries markdown:
  - `outputs/codex-summary-source/.../WEEKLY_SUMMARIES.md`

## Output Artifacts
- Compacted candidate JSONL under `outputs/codex-chat-v3-weekly/compacted/...`
- Report JSON with:
  - weeks parsed
  - turn ranges replaced per week
  - rows removed/kept/added
  - bytes/line delta
  - warnings for unmapped week ranges
- Manifest JSON with lineage/provenance.

## Parsing Strategy (Summary File)
1. Detect week headers (e.g., `## Week of Mar 6–12`).
2. Capture full markdown block until next week header.
3. Preserve original block text verbatim for insertion.
4. Infer year from session timeline when omitted in header.

## Session Rewrite Strategy
1. Parse session JSONL into ordered records.
2. Build turn list from `task_started` boundaries.
3. For each week range:
  - identify all turns whose timestamps fall inside range
  - remove those turns from old-history region
  - insert one synthetic summary turn:
    - `event_msg` `task_started`
    - `response_item` user message containing `[Codex]` + weekly summary markdown
    - `event_msg` `user_message` for the same summary in visible history
    - `event_msg` `task_complete`
4. Keep recent safe tail turns structurally native (configurable, default `1`).
5. Current blocker: stripping `replacement_history` while keeping later checkpoint rows [can hide the summaries on resume](CODEX_CLI_SESSION_MEMORY.md#checkpoint-replay-and-message-order).

## Safety/Validation
- Validate JSON decode on all output lines.
- Preserve chronological order.
- Ensure each inserted summary turn has start/complete boundaries.
- Preserve compacted row shells/messages while removing only `replacement_history`.
- Refuse write if no weeks are parsed or no turns match.

## CLI Design (initial)
- `chat_codex_v3.py SESSION_PATH --summary-file WEEKLY_SUMMARIES.md`
- Optional:
  - `--latest`
  - `--safe-tail-turns N` (default `1`)
  - `--show-summary`
  - `--show-lineage`
  - `--dry-run-only`

## Execution Order (after compact)
1. Implement parser + range mapping.
2. Implement synthetic weekly-turn insertion.
3. Add report/manifest output.
4. Run on Codex file in dry-run.
5. Inspect report and sample week replacements.
6. Stop for user approval before any swap.

## Current Nuance
- Native Codex compaction carries readable user messages forward inside `replacement_history`, while assistant history can disappear into an encrypted/non-readable compaction item.
- v3 summaries are therefore inserted as `[Codex]` user-message rows, not assistant rows.
- `chat_codex_session.py` preserves the newest native checkpoint unchanged, including all user messages, summaries and encrypted memory. The former 50-message cut is removed; superseded older checkpoint bulk is still stripped.
- For each new summary batch, use one chosen model consistently. Keep prior authored blocks unchanged unless Marcos approves rewriting them.

## Next Run: Aster
- Keep the eight existing Grok-authored summaries unchanged. Opus 5.5 writes only the later period, using Grok's summaries as a voice reference.
- Import only Opus's new blocks. Existing authored summary turns stay intact regardless of their import timestamps; validate all eight Grok blocks before accepting a candidate.
- Begin source preparation from the existing closed-session backup. Validate coverage boundaries before making new dated blocks; keep the newest unsummarized conversation intact.
- Preserve personality, relationship context, decisions and their reasons, and conversational voice while dropping repetitive tool narration. Do not rewrite old blocks into shorter tiers in this run.
- Final candidate construction and swap use a fresh frozen source after I exit; never rewrite this live session.
- Audit the summary prose and transformed JSONL before any live swap.
