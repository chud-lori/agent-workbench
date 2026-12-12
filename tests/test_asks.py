from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from agent_workbench import asks, brain, cues, mcp_server, reminders, unattended
from agent_workbench.config import WorkbenchConfig
from test_cues import CueTestCase

REPO = Path(__file__).resolve().parents[1]
SID = "5c0ffee0-1111-4222-8333-444455556666"
# A weekday morning, local time, outside the quiet hours.
MORNING = int(datetime(2026, 12, 14, 10, 0).timestamp())
HOUR = 3600


class AskCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve() / "state"
        self.config = WorkbenchConfig(workbench_home=self.state)
        env = mock.patch.dict(os.environ, {"AGENT_WORKBENCH_STATE_DIR": str(self.state)})
        env.start()
        self.addCleanup(env.stop)

    def file(self, question: str = "Which release branch should the hotfix target?", **kwargs) -> dict:
        defaults = {"why_human": "a missing fact: the release plan is not written down", "default_action": "hold",
                    "deadline": MORNING + 8 * HOUR, "session_id": SID, "asked_by": SID, "now": MORNING}
        return asks.file(question, config=self.config, **{**defaults, **kwargs})

    def row(self, ask_id: int) -> dict:
        return asks.get(ask_id, self.config)


class FilingTests(AskCase):
    def test_why_human_is_required(self) -> None:
        with self.assertRaisesRegex(asks.AskError, "decide it yourself"):
            self.file(why_human=" ")

    def test_proceed_is_refused_for_an_outward_or_external_action(self) -> None:
        for question, flags in (
            ("Should I send the summary to the vendor list?", {}),
            ("Can I merge the dependency bump?", {}),
            ("Archive the old dashboards?", {"outward": True}),
            ("Archive the old dashboards?", {"external": True}),
        ):
            with self.subTest(question=question, flags=flags), self.assertRaisesRegex(asks.AskError, "do_not_send"):
                self.file(question, default_action="proceed", **flags)
        self.assertTrue(self.file("Archive the old dashboards?", default_action="proceed")["filed"])

    def test_default_action_is_the_enum_and_the_guard_values_map_onto_it(self) -> None:
        with self.assertRaises(asks.AskError):
            self.file(default_action="maybe")
        self.assertEqual(self.row(self.file(default_action="skip")["id"])["default_action"], "do_not_run")

    def test_a_deadline_must_be_ahead(self) -> None:
        with self.assertRaisesRegex(asks.AskError, "already passed"):
            self.file(deadline=MORNING - 1)
        with self.assertRaisesRegex(asks.AskError, "unrecognized due"):
            self.file(deadline="tomorrow-ish")

    def test_the_same_question_from_the_same_asker_is_deduped_while_open(self) -> None:
        first = self.file()
        again = self.file()
        self.assertEqual((again["id"], again["filed"]), (first["id"], False))
        self.assertNotEqual(self.file(asked_by="someone-else")["id"], first["id"])
        asks.answer(first["id"], "release-2", by="op", via="cli", config=self.config)
        self.assertNotEqual(self.file()["id"], first["id"])

    def test_a_prior_decision_comes_back_instead_of_an_ask(self) -> None:
        for topic in ("lunch orders", "printer queue", "desk moves"):
            brain.remember(f"Office note about {topic}.", "note", config=self.config)
        stored = brain.remember("Hotfix release branch target: always the newest release branch.", "decision",
                                config=self.config)
        result = self.file("Which release branch should the hotfix target?")
        self.assertFalse(result["filed"])
        self.assertIn(f"brain#{stored['id']}", [prior["ref"] for prior in result["prior"]])
        self.assertFalse(asks.list_asks(self.config)["available"])
        self.assertTrue(self.file("Which release branch should the hotfix target?", ask_anyway=True)["filed"])

    def test_a_durable_ask_needs_refs(self) -> None:
        with self.assertRaisesRegex(asks.AskError, "refs"):
            self.file(durable=True)


