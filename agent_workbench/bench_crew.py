"""The bench's read side for self-started work: cues, queue, runs, reminders, crew, guard, asks and watches.

Every reader opens its store read-only and calls only non-recording functions. Asks and watches come
through the adapters below, so a workbench without those modules shows "not installed" instead of failing.
"""

from __future__ import annotations

import calendar
import importlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

from . import cues, ledger, reminders
from .bench_server import STALE_AFTER_S, _facets, _has_table, _int
from .config import WorkbenchConfig
from .graph import _title, connect_readonly
from .guards import guard_report
from .redaction import REDACTED, redact

# Overview polls every 15 s, so three missed polls make it stale.
OVERVIEW_STALE_S = 45
RECENT_S = 86400
TAIL_LINES = 200
TAIL_BYTES = 16 * 1024
ROW_LIMIT = 500
# The chain depth cap the epic sets for self-cueing.
CHAIN_LIMIT = 3
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
# Values under these keys, or after a flag naming one, are masked before a structure is shown.
SECRET_NAME = re.compile(r"(?i)token|passw|secret|key|auth|credential|cookie")
SECRET_FLAG = re.compile(r"(?i)^--?[\w-]*(?:token|passw|secret|key|auth|credential|cookie)[\w-]*$")
# The dedupe key of a guard ask embeds its approval hash.
HIDDEN_FIELDS = ("approval_hash", "dedupe_key")
SUMMARY_CHARS = 200
FAILED_RUNS = ("failed", "timeout", "stuck_start", "lost")
OPEN_QUEUE = ("waiting", "ready", "running")
STUCK_SESSIONS = ("at_prompt", "stuck")
# The narrow contract the asks and watches modules are expected to offer the bench.
ASKS_MODULE, ASKS_READER, ASKS_ANSWER = "agent_workbench.asks", "list_asks", "answer"
ASK_TABS = ("on_you", "others", "unconfirmed", "resolved")
WATCHES_MODULE, WATCHES_READER, WATCHES_METRICS = "agent_workbench.watches", "list_watches", "watch_metrics"


def _mtime(*paths: Path) -> int | None:
    stamps = [path.stat().st_mtime for base in paths for path in (base, Path(f"{base}-wal")) if path.exists()]
    return int(max(stamps)) if stamps else None


def _envelope(
    items: list[Any], counts: dict[str, Any], sources: tuple[Path, ...], stale_after: int = STALE_AFTER_S, **extra: Any
) -> dict[str, Any]:
    return {
        "generated_at": int(time.time()),
        "source_updated_at": _mtime(*sources),
        "stale_after_s": stale_after,
        "counts": counts,
        "items": items,
        "next_cursor": None,
        **extra,
    }


def _epoch(stamp: str | None) -> int | None:
    """A ledger UTC stamp as an epoch, so every time the bench sends is one shape."""
    if not stamp:
        return None
    try:
        return calendar.timegm(time.strptime(stamp, ledger.STAMP))
    except ValueError:
        return None


def cap_tail(text: str | None) -> str:
    """Output for display: ANSI codes stripped, then the last 200 lines and 16 KB."""
    if not text:
        return ""
    lines = ANSI.sub("", text).splitlines()[-TAIL_LINES:]
    return "\n".join(lines).encode("utf-8")[-TAIL_BYTES:].decode("utf-8", "ignore")


def _module(name: str) -> Any:
    """An optional workbench module, or None when this install does not have it."""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return None


def redact_structure(value: Any) -> Any:
    """A JSON value with secret-named keys masked, a value after a secret-named flag masked, and every string redacted."""
    if isinstance(value, dict):
        return {key: REDACTED if SECRET_NAME.search(str(key)) else redact_structure(item) for key, item in value.items()}
    if isinstance(value, list):
        masked, hide = [], False
        for item in value:
            masked.append(REDACTED if hide else redact_structure(item))
            hide = isinstance(item, str) and bool(SECRET_FLAG.match(item))
        return masked
    return redact(value) if isinstance(value, str) else value


def _summary(value: Any) -> str:
    if isinstance(value, dict):
        return ", ".join(f"{key}={_summary(item)}" for key, item in value.items())
    if isinstance(value, list):
        return " ".join(_summary(item) for item in value)
    return str(value)


