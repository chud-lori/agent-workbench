from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_workbench import cues, mcp_server, proof, selfcue, subagent_caps, unattended
from test_cues import CueTestCase
from test_unattended import CREW_GUARD, SID, UnattendedCase

# Stands in for `claude -p --output-format stream-json`: replies with reply.txt from the run's folder.
STUB = r'''
import json, os, sys, time
mode = sys.argv[1]
with open("env.json", "w") as handle:
    json.dump({k: v for k, v in os.environ.items() if k.startswith("AGENT_WORKBENCH_")}, handle)
with open("argv.json", "w") as handle:
    json.dump(sys.argv, handle)
print(json.dumps({"type": "system", "subtype": "init"}), flush=True)
if mode == "slow":
    time.sleep(60)
if mode == "spawn":
    print(json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Agent", "input": {}}]}}))
reply = open("reply.txt").read() if os.path.exists("reply.txt") else "all done"
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": reply, "total_cost_usd": 0.1,
                  "modelUsage": {"m": {"inputTokens": 5}}}))
'''


def fence(*records: dict) -> str:
    return "Finished.\n```json\n" + json.dumps({"records": list(records)}) + "\n```\n"


class SelfCueCase(CueTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.stub.write_text(STUB)
        self.guard.file_ask = mock.Mock(return_value=7)
        self.guard.approval_hash = lambda action: "h"
        (self.target / "notes.md").write_text("one\ntwo\nthree\n")

    def folder(self, name: str) -> Path:
        path = self.root / name
        path.mkdir(exist_ok=True)
        return path

    def fake_run(self, depth: int, chain: str | None, target: Path | None = None, profile: str = "default") -> dict:
        """A finished run of a queue item at this depth, so a caller can claim to be it by run id."""
        now = int(time.time())
        conn = cues._open(self.config)
        with conn:
            cue = conn.execute(
                "insert into cues(kind, spec, target, profile, prompt, prompt_hash, created_by, created_by_kind, chain_id, "
                "depth, created_at) values('queue','{}',?,?,'parent work',?,'agent','agent',?,?,?)",
                (str(target or self.target), profile, cues._hash("parent work"), chain, depth, now),
            ).lastrowid
            item = conn.execute(
                "insert into queue(cue_id, fire_at, target, profile, prompt, prompt_hash, state, chain_id, depth, created_at) "
                "values(?,?,?,?,'parent work',?,'done',?,?,?)",
                (cue, now, str(target or self.target), profile, cues._hash("parent work"), chain, depth, now),
            ).lastrowid
            run = conn.execute(
                "insert into runs(queue_id, mode, started_at, status) values(?, 'headless', ?, 'ok')", (item, now)
            ).lastrowid
        conn.close()
        return {"AGENT_WORKBENCH_RUN_ID": str(run), "queue_id": item}

    def run_item(self, queue_id: int) -> sqlite3.Row:
        """Start the item, let it exit, reap it, and return its queue row."""
        self.sql("update queue set not_before=0 where id=?", (queue_id,))
        report = cues.tick(self.config)
        self.assertEqual(len(report["started"]), 1, report)
        self.wait_exit(report["started"][0])
        cues.tick(self.config)
        return self.sql("select * from queue where id=?", (queue_id,))[0]


class AgentCueTests(SelfCueCase):
    def test_an_agent_one_shot_fires_at_its_time_with_no_human(self) -> None:
        at = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + 120))
        set_ = selfcue.cue_set(self.config, str(self.target), "summarise the meeting notes", at=at, env={})
        self.assertEqual(set_["next_fire_local"], time.strftime("%a %d %b %Y %H:%M %Z", time.localtime(selfcue.parse_due(at))))
        self.assertEqual(cues.tick(self.config)["started"], [], "it fired before its time")
        (self.target / "reply.txt").write_text(fence({"claim": "read", "status": "done", "type": "cite", "cite": "notes.md:3"}))
        now = self.due_now(set_["cue_id"])
        report = cues.tick(self.config, now)
        self.assertEqual(len(report["started"]), 1)
        self.wait_exit(report["started"][0])
        cues.tick(self.config, now + 1)
        item = self.sql("select * from queue where cue_id=?", (set_["cue_id"],))[0]
        run = self.sql("select * from runs where queue_id=?", (item["id"],))[0]
        self.assertEqual((item["state"], run["proof"]), ("done", "proof_ok"))
        argv = json.loads((self.target / "argv.json").read_text())
        prompt = argv[argv.index("-p") + 1]
        self.assertTrue(prompt.startswith(f"[agent-workbench cue {set_['cue_id']}]\nsummarise"), prompt)
        self.assertIn("cue-run.md", prompt)
        env = json.loads((self.target / "env.json").read_text())
        self.assertEqual((env["AGENT_WORKBENCH_CUE_DEPTH"], env["AGENT_WORKBENCH_CHAIN_ID"]), ("0", set_["chain_id"]))

    def test_depth_four_is_refused_and_three_is_not(self) -> None:
        env = {"AGENT_WORKBENCH_RUN_ID": "999", "AGENT_WORKBENCH_CUE_DEPTH": "2", "AGENT_WORKBENCH_CHAIN_ID": "c1"}
        self.assertEqual(selfcue.queue_add(self.config, str(self.target), "third level", env=env)["depth"], 3)
        with self.assertRaisesRegex(cues.CueError, "depth 4 is over the limit of 3"):
            selfcue.queue_add(self.config, str(self.target), "fourth level", env={**env, "AGENT_WORKBENCH_CUE_DEPTH": "3"})

    def test_the_run_row_outranks_a_lower_depth_in_the_environment(self) -> None:
        run = self.fake_run(3, "c9")
        with self.assertRaisesRegex(cues.CueError, "depth 4"):
            selfcue.queue_add(self.config, str(self.target), "go deeper", env={**run, "AGENT_WORKBENCH_CUE_DEPTH": "0"})

    def test_a_run_is_found_by_its_run_key_where_the_store_has_one(self) -> None:
        conn = cues._open(self.config)
        with conn:
            conn.execute("alter table runs add column run_key text")
        conn.close()
        run = self.fake_run(3, "k1")
        self.sql("update runs set run_key='abc123' where id=?", (int(run["AGENT_WORKBENCH_RUN_ID"]),))
        with self.assertRaisesRegex(cues.CueError, "depth 4"):
            selfcue.queue_add(self.config, str(self.target), "go deeper", env={"AGENT_WORKBENCH_RUN_ID": "abc123"})
        self.assertEqual(selfcue.run_lineage(self.config, "abc123"), {"chain_id": "k1", "depth": 3})

    def test_a_to_b_to_a_is_refused(self) -> None:
        other = self.folder("other")
        base = {"AGENT_WORKBENCH_RUN_ID": "999", "AGENT_WORKBENCH_CHAIN_ID": "loop"}
        selfcue.queue_add(self.config, str(self.target), "do A", env={**base, "AGENT_WORKBENCH_CUE_DEPTH": "0"})
        selfcue.queue_add(self.config, str(other), "do B", env={**base, "AGENT_WORKBENCH_CUE_DEPTH": "1"})
        with self.assertRaisesRegex(cues.CueError, "would loop"):
            selfcue.queue_add(self.config, str(self.target), "do A", env={**base, "AGENT_WORKBENCH_CUE_DEPTH": "2"})

    def test_a_chain_holds_at_most_ten_items_a_day(self) -> None:
        env = {"AGENT_WORKBENCH_RUN_ID": "999", "AGENT_WORKBENCH_CHAIN_ID": "busy", "AGENT_WORKBENCH_CUE_DEPTH": "0"}
        for number in range(10):
            selfcue.queue_add(self.config, str(self.target), f"task {number}", env=env)
        with self.assertRaisesRegex(cues.CueError, "10 items in 24 hours"):
            selfcue.queue_add(self.config, str(self.target), "task 10", env=env)

    def test_rate_and_open_cue_caps(self) -> None:
        for number in range(20):
            selfcue.queue_add(self.config, str(self.target), f"job {number}", env={})
        with self.assertRaisesRegex(cues.CueError, "20 cues in the last hour"):
            selfcue.queue_add(self.config, str(self.target), "job 20", env={})
        for number in range(20, 50):
            self.sql("update cues set created_at=created_at-7200")
            selfcue.queue_add(self.config, str(self.target), f"job {number}", env={})
        self.sql("update cues set created_at=created_at-7200")
        with self.assertRaisesRegex(cues.CueError, "50 open cues"):
            selfcue.queue_add(self.config, str(self.target), "job 50", env={})

    def test_repeats_under_fifteen_minutes_are_refused(self) -> None:
        for schedule in ({"every": 600}, {"cron": "*/5 * * * *"}, {"cron": "0,10 * * * *"}):
            with self.assertRaisesRegex(cues.CueError, "every 15 minutes"):
                selfcue.cue_set(self.config, str(self.target), "poll the build", env={}, **schedule)
        self.assertIn("next_fire_local", selfcue.cue_set(self.config, str(self.target), "poll it", cron="*/15 * * * *", env={}))

    def test_a_run_cannot_widen_its_profile_or_leave_its_targets(self) -> None:
        self.profiles["wide"] = {"max_turns": 5, "timeout_s": 60}
        run = self.fake_run(0, None)
        with self.assertRaisesRegex(cues.CueError, "may only cue that profile"):
            selfcue.queue_add(self.config, str(self.target), "more", profile="wide", env=run)
        elsewhere = self.folder("elsewhere")
        with self.assertRaisesRegex(cues.CueError, "outside what this profile may target"):
            selfcue.queue_add(self.config, str(elsewhere), "more", env=run)
        self.profiles["default"]["may_target"] = [str(elsewhere)]
        added = selfcue.queue_add(self.config, str(elsewhere), "more", env=run)
        self.assertEqual(added["depth"], 1)
        parent_chain = self.sql("select chain_id from queue where id=?", (run["queue_id"],))[0][0]
        self.assertEqual(added["chain_id"], parent_chain, "the parent did not join the chain it started")

    def test_an_external_source_becomes_an_ask_and_does_not_run(self) -> None:
        held = selfcue.queue_add(self.config, str(self.target), "join the call", source_trust="external", env={})
        self.assertEqual((held["status"], held["ask_id"]), ("held", 7))
        self.assertEqual(self.guard.file_ask.call_args.args[2], "skip")
        self.assertEqual(cues.tick(self.config)["started"], [])
        self.assertEqual(self.sql("select count(*) from queue where cue_id=?", (held["cue_id"],))[0][0], 0)
        with self.assertRaisesRegex(cues.CueError, "not held on ask 8"):
            selfcue.release_cue(self.config, held["cue_id"], 8, True)
        released = selfcue.release_cue(self.config, held["cue_id"], 7, True)
        self.assertIsNotNone(released["queue_id"])

    def test_an_external_profile_run_cannot_claim_internal_trust(self) -> None:
        self.profiles["external"] = {"max_turns": 5, "timeout_s": 60}
        run = self.fake_run(0, None, profile="external")
        self.assertEqual(selfcue.queue_add(self.config, str(self.target), "follow up", env=run)["status"], "held")

    def test_commands_stay_human_only(self) -> None:
        added = selfcue.queue_add(self.config, str(self.target), "a task", env={})
        self.assertEqual(self.sql("select kind, created_by_kind from cues where id=?", (added["cue_id"],))[0][:], ("queue", "agent"))

    def test_an_expired_cue_does_not_fire(self) -> None:
        soon = int(time.time()) + 3600
        cue = selfcue.cue_set(self.config, str(self.target), "late check", every=900, expires_at=soon + 7200, env={})
        self.sql("update cues set expires_at=? where id=?", (int(time.time()) - 1, cue["cue_id"]))
        self.assertEqual(cues.tick(self.config, self.due_now(cue["cue_id"]))["fired"], [])


