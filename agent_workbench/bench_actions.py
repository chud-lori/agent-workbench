"""The bench's writes: the kill switch, resume, pause, cancel and answering an ask.

Each action calls an existing module function and runs no SQL of its own. The handler in
bench_server checks session, Origin, CSRF token and content type before any of these run,
and records every authenticated attempt as one guard event.
"""

from __future__ import annotations

from typing import Any, Callable

from . import cues
from .bench_crew import ASKS_ANSWER, ASKS_MODULE, _module
from .config import WorkbenchConfig
from .guards import _guard_log
from .redaction import redact

RESUME_WORD = "resume"
GUARD_ANSWERS = {"approve": True, "reject": False}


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
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ActionError(400, f"{name} must be a positive integer")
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


def answer(config: WorkbenchConfig, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    ask_id, text, store = _id(body, "id"), _text(body, "answer"), body.get("store")
    if ask_id is None or text is None:
        raise ActionError(400, "id and answer are required")
    target = f"{store}-ask:{ask_id}"
    if store == "guard":
        if text not in GUARD_ANSWERS:
            raise ActionError(400, "a guard ask is answered approve or reject")
        from .unattended import answer_ask

        if not answer_ask(ask_id, GUARD_ANSWERS[text], config):
            raise ActionError(409, f"guard ask {ask_id} is not open")
        return target, {"answered": ask_id, "status": "approved" if GUARD_ANSWERS[text] else "rejected"}
    if store != "asks":
        raise ActionError(400, "store must be asks or guard")
    module = _module(ASKS_MODULE)
    write = getattr(module, ASKS_ANSWER, None) if module else None
    if write is None:
        raise ActionError(501, "the asks feature is not installed in this workbench")
    return target, {"answered": ask_id, "result": write(ask_id, text, answered_by="bench", via="bench", config=config)}


# path -> (action, needs --allow-writes)
ACTIONS: dict[str, tuple[Callable[[WorkbenchConfig, dict[str, Any]], tuple[str, dict[str, Any]]], bool]] = {
    "/api/actions/stop": (stop, False),
    "/api/actions/resume": (resume, True),
    "/api/actions/pause": (pause, True),
    "/api/actions/cancel": (cancel, True),
    "/api/actions/answer": (answer, True),
}


def audit(config: WorkbenchConfig, name: str, decision: str, target: str, result: str) -> bool:
    """One guard event per write attempt; False when it could not be recorded (counted as a telemetry gap)."""
    guard_log = _guard_log()
    detail = redact(f"{result}: {target}")[: guard_log.DETAIL_CHARS]
    # No session id: a guard event with one counts as an unregistered session in guard_report.
    return guard_log.log_event(
        "bench", f"bench:{name}", decision, {}, detail_text=detail, state=config.workbench_home,
        ids={"run_id": None, "cue_id": None, "chain_id": None},
    )
