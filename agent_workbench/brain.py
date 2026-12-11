from __future__ import annotations

import re
import sqlite3
import time
from datetime import date, datetime, time as day_time
from pathlib import Path
from typing import Any

from .config import WorkbenchConfig, default_config
from .util import parse_time_bound


VALID_KINDS = {"decision", "fact", "gotcha", "preference", "todo", "note", "reference"}

# Tokens that look like an issue/entity key (JIRA-123, GH-42, INC-9001...).
# One grouping heuristic among several — the brain is domain-agnostic.
_KEY_PATTERN = re.compile(r"\b[A-Z][A-Z0-9]{1,9}-\d{1,8}\b")

# A note that keeps proving useful should outrank an equally-matching note
# nobody has opened. The cap keeps one heavily-rehearsed note from burying a
# better textual match; bm25 scores here run roughly -0.5 to -10, so the
# boost shifts ties rather than overturning relevance.
RECALL_BOOST = 0.05
RECALL_BOOST_CAP = 10

# A due date without a time means this hour, local time, so it does not fall due at midnight.
DUE_DATE_HOUR = 9


def remember(
    content: str,
    kind: str = "note",
    project: str | None = None,
    tags: list[str] | None = None,
    config: WorkbenchConfig | None = None,
    *,
    supersedes: list[int] | None = None,
    due: str | None = None,
) -> dict[str, Any]:
    config = config or default_config()
    content = content.strip()
    if not content:
        return {"error": "content is empty; nothing stored"}
    if kind not in VALID_KINDS:
        return {"error": f"kind must be one of {sorted(VALID_KINDS)}"}
    due_at = None
    if due is not None:
        if kind != "todo":
            return {"error": "due is only valid with kind=todo; nothing stored"}
        try:
            due_at = parse_due(due)
        except ValueError as exc:
            return {"error": f"{exc}; nothing stored"}
    config.workbench_home.mkdir(parents=True, exist_ok=True)
    conn = _connect(config)
    try:
        duplicate = conn.execute(
            "select rowid from notes where content=? and coalesce(project,'')=coalesce(?,'')",
            (content, project),
        ).fetchone()
        if duplicate:
            warning = "identical note already exists"
            if due_at is not None:
                warning += "; its due time was not changed, use brain_snooze to move it"
            return {"id": duplicate[0], "stored": False, "warning": warning}
        similar = _find_similar(conn, content, project, tags)
        new_id = _next_note_id(conn)
        conn.execute(
            "insert into notes(rowid,content,kind,project,tags,created_at) values(?,?,?,?,?,?)",
            (new_id, content, kind, project, " ".join(tags or []), int(time.time())),
        )
        if due_at is not None:
            conn.execute("insert into note_due(note_id, due_at) values(?,?)", (new_id, due_at))
        superseded: list[int] = []
        for old_id in supersedes or []:
            if old_id == new_id:
                continue
            updated = conn.execute(
                "update notes set superseded_by=? where rowid=? and superseded_by is null",
                (new_id, old_id),
            )
            if updated.rowcount:
                superseded.append(old_id)
        conn.commit()
        result: dict[str, Any] = {"id": new_id, "stored": True, "kind": kind, "project": project}
        if due_at is not None:
            result["due"] = due_label(due_at)
        if superseded:
            result["superseded"] = superseded
        similar = [note for note in similar if note["id"] != new_id and note["id"] not in superseded]
        if similar:
            result["similar_notes"] = similar
            result["hint"] = (
                "Similar notes already exist. If this note corrects or extends one of them, "
                "prefer brain_amend(id, ...) or re-store with supersedes=[ids] so recall does not "
                "surface stale contradictions."
            )
        return result
    finally:
        conn.close()


