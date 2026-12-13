"""In-flight session state, kept apart from the brain: rows here live for hours, notes forever."""

from __future__ import annotations

import calendar
import json
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import CLONE_ROOT, WorkbenchConfig, default_config
from .graph import connect_readonly
from .repo_state import _git

SESSIONS_SCHEMA = (
    "create table if not exists sessions("
    "session_id text primary key, repo text, branch text, started_at text not null)"
)
CLAIMS_SCHEMA = (
    "create table if not exists claims("
    "session_id text not null, path text not null, claimed_at text not null, primary key(session_id, path))"
)
HEALTH_RUNS_SCHEMA = (
    "create table if not exists brain_health_runs("
    "run_at integer not null, \"check\" text not null, count integer not null, sample_ids_json text not null)"
)
# Added to sessions in place, so a ledger from before them keeps its rows.
SESSION_COLUMNS = {
    "crew": "text", "role": "text", "host_kind": "text", "pid": "integer",
    "model": "text", "effort": "text", "permission_mode": "text", "account": "text",
    "started_by": "text", "run_id": "text", "transcript_path": "text",
    "workbench_sha": "text", "fp_start": "text",
    "state": "text", "state_detail": "text", "state_at": "text", "last_pass_at": "text",
    "limit_until": "text", "ended_at": "text", "end_reason": "text",
    "mode": "text", "guard_stale": "text",
}
EVENTS_SCHEMA = (
    "create table if not exists session_events("
    "session_id text not null, at text not null, event text not null, detail text)"
)
USAGE_SCHEMA = (
    "create table if not exists usage_snapshots("
    "at text not null, session_id text not null, account text not null, window text not null, "
    "used_percentage real not null, resets_at text)"
)
# Each account's newest reading per window, written even when the snapshot is throttled.
USAGE_LATEST_SCHEMA = (
    "create table if not exists usage_latest("
    "account text not null, window text not null, at text not null, used_percentage real not null, resets_at text, "
    "primary key(account, window))"
)
# How a launcher tells the registry who started a session and where it sits.
LAUNCH_ENV = {
    "crew": "AGENT_WORKBENCH_CREW",
    "role": "AGENT_WORKBENCH_ROLE",
    "host_kind": "AGENT_WORKBENCH_HOST_KIND",
    "started_by": "AGENT_WORKBENCH_STARTED_BY",
    "run_id": "AGENT_WORKBENCH_RUN_ID",
}
CLAIM_TTL_SECONDS = 7 * 24 * 3600
HISTORY_SECONDS = 7 * 24 * 3600
START_TIMEOUT_S = 60
# A rate_limit failure carries no reset time; without a snapshot at 100% this is when to try again.
LIMIT_RETRY_SECONDS = 15 * 60
USAGE_SNAPSHOT_SECONDS = 60
SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def ledger_path(config: WorkbenchConfig) -> Path:
    return config.workbench_home / "ledger.sqlite"


