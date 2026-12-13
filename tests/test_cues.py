from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from agent_workbench import cues, ledger, reminders
from agent_workbench.config import WorkbenchConfig

REPO = Path(__file__).resolve().parents[1]

# Stands in for `claude -p --output-format stream-json`; its behaviour comes from the profile's `stub` field.
STUB_CLAUDE = r'''
import json, os, subprocess, sys, time
mode = sys.argv[1]
with open(os.path.join(os.getcwd(), "env.json"), "w") as handle:
    json.dump({k: v for k, v in os.environ.items() if k.startswith("AGENT_WORKBENCH_")}, handle)
with open(os.path.join(os.getcwd(), "argv.json"), "w") as handle:
    json.dump(sys.argv, handle)
if mode == "silent":
    time.sleep(60)
if mode == "spawn":
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    open(os.path.join(os.getcwd(), "child.pid"), "w").write(str(child.pid))
    print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
    time.sleep(60)
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
if mode == "fail":
    sys.exit(3)
if mode == "turns":
    print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "total_cost_usd": 0.5}))
    sys.exit(1)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "all done", "total_cost_usd": 0.25}))
'''


def _stub_guard(stub: Path, profiles: dict, denials: dict) -> types.ModuleType:
    """The unattended guard's contract, as its module defines it, with a stub claude behind launch_argv."""
    module = types.ModuleType("agent_workbench.unattended")
    module.MAX_RUN_DENIALS = 3
    module.guard_ready = lambda config: (True, "")
    module.preflight = lambda target, config: (True, "")

    def load_profile(name, config=None):
        if name not in profiles:
            raise ValueError(f"no profile named {name!r}")
        return dict(profiles[name])

    module.load_profile = load_profile
    module.launch_argv = lambda profile, prompt, *, model, session_id, claude="claude", resume=False, extra_allowed=(): [
        sys.executable, str(stub), profile.get("stub", "ok"), "--output-format", profile.get("output_format", "json"),
        "-p", prompt,
    ]

    def launch_env(base, *, run_id, cue_id, chain_id, profile=None, approved_sha256=None, engine=None):
        env = {**base, "AGENT_WORKBENCH_UNATTENDED": "1", "AGENT_WORKBENCH_RUN_ID": str(run_id),
               "AGENT_WORKBENCH_STARTED_BY": "cue", "AGENT_WORKBENCH_HOST_KIND": "headless"}
        if engine:
            env["AGENT_WORKBENCH_ENGINE"] = engine
        if cue_id is not None:
            env["AGENT_WORKBENCH_CUE_ID"] = str(cue_id)
        return env

    module.launch_env = launch_env
    module.engine_version = lambda claude=None: f"engine-of:{claude}"
    module.run_denials = lambda run_id, config=None: denials.get(run_id, 0)
    module.limit_kind = lambda result: {"error_max_turns": "turns", "error_max_budget_usd": "budget"}.get(str(result.get("subtype")))
    module.record_limit = mock.Mock(return_value=1)
    return module


class CueTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.state = self.root / "state"
        self.config = WorkbenchConfig(workbench_home=self.state)
        self.target = self.root / "repo"
        self.target.mkdir()
        self.stub = self.root / "claude_stub.py"
        self.stub.write_text(STUB_CLAUDE)
        self.profiles: dict[str, dict] = {"default": {"max_turns": 5, "timeout_s": 60, "output_format": "json"}}
        self.denials: dict[str, int] = {}
        self.guard = _stub_guard(self.stub, self.profiles, self.denials)
        env = mock.patch.dict(os.environ, {"AGENT_WORKBENCH_STATE_DIR": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        self.alerts: list[str] = []
        notify = mock.patch.object(reminders, "desktop_notify", side_effect=lambda text, title=None: self.alerts.append(text))
        notify.start()
        self.addCleanup(notify.stop)
        unattended = mock.patch.object(cues, "_unattended", return_value=self.guard)
        self.unattended = unattended.start()
        self.addCleanup(unattended.stop)
        self.addCleanup(self._kill_leftovers)

    def _kill_leftovers(self) -> None:
        for pid in list(cues._children):
            try:
                os.killpg(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # already finished; macOS says EPERM for a zombie-only group
            cues._children.pop(pid).wait()

    def write(self, name: str, data: object) -> None:
        cues.write_declared(cues.crew_dir(self.config) / name, data)

    def add(self, **kwargs) -> dict:
        defaults = {"schedule": {"every": 3600}, "target": str(self.target), "profile": "default", "prompt": "check the build"}
        return cues.add_cue(self.config, **{**defaults, **kwargs})

    def sql(self, query: str, params: tuple = ()) -> list[sqlite3.Row]:
        conn = sqlite3.connect(cues.crew_path(self.config))
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                return conn.execute(query, params).fetchall()
        finally:
            conn.close()

    def due_now(self, cue_id: int, late_s: int = 0) -> int:
        now = int(time.time())
        self.sql("update cues set next_fire_at=? where id=?", (now - late_s, cue_id))
        return now

    def base(self, run_id: int) -> Path:
        return cues.run_base(self.config, self.sql("select * from runs where id=?", (run_id,))[0])

    def wait_exit(self, run_id: int) -> None:
        exit_file = Path(f"{self.base(run_id)}.exit")
        deadline = time.time() + 20
        while not exit_file.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(exit_file.exists(), f"run {run_id} never exited")

    def wait_for(self, path: Path) -> None:
        deadline = time.time() + 20
        while not path.exists() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(path.exists(), f"{path.name} never appeared")


class DispatchTests(CueTestCase):
    def test_a_run_starts_is_reaped_and_carries_its_identity(self) -> None:
        cue = self.add()
        now = self.due_now(cue["id"])
        report = cues.tick(self.config, now)
        self.assertEqual(len(report["started"]), 1)
        run_id = report["started"][0]
        self.assertEqual(self.sql("select count(*) from target_locks")[0][0], 1)
        self.wait_exit(run_id)
        cues.tick(self.config, now + 1)
        run = self.sql("select * from runs where id=?", (run_id,))[0]
        self.assertEqual((run["status"], run["exit_code"], run["cost_usd"]), ("ok", 0, 0.25))
        self.assertIn("all done", run["output_tail"])
        self.assertEqual(self.sql("select state from queue where id=?", (run["queue_id"],))[0][0], "done")
        self.assertEqual(self.sql("select count(*) from target_locks")[0][0], 0)
        env = json.loads((self.target / "env.json").read_text())
        run_key = self.sql("select run_key from runs where id=?", (run_id,))[0][0]
        self.assertEqual((len(run_key), env["AGENT_WORKBENCH_RUN_ID"]), (32, run_key))
        self.assertEqual(env["AGENT_WORKBENCH_CUE_ID"], str(cue["id"]))
        self.assertEqual(env["AGENT_WORKBENCH_UNATTENDED"], "1")
        self.assertEqual(env["AGENT_WORKBENCH_STARTED_BY"], "cue")
        argv = json.loads((self.target / "argv.json").read_text())
        self.assertEqual(argv[argv.index("--output-format") + 1], "stream-json", "the profile's json format was not overridden")
        self.assertNotIn("--append-system-prompt", argv, "guidance is launch_argv's to add, once")

    def test_without_the_unattended_guard_no_run_starts(self) -> None:
        self.unattended.return_value = None
        cue = self.add()
        now = self.due_now(cue["id"])
        report = cues.tick(self.config, now)
        self.assertEqual(report["started"], [])
        self.assertIn("unattended guard not installed (#61)", report["errors"])
        self.assertEqual([tuple(row) for row in self.sql("select state, wait_reason from queue where cue_id=?", (cue["id"],))], [("waiting", "guard")])
        self.assertEqual(self.sql("select count(*) from runs where mode='headless'")[0][0], 0)

    def test_a_guard_that_is_not_ready_holds_runs(self) -> None:
        self.guard.guard_ready = lambda config: (False, "hook does not load under -p")
        cue = self.add()
        report = cues.tick(self.config, self.due_now(cue["id"]))
        self.assertEqual(report["started"], [])
        self.assertIn("unattended guard not ready: hook does not load under -p", report["errors"])

    def test_the_cli_tick_refuses_without_the_guard(self) -> None:
        cue = self.add()
        self.due_now(cue["id"])
        proc = subprocess.run(
            [sys.executable, str(REPO / "run_cli.py"), "cue", "tick"], capture_output=True, text=True, timeout=60,
            env={**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.state)},
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["started"], [])
        # Without #61 the module is missing; with it, its hooks are not installed in this temp state.
        self.assertTrue(any(e.startswith(("unattended guard not installed", "unattended guard not ready")) for e in report["errors"]), report["errors"])

    def test_a_usage_limit_holds_items_until_it_resets(self) -> None:
        cue = self.add()
        now = self.due_now(cue["id"])
        with mock.patch.object(ledger, "limit_until", return_value="2099-01-01T00:00:00Z"):
            report = cues.tick(self.config, now)
        self.assertEqual(report["started"], [])
        row = self.sql("select state, wait_reason from queue where cue_id=?", (cue["id"],))[0]
        self.assertEqual((row["state"], row["wait_reason"]), ("waiting", "limit until 2099-01-01T00:00:00Z"))
        with mock.patch.object(ledger, "limit_until", return_value=None):
            report = cues.tick(self.config, now + 1)
        self.assertEqual(len(report["started"]), 1)

    def test_a_run_with_no_first_event_is_stopped_as_stuck_start_and_not_retried(self) -> None:
        self.profiles["default"] = {"stub": "silent", "timeout_s": 600}
        self.write("dispatcher.json", {"start_timeout_s": 5})
        cue = self.add()
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        pid = self.sql("select pid from runs where id=?", (run_id,))[0][0]
        self.wait_for(self.target / "env.json")
        cues.tick(self.config, now + 3)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "running")
        with mock.patch.object(ledger, "mark_stuck") as stuck:
            cues.tick(self.config, now + 10)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "stuck_start")
        self.assertEqual(self.sql("select state from queue where cue_id=?", (cue["id"],))[0][0], "failed")
        stuck.assert_called_once()
        self.assertTrue(any("showed no sign of life" in text for text in self.alerts))
        cues._children[pid].wait(timeout=10)

    def test_a_timeout_kills_the_whole_process_group(self) -> None:
        self.profiles["default"] = {"stub": "spawn", "timeout_s": 2}
        cue = self.add()
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        self.wait_for(self.target / "child.pid")
        grandchild = int((self.target / "child.pid").read_text())
        time.sleep(0.3)
        cues.tick(self.config, now + 5)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "timeout")
        self.assertEqual(self.guard.record_limit.call_args.args, ("time",))
        deadline = time.time() + 10
        while time.time() < deadline and _alive(grandchild):
            time.sleep(0.1)
        self.assertFalse(_alive(grandchild), "the run's grandchild outlived the timeout")

    def test_one_run_per_target_even_with_capacity_free(self) -> None:
        self.write("dispatcher.json", {"max_concurrent": 2})
        first, second = self.add(), self.add(prompt="another task")
        now = self.due_now(first["id"])
        self.due_now(second["id"])
        report = cues.tick(self.config, now)
        self.assertEqual(len(report["started"]), 1)
        waiting = self.sql("select wait_reason from queue where state='waiting'")
        self.assertEqual([row[0] for row in waiting], ["target_busy"])
        self.wait_exit(report["started"][0])
        report = cues.tick(self.config, now + 1)
        self.assertEqual(len(report["started"]), 1)

    def test_local_mode_runs_one_at_a_time(self) -> None:
        other = self.root / "other"
        other.mkdir()
        first, second = self.add(), self.add(target=str(other))
        now = self.due_now(first["id"])
        self.due_now(second["id"])
        report = cues.tick(self.config, now)
        self.assertEqual(len(report["started"]), 1)
        self.assertEqual([row[0] for row in self.sql("select wait_reason from queue where state='waiting'")], ["capacity"])

    def test_a_lost_run_is_retried_while_attempts_remain(self) -> None:
        self.profiles["default"] = {"stub": "silent", "timeout_s": 600}
        cue = self.add()
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        pid = self.sql("select pid from runs where id=?", (run_id,))[0][0]
        os.killpg(pid, signal.SIGKILL)
        cues._children[pid].wait(timeout=10)
        cues.tick(self.config, now + 1)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "lost")
        self.assertEqual(self.sql("select count(*) from runs where status='running'")[0][0], 1, "the retry did not start")

    def test_a_failed_run_is_not_retried_and_a_streak_alerts(self) -> None:
        self.profiles["default"] = {"stub": "fail"}
        cue = self.add()
        now = self.due_now(cue["id"])
        for step in range(cues.FAILURE_STREAK):
            run_id = cues.tick(self.config, now + step * 10)["started"][0]
            self.wait_exit(run_id)
            cues.tick(self.config, now + step * 10 + 1)
            self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "failed")
            self.sql("update cues set next_fire_at=? where id=?", (now + step * 10 + 5, cue["id"]))
        self.assertTrue(any("keeps failing" in text for text in self.alerts))

    def test_preflight_refusal_fails_the_item_with_its_reason(self) -> None:
        self.guard.preflight = lambda target, config: (False, "settings.json does not validate")
        cue = self.add()
        report = cues.tick(self.config, self.due_now(cue["id"]))
        self.assertEqual(report["started"], [])
        row = self.sql("select state, wait_reason from queue where cue_id=?", (cue["id"],))[0]
        self.assertEqual(row["state"], "failed")
        self.assertIn("settings.json does not validate", row["wait_reason"])

    def test_a_run_is_never_mistaken_for_another_whose_id_shares_its_prefix(self) -> None:
        self.profiles["default"] = {"stub": "silent", "timeout_s": 600}
        cue = self.add()
        now = self.due_now(cue["id"])
        with mock.patch.object(cues, "_dispatch"):
            cues.tick(self.config, now)
        self.sql("insert into runs(id, queue_id, mode, started_at, status) values(11, 0, 'headless', 0, 'ok')")
        run_id = cues.tick(self.config, now)["started"][0]
        self.assertGreater(run_id, 9)
        pid = self.sql("select pid from runs where id=?", (run_id,))[0][0]
        base = str(self.base(run_id))
        self.assertTrue(cues._ours(pid, cues._marker(Path(base))))
        self.assertFalse(cues._ours(pid, cues._marker(Path(base[:-1]))))

    def test_a_run_is_ended_at_the_guard_denial_limit(self) -> None:
        self.profiles["default"] = {"stub": "silent", "timeout_s": 600}
        cue = self.add()
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        pid = self.sql("select pid from runs where id=?", (run_id,))[0][0]
        self.wait_for(self.target / "env.json")
        run_key = self.sql("select run_key from runs where id=?", (run_id,))[0][0]
        self.denials[run_key] = 2
        cues.tick(self.config, now + 1)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "running")
        self.denials[run_key] = 3
        cues.tick(self.config, now + 2)
        run = self.sql("select status, output_tail from runs where id=?", (run_id,))[0]
        self.assertEqual(run["status"], "failed")
        self.assertIn("denial limit", run["output_tail"])
        cues._children[pid].wait(timeout=10)

    def test_a_running_run_is_left_alone_when_the_guard_module_goes_away(self) -> None:
        self.profiles["default"] = {"stub": "silent", "timeout_s": 600}
        cue = self.add()
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        self.wait_for(self.target / "env.json")
        self.unattended.return_value = None
        cues.tick(self.config, now + 1)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "running")

    def test_a_run_stopped_at_its_turn_limit_is_recorded_with_the_guard(self) -> None:
        self.profiles["default"] = {"stub": "turns", "timeout_s": 600}
        cue = self.add()
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        self.wait_exit(run_id)
        cues.tick(self.config, now + 1)
        self.guard.record_limit.assert_called_once()
        self.assertEqual(self.guard.record_limit.call_args.args, ("turns",))
        self.assertEqual(self.guard.record_limit.call_args.kwargs["run_id"], self.sql("select run_key from runs where id=?", (run_id,))[0][0])

    def test_launch_argv_without_stream_json_is_refused(self) -> None:
        self.guard.launch_argv = lambda profile, prompt, **kwargs: [sys.executable, "-c", "pass"]
        cue = self.add()
        report = cues.tick(self.config, self.due_now(cue["id"]))
        self.assertEqual(report["started"], [])
        self.assertEqual(self.sql("select status from runs where mode='headless'")[0][0], "failed")
        self.assertEqual(self.sql("select count(*) from target_locks")[0][0], 0)