class WhenTests(SelfCueCase):
    def test_a_watch_fire_inherits_the_causing_runs_chain_and_depth(self) -> None:
        cue = selfcue.cue_set(self.config, str(self.target), "rebuild the index", when={"watch": 4}, env={})
        cause = self.fake_run(1, "w1")
        fired = selfcue.fire_when(self.config, cue["cue_id"], caused_by_run=cause["AGENT_WORKBENCH_RUN_ID"])
        self.assertEqual((fired["chain_id"], fired["depth"]), ("w1", 2))
        deep = self.fake_run(3, "w2")
        with self.assertRaisesRegex(cues.CueError, "depth 4"):
            selfcue.fire_when(self.config, cue["cue_id"], caused_by_run=deep["AGENT_WORKBENCH_RUN_ID"])
        self.assertEqual(selfcue.run_lineage(self.config, deep["AGENT_WORKBENCH_RUN_ID"]), {"chain_id": "w2", "depth": 3})

    def test_a_watch_loop_through_one_chain_is_refused(self) -> None:
        cue = selfcue.cue_set(self.config, str(self.target), "rebuild the index", when={"watch": 4}, env={})
        cause = self.fake_run(0, "w3")
        selfcue.fire_when(self.config, cue["cue_id"], caused_by_run=cause["AGENT_WORKBENCH_RUN_ID"])
        with self.assertRaisesRegex(cues.CueError, "would loop"):
            selfcue.fire_when(self.config, cue["cue_id"], chain_id="w3", depth=1)

    def test_when_after_waits_for_proof_not_a_claim(self) -> None:
        first = selfcue.queue_add(self.config, str(self.target), "write the notes", env={})
        then = selfcue.cue_set(self.config, str(self.target), "publish them", when={"after": first["queue_id"]}, env={})
        (self.target / "reply.txt").write_text(fence({"claim": "notes written", "status": "done", "type": "ref", "url": "https://example.com/x"}))
        item = self.run_item(first["queue_id"])
        run = self.sql("select proof, proof_errors from runs where queue_id=?", (first["queue_id"],))[0]
        self.assertEqual((item["state"], run["proof"]), ("done_unproven", "proof_warning"))
        self.assertIn("cannot be re-checked", run["proof_errors"])
        cues.tick(self.config)
        self.assertEqual(self.sql("select state, wait_reason from queue where id=?", (then["queue_id"],))[0][:], ("waiting", "depends_on"))

    def test_a_done_claim_with_no_evidence_is_a_warning(self) -> None:
        added = selfcue.queue_add(self.config, str(self.target), "write the notes", env={})
        (self.target / "reply.txt").write_text(fence({"claim": "all done", "status": "done", "type": "file"}))
        self.assertEqual(self.run_item(added["queue_id"])["state"], "done_unproven")
        run = self.sql("select proof, proof_errors from runs where queue_id=?", (added["queue_id"],))[0]
        self.assertEqual(run["proof"], "proof_warning")
        self.assertIn("names no evidence", run["proof_errors"])

    def test_no_fence_is_no_report_and_a_failed_record_fails_the_item(self) -> None:
        added = selfcue.queue_add(self.config, str(self.target), "write the notes", env={})
        self.assertEqual(self.run_item(added["queue_id"])["state"], "done_unproven")
        self.assertEqual(self.sql("select proof from runs where queue_id=?", (added["queue_id"],))[0][0], "no_report")
        again = selfcue.queue_add(self.config, str(self.target), "try again", env={})
        (self.target / "reply.txt").write_text(fence({"claim": "blocked on access", "status": "blocked", "type": "cite", "cite": "notes.md:1"}))
        self.assertEqual(self.run_item(again["queue_id"])["state"], "failed")

    def test_run_report_shows_proof_and_subagents(self) -> None:
        self.profiles["default"]["stub"] = "spawn"
        added = selfcue.queue_add(self.config, str(self.target), "write the notes", env={})
        self.run_item(added["queue_id"])
        report = selfcue.run_report(self.config, added["queue_id"])
        self.assertEqual(report["run"]["proof"], "no_report")
        self.assertEqual(report["run"]["subagents"], {"spawned": 1, "usage": {"m": {"inputTokens": 5}}})