def register_session(
    session_id: str,
    cwd: str,
    config: WorkbenchConfig | None = None,
    payload: dict[str, Any] | None = None,
    pid: int | None = None,
) -> dict[str, Any]:
    """Record a session's repo, branch, model and launch; a resumed or compacted session keeps its first started_at.

    payload is the SessionStart hook input. A compact happens mid-turn, so it leaves the state alone.
    """
    config = config or default_config()
    payload = payload or {}
    repo = _git(Path(cwd), "rev-parse", "--show-toplevel") or None
    branch = (_git(Path(cwd), "rev-parse", "--abbrev-ref", "HEAD") or None) if repo else None
    now = time.time()
    started_at = _stamp(now)
    fields = {
        "model": _text(payload.get("model")),
        "permission_mode": _text(payload.get("permission_mode")),
        "effort": _effort(payload),
        "transcript_path": _text(payload.get("transcript_path")),
        "pid": _session_pid(pid) if pid else None,
        "account": _account(),
        "workbench_sha": _git(CLONE_ROOT, "rev-parse", "HEAD") or None,
        **{column: os.environ.get(name) or None for column, name in LAUNCH_ENV.items()},
        "mode": "unattended" if os.environ.get("AGENT_WORKBENCH_UNATTENDED") == "1" else "interactive",
    }
    if not fields["host_kind"] and os.environ.get("TMUX"):
        fields["host_kind"] = "tmux"
    columns = ["session_id", "repo", "branch", "started_at", *fields]
    conn = _open_sessions(config)
    try:
        with conn:
            conn.execute(
                f"insert into sessions({', '.join(columns)}) values({','.join('?' * len(columns))}) "
                "on conflict(session_id) do update set repo=excluded.repo, branch=excluded.branch, "
                + ", ".join(f"{name}=coalesce(excluded.{name}, {name})" for name in fields),
                (session_id, repo, branch, started_at, *fields.values()),
            )
            source = _text(payload.get("source")) or "startup"
            changed = conn.execute(
                "update sessions set state='registered', state_detail=?, state_at=?, ended_at=null, end_reason=null, "
                "guard_stale=null where session_id=? and (? or state is null)",
                (source, started_at, session_id, source != "compact"),
            ).rowcount
            if changed:
                _log(conn, session_id, started_at, "SessionStart", f"registered: {source}")
            if fields["pid"]:
                # One process runs one session at a time; a /clear starts a new id without a SessionEnd.
                for (older,) in conn.execute(
                    "select session_id from sessions where pid=? and session_id != ? and coalesce(state, '') != 'ended'",
                    (fields["pid"], session_id),
                ).fetchall():
                    conn.execute(
                        "update sessions set state='ended', state_detail='superseded', state_at=?, ended_at=?, "
                        "end_reason='superseded' where session_id=?",
                        (started_at, started_at, older),
                    )
                    _log(conn, older, started_at, "SessionStart", f"ended: superseded by {session_id}")
            _reap(conn, now)
        conn.row_factory = sqlite3.Row
        row = conn.execute("select * from sessions where session_id=?", (session_id,)).fetchone()
    finally:
        conn.close()
    return dict(row)


def claim_path(session_id: str, path: str, config: WorkbenchConfig | None = None) -> None:
    """Mark a file as being worked on by this session; each edit refreshes the claim."""
    config = config or default_config()
    now = time.time()
    conn = _connect(config)
    try:
        with conn:
            conn.execute(CLAIMS_SCHEMA)
            conn.execute("delete from claims where claimed_at < ?", (_stamp(now - CLAIM_TTL_SECONDS),))
            conn.execute(
                "insert into claims(session_id, path, claimed_at) values(?,?,?) "
                "on conflict(session_id, path) do update set claimed_at=excluded.claimed_at",
                (session_id, os.path.realpath(path), _stamp(now)),
            )
    finally:
        conn.close()


def open_claims(paths: list[str], exclude_session: str | None = None, config: WorkbenchConfig | None = None) -> list[dict[str, Any]]:
    """Claims younger than the TTL on any of these paths, newest first, skipping exclude_session's own."""
    config = config or default_config()
    if not paths or not ledger_path(config).exists():
        return []
    wanted = sorted({os.path.realpath(path) for path in paths})
    conn = sqlite3.connect(ledger_path(config), timeout=5)
    try:
        conn.execute(CLAIMS_SCHEMA)
        rows = conn.execute(
            f"select session_id, path, claimed_at from claims where path in ({','.join('?' * len(wanted))}) "
            "and claimed_at >= ? and session_id != ? order by claimed_at desc",
            (*wanted, _stamp(time.time() - CLAIM_TTL_SECONDS), exclude_session or ""),
        ).fetchall()
    finally:
        conn.close()
    return [dict(zip(("session_id", "path", "claimed_at"), row)) for row in rows]


