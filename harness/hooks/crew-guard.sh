#!/usr/bin/env bash
# PreToolUse(Edit|Write|MultiEdit|NotebookEdit|Read|Grep|Glob|Agent), for crew and unattended sessions only.
# - In a crew (AGENT_WORKBENCH_CREW), denies an edit to a file another live member claimed in the last
#   30 min. Outside a crew nothing blocks: claim-edit.sh records the claim and brief_task warns.
# - In an unattended run (AGENT_WORKBENCH_UNATTENDED=1), denies an edit inside the workbench clone or its
#   state dir, and counts Read, Grep and Glob calls per minute: a warning at unattended.READ_RATE_N, a deny
#   from twice that. A deny there files an ask.
# - In an unattended run, counts Agent spawns against the profile's per-run, per-hour and per-day caps
#   and denies past them.
# A failure refuses the call in an unattended run and lets it through elsewhere. Always exits 0.

[ -n "${AGENT_WORKBENCH_UNATTENDED:-}${AGENT_WORKBENCH_CREW:-}" ] || exit 0
WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
if ! . "$WORKBENCH/harness/hooks/lib/hook-input.sh"; then
    [ "${AGENT_WORKBENCH_UNATTENDED:-}" = 1 ] && printf '%s\n' \
        '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"agent-workbench guard could not load in an unattended run, so the call is refused."}}'
    exit 0
fi
read_hook_input

decide() {
python3 - <<'EOF'
import json
import os
import signal
import sys
import time

START = time.monotonic()
UNATTENDED = os.environ.get("AGENT_WORKBENCH_UNATTENDED") == "1"
CREW = os.environ.get("AGENT_WORKBENCH_CREW") or ""
EVENT = "PreToolUse"
EDITS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
READS = ("Read", "Grep", "Glob")
SPAWNS = ("Agent", "Task")
# Telemetry stops by then, so the hook ends inside Claude Code's 10 s.
RECORD_BY_S = 8.5
try:
    sys.stderr = open(os.environ["HOOK_ERROR_LOG"], "a", encoding="utf-8")
except OSError:
    pass  # nowhere left to report to, and the decision below must still print


class GuardTimeout(BaseException):
    """Not an OSError, unlike TimeoutError, so no handler for a missing file can swallow it."""


def timed_out(signum, frame):
    raise GuardTimeout("guard ran past its budget")


if UNATTENDED:
    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(7)
payload = {}
sys.path.insert(0, os.environ["WORKBENCH"])


def deny(module, rule, reason):
    if UNATTENDED:
        return module.unattended_deny(EVENT, rule, reason, payload)
    return {"hookSpecificOutput": {"hookEventName": EVENT, "permissionDecision": "deny", "permissionDecisionReason": reason}}


def decide():
    global payload
    payload = json.loads(os.environ.get("HOOK_PAYLOAD", ""))
    tool = payload.get("tool_name")
    session = payload.get("session_id") if isinstance(payload.get("session_id"), str) else ""
    from agent_workbench import unattended

    if tool in EDITS and UNATTENDED:
        tool_input = payload.get("tool_input") or {}
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if isinstance(path, str) and path:
            target = os.path.realpath(os.path.join(payload.get("cwd") or os.getcwd(), path))
            for root in unattended.guarded_roots():
                if unattended.within(target, root):
                    return deny(unattended, "guard:self-edit", (
                        "agent-workbench guard: an unattended run may not edit the workbench or its state."
                    )), "guard:self-edit", "deny", path
    if tool in EDITS and CREW and session:
        tool_input = payload.get("tool_input") or {}
        path = tool_input.get("file_path") or tool_input.get("notebook_path")
        if isinstance(path, str) and path:
            held = unattended.crew_conflict(session, CREW, os.path.join(payload.get("cwd") or os.getcwd(), path))
            if held:
                return deny(unattended, "crew:claim", (
                    f"agent-workbench crew guard: crew member {held['session_id'][:8]} claimed {path} at "
                    f"{held['claimed_at']}. Leave this file to them and work on something else."
                )), "crew:claim", "deny", path
    if tool in SPAWNS and UNATTENDED:
        from agent_workbench import subagent_caps

        refused = subagent_caps.spawn_check(
            os.environ.get("AGENT_WORKBENCH_RUN_ID") or session, os.environ.get("AGENT_WORKBENCH_PROFILE", "")
        )
        if refused:
            return deny(unattended, subagent_caps.RULE, (
                f"agent-workbench guard: {refused}. Do the rest of the work in this session."
            )), subagent_caps.RULE, "deny", tool
    if tool in READS and UNATTENDED:
        scope = os.environ.get("AGENT_WORKBENCH_RUN_ID") or session
        count = unattended.bump(scope, "read", unattended.READ_RATE_WINDOW_S)
        if count >= 2 * unattended.READ_RATE_N:
            return deny(unattended, "rate:read", (
                f"agent-workbench guard: {count} reads in a minute. Stop scanning and work from what you have."
            )), "rate:read", "deny", tool
        if count == unattended.READ_RATE_N:
            return {"hookSpecificOutput": {"hookEventName": EVENT, "additionalContext": (
                f"agent-workbench guard: {count} reads in a minute; at {2 * unattended.READ_RATE_N} they are denied."
            )}}, "rate:read", "warn", tool
    return None, None, None, None


try:
    output, rule, decision, detail = decide()
except (Exception, GuardTimeout) as exc:
    if not UNATTENDED:
        raise
    signal.alarm(0)
    print(f"crew-guard: failed closed: {exc!r}", file=sys.stderr)
    rule, decision, detail = "guard:error", "deny", None
    # No ask: filing one waits on the stores that may be why the guard failed.
    output = {"hookSpecificOutput": {"hookEventName": EVENT, "permissionDecision": "deny", "permissionDecisionReason": (
        f"agent-workbench guard failed in an unattended run ({type(exc).__name__}), so the call is refused."
    )}}
signal.alarm(0)
if output:
    print(json.dumps(output))
sys.stdout.flush()
# The decision is out; nothing after this may write to it.
os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
if rule:
    try:
        if UNATTENDED:
            signal.setitimer(signal.ITIMER_REAL, max(RECORD_BY_S - (time.monotonic() - START), 0.01))
        sys.path.insert(0, os.environ["GUARD_LIB"])
        import guard_log

        guard_log.log_event(EVENT, rule, decision, payload if isinstance(payload, dict) else {},
                            tool=payload.get("tool_name") if isinstance(payload, dict) else None,
                            detail_text=guard_log.redact(detail)[:guard_log.DETAIL_CHARS] if detail else None)
        signal.setitimer(signal.ITIMER_REAL, 0)
    except GuardTimeout:
        print(f"crew-guard: out of time to record {rule}", file=sys.stderr)
    except Exception as exc:
        print(f"crew-guard: cannot record {rule}: {exc!r}", file=sys.stderr)
EOF
}

export WORKBENCH GUARD_LIB="$WORKBENCH/harness/hooks/lib" HOOK_ERROR_LOG
out="$(decide 2>/dev/null)"
status=$?
if [ -n "$out" ]; then
    printf '%s\n' "$out"
elif [ "$status" -ne 0 ]; then
    unattended_fallback PreToolUse
fi
exit 0
