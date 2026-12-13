from __future__ import annotations

import calendar
import os
import re
import sqlite3
import tempfile
import time
from dataclasses import asdict, dataclass, replace
from functools import cached_property
from pathlib import Path
from typing import Any, Callable

from .config import CLONE_ROOT, WorkbenchConfig, default_config
from .util import iter_files, read_text_limited


KNOWLEDGE_NAMES = {
    "AGENTS.md",
    "CLAUDE.md",
    "GEMINI.md",
    "SKILL.md",
    "README.md",
    "CODEX_HANDOFF.md",
    "COMMANDS.md",
    "copilot-instructions.md",
}


@dataclass
class SearchHit:
    path: str
    line: int
    score: int
    title: str
    snippet: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def search_knowledge(query: str, config: WorkbenchConfig | None = None, limit: int | None = None) -> dict[str, Any]:
    config = config or default_config()
    limit = limit or config.max_search_results
    terms = _terms(query)
    if not terms:
        return {"query": query, "hits": []}
    hits: list[SearchHit] = []
    for path in iter_files([config.repo_root, config.projects_root], max_depth=5, names=KNOWLEDGE_NAMES, suffixes={".md"}):
        if path.stat().st_size > config.max_text_bytes:
            continue
        try:
            lines = read_text_limited(path, config.max_text_bytes).splitlines()
        except OSError:
            continue
        title = _title(lines, path)
        for line_number, line in enumerate(lines, start=1):
            line_lower = line.lower()
            score = sum(1 for term in terms if term in line_lower)
            if score:
                hits.append(SearchHit(str(path), line_number, score, title, line.strip()[:500]))
    hits.sort(key=lambda hit: (-hit.score, hit.path, hit.line))
    return {"query": query, "hits": [hit.to_dict() for hit in hits[:limit]]}