class CatchupTests(CueTestCase):
    def test_run_once_coalesces_a_backlog_into_one_run(self) -> None:
        cue = self.add(schedule={"every": 60}, catchup="run_once", max_late_s=None)
        now = self.due_now(cue["id"], late_s=3600)
        with mock.patch.object(cues, "_dispatch"):
            cues.tick(self.config, now)
        items = self.sql("select state, when_json from queue where cue_id=?", (cue["id"],))
        self.assertEqual(len(items), 1)
        self.assertEqual(json.loads(items[0]["when_json"])["coalesced"], 60)
        self.assertGreater(self.sql("select next_fire_at from cues where id=?", (cue["id"],))[0][0], now)

    def test_skip_past_max_late_records_missed_and_runs_nothing(self) -> None:
        cue = self.add(schedule={"every": 7200}, catchup="skip", max_late_s=300)
        now = self.due_now(cue["id"], late_s=3600)
        report = cues.tick(self.config, now)
        self.assertEqual(report["missed"], [cue["id"]])
        self.assertEqual(report["started"], [])
        self.assertEqual([row[0] for row in self.sql("select state from queue where cue_id=?", (cue["id"],))], ["expired"])
        self.assertEqual([row[0] for row in self.sql("select status from runs where mode='headless'")], ["missed"])
        self.assertTrue(any("missed" in text for text in self.alerts))

    def test_skip_within_max_late_still_runs(self) -> None:
        cue = self.add(schedule={"every": 7200}, catchup="skip", max_late_s=300)
        report = cues.tick(self.config, self.due_now(cue["id"], late_s=120))
        self.assertEqual(report["fired"], [cue["id"]])

    def test_run_once_past_max_late_is_missed_too(self) -> None:
        cue = self.add(schedule={"every": 7200}, catchup="run_once", max_late_s=600)
        report = cues.tick(self.config, self.due_now(cue["id"], late_s=3600))
        self.assertEqual(report["missed"], [cue["id"]])

    def test_firing_is_idempotent_per_fire_time(self) -> None:
        cue = self.add(schedule={"every": 7200})
        now = self.due_now(cue["id"])
        with mock.patch.object(cues, "_dispatch"):
            cues.tick(self.config, now)
            self.sql("update cues set next_fire_at=? where id=?", (now, cue["id"]))
            cues.tick(self.config, now + 1)
        self.assertEqual(self.sql("select count(*) from queue where cue_id=?", (cue["id"],))[0][0], 1)

    def test_a_one_shot_fires_once(self) -> None:
        at = int(time.time()) + 120
        cue = self.add(schedule={"at": at})
        with mock.patch.object(cues, "_dispatch"):
            cues.tick(self.config, at + 1)
        self.assertIsNone(self.sql("select next_fire_at from cues where id=?", (cue["id"],))[0][0])