class AnswerTests(AskCase):
    def test_answer_then_the_hook_shows_it_to_the_asking_session_once(self) -> None:
        ask_id = self.file()["id"]
        self.assertEqual(asks.brief(SID, self.config), "")
        result = asks.answer(ask_id, "release-2", by="op", via="cli", config=self.config)
        self.assertEqual(result["status"], "resolved")
        self.assertEqual(asks.brief("another-session", self.config), "")
        self.assertEqual(asks.brief(SID, self.config), f"[ask:{ask_id}] answered by op: release-2")
        self.assertEqual(asks.brief(SID, self.config), "")
        self.assertEqual(asks.status(ask_id, self.config)["answer"], "release-2")

    def test_the_prompt_hook_prints_the_answer(self) -> None:
        ask_id = self.file()["id"]
        asks.answer(ask_id, "release-2", by="op", via="cli", config=self.config)
        out = subprocess.run(
            ["bash", str(REPO / "harness" / "hooks" / "prompt-recall.sh")],
            input=json.dumps({"session_id": SID, "prompt": "ok"}), capture_output=True, text=True,
            env=dict(os.environ, AGENT_WORKBENCH_STATE_DIR=str(self.state)), timeout=60,
        )
        self.assertIn(f"[ask:{ask_id}] answered by op: release-2", out.stdout)

    def test_a_member_cannot_answer_an_ask_owned_by_a_human(self) -> None:
        ask_id = self.file()["id"]
        with self.assertRaisesRegex(asks.AskError, "for a human"):
            asks.answer(ask_id, "release-2", by="reviewer", via="member", config=self.config)
        self.assertEqual(self.row(ask_id)["status"], "open")

    def test_only_the_member_addressed_may_answer(self) -> None:
        ask_id = self.file(on="reviewer")["id"]
        with self.assertRaisesRegex(asks.AskError, "only reviewer"):
            asks.answer(ask_id, "release-2", by="builder", via="member", config=self.config)
        self.assertEqual(asks.answer(ask_id, "release-2", by="reviewer", via="member", config=self.config)["status"], "resolved")

    def test_a_chat_sender_off_the_allowlist_lands_unconfirmed(self) -> None:
        cues.write_declared(cues.crew_dir(self.config) / "answerers.json", ["operator"])
        stranger, listed = self.file("Rotate the staging key?")["id"], self.file("Rotate the dev key?")["id"]
        self.assertEqual(asks.answer(stranger, "yes", by="visitor", via="chat", config=self.config)["status"], "unconfirmed")
        self.assertEqual(asks.answer(listed, "yes", by="operator", via="chat", config=self.config)["status"], "resolved")
        self.assertIn("unconfirmed", asks.wake_line(self.row(stranger)))
        # A human can still confirm it.
        self.assertEqual(asks.answer(stranger, "yes", by="op", via="bench", config=self.config)["status"], "resolved")

    def test_a_durable_answer_becomes_a_decision_note_citing_the_refs(self) -> None:
        ask_id = self.file(durable=True, refs=["PROJ-12", "docs/release.md"])["id"]
        result = asks.answer(ask_id, "release-2", by="op", via="cli", config=self.config)
        note = brain.get_notes([result["decision_note"]["id"]], self.config)["notes"][0]
        self.assertEqual(note["kind"], "decision")
        self.assertIn("PROJ-12", note["content"])
        self.assertIn("ask", note["tags"])
        self.assertEqual(self.row(ask_id)["brain_note_id"], note["id"])

    def test_a_behaviour_answer_is_offered_as_a_rule(self) -> None:
        ask_id = self.file()["id"]
        result = asks.answer(ask_id, "Don't ask about hotfix targets, just use the newest branch", by="op", via="cli",
                             config=self.config)
        self.assertIn("brain_rule_remember", result["offer_rule"])

    def test_withdraw_is_for_the_asker_only(self) -> None:
        ask_id = self.file()["id"]
        with self.assertRaises(asks.AskError):
            asks.withdraw(ask_id, "someone-else", self.config)
        self.assertEqual(asks.withdraw(ask_id, SID, self.config)["resolution"], "withdrawn")


