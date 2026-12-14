"""Asks: questions waiting on a human or a crew member, each with a safe default and a deadline.

The table lives in .state/crew.sqlite beside the cue queue, so a queue item can wait on an answer.
The guard hooks file asks through unattended.file_ask, so the top level stays stdlib plus config.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import sys
import time
import unicodedata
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
# Stems of actions that reach other people; matched anywhere in a word, so "resend" and "reposted" count too.
OUTWARD = re.compile(
    r"(send|sent|post|merg|invit|publish|repl(y|ie)|e-?mail|push|deploy|comment|shar(e|ing)|forward|releas|upload|"
    r"messag|notif)",
    re.IGNORECASE,
)
# A word mixing ASCII letters with other letters, as in a homoglyph spelling of "send".
MIXED_SCRIPT = re.compile(r"(?=\w*[A-Za-z])(?=\w*[^\W\d_A-Za-z])\w+")
# Question words that say nothing about what is being asked, left out of the prior-decision overlap.
STOPWORDS = {"should", "which", "what", "when", "where", "this", "that", "with", "from", "have", "will", "would",
             "could", "does", "into", "about", "them", "they", "there", "their", "before", "after", "okay"}
PRIOR_COVERAGE = 0.8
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
MEMBERS_FILE = "members.json"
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
    # cues.crew_path, without importing cues: the prompt hook reads this on every turn.
    return config.workbench_home / "crew.sqlite"


def _open(config: WorkbenchConfig) -> sqlite3.Connection:
    config.workbench_home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(_path(config), timeout=DB_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma busy_timeout=2000")
    conn.executescript(SCHEMA)
    private(_path(config))
    return conn


def private(path: Path) -> None:
    """Owner-only crew.sqlite and its WAL files: asks hold the commands a run tried."""
    from .unattended import private as owner_only

    owner_only(path)


def _read(config: WorkbenchConfig) -> sqlite3.Connection | None:
    """A mode=ro connection, or None before anything was filed; it never creates or migrates the store."""
    path = _path(config)
    if not path.exists():
        return None
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=DB_TIMEOUT_S)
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
    outward: bool | None = None,
    external: bool | None = None,
    asked_by: str | None = None,
    session_id: str | None = None,
    run_id: str | None = None,
    repo: str | None = None,
    ask_anyway: bool = False,
    config: WorkbenchConfig | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """File an agent's ask, or return the prior decision that may already answer it.

    on is "human" or a crew member's name. A proceed default needs outward=False and external=False said
    explicitly: outward is an action that reaches other people, external one prompted by outside content.
    run_id is the cue run filing it; a blocking ask from a run queues the run's continuation to wake on the answer.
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
    if default_action == "proceed":
        if outward is not False or external is not False:
            raise AskError("proceed needs outward=false and external=false stated; otherwise use do_not_run or do_not_send")
        text = unicodedata.normalize("NFKC", f"{question}\n{context or ''}")
        # Format characters such as a soft hyphen are invisible and would split a word like "send".
        text = "".join(char for char in text if unicodedata.category(char) != "Cf")
        if OUTWARD.search(text) or MIXED_SCRIPT.search(text):
            raise AskError(
                "proceed cannot be the default for an action that reaches other people or came from outside; "
                "use do_not_run or do_not_send"
            )
    deadline_at = _deadline(deadline, now)
    refs = [str(ref) for ref in refs or [] if str(ref).strip()]
    if durable and not refs:
        raise AskError("a durable ask needs refs (a ticket key, file path, doc or channel) to cite in the decision note")
    on_kind, on_whom = ("human", None) if on in ("", "human") else ("member", on)
    if on_kind == "member" and on_whom not in _members(config):
        raise AskError(f"{on_whom!r} is not a declared crew member; ask a human (on=human) instead")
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
        run_item = _continuation(conn, run_id) if blocking and run_id else None
        ask_id, filed = _insert(conn, {
            "question": redact(question), "context": redact(context) if context else None, "refs": json.dumps(refs),
            "why_human": why_human, "default_action": default_action, "deadline_at": deadline_at, "on_kind": on_kind,
            "on_whom": on_whom, "asked_by": asked_by, "asked_session_id": session_id, "repo": repo, "run_id": run_id,
            "blocking": int(blocking), "durable": int(durable), "source": "agent", "created_at": now,
            "next_remind_at": now if on_kind == "human" else None, "status": "open",
            "dedupe_key": "\0".join(("agent", asker, hashlib.sha256(question.encode()).hexdigest())),
        })
        wake_item = _queue_wake(conn, run_item, ask_id, now) if run_item is not None and filed else None
    finally:
        conn.close()
    result: dict[str, Any] = {
        "id": ask_id, "filed": filed, "default_action": default_action, "deadline": _label(deadline_at),
        "deadline_at": deadline_at,
    }
    if not filed:
        result["note"] = "an open ask with the same question from the same asker already exists"
    if wake_item is not None:
        result["wake_queue_id"] = wake_item
        result["next"] = f"End your turn; queue item {wake_item} continues this task once ask {ask_id} is answered."
    else:
        result["next"] = f"Carry on with other work and check ask_status({ask_id}) later."
    return result


