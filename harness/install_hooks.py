#!/usr/bin/env python3
"""Idempotently wire the agent-workbench hooks into a Claude Code settings.json.

Safe to re-run: existing entries are recognized (by their harness/hooks/<name>
script, even if the clone moved) and upgraded in place — command path, matcher,
timeout — instead of duplicated. --remove strips exactly our hooks and nothing
else. Stdlib only.

Usage:
    python3 install_hooks.py                 # install/upgrade into ~/.claude/settings.json
    python3 install_hooks.py --crew          # also the crew state hooks and the usage status line wrapper
    python3 install_hooks.py --remove        # remove our hooks, crew ones included, and unwrap the status line
    python3 install_hooks.py --settings PATH # target a different settings file
"""
from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

WORKBENCH = Path(__file__).resolve().parents[1]

# (event, matcher, script name, timeout, status message)
# SessionStart matches resume|clear|compact too so the brain re-primes after a
# context compaction or clear instead of fading mid-session.
HOOK_SPECS = [
    ("SessionStart", "startup|resume|clear|compact", "session-start.sh", 20, "Loading brain notes"),
    ("UserPromptSubmit", None, "prompt-recall.sh", 10, "Recalling brain notes"),
    ("Stop", None, "stop-memory-checkpoint.sh", 10, "Memory checkpoint"),
    ("PreToolUse", "Bash", "pretooluse-guard.sh", 10, "Guard check"),
    ("PreToolUse", "Edit|Write|MultiEdit|NotebookEdit|Read|Grep|Glob|Agent", "crew-guard.sh", 10, "Crew guard check"),
    ("PermissionRequest", None, "permission-request.sh", 10, "Filing an ask for a human"),
    ("PreToolUse", "Agent", "subagent-recall.sh", 10, "Stashing subagent prompt"),
    ("PostToolUse", "Edit|Write|MultiEdit|NotebookEdit", "claim-edit.sh", 10, "Claiming edited file"),
    ("PreToolUse", "Bash", "run-writes.sh", 10, "Snapshotting watched refs"),
    ("PostToolUse", "Edit|Write|MultiEdit|NotebookEdit|Bash", "run-writes.sh", 10, "Recording cue run writes"),
    ("SubagentStart", None, "subagent-recall.sh", 10, "Recalling brain notes for subagent"),
    ("PostModelSwitch", None, "model-switch.sh", 10, "Loading model guidance"),
    ("ConfigChange", None, "config-change.sh", 10, "Recording config change"),
]
# Claude Code before these versions shows an "Unknown hook event" warning on every session.
MIN_VERSIONS = {"PostModelSwitch": (2, 1, 251)}


