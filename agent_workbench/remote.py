"""Remote access over a tailnet, server mode only: the bench and an allowlisted, audited `/mcp` endpoint.

The bench binds exactly the address `tailscale ip -4` reports. Each peer must sit in the tailnet
range, must not be this node, and must resolve through `tailscale whois`; identity headers sent by
a client are never trusted. Tools come from `.state/remote-allow.txt`; with no grant a peer gets
read-only tools. Text sent to a member is held in `remote_inbox` until a human on the host acts.
"""

from __future__ import annotations

import fnmatch
import hashlib
import ipaddress
import json
import os
import sqlite3
import subprocess
import threading
import time
from collections import deque
from contextlib import closing
from typing import Any
from urllib.parse import urlsplit

from . import cues, mcp_server
from .config import WorkbenchConfig
from .ledger import limit_until, session_states
from .redaction import redact

TAILSCALE = "tailscale"
TAILSCALE_TIMEOUT_S = 5
WHOIS_TTL_S = 60
# Tailscale hands out IPv4 addresses from the CGNAT range and IPv6 ones from this ULA prefix.
TAILNET_NETS = (ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("fd7a:115c:a1e0::/48"))
MAX_BODY = 16 * 1024
RATE_LIMIT = 120
RATE_WINDOW_S = 60
AUDIT_KEEP_S = 30 * 86400
ALLOW_FILE = "remote-allow.txt"
DEFAULT_TOOLS = ("crew_status", "crew_result")
RESULT_LIMIT = 20

SCHEMA = """
create table if not exists remote_audit(
  id integer primary key, at integer not null, peer_ip text, node text, login text, tags text,
  method text, path text, tool text, args_sha256 text, decision text not null, reason text);
create index if not exists remote_audit_at on remote_audit(at);
create table if not exists remote_inbox(
  id integer primary key, received_at integer not null, principal text not null, node text, peer_ip text,
  target text not null, text text not null, state text not null default 'held', decided_at integer);
create index if not exists remote_inbox_state on remote_inbox(state);
"""

REMOTE_TOOLS: dict[str, dict[str, Any]] = {
    "crew_status": mcp_server.TOOLS["crew_status"],
    "crew_result": {
        "description": (
            "Read-only. Recent cue runs whose target you may read: status, exit code, cost, proof verdict "
            "and the redacted tail of the output."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "cue_id": {"type": "integer", "description": "Only runs of this cue"},
                "limit": {"type": "integer", "description": f"At most this many runs (default and cap {RESULT_LIMIT})"},
            },
            "additionalProperties": False,
        },
    },
    "remote_send": {
        "description": (
            "Leave a message for a crew member. It is held until a human on the host releases it, and it "
            "carries no approval authority."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "The member the message is for"},
                "text": {"type": "string"},
            },
            "required": ["target", "text"],
            "additionalProperties": False,
        },
    },
}


class Refused(Exception):
    """A request the gate turns away: (HTTP status, reason); a quiet one is counted rather than audited."""

    def __init__(self, status: int, reason: str, quiet: bool = False) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.quiet = quiet


def tailnet_ip() -> ipaddress.IPv4Address:
    """This node's tailnet IPv4 address, from `tailscale ip -4`."""
    try:
        result = subprocess.run(
            [TAILSCALE, "ip", "-4"], capture_output=True, text=True, timeout=TAILSCALE_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"cannot run tailscale ip -4: {exc}") from None
    lines = result.stdout.split()
    if result.returncode != 0 or not lines:
        raise ValueError(f"tailscale ip -4 failed: {(result.stderr or result.stdout).strip()[:200]}")
    try:
        return ipaddress.IPv4Address(lines[0])
    except ValueError:
        raise ValueError(f"tailscale ip -4 printed {lines[0][:60]!r}, not an IPv4 address") from None


