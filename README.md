# Session Survivor: Rebuild your coding agent's memory from past conversations

Session Survivor lets you renew your agent's existing memory rather than maintain a second memory system alongside it.

As conversations grow, coding agents automatically summarize older exchanges. Repeated summarization can accumulate inaccuracies and lose important details. Session Survivor lets you reconstruct that memory from the original conversations, choosing which experiences, decisions and lessons to preserve.

When Codex compacts a conversation, it saves a summary called a checkpoint. Session Survivor's v3 removes all existing checkpoints. The next time Codex compacts, it creates an entirely new checkpoint from your reviewed summaries and recent conversation, breaking the chain of accumulated summarization errors.

When Codex reads a file or runs a command, it saves the output alongside
your conversation. After a compaction (automatic or via `/compact`), Codex
builds the model's context from the summary and messages it kept at that
point, plus everything since. The original records from before that
compaction stay on disk, but Codex no longer uses them to build that
context. Session Survivor removes the old tool output and keeps the
conversation.
In [our Codex tests](CODEX_SESSION_ANALYSIS.md#resume-timing-aster-2026-12-12),
cleanup reduced a **166 MB** session to **about 1.3 MB** while keeping all
401 prompts and their replies.

**Session Survivor can also free up context without using any of your AI
allowance.** When you finish a task, you can remove tool output generated
since the last compaction. That leaves more room for your next task when
you resume in Codex or Claude Code. Cleanup runs locally and keeps the
conversation. No need to run `/compact`.

## Quick start

To renew memory, follow the [summary guide](SUMMARIES.md). In Claude Code
you can read and correct the existing summary directly. For Codex and Grok
Build, v3 imports summaries you write and review. In Codex, these replace
the older exchanges they cover. The backup keeps the original wording.

To shrink the file and keep the conversation without writing a new
summary, use the cleanup commands below.

**Use ordinary Codex or Claude cleanup between tasks.** It can remove tool
output even from the task you just finished. If a finding you need later
appears only in a tool result, record it in the conversation or project notes
before closing the session.

| CLI | Session to select |
| --- | --- |
| [Codex](#codex) | Current rollout in `~/.codex/sessions/` |
| [Claude Code](#claude) | `~/.claude/projects/<project>/<session-id>.jsonl` |
| [Grok Build](#grok-build) | Whole session directory in `~/.grok/sessions/` |

If you don't know the Claude session ID, search the project's JSONL files
for a distinctive phrase from your most recent prompt. Check the last few
messages to confirm you found the right conversation.

Close the session and make sure its process has stopped. From the repository
root, run the command for your CLI using Python 3.11+ on a Unix-like
system. Substitute your own paths and use a fresh, private output folder
outside the session. For unfinished Codex work,
add `--keep-current-span`. For Grok with summaries, add `--current-chat-only`.

```sh
python3 chat_codex_session.py /path/to/rollout.jsonl --output-root outputs/codex-1 --show-summary
python3 chat_claude_session.py /path/to/claude.jsonl --output-root outputs/claude-1 --show-summary
python3 chat_grok_session.py /path/to/grok/session-uuid --output-root outputs/grok-1
```

The command leaves the original in place. The output folder contains a
backup, a proposed replacement (the **candidate**) and a manifest listing
their checksums. `--show-summary` prints a cleanup report. Use `--help` to
see all options. To finish, [check and install the candidate](#check-and-install).

## Difficulties

**Has Codex or Claude Code stopped answering even unrelated questions?**
You can ask another agent to [restore the conversation to an earlier
reply](totalitarian-survivor.md). Ordinary cleanup keeps the conversation.

**One Codex conversation can span several files.** After a fork or rewind,
Codex may read the beginning of the conversation from an earlier file.
Ordinary cleanup can shrink the current file and keep that link. V3 needs
the conversation in a single file.

**What you can scroll back to and what the agent remembers are different.**
As a conversation grows, the coding tool summarizes older exchanges to fit
the model's working memory. The full exchange can still be in the session
file long after a detail has disappeared from the [model's view](CODEX_CLI_SESSION_MEMORY.md#what-actually-becomes-model-memory).

**File size and startup time can tell different stories.** In our test
with a fictional conversation, the older Codex format opened faster after cleanup.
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

Claude sometimes leaves recent replies out of its summary and carries them
forward separately. Cleanup keeps that dialogue, the summaries, your queued
follow-ups, the session title and the selected agent.

By default, cleanup removes thinking and ordinary tool exchanges even from
the last reply. It also removes embedded images and documents. The backup
keeps those attachments and any replies you abandoned by rewinding.

To keep the last turn's tool calls with shortened results, add
`--safe-tail-turns 1` (the previous default). A follow-up queued during
Claude's reply belongs to that same turn. If you're still working on the
task, skip cleanup and resume the original session.

See [what cleanup keeps](CLAUDE_SESSION_ANALYSIS.md#ordinary-cleanup)
and [how to verify Claude has stopped](CLAUDE_SESSION_ANALYSIS.md#closed-means-no-process).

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

For Codex and Grok Build sessions, have a model draft dated summaries,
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