def purge_claims(config: WorkbenchConfig | None = None, now: float | None = None) -> int:
    """Drop claims older than the TTL, which otherwise go only when another edit is claimed; returns how many."""
    config = config or default_config()
    if not ledger_path(config).exists():
        return 0
    cutoff = _stamp((time.time() if now is None else now) - CLAIM_TTL_SECONDS)
    conn = sqlite3.connect(ledger_path(config), timeout=5)
    try:
        with conn:
            conn.execute(CLAIMS_SCHEMA)
            return conn.execute("delete from claims where claimed_at < ?", (cutoff,)).rowcount
    finally:
        conn.close()


def record_health_run(run_at: int, checks: list[dict[str, Any]], config: WorkbenchConfig | None = None) -> None:
    """Keep each check's count and sample so a later reader can draw the trend."""
    config = config or default_config()
    conn = _connect(config)
    try:
        with conn:
            conn.execute(HEALTH_RUNS_SCHEMA)
            conn.executemany(
                'insert into brain_health_runs(run_at, "check", count, sample_ids_json) values(?,?,?,?)',
                [(run_at, check["check"], check["count"], json.dumps(check["sample_ids"])) for check in checks],
            )
    finally:
        conn.close()


def _stamp(epoch: float) -> str:
    return time.strftime(STAMP, time.gmtime(epoch))


def session_event(payload: dict[str, Any], config: WorkbenchConfig | None = None) -> dict[str, Any] | None:
    """Apply one hook payload to its session's state; None when the event says nothing about state."""
    config = config or default_config()
    session_id = payload.get("session_id")
    transition = _transition(payload)
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id) or transition is None:
        return None
    state, detail = transition
    event = str(payload["hook_event_name"])
    now = time.time()
    at = _stamp(now)
    updates: dict[str, Any] = {"state": state, "state_detail": detail, "state_at": at}
    for column, value in (("permission_mode", _text(payload.get("permission_mode"))), ("effort", _effort(payload))):
        if value:
            updates[column] = value
    if event == "Stop":
        updates["last_pass_at"] = at
    if state == "ended":
        updates.update(ended_at=at, end_reason=detail)
    conn = _open_sessions(config)
    try:
        with conn:
            conn.execute(
                "insert into sessions(session_id, started_at, account) values(?,?,?) on conflict(session_id) do nothing",
                (session_id, at, _account()),
            )
            if state == "limit":
                updates["limit_until"] = _limit_reset(conn, session_id, now)
            # Only a new SessionStart brings an ended session back.
            changed = conn.execute(
                f"update sessions set {', '.join(f'{column}=?' for column in updates)} "
                "where session_id=? and coalesce(state, '') != 'ended'",
                (*updates.values(), session_id),
            ).rowcount
            if changed:
                _log(conn, session_id, at, event, f"{state}: {detail}" if detail else state)
            _reap(conn, now)
    finally:
        conn.close()
    return {"session_id": session_id, **updates} if changed else None