def context_for_path(path_text: str, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    config = config or default_config()
    path = Path(path_text).expanduser()
    if not path.exists():
        return {"path": str(path), "exists": False, "docs": [], "commands": [], "warnings": ["path does not exist"]}
    if path.is_file():
        root = path.parent
    else:
        root = path
    docs = []
    commands = []
    warnings = []
    for doc in iter_files([root], max_depth=3, names=KNOWLEDGE_NAMES):
        try:
            text = read_text_limited(doc, 128_000)
        except OSError:
            continue
        docs.append({"path": str(doc), "title": _title(text.splitlines(), doc)})
        commands.extend(_extract_commands(text, doc))
    if not docs:
        warnings.append("No common agent/project docs found.")
    return {
        "path": str(path),
        "exists": True,
        "docs": docs[:30],
        "commands": commands[:50],
        "warnings": warnings,
    }


_PROD_HINT = re.compile(r"\b(prod|production|live|deploy|deployed|hotfix|rollback|incident)\b", re.IGNORECASE)


def brief_task(query: str, config: WorkbenchConfig | None = None, session_id: str | None = None) -> dict[str, Any]:
    """One-call orchestrated brief: code index + agent docs + brain notes + repo commands.

    session_id is the caller's own session, so its claims are not reported back to it.
    """
    config = config or default_config()
    from .brain import recall
    from .code_index import code_search, index_status

    code_hits = code_search(query, config, limit=15)
    doc_hits = search_knowledge(query, config, limit=15)
    memory = recall(query=query, limit=10, config=config)
    references = recall(query=query, kind="reference", limit=5, config=config)
    likely_repos = _merge_likely_repos(doc_hits["hits"], code_hits.get("hits", []), config)
    commands = []
    for repo in likely_repos[:2]:
        context = context_for_path(repo, config)
        commands.extend(context["commands"][:10])
    brief: dict[str, Any] = {
        "query": query,
        "likely_repos": likely_repos,
        "code_hits": code_hits.get("hits", []),
        "doc_hits": doc_hits["hits"],
        "brain_notes": memory.get("notes", []),
        "pinned_references": references.get("notes", []),
        "commands": commands[:20],
        "index_status": index_status(config),
    }
    warnings: list[str] = []
    if code_hits.get("warning"):
        warnings.append(code_hits["warning"])
    warnings.extend(_claim_warnings(brief["code_hits"], session_id, config))
    if _PROD_HINT.search(query):
        from .repo_state import repo_state

        states = {}
        for repo in likely_repos[:3]:
            state = repo_state(repo, config)
            if state.get("error"):
                continue
            states[repo] = {key: state.get(key) for key in ("branch", "baseline", "ahead_of_baseline", "behind_baseline")}
            warnings.extend(state.get("warnings", []))
        if states:
            brief["repo_state"] = states
    if warnings:
        brief["warnings"] = warnings
    return brief


def _claim_warnings(code_hits: list[dict[str, Any]], session_id: str | None, config: WorkbenchConfig) -> list[str]:
    from .ledger import STAMP, open_claims

    shown = {os.path.realpath(Path(hit["repo_path"]) / hit["path"]): f"{Path(hit['repo_path']).name}/{hit['path']}" for hit in code_hits}
    warnings = []
    for claim in open_claims(list(shown), session_id, config):
        minutes = int(time.time() - calendar.timegm(time.strptime(claim["claimed_at"], STAMP))) // 60
        age = f"{minutes} minutes" if minutes < 120 else f"{minutes // 60} hours"
        warnings.append(f"another session ({claim['session_id'][:8]}) claimed {shown[claim['path']]} {age} ago")
    return warnings


def find_service_context(service_name: str, config: WorkbenchConfig | None = None) -> dict[str, Any]:
    config = config or default_config()
    candidates = []
    for root in [config.repo_root, config.projects_root]:
        if not root.exists():
            continue
        for child in root.iterdir():
            if child.is_dir() and service_name.lower() in child.name.lower():
                candidates.append(context_for_path(str(child), config))
    if not candidates:
        search = search_knowledge(service_name, config, limit=20)
        return {"service": service_name, "matches": [], "search_hits": search["hits"]}
    return {"service": service_name, "matches": candidates}


def _terms(query: str) -> list[str]:
    return [term.lower() for term in re.findall(r"[A-Za-z0-9_-]{2,}", query)]


def _title(lines: list[str], path: Path) -> str:
    for line in lines[:20]:
        if line.startswith("#"):
            return line.lstrip("#").strip()
    return path.name


def _extract_commands(text: str, source: Path) -> list[dict[str, str]]:
    commands = []
    in_fence = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence and stripped and not stripped.startswith("#"):
            if re.match(r"^(python|pytest|npm|yarn|pnpm|bun|go|cargo|make|docker|kubectl|gh|git)\b", stripped):
                commands.append({"source": str(source), "command": stripped})
    return commands


def _likely_repos(hits: list[dict[str, Any]], config: WorkbenchConfig) -> list[str]:
    counts: dict[str, int] = {}
    _count_doc_hits(hits, counts, config)
    return [repo for repo, _ in sorted(counts.items(), key=lambda item: -item[1])[:10]]


def _merge_likely_repos(
    doc_hits: list[dict[str, Any]],
    code_hits: list[dict[str, Any]],
    config: WorkbenchConfig,
) -> list[str]:
    counts: dict[str, int] = {}
    _count_doc_hits(doc_hits, counts, config)
    for hit in code_hits:
        repo = hit.get("repo_path")
        if repo:
            counts[repo] = counts.get(repo, 0) + 1
    return [repo for repo, _ in sorted(counts.items(), key=lambda item: -item[1])[:10]]


def _count_doc_hits(hits: list[dict[str, Any]], counts: dict[str, int], config: WorkbenchConfig) -> None:
    for hit in hits:
        path = Path(hit["path"])
        for root in [config.repo_root, config.projects_root]:
            try:
                rel = path.relative_to(root)
            except ValueError:
                continue
            if rel.parts:
                repo = str(root / rel.parts[0])
                counts[repo] = counts.get(repo, 0) + int(hit.get("score", 1))


# Paths under ".state/" resolve against the state dir; every other path against this clone.
STORES: list[dict[str, Any]] = [
    {
        "store": "notes",
        "group": "brain",
        "answers": "What is true: decisions, facts, gotchas, preferences, todos and pinned references",
        "writers": "brain_remember, brain_amend, brain_resolve, brain_promote",
        "readers": "brain_recall, brief_task, the SessionStart and UserPromptSubmit hooks",
        "when": "on demand; recent notes at session start; strong matches on every prompt",
        "path": ".state/brain.sqlite",
    },
    {
        "store": "note_stats",
        "group": "brain",
        "answers": "Which notes get read, how often, and when last",
        "writers": "every recall hit, the prompt hook's included",
        "readers": "recall ranking, brain_health",
        "when": "on every recall",
        "path": ".state/brain.sqlite",
    },
    {
        "store": "brain_health_runs",
        "group": "brain",
        "answers": "How each brain health check moved from run to run",
        "writers": "brain_health",
        "readers": "anything drawing health trends",
        "when": "on every brain_health run",
        "path": ".state/ledger.sqlite",
    },
    {
        "store": "rules",
        "group": "rules",
        "answers": "How to behave in a given context, learned from corrections",
        "writers": "brain_rule_remember, brain_rule_feedback, brain_rule_forget",
        "readers": "brain_rules_in_force, brain_context, the UserPromptSubmit and SubagentStart hooks",
        "when": "on every prompt, matched by scope",
        "path": ".state/brain.sqlite",
    },
    {
        "store": "guard_patterns",
        "group": "rules",
        "answers": "Which shell commands need a second look before they run",
        "writers": "the user, starting from harness/guard-patterns.example.txt",
        "readers": "the PreToolUse guard hook",
        "when": "before every shell command",
        "path": ".state/guard-patterns.txt",
    },
    {
        "store": "standing_instructions",
        "group": "harness",
        "answers": "What every agent session is told before the first prompt",
        "writers": "maintainers, by pull request",
        "readers": "setup.sh, which copies it into each agent's instruction file",
        "when": "at every session start",
        "path": "harness/standing-instructions.md",
    },
    {
        "store": "hooks",
        "group": "harness",
        "answers": "What runs on session start, each prompt, each edit, each subagent and each stop",
        "writers": "maintainers, by pull request",
        "readers": "Claude Code, once install_hooks.py registers them",
        "when": "on every hook event",
        "path": "harness/hooks",
    },
    {
        "store": "session_ledger",
        "group": "harness",
        "answers": "Which session is in which repo and branch, what state it is in, and which files it is editing",
        "writers": "the SessionStart and claim-edit hooks; the crew state hooks and status line wrapper when installed",
        "readers": "brief_task claim warnings, brain_health, crew status",
        "when": "at session start and on every edit",
        "path": ".state/ledger.sqlite",
    },
    {
        "store": "code_index",
        "group": "harness",
        "answers": "Where code and docs live across the local repos",
        "writers": "rebuild_code_index, refresh_code_index, the SessionStart hook in the background",
        "readers": "code_search, brief_task, codebase_overview, brain_health",
        "when": "refreshed at session start, read on demand",
        "path": ".state/index.sqlite",
    },
    {
        "store": "skills",
        "group": "playbooks",
        "answers": "Step-by-step procedures an agent loads when a task calls for one",
        "writers": "maintainers, by pull request",
        "readers": "agents, through the skill list setup.sh links in",
        "when": "on demand",
        "path": "harness/skills",
    },
    {
        "store": "agent_types",
        "group": "playbooks",
        "answers": "The briefs and return contracts of scout, implementer and adversary",
        "writers": "maintainers, by pull request",
        "readers": "the parent agent when it spawns one, validate_return.py on the reply",
        "when": "on every typed spawn",
        "path": "harness/agents",
    },
    {
        "store": "coding_discipline",
        "group": "playbooks",
        "answers": "How to change code: think first, keep it simple, keep it surgical, prove it",
        "writers": "maintainers, by pull request",
        "readers": "agents, before a nontrivial change",
        "when": "on demand",
        "path": "harness/coding-discipline.md",
    },
]

_STORE_COUNTS = {
    "notes": "select count(*) from notes",
    "note_stats": "select count(*) from note_stats",
    "brain_health_runs": "select count(*) from brain_health_runs",
    "rules": "select count(*) from rules where retired_at is null",
    "session_ledger": "select count(*) from sessions",
    "code_index": "select count(*) from documents",
}


def stores(state_dir: str | Path | None = None) -> list[dict[str, Any]]:
    """STORES with each store's live size in bytes and its item count, None where it cannot be counted."""
    from .graph import connect_readonly
    from .scanners import _path_size

    config = _health_config(state_dir)
    result = []
    for entry in STORES:
        path = _store_path(entry["path"], config)
        size = items = None
        if path.exists():
            size = _path_size(path)
            if path.is_dir():
                items = sum(1 for child in path.iterdir() if not child.name.startswith("."))
            elif entry["store"] in _STORE_COUNTS:
                conn = connect_readonly(path)
                try:
                    items = conn.execute(_STORE_COUNTS[entry["store"]]).fetchone()[0]
                except sqlite3.OperationalError:
                    items = None
                finally:
                    conn.close()
        result.append({**entry, "path": str(path), "size_bytes": size, "items": items})
    return result


DAILY_CHECKS = (
    "stale_30d",
    "changed_7d",
    "dangling_brain_ref",
    "dead_path_ref",
    "not_indexed",
    "rule_near_dup",
    "rule_corrupt",
    "rule_never_surfaced",
    "rule_corrected",
    "absolute_rule_without_why",
    "note_size",
    "standing_instructions_size",
)
WEEKLY_CHECKS = DAILY_CHECKS + ("injected_block_size", "doc_dead_paths")

DAY = 24 * 3600
HEALTH_SAMPLE_SIZE = 10
NOTE_BYTES_BUDGET = 8 * 1024
STANDING_LINES_BUDGET = 60
BLOCK_BUDGETS = {"session_start": 2500, "recall": 800}
RECALL_SAMPLE_PROMPTS = 10
RULE_STATEMENT_LIMIT = 600

# A ref needs a directory part: a bare file name cannot be placed in a repo without guessing.
_PATH_LINE = re.compile(r"(?<![\w/.:~@-])(~?/?(?:[\w.-]+/)+[\w.-]+\.[A-Za-z]\w*):(\d+)")
_AMENDED = re.compile(r"\[AMENDED (\d{4}-\d{2}-\d{2})\]")
_RULE_MARKUP = re.compile(r"<parameter|</statement>|</why>")
_ABSOLUTE = re.compile(r"\b(?:never|always)\b", re.IGNORECASE)

_SEVERITY = {
    "stale_30d": "info",
    "changed_7d": "info",
    "dangling_brain_ref": "warn",
    "dead_path_ref": "warn",
    "not_indexed": "info",
    "rule_near_dup": "warn",
    "rule_corrupt": "high",
    "rule_never_surfaced": "warn",
    "rule_corrected": "high",
    "absolute_rule_without_why": "warn",
    "note_size": "warn",
    "standing_instructions_size": "warn",
    "injected_block_size": "high",
    "doc_dead_paths": "info",
}


def brain_health(
    state_dir: str | Path | None = None, *, checks: list[str] | tuple[str, ...] | None = None, record: bool = True
) -> dict[str, Any]:
    """Run the hygiene checks against a read-only brain and record the counts in the ledger.

    checks=None runs the daily tier; pass WEEKLY_CHECKS, or any names from it, to choose.
    record=False leaves the ledger untouched, for read-only callers such as the bench.
    """
    from .graph import connect_readonly
    from .ledger import record_health_run

    config = _health_config(state_dir)
    now = int(time.time())
    names = DAILY_CHECKS if checks is None else tuple(checks)
    unknown = [name for name in names if name not in _CHECKS]
    if unknown:
        return {"generated_at": now, "checks": [], "error": f"unknown check(s): {', '.join(unknown)}", "known": list(WEEKLY_CHECKS)}
    if not config.brain_path.exists():
        return {"generated_at": now, "checks": [], "warning": "brain is empty; store notes with brain_remember"}
    conn = connect_readonly(config.brain_path)
    try:
        scan = _Scan(conn, config, now)
        results = []
        for name in names:
            started = time.perf_counter()
            outcome = _CHECKS[name](scan)
            results.append(
                {
                    "check": name,
                    "count": outcome["count"],
                    "sample_ids": outcome["sample_ids"][:HEALTH_SAMPLE_SIZE],
                    "severity": _SEVERITY[name],
                    "cost_ms": int((time.perf_counter() - started) * 1000),
                    "suppressed": bool(outcome.get("reason")),
                    "reason": outcome.get("reason"),
                }
            )
    finally:
        conn.close()
    # A suppressed count is known to mislead, so it stays out of the trend.
    if record:
        record_health_run(now, [check for check in results if not check["suppressed"]], config)
    return {"generated_at": now, "checks": results}


def _health_config(state_dir: str | Path | None) -> WorkbenchConfig:
    config = default_config()
    return config if state_dir is None else replace(config, workbench_home=Path(state_dir).expanduser())


def _store_path(path: str, config: WorkbenchConfig) -> Path:
    if path.startswith(".state/"):
        return config.workbench_home / path.removeprefix(".state/")
    return CLONE_ROOT / path


class _Scan:
    """Rows the checks share, each loaded once on first use."""

    def __init__(self, conn: sqlite3.Connection, config: WorkbenchConfig, now: int) -> None:
        self.conn = conn
        self.config = config
        self.now = now

    def has_table(self, name: str) -> bool:
        # fetchall, not fetchone: an unfinished statement would hold the read lock for the whole run.
        return bool(self.conn.execute("select 1 from sqlite_master where name=?", (name,)).fetchall())

    def rows(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        cursor = self.conn.cursor()
        cursor.row_factory = sqlite3.Row
        return cursor.execute(sql, params).fetchall()

    @cached_property
    def notes(self) -> list[sqlite3.Row]:
        return self.rows(
            "select rowid as id, content, kind, project, created_at, resolved_at, superseded_by from notes order by rowid"
        )

    @cached_property
    def active(self) -> list[sqlite3.Row]:
        return [note for note in self.notes if not note["resolved_at"] and not note["superseded_by"]]

    @cached_property
    def rules(self) -> list[sqlite3.Row]:
        if not self.has_table("rules"):
            return []
        return self.rows("select * from rules where retired_at is null order by id")

    @cached_property
    def index_repos(self) -> dict[str, Path] | None:
        """Indexed repo name to path, or None when there is no index to ask."""
        from .graph import connect_readonly

        if not self.config.index_path.exists():
            return None
        conn = connect_readonly(self.config.index_path)
        try:
            rows = conn.execute("select name, path from repos").fetchall()
        except sqlite3.OperationalError:
            return None
        finally:
            conn.close()
        return {name: Path(path) for name, path in rows}


def _found(items: list[Any], reason: str | None = None) -> dict[str, Any]:
    return {"count": len(items), "sample_ids": items, "reason": reason}


def _check_stale(scan: _Scan) -> dict[str, Any]:
    cutoff = scan.now - 30 * DAY
    last = {}
    if scan.has_table("note_stats"):
        last = dict(scan.conn.execute("select note_id, last_recalled_at from note_stats where last_recalled_at is not null"))
    stale = [note for note in scan.active if max(note["created_at"], last.get(note["id"]) or 0) < cutoff]
    stale.sort(key=lambda note: (last.get(note["id"]) or 0, note["id"]))
    oldest = min(last.values(), default=None)
    reason = None
    if oldest is None:
        reason = "no recall has been recorded yet, so every note would read as stale"
    elif oldest > cutoff:
        reason = f"recall stats began {(scan.now - oldest) // DAY} days ago; a note can only read as stale after 30"
    return _found([note["id"] for note in stale], reason)


def _check_changed(scan: _Scan) -> dict[str, Any]:
    cutoff = scan.now - 7 * DAY
    since = time.strftime("%Y-%m-%d", time.localtime(cutoff))
    changed = [
        note
        for note in scan.notes
        if note["created_at"] >= cutoff or any(stamp >= since for stamp in _AMENDED.findall(note["content"]))
    ]
    return _found([note["id"] for note in sorted(changed, key=lambda note: -note["id"])])


def _check_dangling(scan: _Scan) -> dict[str, Any]:
    from .graph import REF_PATTERN, build

    data = build(scan.conn, with_content=True)
    inactive = {note["id"] for note in scan.notes if note["resolved_at"] or note["superseded_by"]}
    holders = [ref["from"] for ref in data["dangling"]]
    for node in data["nodes"]:
        for target in dict.fromkeys(int(match) for match in REF_PATTERN.findall(node["content"])):
            if target in inactive and target != node["id"]:
                holders.append(node["id"])
    return {"count": len(holders), "sample_ids": list(dict.fromkeys(holders)), "reason": None}


def _check_dead_paths(scan: _Scan) -> dict[str, Any]:
    repos = scan.index_repos or {}
    lines: dict[Path, int | None] = {}
    holders = []
    for note in scan.active:
        project = note["project"] or ""
        for raw, line in _PATH_LINE.findall(note["content"]):
            if raw.startswith(("/", "~")):
                path = Path(raw).expanduser()
            elif project in repos:
                path = repos[project] / raw
                if raw.startswith(f"{project}/") and not path.exists():
                    path = repos[project].parent / raw
            else:
                continue
            if path not in lines:
                lines[path] = _line_count(path)
            if lines[path] is None or int(line) > lines[path]:
                holders.append(note["id"])
    return {"count": len(holders), "sample_ids": list(dict.fromkeys(holders)), "reason": None}


def _line_count(path: Path) -> int | None:
    """Lines in a file, or None when it is not a readable file."""
    try:
        if not path.is_file():
            return None
        count = 0
        last = b"\n"
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 16), b""):
                count += chunk.count(b"\n")
                last = chunk[-1:]
        return count + (last != b"\n")
    except OSError:
        return None


