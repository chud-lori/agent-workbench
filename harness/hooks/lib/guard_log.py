#!/usr/bin/env python3
"""Guard telemetry and hook fingerprints in .state/ledger.sqlite, for the hooks; stdlib only.

Imported by pretooluse-guard.sh, run by config-change.sh and session-start.sh:
    guard_log.py config-change   # ConfigChange payload on stdin: one config:change row
    guard_log.py session-start   # SessionStart payload on stdin: record fingerprints, prune old rows

Nothing here may decide or break a hook: a failed write bumps the telemetry gap counter,
goes to hook-errors.log, and the caller carries on.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

WORKBENCH = Path(__file__).resolve().parents[3]
STAMP = "%Y-%m-%dT%H:%M:%SZ"
EVENT_RETENTION_DAYS = 30
DAILY_RETENTION_DAYS = 365
DETAIL_CHARS = 120
MARK_START = "<!-- agent-workbench:start -->"
MARK_END = "<!-- agent-workbench:end -->"
GAPS_FILE = "guard-telemetry-gaps"
REDACTED = "[redacted]"

SCHEMA = (
    "create table if not exists guard_events("
    "id integer primary key, ts text not null, session_id text, agent_id text, run_id text, cue_id text, "
    "chain_id text, hook text not null, rule text not null, decision text not null, tool text, detail text, "
    "cmd_sha256 text, fp_live text)",
    "create index if not exists guard_events_rule_ts on guard_events(rule, ts)",
    "create index if not exists guard_events_session on guard_events(session_id)",
    "create index if not exists guard_events_run on guard_events(run_id)",
    "create table if not exists guard_daily("
    "day text not null, rule text not null, deny integer not null, ask integer not null, warn integer not null, "
    "primary key(day, rule))",
    "create table if not exists session_fingerprints("
    "session_id text primary key, fp_start text not null, fp_live text not null, recorded_at text not null)",
)

sys.path.insert(0, str(WORKBENCH / "harness" / "gates"))
from check_diff import SECRET_PATTERNS  # noqa: E402

REDACTIONS = [
    re.compile(r"(?i)\bbearer\s+(?P<secret>\S+)"),
    re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://(?P<secret>[^\s/@]+)@"),
    re.compile(
        r"(?i)[\w.-]*(?:secret|token|passw(?:or)?d|pwd|api[_-]?key|access[_-]?key|credential|auth)[\w.-]*"
        r"\s*[=:]\s*(?P<secret>'[^']*'|\"[^\"]*\"|[^\s'\";&|]+)"
    ),
    re.compile(r"(?i)--(?:password|passwd|token|secret|api-key)\s+(?P<secret>'[^']*'|\"[^\"]*\"|\S+)"),
]


def state_dir() -> Path:
    value = os.environ.get("AGENT_WORKBENCH_STATE_DIR")
    return Path(value).expanduser() if value else WORKBENCH / ".state"


def claude_home() -> Path:
    value = os.environ.get("AGENT_WORKBENCH_CLAUDE_HOME")
    return Path(value).expanduser() if value else Path.home() / ".claude"


def patterns_file() -> Path:
    value = os.environ.get("AGENT_WORKBENCH_GUARD_PATTERNS")
    return Path(value).expanduser() if value else WORKBENCH / ".state" / "guard-patterns.txt"


def redact(text: str) -> str:
    """Mask check_diff's secret shapes, then bearer tokens, URL userinfo and secret-named key=value pairs."""
    for _label, pattern in SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    for pattern in REDACTIONS:
        text = pattern.sub(_mask, text)
    return text


def _mask(match: re.Match[str]) -> str:
    start, end = (offset - match.start() for offset in match.span("secret"))
    return match.group(0)[:start] + REDACTED + match.group(0)[end:]


def detail(tool: str, command: str) -> str:
    # Masked before the cut, so a cut cannot leave half a secret the patterns no longer recognise.
    return f"{tool}: {redact(' '.join(command.split()))[:DETAIL_CHARS]}"


def pattern_rule(pattern: str) -> str:
    return "pattern:" + hashlib.sha256(pattern.encode()).hexdigest()[:8]


def _digest(parts: list[tuple[str, bytes]]) -> str:
    h = hashlib.sha256()
    for name, data in parts:
        h.update(name.encode() + b"\0" + hashlib.sha256(data).digest())
    return h.hexdigest()[:16]


