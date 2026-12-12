"""Cues an agent sets for itself: cue_set and queue_add under their caps, the start primitive, and run reports.

Nothing here launches a process. Every run starts through cues.tick, so the dispatcher's guard, profile,
lock, capacity and budget checks apply to it. Asks and watches fire their cues through release_cue and
fire_when, which carry chain depth from the run that caused them.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from . import cues
from .brain import due_label, parse_due
from .config import WorkbenchConfig, default_config
from .redaction import redact

CHAIN_PER_DAY = 10
PER_HOUR = 20
MAX_OPEN = 50
MIN_INTERVAL_S = 900
TRUSTS = ("internal", "allowlisted", "external")
WHEN = ("after", "ask", "watch", "before_event")
EXTERNAL_PROFILE = "external"
RUNSPEC = ("cwd", "prompt", "prompt_path", "profile", "started_by", "priority", "host", "member", "permission_mode", "bare")
RUN_ENV = cues.RUN_ENV["run_id"]
CHAIN_ENV = cues.RUN_ENV["chain_id"]
DEPTH_ENV = cues.RUN_ENV["depth"]
SUBAGENT_TOOLS = ("Agent", "Task")
CueError = cues.CueError


# Who is asking ------------------------------------------------------------------


def caller(conn: sqlite3.Connection | None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """The calling agent: a cue run, known by its run id, or an interactive session, with its chain and depth."""
    env = dict(os.environ) if env is None else env
    run_id = env.get(RUN_ENV) or ""
    depth = env.get(DEPTH_ENV) or ""
    who: dict[str, Any] = {
        "created_by": f"run:{run_id}" if run_id else "agent", "queue_id": None, "target": None, "profile": None,
        "chain_id": env.get(CHAIN_ENV) or None, "depth": int(depth) if depth.isdigit() else None,
    }
    if run_id and conn is not None:
        rows = conn.execute(
            "select q.id, q.chain_id, q.depth, q.target, q.profile from runs r join queue q on q.id=r.queue_id "
            f"where {_run_column(conn)}=?",
            (run_id,),
        ).fetchall()
        if rows:
            row = rows[0]
            who.update(queue_id=row["id"], target=row["target"], profile=row["profile"], chain_id=row["chain_id"] or who["chain_id"])
            who["depth"] = max(row["depth"], who["depth"] or 0)
    return who


def _run_column(conn: sqlite3.Connection) -> str:
    """How a run is named in its environment: its run_key where the store has one, else its row id."""
    return "r.run_key" if "run_key" in {row[1] for row in conn.execute("pragma table_info(runs)")} else "r.id"


def _child(conn: sqlite3.Connection, who: dict[str, Any]) -> tuple[str, int]:
    """The chain and depth of an item this caller creates; a run's own item joins the chain it starts."""
    if who["depth"] is None:
        return uuid.uuid4().hex[:12], 0
    chain = who["chain_id"] or uuid.uuid4().hex[:12]
    if who["queue_id"] is not None and not who["chain_id"]:
        conn.execute("update queue set chain_id=? where id=? and chain_id is null", (chain, who["queue_id"]))
        who["chain_id"] = chain
    return chain, who["depth"] + 1


