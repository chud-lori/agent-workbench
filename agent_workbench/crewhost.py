"""Crew hosts on a server: a lead and members kept in background sessions or tmux windows.

Server mode only. The dispatcher and the lead reach a member through its CrewSink and never run tmux or
claude for it themselves. A background session's state comes from `claude agents --json --all`, the
supported outside view; a tmux window's from the session registry's hooks plus capture-pane, whose text is
only matched against SCREEN_PATTERNS and then dropped. Text for a member that is not idle waits in its
inbox, which the Stop and UserPromptSubmit hooks deliver, or the next crew pass once the member is idle.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Literal, Protocol

from . import cues, ledger
from .config import WorkbenchConfig, default_config
from .redaction import redact

MEMBER_ENV = "AGENT_WORKBENCH_MEMBER"
HOSTS = ("bg", "tmux")
ROLES = ("lead", "member")
MEMBER_KEYS = ("name", "host", "role", "cwd", "profile", "prompt")
NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
DEFAULT_PROMPT = "You are a crew member. Wait for work; it arrives as messages from your inbox."
# The documented `claude --resume <id> --bg` wake path needs this version.
MIN_CLAUDE = (2, 1, 285)
STALE_S = 120
STOP_GRACE_S = 30
# A guard_stale restart waits this long, doubling per try, and alerts once this many tries have not cleared it.
RESTART_BACKOFF_S = 600
RESTART_ALERT_TRIES = 3
# launchd's SIGKILL timeout is system-defined, so the shutdown grace stays short.
SHUTDOWN_GRACE_S = 15
POLL_S = 1.0
CLI_TIMEOUT_S = 30
TEXT_MAX_CHARS = 4000
# One message, short enough that the inbox header and its source line still fit a delivery under TEXT_MAX_CHARS.
MESSAGE_MAX_CHARS = 3500
SETTLE_TRIES = 3
# Profile keys only `claude -p` can honour; a member is an interactive session, so ARCHITECTURE section 12 lists them as not applied.
PRINT_ONLY = ("max_turns", "max_budget_usd", "output_format", "timeout_s")
# Profile keys a member launch applies, or the guard hooks and the crew apply around it.
MEMBER_APPLIED = (
    "name", "version", "description", "allowed_tools", "disallowed_tools", "allowed_domains", "mcp_config", "read_only",
    "permission_mode", "bare", "memory_max", "may_target", "subagents_per_run", "subagents_per_hour", "subagents_per_day",
)
CLAIM_STALE_S = 300
# Environment a member must not inherit: the launcher's own run identity and anything that skips hooks.
DROPPED_ENV = ("CLAUDE_CODE_SIMPLE", "CLAUDE_CODE_SAFE_MODE")
# The workbench's own configuration, which a member's hooks read; every other workbench variable names a launcher.
KEPT_ENV = (
    "AGENT_WORKBENCH_STATE_DIR", "AGENT_WORKBENCH_GUARD_PATTERNS", "AGENT_WORKBENCH_CLAUDE_HOME", "AGENT_WORKBENCH_CLAUDE_BIN",
    "AGENT_WORKBENCH_CODEX_HOME", "AGENT_WORKBENCH_INDEX_ROOTS", "AGENT_WORKBENCH_REPO_ROOT", "AGENT_WORKBENCH_PROJECTS_ROOT",
    "AGENT_WORKBENCH_WORK_MCP_ROOT",
)
# Every launcher and run identity variable the workbench sets, unset in a tmux window whatever the tmux server holds.
IDENTITY_ENV = (
    "AGENT_WORKBENCH_APPROVED_SHA256", "AGENT_WORKBENCH_CHAIN_ID", "AGENT_WORKBENCH_CREW", "AGENT_WORKBENCH_CUE_DEPTH",
    "AGENT_WORKBENCH_CUE_ID", "AGENT_WORKBENCH_ENGINE", "AGENT_WORKBENCH_HOST_KIND", "AGENT_WORKBENCH_MEMBER",
    "AGENT_WORKBENCH_PROBE_FILE", "AGENT_WORKBENCH_PROFILE", "AGENT_WORKBENCH_PROFILE_VERSION", "AGENT_WORKBENCH_ROLE",
    "AGENT_WORKBENCH_RUN_ID", "AGENT_WORKBENCH_STARTED_BY", "AGENT_WORKBENCH_UNATTENDED",
)
# What a tmux screen can show that no hook reports. Matched by name only; the screen text is never kept.
SCREEN_PATTERNS = {
    "trust dialog": re.compile(r"trust (the files in )?this folder", re.I),
    "not logged in": re.compile(r"not logged in|please run /login|/login to sign in", re.I),
    "update prompt": re.compile(r"update available|new version (of claude code )?is available", re.I),
}
# `claude agents --json --all` states; anything unlisted reads as working, so nothing is typed or started.
BG_STATES = {"working": "working", "blocked": "at_prompt", "done": "idle", "failed": "absent", "stopped": "absent"}
# Session registry states for a tmux member, whose session id the crew chose.
HOOK_STATES = {
    "registered": "working", "working": "working", "idle": "idle", "failed": "idle", "at_prompt": "at_prompt",
    "stuck": "at_prompt", "limit": "limit", "ended": "absent",
}

SCHEMA = """
create table if not exists crew_members(
  name text primary key, host text not null, session_id text, handle text, state text, state_detail text,
  observed_at integer, started_at integer, restarts integer not null default 0, restarted_at integer,
  restart_tries integer not null default 0, chain_id text, depth integer);
create table if not exists inbox(
  id integer primary key, member text not null, text text not null, from_run text, started_by text,
  created_at integer not null, delivered_at integer, delivered_via text, chain_id text, depth integer not null default 0, ask_id integer);