def _check_not_indexed(scan: _Scan) -> dict[str, Any]:
    from .graph import connect_readonly
    from .ledger import ledger_path
    from .repo_state import is_linked_worktree, main_worktree

    repos = scan.index_repos
    if repos is None:
        return _found([], "no code index to compare against; run index first")
    projects = {note["project"] for note in scan.active if note["project"]}
    ledger = ledger_path(scan.config)
    if ledger.exists():
        conn = connect_readonly(ledger)
        try:
            sessions = [row[0] for row in conn.execute("select distinct repo from sessions where repo is not null")]
        except sqlite3.OperationalError:
            sessions = []
        finally:
            conn.close()
        for repo in map(Path, sessions):
            # A worktree is indexed under its main checkout's name.
            if repo.name not in repos and repo.is_dir() and is_linked_worktree(repo):
                repo = main_worktree(repo)
            projects.add(repo.name)
    return _found(sorted(project for project in projects if project not in repos))


def _check_rule_near_dup(scan: _Scan) -> dict[str, Any]:
    from .brain import _fts_query
    from .rules import _SIMILAR_RATIO, _tokens, overlap

    tokens = {rule["id"]: set(_tokens(rule["statement"])) for rule in scan.rules}
    pairs = []
    ids = list(tokens)
    for index, left in enumerate(ids):
        for right in ids[index + 1 :]:
            if overlap(tokens[left], tokens[right]) >= _SIMILAR_RATIO:
                pairs.append(f"rule#{left} rule#{right}")
    for rule in scan.rules:
        # The longest words are the most telling, and a short query keeps bm25 cheap.
        terms = sorted(set(re.findall(r"[A-Za-z0-9_/-]{2,}", rule["statement"])), key=lambda term: (-len(term), term))[:6]
        if not terms:
            continue
        # A note far longer than the rule cannot reach the overlap ratio with it.
        rows = scan.conn.execute(
            "select rowid, kind, content from notes where notes match ? and resolved_at is null "
            "and superseded_by is null and length(content) <= ? order by bm25(notes) limit 5",
            (_fts_query(" ".join(terms)), 3 * len(rule["statement"])),
        ).fetchall()
        for note_id, kind, content in rows:
            if overlap(tokens[rule["id"]], set(_tokens(content))) >= _SIMILAR_RATIO:
                pairs.append(f"rule#{rule['id']} {kind}#{note_id}")
    return _found(pairs)


