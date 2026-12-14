"""Watch cues: follow one source item for one owner, and wake the owner only when the item really changed.

Polling happens inside the dispatcher pass (`cues._pass`), never in a process of its own. A wake is a
cue of kind `watch`, one per owner, that the pass fires like any other cue. Network sources run the
user's own CLI as an argv; the workbench holds no credentials.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
import stat
import subprocess
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from . import cues
from .config import WorkbenchConfig, default_config
from .redaction import redact

ADAPTERS = ("file", "git", "gh", "command", "push")
LOCAL_ADAPTERS = ("file", "git", "push")
MIN_INTERVAL_S = 60
DEFAULT_INTERVAL_S = 300
DEBOUNCE_S = 120
MAX_WAIT_S = 600
NOISY_PER_HOUR = 6
NOISY_WAKE_S = 3600
MAX_FAILURES = 5
BACKOFF_CAP_S = 6 * 3600
EXPIRE_AFTER_CLOSE_S = 7 * 86400
EXIT_BACKOFF = 75
POLL_TIMEOUT_S = 30
POLL_BUDGET_S = 10
MAX_POLLS = 20
TITLE_CHARS = 120
PROMPT_WATCHES = 10
WRITE_SLACK_S = 60
CHANGES_KEEP_S = 30 * 86400
WRITES_KEEP_S = 7 * 86400
# The chain depth cap; a cap the dispatcher defines (cues.MAX_CHAIN_DEPTH) wins.
MAX_CHAIN_DEPTH = 3
DEPTH_ENV = "AGENT_WORKBENCH_CUE_DEPTH"
# Fields a source bumps without a real change, left out of the content hash.
VOLATILE = ("updated_at", "pushed_at", "etag", "node_id")
CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")

SCHEMA = """
create table if not exists watches(
  id integer primary key, source text not null, item_key text not null, owner_member text not null,
  adapter text not null, params_json text not null, cursor text, etag text, content_hash text,
  interval_s integer not null, next_poll_at integer, last_polled_at integer, last_change_at integer,
  last_pass_at integer, last_wake_at integer, failures integer not null default 0, backoff_until integer,
  last_error text, status text not null default 'active', ignore_actors text not null default '[]',
  shadow integer not null default 0, cue_id integer not null, created_by text, created_at integer not null,
  expires_at integer, unique(source, item_key, owner_member));
create table if not exists changes(
  id integer primary key, watch_id integer not null, dedupe_key text not null unique, observed_at integer not null,
  since_at integer, item text, version text, old_hash text, new_hash text, actor text, summary text, url text,
  run_key text, chain_id text, depth integer, state text not null, cue_id integer, fire_at integer,
  queue_id integer, acked_at integer, outcome text);
create index if not exists changes_state on changes(state, watch_id);
create table if not exists run_writes(
  id integer primary key, run_key text not null, kind text not null, value text not null, chain_id text,
  depth integer, at integer not null);
create index if not exists run_writes_value on run_writes(kind, value, at);
create table if not exists ref_snapshots(
  run_key text not null, repo_ref text not null, sha text, at integer not null, primary key(run_key, repo_ref));