def scrub(row: dict[str, Any]) -> dict[str, Any]:
    """A row for the page: approval hash and dedupe key dropped, each `<name>_json` as a short redacted `<name>_summary`."""
    clean: dict[str, Any] = {}
    for key, value in row.items():
        if key in HIDDEN_FIELDS:
            continue
        if not key.endswith("_json"):
            clean[key] = value
            continue
        try:
            parsed = json.loads(value) if isinstance(value, str) else value
        except ValueError:
            parsed = value
        clean[key[: -len("_json")] + "_summary"] = (
            None if value is None else redact(_summary(redact_structure(parsed)))[:SUMMARY_CHARS]
        )
    return clean


def _filtered(
    query: dict[str, str], rows: list[dict[str, Any]], facets: dict[str, Callable[[dict[str, Any]], list[str]]],
    defaults: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, int]]]:
    """Rows under every `?<facet>=` filter (or its default; `all` lifts it), with counts per facet."""
    filters: dict[str, Callable[[dict[str, Any]], bool]] = {}
    for name, keys_of in facets.items():
        wanted = query.get(name, (defaults or {}).get(name))
        if wanted is not None and wanted != "all":
            filters[name] = lambda row, keys_of=keys_of, wanted=wanted: wanted in keys_of(row)
    return _facets(rows, filters, facets)


# Cues, queue, runs, reminders --------------------------------------------------------


def _schedule(cue: dict[str, Any]) -> dict[str, Any]:
    try:
        spec = json.loads(cue["spec"] or "{}")
    except ValueError:
        return {}
    return (spec.get("schedule") if cue["kind"] == "command" else spec) or {}


def _group(cue: dict[str, Any], schedule: dict[str, Any]) -> str:
    if cue["kind"] in ("upkeep", "command"):
        return cue["kind"]
    return "one-off" if "at" in schedule else "recurring"