class GuardAskTests(AskCase):
    ACTION = {"tool": "Bash", "command": "terraform destroy", "profile": "default", "profile_version": "1"}

    def filed(self) -> int:
        return unattended.file_ask("Bash: terraform destroy", "destroys infrastructure", "skip",
                                   unattended.approval_hash(self.ACTION), action=self.ACTION, rule="r", run_id="run-1",
                                   cmd_sha256="c", config=self.config)

    def test_a_guard_ask_is_answered_only_by_a_human_with_a_verdict(self) -> None:
        ask_id = self.filed()
        with self.assertRaisesRegex(asks.AskError, "bench or the CLI"):
            asks.answer(ask_id, "yes", by="operator", via="chat", config=self.config)
        with self.assertRaisesRegex(asks.AskError, "approve or reject"):
            asks.answer(ask_id, "yes", by="op", via="bench", config=self.config)
        with self.assertRaisesRegex(asks.AskError, "proceed"):
            unattended.file_ask("q", "why", "proceed", "h", config=self.config)

    def test_an_approval_is_used_once(self) -> None:
        ask_id = self.filed()
        asks.answer(ask_id, None, by="op", via="bench", approve=True, config=self.config)
        self.assertEqual(unattended.verify_approval(ask_id, self.ACTION, self.config), (True, ask_id))
        ok, next_id = unattended.verify_approval(ask_id, self.ACTION, self.config)
        self.assertFalse(ok)
        self.assertNotEqual(next_id, ask_id)
        self.assertEqual(self.row(next_id)["status"], "open")

    def test_a_rejection_never_approves(self) -> None:
        ask_id = self.filed()
        asks.answer(ask_id, None, by="op", via="cli", approve=False, config=self.config)
        self.assertEqual(unattended.verify_approval(ask_id, self.ACTION, self.config), (False, ask_id))