class StartTests(SelfCueCase):
    def test_five_starts_with_two_slots_leave_two_running(self) -> None:
        self.write("dispatcher.json", {"max_concurrent": 2})
        self.profiles["default"]["stub"] = "slow"
        with mock.patch("os.cpu_count", return_value=4):
            results = [
                selfcue.start(self.config, {"cwd": str(self.folder(f"t{n}")), "prompt": f"task {n}"}, env={})
                for n in range(5)
            ]
        self.assertEqual([r["status"] for r in results], ["running", "running", "deferred", "deferred", "deferred"])
        self.assertEqual({r["reason"] for r in results[2:]}, {"capacity"})
        self.assertEqual(self.sql("select count(*) from runs where status='running'")[0][0], 2)

    def test_a_start_without_a_ready_guard_does_not_launch(self) -> None:
        self.guard.guard_ready = lambda config: (False, "PreToolUse hook crew-guard.sh is not installed")
        result = selfcue.start(self.config, {"cwd": str(self.target), "prompt": "do it"}, env={})
        self.assertEqual(result["status"], "deferred")
        self.assertIn("crew-guard.sh is not installed", result["reason"])
        self.assertEqual(self.sql("select count(*) from runs where mode='headless'")[0][0], 0)

    def test_unsafe_run_specs_are_refused_before_anything_is_queued(self) -> None:
        for spec, why in (
            ({"bare": True}, "--bare"), ({"permission_mode": "bypassPermissions"}, "dontAsk"),
            ({"host": "tmux"}, "member is named"), ({"host": "screen"}, "headless"), ({"max_budget_usd": 50}, "unknown RunSpec"),
        ):
            result = selfcue.start(self.config, {"cwd": str(self.target), "prompt": "do it", **spec}, env={})
            self.assertEqual(result["status"], "refused")
            self.assertIn(why, result["reason"])
        self.assertFalse(cues.crew_path(self.config).exists())

    def test_prompt_path_is_read_not_interpolated(self) -> None:
        path = self.root / "prompt.txt"
        path.write_text("$(touch pwned) check the build")
        result = selfcue.start(self.config, {"cwd": str(self.target), "prompt_path": str(path)}, env={})
        self.assertEqual(result["status"], "running")
        self.wait_exit(result["run_id"])
        argv = json.loads((self.target / "argv.json").read_text())
        self.assertIn("$(touch pwned) check the build", argv[argv.index("-p") + 1])
        self.assertFalse((self.target / "pwned").exists())