class ScheduleTests(unittest.TestCase):
    def test_cron_skips_the_weekend(self) -> None:
        friday = datetime(2026, 12, 11, 15, 0).timestamp()
        self.assertEqual(datetime.fromtimestamp(cues._cron_next("30 14 * * 1-5", friday, None)), datetime(2026, 12, 14, 14, 30))

    def test_cron_day_fields_match_either_when_both_are_set(self) -> None:
        start = datetime(2026, 12, 1, 0, 0).timestamp()
        # The 15th, or any Sunday: Sunday 6 Dec comes first.
        self.assertEqual(datetime.fromtimestamp(cues._cron_next("0 9 15 * 0", start, None)), datetime(2026, 12, 6, 9, 0))

    def test_cron_in_a_named_zone(self) -> None:
        start = datetime.fromisoformat("2026-12-11T23:00:00+00:00").timestamp()
        fire = cues._cron_next("0 9 * * *", start, "Asia/Tokyo")
        self.assertEqual(fire, int(datetime.fromisoformat("2026-12-12T09:00:00+09:00").timestamp()))

    def test_bad_schedules_are_refused(self) -> None:
        for bad in ({"cron": "61 * * * *"}, {"cron": "* * *"}, {"every": 5}, {"every": 60, "at": 1}, {"sometime": 1}):
            with self.assertRaises(cues.CueError, msg=bad):
                cues.schedule_from(bad)
        with self.assertRaises(cues.CueError):
            cues._cron_next("0 0 30 2 *", 0, None)