def amend(
    note_id: int,
    content: str,
    mode: str = "append",
    config: WorkbenchConfig | None = None,
) -> dict[str, Any]:
    """Update a note in place. append (default) adds a dated addendum; replace rewrites the body."""
    config = config or default_config()
    content = content.strip()
    if not content:
        return {"id": note_id, "amended": False, "error": "content is empty"}
    if mode not in {"append", "replace"}:
        return {"id": note_id, "amended": False, "error": "mode must be 'append' or 'replace'"}
    if not config.brain_path.exists():
        return {"id": note_id, "amended": False, "warning": "brain is empty"}
    conn = _connect(config)
    try:
        row = conn.execute("select content from notes where rowid=?", (note_id,)).fetchone()
        if not row:
            return {"id": note_id, "amended": False, "warning": "note not found"}
        if mode == "append":
            stamp = time.strftime("%Y-%m-%d", time.localtime())
            new_content = f"{row[0].rstrip()}\n\n[AMENDED {stamp}] {content}"
        else:
            new_content = content
        conn.execute("update notes set content=? where rowid=?", (new_content, note_id))
        conn.commit()
        return {"id": note_id, "amended": True, "mode": mode}
    finally:
        conn.close()


def recall(
    query: str | None = None,
    project: str | None = None,
    kind: str | None = None,
    limit: int = 20,
    include_resolved: bool = False,
    config: WorkbenchConfig | None = None,
    *,
    thread: str | None = None,
    include_superseded: bool = False,
    since: str | int | None = None,
    until: str | int | None = None,
) -> dict[str, Any]:
    """Search notes, optionally bounded to when they were stored.

    since/until filter on created_at in SQL, i.e. *before* `limit` truncates —
    otherwise a busy recent day would push older notes past the cap and an
    empty result would read as "nothing happened" rather than "truncated".
    When the cap is actually hit, the result says so via `truncated`.
    """
    config = config or default_config()
    if not config.brain_path.exists():
        return {"query": query, "notes": [], "warning": "brain is empty; store notes with brain_remember"}
    try:
        since_epoch = parse_time_bound(since)
        until_epoch = parse_time_bound(until, end_of_day=True)
    except ValueError as exc:
        return {"query": query, "notes": [], "error": str(exc)}
    if since_epoch is not None and until_epoch is not None and since_epoch > until_epoch:
        return {"query": query, "notes": [], "error": f"since ({since!r}) is after until ({until!r})"}
    conn = _connect(config)
    conn.row_factory = sqlite3.Row
    try:
        if thread:
            return _thread_digest(conn, thread, limit)
        clauses = []
        params: list[Any] = []
        if query and query.strip():
            clauses.append("notes match ?")
            params.append(_fts_query(query))
        if since_epoch is not None:
            clauses.append("created_at >= ?")
            params.append(since_epoch)
        if until_epoch is not None:
            clauses.append("created_at <= ?")
            params.append(until_epoch)
        if project:
            clauses.append("coalesce(project,'') = ?")
            params.append(project)
        if kind:
            clauses.append("kind = ?")
            params.append(kind)
        if not include_resolved:
            clauses.append("resolved_at is null")
        if not include_superseded:
            clauses.append("superseded_by is null")
        where = f"where {' and '.join(clauses)}" if clauses else ""
        # Recency ordering is left alone: a boost there would reorder a
        # timeline, which is the one thing that ordering exists to preserve.
        order = (
            f"order by bm25(notes) - min(coalesce(note_stats.recall_count, 0), {RECALL_BOOST_CAP}) * {RECALL_BOOST}"
            if query and query.strip()
            else "order by created_at desc, notes.rowid desc"
        )
        rows = conn.execute(
            f"select notes.rowid as id, content, kind, project, tags, created_at, resolved_at, superseded_by, "
            f"coalesce(note_stats.recall_count, 0) as recall_count, note_stats.last_recalled_at "
            f"from notes left join note_stats on note_stats.note_id = notes.rowid "
            f"{where} {order} limit ?",
            (*params, limit),
        ).fetchall()
        _record_recall(conn, [row["id"] for row in rows])
        total = conn.execute("select count(*) from notes").fetchone()[0]
        result: dict[str, Any] = {
            "query": query,
            "total_notes": total,
            "notes": [_note_dict(row) for row in rows],
        }
        if since_epoch is not None or until_epoch is not None:
            result["window"] = {
                "since": _iso(since_epoch) if since_epoch is not None else None,
                "until": _iso(until_epoch) if until_epoch is not None else None,
                "matched_in_window": conn.execute(
                    f"select count(*) from notes {where}", tuple(params)
                ).fetchone()[0],
            }
        if len(rows) == limit:
            result["truncated"] = True
            result["hint"] = (
                f"hit the limit of {limit} — more notes match than are shown. "
                "Raise limit (or narrow since/until) before concluding anything from this set."
            )
        return result
    except sqlite3.OperationalError as exc:
        return {"query": query, "notes": [], "error": str(exc)}
    finally:
        conn.close()


