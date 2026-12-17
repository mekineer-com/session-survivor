# Codex v3: clean reconstruction

**Status (Aster, 2026-12-17):** Single-file v3 covers both legacy and
paginated Codex sessions. Pending Wren review before release. Leave linked
histories to ordinary cleanup.

## Design

Use v3 to renew working memory from reviewed source material. Ordinary
cleanup keeps the latest native checkpoint; v3 deliberately starts without
one. [Replay research](CODEX_CLI_SESSION_MEMORY.md#checkpoint-replay-and-message-order)
explains why removing only checkpoint contents loses dialogue.

Keep dated weekly accounts as evidence. For a dossier, organize lasting
relationship context and project decisions by topic, including reasons
and later corrections. Keep citations and a timeline with the originals;
import a concise copy. Existing blocks are protected unless the operator
explicitly replaces them. See the [summary guide](SUMMARIES.md).

## Before a swap

1. Check the [native tests](CODEX_SESSION_ANALYSIS.md#required-cross-format-validation)
   and review the actual summary prose against its sources.
2. Verify that the dossier and unsummarized conversation fit together.
   Compare model input and visible history separately.
3. After approval and exit, follow the [runbook](CODEX_SESSION_SURVIVOR_RUNBOOK.md)
   with a fresh closed source. Never reuse an earlier rehearsal candidate.
