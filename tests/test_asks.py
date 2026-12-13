from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from agent_workbench import asks, brain, cues, mcp_server, reminders, unattended
from agent_workbench.config import WorkbenchConfig
from test_cues import CueTestCase

REPO = Path(__file__).resolve().parents[1]
REAL_AT_TERMINAL = asks._at_terminal
SID = "5c0ffee0-1111-4222-8333-444455556666"
# A morning a week ahead, local time, outside the quiet hours; ahead so a deadline read against the clock is open.
WEEK_AHEAD = datetime.now() + timedelta(days=7)
MORNING = int(WEEK_AHEAD.replace(hour=10, minute=0, second=0, microsecond=0).timestamp())
EVENING = int(WEEK_AHEAD.replace(hour=21, minute=0, second=0, microsecond=0).timestamp())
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
        # Stands in for a person at a terminal; TerminalTests drive the real check.
        terminal = mock.patch.object(asks, "_at_terminal")
        self.terminal = terminal.start()
        self.addCleanup(terminal.stop)
        cues.write_declared(self.state / "crew" / asks.MEMBERS_FILE, {"crew": "crew", "members": [{"name": "reviewer", "cwd": str(self.state)}]})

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
        stated = {"outward": False, "external": False}
        for question, flags in (
            ("Should I send the summary to the vendor list?", stated),
            ("Can I merge the dependency bump?", stated),
            ("Resend the invoice?", stated),
            ("Push the fix and deploy it?", stated),
            ("Comment on the open PR?", stated),
            ("Share the notes on the team channel?", stated),
            ("Forward the thread to the vendor?", stated),
            ("S\u0435nd the summary?", stated),
            ("Archive the old dashboards?", {"outward": True, "external": False}),
            ("Archive the old dashboards?", {"outward": False, "external": True}),
            ("Archive the old dashboards?", {}),
            ("Archive the old dashboards?", {"outward": False}),
        ):
            with self.subTest(question=question, flags=flags), self.assertRaisesRegex(asks.AskError, "do_not_send"):
                self.file(question, default_action="proceed", **flags)
        self.assertTrue(self.file("Archive the old dashboards?", default_action="proceed", **stated)["filed"])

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

    def test_a_decision_on_another_subject_is_no_prior(self) -> None:
        for topic in ("lunch orders", "printer queue", "desk moves"):
            brain.remember(f"Office note about {topic}.", "note", config=self.config)
        brain.remember("Run the database migration on staging first, then wait a day.", "decision", config=self.config)
        result = self.file("Should I run the database migration on production now?")
        self.assertTrue(result["filed"], result)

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

    def test_a_relayed_chat_answer_never_settles_an_ask(self) -> None:
        ask_id = self.file("Delete the old staging bucket?", durable=True, refs=["PROJ-7"])["id"]
        with mock.patch.object(mcp_server, "default_config", return_value=self.config):
            relayed = mcp_server._ask_answer({"id": ask_id, "answer": "yes delete it", "via": "chat", "by": "operator"})
        self.assertEqual(relayed["status"], "unconfirmed")
        self.assertNotIn("decision_note", relayed)
        status = asks.status(ask_id, self.config)
        self.assertEqual((status["answer"], status["line"]), (None, ""))
        self.assertEqual(asks.brief(SID, self.config), "")
        # A human confirms it, and only then does the asker see it.
        confirmed = asks.answer(ask_id, "yes delete it", by="op", via="bench", bench_secret=asks.bench_secret(), config=self.config)
        self.assertEqual(confirmed["status"], "resolved")
        self.assertIn("decision_note", confirmed)
        self.assertIn("answered by op", asks.brief(SID, self.config))

    def test_chat_cannot_answer_an_ask_for_a_member(self) -> None:
        ask_id = self.file(on="reviewer")["id"]
        with self.assertRaisesRegex(asks.AskError, "as a member"):
            asks.answer(ask_id, "yes", by="reviewer", via="chat", config=self.config)

    def test_a_member_answer_writes_no_decision_note(self) -> None:
        ask_id = self.file(on="reviewer", durable=True, refs=["PROJ-8"])["id"]
        result = asks.answer(ask_id, "release-2", by="reviewer", via="member", config=self.config)
        self.assertNotIn("decision_note", result)
        self.assertIsNone(self.row(ask_id)["brain_note_id"])

    def test_the_bench_contract_wrapper(self) -> None:
        ask_id = self.file()["id"]
        result = asks.answer_ask(ask_id, "release-2", answered_by="op", via="bench", bench_secret=asks.bench_secret(), config=self.config)
        self.assertEqual((result["status"], self.row(ask_id)["answered_by"]), ("resolved", "op"))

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

    def test_mcp_withdraw_names_the_asker_from_the_caller_not_an_argument(self) -> None:
        ask_id = self.file(asked_by="run-other")["id"]
        with mock.patch.object(mcp_server, "default_config", return_value=self.config), \
                mock.patch.dict(os.environ, {"AGENT_WORKBENCH_RUN_ID": "run-mine"}):
            refused = mcp_server._asks(mcp_server._ask_withdraw, {"id": ask_id, "by": "run-other"})
        self.assertIn("error", refused)
        self.assertNotIn("by", mcp_server.TOOLS["ask_withdraw"]["inputSchema"]["properties"])
        self.assertEqual(self.row(ask_id)["status"], "open")

    def test_a_guard_ask_cannot_be_withdrawn(self) -> None:
        ask_id = unattended.file_ask("Bash: terraform destroy", "destroys infrastructure", "skip", "h", run_id="run-1",
                                     config=self.config)
        with self.assertRaises(asks.AskError):
            asks.withdraw(ask_id, "run-1", self.config)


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
            asks.answer(ask_id, "yes", by="op", via="bench", bench_secret=asks.bench_secret(), config=self.config)
        with self.assertRaisesRegex(asks.AskError, "proceed"):
            unattended.file_ask("q", "why", "proceed", "h", config=self.config)

    def test_an_approval_is_used_once(self) -> None:
        ask_id = self.filed()
        asks.answer(ask_id, None, by="op", via="bench", approve=True, bench_secret=asks.bench_secret(), config=self.config)
        self.assertEqual(unattended.verify_approval(ask_id, self.ACTION, self.config), (True, ask_id))
        ok, next_id = unattended.verify_approval(ask_id, self.ACTION, self.config)
        self.assertFalse(ok)
        self.assertNotEqual(next_id, ask_id)
        self.assertEqual(self.row(next_id)["status"], "open")

    def test_only_a_bash_action_is_stored_and_a_long_one_is_refused(self) -> None:
        write = {"tool": "Write", "input": {"file_path": "/etc/app.env", "content": "AWS_SECRET_ACCESS_KEY=" + "k" * 40}}
        ask_id = unattended.file_ask("Write: /etc/app.env", "writes a secret file", "skip", unattended.approval_hash(write),
                                     action=write, rule="w", run_id="run-1", config=self.config)
        self.assertNotIn("k" * 40, json.dumps(self.sql_row(ask_id)))
        with self.assertRaisesRegex(ValueError, "too long"):
            long = dict(self.ACTION, command="echo " + "x" * 5000)
            unattended.file_ask("Bash: echo", "long", "skip", unattended.approval_hash(long), action=long, run_id="run-2",
                                config=self.config)

    def test_readers_never_return_the_stored_command(self) -> None:
        curl = dict(self.ACTION, command="curl -H 'Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123' https://api.example")
        ask_id = unattended.file_ask("Bash: curl", "calls an API", "skip", unattended.approval_hash(curl), action=curl,
                                     run_id="run-3", config=self.config)
        self.assertIsNotNone(self.sql_row(ask_id)["action_json"])
        listed = asks.list_asks(self.config)["items"][0]
        with mock.patch.object(mcp_server, "default_config", return_value=self.config):
            over_mcp = mcp_server._asks(lambda a: asks.list_asks(self.config), {})
        for found in (self.row(ask_id), listed, over_mcp["items"][0]):
            self.assertNotIn("action_json", found)
            self.assertNotIn("abcdefghijklmnopqrstuvwxyz0123", json.dumps(found))

    def test_the_store_is_owner_only(self) -> None:
        self.filed()
        self.assertEqual(os.stat(cues.crew_path(self.config)).st_mode & 0o777, 0o600)
        # The dispatcher may be the first to create it.
        dispatcher_first = WorkbenchConfig(workbench_home=self.state.parent / "other")
        cues._open(dispatcher_first).close()
        for config in (self.config, dispatcher_first):
            for path in config.workbench_home.glob("crew.sqlite*"):
                self.assertEqual(path.stat().st_mode & 0o777, 0o600, path)

    def sql_row(self, ask_id: int) -> dict:
        conn = sqlite3.connect(cues.crew_path(self.config))
        conn.row_factory = sqlite3.Row
        try:
            return dict(conn.execute("select * from asks where id=?", (ask_id,)).fetchall()[0])
        finally:
            conn.close()

    def test_a_rejection_never_approves(self) -> None:
        ask_id = self.filed()
        asks.answer(ask_id, None, by="op", via="cli", approve=False, config=self.config)
        self.assertEqual(unattended.verify_approval(ask_id, self.ACTION, self.config), (False, ask_id))


