"""Read side of guard telemetry: which guard rules fire, and which sessions run stale or unguarded hooks."""

from __future__ import annotations

import importlib.util
import os
import time
from pathlib import Path
from types import ModuleType
from typing import Any

from .config import CLONE_ROOT, WorkbenchConfig, default_config
from .graph import connect_readonly
from .ledger import ledger_path

WINDOW_SECONDS = 7 * 86400
DAY_SECONDS = 86400
DECISIONS = ("deny", "ask", "warn", "log")


def _guard_log() -> ModuleType:
    """The hooks' own helper, so the report hashes and labels exactly as the hooks do."""
    path = CLONE_ROOT / "harness" / "hooks" / "lib" / "guard_log.py"
    spec = importlib.util.spec_from_file_location("guard_log", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def pattern_labels(path: Path, guard_log: ModuleType) -> dict[str, str]:
    """pattern:<sha8> -> the nearest comment line above that pattern in the patterns file."""
    labels: dict[str, str] = {}
    label = ""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return labels
    for raw in lines:
        line = raw.strip()
        if line.startswith("#"):
            label = line.lstrip("#").strip()
        elif line:
            labels[guard_log.pattern_rule(line)] = label or line
    return labels


def guard_report(config: WorkbenchConfig | None = None, now: float | None = None) -> dict[str, Any]:
    """Per-rule deny/ask/warn counts for 24 h and 7 d, telemetry gaps, and sessions with stale, drifting or no registration."""
    config = config or default_config()
    now = time.time() if now is None else now
    path = ledger_path(config)
    if not path.exists():
        return {"available": False, "reason": "no ledger yet"}
    guard_log = _guard_log()
    stamp = lambda epoch: time.strftime(guard_log.STAMP, time.gmtime(epoch))  # noqa: E731
    week, day = stamp(now - WINDOW_SECONDS), stamp(now - DAY_SECONDS)
    conn = connect_readonly(path)
    try:
        tables = {row[0] for row in conn.execute("select name from sqlite_master where type='table'")}
        rules: list[dict[str, Any]] = []
        drift: list[dict[str, Any]] = []
        if "guard_events" in tables:
            sums = ", ".join(
                f"sum(decision='{d}' and ts >= :day), sum(decision='{d}')" for d in DECISIONS
            )
            for row in conn.execute(
                f"select rule, {sums}, max(ts), session_id from guard_events where ts >= :week "
                "group by rule order by max(ts) desc",
                {"day": day, "week": week},
            ):
                entry: dict[str, Any] = {"rule": row[0]}
                for i, decision in enumerate(DECISIONS):
                    entry[f"{decision}_24h"], entry[f"{decision}_7d"] = row[1 + 2 * i], row[2 + 2 * i]
                entry["last_fired"], entry["last_session"] = row[-2], row[-1]
                rules.append(entry)
            start_fp = "union select session_id, fp_live from session_fingerprints " if "session_fingerprints" in tables else ""
            drift = [
                {"session_id": sid, "fingerprints": count}
                for sid, count in conn.execute(
                    "select session_id, count(distinct fp_live) from ("
                    "select session_id, fp_live from guard_events where ts >= ? and session_id is not null "
                    f"{start_fp}) group by session_id having count(distinct fp_live) > 1",
                    (week,),
                )
            ]
        current_start = guard_log.fp_start(config.claude_home)
        stale = []
        if "session_fingerprints" in tables:
            stale = [
                {"session_id": sid, "recorded_at": recorded}
                for sid, recorded in conn.execute(
                    "select session_id, recorded_at from session_fingerprints "
                    "where recorded_at >= ? and fp_start != ? order by recorded_at desc",
                    (week, current_start),
                )
            ]
        unguarded = _unguarded(conn, tables, week)
    finally:
        conn.close()

    if unguarded:
        rules.append({
            "rule": "unguarded:bare",
            **{f"{d}_{w}": 0 for d in DECISIONS for w in ("24h", "7d")},
            "warn_24h": sum(1 for item in unguarded if item["first_seen"] >= day),
            "warn_7d": len(unguarded),
            "last_fired": max(item["first_seen"] for item in unguarded),
            "last_session": max(unguarded, key=lambda item: item["first_seen"])["session_id"],
        })
    patterns = os.environ.get("AGENT_WORKBENCH_GUARD_PATTERNS")
    labels = pattern_labels(Path(patterns).expanduser() if patterns else config.workbench_home / "guard-patterns.txt", guard_log)
    for entry in rules:
        entry["label"] = labels.get(entry["rule"], "")
    try:
        gaps = int((config.workbench_home / guard_log.GAPS_FILE).read_text().strip() or 0)
    except FileNotFoundError:
        gaps = 0
    return {
        "rules": rules,
        "telemetry_gaps": gaps,
        "stale_sessions": stale,
        "live_drift": drift,
        "unguarded": unguarded,
        "fp_start": current_start,
    }


def _unguarded(conn: Any, tables: set[str], since: str) -> list[dict[str, Any]]:
    """Sessions that fired guard events or claimed files but never registered at SessionStart."""
    seen = [
        f"select session_id, min({column}) as first from {table} where {column} >= :since group by session_id"
        for table, column in (("guard_events", "ts"), ("claims", "claimed_at"))
        if table in tables
    ]
    if not seen:
        return []
    registered = [
        f"select session_id from {table}" for table in ("sessions", "session_fingerprints") if table in tables
    ]
    exclude = f"and session_id not in ({' union '.join(registered)}) " if registered else ""
    rows = conn.execute(
        f"select session_id, min(first) from ({' union all '.join(seen)}) where session_id is not null {exclude}"
        "group by session_id order by min(first) desc",
        {"since": since},
    ).fetchall()
    return [{"session_id": sid, "first_seen": first} for sid, first in rows]
