"""The bench's writes: the kill switch, resume, pause, cancel and answering an ask.

Each action calls an existing module function and runs no SQL of its own. The handler in
bench_server checks session, Origin, CSRF token and content type before `run` is called.
Every attempt gets a bench_audit row before the action and its result after it; the bench
never deletes from that table. A guard event per attempt also puts writes in the Guard tab.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from contextlib import closing
from typing import Any, Callable

from . import cues
from .bench_crew import ASKS_ANSWER, ASKS_MODULE, _module, redact_structure
from .config import WorkbenchConfig
from .guards import _guard_log
from .redaction import redact

RESUME_WORD = "resume"
AUDIT_FILE = "bench-audit.sqlite"
AUDIT_SCHEMA = (
    "create table if not exists bench_audit("
    "id integer primary key, at integer not null, actor text not null, action text not null, target text, "
    "payload_redacted text, result text not null, remote text, finished_at integer)"
)
# One operator per bench until remote access adds per-person identities.
ACTOR = "bench"
PAYLOAD_CHARS = 2000
MAX_ID = 2**63 - 1
# Redacting and storing the payload recurse; a deeper body is refused before either runs.
MAX_DEPTH = 8


class ActionError(ValueError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _text(body: dict[str, Any], name: str) -> str | None:
    value = body.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ActionError(400, f"{name} must be a non-empty string")
    return value.strip()


def _id(body: dict[str, Any], name: str) -> int | None:
    value = body.get(name)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= MAX_ID:
        raise ActionError(400, f"{name} must be an integer from 1 to {MAX_ID}")
    return value


def _scope(body: dict[str, Any]) -> tuple[str | None, str | None, str]:
    member, chain = _text(body, "member"), _text(body, "chain")
    if member and chain:
        raise ActionError(400, "give member or chain, not both")
    label = f"member:{member}" if member else f"chain:{chain}" if chain else "all"
    return member, chain, label


def stop(config: WorkbenchConfig, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Pause everything and stop running groups: the safe direction, so it needs no --allow-writes."""
    return "all", cues.pause(config, hard=True, set_by="bench")


