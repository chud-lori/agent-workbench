#!/usr/bin/env bash
# Claude Code SessionStart hook for agent-workbench.
#
# Records the session in .state/ledger.sqlite, prints its session id and a compact block of
# recent brain notes to stdout (injected into the session context) and kicks
# an incremental code-index refresh in the background. A hook must never
# break session start: every step is best-effort and the script always exits 0.
#
# Install: ./setup.sh (or python3 harness/install_hooks.py). Registered with
# matcher "startup|resume|clear|compact" so the brain re-primes after a context
# compaction or clear instead of fading mid-session.

# Resolve the workbench root from this script's own location (harness/hooks/ -> repo root).
WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
. "$WORKBENCH/harness/hooks/lib/hook-input.sh" || exit 0
read_hook_input

# --- Session ledger ---------------------------------------------------------
# Upserts by session_id, so resume and compact re-register the same session.
# $PPID is Claude Code (or a shell it started); the registry ends the session when it dies.
if [ -n "$HOOK_SESSION_ID" ]; then
    printf '%s' "$HOOK_PAYLOAD" | python3 "$WORKBENCH/run_cli.py" session-register "$HOOK_SESSION_ID" \
        --cwd "$PWD" --pid "$PPID" --stdin >/dev/null 2>>"$HOOK_ERROR_LOG" || true
    # brief_task needs it to tell this session's file claims from another's.
    echo "This session's id: $HOOK_SESSION_ID (pass it as session_id to brief_task)."
fi

# --- Model guidance -----------------------------------------------------------
# The prompting guidance for this session's model, on startup, compact and clear.
# Silent when AGENT_WORKBENCH_UNATTENDED=1: that run got it via --append-system-prompt.
python3 "$WORKBENCH/run_cli.py" guidance-brief <<<"$HOOK_PAYLOAD" 2>>"$HOOK_ERROR_LOG" || true

# --- Hook fingerprints --------------------------------------------------------
# What this session loaded at start, so guard-report can flag it once that changes.
if [ -n "$HOOK_SESSION_ID" ]; then
    printf '%s' "$HOOK_PAYLOAD" | python3 "$WORKBENCH/harness/hooks/lib/guard_log.py" session-start 2>/dev/null || true
fi

# --- Rules after compact or clear ---------------------------------------------
# The prompt hook shows each rule once per session, and a compacted or cleared
# context no longer holds them, so show them again and restart that record.
source_pattern='"source"[[:space:]]*:[[:space:]]*"(compact|clear)"'
if [ -n "$HOOK_SESSION_ID" ] && [[ $HOOK_PAYLOAD =~ $source_pattern ]]; then
    python3 "$WORKBENCH/run_cli.py" rules-brief --session "$HOOK_SESSION_ID" --fresh 2>/dev/null || true
fi

# --- Recent brain notes -----------------------------------------------------
# Fetch up to 5 recent notes as JSON; on any failure print nothing for this
# section. JSON is parsed with python3 (jq may not be installed).
notes_json="$(python3 "$WORKBENCH/run_cli.py" recall --limit 5 2>/dev/null)" || notes_json=""

if [ -n "$notes_json" ]; then
    # The heredoc is python's stdin (the program), so the JSON travels via an
    # environment variable rather than a pipe.
    NOTES_JSON="$notes_json" python3 - <<'EOF' 2>/dev/null || true
import json
import os
import sys

try:
    data = json.loads(os.environ.get("NOTES_JSON", ""))
except Exception:
    sys.exit(0)

notes = data.get("notes") if isinstance(data, dict) else None
if not isinstance(notes, list) or not notes:
    sys.exit(0)

lines = []
for note in notes[:5]:
    if not isinstance(note, dict):
        continue
    content = " ".join(str(note.get("content", "")).split())
    if len(content) > 140:
        content = content[:140].rstrip() + "..."
    kind = note.get("kind") or "note"
    note_id = note.get("id", "?")
    project = note.get("project") or "-"
    lines.append(f"- [{kind}#{note_id}] ({project}) {content}")

if lines:
    print("Recent agent-workbench brain notes (brain_recall for more):")
    print("\n".join(lines))
EOF
fi

# --- Overdue reminders, from every project ------------------------------------
python3 "$WORKBENCH/run_cli.py" reminders-brief 2>>"$HOOK_ERROR_LOG" || true

# --- Background self-update + index refresh ----------------------------------
# Fully detached and silent; never blocks or fails session start. The self-
# update only fast-forwards and only on a clean working tree, so a machine
# with local work in progress is never touched.
(nohup bash -c "
    if git -C '$WORKBENCH' diff --quiet 2>/dev/null && git -C '$WORKBENCH' diff --cached --quiet 2>/dev/null; then
        git -C '$WORKBENCH' pull --ff-only -q 2>/dev/null || true
    fi
    python3 '$WORKBENCH/run_cli.py' refresh-index
" >/dev/null 2>&1 &)

exit 0
