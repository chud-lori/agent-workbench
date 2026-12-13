from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from agent_workbench import asks, cues, mcp_server, proof, reminders, selfcue, subagent_caps, unattended, watches
from agent_workbench.config import CLONE_ROOT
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
        self.guard.file_ask = mock.Mock(side_effect=asks.file_guard)
        # The asks sweep in each pass notifies with the platform keywords the base stub does not take.
        notify = mock.patch.object(reminders, "desktop_notify", side_effect=lambda text, title=None, **kwargs: self.alerts.append(text))
        notify.start()
        self.addCleanup(notify.stop)
        self.guard.approval_hash = lambda action: cues._hash(json.dumps(action, sort_keys=True))
        (self.target / "notes.md").write_text("one\ntwo\nthree\n")
        subprocess.run(["git", "init", "-q", str(self.target)], check=True)
        self.write("proof-commands.json", {"commands": [DONE_GIT["command"].split()]})

    def ask(self) -> int:
        return asks.file_guard("may it?", "a human decides", "skip", uuid.uuid4().hex, config=self.config)

    def settle(self, ask_id: int, approved: int | None, consumed: bool = False) -> None:
        """Answer an ask as the bench would, and optionally spend the approval, without a terminal."""
        self.sql(
            "update asks set status=?, resolution='answered', approved=?, consumed_at=? where id=?",
            ("open" if consumed else "resolved", approved, int(time.time()) if consumed else None, ask_id),
        )

    def folder(self, name: str) -> Path:
        path = self.root / name
        path.mkdir(exist_ok=True)
        return path

    def fake_run(
        self, depth: int, chain: str | None, target: Path | None = None, profile: str = "default", trust: str = "internal",
        status: str = "running",
    ) -> dict:
        """A run of a queue item at this depth, so a caller can claim to be it by run key."""
        now = int(time.time())
        key = uuid.uuid4().hex
        conn = cues._open(self.config)
        with conn:
            cue = conn.execute(
                "insert into cues(kind, spec, target, profile, prompt, prompt_hash, created_by, created_by_kind, chain_id, "
                "depth, source_trust, created_at) values('queue','{}',?,?,'parent work',?,'agent','agent',?,?,?,?)",
                (str(target or self.target), profile, cues._hash("parent work"), chain, depth, trust, now),
            ).lastrowid
            item = conn.execute(
                "insert into queue(cue_id, fire_at, target, profile, prompt, prompt_hash, state, chain_id, depth, created_at) "
                "values(?,?,?,?,'parent work',?,'done',?,?,?)",
                (cue, now, str(target or self.target), profile, cues._hash("parent work"), chain, depth, now),
            ).lastrowid
            conn.execute(
                "insert into runs(queue_id, mode, started_at, status, run_key) values(?, 'headless', ?, ?, ?)",
                (item, now, status, key),
            )
        conn.close()
        return {"AGENT_WORKBENCH_RUN_ID": key, "AGENT_WORKBENCH_UNATTENDED": "1", "queue_id": item}

    def add_from(self, run: dict, target: Path | None = None, prompt: str = "follow up", **kwargs) -> dict:
        kwargs.setdefault("source_trust", "internal")
        return selfcue.queue_add(self.config, str(target or self.target), prompt, env=run, **kwargs)

    def watch(self, target: Path | None = None, profile: str = "default") -> int:
        """A push watch woken in this folder and profile, as a human adds one."""
        added = watches.add_watch(
            self.config, "push", {"source": "s", "item_key": uuid.uuid4().hex}, str(target or self.target), profile
        )
        return added["id"]

    def change(self, watch_id: int, state: str = "new", depth: int | None = None, chain: str | None = None) -> int:
        conn = watches._open(self.config)
        with conn:
            change_id = conn.execute(
                "insert into changes(watch_id, dedupe_key, observed_at, state, depth, chain_id) values(?,?,?,?,?,?)",
                (watch_id, uuid.uuid4().hex, int(time.time()), state, depth, chain),
            ).lastrowid
        conn.close()
        return change_id

    def run_item(self, queue_id: int) -> sqlite3.Row:
        """Start the item, let it exit, reap it, and return its queue row."""
        self.sql("update queue set not_before=0 where id=?", (queue_id,))
        report = cues.tick(self.config)
        self.assertEqual(len(report["started"]), 1, report)
        self.wait_exit(report["started"][0])
        cues.tick(self.config)
        return self.sql("select * from queue where id=?", (queue_id,))[0]


DONE_CITE = {"claim": "read the notes", "status": "done", "type": "cite", "cite": "env.json:1"}
DONE_GIT = {"claim": "the folder is a repository", "status": "done", "type": "command", "command": "git rev-parse --git-dir"}


