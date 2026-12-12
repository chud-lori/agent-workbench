from __future__ import annotations

import importlib.util
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

from agent_workbench import brain, knowledge, reminders
from agent_workbench.config import WorkbenchConfig

REPO = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location("install_notify", REPO / "harness" / "install_notify.py")
install_notify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install_notify)

HOUR = 3600


class ReminderTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = WorkbenchConfig(workbench_home=Path(tmp.name))
        self.now = int(time.time())

    def todo(self, content: str, due_in: int) -> int:
        stored = brain.remember(content, kind="todo", due=_iso(self.now + due_in), config=self.config)
        self.assertTrue(stored["stored"], stored)
        return stored["id"]

    def due_ids(self, now: int | None = None) -> list[int]:
        found = reminders.due_reminders(self.config, self.now if now is None else now)
        return [reminder["id"] for reminder in found["reminders"]]


class DueTests(ReminderTestCase):
    def test_an_overdue_reminder_is_shown_whatever_the_prompt(self) -> None:
        overdue = self.todo("send the report", -2 * HOUR)
        brief = reminders.reminder_brief(self.config, self.now)
        self.assertIn(f"(2h ago), brain#{overdue}: send the report", brief)

    def test_a_reminder_shows_once_its_time_passes_and_keeps_showing(self) -> None:
        later = self.todo("rotate the key", HOUR)
        self.assertEqual(self.due_ids(), [])
        self.assertEqual(self.due_ids(self.now + HOUR), [later])
        self.assertEqual(self.due_ids(self.now + 5 * HOUR), [later])

    def test_a_reminder_not_yet_due_is_never_shown(self) -> None:
        self.todo("next week", 7 * 24 * HOUR)
        self.assertEqual(reminders.reminder_brief(self.config, self.now), "")

    def test_a_resolved_reminder_stops_showing(self) -> None:
        done = self.todo("send the report", -HOUR)
        brain.resolve(done, config=self.config)
        self.assertEqual(self.due_ids(), [])

    def test_a_superseded_reminder_stops_showing(self) -> None:
        old = self.todo("send the report", -HOUR)
        brain.remember("send the report to both teams", kind="todo", supersedes=[old], config=self.config)
        self.assertEqual(self.due_ids(), [])

    def test_snooze_hides_a_reminder_until_the_new_time(self) -> None:
        overdue = self.todo("send the report", -HOUR)
        result = brain.snooze(overdue, _iso(self.now + 2 * HOUR), config=self.config)
        self.assertTrue(result["snoozed"], result)
        self.assertEqual(self.due_ids(), [])
        self.assertEqual(self.due_ids(self.now + 2 * HOUR), [overdue])

    def test_snooze_refuses_a_past_time_a_non_todo_and_a_missing_note(self) -> None:
        overdue = self.todo("send the report", -HOUR)
        self.assertIn("not in the future", brain.snooze(overdue, _iso(self.now - HOUR), config=self.config)["error"])
        fact = brain.remember("a fact", kind="fact", config=self.config)["id"]
        self.assertIn("only a todo", brain.snooze(fact, _iso(self.now + HOUR), config=self.config)["error"])
        self.assertFalse(brain.snooze(9999, _iso(self.now + HOUR), config=self.config)["snoozed"])

    def test_the_block_is_capped(self) -> None:
        for index in range(reminders.REMINDER_LIMIT + 3):
            self.todo(f"reminder {index}", -HOUR - index)
        lines = reminders.reminder_brief(self.config, self.now).splitlines()
        self.assertEqual(len([line for line in lines if "Reminder due" in line]), reminders.REMINDER_LIMIT)
        self.assertIn(f"more than {reminders.REMINDER_LIMIT}", lines[-1])

    def test_the_session_start_block_shows_three_short_lines_and_counts_the_rest(self) -> None:
        for index in range(5):
            self.todo(f"Reminder {index}: " + "renew the certificate for the payments gateway " * 4, -HOUR - index)
        lines = reminders.reminder_brief(self.config, self.now, session_start=True).splitlines()
        shown = [line for line in lines if "Reminder due" in line]
        self.assertEqual(len(shown), reminders.SESSION_START_LIMIT)
        self.assertTrue(all(len(line) <= reminders.SESSION_START_LINE_CHARS + 3 for line in shown), shown)
        self.assertTrue(lines[-1].startswith("- +2 more due"), lines[-1])
        for index in range(5, 12):
            self.todo(f"Reminder {index}", -HOUR - index)
        lines = reminders.reminder_brief(self.config, self.now, session_start=True).splitlines()
        self.assertTrue(lines[-1].startswith("- over 7 more due"), lines[-1])

    def test_twelve_overdue_reminders_keep_the_session_start_block_in_budget(self) -> None:
        for index in range(12):
            brain.remember(f"Reminder {index}: " + "renew the certificate for the payments gateway before it expires " * 6,
                           kind="todo", project=f"proj{index % 3}", due=_iso(self.now - HOUR), config=self.config)
        for index in range(5):
            brain.remember(f"Note {index} " + "a long durable fact about the deploy pipeline and its quirks " * 40,
                           kind="fact", project="p", config=self.config)
        block = knowledge._session_start_block(self.config)
        self.assertLessEqual(len(block), knowledge.BLOCK_BUDGETS["session_start"])

    def test_reminders_from_every_project_are_shown(self) -> None:
        first = brain.remember("in one", kind="todo", project="one", due=_iso(self.now - HOUR), config=self.config)["id"]
        second = brain.remember("in two", kind="todo", project="two", due=_iso(self.now - HOUR), config=self.config)["id"]
        self.assertEqual(sorted(self.due_ids()), [first, second])

    def test_no_brain_means_no_output_and_no_brain_file(self) -> None:
        self.assertEqual(reminders.reminder_brief(self.config, self.now), "")
        self.assertFalse(self.config.brain_path.exists())


