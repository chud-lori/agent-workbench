#!/usr/bin/env bash
# Crew hooks (setup.sh --crew): records the session's state (working, at_prompt, idle, limit, failed, ended) in .state/ledger.sqlite.
# Wired on several events with one script; ledger.session_event maps each payload. Prints nothing and always exits 0.

WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
. "$WORKBENCH/harness/hooks/lib/hook-input.sh" || exit 0
read_hook_input
[ -n "$HOOK_SESSION_ID" ] || exit 0
printf '%s' "$HOOK_PAYLOAD" | python3 "$WORKBENCH/run_cli.py" session-event >/dev/null 2>>"$HOOK_ERROR_LOG" || true
exit 0
