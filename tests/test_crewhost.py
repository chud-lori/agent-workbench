from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from unittest import mock

from agent_workbench import crewhost, cues, ledger, selfcue
from test_cues import REPO, CueTestCase

SECRET_SCREEN = "SCREEN-ONLY-7f3a"

# Stands in for the claude CLI: `agents --json --all` prints the agents in state.json; anything else is logged.
STUB_CLAUDE = r'''
import json, os, sys, time, uuid
state_path = os.environ["STUB_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
if args == ["--version"]:
    print(state.get("version", "2.1.341 (Claude Code)"))
    sys.exit(0)
if args[:1] == ["agents"]:
    print(json.dumps(state["agents"]))
    sys.exit(0)
env = {k: v for k, v in os.environ.items() if k.startswith("AGENT_WORKBENCH_")}
with open(state["log"], "a") as handle:
    handle.write(json.dumps({"argv": args, "env": env, "cwd": os.getcwd()}) + "\n")
if "--bg" in args and "--resume" not in args:
    state["agents"].append({"id": "b%d" % len(state["agents"]), "kind": "background", "name": args[args.index("--name") + 1],
                            "sessionId": str(uuid.uuid4()), "state": state.get("start_state", "working"), "startedAt": int(time.time())})
    json.dump(state, open(state_path, "w"))
'''

# Stands in for tmux: logs every call, opens pane %1, and shows state.json's screen on capture-pane.
STUB_TMUX = r'''
import json, os, sys
state_path = os.environ["STUB_STATE"]
state = json.load(open(state_path))
args = sys.argv[1:]
with open(state["tmux_log"], "a") as handle:
    handle.write(json.dumps(args) + "\n")
if args[0] == "has-session":
    sys.exit(0 if state.get("panes") else 1)
if args[0] in ("new-session", "new-window"):
    state["panes"] = ["%1"]
    json.dump(state, open(state_path, "w"))
    print("%1")
elif args[0] == "list-panes":
    print("\n".join(state.get("panes", [])))
    sys.exit(0 if state.get("panes") else 1)
elif args[0] == "capture-pane":
    print(state.get("screen", ""))
'''