class HookTests(ReminderTestCase):
    def hook(self, script: str, payload: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["bash", str(REPO / "harness" / "hooks" / script)],
            input=payload,
            env={**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.config.workbench_home)},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_the_prompt_hook_shows_a_due_reminder_on_a_one_word_prompt(self) -> None:
        overdue = self.todo("send the report", -HOUR)
        result = self.hook("prompt-recall.sh", '{"session_id": "s1", "prompt": "yes"}')
        self.assertEqual(result.returncode, 0)
        self.assertIn(f"brain#{overdue}: send the report", result.stdout)

    def test_the_session_start_hook_shows_the_short_block(self) -> None:
        for index in range(5):
            self.todo(f"reminder {index}", -HOUR - index)
        # A copy, since the hook's background self-update would act on the clone it runs from.
        workbench = Path(self.config.workbench_home) / "workbench"
        shutil.copytree(REPO / "agent_workbench", workbench / "agent_workbench")
        shutil.copytree(REPO / "harness" / "hooks", workbench / "harness" / "hooks")
        shutil.copy(REPO / "run_cli.py", workbench / "run_cli.py")
        result = subprocess.run(
            ["bash", str(workbench / "harness" / "hooks" / "session-start.sh")], input='{"source": "startup"}',
            env={**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.config.workbench_home)},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.count("- Reminder due"), reminders.SESSION_START_LIMIT, result.stdout)
        self.assertIn("- +2 more due", result.stdout)

    def test_a_broken_brain_does_not_block_the_prompt_and_is_logged(self) -> None:
        self.config.brain_path.write_text("not a database")
        result = self.hook("prompt-recall.sh", '{"session_id": "s1", "prompt": "yes"}')
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("Reminder", result.stdout)
        self.assertIn("DatabaseError", (self.config.workbench_home / "hook-errors.log").read_text())


