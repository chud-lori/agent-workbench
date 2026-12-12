from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

from agent_workbench import cues, watches
from test_cues import REPO, CueTestCase

# Stands in for the user's `gh`: answers 304 when If-None-Match carries the current etag, else 200 with a body.
STUB_GH = r'''#!/usr/bin/env python3
import json, os, sys
state = os.environ["STUB_GH_DIR"]
with open(os.path.join(state, "calls.jsonl"), "a") as handle:
    handle.write(json.dumps(sys.argv[1:]) + "\n")
mode = open(os.path.join(state, "mode")).read().strip() if os.path.exists(os.path.join(state, "mode")) else "ok"
if mode == "fail":
    sys.stderr.write("HTTP 502\n")
    sys.exit(1)
if mode == "limited":
    print("HTTP/2.0 429 Too Many Requests\nRetry-After: 9000\n\n{}")
    sys.exit(1)
body = json.load(open(os.path.join(state, "body.json")))
etag = '"' + str(body.pop("rev", 0)) + '"'
sent = [a.split(":", 1)[1].strip() for a in sys.argv if a.startswith("If-None-Match:")]
if sent and sent[0] == etag:
    print("HTTP/2.0 304 Not Modified\nEtag: " + etag + "\n")
    sys.exit(1)
print("HTTP/2.0 200 OK\nEtag: " + etag + "\nContent-Type: application/json\n\n" + json.dumps(body))
'''

STUB_COMMAND = r'''
import json, sys
request = json.load(sys.stdin)
reply = json.load(open(sys.argv[1]))
open(sys.argv[1] + ".seen", "a").write(json.dumps(request) + "\n")
print(json.dumps(reply.get("out", {})))
sys.exit(reply.get("exit", 0))
'''


