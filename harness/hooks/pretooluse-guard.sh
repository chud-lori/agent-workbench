#!/usr/bin/env bash
# Claude Code PreToolUse hook for agent-workbench: generic command guard.
#
# Forces an explicit human approval for any Bash command matching one of the
# user's guard patterns — enforcement OUTSIDE the model, so a convincing but
# wrong chain of reasoning cannot talk itself past it. The mechanism is
# generic; the patterns are yours (org-specific, per-machine, untracked).
#
# Patterns file: one Python regex per line, `#` comments allowed. Location:
#   $AGENT_WORKBENCH_GUARD_PATTERNS, else <workbench>/.state/guard-patterns.txt
# Missing/empty file = pattern guard inactive.
# Start from harness/guard-patterns.example.txt.
#
# Separately, denies a `git commit` whose added lines fail harness/gates/check_diff.py.
# Agent-scoped, not a git hook: those checks are not conventions for every repo.
#
# Install (settings.json):
#   {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",
#     "command": "bash <WORKBENCH>/harness/hooks/pretooluse-guard.sh"}]}]}}
#
# Each deny and ask is recorded in .state/ledger.sqlite through lib/guard_log.py; errors go
# to .state/hook-errors.log.
#
# Unattended runs (AGENT_WORKBENCH_UNATTENDED=1) also get the built-in destructive set; an ask
# becomes a deny that files an ask for a human, and a guard that fails refuses the call.
# Crew and unattended sessions warn on a broad filesystem scan and deny the next one.
#
# A hook must never break the session: best-effort everywhere, always exit 0.

WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
PATTERNS_FILE="${AGENT_WORKBENCH_GUARD_PATTERNS:-$WORKBENCH/.state/guard-patterns.txt}"

if ! . "$WORKBENCH/harness/hooks/lib/hook-input.sh"; then
    [ "${AGENT_WORKBENCH_UNATTENDED:-}" = 1 ] && printf '%s\n' \
        '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"agent-workbench guard could not load in an unattended run, so the call is refused."}}'
    exit 0
fi
read_hook_input
if [ -z "${AGENT_WORKBENCH_UNATTENDED:-}${AGENT_WORKBENCH_CREW:-}" ]; then
    case "$HOOK_PAYLOAD" in *commit*|*ask*answer*|*answer_ask*|*bench_secret*) ;; *) [ -s "$PATTERNS_FILE" ] || exit 0 ;; esac
fi

