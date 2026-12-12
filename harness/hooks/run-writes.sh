#!/usr/bin/env bash
# PreToolUse(Bash) and PostToolUse(Edit|Write|MultiEdit|NotebookEdit|Bash), in cue runs only: records the file the
# run edited, or the watched refs a Bash call moved, in .state/crew.sqlite, so a watch never wakes on its own run's work.
# Prints nothing and always exits 0.

[ -n "${AGENT_WORKBENCH_RUN_ID:-}" ] || exit 0
WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
. "$WORKBENCH/harness/hooks/lib/hook-input.sh" || exit 0
read_hook_input
printf '%s' "$HOOK_PAYLOAD" | python3 "$WORKBENCH/run_cli.py" cue record-write >/dev/null 2>>"$HOOK_ERROR_LOG" || true
exit 0