create index if not exists inbox_pending on inbox(member, delivered_at);
"""

State = Literal["working", "idle", "at_prompt", "limit", "absent"]
CrewError = cues.CueError


class Unconfirmed(CrewError):
    """An inject that may have reached the session; its rows stay `injecting`, so they alert and are never resent."""


class CrewSink(Protocol):
    """What the dispatcher and the lead call for a live member; the host behind it stays out of their code."""

    def state(self, member: dict[str, Any]) -> State: ...

    def inject(self, member: dict[str, Any], text: str, *, run_id: str | None) -> tuple[bool, str]: ...

    def ensure(self, member: dict[str, Any], profile: dict[str, Any]) -> bool: ...


def _open(config: WorkbenchConfig) -> Any:
    conn = cues._open(config)
    conn.executescript(SCHEMA)
    return conn


def _cli(argv: list[str], env: dict[str, str] | None = None, cwd: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv, capture_output=True, text=True, timeout=CLI_TIMEOUT_S, env=env, cwd=cwd, stdin=subprocess.DEVNULL, check=False
    )


def _claude(st: dict[str, Any]) -> str:
    return st["claude"] if st["claude"] != "claude" else os.environ.get("AGENT_WORKBENCH_CLAUDE_BIN") or "claude"


# Members ---------------------------------------------------------------------------


def members(config: WorkbenchConfig) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """.state/crew/members.json (owned by you, mode 0600): each member by name, and what was refused."""
    raw, error = cues._declared(cues.crew_dir(config) / "members.json")
    errors = [error] if error else []
    raw = raw if isinstance(raw, dict) else {}
    crew = raw.get("crew", "crew")
    if not isinstance(crew, str) or not NAME.fullmatch(crew):
        return {}, errors + ["members.json: crew is a short lower-case name"]
    tmux_session = f"aw-{crew}"
    found: dict[str, dict[str, Any]] = {}
    for entry in raw.get("members") if isinstance(raw.get("members"), list) else []:
        why = _invalid(entry, found)
        if why:
            errors.append(f"members.json: {why}")
            continue
        found[entry["name"]] = {
            "role": "member", "profile": "default", "prompt": DEFAULT_PROMPT, **entry,
            "cwd": os.path.realpath(Path(entry["cwd"]).expanduser()), "crew": crew, "tmux_session": tmux_session,
        }
    return found, errors


def _invalid(entry: Any, found: dict[str, Any]) -> str | None:
    if not isinstance(entry, dict):
        return "a member is an object"
    unknown = set(entry) - set(MEMBER_KEYS)
    if unknown:
        return f"unknown member keys {sorted(unknown)}"
    name = entry.get("name")
    if not isinstance(name, str) or not NAME.fullmatch(name):
        return f"member name {name!r} is not a short lower-case name"
    if name in found:
        return f"member {name} is declared twice"
    if entry.get("host") not in HOSTS:
        return f"member {name}: host is one of {', '.join(HOSTS)}"
    if entry.get("role", "member") not in ROLES:
        return f"member {name}: role is one of {', '.join(ROLES)}"
    if not isinstance(entry.get("cwd"), str) or not Path(entry["cwd"]).expanduser().is_dir():
        return f"member {name}: cwd is not a folder"
    if not isinstance(entry.get("profile", "default"), str):
        return f"member {name}: profile is a name"
    if "prompt" in entry and refused_text(entry["prompt"]):
        return f"member {name}: prompt {refused_text(entry['prompt'])}"
    return None


def session_name(member: dict[str, Any]) -> str:
    """The display name a member's session runs under, which is how `claude agents` finds it."""
    return f"aw-{member['crew']}-{member['name']}"


def member_env(
    config: WorkbenchConfig, member: dict[str, Any], profile_name: str, base: dict[str, str] | None = None
) -> dict[str, str]:
    """A member's environment: the launcher's minus its own run identity, plus who the member is."""
    base = os.environ if base is None else base
    env = _without_run(base)
    env.update(_identity(member, profile_name))
    env.update(_claude_home(config, base))
    return env


def _without_run(base: Any) -> dict[str, str]:
    """The launcher's environment minus every workbench variable outside KEPT_ENV and anything that skips hooks."""
    return {
        key: value for key, value in base.items()
        if key not in DROPPED_ENV and (not key.startswith("AGENT_WORKBENCH_") or key in KEPT_ENV)
    }


def _claude_home(config: WorkbenchConfig, base: Any) -> dict[str, str]:
    """`unattended.launch_env`'s rule: the guard was checked in config.claude_home, so a member runs under no other."""
    config_dir = base.get("CLAUDE_CONFIG_DIR")
    home = config.claude_home.expanduser().resolve()
    if config_dir and Path(config_dir).expanduser().resolve() != home:
        raise CrewError(f"CLAUDE_CONFIG_DIR {config_dir} is not the checked Claude home {config.claude_home}")
    if not config_dir and home != (Path.home() / ".claude").resolve():
        return {"CLAUDE_CONFIG_DIR": str(config.claude_home)}
    return {}


def _identity(member: dict[str, Any], profile_name: str) -> dict[str, str]:
    return {
        ledger.LAUNCH_ENV["crew"]: member["crew"],
        ledger.LAUNCH_ENV["role"]: member["role"],
        ledger.LAUNCH_ENV["host_kind"]: member["host"],
        ledger.LAUNCH_ENV["started_by"]: "crew",
        MEMBER_ENV: member["name"],
        "AGENT_WORKBENCH_PROFILE": profile_name,
        "AGENT_WORKBENCH_UNATTENDED": "1",
    }


def member_of(config: WorkbenchConfig | None = None, env: dict[str, str] | None = None, session_id: str | None = None) -> str | None:
    """The crew member a caller is, for a feature that must not trust a self-declared name; read-only.

    The launch environment names it. Given the caller's session id, the name only counts when it matches the
    session the crew recorded for that member, so a session cannot claim another member's name, nor one whose
    session the crew has not seen yet.
    """
    config = config or default_config()
    env = dict(os.environ) if env is None else env
    name = env.get(MEMBER_ENV) or ""
    if not NAME.fullmatch(name):
        return None
    if session_id is None:
        return name
    recorded = _rows(config, "select session_id from crew_members where name=?", (name,))
    return name if recorded and recorded[0]["session_id"] == session_id else None


def _rows(config: WorkbenchConfig, query: str, params: tuple = ()) -> list[Any]:
    """Rows from crew.sqlite without creating it or its tables; for read-only callers."""
    conn = cues._read(config)
    if conn is None:
        return []
    try:
        if not conn.execute("select 1 from sqlite_master where name='crew_members'").fetchall():
            return []
        return conn.execute(query, params).fetchall()
    finally:
        conn.close()


def refused_text(text: Any, limit: int = TEXT_MAX_CHARS) -> str | None:
    """Why text may not be sent to a session: a slash command, shell escape or memory line would run, not be read.

    Every control and format character but a newline is refused, since a typed DEL or bidi mark rewrites the line
    the session sees. Callers turn tabs into spaces first (`plain_text`).
    """
    if not isinstance(text, str) or not text.strip():
        return "is empty"
    if len(text) > limit:
        return f"is over {limit} characters"
    if any(unicodedata.category(char) in ("Cc", "Cf") and char != "\n" for char in text):
        return "holds control or format characters"
    if text.lstrip()[0] == "-":
        return "starts with -, which claude would read as a flag"
    if any(line.lstrip()[:1] in ("!", "/", "#") for line in text.split("\n") if line.strip()):
        return "has a line starting with !, / or #, which a session would run as a shell, slash or memory command"
    if not re.search(r"\s", text.strip()):
        return "is one word, which claude would read as a subcommand"
    if text.rstrip().endswith("\\"):
        return "ends with a backslash, which an interactive prompt reads as a line break"
    return None


def plain_text(text: Any) -> Any:
    """Text with tabs as spaces, since a typed tab completes rather than spaces."""
    return text.replace("\t", " ") if isinstance(text, str) else text


# Hosts -----------------------------------------------------------------------------