# A heredoc inside $(...) trips old bash parsers, so the program lives in a function.
decide() {
python3 - <<'EOF'
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time

START = time.monotonic()
UNATTENDED = os.environ.get("AGENT_WORKBENCH_UNATTENDED") == "1"
# An agent answering an ask. A speed bump only: text is easy to disguise, and the store is the user's to write.
ASK_ANSWER = re.compile(r"((run_cli\.py|agent[_-]workbench|\baw\b|\$\{?AW\b)[^;&|\n]*?\bask\s+answer\b)|\basks\.answer\b|\banswer_ask\b|\bbench_secret\b")
SERVER = UNATTENDED or bool(os.environ.get("AGENT_WORKBENCH_CREW"))
EVENT = "PreToolUse"
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
# Telemetry stops by then, so the hook ends inside Claude Code's 10 s.
RECORD_BY_S = 8.5


class GuardTimeout(BaseException):
    """Not an OSError, unlike TimeoutError, so no handler for a missing file can swallow it."""


def timed_out(signum, frame):
    raise GuardTimeout("guard ran past its budget")


if UNATTENDED:
    # Claude Code lets a call through when a hook times out, so stop well inside its 10 s.
    signal.signal(signal.SIGALRM, timed_out)
    signal.alarm(7)

try:
    os.makedirs(os.path.dirname(os.environ["HOOK_ERROR_LOG"]), exist_ok=True)
    sys.stderr = open(os.environ["HOOK_ERROR_LOG"], "a", encoding="utf-8")
except OSError:
    pass  # nowhere left to report to, and the decision below must still print

payload = {}
command = ""


def record(rule, decision):
    """Log the decision already printed; telemetry must never change it."""
    sys.stdout.flush()
    try:
        sys.path.insert(0, os.environ["GUARD_LIB"])
        import guard_log

        guard_log.log_event(
            "PreToolUse", rule, decision, payload, tool="Bash", command=command or None,
            patterns=os.environ["GUARD_PATTERNS_FILE"],
        )
    except Exception as exc:
        print(f"pretooluse-guard: cannot record {rule}: {exc!r}", file=sys.stderr)


def unattended():
    sys.path.insert(0, os.environ["WORKBENCH"])
    from agent_workbench import unattended as module

    return module


def deny(rule, reason):
    if UNATTENDED:
        return unattended().unattended_deny(EVENT, rule, reason, payload)
    return {"hookSpecificOutput": {"hookEventName": EVENT, "permissionDecision": "deny", "permissionDecisionReason": reason}}


def gate_findings(command, cwd):
    """(findings, errors) for each `git commit` in the command, against what it will commit."""
    findings, errors = [], []
    for segment in re.split(r"&&|\|\||;|\n", command):
        try:
            words = shlex.split(segment)
        except ValueError:
            continue
        if words[:1] == ["cd"] and len(words) > 1:
            cwd = os.path.join(cwd, os.path.expanduser(words[1]))
            continue
        if "git" not in words or "commit" not in words:
            continue
        rest = words[words.index("git") + 1:]
        repo = cwd
        while rest[:1] in (["-C"], ["-c"]) and len(rest) > 1:
            if rest[0] == "-C":
                repo = os.path.join(repo, rest[1])
            rest = rest[2:]
        if rest[:1] != ["commit"]:
            continue
        opts = rest[1:]
        commit_all = any(o == "--all" or re.fullmatch(r"-[a-zA-Z]*a[a-zA-Z]*", o) for o in opts)
        # With no commit yet there is no HEAD; the empty tree stands in for it.
        target = [head_or_empty(repo)] if commit_all else []
        try:
            out = subprocess.run(
                [sys.executable, os.environ["GATES"], "-C", repo, *target],
                # Unattended, inside the 7 s alarm, so a hung gate is refused below rather than by the alarm.
                capture_output=True, text=True, timeout=5 if UNATTENDED else 8,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            # Unattended, a gate that cannot answer refuses the commit instead of waving it through.
            if UNATTENDED:
                errors.append(f"{repo}: the commit gate did not run ({type(exc).__name__})")
            continue
        if out.returncode == 1:
            findings.extend(out.stdout.splitlines())
        elif out.returncode != 0 and UNATTENDED:
            errors.append(f"{repo}: the commit gate failed (exit {out.returncode}): {out.stderr.strip()[:200]}")
    return findings, errors


def head_or_empty(repo):
    if not UNATTENDED:
        return "HEAD"
    try:
        has_head = subprocess.run(["git", "-C", repo, "rev-parse", "--verify", "-q", "HEAD"],
                                  capture_output=True, timeout=2).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return "HEAD"
    return "HEAD" if has_head else EMPTY_TREE


def rule_of(finding):
    codes = re.findall(r": (CR-\d\d) ", finding)
    return "gate:" + (codes[0] if codes else "unknown")


def decide():
    """(hook output or None, rule, decision) for this call; None lets it through."""
    global payload, command
    try:
        payload = json.loads(os.environ.get("HOOK_PAYLOAD", ""))
    except ValueError:
        if UNATTENDED:
            raise
        return None, None, None
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return None, None, None
    command = (payload.get("tool_input") or {}).get("command") or ""
    if not command:
        return None, None, None
    cwd = payload.get("cwd") or os.getcwd()
    scope = os.environ.get("AGENT_WORKBENCH_RUN_ID") or payload.get("session_id") or ""

    if ASK_ANSWER.search(command):
        # Not through deny(): an unattended deny files an ask, and this one has nothing a human could approve.
        return {"hookSpecificOutput": {"hookEventName": EVENT, "permissionDecision": "deny", "permissionDecisionReason": (
            "agent-workbench guard: an agent does not answer asks. A human answers from the bench or their own "
            "terminal; a crew member the ask is addressed to uses ask_answer."
        )}}, "ask:self-answer", "deny"

    approved = os.environ.get("AGENT_WORKBENCH_APPROVED_SHA256")
    if UNATTENDED and approved and approved == hashlib.sha256(command.encode()).hexdigest():
        # One approved command, once; the allow rule outlives that use, so a repeat is denied here.
        if unattended().consume_approval(scope, approved):
            return None, "approved", "allow"
        return deny("approved:reused", "agent-workbench guard: that approval was for one run of this command."), \
            "approved:reused", "deny"

    findings, errors = gate_findings(command, cwd)
    if findings:
        rule = min(rule_of(f) for f in findings)
        return deny(rule, (
            "agent-workbench gate: the commit adds Gate-tier violations:\n"
            + "\n".join(findings[:10])
            + "\nFix them, or mark a known false positive with `gate-allow: CR-NN` "
            "in a comment on that line."
        )), rule, "deny"
    if errors:
        return deny("gate:error", (
            "agent-workbench gate: the commit gate could not check this commit, so it is not run unattended:\n"
            + "\n".join(errors[:10])
        )), "gate:error", "deny"

    if UNATTENDED:
        rule = unattended().destructive_rule(command, cwd)
        if rule:
            return deny(rule, f"agent-workbench guard: {rule} is never run unattended."), rule, "deny"

    if SERVER and unattended().broad_scan(command):
        if unattended().bump(scope, "scan:broad") == 1:
            return {"hookSpecificOutput": {"hookEventName": EVENT, "additionalContext": (
                "agent-workbench guard: this scans the whole filesystem or home directory. Narrow it to the "
                "project; a second broad scan in this session is denied."
            )}}, "scan:broad", "warn"
        return deny("scan:broad", "agent-workbench guard: a repeated broad scan; search inside the project."), "scan:broad", "deny"

    matched = []
    try:
        with open(os.environ["GUARD_PATTERNS_FILE"], encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                try:
                    if re.search(line, command):
                        matched.append(line)
                except re.error:
                    continue
    except OSError:
        return None, None, None
    if not matched:
        return None, None, None
    # guard_log.pattern_rule, computed here so the ask never waits on that import.
    rule = "pattern:" + hashlib.sha256(matched[0].encode()).hexdigest()[:8]
    reason = (
        "agent-workbench guard: command matches protected pattern(s) "
        + ", ".join(f"`{p}`" for p in matched[:3])
        + " — confirm this is intended (guard config: .state/guard-patterns.txt)."
    )
    if UNATTENDED:
        return deny(rule, reason), rule, "deny"
    return {"hookSpecificOutput": {"hookEventName": EVENT, "permissionDecision": "ask", "permissionDecisionReason": reason}}, rule, "ask"


try:
    output, rule, decision = decide()
except (Exception, GuardTimeout) as exc:
    if not UNATTENDED:
        raise
    signal.alarm(0)
    print(f"pretooluse-guard: failed closed: {exc!r}", file=sys.stderr)
    rule, decision = "guard:error", "deny"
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
        record(rule, decision)
        signal.setitimer(signal.ITIMER_REAL, 0)
    except GuardTimeout:
        print(f"pretooluse-guard: out of time to record {rule}", file=sys.stderr)
EOF
}

# No shell redirect to the error log: one that fails skips the whole command, and the decision with it.
export GUARD_PATTERNS_FILE="$PATTERNS_FILE" GATES="$WORKBENCH/harness/gates/check_diff.py" \
    GUARD_LIB="$WORKBENCH/harness/hooks/lib" HOOK_ERROR_LOG WORKBENCH
out="$(decide 2>/dev/null)"
status=$?
if [ -n "$out" ]; then
    printf '%s\n' "$out"
elif [ "$status" -ne 0 ]; then
    unattended_fallback PreToolUse
fi

exit 0