class DueInputTests(ReminderTestCase):
    def test_unparseable_due_is_rejected_and_nothing_is_stored(self) -> None:
        for bad in ("friday 3pm", "next week", "", "2026-13-01", "tomorrow"):
            result = brain.remember(f"todo {bad!r}", kind="todo", due=bad, config=self.config)
            self.assertIn("unrecognized due", result.get("error", ""), bad)
        self.assertEqual(brain.recall(config=self.config).get("notes", []), [])

    def test_due_on_a_non_todo_is_rejected(self) -> None:
        result = brain.remember("a decision", kind="decision", due=_iso(self.now), config=self.config)
        self.assertIn("only valid with kind=todo", result["error"])
        self.assertEqual(brain.recall(config=self.config).get("notes", []), [])

    def test_a_bare_date_means_nine_in_the_morning_local(self) -> None:
        self.assertEqual(brain.parse_due("2026-12-12"), int(datetime(2026, 12, 12, 9, 0).timestamp()))

    def test_a_trailing_z_is_utc(self) -> None:
        self.assertEqual(brain.parse_due("2026-12-12T08:00:00Z"), int(datetime(2026, 12, 12, 8, tzinfo=timezone.utc).timestamp()))

    def test_a_note_without_due_is_stored_as_before(self) -> None:
        stored = brain.remember("plain todo", kind="todo", config=self.config)
        self.assertEqual(set(stored), {"id", "stored", "kind", "project"})
        conn = brain._connect(self.config)
        try:
            self.assertEqual(conn.execute("select count(*) from note_due").fetchone()[0], 0)
        finally:
            conn.close()
        self.assertEqual(self.due_ids(self.now + 365 * 24 * HOUR), [])

    def test_the_cli_takes_due(self) -> None:
        # A subprocess, because the state dir is read once at import and must never be the real brain.
        subprocess.run(
            [sys.executable, str(REPO / "run_cli.py"), "remember", "cli todo", "--kind", "todo", "--due", "2026-12-12T15:00"],
            env={**os.environ, "AGENT_WORKBENCH_STATE_DIR": str(self.config.workbench_home)},
            capture_output=True,
            check=True,
        )
        conn = brain._connect(self.config)
        try:
            due_at = conn.execute("select due_at from note_due").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(due_at, int(datetime(2026, 12, 12, 15, 0).timestamp()))


class TimezoneTests(ReminderTestCase):
    def setUp(self) -> None:
        super().setUp()
        saved = os.environ.get("TZ")
        self.addCleanup(_set_tz, saved)

    def test_stored_in_utc_and_shown_in_local_time(self) -> None:
        _set_tz("Asia/Jakarta")
        stored = brain.remember("call back", kind="todo", due="2026-12-12T15:00", config=self.config)
        self.assertIn("15:00", stored["due"])
        conn = brain._connect(self.config)
        try:
            due_at = conn.execute("select due_at from note_due where note_id=?", (stored["id"],)).fetchone()[0]
        finally:
            conn.close()
        # 15:00 in UTC+7 is 08:00 UTC, whatever zone reads it later.
        self.assertEqual(due_at, int(datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc).timestamp()))
        _set_tz("America/New_York")
        brief = reminders.reminder_brief(self.config, due_at + HOUR)
        self.assertIn("Reminder due Sat 12 Dec 03:00 (1h ago)", brief)

    def test_an_explicit_offset_wins_over_the_local_zone(self) -> None:
        _set_tz("Asia/Jakarta")
        self.assertEqual(
            brain.parse_due("2026-12-12T15:00+00:00"),
            int(datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc).timestamp()),
        )