class _Host:
    kind = ""

    def __init__(self, config: WorkbenchConfig, st: dict[str, Any]) -> None:
        self.config, self.st, self.claude = config, st, _claude(st)

    def state(self, member: dict[str, Any]) -> State:
        state, detail, ids = self._observe(member)
        self._record(member, state, detail, ids)
        return state

    def inject(self, member: dict[str, Any], text: str, *, run_id: str | None) -> tuple[bool, str]:
        """Send text as the member's next prompt, only while it is idle; never into a dialog."""
        refused = refused_text(text)
        if refused:
            return False, f"the text {refused}"
        state = self.state(member)
        if state != "idle":
            return False, f"{member['name']} is {state}, not idle"
        return self._inject(member, text, run_id)

    def ensure(self, member: dict[str, Any], profile: dict[str, Any]) -> bool:
        """Start an absent member, then wait start_timeout_s for idle or working; otherwise record it stuck."""
        state = self.state(member)
        if state != "absent":
            return True
        self._start(member, profile)
        deadline = time.monotonic() + self.st["start_timeout_s"]
        while True:
            state, detail, ids = self._observe(member)
            if state in ("idle", "working"):
                self._record(member, state, detail, ids)
                return True
            if time.monotonic() >= deadline:
                break
            time.sleep(POLL_S)
        self._stuck(member, f"{state}: {detail}" if detail else state, ids)
        return False

    def _row(self, member: dict[str, Any]) -> dict[str, Any]:
        conn = _open(self.config)
        try:
            rows = conn.execute("select * from crew_members where name=?", (member["name"],)).fetchall()
        finally:
            conn.close()
        return dict(rows[0]) if rows else {}

    def _record(self, member: dict[str, Any], state: str, detail: str | None, ids: dict[str, Any]) -> None:
        """The member's last observed state; a stuck member stays stuck until it shows idle or working."""
        conn = _open(self.config)
        try:
            with conn:
                conn.execute(
                    "insert into crew_members(name, host, session_id, handle, state, state_detail, observed_at) "
                    "values(?,?,?,?,?,?,?) on conflict(name) do update set host=excluded.host, "
                    "session_id=coalesce(excluded.session_id, session_id), handle=coalesce(excluded.handle, handle), "
                    "state=case when state='stuck' and excluded.state not in ('idle', 'working') then state else excluded.state end, "
                    "state_detail=case when state='stuck' and excluded.state not in ('idle', 'working') then state_detail "
                    "else excluded.state_detail end, observed_at=excluded.observed_at",
                    (member["name"], self.kind, ids.get("session_id"), ids.get("handle"), state, detail, int(time.time())),
                )
        finally:
            conn.close()

    def _started(self, member: dict[str, Any], session_id: str | None, handle: str | None) -> None:
        conn = _open(self.config)
        try:
            with conn:
                conn.execute(
                    "insert into crew_members(name, host, session_id, handle, state, observed_at, started_at) "
                    "values(?,?,?,?,'starting',?,?) on conflict(name) do update set host=excluded.host, "
                    "session_id=excluded.session_id, handle=excluded.handle, state='starting', state_detail=null, "
                    "observed_at=excluded.observed_at, started_at=excluded.started_at",
                    (member["name"], self.kind, session_id, handle, int(time.time()), int(time.time())),
                )
        finally:
            conn.close()

    def _stuck(self, member: dict[str, Any], why: str, ids: dict[str, Any]) -> None:
        now = int(time.time())
        text = f"crew member {member['name']} did not reach idle or working in {self.st['start_timeout_s']}s ({why})"
        session_id = ids.get("session_id") or self._row(member).get("session_id")
        if session_id:
            ledger.mark_stuck(session_id, why, self.config)
        conn = _open(self.config)
        try:
            with conn:
                conn.execute(
                    "update crew_members set state='stuck', state_detail=?, observed_at=? where name=?", (why, now, member["name"])
                )
            cues._alert(conn, self.st, f"crew_stuck:{member['name']}", text, now)
        finally:
            conn.close()

    def _hook_state(self, session_id: str | None) -> tuple[str, str] | None:
        if not session_id:
            return None
        for row in ledger.session_states(self.config, self.st["start_timeout_s"], include_ended=True):
            if row["session_id"] == session_id:
                return row.get("state") or "registered", row.get("state_detail") or ""
        return None

    def _observe(self, member: dict[str, Any]) -> tuple[State, str | None, dict[str, Any]]:
        raise NotImplementedError

    def _inject(self, member: dict[str, Any], text: str, run_id: str | None) -> tuple[bool, str]:
        raise NotImplementedError

    def _start(self, member: dict[str, Any], profile: dict[str, Any]) -> None:
        raise NotImplementedError

    def restart(self, member: dict[str, Any], profile: dict[str, Any]) -> tuple[bool, str]:
        raise NotImplementedError


