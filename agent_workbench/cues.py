"""Cues: stored triggers that start work, the queue they fill, and the dispatcher pass that starts and reaps runs.

`tick` is one pass. Local mode runs it from an OS timer; server mode loops it in `run_loop`.
State is .state/crew.sqlite (WAL); human-declared files live in .state/crew/ and are read
only when mode 0600 and owned by the user. Profiles, the launch argv and env, and the guard
checks come from the unattended guard module, imported lazily.
"""

from __future__ import annotations

import fcntl
import hashlib
import importlib
import importlib.util
import inspect
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import asks, ledger, proof as proofs, reminders
from .brain import parse_due
from .config import CLONE_ROOT, WorkbenchConfig, default_config
from .graph import connect_readonly
from .redaction import redact

TICK_MAX_S = 15
HEARTBEAT_STALE_S = 180
LOCAL_TIMER_STALE_S = 900
ALERT_DEDUPE_S = 6 * 3600
RETENTION_S = 30 * 86400
RUNS_KEEP_PER_CUE = 200
DEFAULT_MAX_LATE_S = 300
DEFAULT_TIMEOUT_S = 1800
DEFAULT_MAX_ATTEMPTS = 2
FAILURE_STREAK = 3
# Deepest a chain of agent-set and watch-fired items may go; each hop adds one.
MAX_CHAIN_DEPTH = 3
MAX_COALESCE = 10_000
LOG_MAX_BYTES = 5_000_000
LOG_KEEP = 5
TMP_MAX_AGE_S = 7 * 86400
OUTPUT_TAIL_CHARS = 2000
KILL_GRACE_S = 5
ALERT_TITLE = "agent-workbench cue"
GUARD_MISSING = "unattended guard not installed (#61)"
SERVER_ONLY = "{}: not available in local mode (server mode only)"
# The unattended guard resolves the claude binary from this when it is not passed one.
CLAUDE_BIN_ENV = "AGENT_WORKBENCH_CLAUDE_BIN"
MODES = ("local", "server")
CATCHUP = ("run_once", "skip")
FINISHED = ("done", "done_unproven", "failed", "cancelled", "expired")
# Built-in housekeeping: name and how often it fires, in seconds.
UPKEEP = {
    "notify-due": 300,
    "gc": 3600,
    "log-rotation": 3600,
    "claim-purge": 3600,
    "temp-cleanup": 86400,
    "vacuum": 7 * 86400,
}
# How a run tells the guard hook and the session registry who it is; guard_log.RUN_ENV reads the first three.
RUN_ENV = {
    "run_id": "AGENT_WORKBENCH_RUN_ID",
    "cue_id": "AGENT_WORKBENCH_CUE_ID",
    "chain_id": "AGENT_WORKBENCH_CHAIN_ID",
    "depth": "AGENT_WORKBENCH_CUE_DEPTH",
}

SCHEMA = """
create table if not exists cues(
  id integer primary key, kind text not null, spec text not null, tz text, target text, profile text,
  prompt text, prompt_hash text, next_fire_at integer, catchup text not null default 'skip', max_late_s integer,
  priority integer not null default 0, require_proof integer not null default 0, budget_usd real,
  created_by text, created_by_kind text not null, reason text, source_ref text unique,
  source_trust text not null default 'internal', chain_id text, depth integer not null default 0, refs text,
  expires_at integer, enabled integer not null default 1, created_at integer not null, cancelled_at integer);
create table if not exists queue(
  id integer primary key, cue_id integer, fire_at integer, target text, profile text, prompt text, prompt_hash text,
  priority integer not null default 0, not_before integer, depends_on text not null default '[]', when_json text,
  state text not null, wait_reason text, origin text, chain_id text, depth integer not null default 0, refs text,
  attempts integer not null default 0, max_attempts integer not null default 2,
  created_at integer not null, ready_at integer, finished_at integer, unique(cue_id, fire_at));
create index if not exists queue_state on queue(state);
create table if not exists runs(
  id integer primary key, queue_id integer, mode text not null, session_id text, pid integer,
  started_at integer not null, ended_at integer, exit_code integer, duration_ms integer, status text not null,
  cost_usd real, output_tail text, proof text, proof_errors text, timeout_s integer, run_key text);
create index if not exists runs_queue on runs(queue_id);
create index if not exists runs_status on runs(status);
create table if not exists target_locks(
  target text primary key, queue_id integer not null, run_id integer not null, held_at integer not null);
create table if not exists alerts(
  id integer primary key, key text not null, text text not null, raised_at integer not null,
  delivered_at integer, error text);
create index if not exists alerts_key on alerts(key, raised_at);
create table if not exists heartbeat(id integer primary key check(id = 1), pid integer, at integer, mode text, summary text);
create table if not exists control(key text primary key, value text, set_by text, set_at integer);
create table if not exists metrics_daily(
  day text primary key, runs integer not null default 0, ok integer not null default 0,
  failed integer not null default 0, cost_usd real not null default 0);
"""

# Children this process started; polling them reaps zombies, which kill(pid, 0) would report alive.
_children: dict[int, subprocess.Popen] = {}


class CueError(ValueError):
    """A request the dispatcher refuses, with a message for the user."""


def crew_path(config: WorkbenchConfig) -> Path:
    return config.workbench_home / "crew.sqlite"


def crew_dir(config: WorkbenchConfig) -> Path:
    return config.workbench_home / "crew"


def runs_dir(config: WorkbenchConfig) -> Path:
    return crew_dir(config) / "runs"


