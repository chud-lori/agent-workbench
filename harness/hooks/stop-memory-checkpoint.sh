#!/usr/bin/env bash
# Claude Code Stop hook for agent-workbench.
#
# Enforces the "second brain" contract: when the model finishes a turn, block
# the stop ONCE and instruct it to store any durable knowledge from the turn
# (decisions, gotchas, run/deploy results, new scripts or conventions) with
# brain_remember before ending. If nothing durable was learned, the model is
# told to end immediately, so the extra pass stays cheap.
#
# The hook input's stop_hook_active flag is true when the model is already
# continuing from a previous block by this hook — in that case print nothing
# (allow the stop) so it can never loop. A hook must never break the session:
# every step is best-effort and the script always exits 0.
#
# Install (settings.json):
#   {"hooks": {"Stop": [{"hooks": [{"type": "command",
#     "command": "bash <WORKBENCH>/harness/hooks/stop-memory-checkpoint.sh"}]}]}}

WORKBENCH="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)" || exit 0
. "$WORKBENCH/harness/hooks/lib/hook-input.sh" || exit 0
read_hook_input

# A crew member's held messages (server mode) ride on the block reason, even on a second stop.
HOOK_INBOX=""
if [ -n "${AGENT_WORKBENCH_MEMBER:-}" ] || [ -f "${AGENT_WORKBENCH_STATE_DIR:-$WORKBENCH/.state}/crew/members.json" ]; then
    HOOK_INBOX="$(printf '%s' "$HOOK_PAYLOAD" | python3 "$WORKBENCH/run_cli.py" crew deliver --via Stop 2>>"$HOOK_ERROR_LOG")" || HOOK_INBOX=""
fi
export HOOK_INBOX

# The heredoc is python's stdin (the program), so the hook payload travels
# via an environment variable rather than a pipe.
python3 - <<'EOF' 2>/dev/null || true
import json
import os
import sys

try:
    payload = json.loads(os.environ.get("HOOK_PAYLOAD", ""))
except Exception:
    payload = {}

inbox = os.environ.get("HOOK_INBOX", "").strip()
active = isinstance(payload, dict) and payload.get("stop_hook_active")
if active and not inbox:
    sys.exit(0)

reasons = [inbox] if inbox else []
if not active:
    reasons.append(
        "Routine memory checkpoint - NOT an error, the harness renders any "
        "blocking Stop hook this way. Store any durable knowledge from this "
        "turn (decisions, gotchas, run results, new scripts/conventions) with "
        "brain_remember on the agent-workbench MCP, with a source reference. "
        "If nothing durable was learned, end immediately without commentary."
    )
print(json.dumps({"decision": "block", "reason": "\n\n".join(reasons)}))
EOF

exit 0