def _check_rule_corrupt(scan: _Scan) -> dict[str, Any]:
    return _found(
        [
            rule["id"]
            for rule in scan.rules
            if _RULE_MARKUP.search(rule["statement"])
            or (len(rule["statement"]) > RULE_STATEMENT_LIMIT and not (rule["why"] or "").strip())
        ]
    )


def _check_rule_never_surfaced(scan: _Scan) -> dict[str, Any]:
    cutoff = scan.now - 14 * DAY
    return _found([rule["id"] for rule in scan.rules if not rule["surfaced_count"] and rule["created_at"] < cutoff])


def _check_rule_corrected(scan: _Scan) -> dict[str, Any]:
    return _found([rule["id"] for rule in scan.rules if rule["corrected_count"] >= 2])


def _check_absolute_rule(scan: _Scan) -> dict[str, Any]:
    return _found(
        [rule["id"] for rule in scan.rules if _ABSOLUTE.search(rule["statement"]) and not (rule["why"] or "").strip()]
    )


def _check_note_size(scan: _Scan) -> dict[str, Any]:
    sizes = {note["id"]: len(note["content"].encode("utf-8")) for note in scan.active}
    large = sorted((note_id for note_id, size in sizes.items() if size > NOTE_BYTES_BUDGET), key=lambda note_id: -sizes[note_id])
    return _found(large)


