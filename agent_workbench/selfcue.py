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
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from . import asks, cues, ledger, proof
from .brain import due_label, parse_due
from .config import CLONE_ROOT, WorkbenchConfig, default_config
from .redaction import redact

CHAIN_PER_DAY = 10
PER_HOUR = 20
MAX_OPEN = 50
MIN_INTERVAL_S = 900
TRUSTS = ("internal", "allowlisted", "external")
WHEN = ("after", "ask", "watch")
# Agent source refs live under this prefix, so they can never take a command's or upkeep task's ref.
AGENT_REF = "agent:"
EXTERNAL_PROFILE = "external"
# Ref prefixes the dispatcher writes itself; an agent may not use them in any case.
RESERVED_REFS = ("ask:",)
RUNSPEC = ("cwd", "prompt", "prompt_path", "profile", "started_by", "priority", "host", "member", "permission_mode", "bare")
RUN_ENV = cues.RUN_ENV["run_id"]
DEPTH_ENV = cues.RUN_ENV["depth"]
SUBAGENT_TOOLS = ("Agent", "Task")
UNATTENDED_ENV = "AGENT_WORKBENCH_UNATTENDED"
# The environment a start() pass runs the dispatcher in: these basics, what claude needs to find its settings, sign in
# and reach the API, plus workbench settings that name no caller.
KEEP_ENV = (
    "HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "XDG_CONFIG_HOME",
    "CLAUDE_CONFIG_DIR", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY",
    "http_proxy", "https_proxy", "no_proxy", "all_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS",
)
CALLER_ENV = (
    *ledger.LAUNCH_ENV.values(), *cues.RUN_ENV.values(), UNATTENDED_ENV, "AGENT_WORKBENCH_PROFILE",
    "AGENT_WORKBENCH_PROFILE_VERSION", "AGENT_WORKBENCH_APPROVED_SHA256",
)
CueError = cues.CueError


# Who is asking ------------------------------------------------------------------


def caller(conn: sqlite3.Connection | None, env: dict[str, str] | None = None) -> dict[str, Any]:
    """The calling agent: a cue run, known by its run key, or an interactive session, with its chain and depth.

    A run key that names no running run is refused, and so is an unattended session with none. The environment is
    only what the caller says: a profile that can run shell commands can unset it, so the guard hooks and the
    sandbox are the boundary, not this.
    """
    env = dict(os.environ) if env is None else env
    run_key = env.get(RUN_ENV) or ""
    if not run_key:
        if env.get(UNATTENDED_ENV) == "1":
            raise CueError("an unattended session with no run id may not set cues")
        return {"created_by": "agent", "queue_id": None, "target": None, "profile": None, "chain_id": None,
                "depth": None, "trust": None}
    rows = conn.execute(
        "select q.id, q.chain_id, q.depth, q.target, q.profile, c.source_trust from runs r join queue q on q.id=r.queue_id "
        "left join cues c on c.id=q.cue_id where r.run_key=? and r.status='running'",
        (run_key,),
    ).fetchall() if conn is not None else []
    if not rows:
        raise CueError(f"run {run_key} is not a running run the dispatcher started")
    row = rows[0]
    depth = env.get(DEPTH_ENV) or ""
    return {
        "created_by": f"run:{run_key}", "queue_id": row["id"], "target": row["target"], "profile": row["profile"],
        # The queue row only: a chain from the env would let a run pick a fresh one per call or join another's.
        "chain_id": row["chain_id"],
        "depth": max(row["depth"], int(depth) if depth.isdigit() else 0), "trust": row["source_trust"] or "internal",
    }


def _child(conn: sqlite3.Connection, who: dict[str, Any]) -> tuple[str, int]:
    """The chain and depth of an item this caller creates; a run's own item joins the chain it starts."""
    if who["depth"] is None:
        return uuid.uuid4().hex[:12], 0
    chain = who["chain_id"] or uuid.uuid4().hex[:12]
    if who["queue_id"] is not None and not who["chain_id"]:
        conn.execute("update queue set chain_id=? where id=? and chain_id is null", (chain, who["queue_id"]))
        who["chain_id"] = chain
    return chain, who["depth"] + 1


