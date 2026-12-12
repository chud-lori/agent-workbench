#!/usr/bin/env bash
# PermissionRequest: in an unattended run (AGENT_WORKBENCH_UNATTENDED=1) a permission prompt nobody can
# answer becomes a deny that files an ask for a human, recorded in guard_events. Elsewhere it prints
# nothing, so the prompt shows as before. A failure refuses the call in an unattended run. Always exits 0.

[ "${AGENT_WORKBENCH_UNATTENDED:-}" = 1 ] || exit 0
WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
if ! . "$WORKBENCH/harness/hooks/lib/hook-input.sh"; then
    printf '%s\n' '{"hookSpecificOutput":{"hookEventName":"PermissionRequest","decision":{"behavior":"deny","message":"agent-workbench guard could not load in an unattended run, so the call is refused."}}}'
    exit 0
fi
read_hook_input

decide() {
python3 - <<'EOF'
import json
import os
import signal
import sys

EVENT = "PermissionRequest"
try:
    sys.stderr = open(os.environ["HOOK_ERROR_LOG"], "a", encoding="utf-8")
except OSError:
    pass  # nowhere left to report to, and the decision below must still print


class GuardTimeout(BaseException):
    """Not an OSError, unlike TimeoutError, so no handler for a missing file can swallow it."""


def timed_out(signum, frame):
    raise GuardTimeout("guard ran past its budget")


signal.signal(signal.SIGALRM, timed_out)
signal.alarm(7)
payload = {}
rule = "permission:unknown"
try:
    payload = json.loads(os.environ.get("HOOK_PAYLOAD", ""))
    tool = str(payload.get("tool_name") or "unknown")
    rule = f"permission:{tool}"
    sys.path.insert(0, os.environ["WORKBENCH"])
    from agent_workbench import unattended

    output = unattended.unattended_deny(
        EVENT, rule, f"Claude Code asked permission for {tool}, and nobody can answer it in an unattended run.", payload
    )
except (Exception, GuardTimeout) as exc:
    print(f"permission-request: failed closed: {exc!r}", file=sys.stderr)
    output = {"hookSpecificOutput": {"hookEventName": EVENT, "decision": {"behavior": "deny", "message": (
        f"agent-workbench guard failed in an unattended run ({type(exc).__name__}), so the call is refused."
    )}}}
signal.alarm(0)
print(json.dumps(output))
sys.stdout.flush()
try:
    sys.path.insert(0, os.environ["GUARD_LIB"])
    import guard_log

    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    guard_log.log_event(
        EVENT, rule, "deny", payload if isinstance(payload, dict) else {}, tool=rule.split(":", 1)[1],
        command=command if isinstance(command, str) else json.dumps(tool_input, sort_keys=True),
    )
except Exception as exc:
    print(f"permission-request: cannot record {rule}: {exc!r}", file=sys.stderr)
EOF
}

export WORKBENCH GUARD_LIB="$WORKBENCH/harness/hooks/lib" HOOK_ERROR_LOG
out="$(decide 2>/dev/null)"
if [ -n "$out" ]; then
    printf '%s\n' "$out"
else
    unattended_fallback PermissionRequest
fi
exit 0
