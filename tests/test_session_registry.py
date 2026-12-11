from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_workbench import ledger
from agent_workbench.config import WorkbenchConfig

REPO = Path(__file__).resolve().parents[1]
SID = "abc123"
TRANSCRIPT = "/home/user/.claude/projects/p/00893aaf-19fa-41d2-8238-13269b9b3ca0.jsonl"

# Payloads as the Claude Code hooks reference shows them (code.claude.com/docs/en/hooks), one per state change.
SESSION_START = {
    "session_id": SID, "transcript_path": TRANSCRIPT, "cwd": "/home/user/my-project",
    "hook_event_name": "SessionStart", "source": "startup", "model": "claude-opus-5",
}
PERMISSION_REQUEST = {
    "session_id": SID, "transcript_path": TRANSCRIPT, "cwd": "/home/user/my-project", "permission_mode": "default",
    "hook_event_name": "PermissionRequest", "tool_name": "Bash",
    "tool_input": {"command": "rm -rf node_modules", "description": "Remove node_modules directory"},
}
STOP_FAILURE = {
    "session_id": SID, "transcript_path": TRANSCRIPT, "cwd": "/home/user/my-project", "hook_event_name": "StopFailure",
    "error": "rate_limit", "error_details": "429 Too Many Requests", "last_assistant_message": "API Error: Rate limit reached",
}
SESSION_END = {
    "session_id": SID, "transcript_path": TRANSCRIPT, "cwd": "/home/user/my-project",
    "hook_event_name": "SessionEnd", "reason": "other",
}


def _event(name: str, **fields) -> dict:
    return {"session_id": SID, "transcript_path": TRANSCRIPT, "cwd": "/home/user/my-project", "hook_event_name": name, **fields}


def _row(config: WorkbenchConfig, session_id: str = SID) -> dict:
    conn = sqlite3.connect(ledger.ledger_path(config))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("select * from sessions where session_id=?", (session_id,)).fetchone()
        return dict(row) if row else {}
    finally:
        conn.close()


def _sql(config: WorkbenchConfig, query: str, params: tuple = ()) -> list[tuple]:
    conn = sqlite3.connect(ledger.ledger_path(config))
    try:
        with conn:
            return conn.execute(query, params).fetchall()
    finally:
        conn.close()


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


class RegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = WorkbenchConfig(workbench_home=Path(self.tmp.name) / "state")
        env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_WORKBENCH_") and k not in ("TMUX", "CLAUDE_CONFIG_DIR")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def register(self, payload: dict | None = None, pid: int | None = None) -> dict:
        return ledger.register_session(SID, self.tmp.name, self.config, payload=payload or SESSION_START, pid=pid)

    def test_an_old_ledger_gains_the_columns_and_keeps_its_rows(self) -> None:
        self.config.workbench_home.mkdir()
        conn = sqlite3.connect(ledger.ledger_path(self.config))
        with conn:
            conn.execute(ledger.SESSIONS_SCHEMA)
            conn.execute("insert into sessions values('old1', '/r', 'main', ?)", (ledger._stamp(time.time() - 3600),))
        conn.close()
        self.register()
        self.assertEqual(_row(self.config, "old1")["branch"], "main")
        columns = {row[1] for row in _sql(self.config, "pragma table_info(sessions)")}
        self.assertLessEqual(set(ledger.SESSION_COLUMNS), columns)
        self.assertEqual(_sql(self.config, "pragma journal_mode")[0][0], "wal")

    def test_session_start_records_model_transcript_pid_and_account(self) -> None:
        row = self.register(pid=os.getpid())
        self.assertEqual(row["model"], "claude-opus-5")
        self.assertEqual(row["transcript_path"], TRANSCRIPT)
        self.assertEqual(row["pid"], os.getpid())
        self.assertEqual(row["account"], "default")
        self.assertEqual(row["state"], "registered")
        self.assertIsNone(row["started_by"])

    def test_a_start_without_a_model_keeps_the_one_recorded(self) -> None:
        self.register()
        row = self.register({k: v for k, v in SESSION_START.items() if k != "model"} | {"source": "clear"})
        self.assertEqual(row["model"], "claude-opus-5")
        self.assertIsNone(ledger.register_session("fresh1", self.tmp.name, self.config, payload={"source": "startup"})["model"])

    def test_launch_environment_and_config_dir_fill_crew_columns(self) -> None:
        env = {
            "AGENT_WORKBENCH_CREW": "docs", "AGENT_WORKBENCH_ROLE": "member", "AGENT_WORKBENCH_STARTED_BY": "cue:nightly",
            "AGENT_WORKBENCH_RUN_ID": "run-7", "TMUX": "/tmp/tmux-1/default,1,0", "CLAUDE_CONFIG_DIR": "/home/user/.claude-work",
        }
        with mock.patch.dict(os.environ, env):
            row = self.register()
        self.assertEqual(
            (row["crew"], row["role"], row["started_by"], row["run_id"], row["host_kind"], row["account"]),
            ("docs", "member", "cue:nightly", "run-7", "tmux", "claude-work"),
        )

    def test_hook_events_move_the_state(self) -> None:
        self.register()
        steps = [
            (_event("UserPromptSubmit", prompt="hi"), "working", None),
            (PERMISSION_REQUEST, "at_prompt", "permission: Bash"),
            (_event("PreToolUse", tool_name="AskUserQuestion", tool_input={}), "at_prompt", "question"),
            (_event("PostToolUse", tool_name="AskUserQuestion", tool_input={}), "working", None),
            (_event("Notification", notification_type="elicitation_dialog", message="m"), "at_prompt", "elicitation"),
            (_event("Notification", notification_type="idle_prompt", message="m"), "idle", None),
            (_event("StopFailure", error="server_error"), "failed", "server_error"),
            (_event("Stop", stop_hook_active=False, effort={"level": "high"}), "idle", None),
        ]
        for payload, state, detail in steps:
            ledger.session_event(payload, self.config)
            row = _row(self.config)
            self.assertEqual((row["state"], row["state_detail"]), (state, detail), payload["hook_event_name"])
        self.assertIsNotNone(row["last_pass_at"])
        self.assertEqual(row["effort"], "high")
        self.assertEqual(row["permission_mode"], "default")

    def test_events_that_carry_no_state_change_nothing(self) -> None:
        self.register()
        for payload in (_event("Notification", notification_type="auth_success"), _event("PreToolUse", tool_name="Bash")):
            self.assertIsNone(ledger.session_event(payload, self.config))
        self.assertEqual(_row(self.config)["state"], "registered")
        self.assertIsNone(ledger.session_event({**SESSION_END, "session_id": "a b"}, self.config))

    def test_session_end_records_reason_and_a_late_event_does_not_revive_it(self) -> None:
        self.register()
        ledger.session_event(SESSION_END, self.config)
        ledger.session_event(_event("Notification", notification_type="idle_prompt"), self.config)
        row = _row(self.config)
        self.assertEqual((row["state"], row["end_reason"]), ("ended", "other"))
        self.assertIsNotNone(row["ended_at"])
        self.assertEqual(self.register({**SESSION_START, "source": "resume"})["state"], "registered")

    def test_compact_leaves_the_state_alone(self) -> None:
        self.register()
        ledger.session_event(_event("UserPromptSubmit"), self.config)
        self.assertEqual(self.register({**SESSION_START, "source": "compact"})["state"], "working")

    def test_an_event_before_any_start_creates_the_row(self) -> None:
        ledger.session_event(_event("UserPromptSubmit"), self.config)
        self.assertEqual(_row(self.config)["state"], "working")

    def test_events_are_kept_as_history(self) -> None:
        self.register()
        ledger.session_event(PERMISSION_REQUEST, self.config)
        events = _sql(self.config, "select event, detail from session_events order by rowid")
        self.assertEqual(events, [("SessionStart", "registered: startup"), ("PermissionRequest", "at_prompt: permission: Bash")])

    def test_rate_limit_without_a_known_reset_holds_for_the_retry_window(self) -> None:
        self.register()
        before = time.time()
        ledger.session_event(STOP_FAILURE, self.config)
        row = _row(self.config)
        self.assertEqual((row["state"], row["state_detail"]), ("limit", "rate_limit"))
        held = ledger._epoch(ledger.limit_until(self.config))
        self.assertAlmostEqual(held, before + ledger.LIMIT_RETRY_SECONDS, delta=5)

    def test_rate_limit_uses_the_reset_of_a_window_seen_at_100(self) -> None:
        self.register()
        reset = int(time.time()) + 3600
        ledger.record_usage({"session_id": SID, "rate_limits": {"five_hour": {"used_percentage": 100, "resets_at": reset}}}, self.config)
        _sql(self.config, "update sessions set limit_until=null")
        ledger.session_event(STOP_FAILURE, self.config)
        self.assertEqual(ledger.limit_until(self.config), ledger._stamp(reset))

    def test_a_snapshot_at_100_sets_limit_until_and_below_does_not(self) -> None:
        reset = int(time.time()) + 7200
        below = {"five_hour": {"used_percentage": 99.5, "resets_at": reset}, "seven_day": {"used_percentage": 40, "resets_at": reset + 1}}
        self.assertEqual(ledger.record_usage({"session_id": "s1", "rate_limits": below}, self.config)["recorded"], 2)
        self.assertIsNone(ledger.limit_until(self.config))
        at_limit = {"five_hour": {"used_percentage": 100, "resets_at": reset}}
        ledger.record_usage({"session_id": "s2", "rate_limits": at_limit}, self.config)
        self.assertEqual(ledger.limit_until(self.config), ledger._stamp(reset))
        self.assertEqual(ledger.limit_until(self.config, account="default"), ledger._stamp(reset))
        self.assertIsNone(ledger.limit_until(self.config, account="other"))

    def test_a_snapshot_crossing_100_within_the_minute_is_kept(self) -> None:
        reset = int(time.time()) + 3 * 3600
        window = lambda used: {"session_id": SID, "rate_limits": {"five_hour": {"used_percentage": used, "resets_at": reset}}}
        self.assertEqual(ledger.record_usage(window(97), self.config)["recorded"], 1)
        self.assertEqual(ledger.record_usage(window(100), self.config)["limit_until"], ledger._stamp(reset))
        self.assertEqual(ledger.limit_until(self.config), ledger._stamp(reset))

    def test_a_moved_reset_within_the_minute_is_kept(self) -> None:
        reset = int(time.time()) + 3600
        payload = lambda at: {"session_id": SID, "rate_limits": {"five_hour": {"used_percentage": 5, "resets_at": at}}}
        ledger.record_usage(payload(reset), self.config)
        self.assertEqual(ledger.record_usage(payload(reset + 18000), self.config)["recorded"], 1)

    def test_rate_limit_uses_the_latest_reset_even_from_a_throttled_reading(self) -> None:
        self.register()
        reset = int(time.time()) + 3 * 3600
        base = {"seven_day": {"used_percentage": 40, "resets_at": reset + 86400}}
        ledger.record_usage({"session_id": SID, "rate_limits": {**base, "five_hour": {"used_percentage": 90, "resets_at": reset}}}, self.config)
        throttled = {**base, "five_hour": {"used_percentage": 99, "resets_at": reset}}
        self.assertTrue(ledger.record_usage({"session_id": SID, "rate_limits": throttled}, self.config)["throttled"])
        self.assertEqual(_sql(self.config, "select used_percentage from usage_latest where window='five_hour'"), [(99.0,)])
        ledger.session_event(STOP_FAILURE, self.config)
        self.assertEqual(ledger.limit_until(self.config), ledger._stamp(reset))

    def test_a_limit_already_past_is_not_held(self) -> None:
        self.register()
        _sql(self.config, "update sessions set limit_until=?", (ledger._stamp(time.time() - 60),))
        self.assertIsNone(ledger.limit_until(self.config))

    def test_snapshots_are_kept_at_most_once_a_minute_per_session(self) -> None:
        payload = {"session_id": SID, "rate_limits": {"five_hour": {"used_percentage": 10, "resets_at": int(time.time()) + 60}}}
        self.assertEqual(ledger.record_usage(payload, self.config)["recorded"], 1)
        self.assertEqual(ledger.record_usage(payload, self.config), {"recorded": 0, "throttled": True})
        self.assertEqual(ledger.record_usage({"session_id": SID}, self.config), {"recorded": 0})
        self.assertEqual(len(_sql(self.config, "select * from usage_snapshots")), 1)

    def test_a_session_whose_process_died_reads_as_lost_and_is_ended_by_the_next_write(self) -> None:
        self.register(pid=_dead_pid())
        _sql(self.config, "update sessions set state='working'")
        (state,) = ledger.session_states(self.config, include_ended=True)
        self.assertEqual((state["state"], state["end_reason"], state["alive"]), ("ended", "lost", False))
        self.assertEqual(ledger.session_states(self.config), [])
        self.assertEqual(_row(self.config)["state"], "working", "session_states must not write")
        ledger.register_session("other1", self.tmp.name, self.config)
        self.assertEqual((_row(self.config)["state"], _row(self.config)["end_reason"]), ("ended", "lost"))

    def test_a_launched_session_with_no_first_event_is_stuck(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_WORKBENCH_STARTED_BY": "cue:nightly"}):
            self.register({**SESSION_START, "transcript_path": str(Path(self.tmp.name) / "t.jsonl")})
        ledger.register_session("human1", self.tmp.name, self.config, payload={"source": "startup"})
        old = ledger._stamp(time.time() - 120)
        _sql(self.config, "update sessions set state_at=?", (old,))
        states = {row["session_id"]: row["state"] for row in ledger.session_states(self.config)}
        self.assertEqual(states, {SID: "stuck", "human1": "registered"})
        self.assertEqual(ledger.session_states(self.config, start_timeout_s=600)[0]["state"], "registered")
        ledger.session_event(_event("Notification", notification_type="auth_success"), self.config)
        self.assertEqual(_row(self.config)["state"], "registered", "an event with no state does not reap")
        ledger.register_session("other1", self.tmp.name, self.config)
        self.assertEqual((_row(self.config)["state"], _row(self.config)["state_detail"]), ("stuck", "no first event"))

    def test_a_transcript_written_since_the_start_is_not_stuck(self) -> None:
        transcript = Path(self.tmp.name) / "t.jsonl"
        with mock.patch.dict(os.environ, {"AGENT_WORKBENCH_STARTED_BY": "cue:nightly"}):
            self.register({**SESSION_START, "transcript_path": str(transcript)})
        _sql(self.config, "update sessions set state_at=?", (ledger._stamp(time.time() - 120),))
        transcript.write_text("{}\n")
        self.assertEqual(ledger.session_states(self.config)[0]["state"], "registered")

    def test_mark_stuck_is_for_a_sign_in_screen(self) -> None:
        self.register()
        self.assertTrue(ledger.mark_stuck(SID, "sign-in prompt", self.config))
        self.assertEqual(ledger.session_states(self.config)[0]["state_detail"], "sign-in prompt")

    def test_gc_deletes_only_ended_rows_older_than_a_week(self) -> None:
        week_ago = ledger._stamp(time.time() - ledger.HISTORY_SECONDS - 60)
        for session_id in ("ended_old", "ended_new", "open_old"):
            ledger.register_session(session_id, self.tmp.name, self.config)
        _sql(self.config, "update sessions set state='ended', ended_at=? where session_id='ended_old'", (week_ago,))
        _sql(self.config, "update sessions set state='ended', ended_at=? where session_id='ended_new'", (ledger._stamp(time.time()),))
        _sql(self.config, "update sessions set started_at=?, state_at=?, pid=? where session_id='open_old'", (week_ago, week_ago, os.getpid()))
        _sql(self.config, "update session_events set at=? where session_id='ended_new'", (week_ago,))
        ledger.register_session("trigger", self.tmp.name, self.config)
        left = {row[0] for row in _sql(self.config, "select session_id from sessions")}
        self.assertEqual(left, {"ended_new", "open_old", "trigger"})
        events = {row[0] for row in _sql(self.config, "select session_id from session_events")}
        self.assertNotIn("ended_new", events)
        self.assertIn("open_old", events)

    def test_a_row_from_before_the_registry_ends_as_stale_after_a_week_and_is_collected(self) -> None:
        self.config.workbench_home.mkdir()
        conn = sqlite3.connect(ledger.ledger_path(self.config))
        with conn:
            conn.execute(ledger.SESSIONS_SCHEMA)
            conn.execute("insert into sessions values('legacy', '/r', 'main', ?)", (ledger._stamp(time.time() - ledger.HISTORY_SECONDS - 60),))
            conn.execute("insert into sessions values('recent', '/r', 'main', ?)", (ledger._stamp(time.time() - 60),))
        conn.close()
        self.assertEqual([row["session_id"] for row in ledger.session_states(self.config)], ["recent"])
        stale = [row for row in ledger.session_states(self.config, include_ended=True) if row["session_id"] == "legacy"]
        self.assertEqual((stale[0]["state"], stale[0]["end_reason"]), ("ended", "stale"))
        ledger.register_session("trigger", self.tmp.name, self.config)
        self.assertEqual({row[0] for row in _sql(self.config, "select session_id from sessions")}, {"recent", "trigger"})

    def test_a_new_session_in_the_same_process_supersedes_the_open_one(self) -> None:
        self.register(pid=os.getpid())
        ledger.register_session("cleared1", self.tmp.name, self.config, payload={"source": "clear"}, pid=os.getpid())
        old = _row(self.config)
        self.assertEqual((old["state"], old["end_reason"]), ("ended", "superseded"))
        self.assertEqual(_row(self.config, "cleared1")["state"], "registered")
        self.register({**SESSION_START, "source": "compact"}, pid=os.getpid())
        self.assertEqual(_row(self.config, "cleared1")["state"], "ended")
        self.assertEqual([row["session_id"] for row in ledger.session_states(self.config)], [])

    def test_a_held_reader_does_not_lose_the_registration_to_the_wal_switch(self) -> None:
        self.config.workbench_home.mkdir()
        reader = sqlite3.connect(ledger.ledger_path(self.config), check_same_thread=False)
        with reader:
            reader.execute("create table filler(x)")
            reader.executemany("insert into filler values(?)", [(i,) for i in range(10)])
        cursor = reader.execute("select * from filler")
        cursor.fetchone()
        # Held past the 5 s busy timeout a WAL switch alone would spend, released before the write gives up.
        release = threading.Timer(5.5, lambda: (cursor.close(), reader.close()))
        release.start()
        self.addCleanup(release.cancel)
        self.assertEqual(self.register()["session_id"], SID)
        self.assertEqual(_sql(self.config, "pragma journal_mode")[0][0], "delete")
        ledger.register_session("next1", self.tmp.name, self.config)
        self.assertEqual(_sql(self.config, "pragma journal_mode")[0][0], "wal")

    def test_session_states_hides_ended_rows_unless_asked(self) -> None:
        self.register()
        ledger.session_event(SESSION_END, self.config)
        self.assertEqual(ledger.session_states(self.config), [])
        self.assertEqual(ledger.session_states(self.config, include_ended=True)[0]["state"], "ended")

    def test_reads_on_a_missing_or_old_ledger(self) -> None:
        self.assertEqual(ledger.session_states(self.config), [])
        self.assertIsNone(ledger.limit_until(self.config))
        ledger.record_health_run(1, [{"check": "c", "count": 0, "sample_ids": []}], self.config)
        self.assertEqual(ledger.session_states(self.config), [])
        conn = sqlite3.connect(ledger.ledger_path(self.config))
        with conn:
            conn.execute(ledger.SESSIONS_SCHEMA)
        conn.close()
        self.assertIsNone(ledger.limit_until(self.config))

    def test_session_pid_skips_a_shell_between_claude_and_the_hook(self) -> None:
        shell = subprocess.Popen(["bash", "-c", "sleep 5; :"])
        self.addCleanup(shell.wait)
        self.addCleanup(shell.kill)
        time.sleep(0.2)
        self.assertEqual(ledger._session_pid(shell.pid), os.getpid())
        self.assertEqual(ledger._session_pid(os.getpid()), os.getpid())


class CliReplayTests(unittest.TestCase):
    """The hooks reference's example payloads, piped through the CLI as the crew hook pipes them."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = Path(self.tmp.name) / "state"
        self.config = WorkbenchConfig(workbench_home=self.state)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_WORKBENCH_")}
        self.env["AGENT_WORKBENCH_STATE_DIR"] = str(self.state)

    def cli(self, *args: str, payload: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(REPO / "run_cli.py"), *args],
            input=json.dumps(payload) if payload is not None else "", capture_output=True, text=True, env=self.env, timeout=60,
        )

    def test_replayed_payloads_produce_the_expected_rows(self) -> None:
        out = self.cli("session-register", SID, "--cwd", self.tmp.name, "--pid", str(os.getpid()), "--stdin", payload=SESSION_START)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual((_row(self.config)["model"], _row(self.config)["state"]), ("claude-opus-5", "registered"))
        for payload, state in ((PERMISSION_REQUEST, "at_prompt"), (STOP_FAILURE, "limit"), (SESSION_END, "ended")):
            out = self.cli("session-event", payload=payload)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(_row(self.config)["state"], state)
        row = _row(self.config)
        self.assertEqual((row["end_reason"], row["pid"]), ("other", os.getpid()))
        self.assertIsNotNone(row["limit_until"])

    def test_crew_status_lists_sessions_with_their_state(self) -> None:
        self.cli("session-register", SID, "--cwd", self.tmp.name, "--stdin", payload=SESSION_START)
        self.cli("session-event", payload=PERMISSION_REQUEST)
        out = self.cli("crew", "status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("abc123  at_prompt (permission: Bash)", out.stdout)
        report = json.loads(self.cli("crew", "status", "--json").stdout)
        self.assertEqual(report["sessions"][0]["state"], "at_prompt")
        self.assertIsNone(report["limit_until"])

    def test_crew_status_is_an_mcp_tool(self) -> None:
        from agent_workbench import mcp_server

        self.assertIn("crew_status", mcp_server.TOOLS)
        self.assertTrue(mcp_server.TOOLS["crew_status"]["description"].startswith("Read-only."))


class CrewHookScriptTests(unittest.TestCase):
    """Runs the real scripts from a copy of the workbench."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.workbench = root / "workbench"
        shutil.copytree(REPO / "agent_workbench", self.workbench / "agent_workbench")
        shutil.copytree(REPO / "harness" / "hooks", self.workbench / "harness" / "hooks")
        shutil.copy(REPO / "run_cli.py", self.workbench / "run_cli.py")
        self.state = root / "state"
        self.state.mkdir()
        self.config = WorkbenchConfig(workbench_home=self.state)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_WORKBENCH_")}
        self.env["AGENT_WORKBENCH_STATE_DIR"] = str(self.state)

    def run_script(self, name: str, payload: dict, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(self.workbench / "harness" / "hooks" / name), *args],
            input=json.dumps(payload), capture_output=True, text=True, env=self.env, cwd=self.tmp.name, timeout=60,
        )

    def test_state_hook_records_and_prints_nothing(self) -> None:
        out = self.run_script("session-state.sh", PERMISSION_REQUEST)
        self.assertEqual((out.returncode, out.stdout), (0, ""))
        self.assertEqual(_row(self.config)["state"], "at_prompt")

    def test_state_hook_logs_a_failure_and_still_exits_0(self) -> None:
        (self.workbench / "agent_workbench" / "ledger.py").write_text("raise RuntimeError('broken ledger')\n")
        out = self.run_script("session-state.sh", PERMISSION_REQUEST)
        self.assertEqual((out.returncode, out.stdout), (0, ""))
        self.assertIn("broken ledger", (self.state / "hook-errors.log").read_text())

    def test_status_line_wrapper_records_usage_then_runs_the_wrapped_command(self) -> None:
        payload = {"session_id": SID, "rate_limits": {"five_hour": {"used_percentage": 23.5, "resets_at": int(time.time()) + 60}}}
        out = self.run_script("statusline-usage.sh", payload, "cat")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), payload)
        self.assertEqual(_sql(self.config, "select window, used_percentage from usage_snapshots"), [("five_hour", 23.5)])

    def test_status_line_wrapper_without_rate_limits_records_nothing(self) -> None:
        out = self.run_script("statusline-usage.sh", {"session_id": SID, "model": {"id": "m"}}, "printf hi")
        self.assertEqual(out.stdout, "hi")
        self.assertFalse((self.state / "ledger.sqlite").exists())

    def test_session_start_registers_into_a_state_dir_that_does_not_exist_yet(self) -> None:
        fresh = Path(self.tmp.name) / "fresh-state"
        self.env["AGENT_WORKBENCH_STATE_DIR"] = str(fresh)
        out = self.run_script("session-start.sh", {"session_id": SID, "source": "startup"})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(_row(WorkbenchConfig(workbench_home=fresh))["state"], "registered")

    def test_session_start_records_the_hook_parent_and_model(self) -> None:
        out = self.run_script("session-start.sh", SESSION_START)
        self.assertEqual(out.returncode, 0, out.stderr)
        row = _row(self.config)
        self.assertEqual((row["model"], row["pid"]), ("claude-opus-5", os.getpid()))


if __name__ == "__main__":
    unittest.main()