class TerminalTests(AskCase):
    def real_terminal(self):
        return mock.patch.object(asks, "_at_terminal", REAL_AT_TERMINAL)

    def test_a_cli_answer_needs_a_terminal(self) -> None:
        ask_id = self.file()["id"]
        with self.real_terminal(), mock.patch("sys.stdin") as stdin:
            stdin.isatty.return_value = False
            with self.assertRaisesRegex(asks.AskError, "needs an interactive terminal"):
                asks.answer(ask_id, "release-2", by="op", via="cli", config=self.config)
        self.assertEqual(self.row(ask_id)["status"], "open")

    def test_a_cli_approval_needs_the_id_typed_back(self) -> None:
        action = {"tool": "Bash", "command": "terraform destroy"}
        ask_id = unattended.file_ask("Bash: terraform destroy", "destroys", "skip", unattended.approval_hash(action),
                                     action=action, run_id="run-1", config=self.config)
        with self.real_terminal(), mock.patch("sys.stdin") as stdin:
            stdin.isatty.return_value = False
            self.assertFalse(unattended.answer_ask(ask_id, True, self.config))
            stdin.isatty.return_value = True
            with mock.patch("builtins.input", return_value="999"):
                self.assertFalse(unattended.answer_ask(ask_id, True, self.config))
            self.assertEqual(self.row(ask_id)["status"], "open")
            with mock.patch("builtins.input", return_value=str(ask_id)):
                self.assertTrue(unattended.answer_ask(ask_id, True, self.config))
        self.assertEqual(self.row(ask_id)["approved"], 1)