def _read(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError:
        return b""


def _our_hook_entries(settings: Path) -> bytes:
    try:
        hooks = json.loads(settings.read_text()).get("hooks") or {}
    except (OSError, ValueError, AttributeError):
        return b""
    ours = []
    for event, entries in sorted(hooks.items()) if isinstance(hooks, dict) else ():
        for entry in entries if isinstance(entries, list) else ():
            for hook in (entry.get("hooks") or []) if isinstance(entry, dict) else ():
                if isinstance(hook, dict) and "harness/hooks/" in str(hook.get("command", "")):
                    ours.append([event, entry.get("matcher"), hook])
    return json.dumps(ours, sort_keys=True).encode()


def fp_live(patterns: Path | None = None, home: Path | None = None) -> str:
    """Hash of what a hook runs on each call: our settings entries, the hook scripts, the gate and the patterns."""
    parts = [("settings", _our_hook_entries((home or claude_home()) / "settings.json"))]
    hooks_dir = WORKBENCH / "harness" / "hooks"
    for path in sorted(hooks_dir.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            parts.append((str(path.relative_to(hooks_dir)), _read(path)))
    parts.append(("check_diff", _read(WORKBENCH / "harness" / "gates" / "check_diff.py")))
    parts.append(("patterns", _read(patterns or patterns_file())))
    return _digest(parts)


def standing_block(home: Path | None = None) -> bytes:
    text = _read((home or claude_home()) / "CLAUDE.md").decode(errors="replace")
    if MARK_START not in text or MARK_END not in text:
        return b""
    return text.split(MARK_START, 1)[1].split(MARK_END, 1)[0].encode()


def workbench_head() -> bytes:
    try:
        out = subprocess.run(
            ["git", "-C", str(WORKBENCH), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=2
        )
    except (OSError, subprocess.TimeoutExpired):
        return b""
    return out.stdout.strip().encode() if out.returncode == 0 else b""


def fp_start(home: Path | None = None) -> str:
    """Hash of what a session loads once at start: the standing block, the SessionStart script and the workbench HEAD."""
    return _digest([
        ("standing", standing_block(home)),
        ("session-start", _read(WORKBENCH / "harness" / "hooks" / "session-start.sh")),
        ("head", workbench_head()),
    ])


def connect(state: Path) -> sqlite3.Connection:
    state.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(state / "ledger.sqlite", timeout=1)
    for statement in SCHEMA:
        conn.execute(statement)
    return conn


def log_event(
    hook: str,
    rule: str,
    decision: str,
    payload: dict,
    tool: str | None = None,
    command: str | None = None,
    detail_text: str | None = None,
    patterns: str | None = None,
    state: Path | None = None,
) -> bool:
    """Insert one guard_events row; on any failure count a telemetry gap instead. Never raises."""
    state = state or state_dir()
    try:
        row = (
            time.strftime(STAMP, time.gmtime()),
            payload.get("session_id") if isinstance(payload.get("session_id"), str) else None,
            payload.get("agent_id") if isinstance(payload.get("agent_id"), str) else None,
            hook, rule, decision, tool,
            detail_text if detail_text is not None else (detail(tool or "", command) if command else None),
            hashlib.sha256(command.encode()).hexdigest() if command else None,
            fp_live(Path(patterns) if patterns else None),
        )
        conn = connect(state)
        try:
            with conn:
                conn.execute(
                    "insert into guard_events(ts, session_id, agent_id, hook, rule, decision, tool, detail, "
                    "cmd_sha256, fp_live) values(?,?,?,?,?,?,?,?,?,?)",
                    row,
                )
        finally:
            conn.close()
        return True
    except Exception as exc:
        print(f"guard_log: {hook} {rule}: {exc!r}", file=sys.stderr)
        count_gap(state)
        return False


def count_gap(state: Path) -> None:
    path = state / GAPS_FILE
    try:
        current = int(path.read_text().strip() or 0) if path.exists() else 0
        state.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{current + 1}\n")
    except (OSError, ValueError) as exc:
        print(f"guard_log: cannot count a telemetry gap: {exc!r}", file=sys.stderr)


def record_session_start(session_id: str, state: Path | None = None, now: float | None = None) -> None:
    """Keep this session's start fingerprints, then roll events past retention into guard_daily."""
    now = time.time() if now is None else now
    stamp = time.strftime(STAMP, time.gmtime(now))
    cutoff = time.strftime(STAMP, time.gmtime(now - EVENT_RETENTION_DAYS * 86400))
    day_cutoff = time.strftime("%Y-%m-%d", time.gmtime(now - DAILY_RETENTION_DAYS * 86400))
    conn = connect(state or state_dir())
    try:
        with conn:
            conn.execute(
                "insert into session_fingerprints(session_id, fp_start, fp_live, recorded_at) values(?,?,?,?) "
                "on conflict(session_id) do update set fp_start=excluded.fp_start, fp_live=excluded.fp_live, "
                "recorded_at=excluded.recorded_at",
                (session_id, fp_start(), fp_live(), stamp),
            )
            conn.execute(
                "insert into guard_daily(day, rule, deny, ask, warn) "
                "select substr(ts, 1, 10), rule, sum(decision='deny'), sum(decision='ask'), sum(decision='warn') "
                "from guard_events where ts < ? and decision in ('deny', 'ask', 'warn') group by 1, 2 "
                "on conflict(day, rule) do update set deny=deny+excluded.deny, ask=ask+excluded.ask, "
                "warn=warn+excluded.warn",
                (cutoff,),
            )
            conn.execute("delete from guard_events where ts < ?", (cutoff,))
            conn.execute("delete from guard_daily where day < ?", (day_cutoff,))
            conn.execute("delete from session_fingerprints where recorded_at < ?", (cutoff,))
    finally:
        conn.close()


def main(argv: list[str]) -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
    except ValueError as exc:
        print(f"guard_log: unreadable payload: {exc}", file=sys.stderr)
        return 0
    if not isinstance(payload, dict):
        return 0
    command = argv[0] if argv else ""
    if command == "config-change":
        source = " ".join(str(payload.get(key)) for key in ("source", "file_path") if payload.get(key))
        log_event("ConfigChange", "config:change", "log", payload, detail_text=redact(source)[:DETAIL_CHARS] or None)
    elif command == "session-start" and isinstance(payload.get("session_id"), str):
        record_session_start(payload["session_id"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
