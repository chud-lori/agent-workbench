#!/usr/bin/env bash
# One-shot setup for agent-workbench: registers the MCP server, installs the
# standing instructions, wires the Claude Code hooks, links the Claude Code
# skills, and builds the code index.
# Idempotent — re-running upgrades in place and never duplicates anything.
# Requires python3 >= 3.10; no other dependencies.
#
# Usage: ./setup.sh [--notify] [--cues] [--crew]
#   --notify  also install a job that shows a desktop notification when a
#             reminder falls due (launchd on macOS, systemd or cron on Linux).
#             Off by default; ./uninstall.sh removes it.
#   --cues    also install the local cue dispatcher: an OS timer that runs one
#             `cue tick` pass every 2 minutes. It takes over the reminder
#             notifier. Off by default; ./uninstall.sh removes it.
#   --crew    also install the hooks that record each session's state, wrap
#             the status line to record rate-limit usage, and install the
#             server cue dispatcher: `cue run` kept alive by launchd or systemd,
#             plus a 5-minute dead-man check. Off by default; ./uninstall.sh
#             removes them and restores the status line.
set -euo pipefail
cd "$(dirname "$0")"
WORKBENCH="$(pwd)"

NOTIFY=n
CUES=n
CREW=n
for arg in "$@"; do
  case "$arg" in
    --notify) NOTIFY=y ;;
    --cues) CUES=y ;;
    --crew) CREW=y ;;
    *) echo "unknown option: $arg (usage: ./setup.sh [--notify] [--cues] [--crew])" >&2; exit 2 ;;
  esac
done
if [ "$CUES" = "y" ] && [ "$CREW" = "y" ]; then
  echo "--cues installs the local dispatcher and --crew the server one; pick one" >&2; exit 2
fi

MARK_START="<!-- agent-workbench:start -->"
MARK_END="<!-- agent-workbench:end -->"

info() { printf '\033[36m[workbench]\033[0m %s\n' "$1"; }
step() { printf '\n\033[1m== %s ==\033[0m\n' "$1"; }

# ask "<prompt>" "<default y|n>" -> returns 0 for yes. Non-interactive runs
# take the default.
ask() {
  local prompt="$1" default="$2" reply
  if [ ! -t 0 ]; then
    [ "$default" = "y" ]
    return
  fi
  if [ "$default" = "y" ]; then prompt="$prompt [Y/n]: "; else prompt="$prompt [y/N]: "; fi
  read -r -p "$prompt" reply
  reply="${reply:-$default}"
  [ "$reply" = "y" ] || [ "$reply" = "Y" ]
}

# True when a plugin or skill of this name is already installed for Claude Code.
already_installed() {
  grep -q "\"$1@" "$HOME/.claude/plugins/installed_plugins.json" 2>/dev/null \
    || [ -e "$HOME/.claude/skills/$1/SKILL.md" ] || [ -e "$HOME/.agents/skills/$1/SKILL.md" ]
}

# Insert (or refresh) the standing-instructions block in an instruction file,
# fenced by markers so uninstall.sh can strip it and re-runs stay current.
install_instructions() {
  local target="$1"
  mkdir -p "$(dirname "$target")"
  python3 - "$target" "$WORKBENCH/harness/standing-instructions.md" "$MARK_START" "$MARK_END" <<'PY'
import sys
from pathlib import Path

target, source, start, end = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], sys.argv[4]
block = f"{start}\n{source.read_text().rstrip()}\n{end}\n"
text = target.read_text() if target.exists() else ""

if start in text and end in text:
    head, rest = text.split(start, 1)
    _, tail = rest.split(end, 1)
    new = head + block + tail.lstrip("\n")
    action = "refreshed"
elif "# Agent Workbench" in text:
    # A hand-pasted, unmarked copy exists; do not stack a duplicate.
    print(f"unmarked Agent Workbench section already in {target} - left as is")
    sys.exit(0)