class DeadlineAndReminderTests(AskCase):
    def test_the_deadline_applies_the_default_and_tells_the_asker(self) -> None:
        ask_id = self.file(deadline=MORNING + HOUR)["id"]
        report = asks.sweep(self.config, MORNING + HOUR)
        self.assertEqual(report["expired"], [ask_id])
        ask = self.row(ask_id)
        self.assertEqual((ask["status"], ask["resolution"]), ("unconfirmed", "defaulted"))
        self.assertIn('apply default "hold"', asks.brief(SID, self.config))

    def test_a_passed_deadline_reads_as_defaulted_before_any_sweep(self) -> None:
        ask_id = self.file(deadline=MORNING + HOUR)["id"]
        with mock.patch.object(asks.time, "time", return_value=MORNING + 2 * HOUR):
            status = asks.status(ask_id, self.config)
            self.assertEqual((status["status"], status["resolution"]), ("unconfirmed", "defaulted"))
            self.assertIn('apply default "hold"', status["line"])
        self.assertEqual(self.row(ask_id)["status"], "open", "a read must not write")

    def test_reminders_stay_an_hour_apart_after_the_quiet_hours(self) -> None:
        ask_id = self.file(now=EVENING, deadline=EVENING + 3 * 86400)["id"]
        sent: list[str] = []
        asks.sweep(self.config, EVENING, sent.append)
        eight = self.row(ask_id)["next_remind_at"]
        asks.sweep(self.config, eight, sent.append)
        asks.sweep(self.config, eight + 300, sent.append)
        self.assertEqual(len(sent), 1)
        self.assertGreaterEqual(self.row(ask_id)["next_remind_at"], eight + HOUR)

    def test_the_reminder_schedule(self) -> None:
        created, deadline = MORNING, MORNING + 3 * 86400
        self.assertEqual(asks.next_remind(created, 0, None, deadline), created)
        self.assertEqual(asks.next_remind(created, 1, created, deadline), created + HOUR)
        self.assertEqual(asks.next_remind(created, 2, created + HOUR, deadline), created + 4 * HOUR)
        daily = asks.next_remind(created, 3, created + 4 * HOUR, deadline)
        self.assertEqual((datetime.fromtimestamp(daily).hour, daily - created < 86400), (9, True))
        # 30 min before the deadline comes before the next daily one, then nothing is left.
        self.assertEqual(asks.next_remind(created, 3, created + 4 * HOUR, created + 6 * HOUR), created + 6 * HOUR - 1800)
        self.assertIsNone(asks.next_remind(created, 4, created + 6 * HOUR - 1800, created + 6 * HOUR))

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
        evening = EVENING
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
    def test_the_prompt_hook_path_imports_little_and_never_writes(self) -> None:
        ask_id = self.file()["id"]
        store = cues.crew_path(self.config)
        before = store.stat().st_mtime_ns
        probe = (
            "import sys; sys.path.insert(0, sys.argv[1]); from agent_workbench.asks import brief; "
            "print(repr(brief(sys.argv[2])), 'agent_workbench.cues' in sys.modules, 'agent_workbench.brain' in sys.modules)"
        )
        out = subprocess.run([sys.executable, "-c", probe, str(REPO), SID], capture_output=True, text=True, timeout=30,
                             env=dict(os.environ, AGENT_WORKBENCH_STATE_DIR=str(self.state)))
        self.assertEqual(out.stdout.split(), ["''", "False", "False"], out.stderr)
        self.assertEqual(store.stat().st_mtime_ns, before)
        self.assertEqual(self.row(ask_id)["status"], "open")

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
                        "python3 -c 'from agent_workbench import unattended; unattended.answer_ask(3, True)'",
                        "python3 -c 'from agent_workbench import asks; asks.answer(3, None, by=\"x\", via=\"cli\", approve=True)'",
                        "python3 -c 'from agent_workbench import asks as a; k = a.bench_secret()'"):
            with self.subTest(command=command):
                self.assertIn('"deny"', hook(command))
        self.assertEqual(hook("python3 run_cli.py ask list"), "")