def _check_standing_instructions(scan: _Scan) -> dict[str, Any]:
    relative = "harness/standing-instructions.md"
    count = _line_count(CLONE_ROOT / relative)
    if count is None:
        return _found([], f"{relative} not found in this clone")
    return _found([relative] if count > STANDING_LINES_BUDGET else [])


def _check_injected_blocks(scan: _Scan) -> dict[str, Any]:
    """Build each hook block in-process from a copy, since building one records recall and surfacing."""
    from .cli import RULES_BRIEF_LIMIT, _format_rules_brief, _recall_brief
    from .model_guidance import BUDGETS, guidance_files, rendered_sizes
    from .rules import rules_in_force

    over = []
    with tempfile.TemporaryDirectory() as tmp:
        copy = replace(scan.config, workbench_home=Path(tmp))
        target = sqlite3.connect(copy.brain_path)
        try:
            scan.conn.backup(target)
        finally:
            target.close()
        repo_keys = sorted({key for rule in scan.rules for key in rule["scope"].split() if key.startswith("repo:")})
        contexts = [[], *([key] for key in repo_keys)]
        if len(_session_start_block(copy, contexts)) > BLOCK_BUDGETS["session_start"]:
            over.append("session_start")
        recent = sorted(scan.active, key=lambda note: -note["created_at"])[:RECALL_SAMPLE_PROMPTS]
        for note in recent:
            if len(_recall_brief(note["content"].strip().split("\n", 1)[0], copy)) > BLOCK_BUDGETS["recall"]:
                over.append(f"recall:{note['kind']}#{note['id']}")
        for context in contexts:
            in_scope = rules_in_force(context=context, limit=max(len(scan.rules), 1), config=copy, record=False).get("rules") or []
            # The hook asks for the top RULES_BRIEF_LIMIT; the rest of this list is what that limit drops.
            shown = _format_rules_brief({"rules": in_scope[:RULES_BRIEF_LIMIT]}, copy, None, False)[1]
            if len(shown) < len(in_scope):
                over.append(f"rules:{context[0] if context else 'global'}")
    for guide in guidance_files():
        over += [f"guidance:{guide['stem']}:{block}" for block, size in rendered_sizes(guide).items() if size > BUDGETS[block]]
    return _found(over)