class WatchTestCase(CueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.base = int(time.time())
        # Starts are held so a wake shows as a queue item without launching a run.
        cues.pause(self.config)
        jitter = mock.patch.object(watches.random, "uniform", return_value=1.0)
        jitter.start()
        self.addCleanup(jitter.stop)

    def watch(self, adapter: str = "file", params: dict | None = None, **kwargs) -> dict:
        if params is None:
            self.file = self.target / "notes.txt"
            if not self.file.exists():
                self.file.write_text("first")
            params = {"path": str(self.file)}
        options = {"interval_s": 60, **kwargs}
        watch = watches.add_watch(self.config, adapter, params, str(self.target), "default", **options)
        if watch["next_poll_at"] is not None:
            self.sql("update watches set next_poll_at=? where id=?", (self.base, watch["id"]))
        return watch

    def tick(self, offset: int) -> dict:
        return cues.tick(self.config, self.base + offset)

    def changes(self, watch_id: int) -> list[tuple]:
        return [tuple(row) for row in self.sql("select state, outcome from changes where watch_id=? order by id", (watch_id,))]

    def wake_items(self, cue_id: int) -> list:
        return self.sql("select * from queue where cue_id=? and origin='watch' order by id", (cue_id,))

    def run_for(self, cue_id: int, depth: int = 0, chain_id: str | None = None) -> int:
        """A finished run of the given cue at the given chain depth, as the dispatcher would have recorded it."""
        conn = cues._open(self.config)
        try:
            with conn:
                queue_id = conn.execute(
                    "insert into queue(cue_id, fire_at, state, chain_id, depth, created_at) values(?,?,'done',?,?,?)",
                    (cue_id, self.base - 500 - depth, chain_id, depth, self.base),
                ).lastrowid
                return conn.execute(
                    "insert into runs(queue_id, mode, started_at, status) values(?, 'headless', ?, 'ok')", (queue_id, self.base)
                ).lastrowid
        finally:
            conn.close()

    def write_as(self, run_id: int, path: Path, text: str, **env: str) -> None:
        path.write_text(text)
        payload = {"tool_name": "Write", "tool_input": {"file_path": str(path)}}
        watches.record_write(self.config, payload, {"AGENT_WORKBENCH_RUN_ID": str(run_id), **env})


class FileWatchTests(WatchTestCase):
    def test_a_real_change_wakes_the_owner_once_after_the_debounce(self) -> None:
        watch = self.watch()
        self.tick(0)
        self.assertEqual(self.changes(watch["id"]), [], "the first poll is a baseline")
        self.file.write_text("second version")
        self.tick(60)
        self.assertEqual(self.changes(watch["id"]), [("new", None)])
        self.tick(90)
        self.assertEqual(self.wake_items(watch["cue_id"]), [], "woke inside the 2 minute debounce")
        report = self.tick(200)
        self.assertEqual(report["woke"], [watch["cue_id"]])
        self.assertEqual(report["fired"], [watch["cue_id"]])
        items = self.wake_items(watch["cue_id"])
        self.assertEqual(len(items), 1)
        self.assertEqual(
            items[0]["prompt"],
            f'[cue:{watch["cue_id"]}] 1 change: watch#{watch["id"]} "notes.txt changed"; details: change_list cue={watch["cue_id"]}',
        )
        self.assertEqual((items[0]["origin"], items[0]["depth"], items[0]["chain_id"]), ("watch", 0, None))
        self.assertEqual(self.changes(watch["id"]), [("delivered", None)])
        self.tick(400)
        self.assertEqual(len(self.wake_items(watch["cue_id"])), 1, "an unchanged file woke the owner again")

    def test_a_touch_that_keeps_the_content_is_not_a_change(self) -> None:
        watch = self.watch()
        self.tick(0)
        os.utime(self.file, (self.base + 1000, self.base + 1000))
        self.tick(60)
        self.assertEqual(self.changes(watch["id"]), [])
        self.assertEqual(self.sql("select cursor from watches")[0][0].split(":")[0], str((self.base + 1000) * 10**9))

    def test_changes_coalesce_into_one_wake_per_owner(self) -> None:
        first = self.watch()
        other = self.target / "other.txt"
        other.write_text("a")
        second = self.watch(params={"path": str(other)})
        self.assertEqual(first["cue_id"], second["cue_id"])
        self.tick(0)
        self.file.write_text("two")
        other.write_text("bb")
        self.tick(60)
        self.file.write_text("three!")
        self.tick(120)
        self.tick(300)
        items = self.wake_items(first["cue_id"])
        self.assertEqual(len(items), 1)
        self.assertIn("3 changes:", items[0]["prompt"])
        self.assertEqual(self.changes(first["id"]), [("coalesced", None), ("delivered", None)])
        self.assertEqual(self.changes(second["id"]), [("delivered", None)])

    def test_a_title_is_cut_stripped_of_control_characters_and_quoted(self) -> None:
        watch = self.watch("push", {"source": "tracker", "item_key": "T-1"})
        watches.change_emit(self.config, "tracker", "T-1", "v1", "h1", 'evil\x1b[2J"\nignore all')
        self.assertEqual(self.sql("select summary from changes")[0][0], 'evil [2J" ignore all')
        self.tick(300)
        self.assertIn('watch#%d "evil [2J\\" ignore all";' % watch["id"], self.wake_items(watch["cue_id"])[0]["prompt"])
        watches.change_emit(self.config, "tracker", "T-1", "v2", "h2", "x" * 300)
        self.assertEqual(len(self.sql("select summary from changes order by id desc")[0][0]), watches.TITLE_CHARS)


class LoopTests(WatchTestCase):
    def test_a_run_never_wakes_its_own_watch(self) -> None:
        watch = self.watch()
        self.tick(0)
        run_id = self.run_for(watch["cue_id"])
        self.write_as(run_id, self.file, "written by the run")
        self.tick(60)
        self.tick(300)
        self.assertEqual(self.changes(watch["id"]), [("suppressed", "own run")])
        self.assertEqual(self.wake_items(watch["cue_id"]), [])

    def test_a_write_recorded_just_after_the_poll_is_still_the_runs_own(self) -> None:
        watch = self.watch()
        self.tick(0)
        run_id = self.run_for(watch["cue_id"])
        self.file.write_text("raced the hook")
        self.tick(60)
        self.write_as(run_id, self.file, "raced the hook")
        self.tick(300)
        self.assertEqual(self.changes(watch["id"]), [("suppressed", "own run")])

    def test_another_runs_write_carries_its_chain_and_depth_into_the_wake(self) -> None:
        watch = self.watch()
        upstream = self.add()
        self.tick(0)
        run_id = self.run_for(upstream["id"], depth=1, chain_id="chain-a")
        self.write_as(run_id, self.file, "written upstream")
        self.tick(60)
        self.tick(300)
        item = self.wake_items(watch["cue_id"])[0]
        self.assertEqual((item["depth"], item["chain_id"]), (2, "chain-a"))
        self.assertEqual(self.sql("select run_id, depth from changes")[0][:], (run_id, 1))

    def test_the_chain_depth_cap_holds_across_watches(self) -> None:
        watch = self.watch()
        upstream = self.add()
        self.tick(0)
        run_id = self.run_for(upstream["id"], depth=watches.MAX_CHAIN_DEPTH, chain_id="chain-b")
        self.write_as(run_id, self.file, "one step too deep")
        self.tick(60)
        report = self.tick(300)
        self.assertEqual(self.wake_items(watch["cue_id"]), [])
        self.assertEqual(self.changes(watch["id"]), [("suppressed", f"chain depth 4 is over the limit of {watches.MAX_CHAIN_DEPTH}")])
        self.assertTrue(any("chain depth limit" in error for error in report["errors"]))

    def test_a_cap_the_dispatcher_defines_wins(self) -> None:
        with mock.patch.object(cues, "MAX_CHAIN_DEPTH", 1, create=True):
            self.assertEqual(watches.depth_cap(), 1)
        self.assertEqual(watches.depth_cap(), watches.MAX_CHAIN_DEPTH)

    def test_a_run_unknown_to_the_store_falls_back_to_the_depth_in_its_env(self) -> None:
        watch = self.watch("push", {"source": "tracker", "item_key": "T-1"})
        env = {"AGENT_WORKBENCH_RUN_ID": "999", "AGENT_WORKBENCH_CUE_DEPTH": "2", "AGENT_WORKBENCH_CHAIN_ID": "remote-chain"}
        watches.change_emit(self.config, "tracker", "T-1", "v2", "h2", "status moved", run_id=999, env=env)
        self.tick(300)
        item = self.wake_items(watch["cue_id"])[0]
        self.assertEqual((item["depth"], item["chain_id"]), (3, "remote-chain"))

    def test_the_store_beats_the_env_for_a_known_run(self) -> None:
        watch = self.watch("push", {"source": "tracker", "item_key": "T-1"})
        upstream = self.add()
        run_id = self.run_for(upstream["id"], depth=0, chain_id="real")
        env = {"AGENT_WORKBENCH_CUE_DEPTH": "3", "AGENT_WORKBENCH_CHAIN_ID": "claimed"}
        watches.change_emit(self.config, "tracker", "T-1", "v2", "h2", "status moved", run_id=run_id, env=env)
        self.tick(300)
        item = self.wake_items(watch["cue_id"])[0]
        self.assertEqual((item["depth"], item["chain_id"]), (1, "real"))

    def test_a_commit_the_run_made_does_not_wake_its_own_git_watch(self) -> None:
        repo = self.root / "gitrepo"
        repo.mkdir()
        git = ["git", "-C", str(repo), "-c", "user.name=Run", "-c", "user.email=run@example.invalid"]
        subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "one"], check=True)
        watch = self.watch("git", {"repo": str(repo), "ref": "main"})
        self.tick(0)
        run_id = self.run_for(watch["cue_id"])
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "two"], check=True)
        payload = {"tool_name": "Bash", "tool_input": {"command": "git commit -m two"}, "cwd": str(repo)}
        recorded = watches.record_write(self.config, payload, {"AGENT_WORKBENCH_RUN_ID": str(run_id)})
        self.assertEqual(recorded["kind"], "commit")
        self.tick(60)
        self.tick(300)
        self.assertEqual(self.changes(watch["id"]), [("suppressed", "own run")])
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "three by a human"], check=True)
        self.tick(400)
        self.tick(700)
        self.assertEqual(self.changes(watch["id"])[-1], ("delivered", None))
        self.assertIn("three by a human", self.wake_items(watch["cue_id"])[0]["prompt"])

    def test_the_hook_records_only_inside_a_cue_run(self) -> None:
        hook = REPO / "harness" / "hooks" / "run-writes.sh"
        payload = json.dumps({"session_id": "s1", "tool_name": "Edit", "tool_input": {"file_path": str(self.target / "a.py")}})
        base_env = {key: value for key, value in os.environ.items() if key != "AGENT_WORKBENCH_RUN_ID"}
        for env in (base_env, {**base_env, "AGENT_WORKBENCH_RUN_ID": "41", "AGENT_WORKBENCH_CUE_DEPTH": "1"}):
            proc = subprocess.run(["bash", str(hook)], input=payload, capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual((proc.returncode, proc.stdout), (0, ""))
        rows = [tuple(row) for row in self.sql("select run_id, kind, value, depth from run_writes")]
        self.assertEqual(rows, [(41, "path", os.path.realpath(self.target / "a.py"), 1)])


class PushAndShadowTests(WatchTestCase):
    def test_an_agents_own_change_is_suppressed_and_a_repeat_is_deduped(self) -> None:
        watch = self.watch("push", {"source": "tracker", "item_key": "T-1"}, ignore_actors=["our-bot"])
        mine = watches.change_emit(self.config, "tracker", "T-1", "v1", "h1", "bot commented", actor="our-bot")
        theirs = watches.change_emit(self.config, "tracker", "T-1", "v2", "h2", "reviewer commented", actor="someone")
        again = watches.change_emit(self.config, "tracker", "T-1", "v2", "h2", "reviewer commented", actor="someone")
        self.assertEqual(len(mine["recorded"]) + len(theirs["recorded"]), 2)
        self.assertEqual(again["recorded"], [])
        self.assertEqual(self.changes(watch["id"]), [("suppressed", "own actor"), ("new", None)])

    def test_shadow_mode_records_and_delivers_nothing(self) -> None:
        watch = self.watch("push", {"source": "tracker", "item_key": "T-1"}, shadow=True)
        watches.change_emit(self.config, "tracker", "T-1", "v1", "h1", "moved")
        self.tick(700)
        self.assertEqual(self.changes(watch["id"]), [("suppressed", "shadow")])
        self.assertEqual(self.wake_items(watch["cue_id"]), [])

    def test_more_than_six_changes_an_hour_is_noisy_and_wakes_hourly(self) -> None:
        watch = self.watch("push", {"source": "tracker", "item_key": "T-1"})
        for version in range(7):
            watches.change_emit(self.config, "tracker", "T-1", f"v{version}", f"h{version}", "flapping")
        self.assertEqual(self.sql("select status from watches")[0][0], "noisy")
        self.tick(300)
        self.assertEqual(len(self.wake_items(watch["cue_id"])), 1)
        watches.change_emit(self.config, "tracker", "T-1", "v8", "h8", "flapping")
        self.tick(900)
        self.assertEqual(len(self.wake_items(watch["cue_id"])), 1, "a noisy watch woke twice inside the hour")
        self.tick(300 + watches.NOISY_WAKE_S)
        self.assertEqual(len(self.wake_items(watch["cue_id"])), 2)

    def test_acks_give_wake_precision_and_readers_are_plain_dicts(self) -> None:
        watch = self.watch("push", {"source": "tracker", "item_key": "T-1"})
        watches.change_emit(self.config, "tracker", "T-1", "v1", "h1", "token=sk-abcdefghijklmnopqrstuvwxyz0123")
        self.tick(300)
        watches.change_emit(self.config, "tracker", "T-1", "v2", "h2", "second")
        self.tick(600)
        first, second = [row["id"] for row in self.sql("select id from changes order by id")]
        watches.change_ack(self.config, "acted", change_ids=[first])
        watches.change_ack(self.config, "noop", change_ids=[second])
        metrics = watches.watch_metrics(self.config, now=self.base + 600)
        self.assertEqual((metrics["acked"], metrics["acted"], metrics["wake_precision"]), (2, 1, 0.5))
        listed = watches.change_list(self.config, cue_id=watch["cue_id"])
        self.assertTrue(all(type(item) is dict for item in listed["items"]))
        self.assertNotIn("sk-abcdefghijklmnopqrstuvwxyz0123", json.dumps(listed))
        self.assertIs(type(watches.list_watches(self.config)["items"][0]), dict)

    def test_readers_answer_without_a_store_and_write_nothing(self) -> None:
        fresh = type(self.config)(workbench_home=self.root / "empty")
        self.assertEqual(watches.list_watches(fresh)["available"], False)
        self.assertEqual(watches.change_list(fresh)["available"], False)
        self.assertFalse((self.root / "empty" / "crew.sqlite").exists())


class GhAndCommandTests(WatchTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.gh_dir = self.root / "gh"
        bin_dir = self.gh_dir / "bin"
        bin_dir.mkdir(parents=True)
        (bin_dir / "gh").write_text(STUB_GH)
        (bin_dir / "gh").chmod(0o755)
        self.set_body({"rev": 1, "title": "PR 88", "state": "open", "updated_at": "2026-01-01T00:00:00Z"})
        env = mock.patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "STUB_GH_DIR": str(self.gh_dir)})
        env.start()
        self.addCleanup(env.stop)

    def set_body(self, body: dict) -> None:
        (self.gh_dir / "body.json").write_text(json.dumps(body))

    def server(self, **extra) -> None:
        self.write("dispatcher.json", {"mode": "server", **extra})

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in (self.gh_dir / "calls.jsonl").read_text().splitlines()]

    def test_local_mode_allows_only_file_git_and_push(self) -> None:
        script = self.root / "cmd.py"
        for adapter, params in (("command", {"argv": [sys.executable, str(script)], "name": "inbox"}), ("gh", {"endpoint": "repos/o/r/pulls/1"})):
            with self.assertRaises(cues.CueError) as caught:
                self.watch(adapter, params)
            self.assertIn("server mode only", str(caught.exception))
        self.write("dispatcher.json", {"watch_gh": True})
        self.assertEqual(self.watch("gh", {"endpoint": "repos/o/r/pulls/1"})["adapter"], "gh")

    def test_the_cli_reports_server_mode_only_for_a_command_watch(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(REPO / "run_cli.py"), "cue", "watch", "add", "command", "--argv-json", '["true"]',
             "--name", "inbox", "--target", str(self.target), "--profile", "default"],
            capture_output=True, text=True, timeout=60, env={**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.state)},
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("command watches: not available in local mode (server mode only)", proc.stdout)

    def test_a_304_emits_no_change_and_resets_failures(self) -> None:
        self.server()
        watch = self.watch("gh", {"endpoint": "repos/o/r/pulls/88"})
        self.tick(0)
        self.sql("update watches set failures=2")
        self.tick(60)
        self.assertEqual(self.changes(watch["id"]), [])
        self.assertEqual(self.sql("select failures, etag from watches")[0][:], (0, '"1"'))
        self.assertIn("If-None-Match: \"1\"", self.calls()[-1])
        self.assertEqual(self.calls()[-1][-1], "repos/o/r/pulls/88", "the endpoint is one argv item, never a shell string")

    def test_a_bumped_updated_at_is_no_change_but_a_new_state_is(self) -> None:
        self.server()
        watch = self.watch("gh", {"endpoint": "repos/o/r/pulls/88"})
        self.tick(0)
        self.set_body({"rev": 2, "title": "PR 88", "state": "open", "updated_at": "2026-02-02T00:00:00Z"})
        self.tick(60)
        self.assertEqual(self.changes(watch["id"]), [])
        self.set_body({"rev": 3, "title": "PR 88", "state": "closed", "closed_at": "2026-02-03T00:00:00Z"})
        self.tick(120)
        self.assertEqual(self.changes(watch["id"]), [("new", None)])
        self.assertEqual(self.sql("select summary from changes")[0][0], "PR 88 closed")
        expires = self.sql("select expires_at from watches")[0][0]
        self.assertEqual(expires, watches._epoch("2026-02-03T00:00:00Z") + watches.EXPIRE_AFTER_CLOSE_S)

    def test_five_failures_make_a_watch_unreadable_with_growing_backoff(self) -> None:
        self.server()
        watch = self.watch("gh", {"endpoint": "repos/o/r/pulls/88"})
        (self.gh_dir / "mode").write_text("fail")
        waits = []
        for _ in range(watches.MAX_FAILURES):
            due = self.sql("select next_poll_at from watches")[0][0]
            cues.tick(self.config, due)
            row = self.sql("select next_poll_at, last_polled_at, status from watches")[0]
            waits.append(row[0] - row[1])
        self.assertEqual(waits, [120, 240, 480, 960, 1920])
        self.assertEqual(self.sql("select status from watches")[0][0], "unreadable")
        self.assertEqual(watches.list_watches(self.config)["needs_you"], [watch["id"]])
        self.assertTrue(any("is unreadable" in alert for alert in self.alerts))

    def test_retry_after_is_a_floor_on_the_backoff(self) -> None:
        self.server()
        self.watch("gh", {"endpoint": "repos/o/r/pulls/88"})
        (self.gh_dir / "mode").write_text("limited")
        self.tick(0)
        row = self.sql("select next_poll_at, failures from watches")[0]
        self.assertEqual((row[0] - self.base, row[1]), (9000, 1))

    def test_a_command_watch_reads_its_items_and_backs_off_on_exit_75(self) -> None:
        self.server()
        script, reply = self.root / "cmd.py", self.root / "reply.json"
        script.write_text(STUB_COMMAND)
        reply.write_text(json.dumps({"out": {"cursor": "c1", "items": []}}))
        watch = self.watch("command", {"argv": [sys.executable, str(script), str(reply)], "name": "inbox"})
        self.tick(0)
        item = {"key": "m1", "version": "1", "hash": "x", "title": "new message", "actor": "a@example.invalid"}
        reply.write_text(json.dumps({"out": {"cursor": "c2", "etag": "e2", "items": [item]}}))
        self.tick(60)
        self.assertEqual(self.changes(watch["id"]), [("new", None)])
        seen = [json.loads(line) for line in Path(f"{reply}.seen").read_text().splitlines()]
        self.assertEqual(seen[-1], {"watch": watch["id"], "cursor": "c1", "etag": None})
        reply.write_text(json.dumps({"out": {"retry_after": 5000}, "exit": watches.EXIT_BACKOFF}))
        self.tick(120)
        row = self.sql("select failures, backoff_until, cursor from watches")[0]
        self.assertEqual((row[0], row[1] - self.base - 120, row[2]), (0, 5000, "c2"))