class IdentityTests(AskCase):
    def mcp(self, call, args: dict, **env: str) -> dict:
        clean = {k: v for k, v in os.environ.items() if k not in ("AGENT_WORKBENCH_RUN_ID", "AGENT_WORKBENCH_MEMBER")}
        with mock.patch.object(mcp_server, "default_config", return_value=self.config), \
                mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            return mcp_server._asks(call, args)

    def test_an_ask_is_only_on_a_declared_member(self) -> None:
        with self.assertRaisesRegex(asks.AskError, "not a declared crew member"):
            self.file(on="lori")
        for key in ("crew", "members"):
            with self.assertRaisesRegex(asks.AskError, "not a declared crew member"):
                self.file(on=key)
        (self.state / "crew" / asks.MEMBERS_FILE).chmod(0o644)
        with self.assertRaisesRegex(asks.AskError, "mode 0600"):
            self.file(on="reviewer")
        (self.state / "crew" / asks.MEMBERS_FILE).unlink()
        with self.assertRaisesRegex(asks.AskError, "not a declared crew member"):
            self.file(on="reviewer")

    def test_a_member_answers_only_as_the_member_its_server_was_started_for(self) -> None:
        ask_id = self.file(on="reviewer")["id"]
        answer = {"id": ask_id, "answer": "ship it", "via": "member", "by": "reviewer"}
        self.assertIn("error", self.mcp(mcp_server._ask_answer, answer))
        self.assertIn("error", self.mcp(mcp_server._ask_answer, answer, AGENT_WORKBENCH_MEMBER="builder"))
        self.assertEqual(self.row(ask_id)["status"], "open")
        self.assertEqual(self.mcp(mcp_server._ask_answer, {**answer, "by": "x"}, AGENT_WORKBENCH_MEMBER="reviewer")["status"], "resolved")
        self.assertEqual(self.row(ask_id)["answered_by"], "reviewer")

    def test_a_member_answer_never_reads_as_a_human(self) -> None:
        ask_id = self.file(on="reviewer")["id"]
        asks.answer(ask_id, "ship it", by="reviewer", via="member", config=self.config)
        self.assertIn("answered by member reviewer:", asks.status(ask_id, self.config)["line"])
        self.assertIn("answered by member reviewer:", asks.brief(SID, self.config))

    def test_a_session_id_given_over_mcp_is_never_briefed(self) -> None:
        filed = self.mcp(mcp_server._ask_file, {
            "question": "Ship the new pricing page copy?", "why_human": "authority", "default_action": "hold",
            "deadline": "2099-01-01T09:00", "session_id": "victim-session", "ask_anyway": True,
        })
        stored = asks._stored(filed["id"], self.config)
        self.assertEqual((stored["asked_session_id"], stored["asked_by"]), (None, "unverified:victim-session"))
        asks.answer(filed["id"], "yes ship it", by="op", via="cli", config=self.config)
        self.assertEqual(asks.brief("victim-session", self.config), "")

    def test_a_bench_answer_needs_the_bench_servers_secret(self) -> None:
        ask_id = self.file()["id"]
        for secret in (None, "guessed"):
            with self.subTest(secret=secret), self.assertRaisesRegex(asks.AskError, "bench server"):
                asks.answer(ask_id, "release-2", by="bench", via="bench", bench_secret=secret, config=self.config)
        self.assertEqual(self.row(ask_id)["status"], "open")
        result = asks.answer(ask_id, "release-2", by="bench", via="bench", bench_secret=asks.bench_secret(), config=self.config)
        self.assertEqual(result["status"], "resolved")

    def test_the_bench_server_holds_the_secret_in_memory_only(self) -> None:
        from agent_workbench import bench_server

        server = bench_server.make_server(self.config)
        self.addCleanup(server.server_close)
        self.assertEqual(server.ask_secret, asks.bench_secret())
        for path in self.state.rglob("*"):
            if path.is_file():
                self.assertNotIn(server.ask_secret.encode(), path.read_bytes(), path)

    def test_readers_leave_out_who_asked_and_the_dedupe_key(self) -> None:
        ask_id = self.file()["id"]
        for ask in (self.row(ask_id), asks.list_asks(self.config)["items"][0]):
            for key in ("asked_by", "asked_session_id", "dedupe_key", "action_json"):
                self.assertNotIn(key, ask)

    def test_mcp_withdraw_needs_a_cue_run(self) -> None:
        ask_id = self.file(asked_by="run-mine")["id"]
        self.assertIn("error", self.mcp(mcp_server._ask_withdraw, {"id": ask_id, "session_id": "run-mine"}))
        self.assertEqual(self.row(ask_id)["status"], "open")
        withdrawn = self.mcp(mcp_server._ask_withdraw, {"id": ask_id}, AGENT_WORKBENCH_RUN_ID="run-mine")
        self.assertEqual(withdrawn["resolution"], "withdrawn")

    def test_a_soft_hyphen_does_not_hide_an_outward_word(self) -> None:
        with self.assertRaisesRegex(asks.AskError, "reaches other people"):
            self.file("Should I se\u00adnd the summary to the vendor list?", default_action="proceed", outward=False,
                      external=False)