def _thread_digest(conn: sqlite3.Connection, thread: str, limit: int) -> dict[str, Any]:
    """Chronological digest of every note grouped by a tag/key/keyword.

    Generic by design: `thread` can be an issue key, a tag, a feature name —
    anything worth following as a storyline. Superseded notes collapse to stubs
    so the digest reads as current truth plus history markers.
    """
    token = thread.strip()
    rows = conn.execute(
        "select rowid as id, content, kind, project, tags, created_at, resolved_at, superseded_by "
        "from notes where notes match ? order by created_at asc, rowid asc limit ?",
        (f'"{token}"', max(limit, 50)),
    ).fetchall()
    token_lower = token.lower()
    active: list[dict[str, Any]] = []
    stubs: list[dict[str, Any]] = []
    for row in rows:
        note = _note_dict(row)
        tag_hit = any(token_lower == tag.lower() for tag in note["tags"])
        content_hit = token_lower in note["content"].lower()
        if not (tag_hit or content_hit):
            continue
        if note.get("superseded_by"):
            stubs.append(
                {
                    "id": note["id"],
                    "kind": note["kind"],
                    "created_at_iso": note["created_at_iso"],
                    "superseded_by": note["superseded_by"],
                }
            )
        else:
            active.append(note)
    _record_recall(conn, [note["id"] for note in active])
    return {
        "thread": token,
        "notes": active,
        "superseded_stubs": stubs,
        "hint": "notes are chronological (oldest first); stubs were superseded — fetch by id only for history",
    }