def resume(config: WorkbenchConfig, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    member, chain, label = _scope(body)
    if body.get("confirm") != RESUME_WORD:
        raise ActionError(400, f'type "{RESUME_WORD}" to confirm')
    return label, cues.resume(config, member=member, chain=chain)


def pause(config: WorkbenchConfig, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    member, chain, label = _scope(body)
    return label, cues.pause(config, member=member, chain=chain, set_by="bench")


def cancel(config: WorkbenchConfig, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    item_id, cue_id = _id(body, "item_id"), _id(body, "cue_id")
    if (item_id is None) == (cue_id is None):
        raise ActionError(400, "give exactly one of item_id or cue_id")
    target = f"cue:{cue_id}" if cue_id else f"queue:{item_id}"
    return target, cues.kill(config, item_id=item_id, cue_id=cue_id)


def answer(config: WorkbenchConfig, body: dict[str, Any], ask_secret: str | None = None) -> tuple[str, dict[str, Any]]:
    """A text answer, or approve true/false for an ask the guard filed; ask_secret is the server's, for asks.answer."""
    ask_id, text, store, approve = _id(body, "id"), _text(body, "answer"), body.get("store"), body.get("approve")
    if ask_id is None:
        raise ActionError(400, "id is required")
    if approve is not None and not isinstance(approve, bool):
        raise ActionError(400, "approve must be true or false")
    if approve is None and text is None:
        raise ActionError(400, "give an answer, or approve true or false")
    target = f"{store}-ask:{ask_id}"
    module = _module(ASKS_MODULE)
    if store == "guard":
        if module is not None:
            raise ActionError(409, "guard asks now live in the asks store; reload the page")
        if approve is None:
            raise ActionError(400, "a guard ask is answered with approve true or false")
        from .unattended import answer_ask

        if not answer_ask(ask_id, approve, config):
            raise ActionError(409, f"guard ask {ask_id} is not open")
        return target, {"answered": ask_id, "status": "approved" if approve else "rejected"}
    if store != "asks":
        raise ActionError(400, "store must be asks or guard")
    if module is None:
        raise ActionError(501, "the asks feature is not installed in this workbench")
    try:
        result = getattr(module, ASKS_ANSWER)(
            ask_id, text, by=ACTOR, via="bench", approve=approve, config=config, bench_secret=ask_secret
        )
    except module.AskError as exc:
        raise ActionError(409, str(exc)) from None
    return target, {"answered": ask_id, "result": result}


# path -> (action, needs --allow-writes)
ACTIONS: dict[str, tuple[Callable[[WorkbenchConfig, dict[str, Any]], tuple[str, dict[str, Any]]], bool]] = {
    "/api/actions/stop": (stop, False),
    "/api/actions/resume": (resume, True),
    "/api/actions/pause": (pause, True),
    "/api/actions/cancel": (cancel, True),
    "/api/actions/answer": (answer, True),
}


def _audit_db(config: WorkbenchConfig) -> sqlite3.Connection:
    path = config.workbench_home / AUDIT_FILE
    config.workbench_home.mkdir(parents=True, exist_ok=True)
    # Created owner-only; sqlite would create it with the umask.
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT, 0o600))
    conn = sqlite3.connect(path, timeout=5)
    conn.execute(AUDIT_SCHEMA)
    return conn


def audit_start(config: WorkbenchConfig, name: str, body: Any, remote: str) -> int:
    payload = json.dumps(redact_structure(body), ensure_ascii=False)[:PAYLOAD_CHARS]
    with closing(_audit_db(config)) as conn, conn:
        return conn.execute(
            "insert into bench_audit(at, actor, action, target, payload_redacted, result, remote) "
            "values(?,?,?,?,?,'attempted',?)",
            (int(time.time()), ACTOR, name, None, payload, remote),
        ).lastrowid


def audit_finish(config: WorkbenchConfig, row_id: int, target: str, result: str) -> bool:
    """Record how an attempt ended; False when the row could not be updated."""
    try:
        with closing(_audit_db(config)) as conn, conn:
            return bool(conn.execute(
                "update bench_audit set target=?, result=?, finished_at=? where id=?",
                (redact(target), redact(result), int(time.time()), row_id),
            ).rowcount)
    except (sqlite3.Error, OSError):
        return False


def guard_event(config: WorkbenchConfig, name: str, decision: str, target: str, result: str) -> bool:
    """The same attempt as a guard event, for the Guard tab and guard-report; False when it was not recorded."""
    guard_log = _guard_log()
    detail = redact(f"{result}: {target}")[: guard_log.DETAIL_CHARS]
    # No session id: a guard event with one counts as an unregistered session in guard_report.
    return guard_log.log_event(
        "bench", f"bench:{name}", decision, {}, detail_text=detail, state=config.workbench_home,
        ids={"run_id": None, "cue_id": None, "chain_id": None},
    )


def _depth(value: Any) -> int:
    deepest, stack = 0, [(value, 1)]
    while stack:
        item, level = stack.pop()
        deepest = max(deepest, level)
        if level <= MAX_DEPTH and isinstance(item, (dict, list)):
            stack.extend((child, level + 1) for child in (item.values() if isinstance(item, dict) else item))
    return deepest


def run(
    config: WorkbenchConfig, path: str, body: Any, remote: str, allow_writes: bool, ask_secret: str | None = None
) -> tuple[int, dict[str, Any]]:
    """Audit, check, act and audit again; returns the HTTP status and reply."""
    name = path.rsplit("/", 1)[1]
    action, needs_writes = ACTIONS[path]
    shape_ok = isinstance(body, dict) and _depth(body) <= MAX_DEPTH
    try:
        row_id: int | None = audit_start(config, name, body if shape_ok else None, remote)
    except (sqlite3.Error, OSError) as exc:
        # Stopping is the safe direction, so only the stop switch runs without its audit row.
        if needs_writes:
            return 500, {"error": f"could not write the audit log, so nothing was done: {exc}"}
        row_id = None

    def finish(target: str, result: str, decision: str) -> bool:
        recorded = row_id is not None and audit_finish(config, row_id, target, result)
        guard_event(config, name, decision, target, result)
        return recorded

    if needs_writes and not allow_writes:
        audited = finish(path, "refused: started without --allow-writes", "deny")
        return 403, {"error": "this bench is read-only: restart it with --allow-writes", "audited": audited}
    if not shape_ok:
        audited = finish(path, f"refused: the body is not a JSON object nested at most {MAX_DEPTH} deep", "deny")
        return 400, {"error": f"the body must be a JSON object nested at most {MAX_DEPTH} deep", "audited": audited}
    try:
        target, result = answer(config, body, ask_secret) if action is answer else action(config, body)
    except ActionError as exc:
        audited = finish(path, f"refused: {exc}", "deny")
        return exc.status, {"error": str(exc), "audited": audited}
    except cues.CueError as exc:
        audited = finish(path, f"refused: {exc}", "deny")
        return 409, {"error": str(exc), "audited": audited}
    except Exception as exc:
        audited = finish(path, f"failed: {exc!r}", "log")
        return 500, {"error": f"the action failed: {exc}", "audited": audited}
    audited = finish(target, "done", "log")
    return 200, {"ok": True, "action": name, "target": target, "result": result, "audited": audited}


def refuse(config: WorkbenchConfig, path: str, remote: str, why: str) -> bool:
    """An attempt refused before its body was read, as one finished audit row."""
    name = path.rsplit("/", 1)[1]
    try:
        row_id = audit_start(config, name, None, remote)
    except (sqlite3.Error, OSError):
        return False
    guard_event(config, name, "deny", path, f"refused: {why}")
    return audit_finish(config, row_id, path, f"refused: {why}")