class CrewCase(CueTestCase):
    def setUp(self) -> None:
        super().setUp()
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        for name, body in (("claude", STUB_CLAUDE), ("tmux", STUB_TMUX)):
            path = bin_dir / name
            path.write_text(f"#!{sys.executable}\n{body}")
            path.chmod(0o755)
        self.claude_bin = bin_dir / "claude"
        self.state_file = self.root / "stub-state.json"
        self.log = self.root / "claude-calls.jsonl"
        self.tmux_log = self.root / "tmux-calls.jsonl"
        self.stub_state({"agents": [], "log": str(self.log), "tmux_log": str(self.tmux_log)})
        env = mock.patch.dict(os.environ, {"STUB_STATE": str(self.state_file), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)
        poll = mock.patch.object(crewhost, "POLL_S", 0.01)
        poll.start()
        self.addCleanup(poll.stop)
        self.server()
        self.write("members.json", {"crew": "crew", "members": [
            {"name": "lead", "role": "lead", "host": "bg", "cwd": str(self.target)},
            {"name": "dev", "host": "tmux", "cwd": str(self.target)},
        ]})

    def server(self, **extra) -> None:
        self.write("dispatcher.json", {"mode": "server", "claude": str(self.claude_bin), "start_timeout_s": 1, **extra})

    def stub_state(self, data: dict | None = None, **changes) -> dict:
        state = data if data is not None else json.loads(self.state_file.read_text())
        state.update(changes)
        self.state_file.write_text(json.dumps(state))
        return state

    def agent(self, state: str, name: str = "aw-crew-lead") -> str:
        session_id = str(uuid.uuid4())
        self.stub_state(agents=[{"id": "b1", "kind": "background", "name": name, "sessionId": session_id, "state": state,
                                 "startedAt": 1}])
        return session_id

    def calls(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def tmux_calls(self) -> list[list[str]]:
        return [json.loads(line) for line in self.tmux_log.read_text().splitlines()] if self.tmux_log.exists() else []

    def inbox(self) -> list[sqlite3.Row]:
        if not cues.crew_path(self.config).exists() or not self.sql("select 1 from sqlite_master where name='inbox'"):
            return []
        return self.sql("select * from inbox order by id")


class LocalModeTests(CrewCase):
    def test_every_crew_host_entry_point_says_server_mode_only_in_local_mode(self) -> None:
        self.write("dispatcher.json", {"mode": "local"})
        for call in (lambda: crewhost.ensure(self.config, "lead"), lambda: crewhost.wake(self.config, "lead", "look at the build")):
            with self.assertRaisesRegex(cues.CueError, "server mode only"):
                call()
        for host in ("bg", "tmux"):
            result = selfcue.start(self.config, {"cwd": str(self.target), "prompt": "do it", "host": host, "member": "lead"}, env={})
            self.assertEqual(result["status"], "refused")
            self.assertIn("server mode only", result["reason"])
        self.assertEqual(self.calls(), [])
        self.assertFalse(cues.crew_path(self.config).exists())

    def test_the_server_pass_does_nothing_in_local_mode(self) -> None:
        self.write("dispatcher.json", {"mode": "local"})
        self.assertEqual(crewhost.tick(self.config), {"observed": {}, "delivered": [], "restarted": [], "errors": []})


class BackgroundTests(CrewCase):
    def test_wake_on_a_blocked_session_is_deferred_and_held_in_the_inbox(self) -> None:
        self.agent("blocked")
        result = crewhost.wake(self.config, "lead", "review the open diff", env={})
        self.assertEqual(result["status"], "deferred")
        self.assertIn("waiting on a question", result["reason"])
        self.assertEqual([call for call in self.calls() if "--resume" in call["argv"]], [])
        self.assertEqual([row["text"] for row in self.inbox()], ["review the open diff"])

    def test_inject_is_only_called_when_the_member_is_idle(self) -> None:
        for state in ("working", "blocked", "stopped", "failed", "something-new"):
            self.agent(state)
            self.assertEqual(crewhost.wake(self.config, "lead", "next task please", env={})["status"], "deferred", state)
        self.assertEqual(self.calls(), [])
        session_id = self.agent("done")
        result = crewhost.wake(self.config, "lead", "next task please", env={"AGENT_WORKBENCH_RUN_ID": "run-key-1"})
        self.assertEqual(result["status"], "running")
        (call,) = self.calls()
        self.assertEqual(call["argv"], ["--resume", session_id, "--bg", "next task please"])
        self.assertEqual(call["env"]["AGENT_WORKBENCH_MEMBER"], "lead")
        self.assertNotIn("AGENT_WORKBENCH_RUN_ID", call["env"])

    def test_the_sink_itself_refuses_to_inject_into_a_member_that_is_not_idle(self) -> None:
        member = crewhost.members(self.config)[0]["lead"]
        host = crewhost.sink(self.config, member)
        for state in ("working", "blocked", "stopped"):
            self.agent(state)
            ok, why = host.inject(member, "type this now", run_id=None)
            self.assertFalse(ok)
            self.assertIn("not idle", why)
        self.assertEqual(self.calls(), [])

    def test_text_a_session_would_run_as_a_command_is_refused(self) -> None:
        self.agent("done")
        for text in ("/clear", "  !rm -rf build", "--help me", "ok\x1b[2J"):
            self.assertEqual(crewhost.wake(self.config, "lead", text, env={})["status"], "refused", text)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.inbox(), [])

    def test_ensure_starts_an_absent_member_with_its_identity_and_no_run_identity(self) -> None:
        with mock.patch.dict(os.environ, {"AGENT_WORKBENCH_RUN_ID": "parent-run", "AGENT_WORKBENCH_UNATTENDED": "1"}):
            report = crewhost.ensure(self.config, "lead")
        self.assertTrue(report["ok"], report)
        (call,) = self.calls()
        self.assertEqual(call["argv"][1:4], ["--bg", "--name", "aw-crew-lead"])
        self.assertEqual(call["cwd"], str(self.target))
        self.assertEqual(
            {key: call["env"].get(key) for key in ("AGENT_WORKBENCH_MEMBER", "AGENT_WORKBENCH_ROLE", "AGENT_WORKBENCH_HOST_KIND",
                                                   "AGENT_WORKBENCH_STARTED_BY", "AGENT_WORKBENCH_RUN_ID", "AGENT_WORKBENCH_UNATTENDED")},
            {"AGENT_WORKBENCH_MEMBER": "lead", "AGENT_WORKBENCH_ROLE": "lead", "AGENT_WORKBENCH_HOST_KIND": "bg",
             "AGENT_WORKBENCH_STARTED_BY": "crew", "AGENT_WORKBENCH_RUN_ID": None, "AGENT_WORKBENCH_UNATTENDED": None},
        )
        self.assertTrue(crewhost.ensure(self.config, "lead")["ok"])
        self.assertEqual(len(self.calls()), 1, "a present member was started twice")

    def test_a_member_that_never_comes_up_is_stuck_alerted_and_never_injected(self) -> None:
        self.stub_state(start_state="blocked")
        report = crewhost.ensure(self.config, "lead")
        self.assertFalse(report["ok"])
        self.assertEqual(report["state"], "stuck")
        self.assertTrue(any("did not reach idle or working" in text for text in self.alerts), self.alerts)
        result = crewhost.wake(self.config, "lead", "are you there now", env={})
        self.assertEqual(result["status"], "deferred")
        self.assertEqual([call for call in self.calls() if "--resume" in call["argv"]], [])
        self.assertEqual(self.sql("select state from crew_members where name='lead'")[0][0], "stuck")

    def test_the_pass_hands_an_idle_member_its_inbox_once(self) -> None:
        self.agent("working")
        crewhost.wake(self.config, "lead", "first message", env={})
        crewhost.wake(self.config, "lead", "second message", env={})
        self.assertEqual(crewhost.tick(self.config)["delivered"], [])
        self.agent("done")
        self.assertEqual(crewhost.tick(self.config)["delivered"], ["lead"])
        (call,) = self.calls()
        self.assertIn("first message", call["argv"][-1])
        self.assertIn("second message", call["argv"][-1])
        self.assertTrue(all(row["delivered_via"] == "inject:bg" for row in self.inbox()))
        self.assertEqual(crewhost.tick(self.config)["delivered"], [])

    def test_a_guard_stale_member_is_respawned_when_idle(self) -> None:
        session_id = self.agent("done")
        ledger.session_event({"session_id": session_id, "hook_event_name": "Stop"}, self.config)
        conn = sqlite3.connect(ledger.ledger_path(self.config))
        with conn:
            conn.execute("update sessions set crew='crew' where session_id=?", (session_id,))
        conn.close()
        ledger.set_guard_stale([session_id], self.config)
        self.assertEqual(crewhost.tick(self.config)["restarted"], ["lead"])
        self.assertEqual(self.calls()[-1]["argv"], ["respawn", "b1"])
        view = crewhost.crew_view(self.config)["members"][0]
        self.assertTrue(view["guard_stale"])
        self.assertEqual(view["restarts"], 1)

    def test_a_run_may_not_wake_a_member_on_another_profile(self) -> None:
        self.agent("done")
        now = int(time.time())
        conn = cues._open(self.config)
        with conn:
            cue = conn.execute(
                "insert into cues(kind, spec, target, profile, created_by_kind, created_at) values('queue','{}',?,'external','agent',?)",
                (str(self.target), now),
            ).lastrowid
            item = conn.execute(
                "insert into queue(cue_id, target, profile, state, created_at) values(?,?,'external','running',?)",
                (cue, str(self.target), now),
            ).lastrowid
            run = conn.execute("insert into runs(queue_id, mode, started_at, status) values(?,'headless',?,'running')", (item, now)).lastrowid
        conn.close()
        env = {"AGENT_WORKBENCH_RUN_ID": str(run)}
        result = crewhost.wake(self.config, "lead", "post the summary", env=env)
        self.assertEqual(result["status"], "refused")
        self.assertIn("may not wake a member on 'default'", result["reason"])
        started = selfcue.start(self.config, {"prompt": "post the summary", "host": "bg", "member": "lead"}, env=env)
        self.assertEqual(started["status"], "refused")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.inbox(), [])

    def test_start_with_host_bg_wakes_the_named_member(self) -> None:
        self.agent("done")
        result = selfcue.start(self.config, {"cwd": str(self.target), "prompt": "check the build", "host": "bg", "member": "lead"}, env={})
        self.assertEqual(result["status"], "running", result)
        self.agent("blocked")
        result = selfcue.start(self.config, {"prompt": "check again later", "host": "bg", "member": "lead"}, env={})
        self.assertEqual(result["status"], "deferred")
        refused = selfcue.start(self.config, {"prompt": "check the build", "host": "tmux", "member": "lead"}, env={})
        self.assertIn("hosted on bg", refused["reason"])