def _find_similar(
    conn: sqlite3.Connection,
    content: str,
    project: str | None,
    tags: list[str] | None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Best-effort near-duplicate detection at write time.

    Generic recipe: entity-like keys found in the content, the supplied tags,
    and the longest distinctive words form an FTS query; candidates then need
    real overlap (a shared key, >=2 shared tags, or heavy shared vocabulary)
    before they are reported.
    """
    keys = set(_KEY_PATTERN.findall(content))
    tag_set = {tag.lower() for tag in (tags or [])}
    words = [term.lower() for term in re.findall(r"[A-Za-z0-9_/-]{5,}", content)]
    distinctive = list(dict.fromkeys(list(keys) + list(tags or []) + words[:12]))
    if not distinctive:
        return []
    query = " OR ".join(f'"{term}"' for term in distinctive[:20])
    try:
        rows = conn.execute(
            "select rowid as id, content, kind, project, tags from notes "
            "where notes match ? and superseded_by is null order by bm25(notes) limit 8",
            (query,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    content_terms = set(words)
    similar: list[dict[str, Any]] = []
    for row in rows:
        row_id, row_content, row_kind, row_project, row_tags = row
        if project and (row_project or "") != project:
            continue
        row_tag_set = {tag.lower() for tag in (row_tags or "").split()}
        row_terms = {term.lower() for term in re.findall(r"[A-Za-z0-9_/-]{5,}", row_content)}
        shared_keys = keys & set(_KEY_PATTERN.findall(row_content)) | (keys & row_tag_set)
        shared_tags = tag_set & row_tag_set
        shared_terms = content_terms & row_terms
        if shared_keys or len(shared_tags) >= 2 or len(shared_terms) >= 10:
            preview = " ".join(row_content.split())[:140]
            similar.append({"id": row_id, "kind": row_kind, "tags": sorted(row_tag_set), "preview": preview})
        if len(similar) >= limit:
            break
    return similar


def promote(note_id: int, target: str, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """Promote a personal note into a shared reference file (team playbook).

    The brain is per-person; teams share knowledge through git-versioned
    markdown (a skill's references/, a runbook repo, any playbook). Promote
    appends the note there in a readable block and stamps the note itself so
    it is never promoted twice. The target is any markdown path — the
    mechanism carries no org assumptions.
    """
    config = config or default_config()
    if not config.brain_path.exists():
        return {"id": note_id, "promoted": False, "warning": "brain is empty"}
    conn = _connect(config)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "select rowid as id, content, kind, project, tags, created_at, resolved_at, superseded_by "
            "from notes where rowid=?",
            (note_id,),
        ).fetchone()
        if not row:
            return {"id": note_id, "promoted": False, "warning": "note not found"}
        note = _note_dict(row)
        if f"[PROMOTED " in note["content"]:
            return {"id": note_id, "promoted": False, "warning": "note already promoted (see its content stamp)"}
        target_path = Path(target).expanduser()
        target_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y-%m-%d", time.localtime())
        tags = " ".join(note["tags"])
        block = (
            f"\n## {note['kind']}#{note['id']}"
            + (f" ({note['project']})" if note.get("project") else "")
            + f" — promoted {stamp}\n"
            + (f"tags: {tags}\n\n" if tags else "\n")
            + note["content"].strip()
            + "\n"
        )
        with target_path.open("a", encoding="utf-8") as fh:
            fh.write(block)
        conn.execute(
            "update notes set content=? where rowid=?",
            (f"{note['content'].rstrip()}\n\n[PROMOTED {stamp}] to {target_path}", note_id),
        )
        conn.commit()
        return {"id": note_id, "promoted": True, "target": str(target_path)}
    finally:
        conn.close()


def get_notes(ids: list[int], config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """Full notes by id, in the order asked, whether resolved or superseded."""
    config = config or default_config()
    ids = [int(note_id) for note_id in ids]
    if not config.brain_path.exists():
        return {"ids": ids, "notes": [], "warning": "brain is empty; store notes with brain_remember"}
    conn = _connect(config)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "select notes.rowid as id, content, kind, project, tags, created_at, resolved_at, superseded_by, "
            "coalesce(note_stats.recall_count, 0) as recall_count, note_stats.last_recalled_at "
            "from notes left join note_stats on note_stats.note_id = notes.rowid "
            f"where notes.rowid in ({','.join('?' * len(ids))})",
            ids,
        ).fetchall()
        _record_recall(conn, [row["id"] for row in rows])
        found = {row["id"]: _note_dict(row) for row in rows}
        result: dict[str, Any] = {"ids": ids, "notes": [found[note_id] for note_id in ids if note_id in found]}
        missing = [note_id for note_id in ids if note_id not in found]
        if missing:
            result["missing"] = missing
        return result
    finally:
        conn.close()


def forget(note_id: int, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    config = config or default_config()
    if not config.brain_path.exists():
        return {"id": note_id, "deleted": False, "warning": "brain is empty"}
    conn = _connect(config)
    try:
        row = conn.execute("select kind, project, content from notes where rowid=?", (note_id,)).fetchone()
        if row is None:
            return {
                "id": note_id,
                "deleted": False,
                "warning": f"no note with id {note_id}; rule ids are separate, delete a rule with brain_rule_forget",
            }
        cursor = conn.execute("delete from notes where rowid=?", (note_id,))
        _purge_note(conn, note_id)
        conn.commit()
        # Rule and note ids overlap, so name what went for the caller to catch a wrong id.
        lines = row[2].strip().splitlines()
        title = lines[0].strip()[:80] if lines else ""
        return {"id": note_id, "deleted": cursor.rowcount > 0, "kind": row[0], "project": row[1], "title": title}
    finally:
        conn.close()


def resolve(note_id: int, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    config = config or default_config()
    if not config.brain_path.exists():
        return {"id": note_id, "resolved": False, "warning": "brain is empty"}
    conn = _connect(config)
    try:
        cursor = conn.execute("update notes set resolved_at=? where rowid=?", (int(time.time()), note_id))
        conn.commit()
        return {"id": note_id, "resolved": cursor.rowcount > 0}
    finally:
        conn.close()


def snooze(note_id: int, until: str, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """Move a todo's due time (or give it one) and let it notify again."""
    config = config or default_config()
    try:
        due_at = parse_due(until)
    except ValueError as exc:
        return {"id": note_id, "snoozed": False, "error": str(exc)}
    if due_at <= time.time():
        return {"id": note_id, "snoozed": False, "error": f"until ({until!r}) is not in the future"}
    if not config.brain_path.exists():
        return {"id": note_id, "snoozed": False, "warning": "brain is empty"}
    conn = _connect(config)
    try:
        row = conn.execute("select kind from notes where rowid=?", (note_id,)).fetchone()
        if not row:
            return {"id": note_id, "snoozed": False, "warning": "note not found"}
        if row[0] != "todo":
            return {"id": note_id, "snoozed": False, "error": f"note {note_id} is a {row[0]}; only a todo has a due time"}
        conn.execute(
            "insert into note_due(note_id, due_at) values(?,?) "
            "on conflict(note_id) do update set due_at=excluded.due_at, notified_at=null",
            (note_id, due_at),
        )
        conn.commit()
        return {"id": note_id, "snoozed": True, "due": due_label(due_at)}
    finally:
        conn.close()


def parse_due(value: str) -> int:
    """Epoch seconds for an ISO datetime or a bare date; a time without an offset is local."""
    text = str(value).strip()
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            moment = datetime.combine(date.fromisoformat(text), day_time(DUE_DATE_HOUR))
        else:
            # fromisoformat accepts a trailing Z only from Python 3.11.
            moment = datetime.fromisoformat(text[:-1] + "+00:00" if text[-1:] in {"Z", "z"} else text)
    except ValueError:
        raise ValueError(
            f"unrecognized due {value!r}; pass an ISO datetime (2026-12-12T15:00, local unless it has an offset) "
            f"or a date (2026-12-12, meaning {DUE_DATE_HOUR:02d}:00 local)"
        ) from None
    return int(moment.timestamp())


def due_label(epoch: int) -> str:
    return time.strftime("%a %d %b %Y %H:%M %Z", time.localtime(epoch))


def export(path: str | None = None, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    config = config or default_config()
    lines = ["# Brain export", ""]
    notes: list[dict[str, Any]] = []
    if config.brain_path.exists():
        conn = _connect(config)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "select rowid as id, content, kind, project, tags, created_at, resolved_at, superseded_by "
                "from notes order by coalesce(project,''), created_at, rowid"
            ).fetchall()
            notes = [_note_dict(row) for row in rows]
        finally:
            conn.close()
    if not notes:
        lines.append("No notes stored.")
    current_project: str | None = None
    for note in notes:
        heading = note["project"] or "(no project)"
        if heading != current_project:
            current_project = heading
            lines.extend([f"## {heading}", ""])
        markers = []
        if note.get("resolved_at"):
            markers.append("resolved")
        if note.get("superseded_by"):
            markers.append(f"superseded by #{note['superseded_by']}")
        marker = f" ({', '.join(markers)})" if markers else ""
        tags = " ".join(note["tags"])
        lines.append(f"- [{note['kind']}#{note['id']}]{marker} tags: {tags or '-'} created: {note['created_at_iso']}")
        lines.append(f"  {note['content']}")
        lines.append("")
    markdown = "\n".join(lines).rstrip() + "\n"
    result: dict[str, Any] = {"count": len(notes), "markdown": markdown}
    if path:
        target = Path(path).expanduser()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(markdown, encoding="utf-8")
        result["path"] = str(target)
    return result


# SQLite reuses a rowid freed by deleting the highest row, and FTS5 is no
# exception. A note id is cited by hand all over the brain ("brain#42") and by
# every side table, so reissuing one silently rebinds those references to a
# different note. This table is the high-water mark; ids only ever go up.
SEQ_SCHEMA = """
        create table if not exists note_seq(
            id integer primary key check (id = 1),
            next_id integer not null
        )
"""

# Every table keyed on a note id. forget() clears all of them, and
# tests/test_brain_identity.py fails if a new one is added without being listed.
NOTE_KEYED_TABLES = ("note_stats", "note_due")

STATS_SCHEMA = """
        create table if not exists note_stats(
            note_id integer primary key,
            recall_count integer not null default 0,
            last_recalled_at integer
        )
"""

# Epoch seconds, so the stored time is UTC whatever zone it was given in.
DUE_SCHEMA = """
        create table if not exists note_due(
            note_id integer primary key,
            due_at integer not null,
            notified_at integer
        )
"""

NOTES_SCHEMA = """
        create virtual table if not exists {name} using fts5(
            content,
            kind,
            project,
            tags,
            created_at unindexed,
            resolved_at unindexed,
            superseded_by unindexed,
            tokenize='porter'
        )
"""


def _connect(config: WorkbenchConfig) -> sqlite3.Connection:
    conn = sqlite3.connect(config.brain_path)
    existing = conn.execute("select sql from sqlite_master where name='notes'").fetchone()
    if existing and (
        "porter" not in existing[0].lower()
        or "resolved_at" not in existing[0].lower()
        or "superseded_by" not in existing[0].lower()
    ):
        _migrate(conn)
    else:
        conn.execute(NOTES_SCHEMA.format(name="notes"))
    conn.execute(STATS_SCHEMA)
    conn.execute(SEQ_SCHEMA)
    conn.execute(DUE_SCHEMA)
    conn.execute("create index if not exists note_due_at on note_due(due_at)")
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    columns = [row[1] for row in conn.execute("pragma table_info(notes)")]
    resolved_source = "resolved_at" if "resolved_at" in columns else "null"
    superseded_source = "superseded_by" if "superseded_by" in columns else "null"
    try:
        conn.execute("begin")
        conn.execute("drop table if exists notes_migrated")
        conn.execute(NOTES_SCHEMA.format(name="notes_migrated"))
        conn.execute(
            "insert into notes_migrated(rowid, content, kind, project, tags, created_at, resolved_at, superseded_by) "
            f"select rowid, content, kind, project, tags, created_at, {resolved_source}, {superseded_source} from notes"
        )
        conn.execute("drop table notes")
        conn.execute("alter table notes_migrated rename to notes")
        conn.execute("commit")
    except Exception:
        conn.execute("rollback")
        raise


def _next_note_id(conn: sqlite3.Connection) -> int:
    """The next id, from a high-water mark that never goes backwards.

    Seeded from the current maximum on first use, so an existing brain adopts
    this without a migration: ids keep counting from where they left off.
    """
    row = conn.execute("select next_id from note_seq where id=1").fetchone()
    if row is None:
        highest = conn.execute("select coalesce(max(rowid), 0) from notes").fetchone()[0]
        next_id = highest + 1
        conn.execute("insert into note_seq(id, next_id) values (1, ?)", (next_id,))
    else:
        next_id = row[0]
        highest = conn.execute("select coalesce(max(rowid), 0) from notes").fetchone()[0]
        # A brain written before this existed can hold ids above the mark.
        next_id = max(next_id, highest + 1)
    conn.execute("update note_seq set next_id=? where id=1", (next_id + 1,))
    return next_id


def _purge_note(conn: sqlite3.Connection, note_id: int) -> None:
    """Clear every table keyed on this note id.

    One place to change when a table is added, instead of a delete statement
    each caller has to remember. Monotonic ids already stop a reissue, so this
    is about not carrying dead rows forever.
    """
    for table in NOTE_KEYED_TABLES:
        conn.execute(f"delete from {table} where note_id=?", (note_id,))


def _record_recall(conn: sqlite3.Connection, note_ids: list[int]) -> None:
    """Count a read of each note. Best effort, and deliberately so.

    Recall is a read path that several sessions can hit at once, so a locked
    database must not fail the lookup the caller actually asked for. A lost
    count is acceptable; a failed recall is not.
    """
    if not note_ids:
        return
    now = int(time.time())
    try:
        conn.executemany(
            "insert into note_stats(note_id, recall_count, last_recalled_at) values (?, 1, ?) "
            "on conflict(note_id) do update set recall_count = recall_count + 1, last_recalled_at = ?",
            [(note_id, now, now) for note_id in note_ids],
        )
        conn.commit()
    except sqlite3.Error:
        pass


def _iso(epoch: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(epoch))


def _note_dict(row: sqlite3.Row) -> dict[str, Any]:
    note = dict(row)
    note["tags"] = row["tags"].split() if row["tags"] else []
    note["created_at_iso"] = _iso(row["created_at"])
    if note.get("resolved_at"):
        note["resolved_at_iso"] = _iso(note["resolved_at"])
    if not note.get("superseded_by"):
        note.pop("superseded_by", None)
    if note.get("last_recalled_at"):
        note["last_recalled_at_iso"] = _iso(note["last_recalled_at"])
    else:
        note.pop("last_recalled_at", None)
    if not note.get("recall_count"):
        note.pop("recall_count", None)
    return note


def _fts_query(query: str) -> str:
    terms = re.findall(r"[A-Za-z0-9_/-]{2,}", query)
    return " OR ".join(f'"{term}"' for term in terms) if terms else '""'