class KillSwitchTests(CueTestCase):
    def test_a_pause_stops_starts_within_one_tick_and_survives_a_restart(self) -> None:
        cue = self.add()
        now = self.due_now(cue["id"])
        cues.pause(self.config)
        report = cues.tick(self.config, now)
        self.assertEqual(report["started"], [])
        self.assertEqual(self.sql("select wait_reason from queue where cue_id=?", (cue["id"],))[0][0], "paused")
        # Either copy alone keeps it paused: a lost file, or a wiped control row.
        cues._paused_file(self.config).unlink()
        self.assertEqual(cues.tick(self.config, now + 1)["started"], [])
        cues.pause(self.config)
        self.sql("delete from control where key='pause:all'")
        self.assertEqual(cues.tick(self.config, now + 2)["started"], [])
        cues.resume(self.config)
        self.assertFalse(cues._paused_file(self.config).exists())
        self.assertEqual(len(cues.tick(self.config, now + 3)["started"]), 1)

    def test_an_unreadable_pause_file_pauses_everything(self) -> None:
        cue = self.add()
        now = self.due_now(cue["id"])
        cues.crew_dir(self.config).mkdir(parents=True, exist_ok=True)
        cues._paused_file(self.config).write_text("not json")
        self.assertEqual(cues.tick(self.config, now)["started"], [])

    def test_a_chain_pause_holds_only_that_chain(self) -> None:
        other = self.root / "other"
        other.mkdir()
        self.write("dispatcher.json", {"max_concurrent": 2})
        held, free = self.add(), self.add(target=str(other))
        self.sql("update cues set chain_id='c1' where id=?", (held["id"],))
        now = self.due_now(held["id"])
        self.due_now(free["id"])
        cues.pause(self.config, chain="c1")
        report = cues.tick(self.config, now)
        self.assertEqual(len(report["started"]), 1)
        self.assertEqual(self.sql("select wait_reason from queue where cue_id=?", (held["id"],))[0][0], "paused: chain")

    def test_a_hard_pause_stops_running_groups(self) -> None:
        self.profiles["default"] = {"stub": "silent", "timeout_s": 600}
        cue = self.add()
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        pid = self.sql("select pid from runs where id=?", (run_id,))[0][0]
        self.wait_for(self.target / "env.json")
        report = cues.pause(self.config, hard=True)
        self.assertEqual(report["killed"], [run_id])
        cues._children[pid].wait(timeout=10)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "failed")
        self.assertEqual(self.sql("select state from queue where cue_id=?", (cue["id"],))[0][0], "cancelled")
        cues.tick(self.config, now + 1)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "failed", "reap turned a kill into lost")

    def test_kill_disables_a_cue_and_cancels_its_items(self) -> None:
        cue = self.add()
        now = self.due_now(cue["id"])
        cues.pause(self.config)
        cues.tick(self.config, now)
        report = cues.kill(self.config, cue_id=cue["id"])
        self.assertEqual(report["cancelled_items"], 1)
        self.assertEqual(self.sql("select enabled from cues where id=?", (cue["id"],))[0][0], 0)
        upkeep = self.sql("select id from cues where kind='upkeep' limit 1")[0][0]
        with self.assertRaises(cues.CueError):
            cues.kill(self.config, cue_id=upkeep)


class LockAndModeTests(CueTestCase):
    def test_two_launches_leave_one_dispatcher(self) -> None:
        held = cues._Lock(self.config)
        try:
            with self.assertRaisesRegex(cues.CueError, "another cue dispatcher"):
                cues.tick(self.config)
            proc = subprocess.run(
                [sys.executable, str(REPO / "run_cli.py"), "cue", "tick"], capture_output=True, text=True, timeout=60,
                env={**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.state)},
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("another cue dispatcher", proc.stdout)
        finally:
            held.release()
        cues.tick(self.config)

    def test_server_only_features_fail_clearly_in_local_mode(self) -> None:
        for call, feature in (
            (lambda: cues.run_loop(self.config, max_passes=1), "cue run"),
            (lambda: cues.deadman(self.config), "cue deadman"),
            (lambda: cues.pause(self.config, member="reviewer"), "pause --member"),
        ):
            with self.assertRaises(cues.CueError) as caught:
                call()
            self.assertEqual(str(caught.exception), f"{feature}: not available in local mode (server mode only)")
        proc = subprocess.run(
            [sys.executable, str(REPO / "run_cli.py"), "cue", "deadman"], capture_output=True, text=True, timeout=60,
            env={**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.state)},
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("not available in local mode (server mode only)", proc.stdout)

    def test_alert_argv_is_refused_in_local_mode(self) -> None:
        self.write("dispatcher.json", {"alert_argv": ["/bin/true"]})
        st = cues.settings(self.config)
        self.assertIsNone(st["alert_argv"])
        self.assertIn("alert_argv: not available in local mode (server mode only)", st["errors"])

    def test_a_declared_file_others_can_write_is_refused(self) -> None:
        path = cues.crew_dir(self.config) / "dispatcher.json"
        self.write("dispatcher.json", {"mode": "server"})
        os.chmod(path, 0o664)
        st = cues.settings(self.config)
        self.assertEqual(st["mode"], "local")
        self.assertIn("refusing dispatcher.json", st["errors"][0])

    def test_server_mode_caps_memory_with_systemd_run_and_local_does_not(self) -> None:
        argv = ["claude", "-p", "x"]
        server = {"mode": "server"}
        with mock.patch.object(cues.shutil, "which", return_value="/usr/bin/systemd-run"):
            self.assertEqual(
                cues._memory_capped(argv, {"memory_max": "2G"}, server),
                ["systemd-run", "--user", "--scope", "--quiet", "-p", "MemoryMax=2G", "--", *argv],
            )
            self.assertEqual(cues._memory_capped(argv, {"memory_max": "2G"}, {"mode": "local"}), argv)
            self.assertEqual(cues._memory_capped(argv, {}, server), argv)
        with mock.patch.object(cues.shutil, "which", return_value=None):
            self.assertEqual(cues._memory_capped(argv, {"memory_max": "2G"}, server), argv)

    def test_max_concurrent_is_clamped_by_cpu_count(self) -> None:
        self.write("dispatcher.json", {"mode": "server", "max_concurrent": 64})
        with mock.patch.object(cues.os, "cpu_count", return_value=4):
            self.assertEqual(cues.settings(self.config)["max_concurrent"], 4)
        self.write("dispatcher.json", {"mode": "server"})
        self.assertEqual(cues.settings(self.config)["max_concurrent"], min(2, os.cpu_count() or 1))