else:
    new = (text.rstrip() + "\n\n" if text.strip() else "") + block
    action = "installed"

if new != text:
    target.write_text(new)
    print(f"{action} standing instructions in {target}")
else:
    print(f"standing instructions already current in {target}")
PY
}

# --- Pick harnesses (auto-detected defaults) ---------------------------------
step "Harnesses"
DEF_CLAUDE=n; DEF_CODEX=n; DEF_GEMINI=n
if command -v claude >/dev/null 2>&1 || [ -d "$HOME/.claude" ]; then DEF_CLAUDE=y; fi
if [ -d "$HOME/.codex" ]; then DEF_CODEX=y; fi
if [ -d "$HOME/.gemini" ]; then DEF_GEMINI=y; fi

DO_CLAUDE=n; DO_CODEX=n; DO_GEMINI=n
if ask "Set up Claude Code?" "$DEF_CLAUDE"; then DO_CLAUDE=y; fi
if ask "Set up Codex?" "$DEF_CODEX"; then DO_CODEX=y; fi
if ask "Set up Gemini CLI?" "$DEF_GEMINI"; then DO_GEMINI=y; fi
if [ "$DO_CLAUDE$DO_CODEX$DO_GEMINI" = "nnn" ]; then info "nothing selected - exiting."; exit 0; fi

