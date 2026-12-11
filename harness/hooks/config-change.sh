#!/usr/bin/env bash
# ConfigChange: records a config:change guard event in .state/ledger.sqlite, so a settings or
# hook edit mid-session shows up beside the guard decisions it may change. Prints nothing; always exits 0.

WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
. "$WORKBENCH/harness/hooks/lib/hook-input.sh" || exit 0
read_hook_input
[ -w "${HOOK_ERROR_LOG%/*}" ] || HOOK_ERROR_LOG=/dev/null
printf '%s' "$HOOK_PAYLOAD" | python3 "$WORKBENCH/harness/hooks/lib/guard_log.py" config-change >/dev/null 2>>"$HOOK_ERROR_LOG" || true
exit 0