def record_usage(payload: dict[str, Any], config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """Keep a status line's rate_limits windows, at most one snapshot per session a minute.

    A snapshot is never throttled when a window reaches 100% or its resets_at moved, and usage_latest
    keeps every reading. A window at 100% or more with a resets_at sets the session's limit_until to that reset.
    """
    config = config or default_config()
    session_id = payload.get("session_id")
    limits = payload.get("rate_limits")
    if not isinstance(session_id, str) or not SESSION_ID.fullmatch(session_id) or not isinstance(limits, dict):
        return {"recorded": 0}
    now = time.time()
    at = _stamp(now)
    account = _account()
    windows = []
    for window, data in limits.items():
        used = data.get("used_percentage") if isinstance(data, dict) else None
        if isinstance(used, (int, float)) and not isinstance(used, bool):
            resets = data.get("resets_at")
            windows.append((window, float(used), _stamp(resets) if isinstance(resets, (int, float)) else None))
    if not windows:
        return {"recorded": 0}
    reached = max((resets for _, used, resets in windows if used >= 100 and resets and resets > at), default=None)
    conn = _open_sessions(config)
    try:
        with conn:
            known = dict(conn.execute("select window, resets_at from usage_latest where account=?", (account,)).fetchall())
            conn.executemany(
                "insert into usage_latest(account, window, at, used_percentage, resets_at) values(?,?,?,?,?) "
                "on conflict(account, window) do update set at=excluded.at, used_percentage=excluded.used_percentage, "
                "resets_at=excluded.resets_at",
                [(account, window, at, used, resets) for window, used, resets in windows],
            )
            recent = conn.execute(
                "select 1 from usage_snapshots where session_id=? and at > ? limit 1",
                (session_id, _stamp(now - USAGE_SNAPSHOT_SECONDS)),
            ).fetchall()
            moved = any(window not in known or known[window] != resets for window, _, resets in windows)
            if recent and not reached and not moved:
                return {"recorded": 0, "throttled": True}
            conn.executemany(
                "insert into usage_snapshots(at, session_id, account, window, used_percentage, resets_at) values(?,?,?,?,?,?)",
                [(at, session_id, account, *window) for window in windows],
            )
            if reached:
                conn.execute(
                    "insert into sessions(session_id, started_at, account) values(?,?,?) on conflict(session_id) do nothing",
                    (session_id, at, account),
                )
                conn.execute("update sessions set limit_until=? where session_id=?", (reached, session_id))
                _log(conn, session_id, at, "usage", f"limit until {reached}")
            _reap(conn, now)
    finally:
        conn.close()
    return {"recorded": len(windows), "limit_until": reached}


def mark_stuck(session_id: str, detail: str, config: WorkbenchConfig | None = None) -> bool:
    """For a launcher that saw a sign-in or trust prompt on a session's screen, which no hook reports."""
    config = config or default_config()
    at = _stamp(time.time())
    conn = _open_sessions(config)
    try:
        with conn:
            changed = conn.execute(
                "update sessions set state='stuck', state_detail=?, state_at=? where session_id=? and coalesce(state, '') != 'ended'",
                (detail, at, session_id),
            ).rowcount
            if changed:
                _log(conn, session_id, at, "launcher", f"stuck: {detail}")
    finally:
        conn.close()
    return bool(changed)


def set_guard_stale(session_ids: list[str], config: WorkbenchConfig | None = None) -> None:
    """Flag sessions that loaded guard hooks older than the installed ones; their next start clears it."""
    config = config or default_config()
    at = _stamp(time.time())
    conn = _open_sessions(config)
    try:
        with conn:
            for session_id in session_ids:
                if conn.execute(
                    "update sessions set guard_stale=? where session_id=? and guard_stale is null", (at, session_id)
                ).rowcount:
                    _log(conn, session_id, at, "guard", "guard_stale: hooks changed since start")
    finally:
        conn.close()


def session_states(
    config: WorkbenchConfig | None = None, start_timeout_s: int = START_TIMEOUT_S, include_ended: bool = False
) -> list[dict[str, Any]]:
    """Every session row, newest first, as the registry sees it now. Read-only.

    Beyond the stored columns each row has `alive` (kill(pid, 0); None without a pid) and `transcript_at`
    (the transcript's mtime, which moves mid-turn when no hook fires). `state` is already corrected for
    what the writers have not recorded yet: a dead pid reads as `ended` with end_reason `lost`, a row
    with no pid and no activity for a week (from before the registry columns) as `ended` / `stale`, and a
    session a launcher started (started_by set) that has shown no event and no transcript write within
    start_timeout_s reads as `stuck`. States: registered, working, at_prompt, idle, limit, failed,
    stuck, ended. Ended rows are left out unless include_ended.
    """
    config = config or default_config()
    if not ledger_path(config).exists():
        return []
    conn = connect_readonly(ledger_path(config))
    conn.row_factory = sqlite3.Row
    try:
        if not conn.execute("select 1 from sqlite_master where type='table' and name='sessions'").fetchall():
            return []
        rows = [dict(row) for row in conn.execute("select * from sessions order by started_at desc")]
    finally:
        conn.close()
    now = time.time()
    states = []
    for row in rows:
        row["alive"] = _alive(row["pid"]) if row.get("pid") else None
        row["transcript_at"] = _transcript_at(row)
        derived = _derived_state(row, now, start_timeout_s)
        if derived:
            row["state"], row["state_detail"] = derived
            if derived[0] == "ended":
                row["end_reason"] = derived[1]
        if row.get("state") != "ended" or include_ended:
            states.append(row)
    return states


def limit_until(config: WorkbenchConfig | None = None, account: str | None = None) -> str | None:
    """The latest limit_until still ahead, as a UTC stamp, for one account or any; None when nothing is held. Read-only.

    Set by a StopFailure rate_limit (the account's latest known reset, else LIMIT_RETRY_SECONDS ahead)
    or by a status line snapshot at 100% with a resets_at.
    """
    config = config or default_config()
    if not ledger_path(config).exists():
        return None
    conn = connect_readonly(ledger_path(config))
    try:
        if "limit_until" not in {row[1] for row in conn.execute("pragma table_info(sessions)")}:
            return None
        query = "select max(limit_until) from sessions where limit_until > ?"
        params: tuple = (_stamp(time.time()),)
        if account is not None:
            query += " and account = ?"
            params += (account,)
        return conn.execute(query, params).fetchall()[0][0]
    finally:
        conn.close()


def _connect(config: WorkbenchConfig) -> sqlite3.Connection:
    """ledger.sqlite, owner-only from the moment it exists."""
    from .unattended import private

    config.workbench_home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(ledger_path(config), timeout=5)
    private(ledger_path(config))
    return conn


def _open_sessions(config: WorkbenchConfig) -> sqlite3.Connection:
    conn = _connect(config)
    if conn.execute("pragma journal_mode").fetchall()[0][0] != "wal":
        # The switch needs every reader gone; a reader that stays must not cost the write, so try again next time.
        conn.execute("pragma busy_timeout=1000")
        try:
            conn.execute("pragma journal_mode=wal")
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc):
                raise
        conn.execute("pragma busy_timeout=5000")
    conn.execute(SESSIONS_SCHEMA)
    from .unattended import private

    private(ledger_path(config))
    conn.execute(EVENTS_SCHEMA)
    conn.execute(USAGE_SCHEMA)
    conn.execute(USAGE_LATEST_SCHEMA)
    if set(SESSION_COLUMNS) - {row[1] for row in conn.execute("pragma table_info(sessions)")}:
        # Two hooks can start at once; the write lock makes the second see the first's columns.
        with conn:
            conn.execute("begin immediate")
            have = {row[1] for row in conn.execute("pragma table_info(sessions)")}
            for name, kind in SESSION_COLUMNS.items():
                if name not in have:
                    conn.execute(f"alter table sessions add column {name} {kind}")
    return conn