def chain_cap(conn: sqlite3.Connection, chain: str | None, depth: int, now: int) -> str | None:
    """Why one more item at this depth may not join the chain, or None; the dispatcher asks it of repeating agent cues."""
    if depth > cues.MAX_CHAIN_DEPTH:
        return f"chain depth {depth} is over the limit of {cues.MAX_CHAIN_DEPTH}"
    if not chain:
        return None
    day = now - 86400
    in_chain = conn.execute(
        "select (select count(*) from queue where chain_id=? and created_at>=?) + (select count(*) from cues c "
        "where c.chain_id=? and c.created_at>=? and not exists(select 1 from queue q where q.cue_id=c.id))",
        (chain, day, chain, day),
    ).fetchall()[0][0]
    if in_chain >= CHAIN_PER_DAY:
        return f"chain {chain} already has {in_chain} items in 24 hours; the limit is {CHAIN_PER_DAY}"
    return None


def _admit(
    conn: sqlite3.Connection, who: dict[str, Any] | None, chain: str, depth: int, target: str, prompt_hash: str, now: int,
    cue_id: int | None = None,
) -> None:
    """Raise CueError for anything past a cap: depth, chain size, a repeat in the chain, rate, open cues."""
    capped = chain_cap(conn, chain, depth, now)
    if capped:
        raise CueError(capped)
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


def _canonical(path: str) -> str:
    """The real path with each part spelled as it is on disk, so a case variant on a case-insensitive disk is one path."""
    real = Path(os.path.realpath(path))
    found = Path(real.parts[0])
    for part in real.parts[1:]:
        try:
            names = os.listdir(found)
        except OSError:
            return str(real)
        if part not in names:
            same = [name for name in names if name.casefold() == part.casefold() and os.path.samefile(found / name, found / part)]
            part = same[0] if same else part
        found = found / part
    return str(found)


def _protected(config: WorkbenchConfig) -> list[str]:
    return [_canonical(str(path)) for path in (CLONE_ROOT, config.workbench_home, config.claude_home) if Path(path).exists()]


def _target(config: WorkbenchConfig, target: str, profile: dict[str, Any], who: dict[str, Any]) -> str:
    """The folder, if the profile's may_target (plus the calling run's own folder) allows it and it is not ours."""
    folder = Path(target or "").expanduser()
    if not target or not folder.is_dir():
        raise CueError(f"target {target!r} is not a folder")
    real = _canonical(str(folder))
    for guarded in _protected(config):
        if _within(real, guarded) or _within(guarded, real):
            raise CueError(f"target {real} overlaps {guarded}, which holds the workbench, its state or the agent settings")
    declared = [_canonical(str(Path(item).expanduser())) for item in profile.get("may_target", [])]
    allowed = declared + ([who["target"]] if who["target"] else [])
    # An interactive session has a human at it; only a declared list narrows where it may cue.
    if not allowed or any(_within(real, base) for base in allowed):
        return real
    raise CueError(f"target {real} is outside what this profile may target")


def _within(path: str, base: str) -> bool:
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)


def _trust(trust: str | None, who: dict[str, Any]) -> str:
    """Declared trust, defaulting to external for a cue run, and never more trusted than the run that set it."""
    if trust is not None and trust not in TRUSTS:
        raise CueError(f"source_trust is one of {', '.join(TRUSTS)}")
    if who["profile"] == EXTERNAL_PROFILE:
        return "external"
    trust = trust or ("external" if who["trust"] is not None else "internal")
    parent = who["trust"] or "internal"
    return max(trust, parent, key=TRUSTS.index)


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
    source_trust: str | None = None,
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
    budget_usd: float | None = None,
    expires_at: str | int | None = None,
    reason: str | None = None,
    source_ref: str | None = None,
    source_trust: str | None = None,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """A one-shot queue item, held until its dependencies are done and not_before has passed."""
    config = config or default_config()
    now = int(time.time())
    spec = {"depends_on": _ids(depends_on or [], "depends_on"), "not_before": _epoch(not_before, "not_before")}
    row = _create(
        config, "queue", json.dumps(spec), target, prompt, profile, env, now, priority=priority,
        require_proof=require_proof, budget_usd=budget_usd, expires=_epoch(expires_at, "expires_at"), refs=refs,
        reason=reason, source_ref=source_ref, source_trust=source_trust,
    )
    if spec["not_before"]:
        row["not_before_local"] = due_label(spec["not_before"])
    return row


