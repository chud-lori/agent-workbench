#!/usr/bin/env bash
# Status line wrapper (setup.sh --crew): records the payload's rate_limits in .state/ledger.sqlite, then runs the
# status line command it wraps, passed as $1, on the same payload. Only subscription plans carry rate_limits.

WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
. "$WORKBENCH/harness/hooks/lib/hook-input.sh" || exit 0
read_hook_input
if [ -n "$HOOK_SESSION_ID" ] && [[ $HOOK_PAYLOAD == *'"rate_limits"'* ]]; then
    printf '%s' "$HOOK_PAYLOAD" | python3 "$WORKBENCH/run_cli.py" usage-record >/dev/null 2>>"$HOOK_ERROR_LOG" || true
fi
[ -n "$1" ] && printf '%s' "$HOOK_PAYLOAD" | bash -c "$1"
exit 0
