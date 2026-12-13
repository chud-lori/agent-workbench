"""The bench: a read-only operator console over the workbench's stores, served on loopback."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import stat
import time
import webbrowser
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socket import AF_INET6
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

from . import graph, remote
from .brain import _fts_query
from .config import WorkbenchConfig
from .graph_server import VENDOR_SCRIPT, VENDOR_STYLE_HASHES, WEB_DIR
from .scanners import redact

DEFAULT_PORT = 8765
TOKEN_FILE = "bench-token"
COOKIE_MAX_AGE_S = 30 * 24 * 3600
# Three missed 30 s polls before the page calls its data stale.
STALE_AFTER_S = 90
PAGE_LIMIT = 50
MAX_LIMIT = 200
FACET_LIMIT = 40
SNIPPET_CHARS = 200
SNIPPET_LEAD = 60
MAX_BODY_BYTES = 16 * 1024
CSRF_HEADER = "X-Bench-CSRF"
TERM = re.compile(r"[A-Za-z0-9_/-]{2,}")
NOTE_ROUTE = re.compile(r"/api/notes/(\d{1,12})")

JS = "text/javascript; charset=utf-8"
STATIC = {
    "/app.js": ("app.js", JS),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    f"/{VENDOR_SCRIPT}": (VENDOR_SCRIPT, JS),
    **{
        f"/bench/{name}": (f"bench/{name}", JS)
        for name in (
            "main.js", "ui.js", "brain.js", "health.js", "graph.js",
            "overview.js", "cues.js", "crew.js", "asks.js", "watches.js",
        )
    },
}
SERVED_CSP = (
    "default-src 'none'; script-src 'self'; "
    f"style-src 'self' {' '.join(VENDOR_STYLE_HASHES)}; "
    "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)
SECURITY_HEADERS = {
    "Content-Security-Policy": SERVED_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class BadRequest(ValueError):
    pass


def check_bind(address: str) -> str:
    """The address to bind, or ValueError: this phase serves loopback only."""
    try:
        parsed = ipaddress.ip_address("127.0.0.1" if address == "localhost" else address)
    except ValueError:
        parsed = None
    if parsed is None or not parsed.is_loopback:
        raise ValueError(f"refusing to bind {address}: server mode only (see #64)")
    return str(parsed)


def load_token(state_dir: Path, rotate: bool = False) -> str:
    """The saved bench token, created on first use; only the owner can read the file."""
    path = Path(state_dir) / TOKEN_FILE
    if not rotate and path.exists():
        token = path.read_text(encoding="utf-8").strip()
        if token:
            if stat.S_IMODE(path.stat().st_mode) & 0o077:
                path.chmod(0o600)
            return token
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(token + "\n")
    # os.open applies the mode only when it creates the file.
    path.chmod(0o600)
    return token


class _IPv6Server(ThreadingHTTPServer):
    address_family = AF_INET6


def make_server(
    config: WorkbenchConfig,
    port: int = 0,
    bind: str = "127.0.0.1",
    allowed_hosts: tuple[str, ...] = (),
    rotate_token: bool = False,
    allow_writes: bool = False,
) -> ThreadingHTTPServer:
    from .bench_crew import ASKS_MODULE, _module

    gate = remote.gate_for(config, bind)
    address = str(gate.own_ip) if gate else check_bind(bind)
    server_class = _IPv6Server if ":" in address else ThreadingHTTPServer
    server = server_class((address, port), _Handler)
    server.token = load_token(config.workbench_home, rotate=rotate_token)
    # The cookie carries this instead of the token: cookies ignore the port, so any loopback server receives it.
    server.session = secrets.token_urlsafe(32)
    # Sent in the page, not a cookie: a page on another loopback port could read a cookie.
    server.csrf = secrets.token_urlsafe(32)
    server.allow_writes = allow_writes
    asks_module = _module(ASKS_MODULE)
    # Held in memory only; asks.answer refuses via=bench without it.
    server.ask_secret = asks_module.bench_secret() if asks_module is not None else None
    server.config = config
    server.remote = gate
    bound = server.server_address[1]
    host = f"[{address}]" if ":" in address else address
    extra = {name if re.fullmatch(r".+:\d+", name) else f"{name}:{bound}" for name in allowed_hosts}
    server.allowed_hosts = {f"{host}:{bound}", f"localhost:{bound}"} | extra
    server.allowed_origins = {f"http://{name}" for name in server.allowed_hosts}
    server.base_url = f"http://{host}:{bound}"
    # Cookies ignore the port, so two benches on one host would overwrite each other's.
    server.cookie_name = f"bench_{bound}"
    return server


def serve(
    config: WorkbenchConfig,
    port: int = DEFAULT_PORT,
    bind: str = "127.0.0.1",
    allowed_hosts: tuple[str, ...] = (),
    open_browser: bool = False,
    rotate_token: bool = False,
    page: str = "",
    allow_writes: bool = False,
) -> int:
    try:
        server = make_server(config, port, bind, allowed_hosts, rotate_token, allow_writes)
    except ValueError as exc:
        print(f"Error: {exc}")
        return 2
    except OSError as exc:
        print(f"Error: could not listen on {bind}:{port} ({exc.strerror}). Pass --port to pick another.")
        return 1
    url = f"{server.base_url}/?token={server.token}{page}"
    access = "with writes allowed" if allow_writes else "read-only (the stop switch still works)"
    print(f"Serving the bench {access} at {url}\nPress Ctrl-C to stop.", flush=True)
    if open_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def shell_page(csrf: str = "", writes: bool = False) -> bytes:
    """bench.html with the graph page's markup from index.html set into its Graph section, and the session's write settings."""
    graph_page = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    markup = graph_page.split("<body>", 1)[1].split("<!--scripts-->", 1)[0]
    session = (
        f'<meta name="bench-csrf" content="{csrf}">\n'
        f'<meta name="bench-writes" content="{"on" if writes else "off"}">'
    )
    page = (WEB_DIR / "bench.html").read_text(encoding="utf-8")
    return page.replace("<!--graph-->", markup).replace("<!--session-->", session).encode("utf-8")


def redact_strings(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list):
        return [redact_strings(item) for item in value]
    if isinstance(value, dict):
        return {redact(key) if isinstance(key, str) else key: redact_strings(item) for key, item in value.items()}
    return value


def _source_updated(config: WorkbenchConfig) -> int | None:
    stamps = [path.stat().st_mtime for path in (config.brain_path, Path(f"{config.brain_path}-wal")) if path.exists()]
    return int(max(stamps)) if stamps else None


def _envelope(
    config: WorkbenchConfig, items: list[Any], counts: dict[str, Any], next_cursor: str | None = None, **extra: Any
) -> dict[str, Any]:
    return {
        "generated_at": int(time.time()),
        "source_updated_at": _source_updated(config),
        "stale_after_s": STALE_AFTER_S,
        "counts": counts,
        "items": items,
        "next_cursor": next_cursor,
        **extra,
    }


def _one(query: dict[str, str], name: str, allowed: tuple[str, ...], default: str) -> str:
    value = query.get(name, default)
    if value not in allowed:
        raise BadRequest(f"{name} must be one of {', '.join(allowed)}")
    return value


def _int(query: dict[str, str], name: str, default: int | None, low: int, high: int) -> int | None:
    if name not in query:
        return default
    try:
        value = int(query[name])
    except ValueError:
        raise BadRequest(f"{name} must be an integer") from None
    if not low <= value <= high:
        raise BadRequest(f"{name} must be between {low} and {high}")
    return value


def _facets(
    rows: list[dict[str, Any]], filters: dict[str, Callable[[dict[str, Any]], bool]], values: dict[str, Callable]
) -> tuple[list[dict[str, Any]], dict[str, dict[str, int]]]:
    """Rows passing every filter, and per facet the counts under every *other* filter.

    So `?<facet>=<value>` with the same other filters returns exactly the counted rows.
    """
    counts: dict[str, dict[str, int]] = {}
    for facet, keys_of in values.items():
        tally: dict[str, int] = {}
        for row in rows:
            if all(test(row) for name, test in filters.items() if name != facet):
                for key in keys_of(row):
                    tally[key] = tally.get(key, 0) + 1
        counts[facet] = dict(sorted(tally.items(), key=lambda pair: (-pair[1], pair[0]))[:FACET_LIMIT])
    kept = [row for row in rows if all(test(row) for test in filters.values())]
    return kept, counts


def _note_status(resolved_at: int | None, superseded_by: int | None) -> str:
    if superseded_by:
        return "superseded"
    return "resolved" if resolved_at else "open"


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("select 1 from sqlite_master where name=?", (name,)).fetchone() is not None


def _brain_missing(config: WorkbenchConfig) -> dict[str, Any] | None:
    if config.brain_path.exists():
        return None
    return {"available": False, "reason": "no brain yet: notes appear once an agent stores one with brain_remember"}


def notes(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    missing = _brain_missing(config)
    if missing:
        return 200, missing
    terms = query.get("q", "").strip()
    sort = _one(query, "sort", ("relevance", "newest", "recalled"), "relevance" if terms else "newest")
    status = _one(query, "status", ("open", "resolved", "superseded", "all"), "open")
    recalled = _one(query, "recalled", ("yes", "no", "any"), "any")
    limit = _int(query, "limit", PAGE_LIMIT, 1, MAX_LIMIT)
    offset = _int(query, "cursor", 0, 0, 10**9)
    with closing(graph.connect_readonly(config.brain_path)) as conn:
        stats = _has_table(conn, "note_stats")
        sql = (
            "select notes.rowid, kind, project, tags, created_at, resolved_at, superseded_by"
            + (", recall_count, last_recalled_at from notes left join note_stats on note_id = notes.rowid" if stats
               else ", null, null from notes")
        )
        if terms:
            fetched = conn.execute(sql + " where notes match ? order by bm25(notes)", (_fts_query(terms),)).fetchall()
        else:
            fetched = conn.execute(sql).fetchall()
        rows = [
            {
                "id": row[0],
                "kind": row[1],
                # Facet values become count keys, so they are masked before counting and filtering.
                "project": redact(row[2] or ""),
                "tags": [redact(tag) for tag in row[3].split()] if row[3] else [],
                "created_at": row[4],
                "resolved_at": row[5],
                "superseded_by": row[6],
                "status": _note_status(row[5], row[6]),
                "recall_count": row[7] or 0,
                "last_recalled_at": row[8],
            }
            for row in fetched
        ]
        if sort == "newest" or (sort == "relevance" and not terms):
            rows.sort(key=lambda row: (-(row["created_at"] or 0), -row["id"]))
        elif sort == "recalled":
            rows.sort(key=lambda row: (-row["recall_count"], -(row["last_recalled_at"] or 0), -row["id"]))
        filters: dict[str, Callable[[dict[str, Any]], bool]] = {}
        if "kind" in query:
            filters["kind"] = lambda row: row["kind"] == query["kind"]
        if "project" in query:
            filters["project"] = lambda row: row["project"] == query["project"]
        if "tag" in query:
            filters["tag"] = lambda row: query["tag"] in row["tags"]
        if status != "all":
            filters["status"] = lambda row: row["status"] == status
        if recalled != "any":
            filters["recalled"] = lambda row: (row["recall_count"] > 0) == (recalled == "yes")
        kept, counts = _facets(
            rows,
            filters,
            {
                "kind": lambda row: [row["kind"]],
                "project": lambda row: [row["project"]],
                "tag": lambda row: row["tags"],
                "status": lambda row: [row["status"]],
                "recalled": lambda row: ["yes" if row["recall_count"] else "no"],
            },
        )
        page = kept[offset : offset + limit]
        bodies = dict(
            conn.execute(
                f"select rowid, content from notes where rowid in ({','.join('?' * len(page))})",
                [row["id"] for row in page],
            ).fetchall()
        ) if page else {}
    words = TERM.findall(terms)
    for row in page:
        body = redact(bodies.get(row["id"], ""))
        row["title"] = graph._title(body)
        if words:
            row["snippet"] = snippet(body, words)
    following = offset + limit
    return 200, _envelope(
        config, page, counts, str(following) if following < len(kept) else None, total=len(kept)
    )


def snippet(text: str, words: list[str]) -> list[list[Any]]:
    """A window of text around the first query hit, as [text, is_hit] segments.

    Built here from the already-redacted body: SQLite's snippet() cuts at token
    boundaries and could split a secret so the redactor no longer recognises it.
    """
    # A short prefix also finds the stemmed forms FTS matched ("retries" finds "retry").
    stems = sorted({word.lower()[: max(3, len(word) - 3)] for word in words}, key=len, reverse=True)
    hit = re.compile(r"\b(?:" + "|".join(re.escape(stem) for stem in stems) + r")\w*", re.I)
    flat = " ".join(text.split())
    first = hit.search(flat)
    start = max(0, first.start() - SNIPPET_LEAD) if first else 0
    if start:
        start = flat.find(" ", start) + 1 or start
    window = flat[start : start + SNIPPET_CHARS]
    segments: list[list[Any]] = [["…", False]] if start else []
    cursor = 0
    for match in hit.finditer(window):
        if match.start() > cursor:
            segments.append([window[cursor : match.start()], False])
        segments.append([match.group(0), True])
        cursor = match.end()
    segments.append([window[cursor:] + ("…" if start + SNIPPET_CHARS < len(flat) else ""), False])
    return segments


def note_detail(config: WorkbenchConfig, note_id: int) -> tuple[int, Any]:
    missing = _brain_missing(config)
    if missing:
        return 200, missing
    with closing(graph.connect_readonly(config.brain_path)) as conn:
        row = conn.execute(
            "select rowid, content, kind, project, tags, created_at, resolved_at, superseded_by from notes where rowid=?",
            (note_id,),
        ).fetchone()
        if row is None:
            return 404, {"error": "note not found"}
        stats = conn.execute(
            "select recall_count, last_recalled_at from note_stats where note_id=?", (note_id,)
        ).fetchone() if _has_table(conn, "note_stats") else None
        data = graph.build(conn, include_resolved=True, include_superseded=True, with_content=True)
    by_id = {node["id"]: node for node in data["nodes"]}

    def brief(other: int) -> dict[str, Any]:
        node = by_id[other]
        return {
            "id": other,
            "kind": node["kind"],
            "title": graph._title(redact(node["content"])),
            "created_at": node["created_at"],
            "status": _note_status(node["resolved"], node["superseded_by"]),
        }

    cites = [brief(edge["target"]) for edge in data["edges"] if edge["type"] == "cites" and edge["source"] == note_id]
    cited_by = [brief(edge["source"]) for edge in data["edges"] if edge["type"] == "cites" and edge["target"] == note_id]
    replaced_by: list[int] = []
    newer = row[7]
    while newer in by_id and newer not in replaced_by and newer != note_id:
        replaced_by.append(newer)
        newer = by_id[newer]["superseded_by"]
    replaces: list[int] = []
    frontier = [note_id]
    while frontier:
        older = [node["id"] for node in data["nodes"] if node["superseded_by"] in frontier]
        frontier = [other for other in older if other not in replaces and other != note_id]
        replaces.extend(frontier)
    content = redact(row[1])
    return 200, {
        "generated_at": int(time.time()),
        "source_updated_at": _source_updated(config),
        "stale_after_s": STALE_AFTER_S,
        "id": row[0],
        "kind": row[2],
        "project": row[3] or "",
        "tags": row[4].split() if row[4] else [],
        "title": graph._title(content),
        "content": content,
        "created_at": row[5],
        "resolved_at": row[6],
        "superseded_by": row[7],
        "status": _note_status(row[6], row[7]),
        "recall_count": stats[0] if stats else 0,
        "last_recalled_at": stats[1] if stats else None,
        "cites": cites,
        "cited_by": cited_by,
        "replaces": [brief(other) for other in sorted(replaces, key=lambda other: (by_id[other]["created_at"], other))],
        "replaced_by": [brief(other) for other in replaced_by],
        "missing_refs": [entry["to"] for entry in data["dangling"] if entry["from"] == note_id],
    }


def rules(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    missing = _brain_missing(config)
    if missing:
        return 200, missing
    status = _one(query, "status", ("active", "retired", "all"), "active")
    with closing(graph.connect_readonly(config.brain_path)) as conn:
        if not _has_table(conn, "rules"):
            return 200, {"available": False, "reason": "no rules yet: a rule is stored when a correction is saved with brain_rule_remember"}
        fetched = conn.execute(
            "select id, statement, scope, created_at, surfaced_count, last_surfaced_at, corrected_count, "
            "last_corrected_at, retired_at from rules order by corrected_count desc, surfaced_count desc, id"
        ).fetchall()
    rows = [
        {
            "id": row[0],
            "statement": row[1],
            "scope": [redact(key) for key in row[2].split()],
            "created_at": row[3],
            "surfaced_count": row[4],
            "last_surfaced_at": row[5],
            "corrected_count": row[6],
            "last_corrected_at": row[7],
            "status": "retired" if row[8] else "active",
        }
        for row in fetched
    ]
    filters: dict[str, Callable[[dict[str, Any]], bool]] = {}
    if status != "all":
        filters["status"] = lambda row: row["status"] == status
    if "scope" in query:
        filters["scope"] = lambda row: query["scope"] in row["scope"]
    kept, counts = _facets(rows, filters, {"status": lambda row: [row["status"]], "scope": lambda row: row["scope"]})
    return 200, _envelope(config, kept, counts, total=len(kept))


def graph_view(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    """A neighbourhood of one note unless `all=1`; with no focus, the most cited note."""
    missing = _brain_missing(config)
    if missing:
        return 200, missing
    focus = _int(query, "focus", None, 1, 10**12)
    hops = _int(query, "hops", 2, 1, 3)
    whole = _one(query, "all", ("0", "1"), "0") == "1"
    project = query.get("project")
    with closing(graph.connect_readonly(config.brain_path)) as conn:
        data = graph.build(conn, project=project, include_resolved=True, include_superseded=True, with_content=True)
    graph.redact_text(data)
    if not whole and data["nodes"]:
        if focus is None:
            ranked = data["stats"]["most_cited"] or data["nodes"]
            focus = ranked[0]["id"]
        data = graph.neighbourhood(data, focus, hops)
    for node in data["nodes"]:
        node.pop("content")
    return 200, {
        "generated_at": int(time.time()),
        "source_updated_at": _source_updated(config),
        "stale_after_s": STALE_AFTER_S,
        "whole": whole,
        **data,
    }


def _health_list(config: WorkbenchConfig, query: dict[str, str], which: str) -> tuple[int, Any]:
    from .knowledge import brain_health, stores
    if which == "stores":
        rows = stores(state_dir=config.workbench_home)
        facet = "group"
        extra: dict[str, Any] = {}
    else:
        report = brain_health(state_dir=config.workbench_home, record=False)
        if report.get("error"):
            return 200, {"available": False, "reason": report["error"]}
        rows = report["checks"]
        facet = "severity"
        extra = {"checked_at": report.get("generated_at"), "warning": report.get("warning")}
    filters: dict[str, Callable[[dict[str, Any]], bool]] = {}
    if facet in query:
        filters[facet] = lambda row: str(row.get(facet)) == query[facet]
    kept, counts = _facets(rows, filters, {facet: lambda row: [str(row.get(facet))]})
    return 200, _envelope(config, kept, counts, total=len(kept), **extra)


def crew(config: WorkbenchConfig, query: dict[str, str]) -> tuple[int, Any]:
    """Crew members as the server's last pass saw them, guard_stale included, and the dispatcher heartbeat."""
    from .crewhost import crew_view

    view = crew_view(config)
    return 200, _envelope(config, view["members"], {}, dispatcher=view["dispatcher"], errors=view["errors"])