def _session_start_block(config: WorkbenchConfig, contexts: list[list[str]] | None = None) -> str:
    """Everything harness/hooks/session-start.sh can print at once, as after a compact: the largest guidance and rules blocks.

    Call it on a copy of the brain: the rules brief records which rules it surfaced.
    """
    from .brain import recall
    from .cli import RULES_BRIEF_LIMIT, _format_rules_brief
    from .model_guidance import guidance_files, render
    from .reminders import reminder_brief
    from .rules import rules_in_force

    lines = [f"This session's id: {'0' * 36} (pass it as session_id to brief_task)."]
    roles = ((), ("lead",), ("member",))
    blocks = [render(guide, ("all", "interactive", *role)) for guide in guidance_files() for role in roles]
    if max(blocks, key=len, default=""):
        lines.append(max(blocks, key=len))
    briefs = [
        _format_rules_brief(rules_in_force(context=context, limit=RULES_BRIEF_LIMIT, config=config, record=False), config, None, True)[0]
        for context in (contexts or [[]])
    ]
    if max(briefs, key=len, default=""):
        lines.append(max(briefs, key=len))
    notes = recall(limit=5, config=config).get("notes") or []
    if notes:
        lines.append("Recent agent-workbench brain notes (brain_recall for more):")
    for note in notes:
        content = " ".join(str(note.get("content", "")).split())
        if len(content) > 140:
            content = content[:140].rstrip() + "..."
        lines.append(f"- [{note.get('kind') or 'note'}#{note.get('id', '?')}] ({note.get('project') or '-'}) {content}")
    reminders = reminder_brief(config, session_start=True)
    if reminders:
        lines.append(reminders)
    return "\n".join(lines)


def _check_doc_dead_paths(scan: _Scan) -> dict[str, Any]:
    from .scanners import scan_stale_doc_paths

    return _found([f"{finding.path}:{finding.line}" for finding in scan_stale_doc_paths(scan.config)])


_CHECKS: dict[str, Callable[[_Scan], dict[str, Any]]] = {
    "stale_30d": _check_stale,
    "changed_7d": _check_changed,
    "dangling_brain_ref": _check_dangling,
    "dead_path_ref": _check_dead_paths,
    "not_indexed": _check_not_indexed,
    "rule_near_dup": _check_rule_near_dup,
    "rule_corrupt": _check_rule_corrupt,
    "rule_never_surfaced": _check_rule_never_surfaced,
    "rule_corrected": _check_rule_corrected,
    "absolute_rule_without_why": _check_absolute_rule,
    "note_size": _check_note_size,
    "standing_instructions_size": _check_standing_instructions,
    "injected_block_size": _check_injected_blocks,
    "doc_dead_paths": _check_doc_dead_paths,
}