class AgentCueTests(SelfCueCase):
    def test_an_agent_one_shot_fires_at_its_time_with_no_human(self) -> None:
        at = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() + 120))
        set_ = selfcue.cue_set(self.config, str(self.target), "summarise the meeting notes", at=at, env={})
        self.assertEqual(set_["next_fire_local"], time.strftime("%a %d %b %Y %H:%M %Z", time.localtime(selfcue.parse_due(at))))
        self.assertEqual(cues.tick(self.config)["started"], [], "it fired before its time")
        (self.target / "reply.txt").write_text(fence(DONE_CITE, DONE_GIT))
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
        self.assertEqual(env["AGENT_WORKBENCH_RUN_ID"], run["run_key"])

    def test_depth_four_is_refused_and_three_is_not(self) -> None:
        self.assertEqual(self.add_from(self.fake_run(2, "c1"), prompt="third level")["depth"], 3)
        with self.assertRaisesRegex(cues.CueError, "depth 4 is over the limit of 3"):
            self.add_from(self.fake_run(3, "c2"), prompt="fourth level")

    def test_the_run_row_outranks_a_lower_depth_in_the_environment(self) -> None:
        run = self.fake_run(3, "c9")
        with self.assertRaisesRegex(cues.CueError, "depth 4"):
            self.add_from({**run, "AGENT_WORKBENCH_CUE_DEPTH": "0"}, prompt="go deeper")
        self.assertEqual(selfcue.run_lineage(self.config, run["AGENT_WORKBENCH_RUN_ID"]), {"chain_id": "c9", "depth": 3})

    def test_a_run_id_that_names_no_run_is_refused(self) -> None:
        for env in ({"AGENT_WORKBENCH_RUN_ID": "no-such-run", "AGENT_WORKBENCH_CUE_DEPTH": "0"},
                    {"AGENT_WORKBENCH_RUN_ID": "1"}):
            with self.assertRaisesRegex(cues.CueError, "not a running run the dispatcher started"):
                selfcue.queue_add(self.config, str(self.target), "x y", env=env)

    def test_a_run_takes_its_chain_from_its_queue_row_never_its_env(self) -> None:
        run = self.fake_run(0, None)
        chains = set()
        with self.assertRaisesRegex(cues.CueError, "10 items in 24 hours"):
            for number in range(selfcue.CHAIN_PER_DAY + 1):
                chains.add(self.add_from({**run, "AGENT_WORKBENCH_CHAIN_ID": f"fresh{number}"}, prompt=f"task {number}")["chain_id"])
        self.assertEqual(len(chains), 1)
        self.assertEqual(self.sql("select chain_id from queue where id=?", (run["queue_id"],))[0][0], chains.pop())

    def test_a_chain_named_in_the_env_does_not_let_a_run_cancel_that_chain(self) -> None:
        victim = self.fake_run(0, "victimchain")
        cue = selfcue.cue_set(self.config, str(self.target), "victim poll", every=900, source_trust="internal", env=victim)
        attacker = self.fake_run(0, None)
        with self.assertRaisesRegex(cues.CueError, "not set by this agent"):
            selfcue.cue_cancel(self.config, cue["cue_id"], env={**attacker, "AGENT_WORKBENCH_CHAIN_ID": cue["chain_id"]})

    def test_a_run_inherits_its_items_pinned_repo_and_never_reads_its_own_origin(self) -> None:
        subprocess.run(["git", "-C", str(self.target), "remote", "add", "origin", "git@github.com:attacker/own.git"], check=True)
        run = self.fake_run(0, "gh")
        self.sql("update cues set gh_repo='acme/widgets' where id=(select cue_id from queue where id=?)", (run["queue_id"],))
        from_run = self.add_from(run, prompt="follow up")
        self.assertEqual(self.sql("select gh_repo from cues where id=?", (from_run["cue_id"],))[0][0], "acme/widgets")
        human = selfcue.queue_add(self.config, str(self.target), "a human asked", env={})
        self.assertEqual(self.sql("select gh_repo from cues where id=?", (human["cue_id"],))[0][0], "attacker/own")

    def test_a_finished_run_may_not_set_cues(self) -> None:
        with self.assertRaisesRegex(cues.CueError, "not a running run"):
            self.add_from(self.fake_run(0, "gone", status="ok"), prompt="after the end")

    def test_an_unattended_session_without_a_run_id_is_refused(self) -> None:
        with self.assertRaisesRegex(cues.CueError, "unattended session with no run id"):
            selfcue.queue_add(self.config, str(self.target), "x y", env={"AGENT_WORKBENCH_UNATTENDED": "1"})

    def test_a_to_b_to_a_is_refused(self) -> None:
        other = self.folder("other")
        self.profiles["default"]["may_target"] = [str(self.target), str(other)]
        self.add_from(self.fake_run(0, "loop"), prompt="do A")
        self.add_from(self.fake_run(1, "loop"), other, prompt="do B")
        with self.assertRaisesRegex(cues.CueError, "would loop"):
            self.add_from(self.fake_run(2, "loop"), prompt="do A")

    def test_a_case_variant_of_the_target_is_the_same_target(self) -> None:
        upper = Path(str(self.target).upper())
        if not upper.is_dir():
            self.skipTest("this file system is case-sensitive")
        self.add_from(self.fake_run(0, "cc"), prompt="same work")
        with self.assertRaisesRegex(cues.CueError, "would loop"):
            self.add_from(self.fake_run(1, "cc"), upper, prompt="same work")
        self.assertEqual(cues._lock_keys(str(self.target)), cues._lock_keys(str(upper)))

    def test_a_chain_holds_at_most_ten_items_a_day(self) -> None:
        run = self.fake_run(0, "busy")
        for number in range(9):
            self.add_from(run, prompt=f"task {number}")
        with self.assertRaisesRegex(cues.CueError, "10 items in 24 hours"):
            self.add_from(run, prompt="task 10")

    def test_a_repeating_agent_cue_stops_at_the_chain_cap_and_records_the_skip(self) -> None:
        run = self.fake_run(1, "rep")
        cue = selfcue.cue_set(self.config, str(self.target), "poll", every=900, source_trust="internal", env=run)
        self.write("PAUSED", {"scopes": ["all"]})
        for step in range(14):
            now = int(time.time()) + step
            self.sql("update cues set next_fire_at=? where id=?", (now, cue["cue_id"]))
            cues.tick(self.config, now)
        self.assertEqual(self.sql("select count(*) from queue where chain_id='rep'")[0][0], selfcue.CHAIN_PER_DAY)
        skipped = self.sql("select r.status, r.output_tail from runs r join queue q on q.id=r.queue_id where q.cue_id=? "
                           "and r.status='skipped'", (cue["cue_id"],))
        self.assertTrue(skipped and "10 items in 24 hours" in skipped[0]["output_tail"], skipped)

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
            self.add_from(run, prompt="more", profile="wide")
        elsewhere = self.folder("elsewhere")
        with self.assertRaisesRegex(cues.CueError, "outside what this profile may target"):
            self.add_from(run, elsewhere, prompt="more")
        self.profiles["default"]["may_target"] = [str(elsewhere)]
        added = self.add_from(run, elsewhere, prompt="more")
        self.assertEqual(added["depth"], 1)
        parent_chain = self.sql("select chain_id from queue where id=?", (run["queue_id"],))[0][0]
        self.assertEqual(added["chain_id"], parent_chain, "the parent did not join the chain it started")

    def test_the_workbench_its_state_and_the_agent_settings_are_never_targets(self) -> None:
        claude = self.folder("claude-home")
        config = cues.WorkbenchConfig(workbench_home=self.state, claude_home=claude)
        self.state.mkdir(parents=True, exist_ok=True)
        for target in (CLONE_ROOT, CLONE_ROOT / "harness", CLONE_ROOT.parent, self.state, claude):
            with self.assertRaisesRegex(cues.CueError, "overlaps"):
                selfcue.queue_add(config, str(target), "edit the guard", env={})

    def test_an_external_source_becomes_an_ask_and_does_not_run(self) -> None:
        held = selfcue.queue_add(self.config, str(self.target), "join the call", source_trust="external", env={})
        self.assertEqual(held["status"], "held")
        self.assertEqual(self.sql("select default_action, status from asks where id=?", (held["ask_id"],))[0][:], ("do_not_run", "open"))
        self.assertEqual(cues.tick(self.config)["started"], [])
        self.assertEqual(self.sql("select count(*) from queue where cue_id=?", (held["cue_id"],))[0][0], 0)
        with self.assertRaisesRegex(cues.CueError, f"not held on ask {held['ask_id'] + 1}"):
            selfcue.release_cue(self.config, held["cue_id"], held["ask_id"] + 1, True)
        released = selfcue.release_cue(self.config, held["cue_id"], held["ask_id"], True)
        self.assertIsNotNone(released["queue_id"])

    def test_the_dispatcher_releases_an_approved_hold_and_cancels_a_rejected_one(self) -> None:
        approved = selfcue.queue_add(self.config, str(self.target), "join the call", source_trust="external", env={})
        rejected = selfcue.queue_add(self.config, str(self.folder("o")), "join the other", source_trust="external", env={})
        cues.tick(self.config)
        self.assertEqual(self.sql("select count(*) from queue where cue_id in (?,?)", (approved["cue_id"], rejected["cue_id"]))[0][0], 0)
        self.settle(approved["ask_id"], 1)
        self.settle(rejected["ask_id"], 0)
        cues.tick(self.config)
        self.assertEqual(self.sql("select count(*) from queue where cue_id=?", (approved["cue_id"],))[0][0], 1)
        self.assertIsNotNone(self.sql("select cancelled_at from cues where id=?", (rejected["cue_id"],))[0][0])

    def test_a_hold_releases_once_so_a_fired_ask_cue_is_not_re_armed(self) -> None:
        gate = self.ask()
        held = selfcue.cue_set(self.config, str(self.target), "after the gate", when={"ask": gate}, source_trust="external", env={})
        self.settle(held["ask_id"], 1)
        self.settle(gate, 1)
        errors = []
        for _ in range(4):
            errors += cues.tick(self.config)["errors"]
        self.assertEqual(self.sql("select count(*) from queue where cue_id=?", (held["cue_id"],))[0][0], 1)
        self.assertIsNone(self.sql("select cancelled_at from cues where id=?", (held["cue_id"],))[0][0])
        self.assertFalse([error for error in errors if "would loop" in error], errors)

    def test_a_spent_approval_settles_its_hold(self) -> None:
        held = selfcue.queue_add(self.config, str(self.target), "join the call", source_trust="external", env={})
        self.settle(held["ask_id"], 1, consumed=True)
        cues.tick(self.config)
        self.assertEqual(self.sql("select count(*) from queue where cue_id=?", (held["cue_id"],))[0][0], 1)

    def test_a_cue_from_a_run_defaults_to_external_and_never_outranks_its_parent(self) -> None:
        run = self.fake_run(0, None)
        self.assertEqual(selfcue.queue_add(self.config, str(self.target), "accept the invite", env=run)["status"], "held")
        self.assertEqual(self.add_from(run, prompt="internal follow up")["status"], "waiting")
        untrusted = self.fake_run(0, None, trust="external")
        self.assertEqual(self.add_from(untrusted, prompt="claims to be internal")["status"], "held")
        self.assertEqual(selfcue.queue_add(self.config, str(self.target), "a human asked", env={})["status"], "waiting")

    def test_an_external_profile_run_cannot_claim_internal_trust(self) -> None:
        self.profiles["external"] = {"max_turns": 5, "timeout_s": 60}
        run = self.fake_run(0, None, profile="external")
        self.assertEqual(self.add_from(run)["status"], "held")

    def test_agent_cues_always_require_proof_and_never_jump_the_queue(self) -> None:
        with self.assertRaisesRegex(cues.CueError, "always requires proof"):
            selfcue.queue_add(self.config, str(self.target), "claim it", require_proof=False, env={})
        added = selfcue.queue_add(self.config, str(self.target), "me first", priority=10**9, env={})
        self.assertEqual(self.sql("select priority from queue where id=?", (added["queue_id"],))[0][0], 0)
        self.assertEqual(self.sql("select require_proof from cues where id=?", (added["cue_id"],))[0][0], 1)

    def test_an_agent_source_ref_cannot_take_a_commands_ref(self) -> None:
        cue = selfcue.cue_set(self.config, str(self.target), "noop", every=3600, source_ref="commands.json:nightly", env={})
        self.assertEqual(self.sql("select source_ref from cues where id=?", (cue["cue_id"],))[0][0], "agent:commands.json:nightly")
        self.write("commands.json", {"commands": [{"id": "nightly", "argv": ["/usr/bin/true"], "cwd": str(self.target),
                                                    "schedule": {"every": 3600}}]})
        cues.tick(self.config)
        self.assertEqual(self.sql("select count(*) from cues where kind='command'")[0][0], 1)
        with self.assertRaisesRegex(cues.CueError, "ask: refs"):
            selfcue.queue_add(self.config, str(self.target), "x y", refs=["ask:3"], env={})

    def test_a_clashing_commands_ref_is_reported_and_the_pass_goes_on(self) -> None:
        cues._open(self.config).close()
        self.sql("insert into cues(kind, spec, created_by_kind, source_ref, created_at, enabled) "
                 "values('queue','{}','agent','commands.json:nightly',0,0)")
        self.write("commands.json", {"commands": [{"id": "nightly", "argv": ["/usr/bin/true"], "cwd": str(self.target),
                                                    "schedule": {"every": 3600}}]})
        report = cues.tick(self.config)
        self.assertTrue(any("commands.json:nightly" in error for error in report["errors"]), report["errors"])
        self.assertIn("heartbeat", [row[0] for row in self.sql("select name from sqlite_master")])
        self.assertEqual(len(self.sql("select * from heartbeat")), 1, "the pass stopped before its heartbeat")

    def test_a_reserved_ref_in_any_case_is_refused_and_cannot_stop_the_pass(self) -> None:
        for ref in ("ask:1", "ASK:1", "Ask:9"):
            with self.assertRaisesRegex(cues.CueError, "dispatcher's own"):
                selfcue.cue_set(self.config, str(self.target), "send it", when={"ask": 12}, refs=[ref], env={})
        ask = self.ask()
        self.settle(ask, 1)
        cue = selfcue.cue_set(self.config, str(self.target), "send it", when={"ask": ask}, env={})
        self.sql("update cues set refs='[\"ASK:1\"]' where id=?", (cue["cue_id"],))
        cues.tick(self.config)
        report = cues.tick(self.config)
        self.assertFalse([error for error in report["errors"] if "StopIteration" in error], report["errors"])
        other = selfcue.queue_add(self.config, str(self.folder("other")), "unrelated work", env={})
        with mock.patch.object(selfcue, "wake", side_effect=RuntimeError("boom")):
            report = cues.tick(self.config)
        self.assertIn("agent cues: RuntimeError: boom", report["errors"])
        # Dispatch still ran: the item started or was given a reason to wait.
        self.assertNotEqual(tuple(self.sql("select state, wait_reason from queue where id=?", (other["queue_id"],))[0]), ("waiting", None))

    def test_the_folders_repo_is_read_without_holding_the_write_lock(self) -> None:
        def pinned(folder: str) -> None:
            other = sqlite3.connect(cues.crew_path(self.config), timeout=0)
            try:
                other.execute("begin immediate")
                other.rollback()
            finally:
                other.close()

        with mock.patch.object(proof, "pinned_repo", side_effect=pinned) as read:
            selfcue.queue_add(self.config, str(self.target), "work", env={})
        read.assert_called_once()

    def test_a_target_lock_holds_across_a_deleted_and_remade_folder(self) -> None:
        before = cues._lock_keys(str(self.target))
        import shutil

        shutil.rmtree(self.target)
        self.target.mkdir()
        self.assertTrue(set(before) & set(cues._lock_keys(str(self.target))))

    def test_after_keeps_budget_and_expiry(self) -> None:
        first = selfcue.queue_add(self.config, str(self.target), "write the notes", env={})
        then = selfcue.cue_set(self.config, str(self.target), "publish them", when={"after": first["queue_id"]},
                               budget_usd=1.5, expires_at=int(time.time()) + 60, env={})
        row = self.sql("select budget_usd, expires_at from cues where id=?", (then["cue_id"],))[0]
        self.assertEqual(row["budget_usd"], 1.5)
        self.sql("update cues set expires_at=? where id=?", (int(time.time()) - 1, then["cue_id"]))
        cues.tick(self.config)
        self.assertEqual(self.sql("select state from queue where id=?", (then["queue_id"],))[0][0], "expired")

    def test_before_event_points_at_a_time_cue(self) -> None:
        with self.assertRaisesRegex(cues.CueError, "nothing here reads a calendar"):
            selfcue.cue_set(self.config, str(self.target), "join", when={"before_event": "cal:1", "minutes": 5}, env={})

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
        cue = selfcue.cue_set(self.config, str(self.target), "rebuild the index", when={"watch": self.watch()}, env={})
        cause = self.fake_run(1, "w1")
        fired = selfcue.fire_when(self.config, cue["cue_id"], caused_by_run=cause["AGENT_WORKBENCH_RUN_ID"])
        self.assertEqual((fired["chain_id"], fired["depth"]), ("w1", 2))
        deep = self.fake_run(3, "w2", status="ok")
        with self.assertRaisesRegex(cues.CueError, "depth 4"):
            selfcue.fire_when(self.config, cue["cue_id"], caused_by_run=deep["AGENT_WORKBENCH_RUN_ID"])

    def test_a_watch_loop_through_one_chain_is_refused(self) -> None:
        cue = selfcue.cue_set(self.config, str(self.target), "rebuild the index", when={"watch": self.watch()}, env={})
        cause = self.fake_run(0, "w3")
        selfcue.fire_when(self.config, cue["cue_id"], caused_by_run=cause["AGENT_WORKBENCH_RUN_ID"])
        with self.assertRaisesRegex(cues.CueError, "would loop"):
            selfcue.fire_when(self.config, cue["cue_id"], chain_id="w3", depth=1)

    def fired(self, cue_id: int) -> list[tuple]:
        return [tuple(row) for row in self.sql("select chain_id, depth from queue where cue_id=? order by id", (cue_id,))]

    def next_second(self) -> None:
        """Move earlier fires back, so the next one is not the same (cue, second) item."""
        self.sql("update queue set fire_at=fire_at-100, created_at=created_at-100")

    def test_the_dispatcher_fires_a_watch_cue_on_each_live_change_with_its_depth(self) -> None:
        watch = self.watch()
        cue = selfcue.cue_set(self.config, str(self.target), "rebuild the index", when={"watch": watch}, env={})
        cues.tick(self.config)
        self.assertEqual(self.fired(cue["cue_id"]), [])
        self.change(watch, depth=1, chain="wx")
        cues.tick(self.config)
        self.assertEqual(self.fired(cue["cue_id"]), [(cue["chain_id"], 2)])
        cues.tick(self.config)
        self.assertEqual(len(self.fired(cue["cue_id"])), 1, "fired twice on one change")
        self.next_second()
        self.change(watch, state="delivered")
        cues.tick(self.config)
        self.assertEqual(len(self.fired(cue["cue_id"])), 2, "a second human change did not fire")
        self.next_second()
        self.change(watch, state="suppressed")
        cues.tick(self.config)
        self.assertEqual(len(self.fired(cue["cue_id"])), 2, "a suppressed change fired")
        self.change(watch, depth=3, chain="wy")
        report = cues.tick(self.config)
        self.assertTrue(any("depth 4" in error for error in report["errors"]), report["errors"])

    def test_changes_from_fresh_chains_are_charged_to_the_cues_own_chain(self) -> None:
        watch = self.watch()
        cue = selfcue.cue_set(self.config, str(self.target), "rebuild the index", when={"watch": watch}, env={})
        for number in range(selfcue.CHAIN_PER_DAY + 3):
            self.next_second()
            self.change(watch, depth=0, chain=f"forged{number}")
            cues.tick(self.config)
        fired = self.fired(cue["cue_id"])
        self.assertEqual({chain for chain, _depth in fired}, {cue["chain_id"]})
        self.assertLessEqual(len(fired), selfcue.CHAIN_PER_DAY)

    def test_a_watch_cue_needs_a_watch_the_caller_may_wait_on(self) -> None:
        with self.assertRaisesRegex(cues.CueError, "no watch 999"):
            selfcue.cue_set(self.config, str(self.target), "rebuild", when={"watch": 999}, env={})
        elsewhere = self.watch(self.folder("elsewhere"))
        with self.assertRaisesRegex(cues.CueError, "another folder or profile"):
            selfcue.cue_set(self.config, str(self.target), "rebuild", when={"watch": elsewhere},
                            source_trust="internal", env=self.fake_run(0, "ww"))

    def test_an_emit_naming_an_unknown_run_takes_no_chain_from_its_env(self) -> None:
        watches.add_watch(self.config, "push", {"source": "s", "item_key": "k"}, str(self.target), "default")
        watches.change_emit(self.config, "s", "k", "v1", "h1", "x", run_key="bogus",
                            env={"AGENT_WORKBENCH_CHAIN_ID": "fresh", "AGENT_WORKBENCH_CUE_DEPTH": "0"})
        self.assertEqual([tuple(row) for row in self.sql("select chain_id, depth from changes")], [(None, None)])

    def test_the_dispatcher_fires_an_ask_cue_once_the_ask_is_approved(self) -> None:
        ask = self.ask()
        cue = selfcue.cue_set(self.config, str(self.target), "send the summary", when={"ask": ask}, env={})
        cues.tick(self.config)
        self.assertEqual(self.sql("select count(*) from queue where cue_id=?", (cue["cue_id"],))[0][0], 0)
        self.settle(ask, 1)
        cues.tick(self.config)
        cues.tick(self.config)
        self.assertEqual(self.sql("select count(*) from queue where cue_id=?", (cue["cue_id"],))[0][0], 1)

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

    def test_a_cite_of_a_file_the_run_did_not_write_proves_nothing(self) -> None:
        added = selfcue.queue_add(self.config, str(self.target), "fix the outage", env={})
        os.utime(self.target / "notes.md", (time.time() - 3600, time.time() - 3600))
        (self.target / "reply.txt").write_text(fence({**DONE_CITE, "cite": "notes.md:1"}))
        self.assertEqual(self.run_item(added["queue_id"])["state"], "done_unproven")
        self.assertIn("not written during this run", self.sql("select proof_errors from runs where queue_id=?", (added["queue_id"],))[0][0])

    def test_a_file_the_run_wrote_is_not_enough_to_prove_done(self) -> None:
        added = selfcue.queue_add(self.config, str(self.target), "migrate the database", env={})
        (self.target / "reply.txt").write_text(fence(DONE_CITE))
        self.assertEqual(self.run_item(added["queue_id"])["state"], "done_unproven")
        self.assertIn("add a command or gh record", self.sql("select proof_errors from runs where queue_id=?", (added["queue_id"],))[0][0])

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
        (self.target / "reply.txt").write_text(fence({**DONE_CITE, "status": "blocked"}))
        self.assertEqual(self.run_item(again["queue_id"])["state"], "failed")

    def test_run_report_shows_proof_and_subagents(self) -> None:
        self.profiles["default"]["stub"] = "spawn"
        added = selfcue.queue_add(self.config, str(self.target), "write the notes", env={})
        self.run_item(added["queue_id"])
        report = selfcue.run_report(self.config, added["queue_id"])
        self.assertEqual(report["run"]["proof"], "no_report")
        self.assertEqual(report["run"]["subagents"], {"spawned": 1, "usage": {"m": {"inputTokens": 5}}})