class DeadmanTests(CueTestCase):
    def test_a_stopped_loop_raises_a_deadman_alert_and_restart_kills_it(self) -> None:
        received = self.root / "alert.txt"
        script = self.root / "alert.py"
        script.write_text(f"import sys\nopen({str(received)!r}, 'a').write(sys.stdin.read())\n")
        self.write("dispatcher.json", {"mode": "server", "alert_argv": [sys.executable, str(script)]})
        loop = subprocess.Popen(
            [sys.executable, str(REPO / "run_cli.py"), "cue", "run"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.state)},
        )
        self.addCleanup(lambda: loop.poll() is None and loop.kill())
        deadline = time.time() + 30
        beat = []
        while time.time() < deadline and not beat:
            time.sleep(0.2)
            beat = cues.crew_path(self.config).exists() and self.sql("select pid, at from heartbeat")
        self.assertTrue(beat, "the loop never ticked")
        self.assertEqual(beat[0]["pid"], loop.pid)
        self.assertTrue(cues.deadman(self.config, now=beat[0]["at"] + 10)["ok"])
        os.kill(loop.pid, signal.SIGSTOP)
        report = cues.deadman(self.config, restart=True, now=beat[0]["at"] + cues.HEARTBEAT_STALE_S + 1)
        self.assertEqual((report["ok"], report["alerted"], report["killed"]), (False, True, True))
        self.assertIn("last ticked", received.read_text())
        self.assertEqual(loop.wait(timeout=10), -signal.SIGKILL)
        again = cues.deadman(self.config, now=beat[0]["at"] + cues.HEARTBEAT_STALE_S + 2)
        self.assertFalse(again["alerted"], "the alert was not deduped")


class CommandCueTests(CueTestCase):
    def test_a_declared_command_runs_on_schedule_without_the_agent_guard(self) -> None:
        self.unattended.return_value = None
        out = self.root / "ran.txt"
        self.write("commands.json", [{
            "id": "backup", "schedule": {"every": 3600}, "argv": [sys.executable, "-c", f"open({str(out)!r}, 'w').write('yes')"],
            "cwd": str(self.target), "timeout_s": 60,
        }])
        cues.tick(self.config)
        cue = self.sql("select * from cues where kind='command'")[0]
        self.assertEqual(cue["created_by_kind"], "file")
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        self.wait_exit(run_id)
        cues.tick(self.config, now + 1)
        self.assertEqual(self.sql("select status, mode from runs where id=?", (run_id,))[0][:], ("ok", "command"))
        self.assertEqual(out.read_text(), "yes")

    def test_a_commands_file_others_can_write_disables_every_command(self) -> None:
        self.write("commands.json", [{"id": "a", "schedule": "0 3 * * *", "argv": ["true"], "cwd": str(self.target)}])
        cues.tick(self.config)
        self.assertEqual(self.sql("select count(*) from cues where kind='command' and enabled=1")[0][0], 1)
        path = cues.crew_dir(self.config) / "commands.json"
        os.chmod(path, 0o666)
        os.utime(path, ns=(time.time_ns(), time.time_ns() + 1_000_000))
        report = cues.tick(self.config)
        self.assertTrue(any("refusing commands.json" in error for error in report["errors"]))
        self.assertEqual(self.sql("select count(*) from cues where kind='command' and enabled=1")[0][0], 0)

    def test_agents_and_the_cli_cannot_create_command_cues(self) -> None:
        cue = self.add()
        self.assertEqual((cue["kind"], cue["created_by_kind"]), ("time", "human"))
        with self.assertRaises(cues.CueError):
            self.add(profile="nobody")
        with self.assertRaises(cues.CueError):
            self.add(target=str(self.root / "missing"))