def _members(config: WorkbenchConfig) -> set[str]:
    """Crew member names declared in .state/crew/members.json (`{"members": [{"name": ...}]}`); none when it is absent."""
    from .cues import _declared

    data, error = _declared(config.workbench_home / "crew" / MEMBERS_FILE)
    if error:
        raise AskError(error)
    entries = data.get("members") if isinstance(data, dict) else None
    return {e["name"] for e in entries if isinstance(e, dict) and isinstance(e.get("name"), str)} if isinstance(entries, list) else set()


def _continuation(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row | None:
    """The queue item cue run run_id came from, or None when it is no cue run; refused past the chain cap."""
    from .cues import SCHEMA as CUES_SCHEMA
    from .watches import depth_cap

    conn.executescript(CUES_SCHEMA)
    if "run_key" in {row[1] for row in conn.execute("pragma table_info(runs)")}:
        where, key = "r.run_key=?", run_id
    else:
        try:
            where, key = "r.id=?", int(run_id)
        except ValueError:
            return None
    rows = conn.execute(
        "select q.cue_id, q.target, q.profile, q.prompt, q.prompt_hash, q.priority, q.chain_id, q.depth, q.refs "
        f"from runs r join queue q on q.id = r.queue_id where {where}",
        (key,),
    ).fetchall()
    if not rows:
        return None
    waiting = conn.execute(
        "select a.id from asks a join queue q on q.id = a.wake_queue_id where a.run_id=? and q.state='waiting'",
        (run_id,),
    ).fetchall()
    if waiting:
        raise AskError(f"this run already waits on ask {waiting[0][0]}; file this one with blocking=false")
    if rows[0]["depth"] + 1 > depth_cap():
        raise AskError(f"a continuation would pass the chain depth cap of {depth_cap()}; file with blocking=false")
    return rows[0]


def _queue_wake(conn: sqlite3.Connection, item: sqlite3.Row, ask_id: int, now: int) -> int:
    """Queue the continuation of a cue run's item, one level deeper, to start when ask_id settles."""
    with conn:
        # fire_at stays null, so unique(cue_id, fire_at) never merges a continuation with a scheduled fire.
        queue_id = conn.execute(
            "insert into queue(cue_id, target, profile, prompt, prompt_hash, priority, not_before, when_json, state, "
            "origin, chain_id, depth, refs, max_attempts, created_at) values(?,?,?,?,?,?,?,?,'waiting','ask',?,?,?,1,?)",
            (item["cue_id"], item["target"], item["profile"], item["prompt"], item["prompt_hash"], item["priority"], now,
             json.dumps({"ask": ask_id}), item["chain_id"], item["depth"] + 1, item["refs"], now),
        ).lastrowid
        conn.execute("update asks set wake_queue_id=? where id=?", (queue_id, ask_id))
    return queue_id


def _prior(question: str, repo: str | None, config: WorkbenchConfig) -> list[dict[str, Any]]:
    """Decision notes and trigger-matched rules that may already answer the question."""
    from .prompt_recall import prompt_hits
    from .rules import _tokens, rules_in_force

    found = [
        {"ref": f"brain#{hit['id']}", "text": " ".join(hit["content"].split())[:200]}
        for hit in prompt_hits(question, limit=10, config=config)
        if hit["kind"] == "decision" and _covers(hit["content"], question)
    ][:3]
    words = set(_tokens(question))
    for rule in rules_in_force(question, None, repo, 5, config, record=False).get("rules", []):
        if words & set(_tokens(rule.get("trigger"))):
            found.append({"ref": f"rule#{rule['id']}", "text": rule["statement"][:200]})
    return found


def _terms(text: str) -> set[str]:
    return {word[:5] for word in re.findall(r"[a-z0-9]{4,}", text.lower()) if word not in STOPWORDS}


def _covers(note: str, question: str) -> bool:
    """The note names most of what the question is about: a note on staging is no answer for production."""
    wanted = _terms(question)
    return bool(wanted) and len(wanted & _terms(note)) / len(wanted) >= PRIOR_COVERAGE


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
    from .unattended import ACTION_MAX_CHARS, unresumable

    default_action = _default(default_action)
    if default_action == "proceed":
        raise AskError("a guarded action cannot default to proceed")
    # Only a Bash command is kept whole, since a resume must name it; other tool inputs can carry file contents.
    action_json = json.dumps(action, sort_keys=True) if action is not None and action.get("tool") == "Bash" else None
    # A command no resume could take is not kept, so its approval never queues a resume that cannot start.
    if action_json is not None and unresumable(str(action.get("command") or "")):
        action_json = None
    if action_json is not None and len(action_json) > ACTION_MAX_CHARS:
        raise AskError(f"the action is over {ACTION_MAX_CHARS} characters, too long to file as an ask")
    now = int(time.time())
    conn = _open(config or default_config())
    try:
        ask_id, _filed = _insert(conn, {
            "question": redact(question), "why_human": why_human, "default_action": default_action,
            "deadline_at": now + GUARD_DEADLINE_S, "asked_by": run_id or session_id, "asked_session_id": session_id,
            "source": source, "rule": rule, "run_id": run_id, "cue_id": cue_id, "chain_id": chain_id,
            "cmd_sha256": cmd_sha256, "approval_hash": approval_hash,
            "action_json": action_json,
            "created_at": now, "next_remind_at": now, "status": "open",
            "dedupe_key": "\0".join(("guard", run_id or session_id or "", rule or "", cmd_sha256 or approval_hash)),
        })
    finally:
        conn.close()
    return ask_id


def _dict(row: sqlite3.Row) -> dict[str, Any]:
    ask = dict(row)
    # The guarded command stays in the store for the resume; readers see the redacted question instead.
    # Who asked and the dedupe key would let a reader withdraw another session's ask or file over it.
    for key in ("action_json", "asked_by", "asked_session_id", "dedupe_key"):
        ask.pop(key, None)
    ask["refs"] = json.loads(ask["refs"] or "[]")
    ask["deadline"] = _label(ask["deadline_at"])
    ask["if_no_answer"] = f"If no answer by {ask['deadline']}: {ask['default_action']}"
    return ask


def _stored(ask_id: int, config: WorkbenchConfig) -> sqlite3.Row | None:
    """The whole row, for this package only; readers get _dict's subset."""
    conn = _read(config)
    if conn is None:
        return None
    try:
        rows = conn.execute("select * from asks where id=?", (ask_id,)).fetchall()
    finally:
        conn.close()
    return rows[0] if rows else None


def get(ask_id: int, config: WorkbenchConfig | None = None) -> dict[str, Any] | None:
    """One ask as a plain dict, or None; read-only."""
    row = _stored(ask_id, config or default_config())
    return _dict(row) if row is not None else None


def status(ask_id: int, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """What the asker needs: the state, the answer or the default applied, and the line a wake would carry."""
    ask = get(ask_id, config)
    if ask is None:
        raise AskError(f"no ask {ask_id}")
    ask = _effective(ask, int(time.time()))
    keys = ("id", "status", "resolution", "answer", "approved", "answered_by", "answered_via", "default_action",
            "deadline", "if_no_answer", "brain_note_id")
    result = {key: ask[key] for key in keys}
    if not settled(ask):
        # A relayed chat answer is not an answer until a human confirms it.
        result.update(answer=None, approved=None)
    return {**result, "line": wake_line(ask)}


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


# Waiting on a human: open, or holding only a relayed chat answer.
PENDING_SQL = "(status='open' or (status='unconfirmed' and resolution='answered'))"


def _pending(ask: dict[str, Any]) -> bool:
    return ask["status"] == "open" or (ask["status"] == "unconfirmed" and ask["resolution"] == "answered")


def _effective(ask: dict[str, Any], now: int) -> dict[str, Any]:
    """The ask as it stands at now: past its deadline a pending ask has defaulted, even before a sweep wrote that."""
    if _pending(ask) and ask["deadline_at"] <= now:
        return {**ask, "status": "unconfirmed", "resolution": "defaulted"}
    return ask


def settled(ask: dict[str, Any]) -> bool:
    """Answered by a human or the addressed member, withdrawn, or defaulted; a relayed chat answer is not."""
    return ask["status"] == "resolved" or (ask["status"] == "unconfirmed" and ask["resolution"] == "defaulted")


_bench_secret: str | None = None


def bench_secret() -> str:
    """This process's bench secret, made on first use and held only in memory; the bench server passes it to answer."""
    global _bench_secret
    if _bench_secret is None:
        _bench_secret = secrets.token_urlsafe(32)
    return _bench_secret


def _at_terminal(ask_id: int, approve: bool | None) -> None:
    """A CLI answer needs an interactive terminal, and an approval the ask id typed back; a pty passes both."""
    if not sys.stdin.isatty():
        raise AskError("answering from the CLI needs an interactive terminal")
    if approve:
        typed = input(f"Approve ask {ask_id} for exactly the action it holds, once? Type {ask_id} to confirm: ")
        if typed.strip() != str(ask_id):
            raise AskError("the id typed back did not match; nothing was approved")


def answer(
    ask_id: int,
    text: str | None,
    *,
    by: str,
    via: str,
    approve: bool | None = None,
    config: WorkbenchConfig | None = None,
    now: int | None = None,
    bench_secret: str | None = None,
) -> dict[str, Any]:
    """Answer an ask. A guard ask takes approve from the bench or a terminal; a relayed chat answer stays unconfirmed.

    bench needs the bench server's in-memory secret and cli an interactive terminal. Both stop an agent's
    accidental answer, not a deliberate one: any process of this user can write crew.sqlite directly.
    """
    from .redaction import redact

    config = config or default_config()
    now = int(time.time()) if now is None else now
    if via not in CHANNELS:
        raise AskError(f"via must be one of {', '.join(CHANNELS)}")
    by = (by or "").strip()
    if not by:
        raise AskError("say who answered (by)")
    if via == "bench" and (_bench_secret is None or not hmac.compare_digest(bench_secret or "", _bench_secret)):
        raise AskError("a bench answer comes only from the bench server")
    conn = _open(config)
    try:
        rows = conn.execute("select * from asks where id=?", (ask_id,)).fetchall()
        if not rows:
            raise AskError(f"no ask {ask_id}")
        ask = rows[0]
        # An unconfirmed ask is still open to a human, who can confirm or overrule it.
        closed = ask["status"] == "resolved" or (ask["status"] == "unconfirmed" and via not in HUMAN_CHANNELS)
        if closed:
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
        if via == "chat" and ask["on_kind"] == "member":
            raise AskError(f"this ask is for {ask['on_whom']}, who answers it as a member")
        if via == "cli":
            _at_terminal(ask_id, approve)
        confirmed = via != "chat"
        with conn:
            changed = conn.execute(
                "update asks set status=?, resolution='answered', answer=?, approved=?, answered_by=?, answered_via=?, "
                "answered_at=?, delivered_at=null, next_remind_at=case when ? then null else next_remind_at end, "
                "dedupe_key=case when ? then null else dedupe_key end where id=? and status=?",
                ("resolved" if confirmed else "unconfirmed", redact(text), None if approve is None else int(approve),
                 by, via, now, confirmed, confirmed, ask_id, ask["status"]),
            ).rowcount
        if not changed:
            raise AskError(f"ask {ask_id} changed while answering; read it again")
        result: dict[str, Any] = {"id": ask_id, "status": "resolved" if confirmed else "unconfirmed", "resolution": "answered"}
        if not confirmed:
            result["note"] = "a relayed chat answer waits for a human to confirm it on the bench or the CLI"
        if via in HUMAN_CHANNELS and ask["durable"]:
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


def answer_ask(
    ask_id: int,
    text: str | None,
    *,
    answered_by: str,
    via: str,
    approve: bool | None = None,
    config: WorkbenchConfig | None = None,
    bench_secret: str | None = None,
) -> dict[str, Any]:
    """answer() under the name and keywords the bench calls."""
    return answer(ask_id, text, by=answered_by, via=via, approve=approve, config=config, bench_secret=bench_secret)


def withdraw(ask_id: int, by: str, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """The asker takes back an open ask it no longer needs; the guard's asks are not the run's to withdraw."""
    conn = _open(config or default_config())
    try:
        with conn:
            changed = conn.execute(
                "update asks set status='resolved', resolution='withdrawn', answered_by=?, answered_at=?, "
                "next_remind_at=null, dedupe_key=null where id=? and status='open' and source != 'guard' and asked_by=?",
                (by, int(time.time()), ask_id, by),
            ).rowcount
    finally:
        conn.close()
    if not changed:
        raise AskError(f"ask {ask_id} is not an open ask {by!r} filed, or the guard filed it")
    return {"id": ask_id, "status": "resolved", "resolution": "withdrawn"}


def wake_line(ask: dict[str, Any] | sqlite3.Row) -> str:
    """The line an asker gets once its ask settles; empty until then."""
    if not settled(ask):
        return ""
    if ask["resolution"] == "defaulted":
        return f"[ask:{ask['id']}] no answer by {_label(ask['deadline_at'])}: apply default \"{ask['default_action']}\""
    if ask["resolution"] == "withdrawn":
        return f"[ask:{ask['id']}] withdrawn"
    if ask["answered_via"] == "member":
        return f"[ask:{ask['id']}] answered by member {ask['answered_by']}: {ask['answer']}"
    return f"[ask:{ask['id']}] answered by {ask['answered_by']}: {ask['answer']}"


def brief(session_id: str, config: WorkbenchConfig | None = None) -> str:
    """Settled asks this session filed and has not been shown; each is shown once.

    The prompt hook runs this on every turn, so it reads with mode=ro and writes only when it has a line to show.
    """
    config = config or default_config()
    now = int(time.time())
    conn = _read(config) if session_id else None
    if conn is None:
        return ""
    try:
        rows = conn.execute(
            "select * from asks where asked_session_id=? and delivered_at is null and (status != 'open' or deadline_at <= ?) "
            "order by id",
            (session_id, now),
        ).fetchall()
    finally:
        conn.close()
    asks = [ask for ask in (_effective(dict(row), now) for row in rows) if settled(ask)]
    if not asks:
        return ""
    conn = _open(config)
    try:
        with conn:
            conn.executemany("update asks set delivered_at=? where id=?", [(now, ask["id"]) for ask in asks])
    finally:
        conn.close()
    return "\n".join(wake_line(ask) for ask in asks)


# Called by the cue dispatcher on its own connection to crew.sqlite.


def state_of(conn: sqlite3.Connection, ask_id: int) -> str | None:
    """'settled' once the asker may act on the ask, 'open' until then, None when there is no such ask."""
    if not conn.execute("select 1 from sqlite_master where name='asks'").fetchall():
        return None
    rows = conn.execute("select status, resolution, deadline_at from asks where id=?", (ask_id,)).fetchall()
    if not rows:
        return None
    ask = _effective(dict(zip(("status", "resolution", "deadline_at"), rows[0])), int(time.time()))
    return "settled" if settled(ask) else "open"


def wake(conn: sqlite3.Connection, ask_id: int, queue_id: int) -> str:
    """The answer line for a queue item that waited on the ask, recording which item it woke."""
    with conn:
        conn.execute("update asks set wake_queue_id=? where id=?", (queue_id, ask_id))
    rows = conn.execute(
        "select id, status, resolution, answer, answered_by, answered_via, deadline_at, default_action from asks where id=?",
        (ask_id,),
    ).fetchall()
    keys = ("id", "status", "resolution", "answer", "answered_by", "answered_via", "deadline_at", "default_action")
    return wake_line(_effective(dict(zip(keys, rows[0])), int(time.time())))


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
    if last is not None:
        # After a quiet night the held reminders would all be due at 08:00; keep them an hour apart.
        step = max(step, last + 3600)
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
                f"select id from asks where {PENDING_SQL} and deadline_at <= ?", (now,)
            ).fetchall()]
            conn.executemany(
                "update asks set status='unconfirmed', resolution='defaulted', answered_at=?, next_remind_at=null, "
                f"dedupe_key=null where id=? and {PENDING_SQL}",
                [(now, ask_id) for ask_id in expired],
            )
            conn.execute(
                f"delete from asks where not {PENDING_SQL} and coalesce(answered_at, created_at) < ?", (now - RETENTION_S,)
            )
        report["expired"] = expired
        if deliver is None:
            return report
        quiet = _quiet_until(now)
        due = conn.execute(
            f"select * from asks where {PENDING_SQL} and on_kind='human' and next_remind_at <= ? order by id", (now,)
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