def _set_when(config: WorkbenchConfig, target: str, prompt: str, when: Any, *, now: int, **kwargs: Any) -> dict[str, Any]:
    if isinstance(when, dict) and "before_event" in when:
        raise CueError('nothing here reads a calendar: set at= to the event start minus the lead, with refs=["cal:<id>"]')
    if not isinstance(when, dict) or len(when) != 1 or not set(when) & set(WHEN):
        raise CueError(f"when is one of {', '.join(json.dumps({kind: '...'}) for kind in WHEN)}")
    if "after" in when:
        return queue_add(
            config, target, prompt, depends_on=[when["after"]], priority=kwargs["priority"], refs=kwargs["refs"],
            profile=kwargs["profile"], require_proof=kwargs["require_proof"], budget_usd=kwargs["budget_usd"],
            expires_at=kwargs["expires"], reason=kwargs["reason"], source_ref=kwargs["source_ref"],
            source_trust=kwargs["source_trust"], env=kwargs["env"],
        )
    _ids([when.get("ask", when.get("watch"))], "when")
    refs = kwargs["refs"]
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
    refs: list[str] | None = None, reason: str | None = None, source_ref: str | None = None,
    source_trust: str | None = None,
) -> dict[str, Any]:
    """Check every cap and insert the cue in one write transaction; an external source holds it behind an ask."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise CueError("the prompt is empty")
    if not isinstance(priority, int) or isinstance(priority, bool):
        raise CueError("priority is a whole number")
    if not require_proof:
        raise CueError("an agent's cue always requires proof, so a claim alone never unblocks dependent work")
    # An agent may lower its own priority, never jump the human's queue.
    priority = min(priority, 0)
    if source_ref is not None and not isinstance(source_ref, str):
        raise CueError("source_ref is a string")
    if refs is not None and not (isinstance(refs, list) and all(isinstance(ref, str) for ref in refs)):
        raise CueError("refs is a list of strings")
    if any(ref.lower().startswith(RESERVED_REFS) for ref in refs or []):
        raise CueError("ask: refs are the dispatcher's own; wait on an ask with when={\"ask\": id}")
    conn = cues._open(config)
    try:
        conn.execute("begin immediate")
        who = caller(conn, env)
        name, loaded = _profile(config, who, profile)
        folder = _target(config, target, loaded, who)
        trust = _trust(source_trust, who)
        prompt_hash = cues._hash(prompt)
        chain, depth = _child(conn, who)
        _admit(conn, who, chain, depth, folder, prompt_hash, now)
        if kind == "when" and "watch" in json.loads(spec)["when"]:
            _check_watch(conn, json.loads(spec)["when"]["watch"], folder, name, who)
        held = trust == "external"
        # A run inherits its own item's pinned repo; it controls its folder's origin, so that is read for a human only.
        inherited = conn.execute(
            "select c.gh_repo from queue q join cues c on c.id=q.cue_id where q.id=?", (who["queue_id"],)
        ).fetchall() if who["queue_id"] is not None else []
        try:
            cue_id = conn.execute(
                "insert into cues(kind, spec, tz, target, profile, prompt, prompt_hash, next_fire_at, catchup, max_late_s, "
                "priority, require_proof, budget_usd, created_by, created_by_kind, reason, source_ref, source_trust, "
                "chain_id, depth, refs, expires_at, enabled, created_at) "
                "values(?,?,?,?,?,?,?,?,'skip',?,?,1,?,?,'agent',?,?,?,?,?,?,?,?,?)",
                (
                    kind, spec, tz, folder, name, prompt, prompt_hash, next_fire_at, cues.DEFAULT_MAX_LATE_S, priority,
                    budget_usd, who["created_by"], reason, AGENT_REF + source_ref if source_ref else None, trust, chain,
                    depth, json.dumps(refs or []), expires, int(not held), now,
                ),
            ).lastrowid
        except sqlite3.IntegrityError:
            raise CueError(f"a cue with source_ref {source_ref!r} already exists") from None
        result: dict[str, Any] = {"cue_id": cue_id, "chain_id": chain, "depth": depth, "status": "scheduled"}
        if not held and kind == "queue":
            result.update(queue_id=_enqueue(conn, cue_id, now), status="waiting")
        conn.commit()
    except BaseException:
        conn.rollback()
        conn.close()
        raise
    # After the commit: the ask is filed on its own connection to this database, and git may block on the
    # folder's config; neither may run holding the write lock. A held cue is stored disabled, so it waits meanwhile.
    try:
        if held:
            result.update(status="held", ask_id=_hold(config, conn, cue_id, prompt, reason, chain, who))
        with conn:
            repo = (inherited[0][0] if inherited else None) if who["queue_id"] is not None else proof.pinned_repo(folder)
            conn.execute("update cues set gh_repo=? where id=?", (repo, cue_id))
    finally:
        conn.close()
    return result


def _check_watch(conn: sqlite3.Connection, watch_id: int, folder: str, profile: str, who: dict[str, Any]) -> None:
    """A watch cue needs a watch that exists; a run may only wait on a watch woken in its own folder and profile."""
    exists = conn.execute("select 1 from sqlite_master where name='watches'").fetchall()
    rows = conn.execute(
        "select c.target, c.profile from watches w join cues c on c.id=w.cue_id where w.id=?", (watch_id,)
    ).fetchall() if exists else []
    if not rows:
        raise CueError(f"there is no watch {watch_id}")
    if who["queue_id"] is not None and (_canonical(rows[0]["target"]) != folder or rows[0]["profile"] != profile):
        raise CueError(f"watch {watch_id} wakes another folder or profile; a run may only wait on its own")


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
    with conn:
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


# Asks and watches: the dispatcher pass wakes held and when cues -------------------------


def _write(config: WorkbenchConfig, work: Any) -> Any:
    conn = cues._open(config)
    try:
        conn.execute("begin immediate")
        result = work(conn)
        conn.commit()
        return result
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def release_cue(config: WorkbenchConfig | None, cue_id: int, ask_id: int, approve: bool) -> dict[str, Any]:
    """Arm a cue held on an ask once the ask is approved, or cancel it on a no. The dispatcher pass calls this."""
    return _write(config or default_config(), lambda conn: _release(conn, cue_id, ask_id, approve, int(time.time())))


def _release(conn: sqlite3.Connection, cue_id: int, ask_id: int, approve: bool, now: int) -> dict[str, Any]:
    rows = conn.execute("select * from cues where id=? and enabled=0 and cancelled_at is null", (cue_id,)).fetchall()
    if not rows or f"ask:{ask_id}" not in json.loads(rows[0]["refs"] or "[]"):
        raise CueError(f"cue {cue_id} is not held on ask {ask_id}")
    queue_id = None
    # The hold ref is marked settled, so the same answer never releases the cue twice.
    refs = [f"ask-settled:{ask_id}" if ref == f"ask:{ask_id}" else ref for ref in json.loads(rows[0]["refs"] or "[]")]
    conn.execute("update cues set refs=? where id=?", (json.dumps(refs), cue_id))
    if not approve:
        conn.execute("update cues set cancelled_at=? where id=?", (now, cue_id))
    else:
        conn.execute("update cues set enabled=1 where id=?", (cue_id,))
        if rows[0]["kind"] == "queue":
            queue_id = _enqueue(conn, cue_id, now)
    return {"cue_id": cue_id, "released": approve, "queue_id": queue_id}


def fire_when(
    config: WorkbenchConfig | None,
    cue_id: int,
    *,
    caused_by_run: str | None = None,
    chain_id: str | None = None,
    depth: int | None = None,
) -> dict[str, Any]:
    """Queue a when cue's run because its ask or watch condition holds.

    The run whose write or event caused it (by run key), when known, passes its chain and depth on, so the depth
    limit and the repeat check hold across watches. Without caused_by_run, chain_id and depth stand in for it.
    """
    def work(conn: sqlite3.Connection) -> dict[str, Any]:
        if caused_by_run is not None:
            cause = _lineage(conn, str(caused_by_run))
            if cause is None:
                raise CueError(f"run {caused_by_run} is not a run the dispatcher started")
            return _fire(conn, cue_id, cause["chain_id"] or chain_id, cause["depth"], int(time.time()))
        return _fire(conn, cue_id, chain_id, depth, int(time.time()))

    return _write(config or default_config(), work)


def _fire(
    conn: sqlite3.Connection, cue_id: int, chain_id: str | None, depth: int | None, now: int, repeats: bool = False,
) -> dict[str, Any]:
    rows = conn.execute(
        "select * from cues where id=? and kind='when' and enabled=1 and cancelled_at is null "
        "and (expires_at is null or expires_at > ?)",
        (cue_id, now),
    ).fetchall()
    if not rows:
        raise CueError(f"cue {cue_id} is not a live when cue")
    cue = rows[0]
    chain = chain_id or cue["chain_id"]
    item_depth = max(cue["depth"], depth + 1 if depth is not None else 0)
    if repeats:
        capped = chain_cap(conn, chain, item_depth, now)
        if capped:
            raise CueError(capped)
    else:
        _admit(conn, None, chain, item_depth, cue["target"], cue["prompt_hash"], now, cue_id=cue_id)
    queue_id = _enqueue(conn, cue_id, now, chain, item_depth)
    return {"cue_id": cue_id, "queue_id": queue_id, "chain_id": chain, "depth": item_depth}


def wake(conn: sqlite3.Connection, config: WorkbenchConfig, now: int, report: dict[str, Any]) -> None:
    """One dispatcher step: release or cancel cues whose ask was answered, and fire when cues whose ask or watch holds.

    A refusal (depth, chain size, a loop) is reported and the condition is marked seen, so it is not retried.
    """
    rows = conn.execute(
        "select * from cues where created_by_kind='agent' and cancelled_at is null and "
        "((enabled=0 and instr(refs, '\"ask:') > 0) or (enabled=1 and kind='when'))"
    ).fetchall()
    for cue in rows:
        try:
            with conn:
                if not cue["enabled"]:
                    ask_id = next((int(ref[4:]) for ref in json.loads(cue["refs"]) if ref.startswith("ask:")), None)
                    approved = _approved(conn, ask_id) if ask_id is not None else None
                    if approved is not None:
                        _release(conn, cue["id"], ask_id, approved, now)
                    continue
                when = json.loads(cue["spec"])["when"]
                if "ask" in when:
                    approved = _approved(conn, when["ask"])
                    if approved:
                        _fire(conn, cue["id"], None, None, now)
                        conn.execute("update cues set enabled=0 where id=?", (cue["id"],))
                    elif approved is not None:
                        conn.execute("update cues set cancelled_at=? where id=?", (now, cue["id"]))
                elif "watch" in when:
                    _wake_watch(conn, cue, when, now)
        except CueError as exc:
            report["errors"].append(f"cue {cue['id']}: {exc}")
            _mark_seen(conn, cue)
        except sqlite3.Error as exc:
            report["errors"].append(f"cue {cue['id']}: could not read its condition: {exc}")


def _approved(conn: sqlite3.Connection, ask_id: int) -> bool | None:
    """True once the ask is settled with approved=1, False once it settled any other way or does not exist, else None.

    An approval already spent (consumed_at) is settled too.
    """
    state = asks.state_of(conn, ask_id)
    if state is None:
        return False
    row = conn.execute("select approved, consumed_at from asks where id=?", (ask_id,)).fetchall()[0]
    if state == "open" and row["consumed_at"] is None:
        return None
    return row["approved"] == 1


def _wake_watch(conn: sqlite3.Connection, cue: sqlite3.Row, when: dict[str, Any], now: int) -> None:
    """Fire on the newest live change the watch recorded since the last fire, charged to this cue's own chain.

    A change caused by a run passes its depth on, so a loop through the watch still ends at the depth limit; the
    repeat check is skipped, because every fire of one watch cue is the same prompt on the same folder.
    """
    if not conn.execute("select 1 from sqlite_master where name='changes'").fetchall():
        return
    changes = conn.execute(
        "select id, depth from changes where watch_id=? and id>? and state in ('new', 'delivered', 'coalesced') "
        "order by id desc limit 1",
        (when["watch"], when.get("seen", 0)),
    ).fetchall()
    if not changes:
        return
    change = changes[0]
    conn.execute("update cues set spec=? where id=?", (json.dumps({"when": {**when, "seen": change["id"]}}), cue["id"]))
    _fire(conn, cue["id"], None, change["depth"], now, repeats=True)


def _mark_seen(conn: sqlite3.Connection, cue: sqlite3.Row) -> None:
    """After a refused fire: an ask-held or ask cue is cancelled; a watch cue skips the changes it has seen."""
    with conn:
        if cue["enabled"] and "watch" in json.loads(cue["spec"]).get("when", {}):
            when = json.loads(cue["spec"])["when"]
            top = conn.execute("select max(id) from changes where watch_id=?", (when["watch"],)).fetchall()[0][0]
            conn.execute("update cues set spec=? where id=?", (json.dumps({"when": {**when, "seen": top or 0}}), cue["id"]))
        else:
            conn.execute("update cues set cancelled_at=? where id=?", (int(time.time()), cue["id"]))


def run_lineage(config: WorkbenchConfig | None, run_id: str) -> dict[str, Any] | None:
    """The chain and depth of a run, by run key, for a watch that saw its write; read-only."""
    conn = cues._read(config or default_config())
    if conn is None:
        return None
    try:
        return _lineage(conn, run_id)
    finally:
        conn.close()


def _lineage(conn: sqlite3.Connection, run_key: str) -> dict[str, Any] | None:
    rows = conn.execute(
        "select q.chain_id, q.depth from runs r join queue q on q.id=r.queue_id where r.run_key=?", (run_key,)
    ).fetchall()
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
    """Start a headless run now through the dispatcher, or wake a crew member on a server: {run_id, status, reason}.

    run_id is the run's key, the value its AGENT_WORKBENCH_RUN_ID carries. The pass runs with the caller's own
    identity and anything else it exported stripped from the environment, so other runs it starts inherit none of it.
    """
    config = config or default_config()
    refused = _refused_spec(spec)
    if refused:
        return {"run_id": None, "status": "refused", "reason": refused}
    prompt = spec.get("prompt")
    if spec.get("prompt_path"):
        path, folder = Path(str(spec["prompt_path"])).expanduser(), Path(str(spec.get("cwd") or "")).expanduser()
        if not folder.is_dir() or not _within(_canonical(str(path)), _canonical(str(folder))):
            return {"run_id": None, "status": "refused", "reason": "prompt_path must be a file inside cwd"}
        try:
            prompt = path.read_text(encoding="utf-8")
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
        with _dispatcher_env():
            report = cues.tick(config)
    except CueError as exc:
        return {**added, "run_id": None, "status": "deferred", "reason": f"{exc}; the next pass starts it"}
    conn = cues._open(config)
    try:
        item = conn.execute("select state, wait_reason from queue where id=?", (added["queue_id"],)).fetchall()[0]
        run = conn.execute(
            "select run_key from runs where queue_id=? order by id desc limit 1", (added["queue_id"],)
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


@contextmanager
def _dispatcher_env() -> Iterator[None]:
    saved = dict(os.environ)
    kept = {
        key: value for key, value in saved.items()
        if key in KEEP_ENV or (key.startswith("AGENT_WORKBENCH_") and key not in CALLER_ENV)
    }
    os.environ.clear()
    os.environ.update(kept)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(saved)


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
