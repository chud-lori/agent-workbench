# Sourced by the Claude Code hooks so each reads its stdin payload the same way.
# read_hook_input sets HOOK_PAYLOAD (exported, raw stdin) and HOOK_SESSION_ID
# (the top-level session_id, or empty when absent or not a plain id).
# HOOK_ERROR_LOG is where a hook sends stderr it must not show but must keep.

HOOK_ERROR_LOG="${AGENT_WORKBENCH_STATE_DIR:-$WORKBENCH/.state}/hook-errors.log"
# A 2>> redirect that cannot open its file makes bash skip the whole command, so fall back to /dev/null.
if ! { [ -f "$HOOK_ERROR_LOG" ] && [ -w "$HOOK_ERROR_LOG" ]; } \
    && ! { [ ! -e "$HOOK_ERROR_LOG" ] && [ -d "${HOOK_ERROR_LOG%/*}" ] && [ -w "${HOOK_ERROR_LOG%/*}" ]; }; then
    HOOK_ERROR_LOG=/dev/null
fi

read_hook_input() {
    HOOK_PAYLOAD="$(cat)"
    export HOOK_PAYLOAD
    HOOK_SESSION_ID=""
    # Escaped quotes inside string values cannot match, so only a real "session_id" key does.
    local pattern='"session_id"[[:space:]]*:[[:space:]]*"([A-Za-z0-9_-]{1,64})"'
    if [[ $HOOK_PAYLOAD =~ $pattern ]]; then
        HOOK_SESSION_ID="${BASH_REMATCH[1]}"
    fi
}
