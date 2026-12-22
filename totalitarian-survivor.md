# Restore a Codex or Claude Code conversation to an earlier reply

Your AI provider's safety filters can mistake ordinary work for a security
threat and block your agent's reply. Changing the subject doesn't remove
the earlier discussion from the conversation, so the filters may keep
blocking replies even to questions like "Are you there?"

You can ask another coding agent to restore the same session to just
before the problem began and keep the earlier conversation.

## What to give the other agent

Find the last reply **before the discussion that led to the first blocked
response**. Everything after that reply will remain in your backup but no
longer appear in the restored conversation. Edits to project files stay
as they are.

Stop any program that sends messages to the affected session, then close
that session. Give the other agent this guide, the name of the tool
(Codex or Claude Code), the project folder and a distinctive phrase from
the reply you want to keep.

## Instructions for the agent doing the repair

Use the guide for the affected session:

- [Codex session analysis](CODEX_SESSION_ANALYSIS.md) and
  [Codex runbook](CODEX_SESSION_SURVIVOR_RUNBOOK.md) for linked files,
  replacement checks and the display index.
- [Claude Code session analysis](CLAUDE_SESSION_ANALYSIS.md) for conversation
  history, background tasks and what Claude loads when it resumes.

1. Locate the session and confirm its process has stopped. Show the user
   the last reply you plan to keep and ask them to confirm it.
2. Back up the full session privately and verify the backup. Work on a copy.
3. Keep the original history through the complete turn the user chose.
   Remove only later turns from the copy. Preserve the session ID and any
   links to earlier history. Stop if the repair would change another session.
4. Validate the copy against the backup. Confirm the original is still
   closed and unchanged before replacing it. For Codex, follow the runbook's
   display index reset instructions if applicable.
5. Give the user the backup location and the exact command to resume the
   repaired session by ID.

## Resume the same session

Run the command the other agent gave you. Check the last visible exchange
and ask the agent a question about it.
If the old discussion comes back, check whether the agent saved a separate
memory note about it.
If you use [Number One](https://github.com/mekineer-com/number-one#when-your-advisor-stops-answering-even-simple-questions),
check for other copies of the discussion before restarting the watcher.

To undo the repair, close the session, save any new work separately, and
restore your untouched backup.