class StorageTests(ReminderTestCase):
    def test_forget_clears_note_due(self) -> None:
        overdue = self.todo("send the report", -HOUR)
        self.assertIn("note_due", brain.NOTE_KEYED_TABLES)
        brain.forget(overdue, config=self.config)
        conn = brain._connect(self.config)
        try:
            self.assertEqual(conn.execute("select count(*) from note_due").fetchone()[0], 0)
        finally:
            conn.close()

    def test_the_per_prompt_query_is_driven_off_the_due_index(self) -> None:
        """The UserPromptSubmit hook runs this on every turn, so it must not scan the notes table."""
        self.todo("seed", -HOUR)
        conn = brain._connect(self.config)
        try:
            sql, params = reminders._due_sql(self.now, False, reminders.REMINDER_LIMIT + 1)
            plan = [row[3] for row in conn.execute(f"explain query plan {sql}", params)]
        finally:
            conn.close()
        self.assertIn("note_due_at", plan[0], plan)
        self.assertFalse([step for step in plan if re.fullmatch(r"SCAN notes VIRTUAL TABLE INDEX \d+:", step)], plan)

    def test_a_large_brain_stays_fast(self) -> None:
        brain.remember("seed", config=self.config)
        conn = brain._connect(self.config)
        try:
            conn.executemany(
                "insert into notes(rowid,content,kind,project,tags,created_at,resolved_at) values(?,?,?,?,?,?,?)",
                [(i, f"note {i}", "todo", "p", "", self.now, self.now if i % 2 else None) for i in range(2, 5002)],
            )
            # Half are resolved reminders long past due, which the index still has to step over.
            conn.executemany(
                "insert into note_due(note_id,due_at) values(?,?)",
                [(i, self.now - (HOUR if i % 2 else -HOUR)) for i in range(2, 5002)],
            )
            conn.commit()
        finally:
            conn.close()
        started = time.perf_counter()
        reminders.reminder_brief(self.config, self.now)
        self.assertLess(time.perf_counter() - started, 0.5)