class CancelTests(SelfCueCase):
    def test_an_agent_cancels_only_its_own_or_its_chains(self) -> None:
        mine = selfcue.queue_add(self.config, str(self.target), "mine", env={"AGENT_WORKBENCH_RUN_ID": "5"})
        theirs = selfcue.queue_add(self.config, str(self.target), "theirs", env={"AGENT_WORKBENCH_RUN_ID": "6"})
        with self.assertRaisesRegex(cues.CueError, "not set by this agent"):
            selfcue.queue_cancel(self.config, theirs["queue_id"], env={"AGENT_WORKBENCH_RUN_ID": "5"})
        self.assertEqual(selfcue.queue_cancel(self.config, mine["queue_id"], env={"AGENT_WORKBENCH_RUN_ID": "5"})["cancelled_items"], 1)
        in_chain = {"AGENT_WORKBENCH_RUN_ID": "7", "AGENT_WORKBENCH_CHAIN_ID": theirs["chain_id"]}
        self.assertEqual(selfcue.cue_cancel(self.config, theirs["cue_id"], env=in_chain)["cancelled_items"], 1)
        self.assertEqual([c["id"] for c in selfcue.cue_list(self.config, env={"AGENT_WORKBENCH_RUN_ID": "5"})["items"]], [mine["cue_id"]])