class TmuxTests(CrewCase):
    def test_a_sign_in_screen_makes_the_member_stuck_and_its_text_goes_nowhere(self) -> None:
        self.stub_state(screen=f"Not logged in. Please run /login\n{SECRET_SCREEN}")
        report = crewhost.ensure(self.config, "dev")
        self.assertFalse(report["ok"])
        opened = [call for call in self.tmux_calls() if call[0] == "new-session"][0]
        self.assertEqual(opened[opened.index("-s") + 1], "aw-crew")
        command = opened[-1]
        self.assertIn("AGENT_WORKBENCH_MEMBER=dev", command)
        self.assertIn("--session-id", command)
        self.assertIn("-u CLAUDE_CODE_SAFE_MODE", command)
        result = crewhost.wake(self.config, "dev", "please start on the tests", env={})
        self.assertEqual(result["status"], "deferred")
        self.assertEqual([call for call in self.tmux_calls() if call[0] == "send-keys"], [])
        self.assertEqual(self.sql("select state_detail from crew_members where name='dev'")[0][0], "at_prompt: not logged in")
        dump = "\n".join(sqlite3.connect(cues.crew_path(self.config)).iterdump())
        dump += "\n".join(sqlite3.connect(ledger.ledger_path(self.config)).iterdump())
        for where in (dump, json.dumps(report), json.dumps(result), json.dumps(self.alerts), json.dumps(crewhost.crew_view(self.config))):
            self.assertNotIn(SECRET_SCREEN, where)

    def test_an_idle_window_gets_the_text_typed_as_one_line(self) -> None:
        self.assertTrue(crewhost.ensure(self.config, "dev")["ok"])
        session_id = self.sql("select session_id from crew_members where name='dev'")[0][0]
        self.assertEqual(crewhost.wake(self.config, "dev", "first line\nsecond line", env={})["status"], "deferred")
        ledger.session_event({"session_id": session_id, "hook_event_name": "Stop"}, self.config)
        self.assertEqual(crewhost.wake(self.config, "dev", "first line\nsecond line", env={})["status"], "running")
        keys = [call for call in self.tmux_calls() if call[0] == "send-keys"]
        self.assertEqual(keys, [["send-keys", "-t", "%1", "-l", "first line second line"], ["send-keys", "-t", "%1", "Enter"]])

    def test_a_closed_window_reads_absent(self) -> None:
        crewhost.ensure(self.config, "dev")
        self.stub_state(panes=[])
        self.assertEqual(crewhost.sink(self.config, crewhost.members(self.config)[0]["dev"]).state(crewhost.members(self.config)[0]["dev"]), "absent")