class BackgroundHost(_Host):
    """`claude --bg` sessions: a human steps in with `claude attach`. A research preview, so kept this thin."""

    kind = "bg"

    def _entry(self, member: dict[str, Any]) -> dict[str, Any] | None:
        out = _cli([self.claude, "agents", "--json", "--all"])
        if out.returncode != 0:
            raise CrewError(f"claude agents --json failed: {out.stderr.strip()[:200]}")
        try:
            entries = json.loads(out.stdout)
        except ValueError:
            raise CrewError("claude agents --json did not print JSON") from None
        name = session_name(member)
        mine = [
            entry for entry in entries if isinstance(entry, dict) and entry.get("kind") == "background" and entry.get("name") == name
        ] if isinstance(entries, list) else []
        return max(mine, key=lambda entry: entry.get("startedAt") or 0) if mine else None

    def _observe(self, member: dict[str, Any]) -> tuple[State, str | None, dict[str, Any]]:
        entry = self._entry(member)
        if entry is None:
            return "absent", "no background session", {}
        raw = str(entry.get("state"))
        state: State = BG_STATES.get(raw, "working")  # type: ignore[assignment]
        ids = {"session_id": entry.get("sessionId"), "handle": entry.get("id")}
        hook = self._hook_state(ids["session_id"])
        if state != "absent" and hook and hook[0] == "limit":
            return "limit", hook[1], ids
        detail = entry.get("waitingFor") if raw == "blocked" else None
        return state, f"{raw}: {detail}" if detail else raw, ids

    def _inject(self, member: dict[str, Any], text: str, run_id: str | None) -> tuple[bool, str]:
        session_id = self._row(member).get("session_id")
        if not session_id:
            return False, f"no session id recorded for {member['name']}"
        argv = launch_argv(self.config, member, [self.claude, "--resume", session_id, "--bg", text])
        try:
            out = _cli(argv, env=member_env(self.config, member, member["profile"]), cwd=member["cwd"])
        except subprocess.TimeoutExpired:
            raise Unconfirmed(f"claude --resume --bg timed out; {member['name']} may have the text") from None
        if out.returncode != 0:
            return False, f"claude --resume --bg refused: {(out.stderr or out.stdout).strip()[:200]}"
        return True, "resumed in the background"

    def _launch(self, member: dict[str, Any], profile: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
        argv = launch_argv(self.config, member, [self.claude, member["prompt"], "--bg", "--name", session_name(member)], profile)
        return argv, member_env(self.config, member, member["profile"])

    def _start(self, member: dict[str, Any], profile: dict[str, Any], launch: tuple[list[str], dict[str, str]] | None = None) -> None:
        argv, env = launch or self._launch(member, profile)
        out = _cli(argv, env=env, cwd=member["cwd"])
        if out.returncode != 0:
            raise CrewError(f"claude --bg failed for {member['name']}: {(out.stderr or out.stdout).strip()[:200]}")
        self._started(member, None, None)

    def restart(self, member: dict[str, Any], profile: dict[str, Any]) -> tuple[bool, str]:
        handle = self._row(member).get("handle")
        if not handle:
            return False, f"no background id recorded for {member['name']}"
        # Built before the stop, so a guard that is not ready leaves the member running and the try is counted.
        try:
            launch = self._launch(member, profile)
        except CrewError as exc:
            return False, f"not stopped, since it could not be launched again: {exc}"
        # `claude respawn` names no flags or environment it keeps, so the member is stopped and launched afresh.
        out = _cli([self.claude, "stop", handle])
        if out.returncode != 0:
            return False, f"claude stop failed: {(out.stderr or out.stdout).strip()[:200]}"
        try:
            self._start(member, profile, launch)
        except CrewError as exc:
            return False, f"stopped, then could not start again: {exc}"
        return True, "stopped and started again under its profile"


class TmuxHost(_Host):
    """An interactive claude in a tmux window, for hosts without the background supervisor or for users who want panes."""

    kind = "tmux"

    def _observe(self, member: dict[str, Any]) -> tuple[State, str | None, dict[str, Any]]:
        row = self._row(member)
        pane, session_id = row.get("handle"), row.get("session_id")
        if not pane:
            return "absent", "no window", {}
        panes = _cli(["tmux", "list-panes", "-a", "-F", "#{pane_id}"])
        if panes.returncode != 0 or pane not in panes.stdout.split():
            return "absent", "window gone", {}
        seen = screen_match(_cli(["tmux", "capture-pane", "-p", "-t", pane]).stdout)
        if seen:
            return "at_prompt", seen, {}
        hook = self._hook_state(session_id)
        if hook is None:
            return "working", "no hook event yet", {}
        return HOOK_STATES.get(hook[0], "working"), hook[1] or hook[0], {}  # type: ignore[return-value]

    def _inject(self, member: dict[str, Any], text: str, run_id: str | None) -> tuple[bool, str]:
        pane = self._row(member)["handle"]
        cleared = _cli(["tmux", "send-keys", "-t", pane, "C-u"])
        if cleared.returncode != 0:
            return False, f"tmux send-keys failed: {cleared.stderr.strip()[:200]}"
        # A newline would submit early, so the text goes in as one line; tmux confirms nothing.
        try:
            typed = _cli(["tmux", "send-keys", "-t", pane, "-l", " ".join(text.split("\n"))])
        except subprocess.TimeoutExpired:
            raise Unconfirmed(f"tmux send-keys timed out; {member['name']} may have the text") from None
        if typed.returncode != 0:
            return False, f"tmux send-keys failed: {typed.stderr.strip()[:200]}"
        try:
            entered = _cli(["tmux", "send-keys", "-t", pane, "Enter"])
        except subprocess.TimeoutExpired:
            raise Unconfirmed(f"tmux Enter timed out after the text was typed into {member['name']}") from None
        if entered.returncode != 0:
            raise Unconfirmed(f"tmux Enter failed after the text was typed into {member['name']}: {entered.stderr.strip()[:200]}")
        return True, "typed into the window; tmux gives no delivery confirmation"

    def _command(self, member: dict[str, Any], profile: dict[str, Any], argv: list[str]) -> str:
        """One shell-quoted command, so every tmux version runs it the same way, with the member's identity set."""
        home = _claude_home(self.config, {})
        identity = {
            **_identity(member, member["profile"]), **{key: os.environ[key] for key in KEPT_ENV if key in os.environ}, **home,
        }
        # A window starts from the tmux server's environment, which may be a run's or hold another Claude home.
        workbench = {key for key in os.environ if key.startswith("AGENT_WORKBENCH_")} | set(IDENTITY_ENV)
        dropped = (
            *DROPPED_ENV, *([] if home else ["CLAUDE_CONFIG_DIR"]), *sorted(workbench - set(identity) - set(KEPT_ENV)),
            *(key for key in KEPT_ENV if key not in identity),
        )
        unset = [part for key in dropped for part in ("-u", key)]
        capped = cues._memory_capped(argv, profile, self.st)
        return shlex.join(["env", *unset, *(f"{key}={value}" for key, value in identity.items()), *capped])

    def _start(self, member: dict[str, Any], profile: dict[str, Any]) -> None:
        session_id = str(uuid.uuid4())
        argv = launch_argv(
            self.config, member, [self.claude, member["prompt"], "--session-id", session_id, "--name", session_name(member)], profile
        )
        command = self._command(member, profile, argv)
        where = member["tmux_session"]
        if _cli(["tmux", "has-session", "-t", where]).returncode == 0:
            opened = ["tmux", "new-window", "-d", "-P", "-F", "#{pane_id}", "-t", f"{where}:", "-n", member["name"]]
        else:
            opened = ["tmux", "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", where, "-n", member["name"]]
        out = _cli([*opened, "-c", member["cwd"], command], env=_without_run(os.environ))
        pane = out.stdout.strip()
        if out.returncode != 0 or not pane.startswith("%"):
            raise CrewError(f"tmux could not open a window for {member['name']}: {out.stderr.strip()[:200]}")
        self._started(member, session_id, pane)

    def restart(self, member: dict[str, Any], profile: dict[str, Any]) -> tuple[bool, str]:
        """Resume the same session in the same window; only while idle, so no turn is cut off."""
        if self.state(member) != "idle":
            return False, f"{member['name']} is not idle"
        row = self._row(member)
        argv = launch_argv(self.config, member, [self.claude, "--resume", row["session_id"], "--name", session_name(member)], profile)
        out = _cli(["tmux", "respawn-pane", "-k", "-t", row["handle"], self._command(member, profile, argv)])
        if out.returncode != 0:
            return False, f"tmux respawn-pane failed: {out.stderr.strip()[:200]}"
        return True, "resumed in the same window"


def screen_match(screen: str) -> str | None:
    """The name of the first fixed pattern a captured screen shows; the screen itself goes no further."""
    return next((name for name, pattern in SCREEN_PATTERNS.items() if pattern.search(screen or "")), None)


def launch_argv(
    config: WorkbenchConfig, member: dict[str, Any], head: list[str], profile: dict[str, Any] | None = None
) -> list[str]:
    """head plus the member profile's limits, as `unattended.build_argv` sets them less the -p only ones.

    CrewError for a profile key a member launch neither applies nor lists in PRINT_ONLY, so none is dropped unseen.
    """
    guard, not_ready = cues._guard(config, head[0])
    if not_ready:
        raise CrewError(not_ready)
    profile = profile if profile is not None else _profile(config, member)
    unknown = sorted(set(profile) - set(MEMBER_APPLIED) - set(PRINT_ONLY))
    if unknown:
        raise CrewError(f"profile {member['profile']!r} sets {', '.join(unknown)}, which a crew member cannot honour")
    argv = [
        *head,
        "--permission-mode", "dontAsk",
        "--setting-sources", "user",
        "--strict-mcp-config",
        "--settings", json.dumps(guard.run_settings(profile), sort_keys=True),
    ]
    if profile.get("mcp_config"):
        argv += ["--mcp-config", *profile["mcp_config"]]
    if profile["read_only"]:
        argv += ["--tools", ",".join(sorted(guard.READ_ONLY_TOOLS | ({"WebFetch"} if guard._fetches(profile) else set())))]
    disallowed = list(profile.get("disallowed_tools", []))
    if profile["read_only"]:
        disallowed += [tool for tool in guard.WRITE_TOOLS if tool not in disallowed]
    if disallowed:
        argv += ["--disallowedTools", *disallowed]
    # Last, because the flag takes every argument up to the next option.
    argv += ["--allowedTools", *profile["allowed_tools"]]
    try:
        guard._check_argv(argv)
    except ValueError as exc:
        raise CrewError(str(exc)) from None
    return argv


def sink(config: WorkbenchConfig, member: dict[str, Any], st: dict[str, Any] | None = None) -> _Host:
    st = st or cues.require_server(config, "crew hosts")
    return (BackgroundHost if member["host"] == "bg" else TmuxHost)(config, st)


def _member(config: WorkbenchConfig, name: str) -> dict[str, Any]:
    declared, errors = members(config)
    if name not in declared:
        raise CrewError(f"no crew member {name!r} in members.json" + (f" ({'; '.join(errors)})" if errors else ""))
    return declared[name]


def _profile(config: WorkbenchConfig, member: dict[str, Any]) -> dict[str, Any]:
    guard = cues._unattended()
    if guard is None:
        raise CrewError(cues.GUARD_MISSING)
    try:
        return guard.load_profile(member["profile"], config)
    except ValueError as exc:
        raise CrewError(str(exc)) from None


# The lead's calls -------------------------------------------------------------------


def ensure(config: WorkbenchConfig | None, name: str) -> dict[str, Any]:
    """Start a member if it is absent; ok is false when it did not come up within start_timeout_s."""
    config = config or default_config()
    st = cues.require_server(config, "crew ensure")
    member = _member(config, name)
    if _paused(config, name):
        return {"member": name, "ok": False, "state": "paused"}
    host = sink(config, member, st)
    ok = host.ensure(member, _profile(config, member))
    return {"member": name, "ok": ok, "state": host._row(member).get("state")}


def wake(
    config: WorkbenchConfig | None, name: str, text: str, *, started_by: str | None = None, env: dict[str, str] | None = None
) -> dict[str, Any]:
    """Give a member text now if it is idle, else hold it in its inbox: {status: running|deferred|refused, reason}.

    The text joins the caller's chain one level deeper, under the same depth, size and repeat caps as a cue, so
    members waking members stay bounded. A run may wake only a member on its own profile.
    """
    config = config or default_config()
    st = cues.require_server(config, "crew wake")
    member = _member(config, name)
    text = plain_text(text)
    refused = refused_text(text, MESSAGE_MAX_CHARS)
    if refused:
        return {"member": name, "status": "refused", "reason": f"the text {refused}"}
    env = dict(os.environ) if env is None else env
    try:
        inbox_id, run_id, chain, held = _hold(config, member, text, env, started_by)
    except CrewError as exc:
        return {"member": name, "status": "refused", "reason": str(exc)}
    if held:
        ask_id = _file_hold(config, name, inbox_id, text, chain, run_id)
        return {"member": name, "status": "deferred", "reason": f"held for a human as ask {ask_id}", "inbox_id": inbox_id,
                "ask_id": ask_id}
    if _paused(config, name, chain):
        return {"member": name, "status": "deferred", "reason": f"{name} or chain {chain} is paused; the text waits in its inbox", "inbox_id": inbox_id}
    host = sink(config, member, st)
    state = host.state(member)
    if state == "idle":
        claimed = _claim(config, name, [inbox_id], mark="injecting")
        if not claimed:
            return {"member": name, "status": "deferred", "reason": "its hooks took the text first", "inbox_id": inbox_id}
        try:
            ok, why = _inject_claimed(config, host, member, claimed, text, run_id)
        except Unconfirmed as exc:
            return {"member": name, "status": "deferred", "reason": f"{exc}; it is not sent again", "inbox_id": inbox_id}
        if ok:
            return {"member": name, "status": "running", "reason": why, "inbox_id": inbox_id}
    else:
        why = {
            "at_prompt": f"{name} is waiting on a question or dialog, so nothing is typed into it",
            "absent": f"{name} is not running; crew ensure starts it",
        }.get(state, f"{name} is {state}")
    return {"member": name, "status": "deferred", "reason": f"{why}; the text waits in its inbox", "inbox_id": inbox_id}


def _caller(conn: Any, config: WorkbenchConfig, env: dict[str, str]) -> dict[str, Any]:
    """Who is waking: a cue run by its run key, a crew member by its declared name, or a human; CrewError otherwise.

    A member's profile is the one members.json declares and its chain the one it was last woken in; the
    environment's profile is never read, since a caller can set it.
    """
    from . import selfcue

    if env.get(cues.RUN_ENV["run_id"]):
        who = selfcue.caller(conn, env)
        return {**who, "run_id": env[cues.RUN_ENV["run_id"]]}
    name = env.get(MEMBER_ENV)
    if name:
        declared = members(config)[0]
        if name not in declared:
            raise CrewError(f"{MEMBER_ENV} names {name!r}, which is not a declared crew member")
        rows = conn.execute("select chain_id, depth from crew_members where name=?", (name,)).fetchall()
        chain, depth = (rows[0]["chain_id"], rows[0]["depth"] or 0) if rows and rows[0]["chain_id"] else (None, 0)
        if chain is None:
            # A member no chain has reached yet starts its own, kept so its later wakes share the caps.
            chain = uuid.uuid4().hex[:12]
            conn.execute(
                "insert into crew_members(name, host, chain_id, depth) values(?, '', ?, 0) on conflict(name) do update set "
                "chain_id=excluded.chain_id, depth=0",
                (name, chain),
            )
        return {"run_id": None, "profile": declared[name]["profile"], "queue_id": None, "chain_id": chain,
                "depth": depth, "created_by": f"member:{name}"}
    if env.get("AGENT_WORKBENCH_UNATTENDED") == "1":
        raise CrewError("an unattended session with no run id or crew identity may not wake a member")
    return {"run_id": None, "profile": None, "queue_id": None, "chain_id": None, "depth": None, "created_by": "human"}


def _hold(
    config: WorkbenchConfig, member: dict[str, Any], text: str, env: dict[str, str], started_by: str | None
) -> tuple[int, str | None, str, bool]:
    """Admit the text under the caller's profile and chain caps and file it in the inbox, in one write transaction.

    A cue run's row is held for an ask, as `selfcue` holds a run's cue: `selfcue._trust` makes every run an external source.
    """
    from . import selfcue

    now = int(time.time())
    conn = _open(config)
    try:
        conn.execute("begin immediate")
        who = _caller(conn, config, env)
        if who["profile"] and who["profile"] != member["profile"]:
            raise CrewError(f"a caller on profile {who['profile']!r} may not wake a member on {member['profile']!r}")
        chain, depth = selfcue._child(conn, who)
        capped = selfcue.chain_cap(conn, chain, depth, now)
        if capped:
            raise CrewError(capped)
        sent = conn.execute(
            "select count(*), sum(member=? and text=?) from inbox where chain_id=? and created_at>=?",
            (member["name"], text, chain, now - 86400),
        ).fetchall()[0]
        if sent[0] >= selfcue.CHAIN_PER_DAY:
            raise CrewError(f"chain {chain} already sent {sent[0]} crew messages in 24 hours; the limit is {selfcue.CHAIN_PER_DAY}")
        if sent[1]:
            raise CrewError(f"chain {chain} already sent this text to {member['name']}; a repeat would loop")
        held = who["run_id"] is not None and selfcue._trust(None, who) == "external"
        if held and redact(text) != text:
            raise CrewError("the text holds a shape the redactor hides, such as a header, key or token, so the ask could not "
                            "show the human what would be sent; send it without that part")
        inbox_id = conn.execute(
            "insert into inbox(member, text, from_run, started_by, created_at, chain_id, depth, delivered_at, delivered_via) "
            "values(?,?,?,?,?,?,?,?,?)",
            (member["name"], text, who["run_id"], _label(started_by), now, chain, depth, now if held else None,
             "held" if held else None),
        ).lastrowid
        conn.commit()
        return inbox_id, who["run_id"], chain, held
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _file_hold(config: WorkbenchConfig, name: str, inbox_id: int, text: str, chain: str, run_id: str | None) -> int:
    """File the ask a held row waits on, after its insert committed; with no answer the row is never delivered."""
    guard = cues._unattended()
    action = {"tool": "crew_wake", "member": name, "inbox_id": inbox_id, "text_sha256": cues._hash(text)}
    ask_id = guard.file_ask(
        f"Send crew member {name} this text from run {run_id}?\n\n{redact(text)}",
        "A cue run asked for this; whatever it read could be typing into a live session.",
        "do_not_send", guard.approval_hash(action), action=action, source="crew", run_id=run_id, chain_id=chain,
        config=config,
    )
    _update(config, "update inbox set ask_id=? where id=?", (ask_id, inbox_id))
    return ask_id


def _release_held(config: WorkbenchConfig) -> None:
    """Make a held row pending once its ask is approved, or close it as `ask_refused` once the ask settles otherwise."""
    from . import selfcue

    conn = _open(config)
    try:
        with conn:
            for row in conn.execute("select id, ask_id from inbox where delivered_via='held' and ask_id is not null").fetchall():
                approved = selfcue._approved(conn, row["ask_id"])
                if approved:
                    conn.execute("update inbox set delivered_at=null, delivered_via=null where id=?", (row["id"],))
                elif approved is False:
                    conn.execute("update inbox set delivered_via='ask_refused' where id=?", (row["id"],))
    finally:
        conn.close()


def _label(started_by: str | None) -> str | None:
    """started_by as one short printable line, since it is shown inside the delivered text."""
    kept = "".join(char for char in started_by or "" if unicodedata.category(char)[0] != "C")
    return " ".join(kept.split())[:64] or None


def _scopes(config: WorkbenchConfig) -> set[str]:
    conn = cues._read(config)
    try:
        return cues._pause_scopes(conn, config) if conn is not None else cues._file_scopes(config)
    finally:
        if conn is not None:
            conn.close()


def _paused(config: WorkbenchConfig, name: str, chain: str | None = None) -> bool:
    """Whether the kill switch covers this member: everything paused, this member, or the given chain."""
    return bool(_scopes(config) & {"all", f"member:{name}", *([f"chain:{chain}"] if chain else [])})


def start(config: WorkbenchConfig, spec: dict[str, Any], prompt: str, env: dict[str, str] | None = None) -> dict[str, Any]:
    """The start primitive for host bg or tmux: the RunSpec's member gets the prompt, started first if absent."""
    refused = {"run_id": None, "status": "refused"}
    try:
        st = cues.require_server(config, f"host {spec['host']}")
        member = _member(config, spec.get("member") or "")
    except CrewError as exc:
        return {**refused, "reason": str(exc)}
    if member["host"] != spec["host"]:
        return {**refused, "reason": f"member {member['name']} is hosted on {member['host']}, not {spec['host']}"}
    if spec.get("cwd") and os.path.realpath(Path(spec["cwd"]).expanduser()) != member["cwd"]:
        return {**refused, "reason": f"member {member['name']} works in {member['cwd']}"}
    prompt = plain_text(prompt)
    refused_prompt = refused_text(prompt, MESSAGE_MAX_CHARS)
    if refused_prompt:
        return {**refused, "reason": f"the prompt {refused_prompt}"}
    if _paused(config, member["name"]):
        return {"run_id": None, "status": "deferred", "reason": f"{member['name']} is paused; nothing was sent"}
    try:
        host = sink(config, member, st)
        # The wake's admission, caps and hold come first, so nothing is launched for a caller that may not wake it.
        result = wake(config, member["name"], prompt, started_by=spec.get("started_by"), env=env)
        if result["status"] != "deferred" or "ask_id" in result or "inbox_id" not in result or host.state(member) != "absent":
            return {"run_id": None, **result}
        if not host.ensure(member, _profile(config, member)):
            return {**refused, "reason": f"member {member['name']} did not come up and is recorded stuck; the text waits in its inbox"}
        return {"run_id": None, **result, "reason": f"{member['name']} was started; the text waits in its inbox"}
    except (CrewError, OSError, subprocess.SubprocessError) as exc:
        return {"run_id": None, "status": "deferred", "reason": f"{exc}; nothing was sent"}


def deliver(config: WorkbenchConfig | None, session_id: str | None, env: dict[str, str] | None = None, via: str = "hook") -> str:
    """For the Stop and UserPromptSubmit hooks: the calling member's pending inbox as text, marked delivered.

    session_id comes from the hook's own payload and must be the session the crew recorded for the member the
    environment names; a session id alone is not secret, so it names no one. Nothing paused is delivered.
    """
    config = config or default_config()
    if not session_id or not cues.crew_path(config).exists():
        return ""
    name = member_of(config, env, session_id)
    if name is None or _paused(config, name):
        return ""
    claimed = _claim(config, name, max_chars=TEXT_MAX_CHARS)
    if not claimed:
        return ""
    _settle(config, name, claimed, via)
    return inbox_text(name, claimed)


def _claim(
    config: WorkbenchConfig, name: str, ids: list[int] | None = None, *, mark: str = "claimed", max_chars: int | None = None
) -> list[Any]:
    """Mark pending messages, in id order, as being delivered, so a hook and the pass never both hand one over.

    Rows of a paused chain stay pending. With max_chars, rows are taken only while their delivered text fits.
    A `claimed` row left by a deliverer that died is taken again after CLAIM_STALE_S; an `injecting` one never is,
    since the session may already have it.
    """
    now = int(time.time())
    scopes = _scopes(config)
    conn = _open(config)
    try:
        conn.execute("begin immediate")
        rows: list[Any] = []
        for row in conn.execute(
            "select * from inbox where member=? and (delivered_at is null or (delivered_via='claimed' and delivered_at<?)) "
            "order by id",
            (name, now - CLAIM_STALE_S),
        ).fetchall():
            if (ids is not None and row["id"] not in ids) or f"chain:{row['chain_id']}" in scopes:
                continue
            if max_chars is not None and len(inbox_text(name, [*rows, row])) > max_chars:
                break
            rows.append(row)
        conn.executemany(
            "update inbox set delivered_at=?, delivered_via=? where id=?", [(now, mark, row["id"]) for row in rows]
        )
        conn.commit()
        return rows
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def _settle(config: WorkbenchConfig, name: str, rows: list[Any], via: str | None) -> None:
    """Finish a claim: delivered by `via`, which moves the member into the deepest message's chain; None releases it."""
    conn = _open(config)
    try:
        with conn:
            if via is None:
                conn.executemany(
                    "update inbox set delivered_at=null, delivered_via=null where id=? and delivered_via in ('claimed', 'injecting')",
                    [(row["id"],) for row in rows],
                )
                return
            conn.executemany("update inbox set delivered_via=? where id=?", [(via, row["id"]) for row in rows])
            deepest = max(rows, key=lambda row: row["depth"])
            conn.execute(
                "insert into crew_members(name, host, chain_id, depth) values(?, '', ?, ?) on conflict(name) do update set "
                "chain_id=excluded.chain_id, depth=excluded.depth",
                (name, deepest["chain_id"], deepest["depth"]),
            )
    finally:
        conn.close()


def _inject_claimed(
    config: WorkbenchConfig, host: _Host, member: dict[str, Any], rows: list[Any], text: str, run_id: str | None
) -> tuple[bool, str]:
    """Inject claimed rows: released when nothing was typed, kept `injecting` when something may have been, settled on success."""
    try:
        ok, why = host.inject(member, text, run_id=run_id)
    except Unconfirmed:
        raise
    except BaseException:
        _settle(config, member["name"], rows, None)
        raise
    if not ok:
        _settle(config, member["name"], rows, None)
        return False, why
    for attempt in range(SETTLE_TRIES):
        try:
            _settle(config, member["name"], rows, f"inject:{host.kind}")
            break
        except sqlite3.Error:
            if attempt == SETTLE_TRIES - 1:
                raise
            time.sleep(POLL_S)
    return True, why


def _unconfirmed(config: WorkbenchConfig, st: dict[str, Any], name: str) -> None:
    """Alert on messages left `injecting` past CLAIM_STALE_S: the session may have them, so they are never sent again."""
    now = int(time.time())
    conn = _open(config)
    try:
        with conn:
            stale = conn.execute(
                "update inbox set delivered_via='inject_unconfirmed' where member=? and delivered_via='injecting' and delivered_at<?",
                (name, now - CLAIM_STALE_S),
            ).rowcount
        if stale:
            cues._alert(
                conn, st, f"crew_unconfirmed:{name}",
                f"{stale} inbox message(s) for crew member {name} were injected but never confirmed; they are not sent again", now,
            )
    finally:
        conn.close()


def inbox_text(name: str, rows: list[Any]) -> str:
    lines = [f"[agent-workbench crew] {len(rows)} message(s) for {name} from the inbox:"]
    for row in rows:
        # A run's label is its own word and was never in the ask a human approved, so only the run key is shown.
        source = f"run {row['from_run']}" if row["from_run"] else row["started_by"] or "the crew"
        lines.append(f"- from {source}: {row['text']}")
    return "\n".join(lines)


# The server pass -----------------------------------------------------------------------


def tick(config: WorkbenchConfig | None = None) -> dict[str, Any]:
    """One crew pass from the server loop: observe each member, hand an idle one its inbox, restart guard_stale ones.

    A paused member is observed and nothing more. A guard_stale restart backs off from RESTART_BACKOFF_S, doubling,
    and the inbox is handed over whenever no restart is due.
    """
    config = config or default_config()
    st = cues.settings(config)
    report: dict[str, Any] = {"observed": {}, "delivered": [], "restarted": [], "started": [], "paused": [], "errors": []}
    if st["mode"] != "server":
        return report
    declared, report["errors"] = members(config)
    try:
        _release_held(config)
    except sqlite3.Error as exc:
        report["errors"].append(f"held wakes: {exc}")
    stale = {row["session_id"] for row in ledger.session_states(config) if row.get("guard_stale")}
    for name, member in declared.items():
        try:
            host = sink(config, member, st)
            state = host.state(member)
            report["observed"][name] = state
            _unconfirmed(config, st, name)
            if _paused(config, name):
                report["paused"].append(name)
                continue
            if state == "absent" and _approved_waiting(config, name):
                _start_for_approved(config, st, host, member, report)
                continue
            if state != "idle":
                continue
            if _restart(config, st, host, member, stale, report):
                continue
            _hand_inbox(config, host, member, report)
        except TimeoutError:
            raise
        except (CrewError, OSError, subprocess.SubprocessError, sqlite3.Error) as exc:
            report["errors"].append(f"{name}: {exc}")
    return report


def _approved_waiting(config: WorkbenchConfig, name: str) -> bool:
    """Whether an approved held message waits for this member outside a paused chain."""
    scopes = _scopes(config)
    rows = _rows(config, "select chain_id from inbox where member=? and delivered_at is null and ask_id is not null", (name,))
    return any(f"chain:{row['chain_id']}" not in scopes for row in rows)


def _start_for_approved(
    config: WorkbenchConfig, st: dict[str, Any], host: _Host, member: dict[str, Any], report: dict[str, Any]
) -> None:
    """Start an absent member an approved message waits for, under the restart backoff; stuck after RESTART_ALERT_TRIES.

    run_start launched nothing while the message was held, so this is the only start it gets.
    """
    row = host._row(member)
    now = int(time.time())
    name = member["name"]
    tries = row.get("restart_tries") or 0
    if tries >= RESTART_ALERT_TRIES:
        return
    if row.get("restarted_at") and now - row["restarted_at"] < RESTART_BACKOFF_S * 2 ** max(0, tries - 1):
        return
    try:
        ok, why = host.ensure(member, _profile(config, member)), "it did not come up"
    except CrewError as exc:
        ok, why = False, str(exc)
    _update(config, "update crew_members set restart_tries=?, restarted_at=? where name=?", (0 if ok else tries + 1, now, name))
    if ok:
        report["started"].append(name)
        return
    report["errors"].append(f"{name}: not started for an approved message: {why}")
    if tries + 1 >= RESTART_ALERT_TRIES:
        host._stuck(member, f"not started for an approved message after {tries + 1} tries: {why}", {})


def _restart(
    config: WorkbenchConfig, st: dict[str, Any], host: _Host, member: dict[str, Any], stale: set[str], report: dict[str, Any]
) -> bool:
    """Restart an idle guard_stale member when its backoff has passed; True when it was restarted."""
    row = host._row(member)
    now = int(time.time())
    name = member["name"]
    if row.get("session_id") not in stale:
        if row.get("restart_tries"):
            _update(config, "update crew_members set restart_tries=0, restarted_at=null where name=?", (name,))
        return False
    tries = row.get("restart_tries") or 0
    if row.get("restarted_at") and now - row["restarted_at"] < RESTART_BACKOFF_S * 2 ** max(0, tries - 1):
        return False
    ok, why = host.restart(member, _profile(config, member))
    _update(
        config, "update crew_members set restart_tries=restart_tries+1, restarted_at=?, restarts=restarts+? where name=?",
        (now, int(ok), name),
    )
    if tries + 1 >= RESTART_ALERT_TRIES:
        conn = _open(config)
        try:
            cues._alert(conn, st, f"crew_guard_stale:{name}", f"crew member {name} is still guard_stale after {tries + 1} restarts", now)
        finally:
            conn.close()
    if ok:
        report["restarted"].append(name)
    else:
        report["errors"].append(f"{name}: restart for guard_stale: {why}")
    return ok


def _hand_inbox(config: WorkbenchConfig, host: _Host, member: dict[str, Any], report: dict[str, Any]) -> None:
    claimed = _claim(config, member["name"], mark="injecting", max_chars=TEXT_MAX_CHARS)
    if not claimed:
        return
    ok, why = _inject_claimed(config, host, member, claimed, inbox_text(member["name"], claimed), None)
    if ok:
        report["delivered"].append(member["name"])
    else:
        report["errors"].append(f"{member['name']}: inbox not delivered: {why}")


def _update(config: WorkbenchConfig, query: str, params: tuple) -> None:
    conn = _open(config)
    try:
        with conn:
            conn.execute(query, params)
    finally:
        conn.close()


# Stopping runs ------------------------------------------------------------------------


def stop(
    config: WorkbenchConfig | None, run_id: str, grace_s: float = STOP_GRACE_S, env: dict[str, str] | None = None
) -> dict[str, Any]:
    """SIGTERM a running cue run's process group, SIGKILL it after grace_s, and end its item cancelled.

    A cue run or an unattended caller may stop only a run it or its chain started; a crew member only a run in
    the chain it was last woken in. A run the reaper finished during the grace is left as it ended.
    """
    from . import selfcue

    config = config or default_config()
    env = dict(os.environ) if env is None else env
    if env.get(cues.RUN_ENV["run_id"]) or (env.get("AGENT_WORKBENCH_UNATTENDED") == "1" and not env.get(MEMBER_ENV)):
        selfcue._check_owner(
            config, "select c.created_by, q.chain_id from runs r join queue q on q.id=r.queue_id join cues c on c.id=q.cue_id "
            "where r.run_key=?", run_id, f"run {run_id}", env,
        )
    conn = _open(config)
    try:
        if env.get(MEMBER_ENV) and not env.get(cues.RUN_ENV["run_id"]):
            _member_owns(conn, config, env, str(run_id))
        rows = conn.execute("select * from runs where run_key=? and status='running'", (str(run_id),)).fetchall()
        if not rows:
            raise CrewError(f"no running run {run_id}")
        run = dict(rows[0])
        signalled = bool(run["pid"]) and cues._kill_group(run["pid"], cues._marker(cues.run_base(config, rows[0])), grace_s)
        still = conn.execute("select status from runs where id=?", (run["id"],)).fetchall()[0][0]
        if still != "running":
            return {"run_id": run["run_key"], "signalled": signalled, "status": still}
        status = cues._finish(
            conn, config, cues.settings(config), run["id"], int(time.time()), status="failed",
            detail=f"killed by crew stop after {grace_s:g}s grace",
        )
        return {"run_id": run["run_key"], "signalled": signalled, "status": status}
    finally:
        conn.close()


def _member_owns(conn: Any, config: WorkbenchConfig, env: dict[str, str], run_key: str) -> None:
    """Raise CrewError unless the run's chain is the one the calling crew member was last woken in."""
    with conn:
        who = _caller(conn, config, env)
    rows = conn.execute(
        "select q.chain_id from runs r join queue q on q.id=r.queue_id where r.run_key=?", (run_key,)
    ).fetchall()
    if not rows:
        raise CrewError(f"no run {run_key}")
    if not rows[0]["chain_id"] or rows[0]["chain_id"] != who["chain_id"]:
        raise CrewError(f"run {run_key} is not in {who['created_by']}'s chain; a human can stop it with cue kill")


def shutdown(config: WorkbenchConfig | None = None, grace_s: float = SHUTDOWN_GRACE_S) -> dict[str, Any]:
    """After SIGTERM: start nothing, let running runs finish for grace_s, then stop the rest as interrupted to re-run."""
    config = config or default_config()
    st = cues.settings(config)
    deadline = time.monotonic() + grace_s
    conn = cues._open(config)
    try:
        while True:
            report: dict[str, Any] = {"reaped": [], "errors": []}
            cues._reap(conn, config, st, int(time.time()), report)
            running = conn.execute("select * from runs where status='running' and mode != 'upkeep'").fetchall()
            if not running or time.monotonic() >= deadline:
                break
            time.sleep(POLL_S)
        interrupted = []
        for run in running:
            if run["pid"]:
                cues._kill_group(run["pid"], cues._marker(cues.run_base(config, run)))
            cues._finish(conn, config, st, run["id"], int(time.time()), status="interrupted", detail=f"stopped at shutdown after {grace_s:g}s grace")
            interrupted.append(run["run_key"] or run["id"])
    finally:
        conn.close()
    return {"interrupted": interrupted}


# Read-only views and doctor -----------------------------------------------------------------


def crew_view(config: WorkbenchConfig | None = None, now: int | None = None) -> dict[str, Any]:
    """Members as the last pass saw them, with pending inbox, guard_stale and staleness, and the dispatcher heartbeat.

    Read-only: it reads crew.sqlite and the registry and runs nothing, so the bench may poll it.
    """
    config = config or default_config()
    now = int(time.time()) if now is None else now
    declared, errors = members(config)
    seen = {row["name"]: dict(row) for row in _rows(config, "select * from crew_members")}
    pending = dict(_rows(config, "select member, count(*) from inbox where delivered_at is null group by member"))
    guard_stale = {row["session_id"]: row["guard_stale"] for row in ledger.session_states(config) if row.get("guard_stale")}
    rows = []
    for name, member in declared.items():
        row = seen.get(name, {})
        observed = row.get("observed_at")
        rows.append({
            "name": name, "role": member["role"], "host": member["host"], "state": row.get("state"),
            "state_detail": row.get("state_detail"), "observed_at": observed,
            "stale": observed is None or now - observed > STALE_S, "inbox": pending.get(name, 0),
            "guard_stale": guard_stale.get(row.get("session_id")), "restarts": row.get("restarts", 0),
        })
    return {"members": rows, "dispatcher": _heartbeat(config, now), "errors": errors}


def _heartbeat(config: WorkbenchConfig, now: int) -> dict[str, Any] | None:
    conn = cues._read(config)
    if conn is None:
        return None
    try:
        if not conn.execute("select 1 from sqlite_master where name='heartbeat'").fetchall():
            return None
        beat = conn.execute("select pid, at, mode from heartbeat where id=1").fetchall()
    finally:
        conn.close()
    if not beat:
        return None
    age = now - beat[0]["at"]
    return {"pid": beat[0]["pid"], "at": beat[0]["at"], "mode": beat[0]["mode"], "age_s": age, "stale": age > STALE_S}


def doctor(config: WorkbenchConfig | None = None, system: str | None = None) -> list[str]:
    """Server-mode problems for doctor: a claude too old for the wake path, and on Linux no linger."""
    config = config or default_config()
    st = cues.settings(config)
    if st["mode"] != "server":
        return []
    problems = []
    try:
        out = _cli([_claude(st), "--version"])
        found = re.search(r"(\d+)\.(\d+)\.(\d+)", out.stdout)
    except (OSError, subprocess.SubprocessError) as exc:
        out, found = None, None
        problems.append(f"cannot run claude --version: {exc}")
    wanted = ".".join(map(str, MIN_CLAUDE))
    if out is not None and not found:
        problems.append(f"claude --version printed no version; crew hosts need {wanted} or later")
    elif found and tuple(map(int, found.groups())) < MIN_CLAUDE:
        problems.append(f"claude {found.group(0)} is older than {wanted}, which the background wake path needs")
    if (system or sys.platform) in ("Linux", "linux"):
        user = os.environ.get("USER") or str(os.getuid())
        try:
            linger = _cli(["loginctl", "show-user", user, "-p", "Linger"]).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            linger = f"unknown ({exc})"
        if linger != "Linger=yes":
            problems.append(f"linger is off ({linger or 'no answer'}), so the crew's user units stop at logout")
    for name, member in members(config)[0].items():
        if member["role"] == "lead":
            problems += _lead_problems(config, name, member)
    return problems


def _lead_problems(config: WorkbenchConfig, name: str, member: dict[str, Any]) -> list[str]:
    """A lead wakes members through the workbench MCP's run_start, since its sandbox denies writes to the state folder."""
    try:
        profile = _profile(config, member)
    except CrewError as exc:
        return [f"lead {name}: {exc}"]
    workbench = r"mcp__agent[-_]workbench(__(run_start|\*))?"
    wakes = any(re.fullmatch(workbench, tool) for tool in profile["allowed_tools"])
    denied = any(tool == "mcp__*" or re.fullmatch(workbench, tool) for tool in profile.get("disallowed_tools", []))
    if profile.get("mcp_config") and wakes and not denied:
        return []
    return [f"lead {name} runs on profile {member['profile']!r}, which has no workbench MCP server with run_start allowed, "
            "so it cannot wake a member"]
