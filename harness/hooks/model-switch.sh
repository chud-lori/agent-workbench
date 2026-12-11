#!/usr/bin/env bash
# PostModelSwitch: prints the new model's prompting guidance, which Claude Code sends with the next request.
# Silent when the model did not change for this session, and always exits 0.

WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
. "$WORKBENCH/harness/hooks/lib/hook-input.sh" || exit 0
read_hook_input
python3 "$WORKBENCH/run_cli.py" guidance-brief <<<"$HOOK_PAYLOAD" 2>>"$HOOK_ERROR_LOG" || true
exit 0