# --- Claude Code --------------------------------------------------------------
if [ "$DO_CLAUDE" = "y" ]; then
  step "Claude Code"
  if command -v claude >/dev/null 2>&1; then
    if claude mcp get agent-workbench >/dev/null 2>&1; then
      info "MCP 'agent-workbench' already registered."
    else
      claude mcp add --scope user agent-workbench python3 "$WORKBENCH/run_mcp.py"
      info "registered MCP 'agent-workbench' (user scope)."
    fi
  else
    info "claude CLI not found - register the MCP later with:"
    info "  claude mcp add --scope user agent-workbench python3 '$WORKBENCH/run_mcp.py'"
  fi
  install_instructions "$HOME/.claude/CLAUDE.md"
  if [ "$CREW" = "y" ]; then
    python3 "$WORKBENCH/harness/install_hooks.py" --crew
  else
    python3 "$WORKBENCH/harness/install_hooks.py"
  fi

  # Skills: symlink each harness/skills/<name> into ~/.claude/skills so repo
  # updates flow through without re-running setup.
  mkdir -p "$HOME/.claude/skills"
  for skill_dir in "$WORKBENCH"/harness/skills/*/; do
    [ -d "$skill_dir" ] || continue
    skill_name="$(basename "$skill_dir")"
    skill_link="$HOME/.claude/skills/$skill_name"
    if [ -L "$skill_link" ] && [ "$(readlink "$skill_link")" = "${skill_dir%/}" ]; then
      info "skill '$skill_name' already linked."
    elif [ -e "$skill_link" ] || [ -L "$skill_link" ]; then
      info "skill '$skill_name': $skill_link already exists and is not our symlink - left as is."
    else
      ln -s "${skill_dir%/}" "$skill_link"
      info "linked skill '$skill_name' into ~/.claude/skills."
    fi
  done

  # Agents: symlink each harness/agents/<name>.md into ~/.claude/agents. These
  # are brain-primed subagent types - a subagent gets no SessionStart/prompt
  # hook, so recall has to live in its own system prompt or it never happens.
  mkdir -p "$HOME/.claude/agents"
  for agent_file in "$WORKBENCH"/harness/agents/*.md; do
    [ -f "$agent_file" ] || continue
    # A schema file with no frontmatter (cue-run.md) is not an agent type.
    [ "$(head -n 1 "$agent_file")" = "---" ] || continue
    agent_name="$(basename "$agent_file")"
    agent_link="$HOME/.claude/agents/$agent_name"
    if [ -L "$agent_link" ] && [ "$(readlink "$agent_link")" = "$agent_file" ]; then
      info "agent '$agent_name' already linked."
    elif [ -e "$agent_link" ] || [ -L "$agent_link" ]; then
      info "agent '$agent_name': $agent_link already exists and is not our symlink - left as is."
    else
      ln -s "$agent_file" "$agent_link"
      info "linked agent '$agent_name' into ~/.claude/agents."
    fi
  done

  # Slash commands: symlink each harness/commands/<name>.md into
  # ~/.claude/commands. A command is a prompt the user invokes by name, so it
  # belongs with the skills and agents rather than in a per-machine config.
  mkdir -p "$HOME/.claude/commands"
  for cmd_file in "$WORKBENCH"/harness/commands/*.md; do
    [ -f "$cmd_file" ] || continue
    cmd_name="$(basename "$cmd_file")"
    cmd_link="$HOME/.claude/commands/$cmd_name"
    if [ -L "$cmd_link" ] && [ "$(readlink "$cmd_link")" = "$cmd_file" ]; then
      info "command '$cmd_name' already linked."
    elif [ -e "$cmd_link" ] || [ -L "$cmd_link" ]; then
      info "command '$cmd_name': $cmd_link already exists and is not our symlink - left as is."
    else
      ln -s "$cmd_file" "$cmd_link"
      info "linked command '$cmd_name' into ~/.claude/commands."
    fi
  done

  # Transcript retention: Claude Code prunes ~/.claude/projects after
  # cleanupPeriodDays (default 30), so session history silently evaporates.
  python3 - "$HOME/.claude/settings.json" <<'PYEOF'
import json, sys
from pathlib import Path

path = Path(sys.argv[1])
try:
    cfg = json.loads(path.read_text())
except (OSError, ValueError):
    cfg = {}
current = cfg.get("cleanupPeriodDays")
if current is None:
    cfg["cleanupPeriodDays"] = 3650
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2) + "\n")
    print("set cleanupPeriodDays=3650 (was unset; default 30 deletes transcripts)")
else:
    print(f"cleanupPeriodDays already set to {current} - left as is.")
PYEOF
fi

# --- Codex ---------------------------------------------------------------------
if [ "$DO_CODEX" = "y" ]; then
  step "Codex"
  CODEX_CFG="$HOME/.codex/config.toml"
  mkdir -p "$HOME/.codex"
  if [ -f "$CODEX_CFG" ] && grep -q '^\[mcp_servers\.agent_workbench\]' "$CODEX_CFG"; then
    info "MCP 'agent_workbench' already in $CODEX_CFG."
  else
    {
      echo ""
      echo "[mcp_servers.agent_workbench]"
      echo "command = \"python3\""
      echo "args = [\"$WORKBENCH/run_mcp.py\"]"
      echo "startup_timeout_sec = 20"
      echo "tool_timeout_sec = 90"
      echo "enabled = true"
    } >> "$CODEX_CFG"
    info "registered MCP 'agent_workbench' in $CODEX_CFG."
  fi
  install_instructions "$HOME/.codex/AGENTS.md"
fi

# --- Gemini CLI ------------------------------------------------------------------
if [ "$DO_GEMINI" = "y" ]; then
  step "Gemini CLI"
  python3 - "$HOME/.gemini/settings.json" "$WORKBENCH/run_mcp.py" <<'PY'
import json, sys
from pathlib import Path

path, server = Path(sys.argv[1]), sys.argv[2]
path.parent.mkdir(parents=True, exist_ok=True)
try:
    cfg = json.loads(path.read_text())
except (OSError, ValueError):
    cfg = {}
servers = cfg.setdefault("mcpServers", {})
entry = {"command": "python3", "args": [server]}
if servers.get("agent-workbench") == entry:
    print(f"MCP 'agent-workbench' already in {path}.")
else:
    servers["agent-workbench"] = entry
    path.write_text(json.dumps(cfg, indent=2) + "\n")
    print(f"registered MCP 'agent-workbench' in {path}.")
PY
  install_instructions "$HOME/.gemini/GEMINI.md"
fi

# --- Guard patterns (optional, per-machine, untracked) --------------------------
if [ "$DO_CLAUDE" = "y" ] && [ ! -f "$WORKBENCH/.state/guard-patterns.txt" ]; then
  if ask "Seed .state/guard-patterns.txt from the example (PreToolUse guard stays inert until you add patterns)?" "n"; then
    mkdir -p "$WORKBENCH/.state"
    cp "$WORKBENCH/harness/guard-patterns.example.txt" "$WORKBENCH/.state/guard-patterns.txt"
    info "created .state/guard-patterns.txt - add your regexes to activate the guard."
  fi
fi

# --- CLI launcher (stable path for subagents and other harnesses) --------------
# Agent types run with a restricted toolset and cannot reach the MCP tools, so
# they recall through Bash instead. A fixed path outside the clone means an agent
# prompt never has to know where the repo lives.
RULES_SRC="$WORKBENCH/harness/skills/pr-review/rules.md"
RULES_DST="${XDG_CONFIG_HOME:-$HOME/.config}/agent-workbench/review-rules.md"
mkdir -p "$(dirname "$RULES_DST")"
if cmp -s "$RULES_SRC" "$RULES_DST"; then
  info "review-rules.md already current at $RULES_DST."
else
  cp "$RULES_SRC" "$RULES_DST"
  info "installed review-rules.md at $RULES_DST (readable without loading the skill)."
fi

FANOUT_SRC="$WORKBENCH/harness/skills/fan-out-and-verify.md"
FANOUT_DST="${XDG_CONFIG_HOME:-$HOME/.config}/agent-workbench/fan-out-and-verify.md"
if cmp -s "$FANOUT_SRC" "$FANOUT_DST"; then
  info "fan-out-and-verify.md already current at $FANOUT_DST."
else
  cp "$FANOUT_SRC" "$FANOUT_DST"
  info "installed fan-out-and-verify.md at $FANOUT_DST (the evidence skills point here)."
fi

DISCIPLINE_SRC="$WORKBENCH/harness/coding-discipline.md"
DISCIPLINE_DST="${XDG_CONFIG_HOME:-$HOME/.config}/agent-workbench/coding-discipline.md"
mkdir -p "$(dirname "$DISCIPLINE_DST")"
if cmp -s "$DISCIPLINE_SRC" "$DISCIPLINE_DST"; then
  info "coding-discipline.md already current at $DISCIPLINE_DST."
else
  cp "$DISCIPLINE_SRC" "$DISCIPLINE_DST"
  info "installed coding-discipline.md at $DISCIPLINE_DST (the standing instructions point here)."
fi

AW_BIN="${XDG_CONFIG_HOME:-$HOME/.config}/agent-workbench/bin/aw"
mkdir -p "$(dirname "$AW_BIN")"
cat > "$AW_BIN.tmp" <<AWEOF
#!/bin/sh
exec python3 "$WORKBENCH/run_cli.py" "\$@"
AWEOF
chmod +x "$AW_BIN.tmp"
if cmp -s "$AW_BIN.tmp" "$AW_BIN"; then
  rm "$AW_BIN.tmp"; info "CLI launcher already current at $AW_BIN."
else
  mv "$AW_BIN.tmp" "$AW_BIN"; info "installed CLI launcher at $AW_BIN."
fi

# --- Commit attribution guard (git hooks) ---------------------------------------
# Keeps AI attribution out of commit messages and refuses commits made under an
# assistant/bot identity. Harness-independent: plain git hooks, so it applies to
# every agent (and every human) that commits in the repo, not just one vendor.
step "Commit attribution guard"
# Hooks are COPIED to a stable location outside any working tree, never
# symlinked into it. A hook that lives in the repo it guards stops existing the
# moment you check out a branch that predates it - and a dangling hook fails
# silently, which is the worst way for a guardrail to fail.
HOOKS_SRC="$WORKBENCH/harness/git-hooks"
HOOKS_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/agent-workbench/git-hooks"
info "hooks: commit-msg strips AI trailers, pre-commit blocks bot identities"
mkdir -p "$HOOKS_DIR"
for hook in commit-msg pre-commit; do
  if [ -f "$HOOKS_SRC/$hook" ]; then
    if cmp -s "$HOOKS_SRC/$hook" "$HOOKS_DIR/$hook"; then
      info "$hook already current in $HOOKS_DIR."
    else
      cp "$HOOKS_SRC/$hook" "$HOOKS_DIR/$hook"
      chmod +x "$HOOKS_DIR/$hook"
      info "installed $hook into $HOOKS_DIR."
    fi
  fi
done
info "re-run setup.sh after editing a hook - these are copies, not symlinks."
# Machine-wide is the stronger option: core.hooksPath makes the guard apply to
# EVERY repo. Our hooks chain to a repo-local hook of the same name afterwards,
# so projects with their own hooks keep working.
CURRENT_HOOKS_PATH="$(git config --global core.hooksPath || true)"
if [ -z "$CURRENT_HOOKS_PATH" ]; then
  if ask "Apply the guard to EVERY repo on this machine (git core.hooksPath)?" "y"; then
    git config --global core.hooksPath "$HOOKS_DIR"
    info "set global core.hooksPath=$HOOKS_DIR (repo-local hooks still run, chained)."
  else
    info "not enabled. Per-repo alternative: cp '$HOOKS_DIR'/* <repo>/.git/hooks/"
  fi
elif [ "$CURRENT_HOOKS_PATH" = "$HOOKS_DIR" ]; then
  info "global core.hooksPath already points at $HOOKS_DIR."
elif [ "$CURRENT_HOOKS_PATH" = "$HOOKS_SRC" ]; then
  git config --global core.hooksPath "$HOOKS_DIR"
  info "moved core.hooksPath off the working tree to $HOOKS_DIR (branch-independent)."
else
  info "global core.hooksPath is set to $CURRENT_HOOKS_PATH - left as is."
fi

# --- Companion plugins (optional, third-party, installed from upstream) ---------
# Not vendored: these are maintained elsewhere and install with their own
# installers. setup.sh just offers them so a new machine is one command.
if [ "$DO_CLAUDE" = "y" ]; then
  step "Companion plugins (optional)"
  if command -v node >/dev/null 2>&1 && [ "$(node -p 'process.versions.node.split(".")[0]')" -ge 18 ]; then
    if already_installed caveman; then
      info "caveman: already installed - skipped."
    elif ask "Install caveman (concise agent output, github.com/JuliusBrussee/caveman)?" "n"; then
      # Run from $HOME: with a repo as CWD the installer also writes per-repo
      # .agents/ rule files into it. Its Gemini step prompts for trust, so a
      # closed stdin hangs it — keep this step interactive-only (ask already
      # defaults to no when non-interactive).
      (cd "$HOME" && curl -fsSL https://raw.githubusercontent.com/JuliusBrussee/caveman/main/install.sh | bash) \
        && info "caveman installed." || info "caveman install failed - re-run its installer manually."
    fi
    if already_installed security-audit; then
      info "security-audit: already installed - skipped."
    elif ask "Install the security-audit skill (multi-phase codebase audit, github.com/cloudflare/security-audit-skill)?" "n"; then
      # Installs to ~/.agents/skills (the skills CLI's own universal dir) and
      # symlinks into ~/.claude/skills. One target may report that it does not
      # support global installs; the rest still succeed.
      (cd "$HOME" && npx -y skills add https://github.com/cloudflare/security-audit-skill \
         --skill security-audit --global --yes) \
        && info "security-audit installed (run /security-audit)." \
        || info "security-audit install failed - re-run its installer manually."
    fi
  else
    info "node >=18 not found - skipping companion plugin offers (caveman and security-audit need it)."
  fi
  if already_installed ponytail; then
    info "ponytail: already installed - skipped."
  else
    info "ponytail (minimalist code generation) installs from inside Claude Code - two separate prompts:"
    info "  /plugin marketplace add DietrichGebert/ponytail"
    info "  /plugin install ponytail@ponytail"
  fi
fi

# --- Prerequisites report -------------------------------------------------------
# Everything above installs cleanly without these, and every skill degrades when
# one is absent - but it degrades at 9am inside a task, not here. Report once,
# plainly, and never fail: a missing optional tool is not a broken setup.
step "Prerequisites"
report_tool() {
  # report_tool <binary> <required|optional> <what stops working without it>
  if command -v "$1" >/dev/null 2>&1; then
    info "$1: present"
  elif [ "$2" = "required" ]; then
    info "$1: MISSING - $3"
  else
    info "$1: not found (optional) - $3"
  fi
}
report_tool git required "recent_activity, repo_state, and the commit guard all shell out to git"
report_tool gh optional "the PR half of /standup, /brain-harvest, /postmortem, /why and /pr-review"
report_tool node optional "the companion plugins and skills offered above"
if command -v gh >/dev/null 2>&1 && ! gh auth status >/dev/null 2>&1; then
  info "gh: installed but not authenticated - run 'gh auth login' or its PR lookups return nothing"
fi
if [ "$DO_CLAUDE" = "y" ] && command -v claude >/dev/null 2>&1; then
  for connector in slack atlassian google_workspace_local; do
    if claude mcp get "$connector" >/dev/null 2>&1; then
      info "$connector MCP: registered"
    else
      info "$connector MCP: absent (optional) - skills that read it will say so and continue"
    fi
  done
fi

# --- Code index ------------------------------------------------------------------
step "Code index"
index_roots() { (cd "$WORKBENCH" && python3 -c 'from agent_workbench.config import load_index_roots as r; print(":".join(str(p) for p in r()))'); }
info "index roots: $(index_roots)"
if [ -n "${AGENT_WORKBENCH_INDEX_ROOTS:-}" ]; then
  info "set by AGENT_WORKBENCH_INDEX_ROOTS - unset it to manage the saved list here."
elif [ -t 0 ]; then
  read -r -p "Add folders to index (colon-separated, Enter to keep the list): " extra_roots
  if [ -n "$extra_roots" ]; then
    (cd "$WORKBENCH" && python3 -c 'import sys; from agent_workbench.config import save_index_roots; save_index_roots(sys.argv[1].split(":"))' "$extra_roots")
    info "index roots: $(index_roots)"
  fi
fi
if [ -f "$WORKBENCH/.state/index.sqlite" ]; then
  # A refresh adds new roots and changed files and keeps the rest; a rebuild would drop and re-read everything.
  if ask "Refresh the code index (new folders and changed files only)?" "y"; then
    python3 "$WORKBENCH/run_cli.py" refresh-index
  fi
elif ask "Build the code index now?" "y"; then
  python3 "$WORKBENCH/run_cli.py" index
fi

# --- Reminder notifications (opt-in) -------------------------------------------
if [ "$NOTIFY" = "y" ]; then
  step "Reminder notifications"
  python3 "$WORKBENCH/harness/install_notify.py"
fi

# --- Cue dispatcher (opt-in; after the notifier, which it replaces) -------------
if [ "$CUES" = "y" ]; then
  step "Cue dispatcher (local)"
  python3 "$WORKBENCH/harness/install_notify.py" --cues local
fi
if [ "$CREW" = "y" ]; then
  step "Cue dispatcher (server)"
  python3 "$WORKBENCH/harness/install_notify.py" --cues server
fi

step "Done"
info "restart your agent so the MCP server and hooks load."
info "re-run ./setup.sh anytime; ./uninstall.sh removes everything but keeps .state/ (your brain)."