def _claude_version(claude: str) -> tuple[int, ...] | None:
    """The installed Claude Code version, or None when it cannot be run or read."""
    try:
        out = subprocess.run([claude, "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    return tuple(int(part) for part in match.groups()) if match else None

# Opt-in (--crew): one script records the session's state on each event that changes it.
# SessionEnd gets 5 s because its default budget is 1.5 s.
CREW_HOOK_SPECS = [
    ("UserPromptSubmit", None, "session-state.sh", 5, "Recording session state"),
    ("PermissionRequest", None, "session-state.sh", 5, "Recording session state"),
    ("PreToolUse", "AskUserQuestion", "session-state.sh", 5, "Recording session state"),
    ("PostToolUse", "AskUserQuestion", "session-state.sh", 5, "Recording session state"),
    ("Notification", "idle_prompt|elicitation_dialog|elicitation_url_dialog", "session-state.sh", 5, "Recording session state"),
    ("Stop", None, "session-state.sh", 5, "Recording session state"),
    ("StopFailure", None, "session-state.sh", 5, "Recording session state"),
    ("SessionEnd", None, "session-state.sh", 5, "Recording session state"),
]
STATUSLINE_SCRIPT = "statusline-usage.sh"


def _load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _is_ours(hook: dict, script: str) -> bool:
    """A hook is ours if its command runs harness/hooks/<script> from any clone path."""
    command = hook.get("command", "")
    return f"harness/hooks/{script}" in command


def install(settings_path: Path, crew: bool = False, claude: str = "claude") -> list[str]:
    cfg = _load(settings_path)
    hooks = cfg.setdefault("hooks", {})
    changes: list[str] = []
    version = _claude_version(claude)

    for event, matcher, script, timeout, status in HOOK_SPECS + (CREW_HOOK_SPECS if crew else []):
        if version is not None and event in MIN_VERSIONS and version < MIN_VERSIONS[event]:
            needed = ".".join(map(str, MIN_VERSIONS[event]))
            print(f"{event}: skipped {script}, needs Claude Code {needed} or later", file=sys.stderr)
            continue
        command = f"bash {WORKBENCH}/harness/hooks/{script}"
        desired_entry_fields = {"matcher": matcher} if matcher else {}
        desired_hook = {
            "type": "command",
            "command": command,
            "timeout": timeout,
            "statusMessage": status,
        }
        entries = hooks.setdefault(event, [])
        found = False
        for entry in entries:
            for hook in entry.get("hooks", []):
                if not _is_ours(hook, script):
                    continue
                found = True
                if hook != desired_hook:
                    hook.clear()
                    hook.update(desired_hook)
                    changes.append(f"{event}: upgraded {script} hook")
                if matcher and entry.get("matcher") != matcher:
                    entry["matcher"] = matcher
                    changes.append(f"{event}: set matcher '{matcher}'")
        if not found:
            entries.append({**desired_entry_fields, "hooks": [desired_hook]})
            changes.append(f"{event}: installed {script}")
    if crew:
        changes.extend(_wrap_statusline(cfg))

    if changes:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(cfg, indent=2) + "\n")
    return changes


def remove(settings_path: Path) -> list[str]:
    cfg = _load(settings_path)
    changes = _unwrap_statusline(cfg)
    hooks = cfg.get("hooks")
    if not isinstance(hooks, dict):
        if changes:
            settings_path.write_text(json.dumps(cfg, indent=2) + "\n")
        return changes
    scripts = [spec[2] for spec in HOOK_SPECS + CREW_HOOK_SPECS]

    for event in list(hooks):
        entries = hooks[event]
        if not isinstance(entries, list):
            continue
        for entry in entries:
            kept = [
                h for h in entry.get("hooks", [])
                if not any(_is_ours(h, s) for s in scripts)
            ]
            if len(kept) != len(entry.get("hooks", [])):
                changes.append(f"{event}: removed workbench hook")
                entry["hooks"] = kept
        hooks[event] = [e for e in entries if e.get("hooks")]
        if not hooks[event]:
            del hooks[event]
    if not hooks:
        cfg.pop("hooks", None)

    if changes:
        settings_path.write_text(json.dumps(cfg, indent=2) + "\n")
    return changes


def _wrapped_statusline(cfg: dict) -> str | None:
    """The command our wrapper runs, "" when it wraps none; None when the status line is not ours."""
    command = (cfg.get("statusLine") or {}).get("command", "")
    if f"harness/hooks/{STATUSLINE_SCRIPT}" not in command:
        return None
    args = shlex.split(command)
    return args[2] if len(args) > 2 else ""


def _wrap_statusline(cfg: dict) -> list[str]:
    """Point the status line at our usage recorder, which then runs the user's own command."""
    wrapped = _wrapped_statusline(cfg)
    if wrapped is None:
        wrapped = (cfg.get("statusLine") or {}).get("command", "")
    command = f"bash {shlex.quote(str(WORKBENCH / 'harness' / 'hooks' / STATUSLINE_SCRIPT))}"
    if wrapped:
        command += f" {shlex.quote(wrapped)}"
    status_line = cfg.setdefault("statusLine", {"type": "command"})
    if status_line.get("command") == command:
        return []
    status_line["command"] = command
    return ["statusLine: wrapped with the usage recorder"]


def _unwrap_statusline(cfg: dict) -> list[str]:
    wrapped = _wrapped_statusline(cfg)
    if wrapped is None:
        return []
    if wrapped:
        cfg["statusLine"]["command"] = wrapped
    else:
        del cfg["statusLine"]
    return ["statusLine: restored"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", default=str(Path.home() / ".claude" / "settings.json"))
    parser.add_argument("--remove", action="store_true")
    parser.add_argument("--crew", action="store_true", help="Also install the crew state hooks and the usage status line wrapper")
    args = parser.parse_args()

    settings_path = Path(args.settings).expanduser()
    changes = remove(settings_path) if args.remove else install(settings_path, crew=args.crew)
    for change in changes:
        print(change)
    if not changes:
        print("hooks already up to date" if not args.remove else "no workbench hooks found")
    return 0


if __name__ == "__main__":
    sys.exit(main())