def _admit(
    conn: sqlite3.Connection, who: dict[str, Any] | None, chain: str, depth: int, target: str, prompt_hash: str, now: int,
    cue_id: int | None = None,
) -> None:
    """Raise CueError for anything past a cap: depth, chain size, a repeat in the chain, rate, open cues."""
    if depth > cues.MAX_CHAIN_DEPTH:
        raise CueError(f"chain depth {depth} is over the limit of {cues.MAX_CHAIN_DEPTH}")
    day = now - 86400
    in_chain = conn.execute(
        "select (select count(*) from queue where chain_id=? and created_at>=?) + (select count(*) from cues c "
        "where c.chain_id=? and c.created_at>=? and not exists(select 1 from queue q where q.cue_id=c.id))",
        (chain, day, chain, day),
    ).fetchall()[0][0]
    if in_chain >= CHAIN_PER_DAY:
        raise CueError(f"chain {chain} already has {in_chain} items in 24 hours; the limit is {CHAIN_PER_DAY}")
    repeat = conn.execute(
        "select 1 from queue where chain_id=? and target=? and prompt_hash=? union all "
        "select 1 from cues where chain_id=? and target=? and prompt_hash=? and id != ?",
        (chain, target, prompt_hash, chain, target, prompt_hash, cue_id or 0),
    ).fetchall()
    if repeat:
        raise CueError(f"chain {chain} already ran this prompt on {target}; a repeat would loop")
    if who is None:
        return
    recent = conn.execute(
        "select count(*) from cues where created_by=? and created_at>=?", (who["created_by"], now - 3600)
    ).fetchall()[0][0]
    if recent >= PER_HOUR:
        raise CueError(f"{who['created_by']} set {recent} cues in the last hour; the limit is {PER_HOUR}")
    finished = ",".join("?" * len(cues.FINISHED))
    open_cues = conn.execute(
        "select count(*) from cues c where c.created_by=? and c.cancelled_at is null and ("
        "(c.kind='time' and c.next_fire_at is not null) or c.kind='when' or (c.kind='queue' and (c.enabled=0 or exists("
        f"select 1 from queue q where q.cue_id=c.id and q.state not in ({finished})))))",
        (who["created_by"], *cues.FINISHED),
    ).fetchall()[0][0]
    if open_cues >= MAX_OPEN:
        raise CueError(f"{who['created_by']} has {open_cues} open cues; the limit is {MAX_OPEN}")


# Profiles and targets -------------------------------------------------------------


def _profile(config: WorkbenchConfig, who: dict[str, Any], name: str | None) -> tuple[str, dict[str, Any]]:
    """The profile a new item runs under; a run may only cue its own profile, never a wider one."""
    guard = cues._unattended()
    if guard is None:
        raise CueError(cues.GUARD_MISSING)
    name = name or who["profile"] or "default"
    if who["profile"] and name != who["profile"]:
        raise CueError(f"a run on profile {who['profile']!r} may only cue that profile, not {name!r}")
    try:
        return name, guard.load_profile(name, config)
    except ValueError as exc:
        raise CueError(str(exc)) from None


def _target(target: str, profile: dict[str, Any], who: dict[str, Any]) -> str:
    """The real folder, if the profile's may_target (plus the calling run's own folder) allows it."""
    folder = Path(target or "").expanduser()
    if not target or not folder.is_dir():
        raise CueError(f"target {target!r} is not a folder")
    real = os.path.realpath(folder)
    declared = [os.path.realpath(Path(item).expanduser()) for item in profile.get("may_target", [])]
    allowed = declared + ([who["target"]] if who["target"] else [])
    # An interactive session has a human at it; only a declared list narrows where it may cue.
    if not allowed:
        return real
    if any(real == base or real.startswith(base + os.sep) for base in allowed):
        return real
    raise CueError(f"target {real} is outside what this profile may target")


def _trust(trust: str, who: dict[str, Any]) -> str:
    if trust not in TRUSTS:
        raise CueError(f"source_trust is one of {', '.join(TRUSTS)}")
    return "external" if who["profile"] == EXTERNAL_PROFILE else trust


# Setting cues ---------------------------------------------------------------------