class UpkeepTests(CueTestCase):
    def test_upkeep_is_seeded_once_and_runs_inline(self) -> None:
        report = cues.tick(self.config)
        self.assertEqual(sorted(item["task"] for item in report["upkeep"]), sorted(cues.UPKEEP))
        self.assertTrue(all(item["ok"] for item in report["upkeep"]), report["upkeep"])
        self.assertEqual(report["fired"], [], "upkeep fires would print on every timer pass")
        cues.tick(self.config)
        self.assertEqual(self.sql("select count(*) from cues where kind='upkeep'")[0][0], len(cues.UPKEEP))

    def test_notify_due_is_an_upkeep_cue(self) -> None:
        with mock.patch.object(reminders, "notify_due", return_value={"notified": [7], "failed": []}) as notify:
            report = cues.tick(self.config)
        notify.assert_called_once()
        self.assertIn({"task": "notify-due", "ok": True, "detail": json.dumps({"notified": [7], "failed": []})}, report["upkeep"])

    def test_gc_deletes_only_rows_past_retention(self) -> None:
        cues.tick(self.config)
        now = int(time.time())
        old, fresh = now - cues.RETENTION_S - 10, now - 10
        for started in (old, fresh):
            self.sql("insert into queue(state, created_at, finished_at) values('done', ?, ?)", (started, started))
            queue_id = self.sql("select max(id) from queue")[0][0]
            self.sql("insert into runs(queue_id, mode, started_at, status) values(?, 'headless', ?, 'ok')", (queue_id, started))
            self.sql("insert into alerts(key, text, raised_at) values('k', 't', ?)", (started,))
        conn = cues._open(self.config)
        try:
            ok, _detail = cues._upkeep_gc(conn, self.config, cues.settings(self.config), now)
        finally:
            conn.close()
        self.assertTrue(ok)
        self.assertEqual(self.sql("select count(*) from runs where started_at=?", (old,))[0][0], 0)
        self.assertEqual(self.sql("select count(*) from runs where started_at=?", (fresh,))[0][0], 1)
        self.assertEqual([row[0] for row in self.sql("select raised_at from alerts")], [fresh])

    def test_logs_rotate_at_the_size_cap_keeping_five(self) -> None:
        self.state.mkdir(parents=True)
        log = self.state / "hook-errors.log"
        for round_ in range(7):
            log.write_bytes(b"x" * (cues.LOG_MAX_BYTES + 1))
            cues._upkeep_logs(None, self.config, {}, 0)
        self.assertEqual(log.stat().st_size, 0)
        self.assertEqual(sorted(p.name for p in self.state.glob("hook-errors.log.*")), [f"hook-errors.log.{n}" for n in range(1, 6)])

    def test_temp_cleanup_stays_inside_tmp_and_spares_new_files(self) -> None:
        tmp = self.state / "tmp"
        tmp.mkdir(parents=True)
        old, new, outside = tmp / "old", tmp / "new", self.root / "outside"
        for path in (old, new, outside):
            path.write_text("x")
        (tmp / "link").symlink_to(outside)
        week_ago = time.time() - cues.TMP_MAX_AGE_S - 60
        os.utime(old, (week_ago, week_ago))
        os.utime(outside, (week_ago, week_ago))
        cues._upkeep_tmp(None, self.config, {}, int(time.time()))
        self.assertEqual((old.exists(), new.exists(), outside.exists()), (False, True, True))


