"""Contextual rules: behaviour learned from a correction, replayed when the context returns.

A brain note answers "what is true". A rule answers "how to behave here", and
"here" is the point: the same situation can need a different rule in a
different context. Rules are therefore retrieved by scope match, never by text
similarity, which is why they live in a plain table rather than the FTS one.
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any

from .brain import _connect, _iso
from .config import WorkbenchConfig, default_config


# Ordering declared in issue #22: a repo rule beats a workstream rule, which
# beats a global one. Only used to break a tie between rules that matched the
# same number of keys.
KEY_PRECEDENCE = ("repo", "workstream", "task", "audience", "channel")

GLOBAL_SCOPE = "global"
# A global rule gets this sentinel row in rule_scope so the lookup can be
# driven entirely off the key index. _KEY_RE demands a type:value shape, so a
# real scope key can never collide with it.
_GLOBAL_KEY = "@global"
FEEDBACK_OUTCOMES = ("corrected", "retire")

# Two statements this close are the same rule restated, so a repeat correction
# sharpens the existing rule instead of stacking a near-duplicate beside it.
_SIMILAR_RATIO = 0.6
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*:[^\s]+$")

STATEMENT_MAX_CHARS = 600
# A tool call that misquotes its arguments lands why and example inside the statement.
_SWALLOWED_MARKUP = ("<parameter", "</parameter>", "</statement>", "</why>")
_SWALLOWED_START = re.compile(r'(?:</(?:statement|parameter)>\s*)?<parameter name="')
_SWALLOWED_BLOCK = re.compile(
    r'<parameter name="(\w+)">(.*?)(?:\s*</(?:parameter|statement|why|example|scope|trigger|source)>)+(?:\s*</invoke>)?\s*', re.S
)
# The last swallowed argument often has no closing tag; accepted only after a </statement> or </parameter> opener.
_SWALLOWED_LAST = re.compile(r'<parameter name="(\w+)">(.*?)\s*', re.S)
_SWALLOWED_TAG = re.compile(r"</?(?:parameter|invoke|statement|why|example|scope|trigger|source)\b")

# scope and trigger are stored on the rule as text because that is what a human
# reads back. These are the indexed form used to find candidates: without them
# every lookup scanned the whole table and filtered in Python, on a path the
# UserPromptSubmit hook runs on every single turn.
SCOPE_SCHEMA = """
        create table if not exists rule_scope(
            rule_id integer not null,
            key text not null,
            primary key (rule_id, key)
        )
"""
SCOPE_INDEX = "create index if not exists rule_scope_key on rule_scope(key)"

TRIGGER_SCHEMA = """
        create table if not exists rule_trigger(
            rule_id integer not null,
            token text not null,
            primary key (rule_id, token)
        )
"""
TRIGGER_INDEX = "create index if not exists rule_trigger_token on rule_trigger(token)"

RULES_SCHEMA = """
        create table if not exists rules(
            id integer primary key,
            statement text not null,
            why text,
            example text,
            scope text not null default 'global',
            trigger text,
            source text,
            created_at integer not null,
            updated_at integer,
            surfaced_count integer not null default 0,
            last_surfaced_at integer,
            corrected_count integer not null default 0,
            last_corrected_at integer,
            retired_at integer
        )
"""

# High-water mark so a deleted rule's id is never reissued and a "rule#48" citation cannot rebind.
RULE_SEQ_SCHEMA = """
        create table if not exists rule_seq(
            id integer primary key check (id = 1),
            next_id integer not null
        )