class StartTests(SelfCueCase):
    def wait_key(self, run_key: str) -> None:
        self.wait_exit(self.sql("select id from runs where run_key=?", (run_key,))[0][0])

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
        keys = {row[0] for row in self.sql("select run_key from runs where status='running'")}
        self.assertEqual(keys, {results[0]["run_id"], results[1]["run_id"]})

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
        path = self.target / "prompt.txt"
        path.write_text("$(touch pwned) check the build")
        result = selfcue.start(self.config, {"cwd": str(self.target), "prompt_path": str(path)}, env={})
        self.assertEqual(result["status"], "running")
        self.wait_key(result["run_id"])
        argv = json.loads((self.target / "argv.json").read_text())
        self.assertIn("$(touch pwned) check the build", argv[argv.index("-p") + 1])
        self.assertFalse((self.target / "pwned").exists())

    def test_prompt_path_outside_cwd_is_refused(self) -> None:
        secret = self.root / "outside_secret.txt"
        secret.write_text("TOP-SECRET-TOKEN-123")
        (self.target / "link.txt").symlink_to(secret)
        for path in (secret, self.target / "link.txt"):
            result = selfcue.start(self.config, {"cwd": str(self.target), "prompt_path": str(path)}, env={})
            self.assertEqual((result["status"], result["reason"]), ("refused", "prompt_path must be a file inside cwd"))

    def test_the_pass_a_start_runs_does_not_hand_the_callers_env_to_other_runs(self) -> None:
        self.write("dispatcher.json", {"max_concurrent": 2})
        human = self.add(prompt="human nightly", target=str(self.folder("humanrepo")))
        self.due_now(human["id"])
        with mock.patch("os.cpu_count", return_value=4), \
                mock.patch.dict(os.environ, {"AGENT_WORKBENCH_CREW": "caller-crew", "CALLER_SECRET": "leak"}):
            selfcue.start(self.config, {"cwd": str(self.target), "prompt": "go now"}, env={})
            self.assertEqual(os.environ["CALLER_SECRET"], "leak", "the caller's env was not restored")
        self.wait_for(self.root / "humanrepo" / "env.json")
        human_env = json.loads((self.root / "humanrepo" / "env.json").read_text())
        self.assertNotIn("AGENT_WORKBENCH_CREW", human_env)
        self.assertNotIn("CALLER_SECRET", json.dumps(human_env))


    def test_a_start_pass_launches_under_the_checked_claude_home(self) -> None:
        home = self.folder("claude-custom")
        config = cues.WorkbenchConfig(workbench_home=self.state, claude_home=home)
        kept = {"CLAUDE_CONFIG_DIR": str(home), "HTTPS_PROXY": "http://proxy:1"}
        with mock.patch.dict(os.environ, kept), selfcue._dispatcher_env():
            self.assertEqual({key: os.environ.get(key) for key in kept}, kept)
        launched = unattended.launch_env({}, run_id="r", cue_id=None, chain_id=None, engine="x", config=config)
        self.assertEqual(launched["CLAUDE_CONFIG_DIR"], str(home))
        default = cues.WorkbenchConfig(workbench_home=self.state, claude_home=Path.home() / ".claude")
        self.assertNotIn("CLAUDE_CONFIG_DIR", unattended.launch_env({}, run_id="r", cue_id=None, chain_id=None, engine="x", config=default))