"""


class PollError(Exception):
    """A source that could not be read this time; retry_after is the source's own wait, if it gave one."""

    def __init__(self, message: str, retry_after: int | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def _open(config: WorkbenchConfig) -> sqlite3.Connection:
    conn = cues._open(config)
    conn.executescript(SCHEMA)
    return conn


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _dispatcher_raw(config: WorkbenchConfig) -> dict:
    raw, _error = cues._declared(cues.crew_dir(config) / "dispatcher.json")
    return raw if isinstance(raw, dict) else {}


def _check_allowed(config: WorkbenchConfig, adapter: str) -> None:
    if adapter not in ADAPTERS:
        raise cues.CueError(f"unknown adapter {adapter!r}; use one of {', '.join(ADAPTERS)}")
    if adapter in LOCAL_ADAPTERS or cues.settings(config)["mode"] == "server":
        return
    if adapter == "gh" and _dispatcher_raw(config).get("watch_gh") is True:
        return
    raise cues.CueError(cues.SERVER_ONLY.format(f"{adapter} watches"))


def depth_cap() -> int:
    return getattr(cues, "MAX_CHAIN_DEPTH", MAX_CHAIN_DEPTH)


# Adding ---------------------------------------------------------------------------


def _identity(adapter: str, params: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
    """(source, item_key, params as stored) for a watch, refusing what an adapter cannot follow."""
    if adapter == "file":
        path = os.path.realpath(Path(str(params.get("path") or "")).expanduser())
        if not params.get("path") or (os.path.exists(path) and not stat.S_ISREG(os.stat(path).st_mode)):
            raise cues.CueError("a file watch needs path, a regular file")
        return "file", path, {"path": path}
    if adapter == "git":
        ref = str(params.get("ref") or "HEAD")
        if ref.startswith("-") or any(char.isspace() for char in ref):
            raise cues.CueError(f"bad ref {ref!r}")
        if params.get("repo"):
            repo = os.path.realpath(Path(str(params["repo"])).expanduser())
            if not Path(repo).is_dir():
                raise cues.CueError(f"repo {repo!r} is not a folder")
            return "git", f"{repo}#{ref}", {"repo": repo, "ref": ref}
        url = str(params.get("url") or "")
        if not url or url.startswith("-"):
            raise cues.CueError("a git watch needs repo (a local folder) or url")
        parts = urlsplit(url)
        if parts.password or (parts.scheme in ("http", "https") and parts.username):
            raise cues.CueError("a git url must not carry credentials; let git's credential helper supply them")
        return "git", f"{url}#{ref}", {"url": url, "ref": ref}
    if adapter == "gh":
        endpoint = str(params.get("endpoint") or "")
        if not endpoint or endpoint.startswith("-") or any(char.isspace() for char in endpoint):
            raise cues.CueError("a gh watch needs endpoint, a gh api path such as repos/OWNER/REPO/pulls/1")
        return "gh", endpoint, {"endpoint": endpoint}
    if adapter == "command":
        argv, name = params.get("argv"), params.get("name")
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            raise cues.CueError("a command watch needs argv, a non-empty list of strings")
        if not isinstance(name, str) or not name:
            raise cues.CueError("a command watch needs name, the item it follows")
        return f"command:{argv[0]}", name, {"argv": argv, "name": name}
    source, key = params.get("source"), params.get("item_key")
    if not isinstance(source, str) or not source or not isinstance(key, str) or not key:
        raise cues.CueError("a push watch needs source and item_key")
    return source, key, {}


def add_watch(
    config: WorkbenchConfig,
    adapter: str,
    params: dict[str, Any],
    target: str,
    profile: str,
    *,
    owner: str | None = None,
    interval_s: int = DEFAULT_INTERVAL_S,
    ignore_actors: list[str] | tuple[str, ...] = (),
    shadow: bool = False,
    created_by: str = "cli",
) -> dict[str, Any]:
    """A human's watch. The owner is woken through one watch cue that every watch of that owner shares."""
    _check_allowed(config, adapter)
    source, item_key, stored = _identity(adapter, params)
    if not isinstance(interval_s, int) or isinstance(interval_s, bool) or interval_s < MIN_INTERVAL_S:
        raise cues.CueError(f"interval_s is a whole number of seconds, at least {MIN_INTERVAL_S}")
    folder = Path(target).expanduser()
    if not folder.is_dir():
        raise cues.CueError(f"target {target!r} is not a folder")
    guard = cues._unattended()
    if guard is not None:
        try:
            guard.load_profile(profile, config)
        except ValueError as exc:
            raise cues.CueError(str(exc)) from None
    target = os.path.realpath(folder)
    owner = owner or f"{profile}@{target}"
    now = int(time.time())
    conn = _open(config)
    try:
        with conn:
            cue_id = _owner_cue(conn, owner, target, profile, now)
            try:
                watch_id = conn.execute(
                    "insert into watches(source, item_key, owner_member, adapter, params_json, interval_s, next_poll_at, "
                    "ignore_actors, shadow, cue_id, created_by, created_at) values(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        source, item_key, owner, adapter, json.dumps(stored), interval_s,
                        None if adapter == "push" else now, json.dumps(list(ignore_actors)), int(shadow), cue_id,
                        created_by, now,
                    ),
                ).lastrowid
            except sqlite3.IntegrityError:
                raise cues.CueError(f"{owner} already watches {source} {item_key}") from None
        return dict(conn.execute("select * from watches where id=?", (watch_id,)).fetchall()[0])
    finally:
        conn.close()


def _owner_cue(conn: sqlite3.Connection, owner: str, target: str, profile: str, now: int) -> int:
    """The owner's watch cue, made on first use; an owner keeps one target and profile."""
    ref = f"watch:{owner}"
    conn.execute(
        "insert into cues(kind, spec, target, profile, prompt, catchup, max_late_s, created_by, created_by_kind, "
        "source_ref, source_trust, created_at) values('watch','{\"at\": 0}',?,?,'',"
        "'run_once',null,?,'watch',?,'allowlisted',?) on conflict(source_ref) do nothing",
        (target, profile, owner, ref, now),
    )
    cue = conn.execute("select id, target, profile, cancelled_at from cues where source_ref=?", (ref,)).fetchall()[0]
    if cue["target"] != target or cue["profile"] != profile:
        raise cues.CueError(f"owner {owner!r} already wakes {cue['profile']} in {cue['target']}")
    if cue["cancelled_at"] is not None:
        conn.execute("update cues set enabled=1, cancelled_at=null where id=?", (cue["id"],))
    return cue["id"]


def remove_watch(config: WorkbenchConfig, watch_id: int) -> dict[str, Any]:
    conn = _open(config)
    try:
        with conn:
            removed = conn.execute("delete from watches where id=?", (watch_id,)).rowcount
            if not removed:
                raise cues.CueError(f"no watch {watch_id}")
            dropped = conn.execute(
                "update changes set state='suppressed', outcome='watch removed' where watch_id=? and state='new'", (watch_id,)
            ).rowcount
    finally:
        conn.close()
    return {"removed": watch_id, "dropped_changes": dropped}


# Adapters -------------------------------------------------------------------------


def _run(argv: list[str], *, cwd: str | None = None, stdin: str | None = None, timeout: int = POLL_TIMEOUT_S) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, cwd=cwd, input=stdin, capture_output=True, text=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise PollError(f"{argv[0]} took over {timeout}s") from None
    except OSError as exc:
        raise PollError(f"cannot run {argv[0]}: {exc}") from None


def _poll_file(watch: sqlite3.Row, params: dict[str, Any]) -> dict[str, Any]:
    """stat first; the file is hashed only when its stat moved."""
    path = params["path"]
    try:
        info = os.stat(path)
    except FileNotFoundError:
        stamp, digest = "absent", "absent"
    else:
        if not stat.S_ISREG(info.st_mode):
            raise PollError(f"{Path(path).name} is not a regular file")
        stamp = f"{info.st_mtime_ns}:{info.st_size}:{info.st_ino}"
        if stamp == watch["cursor"]:
            return {"cursor": stamp, "items": []}
        # O_NONBLOCK and fstat, so a FIFO swapped in after the stat cannot block the pass.
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise PollError(f"{Path(path).name} is not a regular file")
            sha = hashlib.sha256()
            for block in iter(lambda: handle.read(1 << 20), b""):
                sha.update(block)
        digest = sha.hexdigest()
    if digest == watch["content_hash"]:
        return {"cursor": stamp, "items": []}
    title = f"{Path(path).name} {'was removed' if digest == 'absent' else 'changed'}"
    return {"cursor": stamp, "hash": digest, "items": [{"key": path, "version": stamp, "hash": digest, "title": title}]}


def _poll_git(watch: sqlite3.Row, params: dict[str, Any]) -> dict[str, Any]:
    ref = params["ref"]
    if "repo" in params:
        proc = _run(["git", "-C", params["repo"], "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
        sha = proc.stdout.strip() if proc.returncode == 0 else ""
    else:
        proc = _run(["git", "ls-remote", "--", params["url"], ref])
        sha = proc.stdout.split()[0] if proc.returncode == 0 and proc.stdout.split() else ""
    if not sha:
        raise PollError(f"git could not read {ref}: {(proc.stderr or '').strip()[:200] or 'no such ref'}")
    item = {"key": watch["item_key"], "version": sha, "hash": sha, "title": f"{ref} moved to {sha[:12]}"}
    if "repo" in params:
        show = _run(["git", "-C", params["repo"], "show", "-s", "--format=%ae%x00%s", sha])
        if show.returncode == 0 and "\x00" in show.stdout:
            actor, subject = show.stdout.strip().split("\x00", 1)
            item.update(actor=actor, title=f"{ref} moved to {sha[:12]}: {subject}")
    return {"cursor": sha, "hash": sha, "items": [item]}


def _normalized(body: Any) -> Any:
    if isinstance(body, dict):
        return {key: _normalized(value) for key, value in body.items() if key not in VOLATILE}
    if isinstance(body, list):
        return [_normalized(value) for value in body]
    return body


def _http(output: str) -> tuple[int, dict[str, str], str]:
    """Status, lower-cased headers and body from `gh api --include` output."""
    parts = re.split(r"\r?\n\r?\n", output, maxsplit=1)
    head, body = parts[0], parts[1] if len(parts) > 1 else ""
    lines = head.splitlines()
    match = re.match(r"HTTP/\S+\s+(\d{3})", lines[0] if lines else "")
    if not match:
        raise PollError("gh api answered without an HTTP status line")
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return int(match.group(1)), headers, body


def _retry_after(headers: dict[str, str]) -> int | None:
    value = headers.get("retry-after", "")
    return _clamp(int(value)) if value.isdigit() else None


def _clamp(seconds: Any) -> int | None:
    """A source's wait as whole seconds, at most BACKOFF_CAP_S; anything else is no wait."""
    if isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 0:
        return None
    return min(seconds, BACKOFF_CAP_S)


def _poll_gh(watch: sqlite3.Row, params: dict[str, Any]) -> dict[str, Any]:
    """The user's own `gh api` with If-None-Match; a 304 costs no rate quota and means no change."""
    argv = ["gh", "api", "--include"]
    if watch["etag"]:
        argv += ["-H", f"If-None-Match: {watch['etag']}"]
    proc = _run([*argv, params["endpoint"]])
    if not proc.stdout.startswith("HTTP/"):
        raise PollError(f"gh api failed: {(proc.stderr or '').strip()[:200] or f'exit {proc.returncode}'}")
    status, headers, body = _http(proc.stdout)
    retry_after = _retry_after(headers)
    if status == 304:
        return {"unchanged": True, "retry_after": retry_after}
    if status >= 400:
        raise PollError(f"gh api answered {status}", retry_after)
    data = json.loads(body)
    digest = _hash(json.dumps(_normalized(data), sort_keys=True))
    result: dict[str, Any] = {"etag": headers.get("etag"), "hash": digest, "retry_after": retry_after, "items": []}
    if isinstance(data, dict):
        closed = data.get("closed_at")
        result["closed_at"] = closed if isinstance(closed, str) and closed else None
    if digest != watch["content_hash"]:
        fields = data if isinstance(data, dict) else {}
        title = " ".join(str(fields[key]) for key in ("title", "name", "state") if isinstance(fields.get(key), (str, int))) or "changed"
        result["items"].append({
            "key": watch["item_key"], "version": headers.get("etag") or digest, "hash": digest, "title": title,
            "url": fields.get("html_url") if isinstance(fields.get("html_url"), str) else None,
        })
    return result


def _poll_command(watch: sqlite3.Row, params: dict[str, Any]) -> dict[str, Any]:
    """A user-declared argv: {watch, cursor, etag} on stdin, {cursor, etag, items, retry_after} back; exit 75 backs off."""
    request = json.dumps({"watch": watch["id"], "cursor": watch["cursor"], "etag": watch["etag"]})
    proc = _run(params["argv"], stdin=request, timeout=60)
    if proc.returncode == EXIT_BACKOFF:
        retry = None
        try:
            retry = json.loads(proc.stdout).get("retry_after")
        except (ValueError, AttributeError):
            pass  # a back-off needs no body
        raise PollError("the source asked to back off", _clamp(retry))
    if proc.returncode != 0:
        raise PollError(f"watch command exited {proc.returncode}: {(proc.stderr or '').strip()[:200]}")
    data = json.loads(proc.stdout)
    items = []
    for item in data.get("items") or []:
        if not all(isinstance(item.get(key), str) and item.get(key) for key in ("key", "version", "hash")):
            raise PollError("watch command returned an item without key, version and hash")
        items.append(item)
    retry = data.get("retry_after")
    return {
        "cursor": data.get("cursor"), "etag": data.get("etag"), "items": items,
        "retry_after": _clamp(retry),
    }


POLLERS: dict[str, Callable[[sqlite3.Row, dict[str, Any]], dict[str, Any]]] = {
    "file": _poll_file,
    "git": _poll_git,
    "gh": _poll_gh,
    "command": _poll_command,
}


# The pass -------------------------------------------------------------------------


def poll(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, now: int, report: dict) -> None:
    """Called by the dispatcher pass before it fires due cues: poll due watches, then turn settled changes into fires."""
    conn.executescript(SCHEMA)
    with conn:
        conn.execute(
            "update changes set queue_id=(select q.id from queue q where q.cue_id=changes.cue_id and q.fire_at=changes.fire_at) "
            "where queue_id is null and fire_at is not null"
        )
        conn.execute("delete from changes where observed_at < ?", (now - CHANGES_KEEP_S,))
        conn.execute("delete from run_writes where at < ?", (now - WRITES_KEEP_S,))
    started = time.monotonic()
    due = conn.execute(
        "select * from watches where status in ('active', 'noisy') and adapter != 'push' and next_poll_at <= ? "
        "and coalesce(backoff_until, 0) <= ? order by next_poll_at limit ?",
        (now, now, MAX_POLLS),
    ).fetchall()
    for watch in due:
        if time.monotonic() - started > POLL_BUDGET_S:
            break
        try:
            _poll_one(conn, config, st, watch, now)
        except TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001 - recorded on the watch and reported; one watch never stops the pass
            report["errors"].append(f"watch {watch['id']}: {type(exc).__name__}: {exc}")
            _failed(conn, st, watch, now, f"{type(exc).__name__}: {exc}", None)
    _wake(conn, st, now, report)


def _poll_one(conn: sqlite3.Connection, config: WorkbenchConfig, st: dict, watch: sqlite3.Row, now: int) -> None:
    if watch["expires_at"] and watch["expires_at"] <= now:
        with conn:
            conn.execute("update watches set status='expired' where id=?", (watch["id"],))
        return
    try:
        _check_allowed(config, watch["adapter"])
    except cues.CueError as exc:
        with conn:
            conn.execute("update watches set last_error=?, next_poll_at=? where id=?", (str(exc), now + watch["interval_s"], watch["id"]))
        return
    try:
        result = POLLERS[watch["adapter"]](watch, json.loads(watch["params_json"]))
    except PollError as exc:
        _failed(conn, st, watch, now, str(exc), exc.retry_after)
        return
    except TimeoutError:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        _failed(conn, st, watch, now, f"{type(exc).__name__}: {exc}", None)
        return
    retry = result.get("retry_after") or 0
    baseline = watch["last_pass_at"] is None
    with conn:
        conn.execute(
            "update watches set cursor=coalesce(?, cursor), etag=coalesce(?, etag), content_hash=coalesce(?, content_hash), "
            "last_polled_at=?, last_pass_at=?, failures=0, backoff_until=null, last_error=null, next_poll_at=? where id=?",
            (result.get("cursor"), result.get("etag"), result.get("hash"), now, now, now + max(watch["interval_s"], retry), watch["id"]),
        )
        if "closed_at" in result:
            closed = _epoch(result["closed_at"]) if result["closed_at"] else None
            expires = closed + EXPIRE_AFTER_CLOSE_S if closed else None
            conn.execute("update watches set expires_at=? where id=?", (expires, watch["id"]))
        if not baseline:
            for item in result.get("items") or []:
                _record(conn, watch, item, now, since=watch["last_pass_at"], old_hash=watch["content_hash"])
        _flap(conn, watch["id"], now)


def _epoch(stamp: str) -> int | None:
    try:
        return int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _failed(conn: sqlite3.Connection, st: dict, watch: sqlite3.Row, now: int, error: str, retry_after: int | None) -> None:
    """Back off min(interval * 2^failures, 6 h) with 10% jitter, never under Retry-After; 5 in a row is unreadable."""
    failures = watch["failures"] + 1
    wait = int(min(watch["interval_s"] * 2 ** failures, BACKOFF_CAP_S) * random.uniform(0.9, 1.1))
    wait = min(max(wait, retry_after or 0), BACKOFF_CAP_S)
    status = "unreadable" if failures >= MAX_FAILURES else watch["status"]
    with conn:
        conn.execute(
            "update watches set failures=?, last_polled_at=?, backoff_until=?, next_poll_at=?, last_error=?, status=? where id=?",
            (failures, now, now + wait, now + wait, redact(error)[:500], status, watch["id"]),
        )
    if status == "unreadable":
        text = redact(f"watch {watch['id']} ({watch['source']} {watch['item_key']}) is unreadable: {error}")
        cues._alert(conn, st, f"watch:{watch['id']}", text[:400], now)


def _flap(conn: sqlite3.Connection, watch_id: int, now: int) -> None:
    count = conn.execute(
        "select count(*) from changes where watch_id=? and observed_at > ? and state != 'suppressed'", (watch_id, now - 3600)
    ).fetchall()[0][0]
    conn.execute(
        "update watches set status=? where id=? and status in ('active', 'noisy')",
        ("noisy" if count > NOISY_PER_HOUR else "active", watch_id),
    )


def _record(
    conn: sqlite3.Connection,
    watch: sqlite3.Row,
    item: Mapping[str, Any],
    now: int,
    *,
    since: int | None = None,
    old_hash: str | None = None,
    origin: dict[str, Any] | None = None,
) -> int | None:
    """One observed change, deduped on the item's previous change as well as its version and hash; None for a repeat."""
    version, digest = str(item["version"]), str(item["hash"])
    key = str(item.get("key") or watch["item_key"])
    prior = conn.execute(
        "select id, new_hash from changes where watch_id=? and item=? order by id desc limit 1", (watch["id"], key)
    ).fetchall()
    prior_id, prior_hash = (prior[0]["id"], prior[0]["new_hash"]) if prior else (0, old_hash)
    if prior_hash == digest:
        return None
    state, outcome = "new", None
    actor = item.get("actor") if isinstance(item.get("actor"), str) else None
    if actor and actor in json.loads(watch["ignore_actors"] or "[]"):
        state, outcome = "suppressed", "own actor"
    elif origin and origin.get("cue_id") == watch["cue_id"]:
        state, outcome = "suppressed", "own run"
    elif watch["shadow"]:
        state, outcome = "suppressed", "shadow"
    origin = origin or {}
    inserted = conn.execute(
        "insert into changes(watch_id, dedupe_key, observed_at, since_at, item, version, old_hash, new_hash, actor, summary, "
        "url, run_key, chain_id, depth, state, outcome) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) on conflict(dedupe_key) do nothing",
        (
            watch["id"], _hash(f"{watch['id']}|{key}|{prior_id}|{prior_hash}|{version}|{digest}"), now, since, key, version,
            prior_hash, digest, actor, _title(item.get("title") or item.get("summary") or "changed"),
            item.get("url") if isinstance(item.get("url"), str) else None,
            origin.get("run_key"), origin.get("chain_id"), origin.get("depth"), state, outcome,
        ),
    )
    if not inserted.rowcount:
        return None
    conn.execute("update watches set last_change_at=? where id=?", (now, watch["id"]))
    return inserted.lastrowid


def _title(text: Any) -> str:
    return CONTROL.sub(" ", str(text)).strip()[:TITLE_CHARS]


def _run_columns(conn: sqlite3.Connection) -> tuple[str, bool]:
    """The run key expression, and whether runs has run_key; older stores key a run on its integer id."""
    if "run_key" in {row[1] for row in conn.execute("pragma table_info(runs)")}:
        return "coalesce(r.run_key, cast(r.id as text))", True
    return "cast(r.id as text)", False


def _run_origin(conn: sqlite3.Connection, run_key: str, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The cue, chain and depth of a run: its queue item when the dispatcher knows it, else what the run's env said."""
    key_expr, has_key = _run_columns(conn)
    number = int(run_key) if run_key.isdigit() else -1
    rows = conn.execute(
        f"select {key_expr} as run_key, q.cue_id, q.chain_id, q.depth from runs r join queue q on q.id=r.queue_id "
        + ("where r.run_key=? or r.id=?" if has_key else "where r.id=?"),
        (run_key, number) if has_key else (number,),
    ).fetchall()
    if rows:
        return dict(rows[0])
    rows = conn.execute("select chain_id, depth from run_writes where run_key=? order by id desc limit 1", (run_key,)).fetchall()
    if rows:
        return {"run_key": run_key, "cue_id": None, "chain_id": rows[0]["chain_id"], "depth": rows[0]["depth"]}
    env = env or {}
    return {"run_key": run_key, "cue_id": None, "chain_id": env.get(cues.RUN_ENV["chain_id"]) or None, "depth": _env_depth(env)}


def _env_depth(env: Mapping[str, str]) -> int | None:
    value = env.get(DEPTH_ENV, "")
    return int(value) if value.isdigit() else None


def _attribute(conn: sqlite3.Connection, change: dict[str, Any]) -> dict[str, Any] | None:
    """The run that made a change: by its recorded write or commit, else the runs that were live while it happened.

    A run of the owner's own cue that was live wins, so a write the hooks could not see still never wakes its own watch;
    otherwise the deepest live chain is taken, so an unseen write cannot reset the depth to 0.
    """
    rows: list = []
    if change["adapter"] == "file":
        rows = conn.execute(
            "select run_key from run_writes where kind='path' and value=? and at >= ? and at <= ? order by at desc limit 1",
            (change["item_key"], (change["since_at"] or 0) - WRITE_SLACK_S, change["observed_at"] + WRITE_SLACK_S),
        ).fetchall()
    elif change["adapter"] == "git":
        rows = conn.execute(
            "select run_key from run_writes where kind='commit' and value=? order by at desc limit 1", (change["version"],)
        ).fetchall()
    if rows:
        return _run_origin(conn, rows[0]["run_key"])
    key_expr, _has_key = _run_columns(conn)
    live = conn.execute(
        f"select {key_expr} as run_key, q.cue_id, q.chain_id, q.depth from runs r join queue q on q.id=r.queue_id "
        "where r.mode != 'upkeep' and r.status not in ('missed', 'skipped') and r.started_at <= ? "
        "and coalesce(r.ended_at, ?) >= ? order by q.depth desc",
        (change["observed_at"], change["observed_at"], change["since_at"] or change["observed_at"]),
    ).fetchall()
    for run in live:
        if run["cue_id"] == change["owner_cue"]:
            return dict(run)
    return dict(live[0]) if live else None


def _wake(conn: sqlite3.Connection, st: dict, now: int, report: dict) -> None:
    """Fire each owner's watch cue once its new changes settle: 2 min quiet or 10 min waiting, hourly when noisy."""
    pending = conn.execute(
        "select c.*, w.adapter, w.item_key, w.cue_id as owner_cue, w.status as watch_status, w.last_wake_at "
        "from changes c join watches w on w.id=c.watch_id where c.state='new' order by c.id"
    ).fetchall()
    groups: dict[int, list[dict[str, Any]]] = {}
    for row in pending:
        change = dict(row)
        if change["run_key"] is None and change["depth"] is None:
            origin = _attribute(conn, change)
            if origin:
                change.update(run_key=origin["run_key"], chain_id=origin["chain_id"], depth=origin["depth"] or 0)
                own = origin["cue_id"] == change["owner_cue"]
                with conn:
                    conn.execute(
                        "update changes set run_key=?, chain_id=?, depth=?, state=?, outcome=? where id=?",
                        (origin["run_key"], origin["chain_id"], change["depth"], "suppressed" if own else "new",
                         "own run" if own else None, change["id"]),
                    )
                if own:
                    continue
        groups.setdefault(change["owner_cue"], []).append(change)
    cap = depth_cap()
    for cue_id, changes in groups.items():
        newest, oldest = max(c["observed_at"] for c in changes), min(c["observed_at"] for c in changes)
        if now - newest < DEBOUNCE_S and now - oldest < MAX_WAIT_S:
            continue
        ready = [
            c for c in changes
            if c["watch_status"] != "noisy" or c["last_wake_at"] is None or now - c["last_wake_at"] >= NOISY_WAKE_S
        ]
        deep = [c for c in ready if c["depth"] is not None and c["depth"] + 1 > cap]
        ready = [c for c in ready if c not in deep]
        with conn:
            for c in deep:
                conn.execute(
                    "update changes set state='suppressed', outcome=? where id=?",
                    (f"chain depth {c['depth'] + 1} is over the limit of {cap}", c["id"]),
                )
            if deep:
                report["errors"].append(f"watch cue {cue_id}: {len(deep)} change(s) dropped at the chain depth limit")
            if ready:
                _fire(conn, cue_id, ready, now)
                report["woke"].append(cue_id)


def _fire(conn: sqlite3.Connection, cue_id: int, ready: list[dict[str, Any]], now: int) -> None:
    """Set the owner's cue to fire now with the change summary; the pass's own firing step enqueues it."""
    cue = conn.execute("select enabled, cancelled_at from cues where id=?", (cue_id,)).fetchall()
    if not cue or not cue[0]["enabled"] or cue[0]["cancelled_at"] is not None:
        for c in ready:
            conn.execute("update changes set state='suppressed', outcome='watch cue disabled' where id=?", (c["id"],))
        return
    latest: dict[int, dict[str, Any]] = {}
    for c in ready:
        latest[c["watch_id"]] = c
    parents = [c for c in ready if c["depth"] is not None]
    parent = max(parents, key=lambda c: c["depth"]) if parents else None
    depth = parent["depth"] + 1 if parent else 0
    chain = (parent["chain_id"] or f"run:{parent['run_key']}") if parent else None
    lines = [f"watch#{watch_id} {json.dumps(c['summary'], ensure_ascii=False)}" for watch_id, c in list(latest.items())[:PROMPT_WATCHES]]
    if len(latest) > PROMPT_WATCHES:
        lines.append(f"and {len(latest) - PROMPT_WATCHES} more watches")
    noun = "change" if len(ready) == 1 else "changes"
    prompt = f"[cue:{cue_id}] {len(ready)} {noun}: {'; '.join(lines)}; details: change_list cue={cue_id}"
    conn.execute(
        "update cues set spec=?, next_fire_at=?, prompt=?, prompt_hash=?, chain_id=?, depth=? where id=?",
        (json.dumps({"at": now}), now, prompt, _hash(prompt), chain, depth, cue_id),
    )
    delivered = {c["id"] for c in latest.values()}
    for c in ready:
        conn.execute(
            "update changes set state=?, cue_id=?, fire_at=? where id=?",
            ("delivered" if c["id"] in delivered else "coalesced", cue_id, now, c["id"]),
        )
    conn.execute(
        f"update watches set last_wake_at=? where id in ({','.join('?' * len(latest))})", (now, *latest),
    )


# Push, run writes, acks -----------------------------------------------------------


def change_emit(
    config: WorkbenchConfig,
    source: str,
    item_key: str,
    version: str,
    hash: str,
    summary: str,
    url: str | None = None,
    actor: str | None = None,
    run_key: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """A change pushed by a member that already reads the source; recorded on every push watch of that item."""
    if not all(isinstance(value, str) and value for value in (source, item_key, version, hash)):
        raise cues.CueError("source, item_key, version and hash are required")
    now = int(time.time())
    conn = _open(config)
    try:
        # An emit names its run itself, so an unknown run key gets no chain or depth from what the emitter's env says.
        origin = _run_origin(conn, str(run_key)) if run_key else None
        recorded = []
        with conn:
            for watch in conn.execute(
                "select * from watches where adapter='push' and source=? and item_key=? and status in ('active', 'noisy')",
                (source, item_key),
            ).fetchall():
                change_id = _record(
                    conn, watch, {"version": version, "hash": hash, "title": summary, "url": url, "actor": actor}, now,
                    origin=origin,
                )
                if change_id is not None:
                    recorded.append(change_id)
                _flap(conn, watch["id"], now)
    finally:
        conn.close()
    return {"recorded": recorded}


def _ref_sha(repo: str, ref: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def record_write(config: WorkbenchConfig, payload: dict[str, Any], env: Mapping[str, str] | None = None) -> dict[str, Any] | None:
    """From a cue run's hook payload: the file it edited, or every watched ref a Bash call moved, so its own watches skip them.

    Before a Bash call the watched local refs are snapshotted; after it, any ref that moved is the run's commit,
    whatever git command moved it.
    """
    env = os.environ if env is None else env
    run_key = env.get(cues.RUN_ENV["run_id"], "")
    if not run_key:
        return None
    now = int(time.time())
    recorded: list[tuple[str, str]] = []
    conn = _open(config)
    try:
        if payload.get("tool_name") == "Bash":
            refs = set()
            for (params,) in conn.execute("select params_json from watches where adapter='git'").fetchall():
                stored = json.loads(params)
                if "repo" in stored:
                    refs.add((stored["repo"], stored["ref"]))
            pre = payload.get("hook_event_name") == "PreToolUse"
            for repo, ref in sorted(refs):
                sha = _ref_sha(repo, ref)
                with conn:
                    if pre:
                        conn.execute(
                            "insert or replace into ref_snapshots(run_key, repo_ref, sha, at) values(?,?,?,?)",
                            (run_key, f"{repo}#{ref}", sha, now),
                        )
                        continue
                    before = conn.execute(
                        "select sha from ref_snapshots where run_key=? and repo_ref=?", (run_key, f"{repo}#{ref}")
                    ).fetchall()
                    conn.execute("delete from ref_snapshots where run_key=? and repo_ref=?", (run_key, f"{repo}#{ref}"))
                    if before and sha and sha != before[0]["sha"]:
                        recorded.append(("commit", sha))
        else:
            path = (payload.get("tool_input") or {}).get("file_path") or (payload.get("tool_input") or {}).get("notebook_path")
            if isinstance(path, str) and path:
                recorded.append(("path", os.path.realpath(path)))
        with conn:
            conn.execute("delete from ref_snapshots where at < ?", (now - WRITES_KEEP_S,))
            for kind, value in recorded:
                conn.execute(
                    "insert into run_writes(run_key, kind, value, chain_id, depth, at) values(?,?,?,?,?,?)",
                    (run_key, kind, value, env.get(cues.RUN_ENV["chain_id"]) or None, _env_depth(env), now),
                )
    finally:
        conn.close()
    return {"run_key": run_key, "recorded": recorded}


def change_ack(config: WorkbenchConfig, outcome: str, cue_id: int | None = None, change_ids: list[int] | None = None) -> dict[str, Any]:
    """The owner says what a wake led to: acted or noop. Feeds wake_precision."""
    if outcome not in ("acted", "noop"):
        raise cues.CueError("outcome is acted or noop")
    if cue_id is None and not change_ids:
        raise cues.CueError("name a cue or change ids")
    where, params = ("cue_id=?", [cue_id]) if cue_id is not None else (f"id in ({','.join('?' * len(change_ids))})", list(change_ids))
    conn = _open(config)
    try:
        with conn:
            acked = conn.execute(
                f"update changes set state='acked', acked_at=?, outcome=? where state in ('delivered', 'coalesced') and {where}",
                (int(time.time()), outcome, *params),
            ).rowcount
    finally:
        conn.close()
    return {"acked": acked}


# Read functions (bench, CLI) ------------------------------------------------------


def _reader(config: WorkbenchConfig) -> sqlite3.Connection | None:
    conn = cues._read(config)
    if conn is None:
        return None
    if not conn.execute("select 1 from sqlite_master where type='table' and name='watches'").fetchall():
        conn.close()
        return None
    return conn


NO_STORE = {"available": False, "reason": "no watches yet", "items": []}


def list_watches(config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """Every watch; `needs_you` lists the unreadable ones."""
    conn = _reader(config or default_config())
    if conn is None:
        return dict(NO_STORE)
    try:
        rows = [dict(row) for row in conn.execute("select * from watches order by id")]
    finally:
        conn.close()
    for row in rows:
        for field in ("source", "item_key", "params_json", "last_error"):
            row[field] = redact(row[field]) if row[field] else row[field]
    return {"available": True, "items": rows, "needs_you": [row["id"] for row in rows if row["status"] == "unreadable"]}


def change_list(
    config: WorkbenchConfig | None = None, cue_id: int | None = None, watch_id: int | None = None, limit: int = 100
) -> dict[str, Any]:
    conn = _reader(config or default_config())
    if conn is None:
        return dict(NO_STORE)
    clauses, params = [], []
    if cue_id is not None:
        clauses.append("cue_id=?")
        params.append(cue_id)
    if watch_id is not None:
        clauses.append("watch_id=?")
        params.append(watch_id)
    where = f"where {' and '.join(clauses)} " if clauses else ""
    try:
        rows = [dict(row) for row in conn.execute(f"select * from changes {where}order by id desc limit ?", (*params, limit))]
    finally:
        conn.close()
    for row in rows:
        for field in ("summary", "url"):
            row[field] = redact(row[field]) if row[field] else row[field]
    return {"available": True, "items": rows}


def watch_metrics(config: WorkbenchConfig | None = None, since_s: int = 7 * 86400, now: int | None = None) -> dict[str, Any]:
    """wake_precision (acted / acknowledged wakes) and change counts by state over the window."""
    conn = _reader(config or default_config())
    if conn is None:
        return dict(NO_STORE)
    now = int(time.time()) if now is None else now
    try:
        rows = conn.execute(
            "select state, outcome, count(*) as n from changes where observed_at >= ? group by state, outcome", (now - since_s,)
        ).fetchall()
    finally:
        conn.close()
    states: dict[str, int] = {}
    acted = acked = 0
    for row in rows:
        states[row["state"]] = states.get(row["state"], 0) + row["n"]
        if row["state"] == "acked":
            acked += row["n"]
            acted += row["n"] if row["outcome"] == "acted" else 0
    return {
        "available": True, "since_s": since_s, "changes": states, "acked": acked, "acted": acted,
        "wake_precision": round(acted / acked, 3) if acked else None,
    }
