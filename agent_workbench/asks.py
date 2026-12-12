"""Asks: questions waiting on a human or a crew member, each with a safe default and a deadline.

The table lives in .state/crew.sqlite beside the cue queue, so a queue item can wait on an answer.
The guard hooks file asks through unattended.file_ask, so the top level stays stdlib plus config.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .config import WorkbenchConfig, default_config

DEFAULT_ACTIONS = ("do_not_run", "do_not_send", "hold", "proceed")
# The values the guard filed before this enum existed.
LEGACY_DEFAULTS = {"skip": "do_not_run", "wait": "hold"}
STATUSES = ("open", "unconfirmed", "resolved")
CHANNELS = ("bench", "cli", "chat", "member")
HUMAN_CHANNELS = ("bench", "cli")
TABS = ("on_you", "others", "unconfirmed", "resolved")
# Words for an action that reaches other people; such an ask may not default to proceed.
OUTWARD = re.compile(
    r"\b(send(s|ing)?|sent|post(s|ed|ing)?|merg(e|es|ed|ing)|invit(e|es|ed|ing)|publish(es|ed|ing)?|"
    r"repl(y|ies|ied|ying)|e-?mail(s|ed|ing)?)\b",
    re.IGNORECASE,
)
# An answer that tells agents how to behave next time, worth keeping as a rule.
BEHAVIOUR = re.compile(r"\b(don'?t|do not|never|always|no need to|stop) (ask|check|wait|bother)|\bjust (do|go|run)\b", re.IGNORECASE)
GUARD_DEADLINE_S = 24 * 3600
RETENTION_S = 90 * 86400
# Reminders go out at filing, +1 h and +4 h, then daily at 09:00, plus 30 min before the deadline.
REMIND_AFTER_S = (0, 3600, 4 * 3600)
DAILY_HOUR = 9
PRE_DEADLINE_S = 1800
QUIET_FROM, QUIET_UNTIL = 20, 8
RETRY_S = 300
ASK_TITLE = "agent-workbench ask"
DB_TIMEOUT_S = 2

SCHEMA = """
create table if not exists asks(
  id integer primary key, question text not null, context text, refs text not null default '[]',
  why_human text not null, default_action text not null, deadline_at integer not null,
  on_kind text not null default 'human', on_whom text, asked_by text, asked_session_id text, repo text,
  blocking integer not null default 0, durable integer not null default 0, source text not null default 'agent',
  guard_event_id integer, rule text, run_id text, cue_id text, chain_id text, cmd_sha256 text,
  approval_hash text, action_json text, created_at integer not null, last_reminded_at integer,
  remind_count integer not null default 0, next_remind_at integer, status text not null default 'open',
  resolution text, answer text, approved integer, answered_by text, answered_via text, answered_at integer,
  delivered_at integer, consumed_at integer, wake_queue_id integer, prior_note_id integer, brain_note_id integer,
  rule_id integer, dedupe_key text unique);