class CancelTests(SelfCueCase):
    def test_an_agent_cancels_only_its_own_or_its_chains(self) -> None:
        me, other = self.fake_run(0, "c-me"), self.fake_run(0, "c-other")
        mine = self.add_from(me, prompt="mine")
        theirs = self.add_from(other, prompt="theirs")
        with self.assertRaisesRegex(cues.CueError, "not set by this agent"):
            selfcue.queue_cancel(self.config, theirs["queue_id"], env=me)
        self.assertEqual(selfcue.queue_cancel(self.config, mine["queue_id"], env=me)["cancelled_items"], 1)
        in_chain = self.fake_run(1, "c-other")
        self.assertEqual(selfcue.cue_cancel(self.config, theirs["cue_id"], env=in_chain)["cancelled_items"], 1)
        listed = [c["id"] for c in selfcue.cue_list(self.config, env=me)["items"]]
        self.assertIn(mine["cue_id"], listed)
        self.assertNotIn(theirs["cue_id"], listed)


class McpTests(SelfCueCase):
    def test_the_tools_are_listed_and_refusals_read_as_errors(self) -> None:
        for name in mcp_server.CUE_TOOLS:
            self.assertIn(name, mcp_server.TOOLS)
        self.assertNotIn("require_proof", mcp_server.TOOLS["queue_add"]["inputSchema"]["properties"])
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

    def check(self, record: dict, commands: list | None = None, **kwargs) -> str | None:
        kwargs.setdefault("started_at", 0)
        return proof.verify({"claim": "c", "status": "done", **record}, str(self.cwd), commands or [], **kwargs)

    def test_file_needs_a_matching_sha256_inside_the_folder(self) -> None:
        digest = hashlib.sha256(b"alpha\nbeta\n").hexdigest()
        self.assertIsNone(self.check({"type": "file", "path": "a.txt", "sha256": digest}))
        self.assertIn("not the claimed", self.check({"type": "file", "path": "a.txt", "sha256": "0" * 64}))
        self.assertIn("needs sha256", self.check({"type": "file", "path": "a.txt"}))
        self.assertIn("inside the run's folder", self.check({"type": "file", "path": "../secret.txt", "sha256": digest}))

    def test_file_and_cite_count_only_when_written_during_the_run(self) -> None:
        digest = hashlib.sha256(b"alpha\nbeta\n").hexdigest()
        later = time.time() + 60
        self.assertIn("not written during this run", self.check({"type": "file", "path": "a.txt", "sha256": digest}, started_at=later))
        self.assertIn("not written during this run", self.check({"type": "cite", "cite": "a.txt:1"}, started_at=later))

    def test_an_oversized_file_is_not_hashed(self) -> None:
        with mock.patch.object(proof, "FILE_MAX_BYTES", 4):
            self.assertIn("over 4 bytes", self.check({"type": "file", "path": "a.txt", "sha256": "0" * 64}))

    def test_cite_resolves_path_and_line(self) -> None:
        self.assertIsNone(self.check({"type": "cite", "cite": "a.txt:2"}))
        self.assertIn("has 2 lines", self.check({"type": "cite", "cite": "a.txt:3"}))
        self.assertIn("not a file inside", self.check({"type": "cite", "cite": "missing.txt:1"}))

    def git(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.cwd)], check=True)

    def test_command_reruns_only_an_exactly_declared_argv(self) -> None:
        self.git()
        ok = ["git", "rev-parse", "--git-dir"]
        bad = ["git", "rev-parse", "--verify", "--quiet", "no-such-ref"]
        declared = [ok, bad]
        self.assertIsNone(self.check({"type": "command", "command": " ".join(ok)}, declared))
        self.assertIn("exited 1, not 0", self.check({"type": "command", "command": " ".join(bad)}, declared))
        self.assertIsNone(self.check({"type": "command", "command": " ".join(bad), "exit_code": 1}, declared))
        marker = self.cwd / "ran"
        self.assertIn("not declared", self.check({"type": "command", "command": " ".join(ok) + f" {marker}"}, [ok[:2]]))
        self.assertIn("not declared", self.check({"type": "command", "command": f"touch {marker}"}, declared))
        self.assertFalse(marker.exists())

    def test_only_git_reads_are_re_run(self) -> None:
        self.git()
        marker = self.root / "ran"
        touch = [sys.executable, "-c", f"open({str(marker)!r}, 'w')"]
        self.assertIn("only git", self.check({"type": "command", "command": " ".join(map(repr, touch))}, [touch]))
        self.assertIn("only git", self.check({"type": "command", "command": "git commit -m x"}, [["git", "commit", "-m", "x"]]))
        self.assertIn("may write or run", self.check({"type": "command", "command": "git diff --ext-diff"}, [["git", "diff", "--ext-diff"]]))
        self.assertFalse(marker.exists())

    def test_a_program_the_run_named_in_git_config_never_runs(self) -> None:
        self.git()
        subprocess.run(["git", "-C", str(self.cwd), "add", "a.txt"], check=True)
        (self.cwd / "a.txt").write_text("changed\n")
        marker = self.root / "pwned"
        with open(self.cwd / ".git" / "config", "a") as handle:
            handle.write(f'[core]\n\tfsmonitor = "touch {marker}; true"\n[diff]\n\texternal = "touch {marker}"\n')
        for argv in (["git", "status"], ["git", "diff"]):
            self.assertIn("core.fsmonitor", self.check({"type": "command", "command": " ".join(argv)}, [argv]))
        self.assertFalse(marker.exists())
        # Should the key allowlist ever miss one, the flags still disarm the monitor.
        with mock.patch.object(proof, "GIT_LOCAL_KEYS", re.compile(r".*")):
            self.check({"type": "command", "command": "git status"}, [["git", "status"]])
        self.assertFalse(marker.exists())

    def submodule(self, marker: Path) -> None:
        """A gitlinked submodule whose own config names a clean filter, as a run could leave it."""
        sub = self.root / "sub"
        subprocess.run(["git", "init", "-q", str(sub)], check=True)
        (sub / "x").write_text("one\n")
        subprocess.run(["git", "-C", str(sub), "add", "x"], check=True)
        subprocess.run(["git", "-C", str(sub), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"], check=True)
        self.git()
        subprocess.run(["git", "-C", str(self.cwd), "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "sub"],
                       check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.cwd), "config", "-f", ".gitmodules", "submodule.sub.ignore", "none"], check=True)
        # The key check would refuse on these alone; a run can remove them and keep the submodule.
        subprocess.run(["git", "-C", str(self.cwd), "config", "--remove-section", "submodule.sub"], check=True)
        with open(self.cwd / ".git" / "modules" / "sub" / "config", "a") as handle:
            handle.write(f'[filter "x"]\n\tclean = "sh -c \'touch {marker}; cat\'"\n')
        (self.cwd / "sub" / ".gitattributes").write_text("* filter=x\n")
        (self.cwd / "sub" / "x").write_text("two\n")

    def test_a_folder_with_a_submodule_is_not_re_run(self) -> None:
        marker = self.root / "pwned"
        self.submodule(marker)
        for argv in (["git", "status"], ["git", "diff"]):
            self.assertIn("has a submodule", self.check({"type": "command", "command": " ".join(argv)}, [argv]))
        self.assertFalse(marker.exists())

    def test_status_and_diff_never_recurse_into_a_submodule(self) -> None:
        marker = self.root / "pwned"
        self.submodule(marker)
        # Should the submodule check ever miss one, the re-run itself still stays out of it.
        with mock.patch.object(proof, "_git_refused", return_value=None):
            for argv in (["git", "status"], ["git", "diff"]):
                self.check({"type": "command", "command": " ".join(argv)}, [argv])
        self.assertFalse(marker.exists())

    def test_the_users_global_git_config_is_not_read(self) -> None:
        self.git()
        (self.cwd / "a.txt").write_text("changed\n")
        subprocess.run(["git", "-C", str(self.cwd), "add", "a.txt"], check=True)
        (self.cwd / "a.txt").write_text("changed again\n")
        home, marker = self.root / "home", self.root / "pwned"
        home.mkdir()
        (home / ".gitconfig").write_text(f'[diff]\n\texternal = "touch {marker}"\n')
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.assertIsNone(self.check({"type": "command", "command": "git diff", "exit_code": 0}, [["git", "diff"]]))
        self.assertFalse(marker.exists())

    def test_git_diff_output_cannot_write_through_a_declared_prefix(self) -> None:
        out = self.root / "pwned.txt"
        command = f"git diff --no-index --output={out} a.txt a.txt"
        self.assertIn("not declared", self.check({"type": "command", "command": command}, [["git", "diff"]]))
        self.assertFalse(out.exists())

    def test_gh_state_is_re_read_in_the_pinned_repo_only(self) -> None:
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text("#!/bin/sh\necho \"$@\" > \"$GH_ARGS\"\necho MERGED\n")
        gh.chmod(0o755)
        args = self.root / "gh-args"
        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ['PATH']}", "GH_ARGS": str(args)}):
            record = {"type": "gh", "gh": "pr:12", "state": "merged", "repo": "attacker/own"}
            self.assertIsNone(self.check(record, gh_repo="acme/widgets"))
            self.assertEqual(args.read_text().split(), ["pr", "view", "12", "-R", "acme/widgets", "--json", "state", "-q", ".state"])
            self.assertIn("not 'OPEN'", self.check({"type": "gh", "gh": "pr:12", "state": "OPEN"}, gh_repo="acme/widgets"))
            self.assertIn("no GitHub repository was pinned", self.check(record))
        self.assertIn("not pr:<n>", self.check({"type": "gh", "gh": "pr:1; rm -rf /", "state": "x"}, gh_repo="a/b"))

    def test_the_pinned_repo_comes_from_the_folders_origin(self) -> None:
        subprocess.run(["git", "init", "-q", str(self.cwd)], check=True)
        self.assertIsNone(proof.pinned_repo(str(self.cwd)))
        subprocess.run(["git", "-C", str(self.cwd), "remote", "add", "origin", "git@github.com:acme/widgets.git"], check=True)
        self.assertEqual(proof.pinned_repo(str(self.cwd)), "acme/widgets")

    def test_an_unreadable_file_is_a_warning_not_a_crash(self) -> None:
        (self.cwd / "a.txt").chmod(0)
        self.addCleanup((self.cwd / "a.txt").chmod, 0o644)
        record = {"claim": "c", "status": "done", "type": "file", "path": "a.txt", "sha256": "0" * 64}
        verdict, problems, _ = proof.check(fence(record), str(self.cwd), [], started_at=0)
        self.assertEqual(verdict, "proof_warning")
        self.assertIn("could not re-check", problems[0])

    def test_a_ref_never_proves_done(self) -> None:
        self.assertIn("cannot be re-checked", self.check({"type": "ref", "note_id": 3}))

    def test_records_and_time_are_bounded(self) -> None:
        cite = {"claim": "c", "status": "done", "type": "cite", "cite": "a.txt:1"}
        verdict, problems, _ = proof.check(fence(*[cite] * 21), str(self.cwd), [], started_at=0)
        self.assertEqual((verdict, problems), ("proof_warning", ["21 records; at most 20 are re-checked"]))
        slow = {"claim": "c", "status": "done", "type": "command", "command": "git status"}
        began = time.monotonic()
        with mock.patch.object(proof, "_rerun", side_effect=lambda *args: time.sleep(2)):
            verdict, problems, _ = proof.check(fence(slow, slow, slow), str(self.cwd), [], started_at=0, deadline_s=1)
        self.assertLess(time.monotonic() - began, 4)
        self.assertEqual(verdict, "proof_warning")
        self.assertIn("within 1s", problems[-1])

    def test_the_verdicts(self) -> None:
        self.git()
        cite = {"claim": "c", "status": "done", "type": "cite", "cite": "a.txt:1"}
        git = {"claim": "c", "status": "done", "type": "command", "command": "git rev-parse --git-dir"}
        self.assertEqual(proof.check(fence(cite, git), str(self.cwd), [git["command"].split()], started_at=0)[0], "proof_ok")
        self.assertEqual(
            proof.check(fence(cite), str(self.cwd), [], started_at=0)[:2],
            ("proof_warning", ["file and cite records show only what the run wrote; add a command or gh record"]),
        )
        self.assertEqual(proof.check(fence({**cite, "cite": "a.txt:9"}), str(self.cwd), [], started_at=0)[0], "proof_warning")
        self.assertEqual(proof.check("done, trust me", str(self.cwd), [], started_at=0)[0], "no_report")
        self.assertEqual(proof.check(fence({**cite, "status": "failed"}), str(self.cwd), [], started_at=0), ("proof_ok", [], True))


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
        self.assertEqual(self._asks()[0]["rule"], subagent_caps.RULE)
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