def gate_for(config: WorkbenchConfig, bind: str) -> Gate | None:
    """None for a loopback bind, a Gate for this node's tailnet address, ValueError for anything else."""
    if bind == "localhost":
        return None
    try:
        address = ipaddress.ip_address(bind)
    except ValueError:
        address = None
    if address is not None and address.is_loopback:
        return None
    if cues.settings(config)["mode"] != "server":
        raise ValueError(f"refusing to bind {bind}: server mode only; local mode serves loopback")
    if address is None:
        raise ValueError(f"refusing to bind {bind!r}: pass this node's tailnet IP address, not a name")
    if address.is_unspecified:
        raise ValueError(f"refusing to bind {bind}: never every interface; bind this node's tailnet address")
    own = tailnet_ip()
    if address != own:
        raise ValueError(f"refusing to bind {bind}: not this node's tailnet address ({own})")
    return Gate(config, own)


def whois(ip: str) -> dict[str, Any]:
    """The tailnet identity behind a peer address: node, login (user devices only) and tags."""
    try:
        result = subprocess.run(
            [TAILSCALE, "whois", "--json", ip], capture_output=True, text=True, timeout=TAILSCALE_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Refused(403, f"whois failed: {exc}") from None
    if result.returncode != 0:
        raise Refused(403, "whois: not a tailnet peer")
    try:
        data = json.loads(result.stdout)
    except ValueError:
        raise Refused(403, "whois: unreadable answer") from None
    if not isinstance(data, dict):
        raise Refused(403, "whois: unreadable answer")
    node = data.get("Node") or {}
    tags = [tag for tag in node.get("Tags") or [] if isinstance(tag, str)]
    login = (data.get("UserProfile") or {}).get("LoginName")
    # A tagged node's profile is a placeholder, not a person.
    if tags or not isinstance(login, str):
        login = None
    if not tags and not login:
        raise Refused(403, "whois: no user or tags")
    return {"node": str(node.get("Name") or ""), "login": login, "tags": tags}


def principals(identity: dict[str, Any]) -> list[str]:
    return list(identity["tags"]) or [identity["login"]]


def allowlist(config: WorkbenchConfig) -> list[tuple[str, set[str], str]]:
    """Grants from remote-allow.txt, `principal tool[,tool] [target-glob]` per line; ValueError refuses the file."""
    path = config.workbench_home / ALLOW_FILE
    try:
        info = path.stat()
    except FileNotFoundError:
        return []
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError(f"refusing {ALLOW_FILE}: it must be owned by you and mode 0600")
    grants = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        fields = line.split("#", 1)[0].split()
        if not fields:
            continue
        if len(fields) not in (2, 3):
            raise ValueError(f"{ALLOW_FILE}:{number}: expected `principal tool[,tool] [target-glob]`")
        tools = set(fields[1].split(","))
        unknown = sorted(tools - set(REMOTE_TOOLS))
        if unknown:
            raise ValueError(f"{ALLOW_FILE}:{number}: not a remote tool: {', '.join(unknown)[:120]}")
        grants.append((fields[0], tools, fields[2] if len(fields) == 3 else "*"))
    return grants


def granted(config: WorkbenchConfig, identity: dict[str, Any]) -> dict[str, list[str]]:
    """Tool name to the target globs this identity may use it on; a grant's globs replace a default's `*`."""
    named: dict[str, list[str]] = {}
    names = principals(identity)
    for principal, names_granted, glob in allowlist(config):
        if principal in names:
            for name in names_granted:
                named.setdefault(name, []).append(glob)
    return {**{name: ["*"] for name in DEFAULT_TOOLS}, **named}


def _open(config: WorkbenchConfig) -> sqlite3.Connection:
    config.workbench_home.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(cues.crew_path(config), timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma busy_timeout=5000")
    conn.executescript(SCHEMA)
    return conn


def audit(config: WorkbenchConfig, row: dict[str, Any]) -> None:
    now = int(time.time())
    with closing(_open(config)) as conn, conn:
        conn.execute(
            "insert into remote_audit(at, peer_ip, node, login, tags, method, path, tool, args_sha256, decision, reason) "
            "values(?,?,?,?,?,?,?,?,?,?,?)",
            (
                now, row.get("peer_ip"), row.get("node"), row.get("login"), " ".join(row.get("tags") or []) or None,
                row.get("method"), redact(row.get("path") or "")[:200], redact(row["tool"])[:64] if row.get("tool") else None,
                row.get("args_sha256"), row["decision"], redact(row["reason"])[:300] if row.get("reason") else None,
            ),
        )
        conn.execute("delete from remote_audit where at < ?", (now - AUDIT_KEEP_S,))


def args_digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


class Gate:
    """Admits tailnet peers to a bench bound on this node's tailnet address, and serves `/mcp`."""

    def __init__(self, config: WorkbenchConfig, own_ip: ipaddress.IPv4Address) -> None:
        self.config = config
        self.own_ip = own_ip
        self._lock = threading.Lock()
        self._whois: dict[str, tuple[float, dict[str, Any] | Refused]] = {}
        self._hits: dict[str, deque[float]] = {}
        # Principals over the limit, with how many of their 429s went unaudited.
        self._suppressed: dict[str, int] = {}

    def handle(self, handler: Any, send_body: bool = True) -> bool:
        """True when the bench should go on to serve this GET or HEAD; otherwise the gate answered it."""
        row: dict[str, Any] = {
            "peer_ip": handler.client_address[0], "method": handler.command, "path": urlsplit(handler.path).path,
        }
        try:
            suppressed = self._identify(handler, row)
            if suppressed and not self._record(
                handler, {**row, "method": None, "path": None}, "refused", f"rate_limited: {suppressed} suppressed", send_body
            ):
                return False
            if handler.command == "POST" and row["path"] == "/mcp":
                return self._mcp(handler, row)
            if handler.command not in ("GET", "HEAD"):
                raise Refused(405, "method not allowed")
            if row["path"] == "/mcp":
                raise Refused(405, "/mcp takes POST only")
        except Refused as exc:
            return self._refuse(handler, row, exc, send_body)
        except Exception as exc:
            return self._refuse(handler, row, Refused(400, f"bad request: {type(exc).__name__}"), send_body)
        return self._record(handler, row, "admitted", None, send_body)

    def _identify(self, handler: Any, row: dict[str, Any]) -> int:
        """Fill in the peer's tailnet identity, or raise Refused; returns 429s suppressed since the last audited one."""
        peer = ipaddress.ip_address(handler.client_address[0])
        if not any(peer in net for net in TAILNET_NETS):
            raise Refused(403, "peer is not on the tailnet")
        if peer == self.own_ip:
            raise Refused(403, "request from this node itself")
        if any(name.lower().startswith("tailscale-user-") for name in handler.headers.keys()):
            raise Refused(403, "client sent a tailscale identity header")
        row.update(self._whois_cached(str(peer)))
        suppressed = self._rate(" ".join(principals(row)))
        # A page on the peer's own localhost must not pass as this bench.
        hosts = {host for host in handler.server.allowed_hosts if not host.startswith("localhost:")}
        if handler.headers.get("Host") not in hosts:
            raise Refused(403, "forbidden host")
        origin = handler.headers.get("Origin")
        if origin is not None and origin not in {f"http://{host}" for host in hosts}:
            raise Refused(403, "forbidden origin")
        return suppressed

    def _whois_cached(self, ip: str) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            cached = self._whois.get(ip)
        if cached is None or now - cached[0] > WHOIS_TTL_S:
            try:
                answer: dict[str, Any] | Refused = whois(ip)
            except Refused as exc:
                answer = exc
            cached = (now, answer)
            with self._lock:
                self._whois[ip] = cached
        if isinstance(cached[1], Refused):
            raise cached[1]
        return cached[1]

    def _rate(self, key: str) -> int:
        """Count a hit, or raise 429; only the first 429 of a run is audited, the rest are counted."""
        now = time.monotonic()
        with self._lock:
            hits = self._hits.setdefault(key, deque())
            while hits and now - hits[0] > RATE_WINDOW_S:
                hits.popleft()
            if len(hits) >= RATE_LIMIT:
                quiet = key in self._suppressed
                self._suppressed[key] = self._suppressed.get(key, -1) + 1
                raise Refused(429, "rate limited", quiet=quiet)
            hits.append(now)
            return self._suppressed.pop(key, 0)

    def _refuse(self, handler: Any, row: dict[str, Any], exc: Refused, send_body: bool = True) -> bool:
        if not exc.quiet and not self._record(handler, row, "refused", exc.reason, send_body):
            return False
        extra = {"Allow": "POST" if row["path"] == "/mcp" else "GET, HEAD"} if exc.status == 405 else {}
        if exc.status == 429:
            extra["Retry-After"] = str(RATE_WINDOW_S)
        handler._send(exc.status, f"{exc.reason}\n".encode(), "text/plain; charset=utf-8", send_body, extra)
        return False

    def _record(self, handler: Any, row: dict[str, Any], decision: str, reason: str | None, send_body: bool = True) -> bool:
        """Write the request's one audit row; False, after answering 503, when it cannot be written."""
        try:
            audit(self.config, {**row, "decision": decision, "reason": reason})
        except sqlite3.Error as exc:
            handler._send(503, f"audit log unavailable: {exc}\n".encode(), "text/plain; charset=utf-8", send_body)
            return False
        return True

    def _mcp(self, handler: Any, row: dict[str, Any]) -> bool:
        if (handler.headers.get("Content-Type") or "").split(";")[0].strip().lower() != "application/json":
            raise Refused(415, "Content-Type must be application/json")
        length = handler.headers.get("Content-Length")
        if length is None or not (length.isascii() and length.isdigit()):
            raise Refused(411, "Content-Length required")
        if int(length) > MAX_BODY:
            raise Refused(413, f"body over {MAX_BODY} bytes")
        try:
            body = handler.rfile.read(int(length))
        except TimeoutError:
            raise Refused(408, "body timed out") from None
        try:
            request = json.loads(body)
        except (ValueError, RecursionError):
            raise Refused(400, "body is not JSON") from None
        if not isinstance(request, dict):
            raise Refused(400, "one JSON-RPC request per POST")
        params = request.get("params") if isinstance(request.get("params"), dict) else {}
        row["args_sha256"] = args_digest(params.get("arguments") if "arguments" in params else params)
        try:
            tools = granted(self.config, row)
        except ValueError as exc:
            raise Refused(403, str(exc)) from None
        if request.get("method") == "tools/call":
            row["tool"] = str(params.get("name"))
            arguments = params.get("arguments") or {}
            if row["tool"] not in tools:
                raise Refused(403, f"tool not allowed: {row['tool']}")
            target = arguments.get("target") if isinstance(arguments, dict) else None
            if target is not None and not any(fnmatch.fnmatchcase(str(target), glob) for glob in tools[row["tool"]]):
                raise Refused(403, f"target not allowed: {str(target)[:80]}")
        if not self._record(handler, row, "allowed", None):
            return False
        if request.get("method") == "tools/list":
            response: dict[str, Any] | None = {
                "jsonrpc": "2.0", "id": request.get("id"),
                "result": {"tools": [{"name": name, **REMOTE_TOOLS[name]} for name in tools]},
            }
        else:
            try:
                response = mcp_server._handle_request(request, self._handlers(row, tools))
            except Exception as exc:
                response = mcp_server._error(request.get("id"), -32603, str(exc))
        if response is None:
            handler._send(202, b"", "application/json")
        else:
            handler._send_json(200, response, True)
        return False

    def _handlers(self, identity: dict[str, Any], tools: dict[str, list[str]]) -> dict[str, mcp_server.ToolHandler]:
        config = self.config
        every: dict[str, mcp_server.ToolHandler] = {
            "crew_status": lambda args: {
                "sessions": session_states(config, include_ended=bool(args.get("include_ended"))),
                "limit_until": limit_until(config),
            },
            "crew_result": lambda args: crew_result(config, tools["crew_result"], args.get("cue_id"), args.get("limit")),
            "remote_send": lambda args: send(config, identity, args.get("target"), args.get("text")),
        }
        return {name: every[name] for name in tools}


def crew_result(config: WorkbenchConfig, globs: list[str], cue_id: Any = None, limit: Any = None) -> dict[str, Any]:
    if cue_id is not None and (not isinstance(cue_id, int) or isinstance(cue_id, bool)):
        raise ValueError("cue_id must be an integer")
    limit = limit if isinstance(limit, int) and not isinstance(limit, bool) and 0 < limit <= RESULT_LIMIT else RESULT_LIMIT
    conn = cues._read(config)
    if conn is None:
        return {"available": False, "reason": "no crew.sqlite yet; the dispatcher has never run", "items": []}
    where = "where q.cue_id=? " if cue_id is not None else ""
    with closing(conn):
        rows = [
            dict(row)
            for row in conn.execute(
                "select r.id, r.queue_id, q.cue_id, q.target, r.status, r.started_at, r.ended_at, r.exit_code, "
                f"r.cost_usd, r.proof, r.output_tail from runs r left join queue q on q.id=r.queue_id {where}"
                "order by r.id desc",
                (cue_id,) if cue_id is not None else (),
            ).fetchall()
        ]
    kept = [row for row in rows if any(fnmatch.fnmatchcase(row["target"] or "", glob) for glob in globs)][:limit]
    for row in kept:
        row["output_tail"] = redact(row["output_tail"]) if row["output_tail"] else row["output_tail"]
    return {"available": True, "items": kept}


def send(config: WorkbenchConfig, identity: dict[str, Any], target: Any, text: Any) -> dict[str, Any]:
    if not isinstance(target, str) or not target.strip() or len(target) > 200:
        raise ValueError("target must be a member name")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a non-empty string")
    with closing(_open(config)) as conn, conn:
        cursor = conn.execute(
            "insert into remote_inbox(received_at, principal, node, peer_ip, target, text) values(?,?,?,?,?,?)",
            (int(time.time()), " ".join(principals(identity)), identity.get("node"), identity.get("peer_ip"), target, text),
        )
    return {"id": cursor.lastrowid, "state": "held", "note": "held until a human on the host releases it"}


def inbox(config: WorkbenchConfig, include_decided: bool = False) -> dict[str, Any]:
    conn = cues._read(config)
    if conn is None:
        return {"items": []}
    with closing(conn):
        if not conn.execute("select 1 from sqlite_master where name='remote_inbox'").fetchall():
            return {"items": []}
        rows = conn.execute(
            "select * from remote_inbox " + ("" if include_decided else "where state='held' ") + "order by id"
        ).fetchall()
    return {"items": [{**dict(row), "text": redact(row["text"])} for row in rows]}


def decide(config: WorkbenchConfig, message_id: int, state: str) -> dict[str, Any]:
    """Release or drop a held message; run from the host's shell, never reachable over `/mcp`."""
    if state not in ("released", "dropped"):
        raise ValueError(f"unknown decision {state!r}")
    with closing(_open(config)) as conn, conn:
        cursor = conn.execute(
            "update remote_inbox set state=?, decided_at=? where id=? and state='held'", (state, int(time.time()), message_id)
        )
    if not cursor.rowcount:
        raise ValueError(f"no held message {message_id}")
    return {"id": message_id, "state": state}


def audit_rows(config: WorkbenchConfig, limit: int = 50) -> dict[str, Any]:
    conn = cues._read(config)
    if conn is None:
        return {"items": []}
    with closing(conn):
        if not conn.execute("select 1 from sqlite_master where name='remote_audit'").fetchall():
            return {"items": []}
        rows = conn.execute("select * from remote_audit order by id desc limit ?", (limit,)).fetchall()
    return {"items": [dict(row) for row in rows]}
