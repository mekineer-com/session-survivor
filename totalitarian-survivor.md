# Take a Claude Code conversation back to an earlier reply

Sometimes Claude Code blocks a reply and then continues to block replies
to unrelated questions. You can restore the same session to just before
the problem began and keep the earlier conversation.

Find the last reply **before the discussion that led to the first blocked
response**. Everything after that reply will remain in your backup but no
longer appear in the restored conversation.

The easiest way is to close the affected session and give another coding
agent this guide, the project folder and a distinctive phrase from that
reply. Ask it to confirm the cutoff with you before replacing the file.
You can also follow the steps yourself.

## Back up the session

1. If you use a program that sends messages to Claude, stop it first.
   Close Claude Code and
   [check that the process has stopped](CLAUDE_SESSION_ANALYSIS.md#closed-means-no-process).
2. Search the contents of the `.jsonl` files under `~/.claude/projects/`
   for that phrase. Confirm you recognize the last few exchanges in the
   matching file. Its filename without `.jsonl` is the session ID.
   Make a private backup outside the project and verify it matches the original.
3. If you have a backup that ends at the chosen reply, check its session ID
   and [restore a copy of it](#resume-the-conversation). Otherwise, make
   a second copy of the current session and edit only that copy.

## Remove the later messages

Each line in the file is a record. One reply can span many records.
Search for a distinctive phrase from the last reply you want to keep.
Find the assistant's actual reply, not a later quote of it.

Keep the records that finish the reply. Delete the first record of the
next exchange and every line below it. A background notification can
start that exchange before the next typed message.

| Example record | Action |
| --- | --- |
| `assistant` with `end_turn` | Keep the chosen reply |
| `system` with `stop_hook_summary` | Keep |
| `system` with `turn_duration` | Keep |
| `queue-operation` with the next notification | Delete from here to the end |

Use the conversation to identify the cutoff. Your file may have different
records. If you can't tell where the turn ended, don't guess.

Check that each line still parses as JSON and the entire copy matches the
beginning of the backup byte for byte. Check the last reply and session ID.

## Resume the conversation

With Claude still closed, confirm the original hasn't changed since you
backed it up. Put the checked copy in its place under the original filename.
If you use [Number One](https://github.com/mekineer-com/number-one#when-your-advisor-stops-answering-even-simple-questions),
check for other copies of the discussion before restarting the watcher.

From the same project folder, run `claude --resume <session-id>`. Look at
the last exchange and confirm Claude can answer a question about it.

Restoring a conversation doesn't undo edits to your project files.
If an old decision comes back,
check [Claude's memory notes](https://code.claude.com/docs/en/memory),
including `MEMORY.md` and any notes it links to. Correct a stale note rather
than discarding more conversation.

To undo the repair, close Claude Code, save any new work separately, and
restore your untouched backup.

This procedure is for Claude Code only. [Codex can split one conversation
across files](README.md#difficulties).