class InboxHookTests(CrewCase):
    def test_deliver_hands_a_member_its_messages_once(self) -> None:
        crewhost.wake(self.config, "lead", "look at the flaky test", env={})
        self.assertEqual(crewhost.deliver(self.config, None, env={}), "")
        text = crewhost.deliver(self.config, None, env={"AGENT_WORKBENCH_MEMBER": "lead"})
        self.assertIn("look at the flaky test", text)
        self.assertEqual(crewhost.deliver(self.config, None, env={"AGENT_WORKBENCH_MEMBER": "lead"}), "")

    def test_a_session_cannot_claim_another_members_name(self) -> None:
        session_id = self.agent("working")
        crewhost.wake(self.config, "lead", "a message for the lead", env={})
        self.assertEqual(crewhost.member_of(self.config, {"AGENT_WORKBENCH_MEMBER": "lead"}, session_id), "lead")
        self.assertIsNone(crewhost.member_of(self.config, {"AGENT_WORKBENCH_MEMBER": "lead"}, "some-other-session"))
        self.assertEqual(crewhost.deliver(self.config, "some-other-session", env={"AGENT_WORKBENCH_MEMBER": "lead"}), "")
        self.assertIn("a message for the lead", crewhost.deliver(self.config, session_id, env={}))

    def test_the_stop_hook_delivers_the_inbox_even_on_a_second_stop(self) -> None:
        crewhost.wake(self.config, "lead", "pick up the review", env={})
        env = {**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.state), "AGENT_WORKBENCH_MEMBER": "lead"}

        def stop(active: bool) -> str:
            payload = json.dumps({"session_id": "s1", "hook_event_name": "Stop", "stop_hook_active": active})
            return subprocess.run(
                ["bash", str(REPO / "harness/hooks/stop-memory-checkpoint.sh")], input=payload, capture_output=True, text=True,
                env=env, timeout=30,
            ).stdout

        reason = json.loads(stop(True))["reason"]
        self.assertIn("pick up the review", reason)
        self.assertNotIn("memory checkpoint", reason)
        self.assertEqual(stop(True), "")
        self.assertIn("memory checkpoint", json.loads(stop(False))["reason"])

    def test_the_prompt_hook_prints_the_inbox(self) -> None:
        crewhost.wake(self.config, "lead", "rebase onto the new base", env={})
        env = {**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.state), "AGENT_WORKBENCH_MEMBER": "lead"}
        out = subprocess.run(
            ["bash", str(REPO / "harness/hooks/prompt-recall.sh")], input=json.dumps({"session_id": "s1", "prompt": "hi"}),
            capture_output=True, text=True, env=env, timeout=60,
        ).stdout
        self.assertIn("rebase onto the new base", out)