"""


def _ensure_tables(conn: sqlite3.Connection) -> None:
    """Create the rule tables and index any rule stored before they existed."""
    conn.execute(RULES_SCHEMA)
    conn.execute(SCOPE_SCHEMA)
    conn.execute(SCOPE_INDEX)
    conn.execute(TRIGGER_SCHEMA)
    conn.execute(TRIGGER_INDEX)
    conn.execute(RULE_SEQ_SCHEMA)
    # Seeded before any delete can run, so forgetting the highest rule first cannot lower the mark.
    seeded = conn.execute(
        "insert or ignore into rule_seq(id, next_id) select 1, coalesce(max(id), 0) + 1 from rules"
    ).rowcount
    unindexed = conn.execute(
        "select id, scope, trigger from rules where id not in (select rule_id from rule_scope)"
    ).fetchall()
    for row in unindexed:
        _reindex(conn, row[0], row[1], row[2])
    if unindexed or seeded:
        conn.commit()


def _next_rule_id(conn: sqlite3.Connection) -> int:
    next_id = conn.execute("select next_id from rule_seq where id=1").fetchone()[0]
    highest = conn.execute("select coalesce(max(id), 0) from rules").fetchone()[0]
    # An older checkout writing the same brain can insert above the mark.
    next_id = max(next_id, highest + 1)
    conn.execute("update rule_seq set next_id=? where id=1", (next_id + 1,))
    return next_id


def _unindex(conn: sqlite3.Connection, rule_id: int) -> None:
    conn.execute("delete from rule_scope where rule_id=?", (rule_id,))
    conn.execute("delete from rule_trigger where rule_id=?", (rule_id,))


def _reindex(conn: sqlite3.Connection, rule_id: int, scope_text: str, trigger_text: str | None) -> None:
    _unindex(conn, rule_id)
    keys = [_GLOBAL_KEY] if scope_text == GLOBAL_SCOPE else scope_text.split()
    conn.executemany(
        "insert or ignore into rule_scope(rule_id, key) values (?, ?)",
        [(rule_id, key) for key in keys],
    )
    if trigger_text:
        conn.executemany(
            "insert or ignore into rule_trigger(rule_id, token) values (?, ?)",
            [(rule_id, token) for token in trigger_text.split()],
        )


def _candidate_sql(active: list[str], prompt_tokens: list[str]) -> tuple[str, tuple[Any, ...]]:
    """The candidate query, narrowed in SQL instead of scanned in Python.

    A scoped rule qualifies only when NO key of its scope is missing from the
    active set, which is the indexed form of "every key must be active".
    """
    # Every branch is driven off an index on rule_scope.key or
    # rule_trigger.token, so the number of rows examined follows the number of
    # rules that could match, not the number of rules stored.
    sources = ["select rule_id from rule_scope where key = ?"]
    params: list[Any] = [_GLOBAL_KEY]
    if active:
        holes = ",".join("?" * len(active))
        sources.append(
            f"select rule_id from rule_scope where key in ({holes}) group by rule_id "
            "having count(*) = (select count(*) from rule_scope total where total.rule_id = rule_scope.rule_id)"
        )
        params.extend(active)
    if prompt_tokens:
        holes = ",".join("?" * len(prompt_tokens))
        sources.append(f"select rule_id from rule_trigger where token in ({holes})")
        params.extend(prompt_tokens)
    candidates = " union ".join(sources)
    return f"select * from rules where retired_at is null and id in ({candidates})", tuple(params)


def _candidates(conn: sqlite3.Connection, active: list[str], prompt_tokens: list[str]) -> list[sqlite3.Row]:
    sql, params = _candidate_sql(active, prompt_tokens)
    return conn.execute(sql, params).fetchall()


def remember_rule(
    statement: str,
    scope: list[str] | str | None = None,
    why: str | None = None,
    example: str | None = None,
    trigger: list[str] | str | None = None,
    source: str | None = None,
    config: WorkbenchConfig | None = None,
) -> dict[str, Any]:
    """Store a rule, or sharpen the one it restates.

    A correction repeated in the same context is evidence about one rule, not
    two, so it amends: the example is kept and the rule is re-dated.
    """
    statement = (statement or "").strip()
    if not statement:
        return {"stored": False, "error": "statement is required"}
    if len(statement) > STATEMENT_MAX_CHARS:
        return {
            "stored": False,
            "error": f"statement is {len(statement)} chars; the limit is {STATEMENT_MAX_CHARS}. Put the reason in why and the case in example",
        }
    markup = [tag for tag in _SWALLOWED_MARKUP if tag in statement]
    if markup:
        return {
            "stored": False,
            "error": f"statement contains tool-call markup ({', '.join(markup)}); pass why and example as their own arguments",
        }
    config = config or default_config()
    keys, bad = _normalise_scope(scope)
    if bad:
        return {
            "stored": False,
            "error": f"scope keys must look like type:value (got {', '.join(bad)})",
            "known_types": list(KEY_PRECEDENCE),
        }
    scope_text = " ".join(keys) if keys else GLOBAL_SCOPE
    trigger_text = " ".join(_tokens(trigger)) or None
    now = int(time.time())
    config.workbench_home.mkdir(parents=True, exist_ok=True)
    conn = _connect(config)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_tables(conn)
        twin = _find_twin(conn, statement, scope_text)
        if twin is not None:
            merged_example = twin["example"] or example
            if twin["example"] and example and example.strip() not in twin["example"]:
                merged_example = f"{twin['example']}\n{example.strip()}"
            conn.execute(
                "update rules set statement=?, why=coalesce(?, why), example=?, "
                "trigger=coalesce(?, trigger), source=coalesce(?, source), updated_at=? where id=?",
                (statement, why, merged_example, trigger_text, source, now, twin["id"]),
            )
            _reindex(conn, twin["id"], scope_text, trigger_text or twin["trigger"])
            conn.commit()
            return {
                "id": twin["id"],
                "stored": True,
                "amended": True,
                "scope": scope_text,
                "note": "a rule this close already governed this scope, so it was sharpened rather than duplicated",
            }
        rule_id = _next_rule_id(conn)
        conn.execute(
            "insert into rules(id, statement, why, example, scope, trigger, source, created_at, updated_at) "
            "values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (rule_id, statement, why, example, scope_text, trigger_text, source, now, now),
        )
        _reindex(conn, rule_id, scope_text, trigger_text)
        conn.commit()
        result: dict[str, Any] = {
            "id": rule_id,
            "stored": True,
            "amended": False,
            "scope": scope_text,
            "specificity": len(keys),
        }
        if not keys:
            result["warning"] = (
                "stored as global, so it applies everywhere. If the correction only holds in one repo, "
                "workstream or audience, re-store it with that scope — a global rule that is wrong "
                "somewhere gets ignored everywhere."
            )
        return result
    finally:
        conn.close()


def rules_in_force(
    prompt: str | None = None,
    context: list[str] | str | None = None,
    project: str | None = None,
    limit: int = 10,
    config: WorkbenchConfig | None = None,
    record: bool = True,
) -> dict[str, Any]:
    """The rules that govern the active context, most specific first.

    A rule applies when every key in its scope is active, so a context that
    declares both `repo:x` and `workstream:y` inherits the rules of each. That
    is the whole inheritance mechanism: no parent pointers, just the key set.
    """
    config = config or default_config()
    active, bad = _normalise_scope(context)
    if project:
        active = sorted(set(active) | {f"repo:{project}"})
    if bad:
        return {"rules": [], "error": f"context keys must look like type:value (got {', '.join(bad)})"}
    if not config.brain_path.exists():
        return {"active_context": active, "rules": [], "warning": "no rules stored yet"}
    prompt_tokens = set(_tokens(prompt))
    conn = _connect(config)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_tables(conn)
        rows = _candidates(conn, active, sorted(prompt_tokens))
        scored: list[tuple[tuple[int, int], dict[str, Any]]] = []
        active_set = set(active)
        for row in rows:
            keys = [] if row["scope"] == GLOBAL_SCOPE else row["scope"].split()
            scope_hit = all(key in active_set for key in keys)
            trigger_hit = bool(prompt_tokens & set((row["trigger"] or "").split()))
            if not (scope_hit or trigger_hit):
                continue
            scored.append((_specificity(keys), _rule_dict(row, scope_hit=scope_hit, trigger_hit=trigger_hit)))
        scored.sort(key=lambda pair: (pair[0], pair[1].get("updated_at") or 0), reverse=True)
        chosen = [rule for _, rule in scored[:limit]]
        if record:
            _record_surfaced(conn, [rule["id"] for rule in chosen])
        result: dict[str, Any] = {"active_context": active, "rules": chosen}
        if chosen:
            # Every rule returned is in force; they govern different things. The
            # ordering only decides between rules about the SAME situation, so
            # that is the only case reported as a conflict.
            result["precedence"] = "most specific scope first; a tie falls to the highest-ranked key type, then the newest rule"
            clashes = _clashes(scored[:limit])
            if clashes:
                result["conflicts"] = clashes
                result["hint"] = (
                    "these rules are equally specific and say overlapping things — follow the one listed first, "
                    "say so, and narrow the scope of the other"
                )
        return result
    finally:
        conn.close()


def rule_feedback(rule_id: int, outcome: str, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """Record that a rule failed, or retire it.

    There is deliberately no "applied" outcome. Whether the model truly obeyed
    a rule is self-reported, and self-reported compliance is not evidence; what
    can be measured is that the rule was surfaced and that the user then had to
    correct the output anyway.
    """
    if outcome not in FEEDBACK_OUTCOMES:
        return {"id": rule_id, "recorded": False, "error": f"outcome must be one of {', '.join(FEEDBACK_OUTCOMES)}"}
    config = config or default_config()
    if not config.brain_path.exists():
        return {"id": rule_id, "recorded": False, "warning": "no rules stored yet"}
    now = int(time.time())
    conn = _connect(config)
    try:
        _ensure_tables(conn)
        if outcome == "retire":
            cursor = conn.execute("update rules set retired_at=? where id=? and retired_at is null", (now, rule_id))
            if cursor.rowcount:
                _unindex(conn, rule_id)
        else:
            cursor = conn.execute(
                "update rules set corrected_count = corrected_count + 1, last_corrected_at=? where id=?",
                (now, rule_id),
            )
        conn.commit()
        return {"id": rule_id, "recorded": cursor.rowcount > 0, "outcome": outcome}
    finally:
        conn.close()


def forget_rule(rule_id: int, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """Delete a rule and its index rows, naming the rule so a wrong id shows."""
    config = config or default_config()
    if not config.brain_path.exists():
        return {"id": rule_id, "matched": False, "warning": "no rules stored yet"}
    conn = _connect(config)
    try:
        _ensure_tables(conn)
        row = conn.execute("select statement, scope from rules where id=?", (rule_id,)).fetchone()
        if row is None:
            return {
                "id": rule_id,
                "matched": False,
                "warning": f"no rule with id {rule_id}; note ids are separate, delete a note with brain_forget",
            }
        conn.execute("delete from rules where id=?", (rule_id,))
        _unindex(conn, rule_id)
        conn.commit()
        return {"id": rule_id, "matched": True, "statement": row[0], "scope": row[1]}
    finally:
        conn.close()


def repair_rules(apply: bool = False, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """Split arguments swallowed into a statement back into their own fields; writes only when apply is set.

    Swallowed text is appended to a filled column rather than lost. A row with
    an argument that has no safe place, or markup that does not parse as whole
    arguments, is left unchanged and listed under manual instead.
    """
    config = config or default_config()
    if not config.brain_path.exists():
        return {"applied": False, "repairs": [], "manual": []}
    conn = _connect(config)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_tables(conn)
        repairs, manual = [], []
        for row in conn.execute("select * from rules order by id").fetchall():
            changes, reasons = _swallowed_changes(row)
            if reasons:
                manual.append({"id": row["id"], "reasons": reasons})
            elif changes:
                repairs.append({"id": row["id"], "before": {field: row[field] for field in changes}, "after": changes})
        if apply:
            for repair in repairs:
                after = repair["after"]
                assignments = ", ".join(f"{field}=?" for field in after)
                conn.execute(f"update rules set {assignments} where id=?", (*after.values(), repair["id"]))
                row = conn.execute("select scope, trigger from rules where id=?", (repair["id"],)).fetchone()
                _reindex(conn, repair["id"], row["scope"], row["trigger"])
            conn.commit()
        return {"applied": apply, "repairs": repairs, "manual": manual}
    finally:
        conn.close()


def _swallowed_changes(row: sqlite3.Row) -> tuple[dict[str, str], list[str]]:
    """The column values a swallowed statement should become, and why it cannot be repaired automatically."""
    statement = row["statement"]
    start = _SWALLOWED_START.search(statement)
    if not start:
        return {}, []
    head = statement[: start.start()].strip()
    blocks, pos = [], statement.index("<parameter", start.start())
    opened = pos > start.start()
    while pos < len(statement):
        block = _SWALLOWED_BLOCK.match(statement, pos) or (opened and _SWALLOWED_LAST.fullmatch(statement, pos))
        if not block or _SWALLOWED_TAG.search(block.group(2)):
            return {}, ["the markup does not parse as whole swallowed arguments"]
        blocks.append((block.group(1), block.group(2).strip()))
        pos = block.end()
    if not head:
        return {}, ["no statement text comes before the markup"]
    changes, reasons = {"statement": head}, []
    for name, value in blocks:
        if not value:
            continue
        if name in ("why", "example", "source"):
            if value not in (row[name] or ""):
                changes[name] = f"{row[name]}\n{value}" if row[name] else value
        elif name == "trigger":
            tokens = _tokens(_json_list(value))
            if not tokens:
                reasons.append(f"trigger {value} has no usable words")
            elif not row["trigger"]:
                changes["trigger"] = " ".join(tokens)
            elif not set(tokens) <= set(_tokens(row["trigger"])):
                reasons.append(f"trigger {value} would replace stored trigger {row['trigger']}")
        elif name == "scope":
            keys, bad = _normalise_scope(_json_list(value))
            if bad or not keys:
                reasons.append(f"scope {value} is not type:value keys")
            elif row["scope"] == GLOBAL_SCOPE:
                changes["scope"] = " ".join(keys)
            elif set(keys) != set(row["scope"].split()):
                reasons.append(f"scope {value} would replace stored scope {row['scope']}")
        else:
            reasons.append(f"{name} is not a rule field")
    return ({}, reasons) if reasons else (changes, [])


def _json_list(value: str) -> list[str] | str:
    """A list argument arrives as JSON text, e.g. ["repo:x"]; anything else is taken as words."""
    try:
        parsed = json.loads(value)
    except ValueError:
        return value
    return [str(item) for item in parsed] if isinstance(parsed, list) else value


def context_view(key: str, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """Everything the workbench knows about behaving in one context.

    Health flags are the reason this view exists: a rule nobody has ever been
    shown is probably mis-scoped, and one that keeps being corrected after it
    was shown is probably wrong.
    """
    key = (key or "").strip()
    if not _KEY_RE.match(key):
        return {"context": key, "error": "context key must look like type:value, e.g. repo:my-service"}
    config = config or default_config()
    if not config.brain_path.exists():
        return {"context": key, "rules": [], "warning": "no rules stored yet"}
    conn = _connect(config)
    conn.row_factory = sqlite3.Row
    try:
        _ensure_tables(conn)
        rows = conn.execute(
            "select * from rules where retired_at is null and id in "
            "(select rule_id from rule_scope where key in (?, ?))",
            (key, _GLOBAL_KEY),
        ).fetchall()
        rules = [_rule_dict(row, scope_hit=True, trigger_hit=False) for row in rows]
        rules.sort(key=lambda rule: (rule["specificity"], rule.get("updated_at") or 0), reverse=True)
        never = [rule["id"] for rule in rules if not rule.get("surfaced_count")]
        failing = [rule["id"] for rule in rules if rule.get("corrected_count", 0) >= 2]
        result: dict[str, Any] = {"context": key, "rules": rules}
        if never:
            result["never_surfaced"] = never
            result["never_surfaced_hint"] = "never shown in this context — likely scoped to keys that never co-occur"
        if failing:
            result["failing"] = failing
            result["failing_hint"] = "corrected more than once after being shown — the rule itself is probably wrong"
        return result
    finally:
        conn.close()


def _normalise_scope(scope: list[str] | str | None) -> tuple[list[str], list[str]]:
    raw = _tokens(scope)
    keys = [item for item in raw if item != GLOBAL_SCOPE]
    bad = [item for item in keys if not _KEY_RE.match(item)]
    return sorted(set(keys)), bad


def _tokens(value: list[str] | str | None) -> list[str]:
    if value is None:
        return []
    items = value.split() if isinstance(value, str) else [str(item) for item in value]
    return [item.strip().lower() for item in items if item and item.strip()]


def _specificity(keys: list[str]) -> tuple[int, int]:
    """More matched keys wins; a tie falls to the highest-ranked key type."""
    if not keys:
        return (0, -1)
    ranks = [
        len(KEY_PRECEDENCE) - KEY_PRECEDENCE.index(key.split(":", 1)[0])
        if key.split(":", 1)[0] in KEY_PRECEDENCE
        else 0
        for key in keys
    ]
    return (len(keys), max(ranks))


def _find_twin(conn: sqlite3.Connection, statement: str, scope_text: str) -> sqlite3.Row | None:
    wanted = set(_tokens(statement))
    if not wanted:
        return None
    for row in conn.execute("select * from rules where scope=? and retired_at is null", (scope_text,)):
        existing = set(_tokens(row["statement"]))
        if not existing:
            continue
        overlap = len(wanted & existing) / max(len(wanted), len(existing))
        if overlap >= _SIMILAR_RATIO:
            return row
    return None


def _clashes(scored: list[tuple[tuple[int, int], dict[str, Any]]]) -> list[list[int]]:
    """Groups of equally-specific rules whose statements overlap.

    Two rules of equal standing that say different things are not a conflict,
    they are two rules. Only an overlapping statement is ambiguous.
    """
    groups: list[list[int]] = []
    for index, (score, rule) in enumerate(scored):
        tokens = set(_tokens(rule["statement"]))
        rivals = [
            other["id"]
            for other_score, other in scored[index + 1 :]
            if other_score == score
            and tokens
            and len(tokens & set(_tokens(other["statement"]))) / max(len(tokens), len(set(_tokens(other["statement"])))) >= _SIMILAR_RATIO
        ]
        if rivals:
            groups.append([rule["id"], *rivals])
    return groups


def record_surfaced(rule_ids: list[int], config: WorkbenchConfig | None = None) -> None:
    """Count an exposure for rules a caller of rules_in_force(record=False) actually showed."""
    if not rule_ids:
        return
    conn = _connect(config or default_config())
    try:
        _record_surfaced(conn, rule_ids)
    finally:
        conn.close()


def _record_surfaced(conn: sqlite3.Connection, rule_ids: list[int]) -> None:
    """Count an exposure, best effort — same discipline as recall telemetry."""
    if not rule_ids:
        return
    now = int(time.time())
    try:
        conn.executemany(
            "update rules set surfaced_count = surfaced_count + 1, last_surfaced_at=? where id=?",
            [(now, rule_id) for rule_id in rule_ids],
        )
        conn.commit()
    except sqlite3.Error:
        pass


def _rule_dict(row: sqlite3.Row, *, scope_hit: bool, trigger_hit: bool) -> dict[str, Any]:
    keys = [] if row["scope"] == GLOBAL_SCOPE else row["scope"].split()
    rule = {
        "id": row["id"],
        "statement": row["statement"],
        "scope": row["scope"],
        "specificity": len(keys),
        "matched_by": "scope" if scope_hit else "trigger",
    }
    for field in ("why", "example", "source", "trigger"):
        if row[field]:
            rule[field] = row[field]
    for field in ("surfaced_count", "corrected_count"):
        if row[field]:
            rule[field] = row[field]
    for field in ("updated_at", "last_surfaced_at", "last_corrected_at"):
        if row[field]:
            rule[field] = row[field]
            rule[f"{field}_iso"] = _iso(row[field])
    if trigger_hit and not scope_hit:
        rule["note"] = "matched on a trigger word, not on the active context"
    return rule
