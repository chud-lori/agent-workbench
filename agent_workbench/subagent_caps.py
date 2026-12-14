"""Subagent spawn caps for unattended runs: per run, and per profile per hour and per day.

crew-guard.sh calls spawn_check on every Agent call in a cue run. The limits are the profile's
subagents_per_run, subagents_per_hour and subagents_per_day; the counts live in the ledger's guard_counters.
"""

from __future__ import annotations

import time

from . import unattended
from .config import WorkbenchConfig, default_config

RULE = "cap:subagents"
WINDOWS = (("subagents_per_hour", "hour", 3600), ("subagents_per_day", "day", 86400))


def spawn_check(run_id: str, profile_name: str, config: WorkbenchConfig | None = None) -> str | None:
    """Count one subagent spawn and return None, or return why it is refused; a refused spawn is not counted.

    Raises ValueError when the profile cannot be loaded, which the hook turns into a deny.
    """
    config = config or default_config()
    if not run_id:
        raise ValueError("no run id to count subagents against")
    profile = unattended.load_profile(profile_name, config)
    limits = [(run_id, "subagent", None, profile["subagents_per_run"], "this run")]
    limits += [
        (f"profile:{profile_name}", f"subagent:{span}", window, profile[field], f"profile {profile_name} this {span}")
        for field, span, window in WINDOWS
    ]
    now = time.time()
    conn = unattended._ledger(config)
    try:
        conn.execute("begin immediate")
        counted = []
        for scope, key, window, cap, label in limits:
            rows = conn.execute(
                "select window_start, count from guard_counters where scope=? and key=?", (scope, key)
            ).fetchall()
            live = bool(rows) and (window is None or now - rows[0][0] < window)
            count = rows[0][1] if live else 0
            if count >= cap:
                conn.rollback()
                return f"{label} has used {count} of its {cap} subagent spawns"
            counted.append((scope, key, rows[0][0] if live else now, count + 1))
        conn.executemany(
            "insert or replace into guard_counters(scope, key, window_start, count) values(?,?,?,?)", counted
        )
        conn.commit()
        return None
    finally:
        conn.close()