class StatusAndStopTests(CrewCase):
    def test_a_stale_heartbeat_shows_in_crew_status(self) -> None:
        cues.tick(self.config, now=int(time.time()) - 600)
        out = subprocess.run(
            [sys.executable, str(REPO / "run_cli.py"), "crew", "status"], capture_output=True, text=True, timeout=60,
            env={**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.state)},
        ).stdout
        self.assertIn("STALE", out)
        self.assertIn("lead lead (bg)  never seen", out)
        self.assertTrue(crewhost.crew_view(self.config)["dispatcher"]["stale"])
        cues.tick(self.config)
        self.assertFalse(crewhost.crew_view(self.config)["dispatcher"]["stale"])

    def test_stop_ends_a_running_run_as_interrupted_and_requeues_it(self) -> None:
        self.profiles["default"]["stub"] = "spawn"
        item = selfcue.queue_add(self.config, str(self.target), "a long job to stop", env={})["queue_id"]
        (run_id,) = cues.tick(self.config)["started"]
        deadline = time.time() + 10
        while not (self.target / "child.pid").exists() and time.time() < deadline:
            time.sleep(0.05)
        child = int((self.target / "child.pid").read_text())
        report = crewhost.stop(self.config, str(run_id), grace_s=0.5)
        self.assertEqual((report["status"], report["signalled"]), ("interrupted", True))
        self.assertEqual(self.sql("select state from queue where id=?", (item,))[0][0], "waiting")
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)
        with self.assertRaisesRegex(cues.CueError, "no running run"):
            crewhost.stop(self.config, str(run_id))

    def test_shutdown_waits_out_the_grace_then_interrupts(self) -> None:
        self.profiles["default"]["stub"] = "silent"
        selfcue.queue_add(self.config, str(self.target), "a job still running at shutdown", env={})
        (run_id,) = cues.tick(self.config)["started"]
        began = time.monotonic()
        self.assertEqual(crewhost.shutdown(self.config, grace_s=0.3)["interrupted"], [run_id])
        self.assertGreaterEqual(time.monotonic() - began, 0.3)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "interrupted")

    def test_the_server_loop_runs_the_crew_pass_and_winds_down_on_sigterm(self) -> None:
        with mock.patch.object(crewhost, "tick", wraps=crewhost.tick) as crew_tick, \
                mock.patch.object(crewhost, "shutdown", return_value={"interrupted": []}) as wind_down, \
                mock.patch.object(cues.signal, "signal"):
            cues.run_loop(self.config, max_passes=1)
            self.assertEqual((crew_tick.call_count, wind_down.call_count), (1, 0))
            stopped = threading.Event()
            stopped.set()
            with mock.patch.object(cues.threading, "Event", return_value=stopped):
                cues.run_loop(self.config)
            wind_down.assert_called_once_with(self.config)

    def test_doctor_flags_an_old_claude_and_no_linger(self) -> None:
        self.stub_state(version="2.1.200 (Claude Code)")
        problems = crewhost.doctor(self.config, system="Darwin")
        self.assertEqual(len(problems), 1)
        self.assertIn("older than 2.1.285", problems[0])
        self.stub_state(version="2.1.341 (Claude Code)")
        self.assertEqual(crewhost.doctor(self.config, system="Darwin"), [])
        with mock.patch.object(crewhost, "_cli", side_effect=lambda argv, **kw: subprocess.CompletedProcess(
                argv, 0, "Linger=no" if argv[0] == "loginctl" else "2.1.341", "")):
            self.assertIn("linger is off", crewhost.doctor(self.config, system="Linux")[0])
        self.write("dispatcher.json", {"mode": "local"})
        self.assertEqual(crewhost.doctor(self.config), [])

    def test_bad_member_declarations_are_refused_by_name(self) -> None:
        self.write("members.json", {"members": [
            {"name": "ok", "host": "bg", "cwd": str(self.target)},
            {"name": "Bad Name", "host": "bg", "cwd": str(self.target)},
            {"name": "web", "host": "screen", "cwd": str(self.target)},
            {"name": "x", "host": "bg", "cwd": str(self.target), "permission_mode": "bypassPermissions"},
            {"name": "y", "host": "bg", "cwd": str(self.target), "prompt": "/login"},
        ]})
        declared, errors = crewhost.members(self.config)
        self.assertEqual(list(declared), ["ok"])
        self.assertEqual(len(errors), 4, errors)