ROUTES: dict[str, Callable[[WorkbenchConfig, dict[str, str]], tuple[int, Any]]] = {
    "/api/notes": notes,
    "/api/rules": rules,
    "/api/graph": graph_view,
    "/api/health/stores": lambda config, query: _health_list(config, query, "stores"),
    "/api/health/checks": lambda config, query: _health_list(config, query, "checks"),
    "/api/crew/hosts": crew,
}


def _etag(data: bytes) -> str:
    return '"' + hashlib.sha256(data).hexdigest()[:32] + '"'


class _Handler(BaseHTTPRequestHandler):
    server_version = "agent-workbench-bench"
    timeout = 30  # seconds before an idle or slow client's connection, and its thread, is dropped
    sys_version = ""

    def do_GET(self) -> None:
        if self._admitted(send_body=True):
            self._respond(send_body=True)

    def do_HEAD(self) -> None:
        if self._admitted(send_body=False):
            self._respond(send_body=False)

    def _admitted(self, send_body: bool = True) -> bool:
        """On a tailnet bind the gate checks the peer, audits the request and serves POST /mcp itself."""
        return self.server.remote is None or self.server.remote.handle(self, send_body)

    def _refuse_method(self) -> None:
        if self._admitted():
            self._send(405, b"method not allowed\n", "text/plain; charset=utf-8", extra={"Allow": "GET, HEAD, POST"})

    def do_POST(self) -> None:
        from .bench_actions import ACTIONS, refuse, run

        # On a tailnet bind the gate serves POST /mcp and refuses every other POST.
        if not self._admitted():
            return
        plain = "text/plain; charset=utf-8"
        if self.headers.get("Host") not in self.server.allowed_hosts:
            return self._send(403, b"forbidden host\n", plain)
        path = urlsplit(self.path).path
        if path not in ACTIONS:
            return self._send(405, b"method not allowed\n", plain, extra={"Allow": "GET, HEAD"})
        if not hmac.compare_digest(self._cookie().encode(), self.server.session.encode()):
            return self._send_json(403, {"error": "missing or wrong session: open the link that run_cli.py bench printed"}, True)
        if self.headers.get("Origin") not in self.server.allowed_origins:
            return self._send_json(403, {"error": "wrong or missing Origin"}, True)
        if not hmac.compare_digest((self.headers.get(CSRF_HEADER) or "").encode(), self.server.csrf.encode()):
            return self._send_json(403, {"error": "missing or wrong CSRF token: reload the page"}, True)
        if (self.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            return self._send_json(415, {"error": "send a JSON body"}, True)
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            return self._send_json(411, {"error": "Content-Length is required"}, True)
        if not 0 <= length <= MAX_BODY_BYTES:
            return self._send_json(413, {"error": f"the body is over {MAX_BODY_BYTES} bytes"}, True)
        remote = self.client_address[0]
        try:
            raw = self.rfile.read(length)
        except TimeoutError:
            audited = refuse(self.server.config, path, remote, "timed out reading the body")
            return self._send_json(408, {"error": "timed out reading the body", "audited": audited}, True)
        try:
            body = json.loads(raw or b"{}")
        except (ValueError, RecursionError):
            return self._send_json(400, {"error": "the body is not valid JSON"}, True)
        self._send_json(*run(self.server.config, path, body, remote, self.server.allow_writes, self.server.ask_secret), True)

    do_PUT = do_PATCH = do_DELETE = do_OPTIONS = do_TRACE = do_CONNECT = _refuse_method

    def log_message(self, format: str, *args: Any) -> None:
        # A first request line carries the token; keep it out of the terminal scrollback.
        pass

    def _respond(self, send_body: bool) -> None:
        if self.headers.get("Host") not in self.server.allowed_hosts:
            return self._send(403, b"forbidden host\n", "text/plain; charset=utf-8", send_body)
        url = urlsplit(self.path)
        pairs = parse_qsl(url.query, keep_blank_values=True)
        query = dict(pairs)
        # Browsers read \ as /, so a path with one could turn the Location below into a link to another site.
        if "\\" in url.path:
            return self._send(400, b"bad path\n", "text/plain; charset=utf-8", send_body)
        if "token" in query:
            if not hmac.compare_digest(query["token"].encode(), self.server.token.encode()):
                return self._send(403, b"wrong token\n", "text/plain; charset=utf-8", send_body)
            rest = urlencode([(name, value) for name, value in pairs if name != "token"])
            # A leading run of / or \ would make the Location a link to another site.
            location = "/" + url.path.lstrip("/\\") + (f"?{rest}" if rest else "")
            cookie = (
                f"{self.server.cookie_name}={self.server.session}; Path=/; Max-Age={COOKIE_MAX_AGE_S}; "
                "HttpOnly; SameSite=Strict"
            )
            return self._send(302, b"", "text/plain; charset=utf-8", send_body, {"Location": location, "Set-Cookie": cookie})
        if not hmac.compare_digest(self._cookie().encode(), self.server.session.encode()):
            message = b"missing or wrong token: open the link that run_cli.py bench printed\n"
            return self._send(403, message, "text/plain; charset=utf-8", send_body)
        try:
            self._route(url.path, query, send_body)
        except BadRequest as exc:
            self._send_json(400, {"error": str(exc)}, send_body)
        except sqlite3.Error as exc:
            self._send_json(500, {"error": f"could not read the brain: {exc}"}, send_body)

    def _route(self, path: str, query: dict[str, str], send_body: bool) -> None:
        if path == "/":
            body = shell_page(self.server.csrf, self.server.allow_writes)
            return self._send(200, body, "text/html; charset=utf-8", send_body, {"ETag": _etag(body)})
        if path in STATIC:
            name, content_type = STATIC[path]
            body = (WEB_DIR / name).read_bytes()
            return self._send(200, body, content_type, send_body, {"ETag": _etag(body)})
        if path in ROUTES:
            return self._send_json(*ROUTES[path](self.server.config, query), send_body)
        from .bench_crew import ROUTES as CREW_ROUTES

        if path in CREW_ROUTES:
            return self._send_json(*CREW_ROUTES[path](self.server.config, query), send_body)
        match = NOTE_ROUTE.fullmatch(path)
        if match:
            return self._send_json(*note_detail(self.server.config, int(match.group(1))), send_body)
        self._send(404, b"not found\n", "text/plain; charset=utf-8", send_body)

    def _cookie(self) -> str:
        for part in (self.headers.get("Cookie") or "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == self.server.cookie_name:
                return value
        return ""

    def _send_json(self, status: int, payload: Any, send_body: bool) -> None:
        payload = redact_strings(payload)
        # generated_at changes on every request; leaving it out lets an unchanged answer revalidate as 304.
        stable = {key: value for key, value in payload.items() if key != "generated_at"}
        etag = _etag(json.dumps(stable, sort_keys=True, ensure_ascii=False).encode("utf-8"))
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send(status, body, "application/json", send_body, {"ETag": etag})

    def _send(
        self, status: int, body: bytes, content_type: str, send_body: bool = True, extra: dict[str, str] | None = None
    ) -> None:
        extra = extra or {}
        if status == 200 and "ETag" in extra:
            presented = {tag.strip().removeprefix("W/") for tag in (self.headers.get("If-None-Match") or "").split(",")}
            if extra["ETag"] in presented:
                status, body = 304, b""
        self.send_response(status)
        for name, value in {**SECURITY_HEADERS, **extra}.items():
            self.send_header(name, value)
        if status != 304:
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if send_body and body:
            self.wfile.write(body)
