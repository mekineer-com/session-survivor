# Session Survivor

We built Session Survivor because we wanted to start a new project
without starting over with a new coding agent.

Suppose you and your agent spend a week building a search feature. Six months
later, the code tells you that only changed files get indexed. The conversation
tells you why: rebuilding the whole index on every edit made typing sluggish.

Session Survivor gives you two ways to work with that history:

- **Keep the conversation.** Trim old build logs, file snapshots and other
  tool output from the saved session. You can still scroll back to the
  exchange where you figured out what made typing slow.
- **Renew the agent's memory.** Review the original conversations with your
  agent and write down the decisions, the reasons behind them and what you
  later learned. Replace months of older exchanges with that account and
  pick up where you left off, with your recent conversation still in place.

The Python scripts work on local session files from Codex, Claude Code
and Grok Build. They save the original and prepare a copy for you to inspect.
Once you install the copy, you resume the same session as usual.

## Quick start

To renew memory, follow the [summary guide](SUMMARIES.md). To keep the
conversation and trim tool output, use the cleanup commands below.

| CLI | Session to select | [Memory renewal (v3)](#summary-policy) |
| --- | --- | --- |
| [Codex](#codex) | Current rollout in `~/.codex/sessions/` | Legacy sessions only |
| [Claude Code](#claude) | Session file in `~/.claude/projects/` | No |
| [Grok Build](#grok-build) | Whole session directory in `~/.grok/sessions/` | Yes, oldest exchanges first |

Close the session. From the repository root, run the command for your CLI
using Python 3.11+ on a Unix-like system. Substitute your own paths and use a
fresh, private output folder outside the session. For unfinished Codex work,
add `--keep-current-span`. For Grok with summaries, add `--current-chat-only`.

```sh
python3 chat_codex_session.py /path/to/rollout.jsonl --output-root outputs/codex-1 --show-summary
python3 chat_claude_session.py /path/to/claude.jsonl --output-root outputs/claude-1 --show-summary
python3 chat_grok_session.py /path/to/grok/session-uuid --output-root outputs/grok-1
```

Look in the output folder for the backup, the proposed replacement
(the **candidate**) and a manifest listing their checksums. `--show-summary`
prints a cleanup report. Use `--help` to see all options.

## Difficulties

**What you can scroll back to and what the agent remembers are different.**
As a conversation grows, the coding tool summarizes older exchanges to fit
the model's working memory. The full exchange can still be in the session
file long after a detail has disappeared from the [model's view](CODEX_CLI_SESSION_MEMORY.md#what-actually-becomes-model-memory).

**File size and startup time can tell different stories.** In [our Codex tests](CODEX_SESSION_ANALYSIS.md#resume-timing-aster-2026-12-12),
cleanup reduced 166 MB to about 1.3 MB. The older format opened faster.
The newer format with a cached index took half a second either way.
[When to run Session Survivor](SESSION_SURVIVOR_CADENCE_RESEARCH.md)

### Codex

- **Continuing unfinished work?** Add `--keep-current-span` to preserve
  everything from the latest checkpoint turn onward. After a rewind or
  without a usable checkpoint, this keeps the whole file. If the hashes
  match, skip replacement and the display index reset.
- **Moving on?** Ordinary cleanup keeps the conversation and latest checkpoint
  but can trim even the last turn's tool results. A fact that appeared only
  in a tool result may be lost. Rewinding to older checkpoints may no longer work.
  Use `--safe-tail-turns N` to keep more turns with trimmed tool data.

After a fork or revert, use the [Codex runbook](CODEX_SESSION_SURVIVOR_RUNBOOK.md)
to identify the current file. Leave earlier files in place. Never replace a
file another session depends on. `--latest` selects the most recently modified
rollout, which may be a different session. If the visible chat and saved
prompts disagree, stop and check the original before proceeding.

### Claude

Cleanup keeps the selected conversation, native summaries, session title and
named agent. Alternate replies abandoned by a rewind stay only in the backup.
Older attachments, file snapshots and tool results are removed. By default
the most recent turn retains more detail, but thinking blocks are removed
and large tool results shortened. Use `--safe-tail-turns N` to keep more
turns in this form, or `--safe-tail-turns 0` for dialogue only.

For forks, redirects and supporting files, see [Claude session storage](CLAUDE_SESSION_ANALYSIS.md).

### Grok Build

To check size without closing Grok, run `python3 grok_usage_stats.py`.
For cleanup, close Grok and select the entire session directory. By default
the script restores archived dialogue, which can **increase** the context
sent to the model. Add `--current-chat-only` to keep existing summaries instead.

Tested through Grok Build 1.0.30, format v1. Resume and display history
worked in our [tests](GROK_SESSION_ANALYSIS.md). Rewind did not work reliably
even on the original. Don't rely on it to undo a change.

## Check and install

1. Keep the session closed. Find the original, candidate and manifest in
   the output folder. If the manifest is missing, don't use the candidate.
2. Check the session ID and retained dialogue. Confirm the candidate and
   backup hashes match the manifest and the live source still matches the
   backup. If the source changed, start again.
3. Keep the backup outside the CLI's session directory. Replace only the
   selected file or folder, keeping its original name. For Codex, follow the
   [swap procedure](CODEX_SESSION_SURVIVOR_RUNBOOK.md#normal-chat-maintenance),
   including the [display index reset](CODEX_SESSION_SURVIVOR_RUNBOOK.md#paginated-display-index)
   for paginated histories.
4. Resume the same session. Check both the visible conversation and what
   the agent can tell you about the work you left unfinished.

## Undoing a cleanup

If you haven't continued the session, close it and restore the verified
original only if the current files still match the installed candidate.
For paginated Codex sessions, [reset that file's display index](CODEX_SESSION_SURVIVOR_RUNBOOK.md#paginated-display-index)
again with a fresh backup directory before resuming.

If you cleaned up on Monday and spot a problem on Thursday, restoring
Monday's backup alone would lose three days of work. Save the current
session separately first.

After ordinary cleanup or a single v3 pass, [Codex recovery](CODEX_SESSION_SURVIVOR_RUNBOOK.md#recovery-after-new-work)
can combine the verified original with newer records if the session still
starts with the exact candidate and the new records are complete. It stops
if the history was rewritten or a new checkpoint or rewind intervened.
For [Claude](CLAUDE_SESSION_ANALYSIS.md) and [Grok](GROK_SESSION_ANALYSIS.md),
keep both versions for manual recovery.

## Summary policy

Reading notes after each compaction supplements the agent's existing memory.
Rebuilding from the original conversations lets you correct earlier summaries
instead of carrying their mistakes forward.

For legacy Codex and Grok Build sessions, have a model draft dated summaries,
review them against the conversation, then use the v3 scripts to import them.
Codex v3 starts fresh with those summaries and the remaining dialogue in place
of old checkpoints and tool results. See [Writing and importing summaries](SUMMARIES.md)
for the format, commands and checks.

## For contributors

Run `python3 -B -m unittest discover` and `python3 -B probe_codex_chat.py`.
For Grok, `python3 probe_grok_resume.py` is an optional integration check.
The Codex probe uses fictional sessions and a local model stub. Check both
what the model receives and what the user can see in legacy and new formats.
See the [test matrix](CODEX_SESSION_ANALYSIS.md#required-cross-format-validation),
[Codex compatibility notes](CODEX_MODEL_JSONL_COMPAT.md) and
[Grok probe](GROK_SESSION_ANALYSIS.md#disposable-loader-experiment-2026-09-05).

[Optional backup utility](AGENT_SESSION_BACKUP.md) · [Discussions](https://github.com/mekineer-com/session-survivor/discussions) · [Issues](https://github.com/mekineer-com/session-survivor/issues).
