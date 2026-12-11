"""Note hits for the UserPromptSubmit hook: only strong matches, and each note once per session."""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from typing import Any

from .brain import _connect, _fts_query, _record_recall
from .config import WorkbenchConfig, default_config


# bm25 grows with prompt length and idf tops out near ln(note count), so scores are divided by both.
RELEVANCE_FLOOR = 0.6
SESSION_TTL_SECONDS = 24 * 3600
MAX_SESSIONS = 50
SESSIONS_FILE = "prompt-recall-sessions.json"


def prompt_hits(
    prompt: str,
    session_id: str | None = None,
    limit: int = 5,
    config: WorkbenchConfig | None = None,
) -> list[dict[str, Any]]:
    """Notes matching the prompt at or above RELEVANCE_FLOOR, minus repeats in this session."""
    config = config or default_config()
    if not config.brain_path.exists():
        return []
    terms = sorted({term.lower() for term in re.findall(r"[A-Za-z0-9_/-]{2,}", prompt)})
    if not terms:
        return []
    conn = _connect(config)
    conn.row_factory = sqlite3.Row
    try:
        total = conn.execute("select count(*) from notes").fetchone()[0]
        norm = math.sqrt(len(terms)) * math.log(max(total, 2))
        rows = conn.execute(
            "select rowid as id, content, kind, project, bm25(notes) as rank from notes "
            "where notes match ? and resolved_at is null and superseded_by is null order by rank limit ?",
            (_fts_query(" ".join(terms)), limit),
        ).fetchall()
        hits = []
        for row in rows:
            strength = -row["rank"] / norm
            if strength >= RELEVANCE_FLOOR:
                hit = dict(row)
                del hit["rank"]
                hit["strength"] = round(strength, 3)
                hits.append(hit)
        if session_id:
            hits = _unseen(hits, session_id, config)
        _record_recall(conn, [hit["id"] for hit in hits])
        return hits
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _unseen(hits: list[dict[str, Any]], session_id: str, config: WorkbenchConfig) -> list[dict[str, Any]]:
    """Drop hits this session already got at equal or greater strength, and record the rest."""
    sessions = _load_sessions(config)
    entry = sessions.setdefault(session_id, {"notes": {}})
    seen = entry["notes"]
    fresh = [hit for hit in hits if hit["strength"] > seen.get(str(hit["id"]), 0)]
    seen.update({str(hit["id"]): hit["strength"] for hit in fresh})
    _save_sessions(sessions, session_id, config)
    return fresh


def rules_shown(session_id: str, config: WorkbenchConfig | None = None) -> set[int]:
    """Rule ids already injected into this session since it started, compacted or cleared."""
    entry = _load_sessions(config or default_config()).get(session_id, {})
    return {int(rule_id) for rule_id in entry.get("rules", [])}


def record_rules_shown(
    session_id: str, rule_ids: list[int], config: WorkbenchConfig | None = None, replace: bool = False
) -> None:
    """Add rule ids to this session's shown set; replace starts the set over, as after a compaction."""
    config = config or default_config()
    sessions = _load_sessions(config)
    entry = sessions.setdefault(session_id, {"notes": {}})
    shown = set() if replace else set(entry.get("rules", []))
    entry["rules"] = sorted(shown | set(rule_ids))
    _save_sessions(sessions, session_id, config)


def session_models(config: WorkbenchConfig | None = None) -> dict[str, str]:
    """The model each live session last reported, keyed by session id."""
    sessions = _load_sessions(config or default_config())
    return {sid: entry["model"] for sid, entry in sessions.items() if isinstance(entry.get("model"), str)}


def record_session_model(session_id: str, model: str, config: WorkbenchConfig | None = None) -> None:
    config = config or default_config()
    sessions = _load_sessions(config)
    sessions.setdefault(session_id, {"notes": {}})["model"] = model
    _save_sessions(sessions, session_id, config)


def _load_sessions(config: WorkbenchConfig) -> dict[str, Any]:
    now = int(time.time())
    try:
        stored = json.loads((config.workbench_home / SESSIONS_FILE).read_text())
        return {
            sid: entry
            for sid, entry in stored.items()
            if now - int(entry["at"]) < SESSION_TTL_SECONDS
            and isinstance(entry["notes"], dict)
            and isinstance(entry.get("rules", []), list)
        }
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return {}


def _save_sessions(sessions: dict[str, Any], session_id: str, config: WorkbenchConfig) -> None:
    path = config.workbench_home / SESSIONS_FILE
    sessions[session_id]["at"] = int(time.time())
    newest = sorted(sessions, key=lambda sid: sessions[sid]["at"], reverse=True)[:MAX_SESSIONS]
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps({sid: sessions[sid] for sid in newest}))
        os.replace(tmp, path)
    except OSError:
        pass


SPAWN_DIR = "spawn-prompts"
SPAWN_TTL_SECONDS = 120


def stash_spawn_prompt(
    session_id: str, agent_type: str, prompt: str, config: WorkbenchConfig | None = None, model: str = ""
) -> None:
    """Keep an Agent call's prompt and model until its SubagentStart, whose payload carries neither."""
    config = config or default_config()
    spawn_dir = config.workbench_home / SPAWN_DIR
    try:
        spawn_dir.mkdir(parents=True, exist_ok=True)
        path = spawn_dir / f"{time.time_ns()}-{os.getpid()}.json"
        path.write_text(json.dumps({"session": session_id, "type": agent_type, "prompt": prompt, "model": model}))
    except OSError:
        pass


def pop_spawn_prompt(session_id: str, agent_type: str, config: WorkbenchConfig | None = None) -> tuple[str, str]:
    """Claim the oldest stashed (prompt, model) for this session, preferring one of the same agent type."""
    config = config or default_config()
    spawn_dir = config.workbench_home / SPAWN_DIR
    try:
        names = sorted(spawn_dir.iterdir())
    except OSError:
        return "", ""
    now = time.time()
    candidates = []
    for path in names:
        try:
            if now - path.stat().st_mtime > SPAWN_TTL_SECONDS:
                path.unlink()
                continue
            entry = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(entry, dict) and entry.get("session") == session_id:
            candidates.append(
                (entry.get("type") != agent_type, path, str(entry.get("prompt") or ""), str(entry.get("model") or ""))
            )
    # Unlinking is the claim, so two parallel spawns never take the same prompt.
    for _, path, prompt, model in sorted(candidates, key=lambda c: c[0]):
        try:
            path.unlink()
        except OSError:
            continue
        return prompt, model
    return "", ""