class McpTests(SelfCueCase):
    def test_the_tools_are_listed_and_refusals_read_as_errors(self) -> None:
        for name in mcp_server.CUE_TOOLS:
            self.assertIn(name, mcp_server.TOOLS)
        with mock.patch.object(mcp_server, "default_config", return_value=self.config):
            out = mcp_server._cue_tool("queue_add", {"target": str(self.target), "prompt": "x y", "env": {
                "AGENT_WORKBENCH_RUN_ID": "1", "AGENT_WORKBENCH_CUE_DEPTH": "3"}})
            self.assertEqual(out["depth"], 0, "a caller-supplied env was honoured")
            refused = mcp_server._cue_tool("cue_set", {"target": str(self.target), "prompt": "x y", "every": 60})
        self.assertIn("every 15 minutes", refused["error"])


class ProofTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.cwd = self.root / "work"
        self.cwd.mkdir()
        (self.cwd / "a.txt").write_text("alpha\nbeta\n")
        (self.root / "secret.txt").write_text("outside\n")

    def check(self, record: dict, commands: list | None = None) -> str | None:
        return proof.verify({"claim": "c", "status": "done", **record}, str(self.cwd), commands or [])

    def test_file_needs_a_matching_sha256_inside_the_folder(self) -> None:
        digest = hashlib.sha256(b"alpha\nbeta\n").hexdigest()
        self.assertIsNone(self.check({"type": "file", "path": "a.txt", "sha256": digest}))
        self.assertIn("not the claimed", self.check({"type": "file", "path": "a.txt", "sha256": "0" * 64}))
        self.assertIn("needs sha256", self.check({"type": "file", "path": "a.txt"}))
        self.assertIn("inside the run's folder", self.check({"type": "file", "path": "../secret.txt", "sha256": digest}))

    def test_cite_resolves_path_and_line(self) -> None:
        self.assertIsNone(self.check({"type": "cite", "cite": "a.txt:2"}))
        self.assertIn("has 2 lines", self.check({"type": "cite", "cite": "a.txt:3"}))
        self.assertIn("not path:line", self.check({"type": "cite", "cite": "missing.txt:1"}))

    def test_command_reruns_only_a_declared_argv(self) -> None:
        declared = [[sys.executable, "-c"]]
        ok = f"{sys.executable} -c 'import sys; sys.exit(0)'"
        self.assertIsNone(self.check({"type": "command", "command": ok}, declared))
        self.assertIn("exited 3, not 0", self.check({"type": "command", "command": f"{sys.executable} -c 'raise SystemExit(3)'"}, declared))
        self.assertIsNone(self.check({"type": "command", "command": f"{sys.executable} -c 'raise SystemExit(3)'", "exit_code": 3}, declared))
        marker = self.cwd / "ran"
        self.assertIn("not declared", self.check({"type": "command", "command": f"touch {marker}"}, declared))
        self.assertFalse(marker.exists())

    def test_gh_state_is_re_read(self) -> None:
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text("#!/bin/sh\necho \"$@\" > \"$GH_ARGS\"\necho MERGED\n")
        gh.chmod(0o755)
        args = self.root / "gh-args"
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GH_ARGS": str(args)}):
            self.assertIsNone(self.check({"type": "gh", "gh": "pr:12", "state": "merged", "repo": "acme/widgets"}))
            self.assertIn("not 'OPEN'", self.check({"type": "gh", "gh": "pr:12", "state": "OPEN"}))
        self.assertEqual(args.read_text().split(), ["pr", "view", "12", "--json", "state", "-q", ".state"])
        self.assertIn("not pr:<n>", self.check({"type": "gh", "gh": "pr:1; rm -rf /", "state": "x"}))

    def test_an_unreadable_file_is_a_warning_not_a_crash(self) -> None:
        (self.cwd / "a.txt").chmod(0)
        self.addCleanup((self.cwd / "a.txt").chmod, 0o644)
        record = {"claim": "c", "status": "done", "type": "file", "path": "a.txt", "sha256": "0" * 64}
        verdict, problems, _ = proof.check(fence(record), str(self.cwd), [])
        self.assertEqual(verdict, "proof_warning")
        self.assertIn("could not re-check", problems[0])

    def test_a_ref_never_proves_done(self) -> None:
        self.assertIn("cannot be re-checked", self.check({"type": "ref", "note_id": 3}))

    def test_the_verdicts(self) -> None:
        cite = {"claim": "c", "status": "done", "type": "cite", "cite": "a.txt:1"}
        self.assertEqual(proof.check(fence(cite), str(self.cwd), [])[0], "proof_ok")
        self.assertEqual(proof.check(fence({**cite, "cite": "a.txt:9"}), str(self.cwd), [])[0], "proof_warning")
        self.assertEqual(proof.check("done, trust me", str(self.cwd), [])[0], "no_report")
        self.assertEqual(proof.check(fence({**cite, "status": "failed"}), str(self.cwd), []), ("proof_ok", [], True))