def _transition(payload: dict[str, Any]) -> tuple[str, str | None] | None:
    event = payload.get("hook_event_name")
    tool = payload.get("tool_name")
    if event == "UserPromptSubmit":
        return "working", None
    if event == "PermissionRequest":
        return "at_prompt", f"permission: {tool}"
    if event == "PreToolUse" and tool == "AskUserQuestion":
        return "at_prompt", "question"
    if event == "PostToolUse" and tool == "AskUserQuestion":
        return "working", None
    if event == "Notification":
        kind = payload.get("notification_type")
        if kind == "idle_prompt":
            return "idle", None
        if kind in ("elicitation_dialog", "elicitation_url_dialog"):
            return "at_prompt", "elicitation"
        return None
    if event == "Stop":
        return "idle", None
    if event == "StopFailure":
        error = _text(payload.get("error")) or "unknown"
        return ("limit" if error == "rate_limit" else "failed"), error
    if event == "SessionEnd":
        return "ended", _text(payload.get("reason")) or "other"
    return None


def _limit_reset(conn: sqlite3.Connection, session_id: str, now: float) -> str:
    account = conn.execute("select account from sessions where session_id=?", (session_id,)).fetchall()[0][0]
    # The fullest window is the one most likely to have run out.
    reset = conn.execute(
        "select resets_at from usage_latest where account=? and resets_at > ? order by used_percentage desc limit 1",
        (account or _account(), _stamp(now)),
    ).fetchall()
    return reset[0][0] if reset else _stamp(now + LIMIT_RETRY_SECONDS)


