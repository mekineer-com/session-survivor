# Restore a Codex or Claude Code conversation to an earlier reply

Your AI provider's safety filters can mistake ordinary work for a security
threat and block your agent's reply. Changing the subject doesn't remove
the earlier discussion from the conversation, so the filters may keep
blocking replies even to questions like "Are you there?"

You can ask another coding agent to remove the discussion that led to the
blocked response.

## Instructions for the agent doing the repair

Use the guide for the affected session:

- [Codex session analysis](CODEX_SESSION_ANALYSIS.md) and
  [Codex runbook](CODEX_SESSION_SURVIVOR_RUNBOOK.md) for linked files,
  replacement checks and the display index.
- [Claude Code session analysis](CLAUDE_SESSION_ANALYSIS.md) for conversation
  history, background tasks and what Claude loads when it resumes.

## Before resuming the trimmed session

Check the agent's saved memory notes for copies of the discussion.
If you use [Number One](https://github.com/mekineer-com/number-one#when-your-advisor-stops-answering-even-simple-questions),
check the shared files before reopening the session.

## Resume the trimmed session

Tell your agent not to read any file that could be a trigger,
avoiding triggering words in the process.
