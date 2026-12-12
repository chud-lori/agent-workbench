#!/usr/bin/env bash
# Claude Code UserPromptSubmit hook for agent-workbench.
#
# Injects any reminder (a todo with a due time) that has fallen due, then
# approximates involuntary human recall: on every user prompt, FTS-match the
# prompt against brain notes and inject up to 5 one-line hits (ids + hooks)
# into the context, then inject the rules whose scope matches this repo. Bodies
# stay pull-based via brain_recall. The CLI side (recall-brief) drops hits below
# a relevance floor and notes already shown in this session, so most prompts
# inject nothing. A hook must never break the session: every step is
# best-effort, always exit 0.
#
# Install (settings.json):
#   {"hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command",
#     "command": "bash <WORKBENCH>/harness/hooks/prompt-recall.sh"}]}]}}

WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0

. "$WORKBENCH/harness/hooks/lib/hook-input.sh" || exit 0
read_hook_input

# Due reminders come first and ignore the prompt text: one indexed query, at most 10 lines.
python3 "$WORKBENCH/run_cli.py" reminders-brief 2>>"$HOOK_ERROR_LOG" || true

# A crew member's held messages (server mode); a session that is no member skips the python start.
if [ -n "${AGENT_WORKBENCH_MEMBER:-}" ] || [ -f "${AGENT_WORKBENCH_STATE_DIR:-$WORKBENCH/.state}/crew/members.json" ]; then
    printf '%s' "$HOOK_PAYLOAD" | python3 "$WORKBENCH/run_cli.py" crew deliver --via UserPromptSubmit 2>>"$HOOK_ERROR_LOG" || true
fi

# Answers to asks this session filed, each shown once; no crew store means no asks, so no Python start.
# asks.brief alone, not the CLI: it reads mode=ro and imports no more than it needs, on every turn.
if [ -n "$HOOK_SESSION_ID" ] && [ -f "${AGENT_WORKBENCH_STATE_DIR:-$WORKBENCH/.state}/crew.sqlite" ]; then
    python3 -c 'import sys; sys.path.insert(0, sys.argv[1]); from agent_workbench.asks import brief; text = brief(sys.argv[2]); print(text) if text else None' \
        "$WORKBENCH" "$HOOK_SESSION_ID" 2>>"$HOOK_ERROR_LOG" || true
fi

# Extract .prompt from the hook payload; empty on any parse failure.
prompt="$(python3 - <<'EOF' 2>/dev/null || true
import json
import os

try:
    payload = json.loads(os.environ.get("HOOK_PAYLOAD", ""))
except Exception:
    payload = {}
prompt = payload.get("prompt") if isinstance(payload, dict) else None
print(prompt[:400].replace("\n", " ") if isinstance(prompt, str) else "")
EOF
)"
[ -z "$prompt" ] && exit 0

# recall-brief prints nothing when no note clears the floor or every hit was
# already shown this session; whatever it prints lands in this turn's context.
python3 "$WORKBENCH/run_cli.py" recall-brief "$prompt" --session "$HOOK_SESSION_ID" 2>/dev/null || true

# Rules match on scope only and need no threshold: a one-word prompt is
# exactly where an unrepeated rule gets forgotten. Each is shown once per
# session; session-start.sh shows them again after a compact or clear.
python3 "$WORKBENCH/run_cli.py" rules-brief --session "$HOOK_SESSION_ID" 2>/dev/null || true

exit 0