class ReviewFixTests(CueTestCase):
    COMMAND = {"id": "backup", "schedule": {"every": 3600}, "argv": ["true"]}

    def commands(self, entries: list) -> None:
        self.write("commands.json", {"commands": entries})
        path = cues.crew_dir(self.config) / "commands.json"
        # Some filesystems keep mtime for a rewrite within the same tick of the clock.
        os.utime(path, ns=(time.time_ns(), time.time_ns() + len(entries) + 1))

    def active_commands(self) -> list[tuple]:
        return [tuple(row) for row in self.sql("select source_ref, enabled, cancelled_at is null from cues where kind='command'")]

    def test_a_command_removed_and_added_back_comes_back_without_breaking_the_tick(self) -> None:
        entry = {**self.COMMAND, "cwd": str(self.target)}
        self.commands([entry])
        cues.tick(self.config)
        self.commands([])
        cues.tick(self.config)
        self.assertEqual(self.active_commands(), [("commands.json:backup", 0, 0)])
        self.commands([entry])
        cues.tick(self.config)
        cues.tick(self.config)
        self.assertEqual(self.active_commands(), [("commands.json:backup", 1, 1)])

    def test_a_refused_commands_file_fixed_by_chmod_alone_is_picked_up(self) -> None:
        self.commands([{**self.COMMAND, "cwd": str(self.target)}])
        cues.tick(self.config)
        path = cues.crew_dir(self.config) / "commands.json"
        os.chmod(path, 0o644)
        self.assertTrue(any("refusing commands.json" in e for e in cues.tick(self.config)["errors"]))
        self.assertEqual(self.active_commands(), [("commands.json:backup", 0, 0)])
        os.chmod(path, 0o600)
        self.assertEqual(cues.tick(self.config)["errors"], [])
        self.assertEqual(self.active_commands(), [("commands.json:backup", 1, 1)])

    def test_an_accepted_commands_file_opened_up_by_chmod_alone_is_refused(self) -> None:
        self.commands([{**self.COMMAND, "cwd": str(self.target)}])
        cues.tick(self.config)
        self.assertEqual(self.active_commands(), [("commands.json:backup", 1, 1)])
        os.chmod(cues.crew_dir(self.config) / "commands.json", 0o666)
        self.assertTrue(any("refusing commands.json" in e for e in cues.tick(self.config)["errors"]))
        self.assertEqual(self.active_commands(), [("commands.json:backup", 0, 0)])

    def test_a_scoped_pause_keeps_a_shell_touched_pause_file(self) -> None:
        cue = self.add()
        cues.crew_dir(self.config).mkdir(parents=True, exist_ok=True)
        cues._paused_file(self.config).touch()
        cues.pause(self.config, chain="other")
        self.assertEqual(json.loads(cues._paused_file(self.config).read_text())["scopes"], ["all", "chain:other"])
        self.assertEqual(cues.tick(self.config, self.due_now(cue["id"]))["started"], [])

    def test_stale_run_files_and_old_denials_never_reach_a_new_run(self) -> None:
        self.profiles["default"] = {"stub": "silent", "timeout_s": 600}
        cue = self.add()
        runs = cues.runs_dir(self.config)
        runs.mkdir(parents=True)
        for number in range(1, 30):
            (runs / f"{number}.exit").write_text("0")
            self.denials[str(number)] = 9
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        self.wait_for(self.target / "env.json")
        cues.tick(self.config, now + 1)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "running")
        self.assertEqual(self.sql("select count(*) from target_locks")[0][0], 1)

    def test_a_reused_run_file_name_is_cleared_before_launch(self) -> None:
        self.profiles["default"] = {"stub": "silent", "timeout_s": 600}
        cue = self.add()
        runs = cues.runs_dir(self.config)
        runs.mkdir(parents=True)
        fixed = "0" * 32
        (runs / f"{fixed}.exit").write_text("0")
        now = self.due_now(cue["id"])
        with mock.patch.object(cues.uuid, "uuid4", return_value=mock.Mock(hex=fixed)):
            run_id = cues.tick(self.config, now)["started"][0]
        self.wait_for(self.target / "env.json")
        cues.tick(self.config, now + 1)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "running")

    def test_a_killed_wrapper_takes_its_process_group_with_it_before_the_retry(self) -> None:
        self.profiles["default"] = {"stub": "spawn", "timeout_s": 600}
        cue = self.add()
        now = self.due_now(cue["id"])
        run_id = cues.tick(self.config, now)["started"][0]
        self.wait_for(self.target / "child.pid")
        grandchild = int((self.target / "child.pid").read_text())
        pid = self.sql("select pid from runs where id=?", (run_id,))[0][0]
        os.kill(pid, signal.SIGKILL)
        cues._children.pop(pid).wait(timeout=10)
        cues.tick(self.config, now + 1)
        self.assertEqual(self.sql("select status from runs where id=?", (run_id,))[0][0], "lost")
        self.assertFalse(_alive(grandchild), "the old run's group outlived its wrapper into the retry")

    def test_the_guard_is_asked_about_the_claude_the_runs_launch(self) -> None:
        self.write("dispatcher.json", {"claude": "/opt/tools/claude"})
        seen = {}
        self.guard.guard_ready = lambda config, claude=None: (seen.setdefault("claude", claude), (True, ""))[1]
        cue = self.add()
        cues.tick(self.config, self.due_now(cue["id"]))
        self.assertEqual(seen["claude"], "/opt/tools/claude")

    def test_a_guard_without_a_claude_parameter_gets_it_through_the_env(self) -> None:
        self.write("dispatcher.json", {"claude": "/opt/tools/claude"})
        self.guard.guard_ready = lambda config: (os.environ.get(cues.CLAUDE_BIN_ENV) == "/opt/tools/claude", "wrong claude probed")
        cue = self.add()
        report = cues.tick(self.config, self.due_now(cue["id"]))
        self.assertEqual(len(report["started"]), 1, report["errors"])

    def test_the_installed_claude_path_is_the_default(self) -> None:
        with mock.patch.dict(os.environ, {cues.CLAUDE_BIN_ENV: "/opt/tools/claude"}):
            self.assertEqual(cues.settings(self.config)["claude"], "/opt/tools/claude")

    def test_deadman_restart_never_matches_cue_runs(self) -> None:
        procs = []
        for tail in ("run_cli.py cue runs", "run_cli.py cue run"):
            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", *tail.split()])
            self.addCleanup(proc.wait)
            self.addCleanup(proc.kill)
            procs.append(proc)
        time.sleep(0.2)
        self.assertEqual([cues._is_loop(proc.pid) for proc in procs], [False, True])

    def test_rotation_keeps_an_open_log_writing_to_the_live_file(self) -> None:
        self.state.mkdir(parents=True)
        log = self.state / "cue-run.log"
        with open(log, "ab", buffering=0) as held:
            held.write(b"x" * (cues.LOG_MAX_BYTES + 1))
            cues._upkeep_logs(None, self.config, {}, 0)
            held.write(b"after rotation\n")
        self.assertEqual(log.read_bytes(), b"after rotation\n")
        self.assertEqual(Path(f"{log}.1").stat().st_size, cues.LOG_MAX_BYTES + 1)


class ReadTests(CueTestCase):
    def test_read_functions_return_plain_dicts_and_say_when_there_is_no_store(self) -> None:
        self.assertFalse(cues.list_cues(self.config)["available"])
        cue = self.add(prompt="deploy with API_KEY=abcdef123456")
        cues.tick(self.config, self.due_now(cue["id"]))
        listed = cues.list_cues(self.config)
        self.assertIn("[redacted]", [item for item in listed["items"] if item["id"] == cue["id"]][0]["prompt"])
        self.assertTrue(all(isinstance(item, dict) for item in cues.queue_view(self.config)["items"]))
        self.assertTrue(cues.list_runs(self.config, cue_id=cue["id"])["items"])
        json.dumps([listed, cues.queue_view(self.config, include_finished=True), cues.list_runs(self.config)])

    def test_doctor_reports_a_local_timer_that_stopped(self) -> None:
        self.assertIsNone(cues.timer_health(self.config))
        self.write("os-entries.json", {"mode": "local", "entries": []})
        self.assertIn("never ticked", cues.timer_health(self.config))
        cues.tick(self.config)
        self.assertIsNone(cues.timer_health(self.config))
        self.assertIn("has not fired", cues.timer_health(self.config, now=int(time.time()) + 3600))
        self.sql("update heartbeat set at=?", (int(time.time()) - 3600,))
        from agent_workbench import scanners

        self.assertEqual([f.title for f in scanners.scan_cue_timer(self.config)], ["Cue timer is not firing"])


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(pid, 0), so ask ps for its state.
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


if __name__ == "__main__":
    unittest.main()