class DeadlineAndReminderTests(AskCase):
    def test_the_deadline_applies_the_default_and_tells_the_asker(self) -> None:
        ask_id = self.file(deadline=MORNING + HOUR)["id"]
        report = asks.sweep(self.config, MORNING + HOUR)
        self.assertEqual(report["expired"], [ask_id])
        ask = self.row(ask_id)
        self.assertEqual((ask["status"], ask["resolution"]), ("unconfirmed", "defaulted"))
        self.assertIn('apply default "hold"', asks.brief(SID, self.config))

    def test_the_reminder_schedule(self) -> None:
        created, deadline = MORNING, MORNING + 3 * 86400
        self.assertEqual(asks.next_remind(created, 0, None, deadline), created)
        self.assertEqual(asks.next_remind(created, 1, created, deadline), created + HOUR)
        self.assertEqual(asks.next_remind(created, 2, created + HOUR, deadline), created + 4 * HOUR)
        daily = asks.next_remind(created, 3, created + 4 * HOUR, deadline)
        self.assertEqual((datetime.fromtimestamp(daily).hour, daily - created < 86400), (9, True))
        # 30 min before the deadline comes before the next daily one, then nothing is left.
        self.assertEqual(asks.next_remind(created, 3, created + 4 * HOUR, created + 5 * HOUR), created + 5 * HOUR - 1800)
        self.assertIsNone(asks.next_remind(created, 4, created + 5 * HOUR - 1800, created + 5 * HOUR))

    def test_each_reminder_goes_out_once(self) -> None:
        ask_id = self.file()["id"]
        sent: list[str] = []
        deliver = lambda text: sent.append(text)  # noqa: E731
        self.assertEqual(asks.sweep(self.config, MORNING, deliver)["reminded"], [ask_id])
        self.assertEqual(asks.sweep(self.config, MORNING + 60, deliver)["reminded"], [])
        self.assertEqual(asks.sweep(self.config, MORNING + HOUR, deliver)["reminded"], [ask_id])
        self.assertEqual(len(sent), 2)
        self.assertIn("If no answer by", sent[0])

    def test_a_sweep_running_at_the_same_time_skips_a_claimed_reminder(self) -> None:
        self.file()
        sent: list[str] = []

        def deliver(text: str) -> None:
            sent.append(text)
            if len(sent) == 1:
                asks.sweep(self.config, MORNING, deliver)

        asks.sweep(self.config, MORNING, deliver)
        self.assertEqual(len(sent), 1)

    def test_a_failed_reminder_is_reported_and_retried(self) -> None:
        ask_id = self.file()["id"]
        report = asks.sweep(self.config, MORNING, lambda text: "no display")
        self.assertEqual(report["failed"], [{"ask": ask_id, "error": "no display"}])
        self.assertEqual(asks.sweep(self.config, MORNING + asks.RETRY_S, lambda text: None)["reminded"], [ask_id])

    def test_no_reminders_in_the_quiet_hours(self) -> None:
        evening = int(datetime(2026, 12, 14, 21, 0).timestamp())
        ask_id = self.file(now=evening, deadline=evening + 2 * 86400)["id"]
        sent: list[str] = []
        self.assertEqual(asks.sweep(self.config, evening, sent.append)["reminded"], [])
        self.assertEqual(sent, [])
        self.assertEqual(datetime.fromtimestamp(self.row(ask_id)["next_remind_at"]).hour, 8)

    def test_notify_due_sends_ask_reminders_and_never_creates_the_crew_store(self) -> None:
        calls: list[list[str]] = []
        run = lambda args, **kwargs: calls.append(args) or subprocess.CompletedProcess(args, 0, "", "")  # noqa: E731
        report = reminders.notify_due(self.config, MORNING, platform="darwin", run=run)
        self.assertFalse(cues.crew_path(self.config).exists())
        self.assertEqual(report["asks"], {"expired": [], "reminded": [], "failed": []})
        ask_id = self.file()["id"]
        report = reminders.notify_due(self.config, MORNING, platform="darwin", run=run)
        self.assertEqual(report["asks"]["reminded"], [ask_id])
        self.assertIn(asks.ASK_TITLE, calls[0])

    def test_settled_asks_are_dropped_after_90_days(self) -> None:
        ask_id = self.file()["id"]
        asks.answer(ask_id, "release-2", by="op", via="cli", config=self.config, now=MORNING)
        asks.sweep(self.config, MORNING + asks.RETENTION_S - 1)
        self.assertIsNotNone(self.row(ask_id))
        asks.sweep(self.config, MORNING + asks.RETENTION_S + 1)
        self.assertIsNone(self.row(ask_id))


class ReaderTests(AskCase):
    def test_readers_never_create_the_store(self) -> None:
        self.assertEqual(asks.list_asks(self.config)["items"], [])
        self.assertIsNone(asks.get(1, self.config))
        self.assertFalse(cues.crew_path(self.config).exists())

    def test_tabs(self) -> None:
        mine = self.file("Which region for the new bucket?")["id"]
        theirs = self.file("Is the schema change reviewed?", on="reviewer")["id"]
        done = self.file("Which changelog heading?")["id"]
        asks.answer(done, "Fixes", by="op", via="cli", config=self.config)
        ids = {tab: [ask["id"] for ask in asks.list_asks(self.config, tab)["items"]] for tab in asks.TABS}
        self.assertEqual(ids, {"on_you": [mine], "others": [theirs], "unconfirmed": [], "resolved": [done]})
        self.assertTrue(asks.list_asks(self.config, "on_you")["items"][0]["if_no_answer"].startswith("If no answer by"))