create index if not exists asks_status on asks(status, deadline_at);
"""


class AskError(ValueError):
    """A request the asks store refuses, with a message for the caller."""


def _path(config: WorkbenchConfig) -> Path:
    from .cues import crew_path

    return crew_path(config)


def _open(config: WorkbenchConfig) -> sqlite3.Connection:
    config.workbench_home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_path(config), timeout=DB_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma busy_timeout=2000")
    conn.executescript(SCHEMA)
    return conn


def _read(config: WorkbenchConfig) -> sqlite3.Connection | None:
    """A read-only connection, or None before anything was filed."""
    from .graph import connect_readonly

    if not _path(config).exists():
        return None
    conn = connect_readonly(_path(config))
    conn.row_factory = sqlite3.Row
    if not conn.execute("select 1 from sqlite_master where name='asks'").fetchall():
        conn.close()
        return None
    return conn


def _label(epoch: int) -> str:
    return time.strftime("%a %d %b %H:%M", time.localtime(epoch))


def _deadline(value: str | int, now: int) -> int:
    from .brain import parse_due

    try:
        epoch = value if isinstance(value, int) and not isinstance(value, bool) else parse_due(str(value))
    except ValueError as exc:
        raise AskError(str(exc)) from None
    if epoch <= now:
        raise AskError(f"the deadline {_label(epoch)} has already passed")
    return epoch


def _default(value: str) -> str:
    value = LEGACY_DEFAULTS.get(value, value)
    if value not in DEFAULT_ACTIONS:
        raise AskError(f"default_action must be one of {', '.join(DEFAULT_ACTIONS)}")
    return value


def _insert(conn: sqlite3.Connection, row: dict[str, Any]) -> tuple[int, bool]:
    """(id, filed) for row; an open ask with the same dedupe_key is returned instead of a second one."""
    columns = ", ".join(row)
    with conn:
        cursor = conn.execute(
            f"insert into asks({columns}) values({', '.join('?' * len(row))}) on conflict(dedupe_key) do nothing",
            tuple(row.values()),
        )
        # An ignored insert leaves lastrowid at the connection's previous row, so check rowcount.
        if cursor.rowcount:
            return cursor.lastrowid, True
        return conn.execute("select id from asks where dedupe_key=?", (row["dedupe_key"],)).fetchall()[0][0], False


def file(
    question: str,
    why_human: str,
    default_action: str,
    deadline: str | int,
    *,
    context: str | None = None,
    refs: list[str] | None = None,
    on: str = "human",
    blocking: bool = False,
    durable: bool = False,
    outward: bool = False,
    external: bool = False,
    asked_by: str | None = None,
    session_id: str | None = None,
    repo: str | None = None,
    ask_anyway: bool = False,
    config: WorkbenchConfig | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """File an agent's ask, or return the prior decision that may already answer it.

    on is "human" or a crew member's name. outward marks an action that reaches other people and external
    one prompted by outside content; either refuses a proceed default.
    """
    from .redaction import redact

    config = config or default_config()
    now = int(time.time()) if now is None else now
    question, why_human = question.strip(), (why_human or "").strip()
    if not question:
        raise AskError("the question is empty")
    if not why_human:
        raise AskError(
            "why_human is required: name what you cannot decide yourself (authority, a missing fact, taste, "
            "or something irreversible). If none applies, decide it yourself instead of asking."
        )
    default_action = _default(default_action)
    text = f"{question}\n{context or ''}"
    if default_action == "proceed" and (outward or external or OUTWARD.search(text)):
        raise AskError(
            "proceed cannot be the default for an action that reaches other people or came from outside; "
            "use do_not_run or do_not_send"
        )
    deadline_at = _deadline(deadline, now)
    refs = [str(ref) for ref in refs or [] if str(ref).strip()]
    if durable and not refs:
        raise AskError("a durable ask needs refs (a ticket key, file path, doc or channel) to cite in the decision note")
    on_kind, on_whom = ("human", None) if on in ("", "human") else ("member", on)
    prior = [] if ask_anyway else _prior(question, repo, config)
    if prior:
        return {
            "filed": False,
            "prior": prior,
            "hint": "A stored decision or rule may already answer this. Read it; file again with ask_anyway=true only if it does not.",
        }
    asker = asked_by or session_id or ""
    conn = _open(config)
    try:
        ask_id, filed = _insert(conn, {
            "question": redact(question), "context": redact(context) if context else None, "refs": json.dumps(refs),
            "why_human": why_human, "default_action": default_action, "deadline_at": deadline_at, "on_kind": on_kind,
            "on_whom": on_whom, "asked_by": asked_by, "asked_session_id": session_id, "repo": repo,
            "blocking": int(blocking), "durable": int(durable), "source": "agent", "created_at": now,
            "next_remind_at": now if on_kind == "human" else None, "status": "open",
            "dedupe_key": "\0".join(("agent", asker, hashlib.sha256(question.encode()).hexdigest())),
        })
    finally:
        conn.close()
    result: dict[str, Any] = {
        "id": ask_id, "filed": filed, "default_action": default_action, "deadline": _label(deadline_at),
        "deadline_at": deadline_at,
    }
    if not filed:
        result["note"] = "an open ask with the same question from the same asker already exists"
    result["next"] = (
        f"End your turn; a queue item with when={{\"ask\": {ask_id}}} wakes on the answer."
        if blocking else f"Carry on with other work and check ask_status({ask_id}) later."
    )
    return result


def _prior(question: str, repo: str | None, config: WorkbenchConfig) -> list[dict[str, Any]]:
    """Decision notes and trigger-matched rules that may already answer the question."""
    from .prompt_recall import prompt_hits
    from .rules import _tokens, rules_in_force

    found = [
        {"ref": f"brain#{hit['id']}", "text": " ".join(hit["content"].split())[:200]}
        for hit in prompt_hits(question, limit=10, config=config)
        if hit["kind"] == "decision"
    ][:3]
    words = set(_tokens(question))
    for rule in rules_in_force(question, None, repo, 5, config, record=False).get("rules", []):
        if words & set(_tokens(rule.get("trigger"))):
            found.append({"ref": f"rule#{rule['id']}", "text": rule["statement"][:200]})
    return found


def file_guard(
    question: str,
    why_human: str,
    default_action: str,
    approval_hash: str,
    *,
    action: dict | None = None,
    source: str = "guard",
    rule: str | None = None,
    cmd_sha256: str | None = None,
    run_id: str | None = None,
    session_id: str | None = None,
    cue_id: str | None = None,
    chain_id: str | None = None,
    config: WorkbenchConfig | None = None,
) -> int:
    """An ask bound to the hash of one guarded action; an open one for the same (run, rule, command) is reused."""
    from .redaction import redact

    if not why_human.strip():
        raise AskError("an ask needs why_human")
    default_action = _default(default_action)
    if default_action == "proceed":
        raise AskError("a guarded action cannot default to proceed")
    now = int(time.time())
    conn = _open(config or default_config())
    try:
        ask_id, _filed = _insert(conn, {
            "question": redact(question), "why_human": why_human, "default_action": default_action,
            "deadline_at": now + GUARD_DEADLINE_S, "asked_by": run_id or session_id, "asked_session_id": session_id,
            "source": source, "rule": rule, "run_id": run_id, "cue_id": cue_id, "chain_id": chain_id,
            "cmd_sha256": cmd_sha256, "approval_hash": approval_hash,
            "action_json": json.dumps(action, sort_keys=True) if action is not None else None,
            "created_at": now, "next_remind_at": now, "status": "open",
            "dedupe_key": "\0".join(("guard", run_id or session_id or "", rule or "", cmd_sha256 or approval_hash)),
        })
    finally:
        conn.close()
    return ask_id


def _dict(row: sqlite3.Row) -> dict[str, Any]:
    ask = dict(row)
    ask["refs"] = json.loads(ask["refs"] or "[]")
    ask["deadline"] = _label(ask["deadline_at"])
    ask["if_no_answer"] = f"If no answer by {ask['deadline']}: {ask['default_action']}"
    return ask


def get(ask_id: int, config: WorkbenchConfig | None = None) -> dict[str, Any] | None:
    """One ask as a plain dict, or None; read-only."""
    conn = _read(config or default_config())
    if conn is None:
        return None
    try:
        rows = conn.execute("select * from asks where id=?", (ask_id,)).fetchall()
    finally:
        conn.close()
    return _dict(rows[0]) if rows else None


def status(ask_id: int, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """What the asker needs: the state, the answer or the default applied, and the line a wake would carry."""
    ask = get(ask_id, config)
    if ask is None:
        raise AskError(f"no ask {ask_id}")
    keys = ("id", "status", "resolution", "answer", "approved", "answered_by", "answered_via", "default_action",
            "deadline", "if_no_answer", "brain_note_id")
    return {**{key: ask[key] for key in keys}, "line": wake_line(ask)}


def list_asks(config: WorkbenchConfig | None = None, tab: str | None = None, limit: int = 100) -> dict[str, Any]:
    """Asks for the bench and CLI, newest first; tab is on_you, others, unconfirmed or resolved. Read-only."""
    if tab is not None and tab not in TABS:
        raise AskError(f"tab must be one of {', '.join(TABS)}")
    conn = _read(config or default_config())
    if conn is None:
        return {"available": False, "reason": "no asks filed yet", "items": []}
    where = {
        None: ("1=1", ()),
        "on_you": ("status='open' and on_kind='human'", ()),
        "others": ("status='open' and on_kind='member'", ()),
        "unconfirmed": ("status='unconfirmed'", ()),
        "resolved": ("status='resolved'", ()),
    }[tab]
    try:
        rows = conn.execute(f"select * from asks where {where[0]} order by id desc limit ?", (*where[1], limit)).fetchall()
    finally:
        conn.close()
    return {"available": True, "items": [_dict(row) for row in rows]}


def _answerers(config: WorkbenchConfig) -> list[str]:
    """Chat senders whose answers count, from the human-declared .state/crew/answerers.json."""
    from .cues import _declared, crew_dir

    listed, error = _declared(crew_dir(config) / "answerers.json")
    if error:
        raise AskError(error)
    return [name for name in listed or [] if isinstance(name, str)]


def answer(
    ask_id: int,
    text: str | None,
    *,
    by: str,
    via: str,
    approve: bool | None = None,
    config: WorkbenchConfig | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Answer an ask. A guard ask takes approve from a human channel; a chat sender off the allowlist lands unconfirmed."""
    from .redaction import redact

    config = config or default_config()
    now = int(time.time()) if now is None else now
    if via not in CHANNELS:
        raise AskError(f"via must be one of {', '.join(CHANNELS)}")
    by = (by or "").strip()
    if not by:
        raise AskError("say who answered (by)")
    conn = _open(config)
    try:
        rows = conn.execute("select * from asks where id=?", (ask_id,)).fetchall()
        if not rows:
            raise AskError(f"no ask {ask_id}")
        ask = rows[0]
        # An unconfirmed ask is still open to a human, who can confirm or overrule it.
        settled = ask["status"] == "resolved" or (ask["status"] == "unconfirmed" and via not in HUMAN_CHANNELS)
        if settled:
            raise AskError(f"ask {ask_id} is already {ask['status']}")
        if ask["approval_hash"]:
            if via not in HUMAN_CHANNELS:
                raise AskError("a guard ask is answered only from the bench or the CLI")
            if approve is None:
                raise AskError("a guard ask needs approve or reject")
            text = (text or "").strip() or ("approved" if approve else "rejected")
        elif approve is not None:
            raise AskError("approve applies only to an ask the guard filed")
        text = (text or "").strip()
        if not text:
            raise AskError("the answer is empty")
        if via == "member":
            if ask["on_kind"] != "member":
                raise AskError("this ask is for a human; a member cannot answer it")
            if by != ask["on_whom"]:
                raise AskError(f"only {ask['on_whom']} may answer this ask")
        confirmed = via != "chat" or by in _answerers(config)
        with conn:
            changed = conn.execute(
                "update asks set status=?, resolution='answered', answer=?, approved=?, answered_by=?, answered_via=?, "
                "answered_at=?, delivered_at=null, next_remind_at=null, dedupe_key=null where id=? and status=?",
                ("resolved" if confirmed else "unconfirmed", redact(text), None if approve is None else int(approve),
                 by, via, now, ask_id, ask["status"]),
            ).rowcount
        if not changed:
            raise AskError(f"ask {ask_id} changed while answering; read it again")
        result: dict[str, Any] = {"id": ask_id, "status": "resolved" if confirmed else "unconfirmed", "resolution": "answered"}
        if not confirmed:
            result["note"] = f"{by} is not in .state/crew/answerers.json, so the answer waits for a human to confirm"
        if confirmed and ask["durable"]:
            note = _remember(ask, redact(text), by, via, now, config)
            if note.get("id"):
                with conn:
                    conn.execute("update asks set brain_note_id=? where id=?", (note["id"], ask_id))
            result["decision_note"] = note
        if BEHAVIOUR.search(text):
            result["offer_rule"] = (
                "This answer says how agents should behave next time; offer it as brain_rule_remember "
                "with the narrowest scope that explains it."
            )
        return result
    finally:
        conn.close()