def _open(config: WorkbenchConfig) -> sqlite3.Connection:
    config.workbench_home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(crew_path(config), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma busy_timeout=5000")
    conn.executescript(SCHEMA)
    asks.private(crew_path(config))
    if "run_key" not in {row[1] for row in conn.execute("pragma table_info(runs)")}:
        conn.execute("alter table runs add column run_key text")
    if "gh_repo" not in {row[1] for row in conn.execute("pragma table_info(cues)")}:
        conn.execute("alter table cues add column gh_repo text")
    return conn


def _read(config: WorkbenchConfig) -> sqlite3.Connection | None:
    if not crew_path(config).exists():
        return None
    conn = connect_readonly(crew_path(config))
    conn.row_factory = sqlite3.Row
    return conn


# Declared files ---------------------------------------------------------------


def _declared(path: Path) -> tuple[Any, str | None]:
    """A human-declared JSON file: (data, None), (None, None) when absent, (None, error) when refused."""
    try:
        info = path.stat()
    except FileNotFoundError:
        return None, None
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        return None, f"refusing {path.name}: it must be owned by you and mode 0600"
    try:
        return json.loads(path.read_text()), None
    except (OSError, ValueError) as exc:
        return None, f"cannot read {path.name}: {exc}"


def write_declared(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def settings(config: WorkbenchConfig) -> dict[str, Any]:
    """dispatcher.json with defaults applied; `errors` lists what was refused."""
    raw, error = _declared(crew_dir(config) / "dispatcher.json")
    raw = raw if isinstance(raw, dict) else {}
    errors = [error] if error else []
    mode = raw.get("mode", "local")
    if mode not in MODES:
        errors.append(f"dispatcher.json: unknown mode {mode!r}, using local")
        mode = "local"
    cpus = os.cpu_count() or 1
    max_concurrent = raw.get("max_concurrent", 2 if mode == "server" else 1)
    if not isinstance(max_concurrent, int) or isinstance(max_concurrent, bool) or max_concurrent < 1:
        errors.append("dispatcher.json: max_concurrent must be a whole number of at least 1")
        max_concurrent = 1
    alert_argv = raw.get("alert_argv")
    if alert_argv is not None and mode == "local":
        errors.append(SERVER_ONLY.format("alert_argv"))
        alert_argv = None
    if alert_argv is not None and (not isinstance(alert_argv, list) or not alert_argv or not all(isinstance(a, str) for a in alert_argv)):
        errors.append("dispatcher.json: alert_argv must be a list of strings")
        alert_argv = None
    start_timeout_s = raw.get("start_timeout_s", ledger.START_TIMEOUT_S)
    if not isinstance(start_timeout_s, int) or start_timeout_s < 1:
        errors.append("dispatcher.json: start_timeout_s must be a whole number of seconds")
        start_timeout_s = ledger.START_TIMEOUT_S
    budget = raw.get("daily_budget_usd")
    if budget is not None and (not isinstance(budget, (int, float)) or isinstance(budget, bool)):
        errors.append("dispatcher.json: daily_budget_usd must be a number")
        budget = None
    claude = raw.get("claude") or os.environ.get(CLAUDE_BIN_ENV) or "claude"
    return {
        "mode": mode,
        "max_concurrent": min(max_concurrent, cpus),
        "alert_argv": alert_argv,
        "start_timeout_s": start_timeout_s,
        "daily_budget_usd": budget,
        "claude": claude if isinstance(claude, str) and claude else "claude",
        "errors": errors,
    }


def require_server(config: WorkbenchConfig, feature: str) -> dict[str, Any]:
    st = settings(config)
    if st["mode"] != "server":
        raise CueError(SERVER_ONLY.format(feature))
    return st


# Schedules ----------------------------------------------------------------------

CRON_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def _cron_fields(expr: str) -> tuple[list[set[int]], bool, bool]:
    parts = expr.split()
    if len(parts) != 5:
        raise CueError(f"cron needs 5 fields (minute hour day month weekday): {expr!r}")
    fields = []
    for part, (low, high) in zip(parts, CRON_RANGES):
        values: set[int] = set()
        for item in part.split(","):
            base, _, step_text = item.partition("/")
            try:
                step = int(step_text) if step_text else 1
                if base == "*":
                    first, last = low, high
                elif "-" in base:
                    first, last = (int(value) for value in base.split("-", 1))
                else:
                    first = int(base)
                    last = high if step_text else first
            except ValueError:
                raise CueError(f"bad cron field {item!r} in {expr!r}") from None
            if step < 1 or not low <= first <= last <= high:
                raise CueError(f"cron field {item!r} is out of range {low}-{high}")
            values.update(range(first, last + 1, step))
        fields.append(values)
    if 7 in fields[4]:
        fields[4] = (fields[4] - {7}) | {0}
    return fields, parts[2] == "*", parts[4] == "*"


def _zone(tz: str | None) -> ZoneInfo | None:
    if not tz:
        return None
    try:
        return ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        raise CueError(f"unknown time zone {tz!r}") from None


def _cron_next(expr: str, after: float, tz: str | None) -> int:
    (minutes, hours, days, months, weekdays), any_day, any_weekday = _cron_fields(expr)
    zone = _zone(tz)
    wall = datetime.fromtimestamp(after, zone).replace(tzinfo=None) if zone else datetime.fromtimestamp(after)
    wall = wall.replace(second=0, microsecond=0) + timedelta(minutes=1)
    last_year = wall.year + 5
    while wall.year <= last_year:
        if wall.month not in months:
            wall = (wall.replace(day=1) + timedelta(days=32)).replace(day=1, hour=0, minute=0)
            continue
        day_ok, weekday_ok = wall.day in days, wall.isoweekday() % 7 in weekdays
        # Cron's rule: when both day fields are restricted, either one matching is enough.
        if not ((day_ok and weekday_ok) if any_day or any_weekday else (day_ok or weekday_ok)):
            wall = (wall + timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if wall.hour not in hours:
            wall = (wall + timedelta(hours=1)).replace(minute=0)
            continue
        if wall.minute not in minutes:
            wall += timedelta(minutes=1)
            continue
        epoch = int((wall.replace(tzinfo=zone) if zone else wall).timestamp())
        if epoch > after:
            return epoch
        wall += timedelta(minutes=1)
    raise CueError(f"cron expression {expr!r} never fires")


def schedule_from(value: Any) -> dict[str, Any]:
    """A schedule as stored: {"at": epoch}, {"every": seconds} or {"cron": expr}; a bare string is cron."""
    if isinstance(value, str):
        value = {"cron": value}
    if not isinstance(value, dict) or len(value) != 1:
        raise CueError("a schedule is exactly one of at, every or cron")
    (key, item), = value.items()
    if key == "at":
        return {"at": item if isinstance(item, int) else parse_due(str(item))}
    if key == "every":
        if not isinstance(item, int) or isinstance(item, bool) or item < 60:
            raise CueError("every is a whole number of seconds, at least 60")
        return {"every": item}
    if key == "cron":
        _cron_fields(str(item))
        return {"cron": str(item)}
    raise CueError(f"unknown schedule {key!r}; use at, every or cron")


def next_fire(schedule: dict[str, Any], after: float, tz: str | None, anchor: int) -> int | None:
    """The first fire strictly after `after`; None when a one-shot has passed."""
    if "at" in schedule:
        return schedule["at"] if schedule["at"] > after else None
    if "every" in schedule:
        # Fires at anchor + k * every for k >= 1, so a new cue waits one interval.
        return anchor + max(1, (int(after) - anchor) // schedule["every"] + 1) * schedule["every"]
    return _cron_next(schedule["cron"], after, tz)


# Cues ---------------------------------------------------------------------------


def add_cue(
    config: WorkbenchConfig,
    schedule: dict[str, Any],
    target: str,
    profile: str,
    prompt: str,
    *,
    catchup: str = "skip",
    max_late_s: int | None = DEFAULT_MAX_LATE_S,
    tz: str | None = None,
    priority: int = 0,
    budget_usd: float | None = None,
    require_proof: bool = False,
    created_by: str = "cli",
) -> dict[str, Any]:
    """A human's prompt cue. Agents get their own entry point with caps; command cues come only from commands.json."""
    schedule = schedule_from(schedule)
    _zone(tz)
    if catchup not in CATCHUP:
        raise CueError(f"catchup is one of {', '.join(CATCHUP)}")
    if not prompt.strip():
        raise CueError("the prompt is empty")
    folder = Path(target).expanduser()
    if not folder.is_dir():
        raise CueError(f"target {target!r} is not a folder")
    guard = _unattended()
    if guard is not None:
        try:
            guard.load_profile(profile, config)
        except ValueError as exc:
            raise CueError(str(exc)) from None
    now = int(time.time())
    first = next_fire(schedule, now - 1, tz, now)
    if first is None:
        raise CueError("that time has already passed")
    conn = _open(config)
    try:
        with conn:
            cue_id = conn.execute(
                "insert into cues(kind, spec, tz, target, profile, prompt, prompt_hash, next_fire_at, catchup, max_late_s, "
                "priority, require_proof, budget_usd, created_by, created_by_kind, source_trust, created_at) "
                "values('time',?,?,?,?,?,?,?,?,?,?,?,?,?,'human','internal',?)",
                (
                    json.dumps(schedule), tz, os.path.realpath(folder), profile, prompt, _hash(prompt), first, catchup,
                    max_late_s, priority, int(require_proof), budget_usd, created_by, now,
                ),
            ).lastrowid
        return dict(conn.execute("select * from cues where id=?", (cue_id,)).fetchone())
    finally:
        conn.close()


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _sync_commands(conn: sqlite3.Connection, config: WorkbenchConfig, now: int, errors: list[str]) -> None:
    """Mirror commands.json into command cues when the file changed; a refused file disables them all."""
    path = crew_dir(config) / "commands.json"
    try:
        info = path.stat()
        # ctime, mode and owner too: a chmod that makes a refused file acceptable leaves mtime alone.
        key = f"{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_mode}:{info.st_uid}"
    except FileNotFoundError:
        key = "absent"
    seen = conn.execute("select value from control where key='mtime:commands.json'").fetchall()
    if seen and seen[0][0] == key:
        return
    raw, error = _declared(path)
    if error:
        errors.append(error)
    entries = raw.get("commands", raw) if isinstance(raw, dict) else raw
    wanted: dict[str, dict[str, Any]] = {}
    for entry in entries if isinstance(entries, list) else []:
        try:
            wanted[f"commands.json:{entry['id']}"] = _command_spec(entry)
        except (CueError, KeyError, TypeError) as exc:
            errors.append(f"commands.json: entry {entry.get('id') if isinstance(entry, dict) else entry!r}: {exc}")
    with conn:
        # Cancelled rows too: source_ref is unique, so an entry removed and added back reuses its row.
        current = {row["source_ref"]: row for row in conn.execute("select * from cues where kind='command'")}
        for ref, row in current.items():
            if ref not in wanted and row["cancelled_at"] is None:
                conn.execute("update cues set enabled=0, cancelled_at=? where id=?", (now, row["id"]))
        for ref, spec in wanted.items():
            text = json.dumps(spec, sort_keys=True)
            row = current.get(ref)
            if row and row["spec"] == text and row["cancelled_at"] is None:
                continue
            first = next_fire(spec["schedule"], now - 1, spec.get("tz"), now)
            if row:
                conn.execute(
                    "update cues set spec=?, tz=?, target=?, catchup=?, max_late_s=?, next_fire_at=?, enabled=1, "
                    "cancelled_at=null where id=?",
                    (text, spec.get("tz"), spec["cwd"], spec["catchup"], spec["max_late_s"], first, row["id"]),
                )
            else:
                try:
                    conn.execute(
                        "insert into cues(kind, spec, tz, target, next_fire_at, catchup, max_late_s, created_by, "
                        "created_by_kind, source_ref, source_trust, created_at) "
                        "values('command',?,?,?,?,?,?,'commands.json','file',?,'internal',?)",
                        (text, spec.get("tz"), spec["cwd"], first, spec["catchup"], spec["max_late_s"], ref, now),
                    )
                except sqlite3.IntegrityError:
                    errors.append(f"commands.json: {ref} is already the source_ref of a cue that is not a command; skipped")
        if error:
            # Not remembered, so the file is read again each pass until it is fixed.
            conn.execute("delete from control where key='mtime:commands.json'")
        else:
            conn.execute(
                "insert into control(key, value, set_by, set_at) values('mtime:commands.json',?,'dispatcher',?) "
                "on conflict(key) do update set value=excluded.value, set_at=excluded.set_at",
                (key, now),
            )


def _command_spec(entry: dict[str, Any]) -> dict[str, Any]:
    argv = entry["argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
        raise CueError("argv must be a non-empty list of strings")
    cwd = os.path.realpath(Path(entry.get("cwd") or Path.home()).expanduser())
    if not Path(cwd).is_dir():
        raise CueError(f"cwd {cwd!r} is not a folder")
    catchup = entry.get("catchup", "skip")
    if catchup not in CATCHUP:
        raise CueError(f"catchup is one of {', '.join(CATCHUP)}")
    timeout = entry.get("timeout_s", DEFAULT_TIMEOUT_S)
    if not isinstance(timeout, int) or timeout < 1:
        raise CueError("timeout_s must be a whole number of seconds")
    _zone(entry.get("tz"))
    return {
        "schedule": schedule_from(entry["schedule"]),
        "argv": argv,
        "cwd": cwd,
        "timeout_s": timeout,
        "catchup": catchup,
        "max_late_s": entry.get("max_late_s", DEFAULT_MAX_LATE_S if catchup == "skip" else None),
        "alert": bool(entry.get("alert", False)),
        "tz": entry.get("tz"),
    }


def _seed_upkeep(conn: sqlite3.Connection, now: int) -> None:
    with conn:
        for name, every in UPKEEP.items():
            conn.execute(
                "insert into cues(kind, spec, next_fire_at, catchup, max_late_s, created_by, created_by_kind, source_ref, "
                "created_at) values('upkeep',?,?,'run_once',null,'dispatcher','file',?,?) on conflict(source_ref) do nothing",
                (json.dumps({"every": every}), now, f"upkeep:{name}", now),
            )


def _schedule_of(cue: sqlite3.Row) -> dict[str, Any]:
    spec = json.loads(cue["spec"])
    return spec["schedule"] if cue["kind"] == "command" else spec


def _fire_due(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int, report: dict) -> None:
    """Turn every due fire into a queue item, coalescing a backlog into one; a fire past max_late is recorded missed."""
    due = conn.execute(
        "select * from cues where enabled=1 and cancelled_at is null and next_fire_at is not null and next_fire_at <= ? "
        "and (expires_at is null or expires_at > ?)",
        (now, now),
    ).fetchall()
    for cue in due:
        schedule, tz = _schedule_of(cue), cue["tz"]
        fires = [cue["next_fire_at"]]
        while len(fires) < MAX_COALESCE:
            following = next_fire(schedule, fires[-1], tz, fires[0])
            if following is None or following > now:
                break
            fires.append(following)
        latest = fires[-1]
        limit = cue["max_late_s"] if cue["max_late_s"] is not None else (None if cue["catchup"] == "run_once" else DEFAULT_MAX_LATE_S)
        capped = _agent_cap(conn, cue, now) if cue["created_by_kind"] == "agent" else None
        with conn:
            if capped and (limit is None or now - latest <= limit):
                _skipped_fire(conn, cue, latest, now, capped)
                report["missed"].append(cue["id"])
            elif limit is None or now - latest <= limit:
                _enqueue(conn, cue, latest, now, coalesced=len(fires) - 1 if cue["catchup"] == "run_once" else 0)
                if cue["kind"] != "upkeep":
                    report["fired"].append(cue["id"])
                if cue["catchup"] == "skip" and len(fires) > 1:
                    _missed(conn, cue, fires[-2], now, len(fires) - 1, limit)
            else:
                _missed(conn, cue, latest, now, len(fires), limit)
                report["missed"].append(cue["id"])
            conn.execute("update cues set next_fire_at=? where id=?", (next_fire(schedule, now, tz, fires[0]), cue["id"]))
        if not (limit is None or now - latest <= limit):
            _alert(conn, st, f"missed:{cue['id']}", f"cue {cue['id']} missed its {_label(latest)} fire ({now - latest}s late)", now)


def _enqueue(conn: sqlite3.Connection, cue: sqlite3.Row, fire_at: int, now: int, coalesced: int) -> None:
    conn.execute(
        "insert into queue(cue_id, fire_at, target, profile, prompt, prompt_hash, priority, not_before, when_json, state, "
        "origin, chain_id, depth, refs, max_attempts, created_at) values(?,?,?,?,?,?,?,?,?,'waiting',?,?,?,?,?,?) "
        "on conflict(cue_id, fire_at) do nothing",
        (
            cue["id"], fire_at, cue["target"], cue["profile"], cue["prompt"], cue["prompt_hash"], cue["priority"], fire_at,
            json.dumps({"coalesced": coalesced}) if coalesced else None, cue["created_by_kind"], cue["chain_id"],
            cue["depth"], cue["refs"], 1 if cue["kind"] == "upkeep" else DEFAULT_MAX_ATTEMPTS, now,
        ),
    )


def _missed(conn: sqlite3.Connection, cue: sqlite3.Row, fire_at: int, now: int, count: int, limit: int | None) -> None:
    inserted = conn.execute(
        "insert into queue(cue_id, fire_at, target, profile, prompt, prompt_hash, state, wait_reason, origin, created_at, "
        "finished_at) values(?,?,?,?,?,?,'expired','missed',?,?,?) on conflict(cue_id, fire_at) do nothing",
        (cue["id"], fire_at, cue["target"], cue["profile"], cue["prompt"], cue["prompt_hash"], cue["created_by_kind"], now, now),
    )
    # An ignored insert leaves lastrowid at the connection's previous row, so check rowcount.
    if inserted.rowcount:
        conn.execute(
            "insert into runs(queue_id, mode, started_at, ended_at, status, output_tail, proof) values(?,?,?,?,'missed',?,'n/a')",
            (inserted.lastrowid, _mode_of(cue["kind"]), now, now, f"{count} fire(s) up to {_label(fire_at)} missed; max_late_s {limit}"),
        )


def _agent_cap(conn: sqlite3.Connection, cue: sqlite3.Row, now: int) -> str | None:
    """Why an agent's repeating cue may not fire again in its chain, or None."""
    from . import selfcue

    return selfcue.chain_cap(conn, cue["chain_id"], cue["depth"], now)


def _skipped_fire(conn: sqlite3.Connection, cue: sqlite3.Row, fire_at: int, now: int, why: str) -> None:
    inserted = conn.execute(
        "insert into queue(cue_id, fire_at, target, profile, prompt, prompt_hash, state, wait_reason, origin, created_at, "
        "finished_at) values(?,?,?,?,?,?,'expired',?,?,?,?) on conflict(cue_id, fire_at) do nothing",
        (cue["id"], fire_at, cue["target"], cue["profile"], cue["prompt"], cue["prompt_hash"], why, cue["created_by_kind"], now, now),
    )
    if inserted.rowcount:
        conn.execute(
            "insert into runs(queue_id, mode, started_at, ended_at, status, output_tail, proof) values(?,?,?,?,'skipped',?,'n/a')",
            (inserted.lastrowid, _mode_of(cue["kind"]), now, now, f"fire skipped: {why}"),
        )


def _mode_of(kind: str | None) -> str:
    return {"command": "command", "upkeep": "upkeep"}.get(kind or "", "headless")


def _label(epoch: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(epoch))


# Dispatch -----------------------------------------------------------------------


def _paused_file(config: WorkbenchConfig) -> Path:
    return crew_dir(config) / "PAUSED"


def _pause_scopes(conn: sqlite3.Connection, config: WorkbenchConfig) -> set[str]:
    """Every scope paused in the PAUSED file or the control table; an unreadable file pauses everything."""
    scopes = {row[0][len("pause:"):] for row in conn.execute("select key from control where key like 'pause:%'")}
    return scopes | _file_scopes(config)


def _file_scopes(config: WorkbenchConfig) -> set[str]:
    """Scopes in the PAUSED file: none when it is absent, `all` when it is empty or unreadable, as a shell `touch` leaves it."""
    try:
        listed = json.loads(_paused_file(config).read_text()).get("scopes")
    except FileNotFoundError:
        return set()
    except (OSError, ValueError, AttributeError):
        return {"all"}
    if not isinstance(listed, list) or not listed or not all(isinstance(scope, str) for scope in listed):
        return {"all"}
    return set(listed)


def _paused_reason(item: sqlite3.Row, scopes: set[str]) -> str | None:
    if "all" in scopes:
        return "paused"
    if item["chain_id"] and f"chain:{item['chain_id']}" in scopes:
        return "paused: chain"
    if item["origin"] and f"member:{item['origin']}" in scopes:
        return "paused: member"
    return None


def _unattended() -> Any:
    """The unattended guard module, or None when it is not installed."""
    try:
        return importlib.import_module("agent_workbench.unattended")
    except ModuleNotFoundError as exc:
        if exc.name != "agent_workbench.unattended":
            raise
        return None


def _guard(config: WorkbenchConfig, claude: str) -> tuple[Any, str | None]:
    """The guard module when it is ready for the claude binary the runs will use."""
    module = _unattended()
    if module is None:
        return None, GUARD_MISSING
    if "claude" in inspect.signature(module.guard_ready).parameters:
        ready, why = module.guard_ready(config, claude=claude)
    else:
        # A guard that takes no binary probes the one this variable names, so name the one the runs launch.
        os.environ[CLAUDE_BIN_ENV] = claude
        ready, why = module.guard_ready(config)
    return (module, None) if ready else (None, f"unattended guard not ready: {why}")


def _dispatch(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int, report: dict) -> None:
    for item in conn.execute(
        "select q.*, c.source_ref from queue q join cues c on c.id=q.cue_id where c.kind='upkeep' and q.state='waiting'"
    ).fetchall():
        _run_upkeep(conn, config, st, item, now, report)
    scopes = _pause_scopes(conn, config)
    report["paused"] = sorted(scopes)
    limit = ledger.limit_until(config, account=ledger._account())
    guard: tuple[Any, str | None] | None = None
    running = conn.execute("select count(*) from runs where status='running' and mode != 'upkeep'").fetchall()[0][0]
    busy = {key for row in conn.execute("select target from target_locks") for key in row[0].split("\n")}
    day_start = now - now % 86400
    spent = conn.execute("select coalesce(sum(cost_usd), 0) from runs where started_at >= ?", (day_start,)).fetchall()[0][0]
    items = conn.execute(
        "select q.*, c.kind as cue_kind, c.spec as cue_spec, c.budget_usd as cue_budget, c.require_proof as cue_proof, "
        "c.expires_at as cue_expires from queue q "
        "left join cues c on c.id=q.cue_id where q.state in ('waiting', 'ready') and coalesce(c.kind, '') != 'upkeep' "
        "order by q.priority desc, coalesce(q.ready_at, q.not_before, q.created_at), q.id"
    ).fetchall()
    for item in items:
        agent = item["cue_kind"] != "command"
        if item["cue_expires"] is not None and item["cue_expires"] <= now:
            with conn:
                conn.execute(
                    "update queue set state='expired', wait_reason='expired', finished_at=? where id=?", (now, item["id"])
                )
            continue
        reason = _paused_reason(item, scopes)
        if not reason and (item["not_before"] or 0) > now:
            reason = "not_before"
        if not reason and not _deps_done(conn, item):
            reason = "depends_on"
        ask_id = _ask_of(item)
        if not reason and ask_id is not None:
            state = asks.state_of(conn, ask_id)
            if state is None:
                _refuse(conn, st, item, now, f"ask {ask_id} not found", report)
                continue
            if state == "open":
                reason = "ask"
        if not reason and agent and limit:
            reason = f"limit until {limit}"
        if not reason and agent:
            guard = guard or _guard(config, st["claude"])
            if guard[1]:
                reason = "guard"
                if guard[1] not in report["errors"]:
                    report["errors"].append(guard[1])
        if not reason and item["target"] and busy.intersection(_lock_keys(item["target"])):
            reason = "target_busy"
        if not reason and running >= st["max_concurrent"]:
            reason = "capacity"
        if not reason and _over_budget(conn, item, st, spent, day_start):
            reason = "budget"
        if reason:
            with conn:
                conn.execute("update queue set state='waiting', wait_reason=? where id=?", (reason, item["id"]))
            continue
        with conn:
            conn.execute("update queue set state='ready', wait_reason=null, ready_at=? where id=?", (now, item["id"]))
        started = _start(conn, config, st, item, now, guard[0] if agent and guard else None, report)
        if started:
            running += 1
            if item["target"]:
                busy.update(_lock_keys(item["target"]))


def _deps_done(conn: sqlite3.Connection, item: sqlite3.Row) -> bool:
    wanted = json.loads(item["depends_on"] or "[]")
    if not wanted:
        return True
    done = conn.execute(
        f"select count(*) from queue where state='done' and id in ({','.join('?' * len(wanted))})", wanted
    ).fetchall()[0][0]
    return done == len(set(wanted))


def _ask_of(item: sqlite3.Row) -> int | None:
    """The ask a queue item waits on, from when_json {"ask": id}."""
    when = json.loads(item["when_json"] or "{}")
    return when.get("ask") if isinstance(when, dict) else None


def _resume_of(item: sqlite3.Row) -> str | None:
    """The session an approved guard ask resumes, from when_json {"ask": id, "resume": session_id}."""
    when = json.loads(item["when_json"] or "{}")
    return when.get("resume") if isinstance(when, dict) else None


def _over_budget(conn: sqlite3.Connection, item: sqlite3.Row, st: dict, spent: float, day_start: int) -> bool:
    if st["daily_budget_usd"] is not None and spent >= st["daily_budget_usd"]:
        return True
    if item["cue_budget"] is None:
        return False
    cue_spent = conn.execute(
        "select coalesce(sum(r.cost_usd), 0) from runs r join queue q on q.id=r.queue_id where q.cue_id=? and r.started_at >= ?",
        (item["cue_id"], day_start),
    ).fetchall()[0][0]
    return cue_spent >= item["cue_budget"]


def _lock_keys(target: str) -> list[str]:
    """The folder's lock keys: its path, case-folded, and its device and inode; a match on either is the same folder.

    The path still matches after the folder is deleted and made again; the inode matches another spelling of it.
    """
    if not (os.sep in target or target.startswith("~")):
        return [target]
    path = os.path.realpath(Path(target).expanduser())
    try:
        info = os.stat(path)
    except OSError:
        return [f"path:{path.casefold()}"]
    return [f"path:{path.casefold()}", f"inode:{info.st_dev}:{info.st_ino}"]


def _start(
    conn: sqlite3.Connection,
    config: WorkbenchConfig,
    st: dict,
    item: sqlite3.Row,
    now: int,
    guard: Any,
    report: dict,
) -> bool:
    """Start one ready item through the exec wrapper; a refusal fails the item with the reason and raises an alert."""
    command = item["cue_kind"] == "command"
    session_id = None if command else _resume_of(item) or str(uuid.uuid4())
    if command:
        spec = json.loads(item["cue_spec"])
        argv, cwd, timeout = spec["argv"], spec["cwd"], spec["timeout_s"]
        profile: dict = {}
    else:
        cwd = item["target"] or ""
        try:
            # The dispatcher reads the stream to see a run come alive, whatever the profile's own format.
            profile = {**guard.load_profile(item["profile"] or "", config), "output_format": "stream-json"}
        except ValueError as exc:
            return _refuse(conn, st, item, now, f"profile: {exc}", report)
        if not Path(cwd).is_dir():
            return _refuse(conn, st, item, now, f"target {cwd!r} is not a folder", report)
        ready, why = guard.preflight(Path(cwd), config)
        if not ready:
            return _refuse(conn, st, item, now, f"preflight refused: {why}", report)
        timeout = int(profile.get("timeout_s") or DEFAULT_TIMEOUT_S)
    # Unique across a wiped crew.sqlite, so old run files and old guard events never match a new run.
    run_key = uuid.uuid4().hex
    with conn:
        run_id = conn.execute(
            "insert into runs(queue_id, mode, session_id, started_at, status, timeout_s, proof, run_key) "
            "values(?,?,?,?,'running',?,'n/a',?)",
            (item["id"], "command" if command else "headless", session_id, now, timeout, run_key),
        ).lastrowid
        if item["target"]:
            # One row per run, holding every key of the folder, one per line.
            conn.execute(
                "insert into target_locks(target, queue_id, run_id, held_at) values(?,?,?,?)",
                ("\n".join(_lock_keys(item["target"])), item["id"], run_id, now),
            )
        conn.execute("update queue set state='running', attempts=attempts+1 where id=?", (item["id"],))
    identity = {
        "run_id": run_key, "cue_id": str(item["cue_id"]) if item["cue_id"] else "", "chain_id": item["chain_id"] or "",
        "depth": str(item["depth"]),
    }
    try:
        if command:
            env = dict(os.environ)
        else:
            model = profile.get("model")
            ask_id = _ask_of(item)
            if _resume_of(item):
                action = json.loads(conn.execute("select action_json from asks where id=?", (ask_id,)).fetchall()[0][0])
                # Spends the approval once every check has passed; the env carries the approved command's sha.
                resumed = guard.approved_resume(
                    ask_id, action, profile, model=model, session_id=session_id, base_env=dict(os.environ),
                    run_id=run_key, cue_id=item["cue_id"], chain_id=item["chain_id"], target_dir=Path(cwd),
                    claude=st["claude"], config=config,
                )
                if not resumed["ok"]:
                    raise CueError(f"approved ask {ask_id} did not resume: {resumed['reason']}")
                argv, env = resumed["argv"], resumed["env"]
            else:
                prompt = proofs.run_prompt(item["prompt"], f"cue {item['cue_id']}", bool(item["cue_proof"]))
                if ask_id is not None:
                    prompt = f"{asks.wake(conn, ask_id, item['id'])}\n\n{prompt}"
                argv = guard.launch_argv(profile, prompt, model=model, session_id=session_id, claude=st["claude"])
                # Guard asks bind to the claude this run launches, so an approval resumes under the same engine.
                env = guard.launch_env(
                    dict(os.environ), run_id=run_key, cue_id=item["cue_id"], chain_id=item["chain_id"], profile=profile,
                    engine=guard.engine_version(st["claude"]),
                )
            if "stream-json" not in argv:
                raise CueError("launch_argv did not ask for stream-json output, so a stuck start could not be seen")
            argv = _memory_capped(argv, profile, st)
        env.update({name: identity[key] for key, name in RUN_ENV.items() if identity[key]})
        env["AGENT_WORKBENCH_CUE_DEPTH"] = str(item["depth"] or 0)
        base = runs_dir(config) / run_key
        base.parent.mkdir(parents=True, exist_ok=True)
        for suffix in (".exit", ".out", ".err"):
            Path(f"{base}{suffix}").unlink(missing_ok=True)
        proc = subprocess.Popen(
            [sys.executable, str(CLONE_ROOT / "run_cli.py"), "cue", "exec", str(base), "--", *argv],
            cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as exc:  # noqa: BLE001 - recorded on the run and alerted, never dropped
        _finish(conn, config, st, run_id, now, status="failed", detail=f"could not start: {exc}")
        report["errors"].append(f"run {run_id}: could not start: {exc}")
        return False
    _children[proc.pid] = proc
    with conn:
        conn.execute("update runs set pid=? where id=?", (proc.pid, run_id))
    report["started"].append(run_id)
    return True


def _memory_capped(argv: list[str], profile: dict, st: dict) -> list[str]:
    """Server mode wraps a run in a systemd scope with MemoryMax; macOS has no per-process cap to use."""
    memory_max = profile.get("memory_max")
    if st["mode"] != "server" or not memory_max or not shutil.which("systemd-run"):
        return argv
    return ["systemd-run", "--user", "--scope", "--quiet", "-p", f"MemoryMax={memory_max}", "--", *argv]


def _refuse(conn: sqlite3.Connection, st: dict, item: sqlite3.Row, now: int, why: str, report: dict) -> bool:
    with conn:
        conn.execute(
            "insert into runs(queue_id, mode, started_at, ended_at, status, output_tail, proof) values(?,?,?,?,'skipped',?,'n/a')",
            (item["id"], _mode_of(item["cue_kind"]), now, now, why),
        )
        conn.execute("update queue set state='failed', wait_reason=?, finished_at=? where id=?", (why, now, item["id"]))
    report["errors"].append(f"queue item {item['id']}: {why}")
    _alert(conn, st, f"refused:{item['cue_id']}", f"cue {item['cue_id']} did not start: {why}", now)
    return False


def exec_run(base: str, argv: list[str]) -> int:
    """The process-group leader of a run: run argv with output to files, then write its exit code beside them."""
    out_path, err_path = Path(f"{base}.out"), Path(f"{base}.err")
    with open(out_path, "wb") as out, open(err_path, "wb") as err:
        try:
            code = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err).wait()
        except OSError as exc:
            err.write(f"cannot start {argv[0]}: {exc}\n".encode())
            code = 127
    tmp = Path(f"{base}.exit.tmp")
    tmp.write_text(str(code))
    os.replace(tmp, f"{base}.exit")
    return code


# Reap ---------------------------------------------------------------------------


def _reap(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int, report: dict) -> None:
    for pid, proc in list(_children.items()):
        if proc.poll() is not None:
            del _children[pid]
    for run in conn.execute("select * from runs where status='running' and mode != 'upkeep'").fetchall():
        base = run_base(config, run)
        code = _exit_code(base)
        if code is not None:
            _finish(conn, config, st, run["id"], now, exit_code=code)
        elif run["pid"] and _ours(run["pid"], _marker(base)):
            out = Path(f"{base}.out")
            silent = not out.exists() or out.stat().st_size == 0
            if run["mode"] == "headless" and silent and now - run["started_at"] > st["start_timeout_s"]:
                _kill_group(run["pid"], _marker(base))
                if run["session_id"]:
                    ledger.mark_stuck(run["session_id"], "no first stream event", config)
                _finish(conn, config, st, run["id"], now, status="stuck_start", detail=f"no stream event in {st['start_timeout_s']}s")
            elif run["timeout_s"] and now - run["started_at"] > run["timeout_s"]:
                _kill_group(run["pid"], _marker(base))
                _finish(conn, config, st, run["id"], now, status="timeout", detail=f"ran past {run['timeout_s']}s")
            elif run["mode"] == "headless" and _too_many_denials(config, run["run_key"] or str(run["id"])):
                # A deny may not stop a run by itself, so the dispatcher ends it.
                _kill_group(run["pid"], _marker(base))
                _finish(conn, config, st, run["id"], now, status="failed", detail="stopped at the guard's denial limit")
            else:
                continue
        else:
            # It may have written its exit code between the two checks.
            code = _exit_code(base)
            if code is not None:
                _finish(conn, config, st, run["id"], now, exit_code=code)
            elif run["pid"] and _orphaned_group(run["pid"]):
                # Its retry may start on the same target this pass, so the old group must go first.
                _kill_group(run["pid"], _marker(base))
                _finish(conn, config, st, run["id"], now, status="lost", detail="the wrapper died; its process group was stopped")
            else:
                _finish(conn, config, st, run["id"], now, status="lost", detail="the process is gone and left no exit code")
        report["reaped"].append(run["id"])
    with conn:
        # Restart reconcile: a lock or a running item whose run is not running is left over from a crash.
        conn.execute("delete from target_locks where run_id not in (select id from runs where status='running')")
        conn.execute(
            "update queue set state=case when attempts < max_attempts then 'waiting' else 'failed' end, "
            "wait_reason='lost', finished_at=case when attempts < max_attempts then null else ? end "
            "where state='running' and id not in (select queue_id from runs where status='running')",
            (now,),
        )


def run_base(config: WorkbenchConfig, run: sqlite3.Row) -> Path:
    """Where a run's .out, .err and .exit files live."""
    return runs_dir(config) / (run["run_key"] or str(run["id"]))


def _too_many_denials(config: WorkbenchConfig, run_key: str) -> bool:
    guard = _unattended()
    return guard is not None and guard.run_denials(run_key, config) >= guard.MAX_RUN_DENIALS


def _exit_code(base: Path) -> int | None:
    try:
        return int(Path(f"{base}.exit").read_text().strip())
    except FileNotFoundError:
        return None
    except ValueError:
        return -1


def _marker(base: Path) -> str:
    """What only this run's wrapper has in its argv; the trailing -- keeps runs/1 from matching runs/12."""
    return f"cue exec {base} --"


def _ours(pid: int, marker: str) -> bool:
    """True when pid is alive and is the exec wrapper for this run, so a reused pid is never signalled."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return False
    try:
        args = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return marker in args


def _orphaned_group(pid: int) -> bool:
    """The wrapper is gone but its process group lives on; a pid is not reused while a group with that id exists."""
    if pid in _children:
        _children[pid].poll()
    try:
        os.kill(pid, 0)
        return False
    except ProcessLookupError:
        pass
    except PermissionError:
        return False
    try:
        os.killpg(pid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _kill_group(pid: int, marker: str, grace_s: float = KILL_GRACE_S) -> bool:
    """SIGTERM the run's process group, then SIGKILL whatever is left after grace_s."""
    if not (_ours(pid, marker) or _orphaned_group(pid)):
        return False
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return True
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        if pid in _children:
            _children[pid].poll()
        try:
            os.killpg(pid, 0)
        # macOS answers EPERM for a group whose only member is an unreaped zombie.
        except (ProcessLookupError, PermissionError):
            return True
        time.sleep(0.1)
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # it finished during the grace period
    return True


def _result(base: Path) -> dict[str, Any]:
    """The stream's result event, if any: cost, text and whether it reported an error."""
    path = Path(f"{base}.out")
    found: dict[str, Any] = {"events": 0, "result": None}
    try:
        with open(path, "rb") as handle:
            handle.seek(max(0, path.stat().st_size - 1_000_000))
            lines = handle.read().decode(errors="replace").splitlines()
    except FileNotFoundError:
        return found
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            found["events"] += 1
            if event.get("type") == "result":
                found["result"] = event
    return found


def _tail(base: Path, name: str) -> str:
    try:
        return Path(f"{base}.{name}").read_text(errors="replace")[-OUTPUT_TAIL_CHARS:]
    except FileNotFoundError:
        return ""


def _finish(
    conn: sqlite3.Connection,
    config: WorkbenchConfig,
    st: dict,
    run_id: int,
    now: int,
    *,
    exit_code: int | None = None,
    status: str | None = None,
    detail: str = "",
) -> str:
    """Record how a run ended, release its target, settle its queue item, and alert on what needs a human."""
    run = conn.execute(
        "select r.*, q.cue_id, q.chain_id, q.target, q.attempts, q.max_attempts, c.require_proof, c.kind as cue_kind, c.spec as cue_spec, "
        "c.gh_repo "
        "from runs r join queue q on q.id=r.queue_id left join cues c on c.id=q.cue_id where r.id=?",
        (run_id,),
    ).fetchone()
    base = run_base(config, run)
    found = _result(base)
    result = found["result"] or {}
    if status is None:
        if exit_code == 0 and result.get("is_error"):
            status = "failed"
        elif exit_code == 0:
            status = "ok" if run["mode"] != "headless" or result else "no_report"
        else:
            status = "failed"
    proof, proof_errors, reported_failure = "n/a", None, False
    if run["require_proof"] and status in ("ok", "no_report"):
        proof, proof_errors, reported_failure = _proof(config, run, result)
    if status == "ok" and reported_failure:
        state = "failed"
    elif status == "ok":
        state = "done" if proof in ("n/a", "proof_ok") else "done_unproven"
    elif status == "no_report":
        state = "done_unproven"
    elif status in ("lost", "interrupted") and run["attempts"] < run["max_attempts"]:
        state = "waiting"
    elif status == "failed" and detail.startswith("killed"):
        state = "cancelled"
    else:
        state = "failed"
    text = result.get("result") if isinstance(result.get("result"), str) else ""
    tail = redact(" ".join(part for part in (detail, text or _tail(base, "err")) if part))[-OUTPUT_TAIL_CHARS:]
    cost = result.get("total_cost_usd") if isinstance(result.get("total_cost_usd"), (int, float)) else None
    day = time.strftime("%Y-%m-%d", time.gmtime(now))
    with conn:
        conn.execute(
            "update runs set status=?, exit_code=?, ended_at=?, duration_ms=?, cost_usd=?, output_tail=?, proof=?, "
            "proof_errors=? where id=?",
            (status, exit_code, now, (now - run["started_at"]) * 1000, cost, tail, proof, proof_errors, run_id),
        )
        conn.execute("delete from target_locks where run_id=?", (run_id,))
        conn.execute(
            "update queue set state=?, wait_reason=?, finished_at=? where id=?",
            (state, status if state == "waiting" else None, None if state == "waiting" else now, run["queue_id"]),
        )
        conn.execute(
            "insert into metrics_daily(day, runs, ok, failed, cost_usd) values(?,1,?,?,?) on conflict(day) do update set "
            "runs=runs+1, ok=ok+excluded.ok, failed=failed+excluded.failed, cost_usd=cost_usd+excluded.cost_usd",
            (day, int(status == "ok"), int(status not in ("ok", "no_report")), cost or 0),
        )
    cue = run["cue_id"]
    limit = "time" if status == "timeout" else None
    guard = _unattended() if run["mode"] == "headless" else None
    if guard is not None and result:
        limit = guard.limit_kind(result) or limit
    if guard is not None and limit:
        guard.record_limit(
            limit, run_id=run["run_key"] or str(run_id), session_id=run["session_id"], cue_id=str(cue) if cue else None,
            chain_id=run["chain_id"], detail=detail, config=config,
        )
    if status == "stuck_start":
        _alert(conn, st, f"stuck_start:{cue}", f"cue {cue} run {run_id} showed no sign of life and was stopped: {detail}", now)
    if proof in ("proof_warning", "no_report"):
        _alert(conn, st, f"proof:{cue}", f"cue {cue} run {run_id} finished without proof ({proof_errors})", now)
    if status in ("failed", "timeout") and not detail.startswith("killed"):
        command_alert = run["cue_kind"] == "command" and json.loads(run["cue_spec"]).get("alert")
        if command_alert or _failure_streak(conn, cue):
            _alert(conn, st, f"failing:{cue}", f"cue {cue} keeps failing; last run {run_id}: {status} {tail[:200]}", now)
    return status


def _proof(config: WorkbenchConfig, run: sqlite3.Row, result: dict[str, Any]) -> tuple[str, str | None, bool]:
    """The proof verdict for a finished run, its problems as one string, and whether a record reported failure."""
    if not result:
        return "no_report", "no result event", False
    raw, error = _declared(crew_dir(config) / "proof-commands.json")
    entries = raw.get("commands", raw) if isinstance(raw, dict) else raw
    commands = [
        entry for entry in entries if isinstance(entry, list) and entry and all(isinstance(arg, str) for arg in entry)
    ] if isinstance(entries, list) else []
    text = result.get("result") if isinstance(result.get("result"), str) else ""
    verdict, problems, failed = proofs.check(
        text, run["target"] or "", commands, started_at=run["started_at"], gh_repo=run["gh_repo"]
    )
    if error and verdict != "proof_ok":
        problems.append(error)
    return verdict, "; ".join(problems)[:OUTPUT_TAIL_CHARS] or None, failed


def _failure_streak(conn: sqlite3.Connection, cue_id: int | None) -> bool:
    if cue_id is None:
        return False
    statuses = [
        row[0]
        for row in conn.execute(
            "select r.status from runs r join queue q on q.id=r.queue_id where q.cue_id=? "
            "and r.status not in ('running', 'missed', 'skipped') order by r.id desc limit ?",
            (cue_id, FAILURE_STREAK),
        )
    ]
    return len(statuses) == FAILURE_STREAK and all(status in ("failed", "timeout", "lost", "stuck_start") for status in statuses)


# Alerts -------------------------------------------------------------------------


def _alert(conn: sqlite3.Connection, st: dict, key: str, text: str, now: int) -> bool:
    """Raise an alert unless the same key was raised in the last 6 hours; deliver it and record how that went."""
    if conn.execute("select 1 from alerts where key=? and raised_at > ?", (key, now - ALERT_DEDUPE_S)).fetchall():
        return False
    error = _deliver(st, text)
    with conn:
        conn.execute(
            "insert into alerts(key, text, raised_at, delivered_at, error) values(?,?,?,?,?)",
            (key, text, now, None if error else now, error),
        )
    return True


def _deliver(st: dict, text: str) -> str | None:
    if st["mode"] == "server" and st["alert_argv"]:
        try:
            proc = subprocess.run(st["alert_argv"], input=text, capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            return str(exc)
        return None if proc.returncode == 0 else ((proc.stderr or "").strip()[:200] or f"exit {proc.returncode}")
    return reminders.desktop_notify(text, ALERT_TITLE)


# Upkeep -------------------------------------------------------------------------


def _run_upkeep(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, item: sqlite3.Row, now: int, report: dict) -> None:
    name = item["source_ref"].split(":", 1)[1]
    with conn:
        run_id = conn.execute(
            "insert into runs(queue_id, mode, started_at, status, proof) values(?, 'upkeep', ?, 'running', 'n/a')",
            (item["id"], now),
        ).lastrowid
        conn.execute("update queue set state='running', attempts=attempts+1, ready_at=? where id=?", (now, item["id"]))
    try:
        ok, detail = UPKEEP_TASKS[name](conn, config, st, now)
    except (OSError, sqlite3.Error, KeyError) as exc:
        ok, detail = False, f"{type(exc).__name__}: {exc}"
    with conn:
        conn.execute(
            "update runs set status=?, ended_at=?, duration_ms=?, output_tail=? where id=?",
            ("ok" if ok else "failed", int(time.time()), int((time.time() - now) * 1000), detail[-OUTPUT_TAIL_CHARS:], run_id),
        )
        conn.execute("update queue set state=?, finished_at=? where id=?", ("done" if ok else "failed", now, item["id"]))
    report["upkeep"].append({"task": name, "ok": ok, "detail": detail})


def _upkeep_notify(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int) -> tuple[bool, str]:
    # On a server the asks' reminders go to alert_argv; a laptop uses the desktop notifier.
    deliver = (lambda text: _deliver(st, text)) if st["mode"] == "server" and st["alert_argv"] else None
    result = reminders.notify_due(config, deliver=deliver)
    asked = result.get("asks") or {}
    if result.get("error") == reminders.NO_NOTIFIER and not asked.get("failed"):
        return True, "skipped: " + result["error"]
    return not (result["failed"] or result.get("error") or asked.get("failed")), json.dumps(result)


def _upkeep_gc(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int) -> tuple[bool, str]:
    cut = now - RETENTION_S
    with conn:
        runs = conn.execute("delete from runs where started_at < ? and status != 'running'", (cut,)).rowcount
        runs += conn.execute(
            "delete from runs where id in (select id from (select r.id, r.started_at, r.status, row_number() over "
            "(partition by q.cue_id order by r.id desc) as rank from runs r join queue q on q.id=r.queue_id) "
            "where rank > ? and started_at < ? and status != 'running')",
            (RUNS_KEEP_PER_CUE, now - 86400),
        ).rowcount
        queue = conn.execute(
            f"delete from queue where state in ({','.join('?' * len(FINISHED))}) and finished_at < ?", (*FINISHED, cut)
        ).rowcount
        alerts = conn.execute("delete from alerts where raised_at < ?", (cut,)).rowcount
        conn.execute("delete from metrics_daily where day < ?", (time.strftime("%Y-%m-%d", time.gmtime(now - 365 * 86400)),))
    files = _remove_older(runs_dir(config), cut)
    conn.execute("pragma wal_checkpoint(TRUNCATE)").fetchall()
    return True, f"deleted {runs} runs, {queue} queue items, {alerts} alerts, {files} run files"


def _upkeep_vacuum(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int) -> tuple[bool, str]:
    conn.commit()
    conn.execute("vacuum")
    return True, "vacuumed"


def _upkeep_logs(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int) -> tuple[bool, str]:
    """Rotate each .state/*.log over LOG_MAX_BYTES, keeping LOG_KEEP old copies.

    Copy, then truncate in place: launchd and shell redirects keep the file open, and a rename would leave them
    writing to the .1 copy without bound.
    """
    rotated = []
    for log in sorted(config.workbench_home.glob("*.log")):
        if not log.is_file() or log.is_symlink() or log.stat().st_size <= LOG_MAX_BYTES:
            continue
        for number in range(LOG_KEEP - 1, 0, -1):
            older = Path(f"{log}.{number}")
            if older.exists():
                os.replace(older, f"{log}.{number + 1}")
        shutil.copyfile(log, f"{log}.1")
        os.truncate(log, 0)
        rotated.append(log.name)
    return True, f"rotated {', '.join(rotated)}" if rotated else "nothing to rotate"


def _upkeep_tmp(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int) -> tuple[bool, str]:
    return True, f"removed {_remove_older(config.workbench_home / 'tmp', now - TMP_MAX_AGE_S)} files"


def _upkeep_claims(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int) -> tuple[bool, str]:
    return True, f"purged {ledger.purge_claims(config, now)} claims"


def _remove_older(folder: Path, cutoff: float) -> int:
    """Delete regular files under folder last modified before cutoff; symlinks are never followed."""
    removed = 0
    if not folder.is_dir() or folder.is_symlink():
        return 0
    for root, _dirs, files in os.walk(folder):
        for name in files:
            path = Path(root) / name
            info = path.lstat()
            if path.is_file() and not path.is_symlink() and info.st_mtime < cutoff:
                path.unlink()
                removed += 1
    return removed


UPKEEP_TASKS: dict[str, Callable[[sqlite3.Connection, WorkbenchConfig, dict, int], tuple[bool, str]]] = {
    "notify-due": _upkeep_notify,
    "gc": _upkeep_gc,
    "log-rotation": _upkeep_logs,
    "claim-purge": _upkeep_claims,
    "temp-cleanup": _upkeep_tmp,
    "vacuum": _upkeep_vacuum,
}


# The pass -----------------------------------------------------------------------


class _Lock:
    """fcntl.flock on .state/cue.lock, so only one dispatcher runs; released when the process exits."""

    def __init__(self, config: WorkbenchConfig) -> None:
        config.workbench_home.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(config.workbench_home / "cue.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.fd)
            raise CueError("another cue dispatcher holds .state/cue.lock") from None

    def release(self) -> None:
        os.close(self.fd)


def tick(config: WorkbenchConfig | None = None, now: int | None = None) -> dict[str, Any]:
    """One dispatcher pass under the lock; refused when another dispatcher holds it."""
    config = config or default_config()
    lock = _Lock(config)
    try:
        return _pass(config, now)
    finally:
        lock.release()


def _pass(config: WorkbenchConfig, now: int | None = None) -> dict[str, Any]:
    now = int(time.time()) if now is None else now
    st = settings(config)
    report: dict[str, Any] = {
        "mode": st["mode"], "errors": list(st["errors"]), "fired": [], "missed": [], "started": [], "reaped": [],
        "upkeep": [], "paused": [], "woke": [],
    }
    conn = _open(config)
    try:
        _seed_upkeep(conn, now)
        _sync_commands(conn, config, now, report["errors"])
        _reap(conn, config, st, now, report)
        # Imported here because watches builds on this module.
        from . import watches

        try:
            watches.poll(conn, config, st, now, report)
        except TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported; a watch fault never stops reaping or dispatch
            report["errors"].append(f"watches: {type(exc).__name__}: {exc}")
        try:
            _wake_agent_cues(conn, config, now, report)
        except TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported; an agent cue fault never stops firing or dispatch
            report["errors"].append(f"agent cues: {type(exc).__name__}: {exc}")
        _fire_due(conn, config, st, now, report)
        try:
            _queue_resumes(conn, now, report)
        except TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported; a resume fault never stops dispatch
            report["errors"].append(f"approved resumes: {type(exc).__name__}: {exc}")
        _dispatch(conn, config, st, now, report)
        with conn:
            conn.execute(
                "insert into heartbeat(id, pid, at, mode, summary) values(1,?,?,?,?) on conflict(id) do update set "
                "pid=excluded.pid, at=excluded.at, mode=excluded.mode, summary=excluded.summary",
                (os.getpid(), now, st["mode"], json.dumps({key: len(value) for key, value in report.items() if isinstance(value, list)})),
            )
    finally:
        conn.close()
    return report


def _queue_resumes(conn: sqlite3.Connection, now: int, report: dict) -> None:
    """Queue one resume per approved guard ask whose run has ended; wake_queue_id marks it queued, so never twice.

    Only asks.answer from the bench or the CLI sets approved, so no agent can start this.
    """
    if not conn.execute("select 1 from sqlite_master where name='asks'").fetchall():
        return
    rows = conn.execute(
        "select a.id, r.session_id, q.cue_id, q.target, q.profile, q.prompt, q.prompt_hash, q.priority, q.chain_id, "
        "q.depth, q.refs from asks a join runs r on r.run_key = a.run_id join queue q on q.id = r.queue_id "
        "where a.approval_hash is not null and a.action_json is not null and a.approved = 1 and a.status = 'resolved' "
        "and a.consumed_at is null and a.wake_queue_id is null and r.mode = 'headless' and r.status != 'running' "
        "and r.session_id is not null"
    ).fetchall()
    for row in rows:
        with conn:
            queue_id = conn.execute(
                "insert into queue(cue_id, target, profile, prompt, prompt_hash, priority, not_before, when_json, state, "
                "origin, chain_id, depth, refs, max_attempts, created_at) values(?,?,?,?,?,?,?,?,'waiting','ask',?,?,?,1,?)",
                (row["cue_id"], row["target"], row["profile"], row["prompt"], row["prompt_hash"], row["priority"], now,
                 json.dumps({"ask": row["id"], "resume": row["session_id"]}), row["chain_id"], row["depth"], row["refs"],
                 now),
            ).lastrowid
            conn.execute("update asks set wake_queue_id=? where id=?", (queue_id, row["id"]))
        report["woke"].append(f"ask {row['id']}")


def _wake_agent_cues(conn: sqlite3.Connection, config: WorkbenchConfig, now: int, report: dict) -> None:
    """Release agent cues whose ask was answered and fire when cues whose condition holds."""
    from . import selfcue

    selfcue.wake(conn, config, now, report)


def run_loop(config: WorkbenchConfig | None = None, max_passes: int | None = None) -> int:
    """Server mode: hold the lock and pass at least every TICK_MAX_S until SIGTERM, then let runs wind down."""
    config = config or default_config()
    require_server(config, "cue run")
    lock = _Lock(config)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    passes = 0
    try:
        while not stop.is_set():
            report = _pass(config)
            if any(report[key] for key in ("errors", "fired", "missed", "started", "reaped")):
                print(json.dumps(report, sort_keys=True), flush=True)
            try:
                crew = _crewhost().tick(config)
            except TimeoutError:
                raise
            except (sqlite3.Error, OSError, CueError) as exc:
                crew = {"delivered": [], "restarted": [], "errors": [f"crew pass: {exc}"]}
            if any(crew.get(key) for key in ("delivered", "restarted", "started", "errors")):
                print(json.dumps({"crew": crew}, sort_keys=True), flush=True)
            passes += 1
            if max_passes is not None and passes >= max_passes:
                break
            stop.wait(_sleep_for(config))
        if stop.is_set():
            print(json.dumps({"shutdown": _crewhost().shutdown(config)}, sort_keys=True), flush=True)
    finally:
        lock.release()
    return 0


def _crewhost() -> Any:
    return importlib.import_module("agent_workbench.crewhost")


def _sleep_for(config: WorkbenchConfig) -> float:
    conn = _open(config)
    try:
        upcoming = conn.execute("select min(next_fire_at) from cues where enabled=1 and next_fire_at is not null").fetchall()[0][0]
    finally:
        conn.close()
    if upcoming is None:
        return TICK_MAX_S
    return max(1.0, min(TICK_MAX_S, upcoming - time.time()))


# Kill switch --------------------------------------------------------------------


def _scope(config: WorkbenchConfig, member: str | None, chain: str | None) -> str:
    if member:
        require_server(config, "pause --member")
        return f"member:{member}"
    return f"chain:{chain}" if chain else "all"


def pause(
    config: WorkbenchConfig, member: str | None = None, chain: str | None = None, hard: bool = False, set_by: str = "cli"
) -> dict[str, Any]:
    """Stop new starts for a scope, in the PAUSED file and the control table; --hard also stops running groups."""
    scope = _scope(config, member, chain)
    now = int(time.time())
    write_declared(_paused_file(config), {"scopes": sorted(_file_scopes(config) | {scope}), "set_by": set_by, "set_at": now})
    conn = _open(config)
    try:
        with conn:
            conn.execute(
                "insert into control(key, value, set_by, set_at) values(?, '1', ?, ?) "
                "on conflict(key) do update set set_by=excluded.set_by, set_at=excluded.set_at",
                (f"pause:{scope}", set_by, now),
            )
        killed = _kill_running(conn, config, now, scope, "killed by pause --hard") if hard else []
    finally:
        conn.close()
    return {"paused": scope, "killed": killed}


def resume(config: WorkbenchConfig, member: str | None = None, chain: str | None = None) -> dict[str, Any]:
    scope = _scope(config, member, chain)
    path = _paused_file(config)
    listed = _file_scopes(config)
    listed.discard(scope)
    if listed:
        write_declared(path, {"scopes": sorted(listed), "set_by": "cli", "set_at": int(time.time())})
    elif path.exists():
        path.unlink()
    conn = _open(config)
    try:
        with conn:
            conn.execute("delete from control where key=?", (f"pause:{scope}",))
    finally:
        conn.close()
    return {"resumed": scope, "still_paused": sorted(listed)}


def _kill_running(conn: sqlite3.Connection, config: WorkbenchConfig, now: int, scope: str, why: str, where: str = "", params: tuple = ()) -> list[int]:
    query = "select r.* from runs r join queue q on q.id=r.queue_id where r.status='running' and r.mode != 'upkeep'"
    if scope.startswith("chain:"):
        query, params = query + " and q.chain_id=?", (scope[6:],)
    elif scope.startswith("member:"):
        query, params = query + " and q.origin=?", (scope[7:],)
    elif where:
        query += where
    killed = []
    st = settings(config)
    for run in conn.execute(query, params).fetchall():
        if run["pid"]:
            _kill_group(run["pid"], _marker(run_base(config, run)))
        _finish(conn, config, st, run["id"], now, status="failed", detail=why)
        killed.append(run["id"])
    return killed


def kill(config: WorkbenchConfig, item_id: int | None = None, cue_id: int | None = None) -> dict[str, Any]:
    """Cancel one queue item, or disable a cue and cancel its items; running ones have their process group stopped."""
    now = int(time.time())
    conn = _open(config)
    try:
        if cue_id is not None:
            cue = conn.execute("select kind from cues where id=?", (cue_id,)).fetchone()
            if cue is None:
                raise CueError(f"no cue {cue_id}")
            if cue["kind"] in ("upkeep", "command"):
                raise CueError(f"cue {cue_id} is {cue['kind']}; " + ("built in" if cue["kind"] == "upkeep" else "edit commands.json"))
            with conn:
                conn.execute("update cues set enabled=0, cancelled_at=? where id=?", (now, cue_id))
            where, params = " and q.cue_id=?", (cue_id,)
        else:
            if not conn.execute("select 1 from queue where id=?", (item_id,)).fetchall():
                raise CueError(f"no queue item {item_id}")
            where, params = " and q.id=?", (item_id,)
        killed = _kill_running(conn, config, now, "", "killed by cue kill", where, params)
        with conn:
            cancelled = conn.execute(
                f"update queue set state='cancelled', finished_at=? where state in ('waiting', 'ready') and "
                f"{'cue_id' if cue_id is not None else 'id'}=?",
                (now, params[0]),
            ).rowcount
    finally:
        conn.close()
    return {"killed_runs": killed, "cancelled_items": cancelled + len(killed)}


# Dead-man and OS scheduler ------------------------------------------------------


def deadman(config: WorkbenchConfig | None = None, restart: bool = False, now: int | None = None) -> dict[str, Any]:
    """Alert when the server loop's heartbeat is over HEARTBEAT_STALE_S old; with restart, kill it for the supervisor."""
    config = config or default_config()
    st = require_server(config, "cue deadman")
    now = int(time.time()) if now is None else now
    conn = _open(config)
    try:
        beat = conn.execute("select pid, at from heartbeat where id=1").fetchone()
        age = None if beat is None else now - beat["at"]
        if age is not None and age <= HEARTBEAT_STALE_S:
            return {"ok": True, "age_s": age}
        text = "the cue dispatcher has never ticked" if beat is None else f"the cue dispatcher last ticked {age}s ago"
        alerted = _alert(conn, st, "deadman", text, now)
    finally:
        conn.close()
    killed = False
    if restart and beat is not None and _is_loop(beat["pid"]):
        # SIGKILL, because a stopped process holds SIGTERM until it is continued.
        os.kill(beat["pid"], signal.SIGKILL)
        killed = True
    return {"ok": False, "age_s": age, "alerted": alerted, "killed": killed}


def _is_loop(pid: int) -> bool:
    """The pid is a `run_cli.py cue run` process: its argv ends there, so `cue runs` does not match."""
    try:
        os.kill(pid, 0)
        args = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout
    except (ProcessLookupError, PermissionError, OSError, subprocess.SubprocessError):
        return False
    return args.rstrip().endswith("run_cli.py cue run")


def _installer() -> Any:
    path = CLONE_ROOT / "harness" / "install_notify.py"
    spec = importlib.util.spec_from_file_location("install_notify", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def os_diff(config: WorkbenchConfig | None = None, apply: bool = False, home: Path | None = None, system: str | None = None, **kwargs: Any) -> dict[str, Any]:
    """Compare the OS scheduler with os-entries.json; writes only with apply."""
    import platform

    config = config or default_config()
    installer = _installer()
    home, system = home or Path.home(), system or platform.system()
    raw, _error = _declared(crew_dir(config) / "commands.json")
    entries = raw.get("commands", raw) if isinstance(raw, dict) else raw
    commands = [entry["argv"] for entry in entries or [] if isinstance(entry, dict) and isinstance(entry.get("argv"), list)]
    report = installer.diff(home, system, commands=commands, **kwargs)
    if apply:
        report["applied"] = installer.apply(home, system, **kwargs)
    return report


def timer_health(config: WorkbenchConfig | None = None, now: int | None = None) -> str | None:
    """Why the installed local timer looks stopped, or None; for doctor. Read-only."""
    config = config or default_config()
    entries, _error = _declared(crew_dir(config) / "os-entries.json")
    if not isinstance(entries, dict) or entries.get("mode") != "local":
        return None
    now = int(time.time()) if now is None else now
    conn = _read(config)
    if conn is None:
        return "the cue timer is installed but the dispatcher has never ticked"
    try:
        beat = conn.execute("select at from heartbeat where id=1").fetchall()
    except sqlite3.OperationalError:
        beat = []
    finally:
        conn.close()
    if not beat:
        return "the cue timer is installed but the dispatcher has never ticked"
    age = now - beat[0][0]
    return f"the cue timer has not fired for {age // 60} minutes" if age > LOCAL_TIMER_STALE_S else None


# Read functions (bench, CLI) ----------------------------------------------------


def list_cues(config: WorkbenchConfig | None = None) -> dict[str, Any]:
    config = config or default_config()
    conn = _read(config)
    if conn is None:
        return {"available": False, "reason": "no crew.sqlite yet; the dispatcher has never run", "items": []}
    try:
        rows = [dict(row) for row in conn.execute("select * from cues where cancelled_at is null order by id")]
    finally:
        conn.close()
    for row in rows:
        row["prompt"] = redact(row["prompt"]) if row["prompt"] else row["prompt"]
    return {"available": True, "items": rows}


def queue_view(config: WorkbenchConfig | None = None, include_finished: bool = False, limit: int = 100) -> dict[str, Any]:
    config = config or default_config()
    conn = _read(config)
    if conn is None:
        return {"available": False, "reason": "no crew.sqlite yet; the dispatcher has never run", "items": []}
    finished = "" if include_finished else f"where state not in ({','.join('?' * len(FINISHED))}) "
    try:
        rows = [
            dict(row)
            for row in conn.execute(
                "select id, cue_id, fire_at, target, profile, priority, not_before, depends_on, state, wait_reason, origin, "
                f"chain_id, attempts, max_attempts, created_at, ready_at, finished_at from queue {finished}"
                "order by id desc limit ?",
                (*(() if include_finished else FINISHED), limit),
            )
        ]
    finally:
        conn.close()
    return {"available": True, "items": rows}


def list_runs(config: WorkbenchConfig | None = None, cue_id: int | None = None, limit: int = 50) -> dict[str, Any]:
    config = config or default_config()
    conn = _read(config)
    if conn is None:
        return {"available": False, "reason": "no crew.sqlite yet; the dispatcher has never run", "items": []}
    where = "where q.cue_id=? " if cue_id is not None else ""
    try:
        rows = [
            dict(row)
            for row in conn.execute(
                "select r.*, q.cue_id from runs r left join queue q on q.id=r.queue_id "
                f"{where}order by r.id desc limit ?",
                (*((cue_id,) if cue_id is not None else ()), limit),
            )
        ]
    finally:
        conn.close()
    return {"available": True, "items": rows}