def cue_set(
    config: WorkbenchConfig | None,
    target: str,
    prompt: str,
    *,
    at: str | int | None = None,
    cron: str | None = None,
    every: int | None = None,
    when: dict[str, Any] | None = None,
    tz: str | None = None,
    profile: str | None = None,
    priority: int = 0,
    require_proof: bool = True,
    budget_usd: float | None = None,
    expires_at: str | int | None = None,
    refs: list[str] | None = None,
    reason: str | None = None,
    source_ref: str | None = None,
    source_trust: str = "internal",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """An agent's cue: exactly one of at, cron, every or when. Returns its id and the resolved local fire time."""
    config = config or default_config()
    given = {key: value for key, value in (("at", at), ("cron", cron), ("every", every), ("when", when)) if value is not None}
    if len(given) != 1:
        raise CueError("a cue needs exactly one of at, cron, every or when")
    (key, value), = given.items()
    now = int(time.time())
    expires = _epoch(expires_at, "expires_at")
    if key == "when":
        return _set_when(config, target, prompt, value, profile=profile, priority=priority, require_proof=require_proof,
                         budget_usd=budget_usd, expires=expires, refs=refs, reason=reason, source_ref=source_ref,
                         source_trust=source_trust, env=env, now=now)
    try:
        schedule = cues.schedule_from({key: value})
    except ValueError as exc:
        raise CueError(str(exc)) from None
    cues._zone(tz)
    if _min_gap(schedule, tz, now) < MIN_INTERVAL_S:
        raise CueError(f"a repeating cue fires at most every {MIN_INTERVAL_S // 60} minutes")
    first = cues.next_fire(schedule, now - 1, tz, now)
    if first is None:
        raise CueError("that time has already passed")
    if expires is not None and expires <= first:
        raise CueError("the cue would expire before it first fires")
    row = _create(
        config, "time", json.dumps(schedule), target, prompt, profile, env, now, tz=tz, next_fire_at=first,
        priority=priority, require_proof=require_proof, budget_usd=budget_usd, expires=expires, refs=refs, reason=reason,
        source_ref=source_ref, source_trust=source_trust,
    )
    return {**row, "next_fire_local": due_label(first)}


def queue_add(
    config: WorkbenchConfig | None,
    target: str,
    prompt: str,
    *,
    depends_on: list[int] | None = None,
    not_before: str | int | None = None,
    priority: int = 0,
    refs: list[str] | None = None,
    profile: str | None = None,
    require_proof: bool = True,
    reason: str | None = None,
    source_ref: str | None = None,
    source_trust: str = "internal",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A one-shot queue item, held until its dependencies are done and not_before has passed."""
    config = config or default_config()
    now = int(time.time())
    spec = {"depends_on": _ids(depends_on or [], "depends_on"), "not_before": _epoch(not_before, "not_before")}
    row = _create(
        config, "queue", json.dumps(spec), target, prompt, profile, env, now, priority=priority,
        require_proof=require_proof, refs=refs, reason=reason, source_ref=source_ref, source_trust=source_trust,
    )
    if spec["not_before"]:
        row["not_before_local"] = due_label(spec["not_before"])
    return row


def _set_when(config: WorkbenchConfig, target: str, prompt: str, when: Any, *, now: int, **kwargs: Any) -> dict[str, Any]:
    if not isinstance(when, dict) or len(when) - ("minutes" in when) != 1 or not set(when) & set(WHEN):
        raise CueError(f"when is one of {', '.join(json.dumps({kind: '...'}) for kind in WHEN)}")
    if "after" in when:
        return queue_add(
            config, target, prompt, depends_on=[when["after"]], priority=kwargs["priority"], refs=kwargs["refs"],
            profile=kwargs["profile"], require_proof=kwargs["require_proof"], reason=kwargs["reason"],
            source_ref=kwargs["source_ref"], source_trust=kwargs["source_trust"], env=kwargs["env"],
        )
    if "before_event" in when and (not str(when["before_event"]).startswith("cal:") or not isinstance(when.get("minutes"), int)):
        raise CueError('before_event takes "cal:<id>" and a whole number of minutes')
    if "ask" in when or "watch" in when:
        _ids([when.get("ask", when.get("watch"))], "when")
    refs = list(kwargs["refs"] or []) + ([when["before_event"]] if "before_event" in when else [])
    return _create(
        config, "when", json.dumps({"when": when}), target, prompt, kwargs["profile"], kwargs["env"], now,
        priority=kwargs["priority"], require_proof=kwargs["require_proof"], budget_usd=kwargs["budget_usd"],
        expires=kwargs["expires"], refs=refs, reason=kwargs["reason"], source_ref=kwargs["source_ref"],
        source_trust=kwargs["source_trust"],
    )


def _create(
    config: WorkbenchConfig, kind: str, spec: str, target: str, prompt: str, profile: str | None,
    env: dict[str, str] | None, now: int, *, tz: str | None = None, next_fire_at: int | None = None, priority: int = 0,
    require_proof: bool = True, budget_usd: float | None = None, expires: int | None = None,
    refs: list[str] | None = None, reason: str | None = None, source_ref: str | None = None, source_trust: str = "internal",
) -> dict[str, Any]:
    """Check every cap and insert the cue in one write transaction; an external source holds it behind an ask."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise CueError("the prompt is empty")
    if not isinstance(priority, int) or isinstance(priority, bool):
        raise CueError("priority is a whole number")
    if refs is not None and not (isinstance(refs, list) and all(isinstance(ref, str) for ref in refs)):
        raise CueError("refs is a list of strings")
    conn = cues._open(config)
    try:
        conn.execute("begin immediate")
        who = caller(conn, env)
        name, loaded = _profile(config, who, profile)
        folder = _target(target, loaded, who)
        trust = _trust(source_trust, who)
        prompt_hash = cues._hash(prompt)
        chain, depth = _child(conn, who)
        _admit(conn, who, chain, depth, folder, prompt_hash, now)
        held = trust == "external"
        try:
            cue_id = conn.execute(
                "insert into cues(kind, spec, tz, target, profile, prompt, prompt_hash, next_fire_at, catchup, max_late_s, "
                "priority, require_proof, budget_usd, created_by, created_by_kind, reason, source_ref, source_trust, "
                "chain_id, depth, refs, expires_at, enabled, created_at) "
                "values(?,?,?,?,?,?,?,?,'skip',?,?,?,?,?,'agent',?,?,?,?,?,?,?,?,?)",
                (
                    kind, spec, tz, folder, name, prompt, prompt_hash, next_fire_at, cues.DEFAULT_MAX_LATE_S, priority,
                    int(require_proof), budget_usd, who["created_by"], reason, source_ref, trust, chain, depth,
                    json.dumps(refs or []), expires, int(not held), now,
                ),
            ).lastrowid
        except sqlite3.IntegrityError:
            raise CueError(f"a cue with source_ref {source_ref!r} already exists") from None
        result: dict[str, Any] = {"cue_id": cue_id, "chain_id": chain, "depth": depth, "status": "scheduled"}
        if held:
            result.update(status="held", ask_id=_hold(config, conn, cue_id, prompt, reason, chain, who))
        elif kind == "queue":
            result.update(queue_id=_enqueue(conn, cue_id, now), status="waiting")
        conn.commit()
        return result
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _hold(
    config: WorkbenchConfig, conn: sqlite3.Connection, cue_id: int, prompt: str, reason: str | None, chain: str,
    who: dict[str, Any],
) -> int:
    """File the ask that an external-source cue waits on; with no answer it never runs."""
    guard = cues._unattended()
    action = {"tool": "cue", "cue_id": cue_id, "prompt_sha256": cues._hash(prompt)}
    ask_id = guard.file_ask(
        f"Run cue {cue_id}, set from an external source? {redact(prompt)[:300]}",
        "Content from outside the allowlist asked for this run, so whoever wrote it would be scheduling your agent.",
        "skip", guard.approval_hash(action), action=action, source="cue",
        run_id=who["created_by"][4:] if who["created_by"].startswith("run:") else None,
        cue_id=str(cue_id), chain_id=chain, config=config,
    )
    refs = json.loads(conn.execute("select refs from cues where id=?", (cue_id,)).fetchall()[0][0] or "[]")
    conn.execute("update cues set refs=? where id=?", (json.dumps([*refs, f"ask:{ask_id}"]), cue_id))
    return ask_id


def _enqueue(conn: sqlite3.Connection, cue_id: int, now: int, chain: str | None = None, depth: int | None = None) -> int | None:
    """A queue item for a queue or when cue; None when one was already made for this cue this second."""
    cue = conn.execute("select * from cues where id=?", (cue_id,)).fetchall()[0]
    spec = json.loads(cue["spec"]) if cue["kind"] == "queue" else {}
    inserted = conn.execute(
        "insert into queue(cue_id, fire_at, target, profile, prompt, prompt_hash, priority, not_before, depends_on, state, "
        "origin, chain_id, depth, refs, max_attempts, created_at) values(?,?,?,?,?,?,?,?,?,'waiting','agent',?,?,?,?,?) "
        "on conflict(cue_id, fire_at) do nothing",
        (
            cue_id, now, cue["target"], cue["profile"], cue["prompt"], cue["prompt_hash"], cue["priority"],
            spec.get("not_before") or now, json.dumps(spec.get("depends_on", [])), chain or cue["chain_id"],
            cue["depth"] if depth is None else depth, cue["refs"], cues.DEFAULT_MAX_ATTEMPTS, now,
        ),
    )
    return inserted.lastrowid if inserted.rowcount else None


def _min_gap(schedule: dict[str, Any], tz: str | None, now: int) -> int:
    if "every" in schedule:
        return schedule["every"]
    if "at" in schedule:
        return MIN_INTERVAL_S
    fires = [cues.next_fire(schedule, now, tz, now)]
    for _ in range(48):
        fires.append(cues.next_fire(schedule, fires[-1], tz, now))
    return min(later - earlier for earlier, later in zip(fires, fires[1:]))


def _epoch(value: str | int | None, name: str) -> int | None:
    if value is None or (isinstance(value, int) and not isinstance(value, bool)):
        return value
    try:
        return parse_due(str(value))
    except ValueError as exc:
        raise CueError(f"{name}: {exc}") from None


def _ids(values: list[Any], name: str) -> list[int]:
    if not isinstance(values, list) or not all(isinstance(v, int) and not isinstance(v, bool) and v > 0 for v in values):
        raise CueError(f"{name} takes queue item or ask ids, whole numbers")
    return values


# Hook points for asks and watches ------------------------------------------------------


def release_cue(config: WorkbenchConfig | None, cue_id: int, ask_id: int, approve: bool) -> dict[str, Any]:
    """The asks feature calls this once the ask a held cue waits on is answered: approve arms it, a no cancels it."""
    config = config or default_config()
    now = int(time.time())
    conn = cues._open(config)
    try:
        conn.execute("begin immediate")
        rows = conn.execute("select * from cues where id=? and enabled=0 and cancelled_at is null", (cue_id,)).fetchall()
        if not rows or f"ask:{ask_id}" not in json.loads(rows[0]["refs"] or "[]"):
            raise CueError(f"cue {cue_id} is not held on ask {ask_id}")
        queue_id = None
        if not approve:
            conn.execute("update cues set cancelled_at=? where id=?", (now, cue_id))
        else:
            conn.execute("update cues set enabled=1 where id=?", (cue_id,))
            if rows[0]["kind"] == "queue":
                queue_id = _enqueue(conn, cue_id, now)
        conn.commit()
        return {"cue_id": cue_id, "released": approve, "queue_id": queue_id}
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def fire_when(
    config: WorkbenchConfig | None,
    cue_id: int,
    *,
    caused_by_run: str | None = None,
    chain_id: str | None = None,
    depth: int | None = None,
) -> dict[str, Any]:
    """Queue a when cue's run because its ask or watch condition holds.

    The run whose write or event caused it, when known, passes its chain and depth on, so the depth limit and
    the repeat check hold across watches. Without caused_by_run, chain_id and depth (from the writer's
    environment) stand in for it.
    """
    config = config or default_config()
    now = int(time.time())
    conn = cues._open(config)
    try:
        conn.execute("begin immediate")
        rows = conn.execute(
            "select * from cues where id=? and kind='when' and enabled=1 and cancelled_at is null "
            "and (expires_at is null or expires_at > ?)",
            (cue_id, now),
        ).fetchall()
        if not rows:
            raise CueError(f"cue {cue_id} is not a live when cue")
        cue = rows[0]
        if caused_by_run is not None:
            cause = caller(conn, {RUN_ENV: str(caused_by_run)})
            chain_id, depth = cause["chain_id"] or chain_id, cause["depth"] if cause["depth"] is not None else depth
        chain = chain_id or cue["chain_id"]
        item_depth = max(cue["depth"], depth + 1 if depth is not None else 0)
        _admit(conn, None, chain, item_depth, cue["target"], cue["prompt_hash"], now, cue_id=cue_id)
        queue_id = _enqueue(conn, cue_id, now, chain, item_depth)
        conn.commit()
        return {"cue_id": cue_id, "queue_id": queue_id, "chain_id": chain, "depth": item_depth}
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def run_lineage(config: WorkbenchConfig | None, run_id: str) -> dict[str, Any] | None:
    """The chain and depth of a run, for a watch that saw its write; read-only."""
    conn = cues._read(config or default_config())
    if conn is None:
        return None
    try:
        rows = conn.execute(
            f"select q.chain_id, q.depth from runs r join queue q on q.id=r.queue_id where {_run_column(conn)}=?", (run_id,)
        ).fetchall()
    finally:
        conn.close()
    return {"chain_id": rows[0]["chain_id"], "depth": rows[0]["depth"]} if rows else None


# Listing and cancelling -------------------------------------------------------------


def cue_list(config: WorkbenchConfig | None = None, mine: bool = True, env: dict[str, str] | None = None) -> dict[str, Any]:
    config = config or default_config()
    report = cues.list_cues(config)
    if mine and report["available"]:
        who = _who(config, env)
        report["items"] = [row for row in report["items"] if _owns(row, who)]
    return report


def queue_list(config: WorkbenchConfig | None = None, state: str | None = None) -> dict[str, Any]:
    report = cues.queue_view(config or default_config(), include_finished=state in cues.FINISHED)
    if state and report["available"]:
        report["items"] = [row for row in report["items"] if row["state"] == state]
    return report


def cue_cancel(config: WorkbenchConfig | None, cue_id: int, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Cancel a cue this agent set, or one in its own chain."""
    config = config or default_config()
    _check_owner(config, "select * from cues where id=?", cue_id, f"cue {cue_id}", env)
    return cues.kill(config, cue_id=cue_id)


def queue_cancel(config: WorkbenchConfig | None, queue_id: int, env: dict[str, str] | None = None) -> dict[str, Any]:
    """Cancel a queue item this agent created, or one in its own chain."""
    config = config or default_config()
    _check_owner(
        config, "select c.created_by, q.chain_id from queue q join cues c on c.id=q.cue_id where q.id=?", queue_id,
        f"queue item {queue_id}", env,
    )
    return cues.kill(config, item_id=queue_id)


def _who(config: WorkbenchConfig, env: dict[str, str] | None) -> dict[str, Any]:
    conn = cues._read(config)
    try:
        return caller(conn, env)
    finally:
        if conn is not None:
            conn.close()


def _owns(row: Any, who: dict[str, Any]) -> bool:
    return row["created_by"] == who["created_by"] or bool(who["chain_id"] and row["chain_id"] == who["chain_id"])


def _check_owner(config: WorkbenchConfig, query: str, row_id: int, label: str, env: dict[str, str] | None) -> None:
    conn = cues._read(config)
    rows = conn.execute(query, (row_id,)).fetchall() if conn is not None else []
    try:
        if not rows:
            raise CueError(f"no {label}")
        who = caller(conn, env)
    finally:
        if conn is not None:
            conn.close()
    if not _owns(rows[0], who):
        raise CueError(f"{label} was not set by this agent or its chain; a human can cancel it with cue kill")


# Start and report ------------------------------------------------------------------------


def start(config: WorkbenchConfig | None, spec: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    """Start a headless run now through the dispatcher, or wake a crew member on a server: {run_id, status, reason}."""
    config = config or default_config()
    refused = _refused_spec(spec)
    if refused:
        return {"run_id": None, "status": "refused", "reason": refused}
    prompt = spec.get("prompt")
    if spec.get("prompt_path"):
        try:
            prompt = Path(spec["prompt_path"]).expanduser().read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return {"run_id": None, "status": "refused", "reason": f"cannot read prompt_path: {exc}"}
    if spec.get("host", "headless") != "headless":
        from . import crewhost

        return crewhost.start(config, spec, prompt or "", env)
    try:
        added = queue_add(
            config, spec.get("cwd") or "", prompt or "", profile=spec.get("profile"), priority=spec.get("priority", 0),
            reason=f"start by {spec.get('started_by') or 'agent'}", env=env,
        )
    except CueError as exc:
        return {"run_id": None, "status": "refused", "reason": str(exc)}
    if added["status"] == "held":
        return {**added, "run_id": None, "status": "deferred", "reason": f"held for a human as ask {added['ask_id']}"}
    try:
        report = cues.tick(config)
    except CueError as exc:
        return {**added, "run_id": None, "status": "deferred", "reason": f"{exc}; the next pass starts it"}
    conn = cues._open(config)
    try:
        item = conn.execute("select state, wait_reason from queue where id=?", (added["queue_id"],)).fetchall()[0]
        run = conn.execute(
            "select id from runs where queue_id=? order by id desc limit 1", (added["queue_id"],)
        ).fetchall()
    finally:
        conn.close()
    run_id = run[0][0] if run else None
    if item["state"] in ("running", "done", "done_unproven"):
        return {**added, "run_id": run_id, "status": "running", "reason": None}
    if item["state"] == "waiting":
        errors = "; ".join(report["errors"])
        return {**added, "run_id": None, "status": "deferred", "reason": item["wait_reason"] + (f" ({errors})" if errors else "")}
    return {**added, "run_id": run_id, "status": "refused", "reason": item["wait_reason"] or item["state"]}


def _refused_spec(spec: Any) -> str | None:
    if not isinstance(spec, dict):
        return "a RunSpec is an object"
    unknown = set(spec) - set(RUNSPEC)
    if unknown:
        return f"unknown RunSpec fields {sorted(unknown)}; limits, tools and model come from the profile"
    if spec.get("bare"):
        return "--bare skips every guard hook, so it is never used"
    if spec.get("permission_mode", "dontAsk") != "dontAsk":
        return f"permission_mode must be dontAsk, not {spec['permission_mode']!r}"
    if spec.get("host", "headless") not in ("headless", "bg", "tmux"):
        return f"host {spec['host']!r} is not available; it is headless, or bg or tmux on a server"
    if bool(spec.get("member")) != (spec.get("host", "headless") != "headless"):
        return "a member is named exactly when the host is bg or tmux"
    if not spec.get("prompt") and not spec.get("prompt_path"):
        return "a RunSpec needs prompt or prompt_path"
    return None


def run_report(config: WorkbenchConfig | None, queue_id: int) -> dict[str, Any]:
    """A queue item's state and its latest run: status, cost, proof verdict and subagent use. Read-only."""
    config = config or default_config()
    conn = cues._read(config)
    if conn is None:
        return {"available": False, "reason": "no crew.sqlite yet; the dispatcher has never run"}
    try:
        items = conn.execute(
            "select id, cue_id, state, wait_reason, chain_id, depth, depends_on, created_at, finished_at from queue where id=?",
            (queue_id,),
        ).fetchall()
        runs = conn.execute(
            "select * from runs where queue_id=? order by id desc limit 1",
            (queue_id,),
        ).fetchall()
    finally:
        conn.close()
    if not items:
        raise CueError(f"no queue item {queue_id}")
    report: dict[str, Any] = {"available": True, "item": dict(items[0]), "run": dict(runs[0]) if runs else None}
    if runs:
        run = report["run"]
        report["run"]["subagents"] = _subagents(cues.runs_dir(config) / (run.get("run_key") or str(run["id"])))
    return report


def _subagents(base: Path) -> dict[str, Any]:
    """Subagent spawns and usage, as far as the run's stream shows them."""
    spawned, usage = 0, None
    try:
        lines = Path(f"{base}.out").read_text(errors="replace").splitlines()
    except FileNotFoundError:
        return {"spawned": None, "usage": None}
    for line in lines:
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result":
            usage = event.get("modelUsage") or event.get("usage")
        content = (event.get("message") or {}).get("content") if event.get("type") == "assistant" else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_use" and block.get("name") in SUBAGENT_TOOLS:
                spawned += 1
    return {"spawned": spawned, "usage": usage}