class QueueWaitTests(CueTestCase):
    def setUp(self) -> None:
        super().setUp()
        notify = mock.patch.object(reminders, "desktop_notify", side_effect=lambda text, title=None, **kwargs: self.alerts.append(text))
        notify.start()
        self.addCleanup(notify.stop)
        terminal = mock.patch.object(asks, "_at_terminal")
        terminal.start()
        self.addCleanup(terminal.stop)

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

    def test_a_relayed_chat_answer_does_not_wake_the_item(self) -> None:
        ask_id = asks.file("Which release branch?", "a missing fact", "hold", int(time.time()) + 3600, ask_anyway=True,
                           config=self.config)["id"]
        item = self.queue_on(ask_id)
        asks.answer(ask_id, "release-2", by="operator", via="chat", config=self.config)
        cues.tick(self.config)
        self.assertEqual(tuple(self.sql("select state, wait_reason from queue where id=?", (item,))[0]), ("waiting", "ask"))

    def test_an_item_wakes_with_the_default_once_the_deadline_passes_without_a_sweep(self) -> None:
        ask_id = asks.file("Which release branch?", "a missing fact", "hold", int(time.time()) + 3600, ask_anyway=True,
                           config=self.config)["id"]
        item = self.queue_on(ask_id)
        real = time.time
        with mock.patch.object(asks.time, "time", side_effect=lambda: real() + 2 * 3600):
            conn = cues._open(self.config)
            try:
                self.assertEqual(asks.state_of(conn, ask_id), "settled")
                self.assertIn('apply default "hold"', asks.wake(conn, ask_id, item))
            finally:
                conn.close()

    def test_a_blocking_ask_from_a_cue_run_queues_its_continuation(self) -> None:
        cue = self.add()
        now = int(time.time())
        self.sql("insert into queue(cue_id, target, profile, prompt, state, created_at) values(?,?,?,?,'done',?)",
                 (cue["id"], str(self.target), "default", "tidy the changelog", now))
        queue_id = self.sql("select max(id) from queue")[0][0]
        run_key = "a3f9c0d2e1b84f0aa1b2c3d4e5f60718"
        self.sql("insert into runs(queue_id, mode, started_at, status, run_key) values(?, 'headless', ?, 'ok', ?)",
                 (queue_id, now, run_key))
        result = asks.file("Which heading for the breaking change?", "taste", "hold", now + 3600, blocking=True,
                           run_id=run_key, ask_anyway=True, config=self.config)
        item = self.sql("select * from queue where id=?", (result["wake_queue_id"],))[0]
        self.assertEqual((item["prompt"], json.loads(item["when_json"]), item["state"]),
                         ("tidy the changelog", {"ask": result["id"]}, "waiting"))
        self.assertIn("End your turn", result["next"])
        interactive = asks.file("Which heading for the deprecations?", "taste", "hold", now + 3600, blocking=True,
                                session_id="s", ask_anyway=True, config=self.config)
        self.assertNotIn("End your turn", interactive["next"])
        self.assertNotIn("wake_queue_id", interactive)

    def run_item(self, depth: int = 0) -> str:
        cue = self.add()
        now = int(time.time())
        self.sql("insert into queue(cue_id, target, profile, prompt, state, depth, created_at) values(?,?,?,?,'running',?,?)",
                 (cue["id"], str(self.target), "default", "tidy the changelog", depth, now))
        run_key = f"{depth:032x}"
        self.sql("insert into runs(queue_id, mode, started_at, status, run_key) values(?, 'headless', ?, 'running', ?)",
                 (self.sql("select max(id) from queue")[0][0], now, run_key))
        return run_key

    def test_a_run_gets_one_waiting_continuation_one_level_deeper(self) -> None:
        run_key = self.run_item(depth=1)
        first = asks.file("Which heading for the breaking change?", "taste", "hold", int(time.time()) + 3600,
                          blocking=True, run_id=run_key, ask_anyway=True, config=self.config)
        self.assertEqual(self.sql("select depth from queue where id=?", (first["wake_queue_id"],))[0][0], 2)
        with self.assertRaisesRegex(asks.AskError, "already waits on ask"):
            asks.file("Which heading for the deprecations?", "taste", "hold", int(time.time()) + 3600, blocking=True,
                      run_id=run_key, ask_anyway=True, config=self.config)
        self.assertEqual(self.sql("select count(*) from queue where origin='ask'")[0][0], 1)

    def test_no_continuation_past_the_chain_depth_cap(self) -> None:
        from agent_workbench.watches import depth_cap

        run_key = self.run_item(depth=depth_cap())
        with self.assertRaisesRegex(asks.AskError, "depth cap"):
            asks.file("Which heading for the breaking change?", "taste", "hold", int(time.time()) + 3600,
                      blocking=True, run_id=run_key, ask_anyway=True, config=self.config)
        self.assertEqual(self.sql("select count(*) from queue where origin='ask'")[0][0], 0)

    def test_an_item_on_a_missing_ask_fails(self) -> None:
        item = self.queue_on(999)
        cues.tick(self.config)
        self.assertEqual(tuple(self.sql("select state, wait_reason from queue where id=?", (item,))[0]), ("failed", "ask 999 not found"))