class SubagentCapTests(UnattendedCase):
    def test_caps_count_per_run_and_per_profile_window(self) -> None:
        profile = json.loads((Path(unattended.PROFILE_DIR) / "default.json").read_text())
        for _ in range(profile["subagents_per_run"]):
            self.assertIsNone(subagent_caps.spawn_check("run-a", "default", self.config))
        self.assertIn("this run has used 2 of its 2", subagent_caps.spawn_check("run-a", "default", self.config))
        for run in ("run-b", "run-b", "run-c", "run-c"):
            self.assertIsNone(subagent_caps.spawn_check(run, "default", self.config))
        self.assertIn("this hour has used 6 of its 6", subagent_caps.spawn_check("run-d", "default", self.config))
        conn = sqlite3.connect(self.state / "ledger.sqlite")
        with conn:
            conn.execute("update guard_counters set window_start=window_start-3600 where key='subagent:hour'")
        conn.close()
        self.assertIsNone(subagent_caps.spawn_check("run-d", "default", self.config))

    def test_the_hook_denies_a_spawn_past_the_run_cap(self) -> None:
        payload = {"session_id": SID, "tool_name": "Agent", "tool_input": {"prompt": "look around"}}
        env = {**self.run_env, "AGENT_WORKBENCH_PROFILE": "external"}
        out = self._hook(CREW_GUARD, payload, env)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("0 of its 0 subagent spawns", out["permissionDecisionReason"])
        self.assertEqual(self._rows("asks_pending")[0]["rule"], subagent_caps.RULE)
        self.assertIsNone(self._hook(CREW_GUARD, payload, {**self.run_env, "AGENT_WORKBENCH_PROFILE": "default"}))

    def test_a_run_with_no_profile_is_refused_a_spawn(self) -> None:
        payload = {"session_id": SID, "tool_name": "Agent", "tool_input": {"prompt": "look around"}}
        out = self._hook(CREW_GUARD, payload, self.run_env)["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")

    def test_an_interactive_session_is_not_capped(self) -> None:
        payload = {"session_id": SID, "tool_name": "Agent", "tool_input": {"prompt": "look around"}}
        self.assertIsNone(self._hook(CREW_GUARD, payload, {"AGENT_WORKBENCH_CREW": "alpha"}))


if __name__ == "__main__":
    unittest.main()
