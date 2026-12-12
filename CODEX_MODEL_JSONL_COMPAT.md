# Codex JSONL model compatibility

Last investigated: 2026-12-12 (Aster)

## Stable loader contract

All models checked so far keep the core records used by `chat_codex_session.py`:

- top-level records: `session_meta`, `turn_context`, `event_msg`, `response_item`, and sometimes `compacted`
- turn boundaries: `event_msg.payload.type` with `task_started` / `task_complete`
- chat messages: `response_item.payload.type == "message"` and `role in {user, assistant}`

Unknown fields are preserved in the native safe tail because `compact_record()` deep-copies records and edits only known heavy fields.

## Astra 6.2 to 6.3 / Codex CLI 0.167.1 to 0.177.3

**Display passed; resumed model input differed after chat cleanup.** On the
first completed 6.3 High turn of an existing legacy thread, the turn boundaries,
chat records and reported 828,400-token window remained intact. We observed
`response_item.additional_tools`, `response_item.configuration_update` (High)
and a model field in `token_usage_record`. Both response types were already
defined in [0.167.1](https://github.com/openai/codex/blob/rust-v0.167.1/codex-rs/protocol/src/models.rs);
their appearance here does not establish a model-specific format change.

**Disposable controls, not personal sessions.** Using the loopback provider
from `probe_codex_chat.py`, start a native 6.2 Low turn, compact, then run
two High turns (stay on 6.2 or switch to 6.3). Resume each branch in an empty
store with the same prompt. Compare both displayed chat and the **entire**
outgoing `input` array, normalizing generated message IDs and temporary home
paths. The existing probe's single post-checkpoint turn missed this difference.

- In both legacy and paginated mode, 0.177.3 sent one tool list on untouched
  resume and two identical lists after default cleanup (20,644 serialized bytes
  per list in this fixture). This happened with both model selections.
  Removing only `world_state` reproduced duplication; dropping only the earlier
  standalone `additional_tools` row did not. On 0.167.1 with 6.2, cleanup
  repeated setup text but not a tool list.
- Combining the cleaned prefix with the original checkpoint and **all later
  rows** matched the untouched input in all six comparisons. This supports the
  [checkpoint boundary](CODEX_SESSION_ANALYSIS.md#interactive-recurrence-2026-11-30)
  now offered by `--keep-current-span`. Keeping just the last turn is not equivalent.
- This measures CLI replay, not hosted inference, billing or the earlier HTTP
  400. The local provider did not natively emit the effort update; a separate
  injected control did not forward it in either branch. Restoring just
  `world_state` stopped duplicate tools but left out a model-switch developer
  message in both formats.

### Hosted replay and recall (December 12, Aster)

Stock 0.177.3, GPT-6.3 Astra High, Session Survivor `03473dc`. Two new
fictional threads (paginated and legacy), native compact, then multiple turns.
End with a calculation based on one tool result and confirm the final turn
contains an encrypted reasoning record. Close the client. Resume each variant
in a fresh store, read a new job card with one tool call, and check the answer
**after** the tool result. All 26 trials returned a tool result; six then
failed with `unsupported_persisted_item_context`.

| Variant | Completed / attempted |
| --- | ---: |
| Default chat cleanup, final reasoning record stripped of encrypted content | 0/4 |
| Default plus post-checkpoint world state | 0/2 |
| Default plus original final reasoning record | 4/4 |
| Both additions | 2/2 |
| Default minus the whole stripped reasoning record | 3/3 |
| Original last turn, original span, or untouched file | 9/9 |
| Original span minus reasoning, or default with no final reasoning record to strip | 2/2 |

Restoring just `encrypted_content` was the only parsed field difference in
the matched default/retained pairs (+3,899 and +4,431 bytes). The incomplete
record is the strongest explanation **for these fixtures**, not proof of
the cause of every past 400. The unrelated file aggregation task also failed
under default cleanup in both formats. No billing inference from byte counts.

On the paginated continuation task, untouched and full-span copies scored
14/14 twice each. Keeping just final reasoning scored 12/14 twice, as did
keeping it with world state: both facts available only in an earlier tool
result were lost. The updated ticket, rationale, new route calculation and
unrelated sort survived. The final tool result was a list, which the current
string-only placeholder logic leaves intact. This is not evidence that
reasoning can recover a removed tool result. No personal sessions were used.

**After the fix:** Both the default (retain tail reasoning) and
`--keep-current-span` passed the unrelated live tool task in both formats
after two cleanup passes. The span option matched the untouched normalized
input in the six loopback comparisons above. These checks cover the chat command, not the separate
`safe` profile or v3 import.

**Setup fix (Aster, December 12):** Default cleanup now keeps setup records
from the latest usable checkpoint turn. On 0.177.3 the resumed input equaled
the original minus one old tool exchange in all eight loopback controls:
legacy/paginated, with/without compaction, staying on 6.2/switching to 6.3.
This includes the model-switch instructions, without a duplicate tool list.

## `gpt-6-astra` / Codex CLI `0.153.3`

Verified: 2026-09-04

The first 12 Astra turns were compared at the exact byte boundary where the long session changed from `gpt-5.6-sol` on the previous CLI to `gpt-6-astra` on Codex CLI `0.153.3`. Because the model and CLI changed together, the additions below belong to that combined runtime boundary rather than conclusively to the model alone.

### Observed additions

- `turn_context.payload` gained `root_turn_id`.
- A top-level `token_usage_record` is emitted after model responses. Its payload identifies the thread, session, turn, root turn, and response and reports response, turn, and cumulative thread token usage.

The existing `world_state` record predates Astra; it first appeared in this session under the earlier runtime.

### Session-survivor compatibility

- The 12 sampled turns retained balanced `task_started` / `task_complete` boundaries.
- Message, reasoning, custom-tool-call, and custom-tool-output shapes remained compatible.
- `compact_record()` preserves `root_turn_id` and passes `token_usage_record` through unchanged in the native safe tail.
- Chat-focused old-history compaction discards old token-usage bookkeeping with other non-message machinery. This does not remove conversation memory, and Codex can resume session files created before these records existed.

## `gpt-5.3-codex` and `gpt-5.5`

Verified: 2026-06-03

### What was compared

Representative sessions:

- `gpt-5.3-codex`: `/home/marcos/.codex/sessions/2026/05/29/rollout-2026-05-29T09-45-16-019e7432-5663-7e11-bae0-a407b21dd025.jsonl`
- `gpt-5.5`: `/home/marcos/.codex/sessions/2026/06/02/rollout-2026-06-02T17-55-20-019e8a8c-737b-7f42-83a2-3f588bdb0e36.jsonl`

Dry-run compaction was executed on both with `chat_codex_session.py`.

### Result

`chat_codex_session.py` is compatible with both models. Switching a session between them, including switching back, preserves the loader contract above.

### Observed differences

These differences were seen in real files, but they do not break chat compaction:

- `turn_context`
  - `gpt-5.5` often has `workspace_roots`
  - `gpt-5.3-codex` may have `file_system_sandbox_policy`
- `session_meta`
  - `gpt-5.5` may include `thread_source`
- `event_msg` payload
  - `gpt-5.5` may include `duration`, `invocation`, `result`
- `response_item` payload
  - `gpt-5.5` may include `namespace` on tool-call records
- value-level drift
  - model name and effort differ (`gpt-5.3-codex`/`xhigh` vs `gpt-5.5`/`high` in sampled files)
  - `turn_context.summary` appears as `auto` more often in the `gpt-5.5` sample

### Why current script still works

- Old history compaction uses stable message shape only (`response_item.message` user/assistant text).
- Unknown keys such as `namespace`, `workspace_roots`, and `thread_source` are preserved in the native safe tail.
- Turn boundary logic depends on `task_started`/`task_complete`, which are present in both.

## `gpt-5.5` to `gpt-5.6-sol`

Observed: 2026-07-11; compaction verified: 2026-07-12

Runtime boundary:

- before restart: `gpt-5.5`, Codex CLI `0.142.3`
- after restart: `gpt-5.6-sol`, Codex CLI `0.144.1`

Because both the model and CLI changed, only the model value and context-window change can confidently be called model-related. The new metadata records below are attributed to Codex CLI `0.144.1`.

### Model-related observations

- `turn_context.payload.model` changed from `gpt-5.5` to `gpt-5.6-sol`.
- The configured context window is `372000`; runtime `task_started` and token-count records report an effective window of `353400` (95%).
- Message, reasoning, function-call, and custom-tool-call payload shapes remained compatible.

### Codex CLI `0.144.1` observations

- `event_msg.payload.type == "thread_settings_applied"` is written before turns.
- A top-level `world_state` record stores the current AGENTS/environment baseline.
- `turn_context` includes `approvals_reviewer`.
- Existing compacted rows already had `window_id`, `previous_window_id`, `first_window_id`, and `window_number`; those fields are not a 5.6 addition.

The startup injected one 25,176-character `model_switch` developer message. It is not repeated each turn. Later 5.6 checkpoints exclude this developer row.

### Session-survivor compatibility

- Core format checks still pass: `task_started`, `task_complete`, and `response_item.message` remain present.
- Both function-call and custom-tool-call records are already handled.
- New fields and records are preserved while they remain in the native safe tail.
- Once `world_state` leaves that tail, chat-focused old-history compaction drops it. Codex emits a fresh full snapshot after compaction/resume, so this does not lose conversation memory.

### Native 5.6 compaction

Two dedicated compaction turns were inspected in Codex session `019cc298-733e-7610-a564-58fdd8969d48`:

- window 9: 103 user-message items plus one encrypted compaction item; 136,164 replacement-history bytes
- window 10: 129 user-message items plus one encrypted compaction item; 150,873 replacement-history bytes

Both retain the existing six-field compacted payload (`message`, `replacement_history`, and four window fields). `payload.message` is empty; the machine summary is the encrypted compaction item. There are no assistant or developer message rows, and the one-time `model_switch` block is absent. Chat maintenance preserves the newest native checkpoint unchanged.

## Practical guidance

- For normal live maintenance, keep using `chat_codex_session.py`.
- Keep `--safe-tail-turns >= 1` (default already does this).
- Default behavior preserves the newest checkpoint unchanged, including every retained user message and native memory, and strips superseded older checkpoint bulk. There is no user-message limit.
- `--normalize-model` in `compact_codex_session.py` is optional and only for explicit model-field cleanup.

## Caveat

Most observed differences are tied to Codex CLI version/runtime metadata, not model response format. If a future CLI removes `task_started`/`task_complete` or `response_item.message`, that is a real schema break and requires script updates.