class ApprovedResumeTests(CueTestCase):
    COMMAND = "npm publish"

    def setUp(self) -> None:
        super().setUp()
        terminal = mock.patch.object(asks, "_at_terminal")
        terminal.start()
        self.addCleanup(terminal.stop)
        self.resumes: list[dict] = []
        self.guard.approved_resume = self.approved_resume

    def approved_resume(self, ask_id, action, profile, *, model, session_id, base_env, run_id, cue_id, chain_id,
                        target_dir, claude=None, config=None) -> dict:
        """unattended.approved_resume's contract: spend the approval, then argv and env with the command's sha."""
        self.resumes.append({"ask_id": ask_id, "session_id": session_id, "run_id": run_id})
        if asks.approval(ask_id, unattended.approval_hash(action), config) != "ok":
            return {"ok": False, "ask_id": ask_id, "reason": "not approved for this action"}
        argv = self.guard.launch_argv(profile, f"Yes, run {action['command']} once.", model=model, session_id=session_id,
                                      resume=True)
        env = self.guard.launch_env(base_env, run_id=run_id, cue_id=cue_id, chain_id=chain_id, profile=profile)
        return {"ok": True, "ask_id": ask_id, "argv": argv,
                "env": {**env, unattended.APPROVED_ENV: hashlib.sha256(action["command"].encode()).hexdigest()}}

    def denied_run(self) -> tuple[int, str]:
        """A finished cue run whose guard filed an ask for one Bash command; (ask id, run session)."""
        cue = self.add()
        report = cues.tick(self.config, self.due_now(cue["id"]))
        run_id = report["started"][0]
        self.wait_exit(run_id)
        cues.tick(self.config)
        run = self.sql("select run_key, session_id from runs where id=?", (run_id,))[0]
        action = {"tool": "Bash", "command": self.COMMAND, "profile": "default", "profile_version": "", "engine": ""}
        ask_id = asks.file_guard(f"Bash: {self.COMMAND}", "publishes a package", "do_not_run",
                                 unattended.approval_hash(action), action=action, rule="pattern:x",
                                 cmd_sha256=hashlib.sha256(self.COMMAND.encode()).hexdigest(), run_id=run["run_key"],
                                 config=self.config)
        (self.target / "env.json").unlink()
        return ask_id, run["session_id"]

    def test_an_approval_resumes_its_run_once_with_the_approved_sha(self) -> None:
        ask_id, session = self.denied_run()
        asks.answer(ask_id, None, by="op", via="cli", approve=True, config=self.config)
        report = cues.tick(self.config)
        self.assertEqual(len(report["started"]), 1)
        run = self.sql("select * from runs where id=?", (report["started"][0],))[0]
        self.assertEqual(run["session_id"], session)
        self.wait_exit(run["id"])
        env = json.loads((self.target / "env.json").read_text())
        self.assertEqual(env[unattended.APPROVED_ENV], hashlib.sha256(self.COMMAND.encode()).hexdigest())
        self.assertEqual(env["AGENT_WORKBENCH_RUN_ID"], run["run_key"])
        self.assertEqual(self.resumes, [{"ask_id": ask_id, "session_id": session, "run_id": run["run_key"]}])
        self.assertIsNotNone(asks.get(ask_id, self.config)["consumed_at"])
        cues.tick(self.config)
        self.assertEqual(cues.tick(self.config)["started"], [])
        self.assertEqual(len(self.resumes), 1)
        self.assertEqual(self.sql("select count(*) from queue where origin='ask'")[0][0], 1)

    def test_a_rejected_ask_resumes_nothing(self) -> None:
        ask_id, _session = self.denied_run()
        asks.answer(ask_id, None, by="op", via="cli", approve=False, config=self.config)
        self.assertEqual(cues.tick(self.config)["started"], [])
        self.assertEqual((self.resumes, self.sql("select count(*) from queue where origin='ask'")[0][0]), ([], 0))

    def test_a_pause_holds_the_resume(self) -> None:
        ask_id, _session = self.denied_run()
        asks.answer(ask_id, None, by="op", via="cli", approve=True, config=self.config)
        cues.pause(self.config)
        cues.tick(self.config)
        self.assertEqual(cues.tick(self.config)["started"], [])
        self.assertEqual(self.resumes, [])
        self.assertEqual([tuple(row) for row in self.sql("select state, wait_reason from queue where origin='ask'")],
                         [("waiting", "paused")])
        self.assertIsNone(asks.get(ask_id, self.config)["consumed_at"])

    def test_an_approval_spent_before_the_resume_starts_launches_nothing(self) -> None:
        ask_id, _session = self.denied_run()
        asks.answer(ask_id, None, by="op", via="cli", approve=True, config=self.config)
        cues.pause(self.config)
        cues.tick(self.config)
        action = {"tool": "Bash", "command": self.COMMAND, "profile": "default", "profile_version": "", "engine": ""}
        self.assertEqual(asks.approval(ask_id, unattended.approval_hash(action), self.config), "ok")
        cues.resume(self.config)
        report = cues.tick(self.config)
        self.assertEqual(report["started"], [])
        run = self.sql("select r.status, r.output_tail from runs r join queue q on q.id=r.queue_id where q.origin='ask'")[0]
        self.assertEqual(run["status"], "failed")
        self.assertIn(f"approved ask {ask_id} did not resume", run["output_tail"])
        self.assertFalse((self.target / "env.json").exists())

    def test_a_run_binds_its_guard_asks_to_the_claude_it_launches(self) -> None:
        cue = self.add()
        run_id = cues.tick(self.config, self.due_now(cue["id"]))["started"][0]
        self.wait_exit(run_id)
        env = json.loads((self.target / "env.json").read_text())
        self.assertTrue(env.get("AGENT_WORKBENCH_ENGINE", "").startswith("engine-of:"))
        self.assertNotEqual(env["AGENT_WORKBENCH_ENGINE"], "engine-of:None")

    def test_an_approval_no_resume_could_take_queues_nothing(self) -> None:
        cue = self.add()
        run_id = cues.tick(self.config, self.due_now(cue["id"]))["started"][0]
        self.wait_exit(run_id)
        cues.tick(self.config)
        run_key = self.sql("select run_key from runs where id=?", (run_id,))[0]["run_key"]
        command = "git log --format=%h,%s"
        action = {"tool": "Bash", "command": command, "profile": "default", "profile_version": "", "engine": ""}
        ask_id = asks.file_guard(f"Bash: {command}", "reads history", "do_not_run", unattended.approval_hash(action),
                                 action=action, rule="pattern:x", cmd_sha256=hashlib.sha256(command.encode()).hexdigest(),
                                 run_id=run_key, config=self.config)
        asks.answer(ask_id, None, by="op", via="cli", approve=True, config=self.config)
        cues.tick(self.config)
        self.assertEqual(cues.tick(self.config)["started"], [])
        self.assertEqual((self.resumes, self.sql("select count(*) from queue where origin='ask'")[0][0]), ([], 0))


if __name__ == "__main__":
    unittest.main()
