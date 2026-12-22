# Take a Claude Code conversation back to an earlier reply

We had an assistant who stopped answering even "Are you there?" We wanted
to keep months of work together and undo just the last hour.
We restored the same session to the point where the previous task ended.

This is a manual repair for Claude Code. [Codex can split one conversation
across files](README.md#difficulties), so don't use this procedure on Codex.

## Choose where to stop

Find the last reply you want to keep. For example, suppose you discussed
two grant applications, then spent an hour on an unrelated problem. You
want to come back to the applications. Check whether you also made any
decisions during that hour that you'll want to keep.

1. If you use a program that sends messages to Claude, stop it first.
   Close Claude Code and
   [check that the process has stopped](CLAUDE_SESSION_ANALYSIS.md#closed-means-no-process).
2. Find the conversation in `~/.claude/projects/<project>/<session-id>.jsonl`.
   Confirm you recognize the last few exchanges. Make a private backup outside
   the project and verify it matches the original.
3. Work on a second copy. If you already have a backup from the end of
   the previous task, use a copy of that instead. Check the session ID.

## If you don't have a backup from that moment

Each line in the file is a record. One reply can span many records.
Search for a distinctive phrase from the reply about the applications.
Find the assistant's actual reply, not a later quote of it.

Claude writes a few more lines after it answers. In our file the next
conversation started with a notification, **before** anyone typed another
message. Here's what the last few lines looked like, abbreviated:

| Record | What we did |
| --- | --- |
| `assistant` with `end_turn` | Kept the answer we wanted |
| `system` with `stop_hook_summary` | Kept it with that answer |
| `system` with `turn_duration` | Last line we kept |
| `queue-operation` with the next notification | Removed this line and everything below it from the copy |

Use the conversation to identify the cutoff. Your file may have different
records. If you can't tell where the turn ended, don't guess.

Check that each line still parses as JSON and the entire copy matches the
beginning of the backup byte for byte. Check the last reply and session ID.

## Resume the conversation

With Claude still closed, confirm the original hasn't changed since you
backed it up. Put the checked copy in its place under the original filename.
If you use [Number One](https://github.com/mekineer-com/number-one#when-your-advisor-stops-answering-even-simple-questions),
check what the watcher will deliver before restarting it.

From the same project folder, run `claude --resume <session-id>`. Look at
the last exchange and ask a question about it, such as "Which application
did we decide to submit first?"

Restoring a conversation doesn't undo edits to your project files.
If an old decision comes back,
check [Claude's memory notes](https://code.claude.com/docs/en/memory),
including `MEMORY.md` and any notes it links to. Correct a stale note rather
than discarding more conversation.

To undo the repair, close Claude Code, save any new work separately, and
restore your untouched backup.