class NotifyTests(ReminderTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.calls: list[list[str]] = []

    def fake_run(self, args, **kwargs):
        self.calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    def notify(self, now: int | None = None, platform: str = "darwin") -> dict:
        return reminders.notify_due(
            self.config, self.now if now is None else now, platform=platform, which=lambda name: None, run=self.fake_run
        )

    def test_each_reminder_notifies_once(self) -> None:
        overdue = self.todo("send the report", -HOUR)
        self.assertEqual(self.notify()["notified"], [overdue])
        self.assertEqual(self.notify()["notified"], [])
        self.assertEqual(len(self.calls), 1)
        # Still shown on prompts: a notification is not done.
        self.assertEqual(self.due_ids(), [overdue])

    def test_a_snoozed_reminder_notifies_again(self) -> None:
        overdue = self.todo("send the report", -HOUR)
        self.notify()
        brain.snooze(overdue, _iso(self.now + HOUR), config=self.config)
        self.assertEqual(self.notify(self.now + 2 * HOUR)["notified"], [overdue])

    def test_a_failed_notification_is_reported_and_retried(self) -> None:
        overdue = self.todo("send the report", -HOUR)
        failing = lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", "no display")
        report = reminders.notify_due(self.config, self.now, platform="darwin", run=failing)
        self.assertEqual(report["failed"], [{"id": overdue, "error": "no display"}])
        self.assertEqual(self.notify()["notified"], [overdue])

    def test_the_text_is_an_argument_never_part_of_the_script(self) -> None:
        hostile = 'x" & (do shell script "touch /tmp/pwned") & "'
        self.todo(hostile, -HOUR)
        self.notify()
        (args,) = self.calls
        script = [args[i + 1] for i, arg in enumerate(args) if arg == "-e"]
        self.assertTrue(all("pwned" not in line for line in script), script)
        self.assertIn(hostile, args[-1])

    def test_linux_uses_notify_send_and_reports_when_absent(self) -> None:
        self.todo("send the report", -HOUR)
        report = reminders.notify_due(self.config, self.now, platform="linux", which=lambda name: None, run=self.fake_run)
        self.assertIn("no notifier", report["error"])
        self.assertEqual(self.calls, [])
        reminders.notify_due(self.config, self.now, platform="linux", which=lambda name: "/usr/bin/" + name, run=self.fake_run)
        self.assertEqual(self.calls[0][0], "notify-send")
        self.assertIn("--", self.calls[0])


class InstallNotifyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.calls: list[list[str]] = []
        self.crontab = ""

    def fake_run(self, args, input=None):
        self.calls.append(args)
        if args[:2] == ["crontab", "-l"]:
            if not self.crontab:
                return subprocess.CompletedProcess(args, 1, "", "crontab: no crontab for user")
            return subprocess.CompletedProcess(args, 0, self.crontab, "")
        if args[:2] == ["crontab", "-"]:
            self.crontab = input
        if args[:3] == ["systemctl", "--user", "show-environment"]:
            return subprocess.CompletedProcess(args, 1, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def test_setup_installs_the_job_only_behind_the_flag(self) -> None:
        text = (REPO / "setup.sh").read_text()
        guarded = re.search(r'if \[ "\$NOTIFY" = "y" \]; then\n(.*?)\nfi\n', text, re.S)
        self.assertIsNotNone(guarded, "setup.sh has no --notify block")
        self.assertIn("install_notify.py", guarded.group(1))
        blocks = re.findall(r'^if \[ "\$(?:NOTIFY|CUES|CREW)" = "y" \]; then\n(.*?)\nfi\n', text, re.S | re.M)
        inside = sum(block.count("install_notify.py") for block in blocks)
        self.assertEqual(text.count("install_notify.py"), inside, "install_notify.py is called outside its flag's block")
        self.assertIn("NOTIFY=n\n", text)
        self.assertIn('install_notify.py" --remove', (REPO / "uninstall.sh").read_text())

    def test_launchd_install_and_remove(self) -> None:
        install_notify.install(self.home, "Darwin", self.fake_run)
        plist = self.home / "Library" / "LaunchAgents" / f"{install_notify.LABEL}.plist"
        spec = plistlib.loads(plist.read_bytes())
        self.assertEqual(spec["ProgramArguments"][-1], "notify-due")
        self.assertEqual(spec["StartInterval"], 300)
        self.assertIn("bootstrap", [call[1] for call in self.calls])
        self.assertEqual(install_notify.install(self.home, "Darwin", self.fake_run), [f"launchd agent already current at {plist}"])
        install_notify.remove(self.home, "Darwin", self.fake_run)
        self.assertFalse(plist.exists())
        self.calls.clear()
        self.assertEqual(install_notify.remove(self.home, "Darwin", self.fake_run), [])
        self.assertEqual(self.calls, [])

    def test_cron_install_is_idempotent_and_remove_keeps_other_lines(self) -> None:
        self.crontab = "0 1 * * * backup\n"
        which = lambda name: "/usr/bin/crontab" if name == "crontab" else None
        install_notify.install(self.home, "Linux", self.fake_run, which)
        install_notify.install(self.home, "Linux", self.fake_run, which)
        self.assertEqual(self.crontab.count(install_notify.CRON_MARK), 1)
        self.assertIn("notify-due", self.crontab)
        install_notify.remove(self.home, "Linux", self.fake_run, which)
        self.assertEqual(self.crontab, "0 1 * * * backup\n")

    def test_systemd_install_and_remove(self) -> None:
        def run(args, input=None):
            self.calls.append(args)
            return subprocess.CompletedProcess(args, 0, "", "")

        with _env(XDG_CONFIG_HOME=None):
            install_notify.install(self.home, "Linux", run, lambda name: "/usr/bin/" + name)
            unit_dir = self.home / ".config" / "systemd" / "user"
            self.assertIn("notify-due", (unit_dir / f"{install_notify.UNIT}.service").read_text())
            self.assertIn(["systemctl", "--user", "enable", "--now", f"{install_notify.UNIT}.timer"], self.calls)
            install_notify.remove(self.home, "Linux", run, lambda name: None)
            self.assertEqual(list(unit_dir.iterdir()), [])


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch).isoformat(timespec="seconds")


def _set_tz(name: str | None) -> None:
    if name is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = name
    time.tzset()


class _env:
    def __init__(self, **values: str | None) -> None:
        self.values = values
        self.saved: dict[str, str | None] = {}

    def __enter__(self) -> None:
        for name, value in self.values.items():
            self.saved[name] = os.environ.get(name)
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def __exit__(self, *exc: object) -> None:
        for name, value in self.saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


if __name__ == "__main__":
    unittest.main()