def cue_list(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    listed = cues.list_cues(config)
    if not listed["available"]:
        return 200, {"available": False, "reason": listed["reason"]}
    runs = cues.list_runs(config, limit=ROW_LIMIT)["items"]
    last: dict[int, dict[str, Any]] = {}
    for run in runs:
        last.setdefault(run["cue_id"], run)
    rows = []
    for cue in listed["items"]:
        schedule = _schedule(cue)
        run = last.get(cue["id"])
        rows.append({
            "id": cue["id"],
            "kind": cue["kind"],
            "group": _group(cue, schedule),
            "schedule": schedule,
            "tz": cue["tz"],
            "next_fire_at": cue["next_fire_at"],
            "target": cue["target"],
            "profile": cue["profile"],
            "title": _title(cue["prompt"] or cue["source_ref"] or ""),
            "created_by": cue["created_by"],
            "created_by_kind": cue["created_by_kind"],
            "reason": cue["reason"],
            "source_ref": cue["source_ref"],
            "trust": cue["source_trust"],
            "chain_id": cue["chain_id"],
            "depth": cue["depth"],
            "require_proof": bool(cue["require_proof"]),
            "enabled": bool(cue["enabled"]),
            "created_at": cue["created_at"],
            "last_run": None if run is None else {
                "id": run["id"], "status": run["status"], "proof": run["proof"], "ended_at": run["ended_at"],
            },
        })
    rows.sort(key=lambda row: (row["next_fire_at"] is None, row["next_fire_at"] or 0, row["id"]))
    kept, counts = _filtered(query, rows, {
        "group": lambda row: [row["group"]],
        "trust": lambda row: [row["trust"]],
        "by": lambda row: [row["created_by_kind"]],
    })
    return 200, _envelope(kept, counts, (cues.crew_path(config),), total=len(kept))


def queue_list(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    listed = cues.queue_view(config, include_finished=True, limit=ROW_LIMIT)
    if not listed["available"]:
        return 200, {"available": False, "reason": listed["reason"]}
    rows = []
    for item in listed["items"]:
        rows.append({
            **item,
            "depends_on": json.loads(item["depends_on"] or "[]"),
            "stage": "open" if item["state"] in OPEN_QUEUE else "finished",
        })
    kept, counts = _filtered(
        query, rows, {"stage": lambda row: [row["stage"]], "state": lambda row: [row["state"]]}, {"stage": "open"}
    )
    return 200, _envelope(kept, counts, (cues.crew_path(config),), total=len(kept))


def run_list(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    cue_id = _int(query, "cue", None, 1, 10**12)
    listed = cues.list_runs(config, cue_id=cue_id, limit=ROW_LIMIT)
    if not listed["available"]:
        return 200, {"available": False, "reason": listed["reason"]}
    rows = [
        {
            "id": run["id"], "cue_id": run["cue_id"], "queue_id": run["queue_id"], "mode": run["mode"],
            "status": run["status"], "proof": run["proof"], "proof_errors": run["proof_errors"],
            "started_at": run["started_at"], "ended_at": run["ended_at"], "duration_ms": run["duration_ms"],
            "exit_code": run["exit_code"], "cost_usd": run["cost_usd"], "output_tail": cap_tail(run["output_tail"]),
        }
        for run in listed["items"]
    ]
    kept, counts = _filtered(query, rows, {"status": lambda row: [row["status"]], "proof": lambda row: [row["proof"] or "n/a"]})
    return 200, _envelope(kept, counts, (cues.crew_path(config),), total=len(kept), cue=cue_id)


def _reminder_rows(config: WorkbenchConfig, now: int) -> list[dict[str, Any]] | None:
    if not config.brain_path.exists():
        return None
    with closing(connect_readonly(config.brain_path)) as conn:
        if not _has_table(conn, "note_due"):
            return []
        fetched = conn.execute(
            "select note_due.note_id, note_due.due_at, note_due.notified_at, notes.content, notes.project "
            "from note_due cross join notes on notes.rowid = note_due.note_id "
            "where notes.resolved_at is null and notes.superseded_by is null order by note_due.due_at limit ?",
            (ROW_LIMIT,),
        ).fetchall()
    return [
        {
            "id": row[0], "due_at": row[1], "notified_at": row[2], "title": _title(redact(row[3])),
            "project": row[4] or "", "due": "due" if row[1] <= now else "upcoming",
        }
        for row in fetched
    ]


def reminder_list(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    rows = _reminder_rows(config, int(time.time()))
    if rows is None:
        return 200, {"available": False, "reason": "no brain yet: reminders are todos stored with a due time"}
    kept, counts = _filtered(query, rows, {"due": lambda row: [row["due"]]})
    return 200, _envelope(kept, counts, (config.brain_path,), total=len(kept))


# Crew and guard ----------------------------------------------------------------------


def _claims(config: WorkbenchConfig) -> dict[str, list[str]]:
    path = ledger.ledger_path(config)
    if not path.exists():
        return {}
    held: dict[str, list[str]] = {}
    with closing(connect_readonly(path)) as conn:
        if not _has_table(conn, "claims"):
            return {}
        for session_id, claimed in conn.execute("select session_id, path from claims order by claimed_at").fetchall():
            held.setdefault(session_id, []).append(claimed)
    return held


def crew_list(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    if not ledger.ledger_path(config).exists():
        return 200, {"available": False, "reason": "no ledger yet: sessions appear once the session hooks are installed"}
    claims = _claims(config)
    rows = []
    for row in ledger.session_states(config):
        rows.append({
            "session_id": row["session_id"],
            "repo": row.get("repo"),
            "branch": row.get("branch"),
            "crew": row.get("crew"),
            "role": row.get("role"),
            "host_kind": row.get("host_kind"),
            "model": row.get("model"),
            "effort": row.get("effort"),
            "started_by": row.get("started_by"),
            "started": "self" if row.get("started_by") else "human",
            "run_id": row.get("run_id"),
            "state": row.get("state") or "registered",
            "state_detail": row.get("state_detail"),
            "state_at": _epoch(row.get("state_at")),
            "last_pass_at": _epoch(row.get("last_pass_at")),
            "limit_until": _epoch(row.get("limit_until")),
            "started_at": _epoch(row.get("started_at")),
            "restart_needed": bool(row.get("guard_stale")),
            "alive": row.get("alive"),
            "claims": claims.get(row["session_id"], []),
        })
    kept, counts = _filtered(query, rows, {
        "state": lambda row: [row["state"]],
        "started": lambda row: [row["started"]],
        "restart": lambda row: ["yes" if row["restart_needed"] else "no"],
    })
    return 200, _envelope(kept, counts, (ledger.ledger_path(config),), total=len(kept))


def guard_list(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    report = guard_report(config)
    if report.get("available") is False:
        return 200, {"available": False, "reason": report["reason"] + ": guard events appear once the guard hooks fire"}
    rows = [{**rule, "last_fired_at": _epoch(rule.get("last_fired"))} for rule in report["rules"]]
    kept, counts = _filtered(query, rows, {
        "decision": lambda row: [name for name in ("deny", "ask", "warn", "log") if row.get(f"{name}_7d")],
    })
    return 200, _envelope(
        kept, counts, (ledger.ledger_path(config),), total=len(kept),
        telemetry_gaps=report["telemetry_gaps"],
        stale_sessions=[{**item, "recorded_at": _epoch(item["recorded_at"])} for item in report["stale_sessions"]],
        live_drift=report["live_drift"],
        unguarded=[{**item, "first_seen": _epoch(item["first_seen"])} for item in report["unguarded"]],
    )


# Asks and watches, through adapters ---------------------------------------------------


def _interim_asks(config: WorkbenchConfig) -> list[dict[str, Any]] | None:
    """Guard asks from the unattended guard's interim asks_pending table, until the asks module takes them over."""
    path = ledger.ledger_path(config)
    if not path.exists():
        return None
    with closing(connect_readonly(path)) as conn:
        conn.row_factory = sqlite3.Row
        if not _has_table(conn, "asks_pending"):
            return None
        fetched = [dict(row) for row in conn.execute("select * from asks_pending order by id desc limit ?", (ROW_LIMIT,))]
    return [
        {
            "id": row["id"], "store": "guard", "question": row["question"], "why_human": row["why_human"],
            "context": row["rule"], "default_action": row["default_action"], "deadline_at": None,
            "on_kind": "human", "on_whom": None, "asked_by": row["run_id"] or row["session_id"],
            "source": row["source"], "status": "open" if row["status"] == "open" else "resolved",
            "resolution": None if row["status"] == "open" else row["status"], "answer": None,
            "answered_by": None, "answered_via": None, "answered_at": _epoch(row["answered_at"]),
            "created_at": _epoch(row["created_at"]), "last_reminded_at": None,
            "run_id": row["run_id"], "cue_id": row["cue_id"],
        }
        for row in fetched
    ]


def _ask_tab(ask: dict[str, Any]) -> str:
    if ask.get("status") == "open":
        return "on_you" if ask.get("on_kind", "human") == "human" else "others"
    return "unconfirmed" if ask.get("status") == "unconfirmed" else "resolved"


def ask_rows(config: WorkbenchConfig, tabs: tuple[str, ...] = ASK_TABS) -> tuple[list[dict[str, Any]] | None, str]:
    """Asks in the given tabs, read per tab so a long resolved history cannot crowd out an open ask.

    Without the asks module, the unattended guard's interim asks; (None, why) when neither exists.
    """
    module = _module(ASKS_MODULE)
    rows: list[dict[str, Any]] = []
    if module is None:
        interim = _interim_asks(config)
        if interim is None:
            return None, "the asks feature is not installed in this workbench"
        rows = [{**row, "guard": True, "tab": _ask_tab(row)} for row in interim]
        note = "the asks feature is not installed; showing guard asks only"
    else:
        reader = getattr(module, ASKS_READER, None)
        if reader is None:
            return None, f"this workbench's asks module has no {ASKS_READER}()"
        for tab in tabs:
            listed = reader(config, tab=tab, limit=ROW_LIMIT)
            if listed.get("available") is False:
                return None, listed.get("reason") or "no asks yet"
            rows.extend(
                {**scrub(item), "store": "asks", "guard": bool(item.get("approval_hash")), "tab": tab}
                for item in listed.get("items", [])
            )
        note = ""
    rows = [row for row in rows if row["tab"] in tabs]
    rows.sort(key=lambda row: (row.get("deadline_at") is None, row.get("deadline_at") or 0, -(row.get("created_at") or 0)))
    return rows, note


def ask_list(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    rows, note = ask_rows(config)
    if rows is None:
        return 200, {"available": False, "reason": note}
    kept, counts = _filtered(query, rows, {"tab": lambda row: [row["tab"]]}, {"tab": "on_you"})
    return 200, _envelope(
        kept, counts, (cues.crew_path(config), ledger.ledger_path(config)), total=len(kept), note=note or None
    )


def watch_list(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    module = _module(WATCHES_MODULE)
    if module is None:
        return 200, {"available": False, "reason": "watches are not installed in this workbench"}
    reader, metrics = getattr(module, WATCHES_READER, None), getattr(module, WATCHES_METRICS, None)
    if reader is None:
        return 200, {"available": False, "reason": f"this workbench's watches module has no {WATCHES_READER}()"}
    listed = reader(config)
    if listed.get("available") is False:
        return 200, {"available": False, "reason": listed.get("reason") or "no watches yet"}
    since = int(time.time()) - RECENT_S
    rows = [
        {**scrub(item), "changed_24h": "yes" if (item.get("last_change_at") or 0) >= since else "no"}
        for item in listed.get("items", [])
    ]
    kept, counts = _filtered(query, rows, {
        "status": lambda row: [str(row.get("status"))],
        "changed_24h": lambda row: [row["changed_24h"]],
    })
    return 200, _envelope(
        kept, counts, (cues.crew_path(config),), total=len(kept), metrics=metrics(config) if metrics else None
    )


# Overview ----------------------------------------------------------------------------


def stop_state(config: WorkbenchConfig) -> dict[str, Any]:
    """Which scopes are paused, read the way the dispatcher reads them; `all` means the kill switch is on."""
    conn = cues._read(config)
    if conn is None:
        scopes: set[str] = set()
        if cues._paused_file(config).exists():
            scopes.add("all")
        return {"engaged": "all" in scopes, "scopes": sorted(scopes), "set_at": None, "set_by": None}
    try:
        scopes = cues._pause_scopes(conn, config)
        row = conn.execute("select set_by, set_at from control where key='pause:all'").fetchall()
    finally:
        conn.close()
    return {
        "engaged": "all" in scopes,
        "scopes": sorted(scopes),
        "set_by": row[0][0] if row else None,
        "set_at": row[0][1] if row else None,
    }


def _heartbeat(config: WorkbenchConfig) -> dict[str, Any] | None:
    conn = cues._read(config)
    if conn is None:
        return None
    try:
        row = conn.execute("select at, mode from heartbeat where id=1").fetchall()
    finally:
        conn.close()
    return {"at": row[0][0], "mode": row[0][1]} if row else None


def _need(kind: str, title: str, href: str, at: int | None, deadline_at: int | None = None, detail: str = "") -> dict[str, Any]:
    return {"kind": kind, "title": title, "detail": detail, "href": href, "at": at, "deadline_at": deadline_at}


def overview(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    now = int(time.time())
    since = now - RECENT_S
    needs: list[dict[str, Any]] = []
    cards: dict[str, Any] = {}

    asks, _ = ask_rows(config, ("on_you", "unconfirmed"))
    for ask in asks or []:
        if ask["tab"] in ("on_you", "unconfirmed"):
            needs.append(_need(
                "ask" if ask["tab"] == "on_you" else "unconfirmed_ask", ask.get("question") or "", f"#/asks?tab={ask['tab']}",
                ask.get("created_at"), ask.get("deadline_at"), f"If no answer: {ask.get('default_action')}",
            ))
    cards["asks_on_you"] = None if asks is None else sum(ask["tab"] == "on_you" for ask in asks)

    listed = cues.list_cues(config)
    if listed["available"]:
        runs = cues.list_runs(config, limit=ROW_LIMIT)["items"]
        queue = cues.queue_view(config, limit=ROW_LIMIT)["items"]
        by_id = {cue["id"]: cue for cue in listed["items"]}
        recent = [run for run in runs if (run["started_at"] or 0) >= since and run["mode"] != "upkeep"]
        for run in recent:
            if run["status"] in FAILED_RUNS:
                needs.append(_need("failed_run", f"Run {run['id']} of cue {run['cue_id']} ended {run['status']}",
                                   f"#/cues/runs?status={run['status']}", run["ended_at"] or run["started_at"],
                                   detail=(cap_tail(run["output_tail"]).splitlines() or [""])[-1][:200]))
            if run["proof"] in ("warning", "no_report"):
                needs.append(_need("proof_warning", f"Run {run['id']} of cue {run['cue_id']} claims done without proof",
                                   f"#/cues/runs?proof={run['proof']}", run["ended_at"], detail=run["proof_errors"] or ""))
        for cue in by_id.values():
            if cue["kind"] == "upkeep" or not cue["enabled"]:
                continue
            if cue["depth"] >= CHAIN_LIMIT:
                needs.append(_need("chain_limit", f"Cue {cue['id']} is at the chain limit ({cue['depth']} of {CHAIN_LIMIT})",
                                   "#/cues", cue["created_at"], detail=_title(cue["prompt"] or "")))
            if cue["source_trust"] != "internal" and cue["next_fire_at"]:
                needs.append(_need("external_cue", f"Cue {cue['id']} came from an outside source",
                                   f"#/cues?trust={cue['source_trust']}", cue["created_at"], cue["next_fire_at"],
                                   _title(cue["prompt"] or "")))
        cards.update(
            cues_active=sum(cue["kind"] != "upkeep" and bool(cue["enabled"]) for cue in by_id.values()),
            queue_open=len(queue),
            runs_24h=len(recent),
            failed_24h=sum(run["status"] in FAILED_RUNS for run in recent),
        )
    reminders_rows = _reminder_rows(config, now) or []
    for reminder in reminders_rows:
        if reminder["due"] == "due":
            needs.append(_need("reminder", reminder["title"], f"#/brain/note/{reminder['id']}", reminder["due_at"], reminder["due_at"]))
    cards["reminders_due"] = sum(row["due"] == "due" for row in reminders_rows)
    sessions = ledger.session_states(config)
    for session in sessions:
        if session.get("state") in STUCK_SESSIONS:
            needs.append(_need("session", f"Session {session['session_id'][:8]} in {session.get('repo') or 'an unknown repo'}",
                               f"#/crew?state={session['state']}", _epoch(session.get("state_at")),
                               detail=f"{session['state']}: {session.get('state_detail') or ''}".rstrip(": ")))
    cards["sessions_working"] = sum(session.get("state") == "working" for session in sessions)
    cards["sessions_waiting"] = sum(session.get("state") in STUCK_SESSIONS for session in sessions)

    needs.sort(key=lambda need: (need["deadline_at"] is None, need["deadline_at"] or 0, -(need["at"] or 0)))
    kept, counts = _filtered(query, needs, {"kind": lambda need: [need["kind"]]})
    return 200, _envelope(
        kept, counts, (cues.crew_path(config), ledger.ledger_path(config), config.brain_path), OVERVIEW_STALE_S,
        total=len(kept), cards=cards, strip=_strip(config, now), stop=stop_state(config),
    )


def _strip(config: WorkbenchConfig, now: int) -> list[dict[str, Any]]:
    """The health strip: one line per moving part, each with ok and a plain sentence."""
    beat = _heartbeat(config)
    st = cues.settings(config)
    if beat is None:
        dispatcher = {"name": "Dispatcher", "ok": False, "text": "has never run (run_cli.py cue tick, or install the timer)"}
    else:
        age = now - beat["at"]
        stale = age > (cues.HEARTBEAT_STALE_S if beat["mode"] == "server" else cues.LOCAL_TIMER_STALE_S)
        dispatcher = {"name": "Dispatcher", "ok": not stale, "text": f"{beat['mode']} mode, last pass {age // 60} min ago", "at": beat["at"]}
    timer = cues.timer_health(config, now)
    gaps = guard_report(config).get("telemetry_gaps", 0)
    return [
        dispatcher,
        {"name": "Timer", "ok": timer is None, "text": timer or "no problem found"},
        {"name": "Dispatcher settings", "ok": not st["errors"], "text": "; ".join(st["errors"]) or "valid"},
        {"name": "Guard telemetry", "ok": not gaps, "text": f"{gaps} event(s) could not be recorded" if gaps else "complete"},
    ]


ROUTES: dict[str, Callable[[WorkbenchConfig, dict[str, str]], tuple[int, Any]]] = {
    "/api/overview": overview,
    "/api/cues": cue_list,
    "/api/queue": queue_list,
    "/api/runs": run_list,
    "/api/reminders": reminder_list,
    "/api/crew": crew_list,
    "/api/guard": guard_list,
    "/api/asks": ask_list,
    "/api/watches": watch_list,
}
