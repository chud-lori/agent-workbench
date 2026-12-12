"""Todos with a due time: the lines the prompt hooks inject, and the opt-in desktop notification."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
import time
from typing import Any, Callable

from .brain import _connect, due_label
from .config import WorkbenchConfig, default_config


# Every prompt shows every due reminder, so the block needs a ceiling.
REMINDER_LIMIT = 10
# The session-start block shares one budget with notes, rules and guidance, so it shows fewer and shorter lines.
SESSION_START_LIMIT = 3
SESSION_START_LINE_CHARS = 100
NOTIFY_TITLE = "agent-workbench reminder"
NO_NOTIFIER = "no notifier: needs macOS osascript or notify-send"


def due_reminders(
    config: WorkbenchConfig | None = None,
    now: float | None = None,
    *,
    unnotified: bool = False,
    limit: int = REMINDER_LIMIT,
) -> dict[str, Any]:
    """Unresolved, current todos whose due time has passed, oldest due first."""
    config = config or default_config()
    if not config.brain_path.exists():
        return {"reminders": [], "truncated": False}
    now = int(time.time() if now is None else now)
    conn = _connect(config)
    conn.row_factory = sqlite3.Row
    try:
        sql, params = _due_sql(now, unnotified, limit + 1)
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    return {"reminders": [dict(row) for row in rows[:limit]], "truncated": len(rows) > limit}


def _due_sql(now: int, unnotified: bool, limit: int) -> tuple[str, tuple[Any, ...]]:
    # Runs on every prompt; CROSS JOIN keeps note_due first, else the planner scans the whole FTS table.
    return (
        "select note_due.note_id as id, note_due.due_at, notes.content, notes.project "
        "from note_due cross join notes on notes.rowid = note_due.note_id "
        "where note_due.due_at <= ? and notes.resolved_at is null and notes.superseded_by is null "
        + ("and note_due.notified_at is null " if unnotified else "")
        + "order by note_due.due_at limit ?",
        (now, limit),
    )


def reminder_brief(config: WorkbenchConfig | None = None, now: float | None = None, session_start: bool = False) -> str:
    """Compact lines for the prompt hooks; empty when nothing is due. session_start keeps the first few, cut short."""
    now = int(time.time() if now is None else now)
    found = due_reminders(config, now)
    if not found["reminders"]:
        return ""
    lines = ["Reminders due now (tell the user; brain_resolve <id> when done, brain_snooze <id> <until> to postpone):"]
    shown = found["reminders"][:SESSION_START_LIMIT] if session_start else found["reminders"]
    for reminder in shown:
        line = (
            f"- Reminder due {_short_label(reminder['due_at'])} ({_ago(now - reminder['due_at'])}), "
            f"brain#{reminder['id']}: {_first_line(reminder['content'])}"
        )
        if session_start and len(line) > SESSION_START_LINE_CHARS:
            line = line[:SESSION_START_LINE_CHARS].rstrip() + "..."
        lines.append(line)
    hidden = len(found["reminders"]) - len(shown)
    if found["truncated"] and not hidden:
        lines.append(f"- more than {REMINDER_LIMIT} are due; brain_recall kind=todo lists the rest")
    elif hidden:
        more = f"over {hidden}" if found["truncated"] else f"+{hidden}"
        lines.append(f"- {more} more due; brain_recall kind=todo lists them")
    return "\n".join(lines)


def notify_due(
    config: WorkbenchConfig | None = None,
    now: float | None = None,
    *,
    platform: str = sys.platform,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    deliver: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Show one desktop notification per reminder not yet notified, and mark each one sent.

    The same pass applies the default to asks past their deadline and sends their reminders,
    through deliver when given (a server's alert_argv), else the desktop notifier.
    """
    from . import asks

    config = config or default_config()
    notifier = _notifier(platform, which)

    def desktop(body: str) -> str | None:
        return desktop_notify(body, asks.ASK_TITLE, platform=platform, which=which, run=run)

    asked = asks.sweep(config, None if now is None else int(now), deliver or (desktop if notifier else None))
    if notifier is None:
        return {"notified": [], "failed": [], "error": NO_NOTIFIER, "asks": asked}
    sent: list[int] = []
    failed: list[dict[str, Any]] = []
    for reminder in due_reminders(config, now, unnotified=True)["reminders"]:
        body = f"Due {_short_label(reminder['due_at'])}: {_first_line(reminder['content'])}"
        try:
            proc = run(notifier(body), capture_output=True, text=True, timeout=10, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            failed.append({"id": reminder["id"], "error": str(exc)})
            continue
        if proc.returncode != 0:
            failed.append({"id": reminder["id"], "error": (proc.stderr or "").strip()[:200]})
            continue
        sent.append(reminder["id"])
    if sent:
        conn = _connect(config)
        try:
            stamp = int(time.time() if now is None else now)
            conn.executemany("update note_due set notified_at=? where note_id=?", [(stamp, note_id) for note_id in sent])
            conn.commit()
        finally:
            conn.close()
    return {"notified": sent, "failed": failed, "asks": asked}


def desktop_notify(
    body: str,
    title: str = NOTIFY_TITLE,
    *,
    platform: str = sys.platform,
    which: Callable[[str], str | None] = shutil.which,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str | None:
    """Show one desktop notification; the error text when it could not be shown, else None."""
    notifier = _notifier(platform, which)
    if notifier is None:
        return NO_NOTIFIER
    try:
        proc = run(notifier(body, title), capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if proc.returncode != 0:
        return (proc.stderr or "").strip()[:200] or f"exit {proc.returncode}"
    return None


def _notifier(platform: str, which: Callable[[str], str | None]) -> Callable[..., list[str]] | None:
    if platform == "darwin":
        return _osascript_args
    if which("notify-send"):
        return _notify_send_args
    return None


def _osascript_args(body: str, title: str = NOTIFY_TITLE) -> list[str]:
    # The text travels as argv, never inside the script, so it cannot become AppleScript.
    return [
        "osascript",
        "-e", "on run argv",
        "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
        "-e", "end run",
        title,
        body,
    ]


def _notify_send_args(body: str, title: str = NOTIFY_TITLE) -> list[str]:
    return ["notify-send", "--app-name=agent-workbench", "--", title, body]


def _short_label(epoch: int) -> str:
    return time.strftime("%a %d %b %H:%M", time.localtime(epoch))


def _first_line(content: str) -> str:
    lines = content.strip().splitlines()
    line = " ".join(lines[0].split()) if lines else ""
    return line if len(line) <= 150 else line[:150].rstrip() + "..."


def _ago(seconds: int) -> str:
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"