def _remember(ask: sqlite3.Row, text: str, by: str, via: str, now: int, config: WorkbenchConfig) -> dict[str, Any]:
    """The decision note for a durable ask; refs are its sources, since the ask itself is deleted after 90 days."""
    from .brain import remember

    refs = json.loads(ask["refs"] or "[]")
    content = (
        f"Decision: {ask['question']}\nAnswer: {text}\n"
        f"Answered by {by} via {via} on {time.strftime('%Y-%m-%d', time.localtime(now))}.\n"
        f"Sources: {', '.join(refs)}"
    )
    return remember(
        content, "decision", ask["repo"], ["ask", *refs], config,
        supersedes=[ask["prior_note_id"]] if ask["prior_note_id"] else None,
    )


def withdraw(ask_id: int, by: str, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """The asker takes back an open ask it no longer needs."""
    conn = _open(config or default_config())
    try:
        with conn:
            changed = conn.execute(
                "update asks set status='resolved', resolution='withdrawn', answered_by=?, answered_at=?, "
                "next_remind_at=null, dedupe_key=null where id=? and status='open' and asked_by=?",
                (by, int(time.time()), ask_id, by),
            ).rowcount
    finally:
        conn.close()
    if not changed:
        raise AskError(f"ask {ask_id} is not an open ask filed by {by!r}")
    return {"id": ask_id, "status": "resolved", "resolution": "withdrawn"}


def wake_line(ask: dict[str, Any] | sqlite3.Row) -> str:
    """The line an asker gets once its ask settles; empty while it is open."""
    if ask["status"] == "open":
        return ""
    if ask["resolution"] == "defaulted":
        return f"[ask:{ask['id']}] no answer by {_label(ask['deadline_at'])}: apply default \"{ask['default_action']}\""
    if ask["resolution"] == "withdrawn":
        return f"[ask:{ask['id']}] withdrawn"
    unconfirmed = " (unconfirmed: not from a listed answerer)" if ask["status"] == "unconfirmed" else ""
    return f"[ask:{ask['id']}] answered{unconfirmed} by {ask['answered_by']}: {ask['answer']}"


def brief(session_id: str, config: WorkbenchConfig | None = None) -> str:
    """Settled asks this session filed and has not been shown; each is shown once."""
    config = config or default_config()
    if not session_id or not _path(config).exists():
        return ""
    conn = _open(config)
    try:
        rows = conn.execute(
            "select * from asks where asked_session_id=? and status != 'open' and delivered_at is null order by id",
            (session_id,),
        ).fetchall()
        if rows:
            with conn:
                conn.executemany("update asks set delivered_at=? where id=?", [(int(time.time()), row["id"]) for row in rows])
    finally:
        conn.close()
    return "\n".join(wake_line(row) for row in rows)


# Called by the cue dispatcher on its own connection to crew.sqlite.


def state_of(conn: sqlite3.Connection, ask_id: int) -> str | None:
    """The ask's status, or None when there is no such ask."""
    if not conn.execute("select 1 from sqlite_master where name='asks'").fetchall():
        return None
    rows = conn.execute("select status from asks where id=?", (ask_id,)).fetchall()
    return rows[0][0] if rows else None


def wake(conn: sqlite3.Connection, ask_id: int, queue_id: int) -> str:
    """The answer line for a queue item that waited on the ask, recording which item it woke."""
    with conn:
        conn.execute("update asks set wake_queue_id=? where id=?", (queue_id, ask_id))
    rows = conn.execute(
        "select id, status, resolution, answer, answered_by, deadline_at, default_action from asks where id=?", (ask_id,)
    ).fetchall()
    keys = ("id", "status", "resolution", "answer", "answered_by", "deadline_at", "default_action")
    return wake_line(dict(zip(keys, rows[0])))


# Approvals (the guard's asks) ----------------------------------------------------


def approval(ask_id: int, digest: str, config: WorkbenchConfig | None = None) -> str:
    """Use an approval once: 'ok' when approved for exactly this digest, else why not (open, rejected, used, changed)."""
    conn = _open(config or default_config())
    try:
        rows = conn.execute("select * from asks where id=?", (ask_id,)).fetchall()
        if not rows:
            raise AskError(f"no ask {ask_id}")
        ask = rows[0]
        if ask["approved"] != 1 or ask["status"] != "resolved":
            return "open" if ask["status"] == "open" else "rejected"
        if digest != ask["approval_hash"]:
            with conn:
                conn.execute(
                    "update asks set resolution='superseded', consumed_at=? where id=?", (int(time.time()), ask_id)
                )
            return "changed"
        with conn:
            used = conn.execute(
                "update asks set consumed_at=? where id=? and consumed_at is null", (int(time.time()), ask_id)
            ).rowcount
        return "ok" if used else "used"
    finally:
        conn.close()


# Deadlines and reminders (run from reminders.notify_due) ----------------------------


def _next_daily(after: int) -> int:
    moment = datetime.fromtimestamp(after).replace(hour=DAILY_HOUR, minute=0, second=0, microsecond=0)
    if moment.timestamp() <= after:
        moment += timedelta(days=1)
    return int(moment.timestamp())


def next_remind(created_at: int, sent: int, last: int | None, deadline_at: int) -> int | None:
    """When the next reminder is due after `sent` have gone out, or None when only the deadline is left."""
    step = created_at + REMIND_AFTER_S[sent] if sent < len(REMIND_AFTER_S) else _next_daily(last or created_at)
    before = deadline_at - PRE_DEADLINE_S
    if last is None or last < before:
        step = min(step, before)
    return step if step < deadline_at else None


def _quiet_until(now: int) -> int | None:
    """08:00 when now falls in the 20:00-08:00 quiet window, else None."""
    moment = datetime.fromtimestamp(now)
    if QUIET_UNTIL <= moment.hour < QUIET_FROM:
        return None
    wake_at = moment.replace(hour=QUIET_UNTIL, minute=0, second=0, microsecond=0)
    if moment.hour >= QUIET_FROM:
        wake_at += timedelta(days=1)
    return int(wake_at.timestamp())


def sweep(
    config: WorkbenchConfig | None = None,
    now: int | None = None,
    deliver: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Apply the default to asks past their deadline, send the reminders due, and drop settled asks after 90 days.

    deliver shows one reminder and returns an error text or None; without it no reminder is sent.
    """
    config = config or default_config()
    now = int(time.time()) if now is None else now
    report: dict[str, Any] = {"expired": [], "reminded": [], "failed": []}
    if not _path(config).exists():
        return report
    conn = _open(config)
    try:
        with conn:
            expired = [row[0] for row in conn.execute(
                "select id from asks where status='open' and deadline_at <= ?", (now,)
            ).fetchall()]
            conn.executemany(
                "update asks set status='unconfirmed', resolution='defaulted', answered_at=?, next_remind_at=null, "
                "dedupe_key=null where id=? and status='open'",
                [(now, ask_id) for ask_id in expired],
            )
            conn.execute(
                "delete from asks where status != 'open' and coalesce(answered_at, created_at) < ?", (now - RETENTION_S,)
            )
        report["expired"] = expired
        if deliver is None:
            return report
        quiet = _quiet_until(now)
        due = conn.execute(
            "select * from asks where status='open' and on_kind='human' and next_remind_at <= ? order by id", (now,)
        ).fetchall()
        for ask in due:
            if quiet is not None:
                with conn:
                    conn.execute(
                        "update asks set next_remind_at=? where id=? and next_remind_at=?",
                        (quiet if quiet < ask["deadline_at"] else None, ask["id"], ask["next_remind_at"]),
                    )
                continue
            # Claim the reminder first, so a second sweep running at the same time skips it.
            with conn:
                claimed = conn.execute(
                    "update asks set next_remind_at=? where id=? and next_remind_at=?",
                    (now + RETRY_S, ask["id"], ask["next_remind_at"]),
                ).rowcount
            if not claimed:
                continue
            error = deliver(f"[ask:{ask['id']}] {' '.join(ask['question'].split())[:150]} | {_dict(ask)['if_no_answer']}")
            if error:
                report["failed"].append({"ask": ask["id"], "error": error})
                continue
            sent = ask["remind_count"] + 1
            with conn:
                conn.execute(
                    "update asks set remind_count=?, last_reminded_at=?, next_remind_at=? where id=?",
                    (sent, now, next_remind(ask["created_at"], sent, now, ask["deadline_at"]), ask["id"]),
                )
            report["reminded"].append(ask["id"])
    finally:
        conn.close()
    return report
