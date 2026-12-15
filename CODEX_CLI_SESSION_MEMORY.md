# Codex CLI Session Memory

Original source map: OpenAI Codex `be33f80bc6`. For CLI 0.177.3 see
[Checkpoint replay and message order](#checkpoint-replay-and-message-order).

This file is about Codex CLI's JSONL memory mechanics, not `AGENTS.md` instruction loading.

## Source Map

- row schema: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/protocol/src/protocol.rs:3153`
- compacted item shape: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/protocol/src/protocol.rs:3188`
- turn context purpose: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/protocol/src/protocol.rs:3227`
- resume opens/materializes old rollout for append: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/rollout/src/recorder.rs:813`
- rollout read/resume: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/rollout/src/recorder.rs:933`
- reconstruction entry point: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/rollout_reconstruction.rs:112`
- replacement-history reverse scan: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/rollout_reconstruction.rs:154`
- live history replacement: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/rollout_reconstruction.rs:317`
- compaction installs `replacement_history`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/mod.rs:2978`
- TUI replay text: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/tui/src/chatwidget/replay.rs:170`

## Evidence By Conclusion

- Codex session rows are not free-form chat. `RolloutItem` is a typed enum with `session_meta`, `response_item`, inter-agent rows, `compacted`, `turn_context`, `world_state`, and `event_msg`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/protocol/src/protocol.rs:3153`.
- A compacted row has readable `message`, optional `replacement_history`, and window identity fields: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/protocol/src/protocol.rs:3188`.
- `turn_context` is explicitly persisted so resume/fork can recover the latest durable baseline: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/protocol/src/protocol.rs:3227`.
- Resume reads rollout items, keeps the first `session_meta` as canonical identity, and pushes every parsed item in original order: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/rollout/src/recorder.rs:933`.
- Resume returns `InitialHistory::Resumed` with the parsed rollout history: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/rollout/src/recorder.rs:998`.
- Reconstruction scans newest-to-oldest and stops when it has a surviving `replacement_history` checkpoint plus resume metadata: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/rollout_reconstruction.rs:118`.
- When a compacted row has `replacement_history`, reconstruction records it as the base and replays only newer suffix rows: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/rollout_reconstruction.rs:181`.
- The base `replacement_history` replaces the in-memory model history: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/rollout_reconstruction.rs:317`.
- A compacted row without `replacement_history` is treated as legacy and rebuilt from collected user messages plus `compacted.message`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/rollout_reconstruction.rs:341`.
- Current compaction install forces `replacement_history: Some(items.clone())` into the persisted `CompactedItem`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/mod.rs:2991`.
- TUI replay renders context compaction as `Context compacted`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/tui/src/chatwidget/replay.rs:170`.

## Memory Model First

Codex does not remember a session by rereading the terminal transcript as prose.

On resume, Codex rebuilds in-memory `ResponseItem` history from the JSONL rollout, then uses that reconstructed history as model input for future turns.

That means the important question for session-survivor is not "what rows look tidy?" It is:

> what rows affect Codex's reconstructed model history, resume state, and UI replay?

Only after answering that should we decide what formatting can be reduced.

## Recall Path

Plain English: normal Codex recall is context replay, not background search.

The path is:

1. Resume loads JSONL rollout rows.
2. Codex reconstructs `ContextManager` history from those rows.
3. Each turn clones that in-memory history.
4. `ContextManager.for_prompt()` normalizes it into `Vec<ResponseItem>`.
5. `Prompt.input` carries those items into the API request.

Source trail:

- rollout JSONL is loaded into typed `RolloutItem`s: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/rollout/src/recorder.rs:933`
- loaded items become `InitialHistory::Resumed`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/rollout/src/recorder.rs:998`
- resume calls `apply_rollout_reconstruction()`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/mod.rs:1316`
- reconstruction installs rebuilt history into session state: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/mod.rs:1422`
- state stores that with `replace_history()`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/state/session.rs:114`
- each turn builds model input from `sess.clone_history().await.for_prompt(...)`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/turn.rs:270`
- `clone_history()` returns the current in-memory `ContextManager`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/mod.rs:3470`
- `ContextManager.for_prompt()` normalizes and returns its `items`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/context_manager/history.rs:137`
- `Prompt.input` is the conversation context sent for a model turn: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/client_common.rs:16`
- request building clones `Prompt.input` for the Responses API request: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/client.rs:822`
- the client streams that prompt to the model: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/turn.rs:1912`

I found no normal-turn code path that searches old JSONL transcript text in the background and injects matches. Codex has search tools and separate memory-mode metadata, but the resume/turn path above sends reconstructed prompt context. The thread metadata records whether memory generation is enabled/disabled at thread create/resume time: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/session.rs:610`.

So, "what gets added to context?" means:

- the reconstructed `ResponseItem` history that survived compaction/truncation
- user input is recorded before sampling through `run_hooks_and_record_inputs()`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/turn.rs:190`
- completed model/tool response items are recorded through `record_completed_response_item()`: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/stream_events_utils.rs:190`
- all those conversation items route through `record_conversation_items()`, which records into state and persists rollout response items: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/mod.rs:2778`
- `ContextManager.record_items()` filters to API-message items, applies truncation policy, and appends to history: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/context_manager/history.rs:120`
- model-visible world-state/context updates that are recorded into history before requests when changed: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/mod.rs:2797`
- base instructions and tool specs attached to the prompt, separate from rollout chat history: `/home/marcos/gemini-cli/codex-upstream-latest/codex-rs/core/src/session/turn.rs:1043`

## Loader Contract

Codex session files are append-only JSONL rollouts. Each row is a `RolloutItem` with top-level `type` and `payload`.

Known row types are defined in `codex-rs/protocol/src/protocol.rs`:

- `session_meta`
- `response_item`
- `inter_agent_communication`
- `inter_agent_communication_metadata`
- `compacted`
- `turn_context`
- `world_state`
- `event_msg`

Resume reads the full JSONL with `RolloutRecorder::load_rollout_items()`. Parse failures are skipped, but malformed/unknown semantic rows are still dangerous because reconstruction depends on row order and row type. Current upstream can also materialize compressed rollouts before appending.

On resume, Codex opens the existing rollout file for append. It does not rewrite old rows.

## What Actually Becomes Model Memory

Resume calls `Session::record_initial_history()`, which calls `reconstruct_history_from_rollout()`.

That reconstruction scans newest-to-oldest looking for the newest surviving `compacted.payload.replacement_history`.

If found:

- `replacement_history` becomes the complete model-history base.
- older rollout rows before that checkpoint do not matter for live model memory.
- rows after that checkpoint are replayed forward on top of it.

If no `replacement_history` is found:

- Codex rebuilds from surviving `response_item` rows and legacy `compacted` rows.
- a `compacted` row without `replacement_history` is treated as legacy compaction and rebuilt from its `message` plus collected user messages.

Plain English:

- `compacted.payload.message` may contain readable summary text; observed 5.6 remote compactions leave it empty and keep summary state in an encrypted compaction item.
- `compacted.payload.replacement_history` is the machine checkpoint that actually resets the model's resumed memory.
- native Codex compaction can store readable user messages inside `replacement_history`; assistant history may be represented only by a compaction/summary item, which can be encrypted or otherwise not human-readable. This follows `collect_user_messages()` and `build_compacted_history()` in `codex-rs/core/src/compact.rs`.
- Session Survivor writes labeled summaries as user messages. That makes them eligible for retention, not permanent.
- a compacted row without `replacement_history` is still a real Codex row shape; do not delete it just because it looks empty.

## Checkpoint replay and message order

Codex CLI 0.177.3, reviewed by Aster, 2026-12-14. Neither budget below is
the model's context window or a size limit on loading an intact checkpoint.

- **Intact checkpoint:** [Resume](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/core/src/session/rollout_reconstruction.rs#L563)
  installs the saved history in order, then replays later records. It
  [restores saved token counts](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/core/src/session/mod.rs#L1979);
  the initial meter need not reflect edits to earlier messages.
- **Checkpoint without replacement history:** Older v3 builds left these
  rows behind. On replay, [the legacy fallback](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/core/src/compact.rs#L757)
  selects ordinary user text preceding that row, newest first, up to
  20,000 estimated tokens. It can truncate the boundary message. It restores
  source order, then adds the checkpoint's own message or `(no summary available)`.
  Earlier assistant replies are not replayed. Later chat does not spend
  this budget. There is no stored 20k list to rearrange.
- **No checkpoint (clean v3):** Codex replays the summaries and recent
  dialogue directly, without that 20k cut. It regenerates the setup.
- **Next OpenAI remote compaction:** Codex [sends the active history](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/core/src/compact_remote_v2_attempt.rs#L99)
  for summarization, not the session file. Only [after the summary returns](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/core/src/compact_remote_v2_installation.rs#L213)
  does it [select messages to carry alongside it](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/core/src/compact_remote_v2.rs#L605):
  64,000 estimated tokens shared newest first, with explicit pins exempt.
  Older text can therefore inform the encrypted summary even if not copied
  forward. Text already lost on resume cannot. The client cannot tell us
  which facts the service chose.

**Order and identity serve different purposes.** Retention uses position,
not a timestamp or message ID. Moving an old dossier just before a stripped
checkpoint would give it priority over newer conversation. Codex also
[matches retained messages](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/core/src/context_manager/history.rs#L593)
by message ID, turn ID, role and text. Do not reuse a real message's ID for
different prose. Inside an intact checkpoint, [paired metadata](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/history/src/rollout_payload.rs#L580)
belongs to the item at the same position. A length mismatch invalidates
the row; equal lengths alone do not establish correct pairing.

**V3 test gap:** November's extension probe summarized the checkpoint turns
themselves. In December's fictional native resumes with a later checkpoint,
all 25 headings were on disk but only nine reached the first request, one
partially. Longer intervening prompts left none. Check both sides of a
recent exchange before and after a surviving checkpoint in the outgoing
request, not just the file or display. See the [reconstruction experiment](#legacy-reconstruction-experiment).

### Legacy reconstruction experiment

Aster, 2026-12-14. This measures what Codex sends and retains, not what
a hosted model understands or remembers. It used a temporary adaptation
of [the native probe](probe_codex_chat.py), not the stock test or a shipped
reconstruction feature.

**How to repeat** (CLI 0.177.3, Session Survivor `789ccb6`):

1. Use the probe's isolated homes, loopback server and legacy app-server
   client. Set `capabilities = { remote_compaction = "v2" }` on the test
   provider, select `gpt-6.3-astra`, and put distinct markers in the temporary
   workspace's AGENTS.md and configured developer instructions. For a request
   ending in `compaction_trigger`, return a single `compaction` output item
   with a unique ID and dummy `encrypted_content`, not an assistant reply.
2. Create two old exchanges and compact. Send 18 prompts numbered from zero
   (`f"PART{i} " + "abcd " * 3200 + f"END{i}"`), each answered with
   `ANSWER_PART{i}`. Compact halfway through and at the end. Repeat with
   six numbered prompts and one `RECENT_JOB` exchange **after** the last
   checkpoint. Close the client before editing any fixture.
3. Give the old period through its checkpoint and the later turns distinct
   UTC dates. Insert a still earlier synthetic week with its own marker.
   Import only the old period as a dated v3 block with body
   `"DOSSIER_START\n" + "history " * 7420 + "DOSSIER_END"`.
   Compare the untouched source, v3 plus ordinary cleanup, v3 with all
   `compacted` rows removed before cleanup, and the clean control below.
4. Resume each copy in a fresh store. Compare visible turns separately from
   the first outbound `input`. Send `PROBE_TOOL`, verify the `NATIVE_42`
   result, then call `thread/compact/start`. In both the first request and
   compaction request, check complete texts in order, not just headings.
   Count setup markers and tool lists; check that `spawn_agent` is available.
5. Send another prompt, close, run ordinary cleanup, resume and send one
   more prompt. Compare both requests for the new opaque item, verbatim
   carryover and setup. A successful resume alone misses silent omissions.

**Long case:** 288,196 recent user characters. First resume and compaction
request agreed on these counts:

| Candidate | Dossier | Complete recent prompts / replies | Setup |
|---|---|---|---|
| Untouched source | Not imported | 15 / 0 | Present |
| V3 plus cleanup | Absent | 4 / 0 | Present |
| Remove checkpoint rows only | Full | 18 / 18 | Missing AGENTS and configured developer instructions |
| Clean reconstruction below | Full | 18 / 18 | Present once |

The clean control kept only session metadata, turn and display events
(including `context_compacted`), the dossier and the fixture's recent
user/assistant dialogue in order. Remove the superseded week as a whole
turn. Let Codex regenerate setup rather than replaying stale baselines.
Preserve the effective [agent-tool version](https://github.com/openai/codex/blob/rust-v0.177.3/codex-rs/history/src/lib.rs#L961)
in session metadata: dropping all turn contexts without it switched these
fixtures from V2 to V1. Clearing only `world_state` missed developer instructions;
in a partial rewrite retaining initial setup it duplicated AGENTS and tools.

After remote compaction, ordinary cleanup and another resume, the long
control kept 15 complete prompts and part of another, not the dossier
verbatim. The shorter control (seven exchanges, 96,070 user characters)
kept the dossier and all seven prompts. Neither kept ordinary replies
verbatim. Both had one tool list, AGENTS and developer instructions. The
new checkpoint was window 1 rather than 4. These controls do not establish
hosted recall, fit for arbitrary histories, or preservation of other settings.

### Hosted recall after clean reconstruction

Aster, 2026-12-14. CLI 0.177.3, GPT-6.3 Astra High, revision `0448c4b`
plus the experimental clean control above. Two fictional legacy copies
shared a short field-station dossier, a corrected shipping schedule, a
call sign invented in an assistant reply and an unfinished task. The long
copy added 16 routine log exchanges (about 304,000 characters) between
the dossier and recent dialogue to push the dossier out of verbatim carryover.

Before asking about any facts, run an unrelated file calculation, compact
with the hosted model, close, apply ordinary cleanup, check the complete
new checkpoint for equality and resume in an empty store. Ask the same
open questions without tools or answer choices. Count correct answers,
not mentions. Both copies also passed a second file calculation and
returned the workspace and developer instruction markers before and after.

| Cold resume | Dossier facts | Assistant-only call sign | Recent decisions/task | Never supplied: boat registration |
|---|---|---|---|---|
| Short | 3/3 | Correct | 2/2 | Unknown |
| Long | 3/3 | Correct | 2/2 | Unknown |
| Long minus opaque item and its paired metadata entry | 0/3 | Unknown | 2/2 | Unknown |

The long checkpoint still contained the four older answers in
`retained_context`. A separate loopback replay of the cleaned copy found
none in the outgoing plaintext. The negative control left those records
and the underlying transcript intact. This supports recall through the new
opaque summary in this example, not superiority over ordinary compaction
or persistence across repeated compactions. One trial per condition.

**Importer check (Aster, 2026-12-14):** Repeated the long case with a
fresh fictional source, prior week and logs in the input. Installed the
`--replace-summaries` candidate unchanged in a disposable store. Both
file checks passed. After hosted compaction, ordinary cleanup and cold
resume, all six answers were correct, including a new assistant-only call
sign. The model marked the unsupplied registration unknown.

## Why Empty Compacted Rows Cause Walls

The TUI replay path renders each context-compaction item as `Context compacted`.

So preserving hundreds of empty `compacted` shells can produce a visible wall of:

```text
Context compacted
Context compacted
Context compacted
```

That wall is UI replay noise. It does not prove the rows are useful model memory, but it also does not prove they are safe to delete from every file.

## Fields That Matter To Ordinary Cleanup

Keep:

- original `session_meta`
- original row order when a clean source exists
- `response_item` rows that form reconstructed model history
- recent native tail rows
- `turn_context` rows in the native tail
- `world_state` rows in the native tail
- `event_msg` rows that define user-turn boundaries, rollback, token usage, and visible resume history
- `compacted` rows from a clean original source, even if the readable `message` is empty
- compacted `window_number` / window ids from clean original structure
- non-empty `compacted.payload.message` summaries when present

Strip:

- bulky old `compacted.payload.replacement_history` when reducing context pressure

Drop only when proven:

- duplicated/flooded compacted rows introduced by our own bad repair
- rows that are artifacts of marker mining/sorting, not rows from a clean original structure

Do not mine compacted shells from backups just to create timeline dividers. But if a clean original source has those rows in-place, preserving original structure is safer than guessing they are useless.

## Safe Strategy For `chat_codex_session.py`

Default should stay:

- old history becomes compact chat-focused rows
- recent native tail stays native
- readable compacted summaries stay
- the newest native checkpoint stays intact, including its full replacement history
- default cleanup retains the last checkpoint before the recent tail and strips replacement history from earlier ones
- compacted rows from clean structure are preserved unless proven to be duplicated flood artifacts
- `safe_tail_turns=1`

Best operator timing:

1. Let Codex compact.
2. Wait for compaction to finish and exit Codex. No extra turn is needed.
3. Follow the [maintenance runbook](CODEX_SESSION_SURVIVOR_RUNBOOK.md).

Running right before Codex compacts is less useful because Codex immediately creates a fresh bulky native checkpoint.

## Formatting Is A By-Product

The point of studying Codex memory is not to make prettier JSONL. The formatting rules follow from the memory rules:

- Preserve original structure first.
- Strip proven bulk second.
- Remove only proven artifacts third.

Do not flatten everything into plain chat without preserving enough native tail. Codex's reconstruction also uses:

- user-turn boundaries from `response_item` messages
- rollback markers from `event_msg`
- latest model/cwd/sandbox state from `turn_context`
- world-state replay from `world_state` and compacted window fields
- token usage from latest token-count `event_msg`

For old summarized history, exact native structure can be reduced only after we know what memory is being replaced. For the live tail, preserve native shape.

## Practical Check After Any Rewrite

Before swapping a candidate session live:

- JSONL parses line by line.
- first row still includes the original session id.
- readable compacted summaries are still present if they existed.
- old `replacement_history` bulk is gone unless intentionally kept.
- no marker wall was introduced by our rewrite.
- latest native tail still contains relevant `turn_context`, `world_state`, `event_msg`, and `response_item` rows.