class SurfaceTests(AskCase):
    def test_mcp_tools_exist_and_refuse_the_human_channels(self) -> None:
        for name in ("ask_file", "ask_status", "ask_list", "ask_answer", "ask_withdraw"):
            self.assertIn(name, mcp_server.TOOLS)
        ask_id = self.file()["id"]
        with mock.patch.object(mcp_server, "default_config", return_value=self.config):
            self.assertIn("error", mcp_server._ask_answer({"id": ask_id, "answer": "yes", "via": "bench", "by": "op"}))
            self.assertIn("error", mcp_server._asks(mcp_server._ask_answer, {"id": ask_id, "answer": "yes", "via": "member", "by": "x"}))
        self.assertEqual(self.row(ask_id)["status"], "open")

    def test_the_guard_denies_an_agent_answering_an_ask(self) -> None:
        def hook(command: str) -> str:
            payload = {"session_id": SID, "hook_event_name": "PreToolUse", "tool_name": "Bash",
                       "tool_input": {"command": command}, "cwd": str(self.state.parent)}
            env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_WORKBENCH_")}
            env.update(AGENT_WORKBENCH_STATE_DIR=str(self.state), AGENT_WORKBENCH_GUARD_PATTERNS=str(self.state / "none.txt"))
            return subprocess.run(["bash", str(REPO / "harness" / "hooks" / "pretooluse-guard.sh")], input=json.dumps(payload),
                                  capture_output=True, text=True, env=env, timeout=60).stdout

        for command in ("python3 run_cli.py ask answer 3 --approve", 'aw ask answer 3 "yes"',
                        "python3 -c 'from agent_workbench import asks; asks.answer(3, None, by=\"x\", via=\"cli\", approve=True)'"):
            with self.subTest(command=command):
                self.assertIn('"deny"', hook(command))
        self.assertEqual(hook("python3 run_cli.py ask list"), "")


class QueueWaitTests(CueTestCase):
    def setUp(self) -> None:
        super().setUp()
        notify = mock.patch.object(reminders, "desktop_notify", side_effect=lambda text, title=None, **kwargs: self.alerts.append(text))
        notify.start()
        self.addCleanup(notify.stop)

    def queue_on(self, ask_id: int) -> int:
        cue = self.add()
        now = int(time.time())
        self.sql(
            "insert into queue(cue_id, fire_at, target, profile, prompt, not_before, when_json, state, created_at) "
            "values(?,?,?,?,?,?,?,'waiting',?)",
            (cue["id"], now - 5, str(self.target), "default", "carry on with the release", now - 5,
             json.dumps({"ask": ask_id}), now),
        )
        return self.sql("select max(id) from queue")[0][0]

    def test_an_item_waits_on_its_ask_and_wakes_with_the_answer(self) -> None:
        ask_id = asks.file("Which release branch?", "a missing fact", "hold", int(time.time()) + 3600, ask_anyway=True,
                           config=self.config)["id"]
        item = self.queue_on(ask_id)
        cues.tick(self.config)
        self.assertEqual(tuple(self.sql("select state, wait_reason from queue where id=?", (item,))[0]), ("waiting", "ask"))
        asks.answer(ask_id, "release-2", by="op", via="cli", config=self.config)
        report = cues.tick(self.config)
        self.assertEqual(len(report["started"]), 1)
        self.wait_exit(report["started"][0])
        argv = json.loads((self.target / "argv.json").read_text())
        self.assertTrue(argv[-1].startswith(f"[ask:{ask_id}] answered by op: release-2\n\n"), argv[-1])
        self.assertEqual(asks.get(ask_id, self.config)["wake_queue_id"], item)

    def test_an_item_on_a_missing_ask_fails(self) -> None:
        item = self.queue_on(999)
        cues.tick(self.config)
        self.assertEqual(tuple(self.sql("select state, wait_reason from queue where id=?", (item,))[0]), ("failed", "ask 999 not found"))


if __name__ == "__main__":
    unittest.main()