def _reap(conn: sqlite3.Connection, now: float) -> None:
    """End sessions whose process is gone, flag stuck starts, and drop history older than a week."""
    cursor = conn.execute("select * from sessions where coalesce(state, '') != 'ended'")
    names = [column[0] for column in cursor.description]
    rows = [dict(zip(names, values)) for values in cursor.fetchall()]
    at = _stamp(now)
    for row in rows:
        if row.get("pid"):
            row["alive"] = _alive(row["pid"])
        derived = _derived_state(row, now, START_TIMEOUT_S)
        if not derived:
            continue
        state, detail = derived
        # A stale row ended when it was last heard from, so the collection below takes it now.
        ended_at = (row.get("state_at") or row["started_at"]) if detail == "stale" else at
        ended = (ended_at, detail) if state == "ended" else (None, None)
        conn.execute(
            "update sessions set state=?, state_detail=?, state_at=?, ended_at=?, end_reason=? where session_id=?",
            (state, detail, at, *ended, row["session_id"]),
        )
        _log(conn, row["session_id"], at, "reap", f"{state}: {detail}")
    cutoff = _stamp(now - HISTORY_SECONDS)
    conn.execute("delete from sessions where state='ended' and ended_at < ?", (cutoff,))
    conn.execute("delete from session_events where at < ?", (cutoff,))
    conn.execute("delete from usage_snapshots where at < ?", (cutoff,))
    conn.execute("delete from usage_latest where at < ?", (cutoff,))


def _derived_state(row: dict[str, Any], now: float, start_timeout_s: int) -> tuple[str, str] | None:
    if row.get("state") == "ended":
        return None
    if row.get("alive") is False:
        return "ended", "lost"
    if not row.get("pid") and now - _epoch(row.get("state_at") or row["started_at"]) > HISTORY_SECONDS:
        return "ended", "stale"
    if (
        row.get("state") == "registered"
        and row.get("started_by")
        and row.get("state_at")
        and now - _epoch(row["state_at"]) > start_timeout_s
        and not ((row.get("transcript_at") or _transcript_at(row) or "") > row["state_at"])
    ):
        return "stuck", "no first event"
    return None


def _log(conn: sqlite3.Connection, session_id: str, at: str, event: str, detail: str | None) -> None:
    conn.execute("insert into session_events(session_id, at, event, detail) values(?,?,?,?)", (session_id, at, event, detail))


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _session_pid(pid: int) -> int:
    """The hook's parent, or the first ancestor above it that is not a shell, which may sit between Claude Code and the hook."""
    for _ in range(4):
        try:
            proc = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return pid
        parent, _, command = proc.stdout.strip().partition(" ")
        if proc.returncode != 0 or os.path.basename(command.strip()).lstrip("-") not in SHELLS or not parent.isdigit():
            return pid
        pid = int(parent)
    return pid


def _transcript_at(row: dict[str, Any]) -> str | None:
    path = row.get("transcript_path")
    try:
        return _stamp(os.stat(path).st_mtime) if path else None
    except OSError:
        return None


def _account() -> str:
    """A label for the Claude account in use: the CLAUDE_CONFIG_DIR folder name, or `default`."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if not config_dir or Path(config_dir).expanduser() == Path.home() / ".claude":
        return "default"
    return Path(config_dir).expanduser().name.lstrip(".") or "default"


def _effort(payload: dict[str, Any]) -> str | None:
    effort = payload.get("effort")
    return _text(effort.get("level")) if isinstance(effort, dict) else None


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _epoch(stamp: str) -> float:
    return calendar.timegm(time.strptime(stamp, STAMP))
