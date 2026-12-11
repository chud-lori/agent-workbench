from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_workbench import ledger
from agent_workbench.config import WorkbenchConfig
from agent_workbench.guards import guard_report
from agent_workbench.redaction import redact

REPO = Path(__file__).resolve().parents[1]
GUARD = REPO / "harness" / "hooks" / "pretooluse-guard.sh"
CONFIG_CHANGE = REPO / "harness" / "hooks" / "config-change.sh"
sys.path.insert(0, str(REPO / "harness" / "hooks" / "lib"))
import guard_log  # noqa: E402

SID = "4b1e2d3c-5a6f-4789-8abc-0d1e2f3a4b5c"
OTHER = "9f8e7d6c-5b4a-4321-8fed-cba987654321"
# Built by concatenation so this file never carries a literal the checker flags.
AWS_KEY = "AKIA" + "Q7" * 8
GITHUB_TOKEN = "ghp_" + "a1B2" * 9


class GuardTelemetryCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.claude = self.root / "claude"
        self.claude.mkdir()
        self.patterns = self.root / "patterns.txt"
        self.patterns.write_text("# Destructive cluster commands:\nkubectl\\s+delete\n")
        self.env = {
            "AGENT_WORKBENCH_STATE_DIR": str(self.state),
            "AGENT_WORKBENCH_CLAUDE_HOME": str(self.claude),
            "AGENT_WORKBENCH_GUARD_PATTERNS": str(self.patterns),
        }
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = WorkbenchConfig(workbench_home=self.state, claude_home=self.claude)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _hook(self, script: Path, payload: dict) -> str:
        out = subprocess.run(
            ["bash", str(script)], input=json.dumps(payload), capture_output=True, text=True,
            env=dict(os.environ, **self.env),
        )
        self.assertEqual(out.returncode, 0)
        return out.stdout

    def _guard(self, command: str, cwd: Path | None = None, session: str = SID) -> str:
        payload = {"session_id": session, "tool_name": "Bash", "tool_input": {"command": command}}
        if cwd:
            payload["cwd"] = str(cwd)
        return self._hook(GUARD, payload)

    def _events(self) -> list[dict]:
        path = self.state / "ledger.sqlite"
        if not path.exists():
            return []
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(row) for row in conn.execute("select * from guard_events order by id")]
        finally:
            conn.close()

    def _register(self, session: str = SID) -> None:
        ledger.register_session(session, str(self.root), self.config)
        guard_log.record_session_start(session, self.state)


class GuardEventTests(GuardTelemetryCase):
    def test_an_ask_writes_exactly_one_row(self) -> None:
        output = json.loads(self._guard("kubectl delete pod web-1"))
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "ask")
        events = self._events()
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(
            (event["session_id"], event["hook"], event["rule"], event["decision"], event["tool"]),
            (SID, "PreToolUse", guard_log.pattern_rule("kubectl\\s+delete"), "ask", "Bash"),
        )
        self.assertEqual(event["detail"], "Bash: kubectl delete pod web-1")
        self.assertEqual(len(event["cmd_sha256"]), 64)
        self.assertEqual(event["fp_live"], guard_log.fp_live(self.patterns))

    def test_a_deny_writes_exactly_one_row(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        for args in (["init", "-q"], ["config", "user.name", "T"], ["config", "user.email", "t@example.com"]):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        (repo / "new.py").write_text(f"KEY = '{AWS_KEY}'\ntry:\n    f()\nexcept:\n    pass\n")
        subprocess.run(["git", "add", "new.py"], cwd=repo, check=True, capture_output=True)
        output = json.loads(self._guard("git commit -m add", cwd=repo))
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")
        events = self._events()
        self.assertEqual([(e["rule"], e["decision"]) for e in events], [("gate:CR-02", "deny")])

    def test_a_command_that_passes_writes_nothing(self) -> None:
        self.assertEqual(self._guard("ls -la").strip(), "")
        self.assertEqual(self._events(), [])

    def test_a_secret_in_the_command_never_reaches_detail(self) -> None:
        secrets = [AWS_KEY, GITHUB_TOKEN, "hunter2pass", "s3cr3t-value", "tok-abc-123", "pw0rd99"]
        command = (
            f"kubectl delete pod x --token {secrets[5]} AWS_KEY={secrets[0]} "
            f"curl https://deploy:{secrets[2]}@git.example.com -H 'Authorization: Bearer {secrets[3]}' "
            f"DB_PASSWORD='{secrets[4]}' {secrets[1]}"
        )
        self._guard(command)
        event = self._events()[0]
        for secret in secrets:
            self.assertNotIn(secret, event["detail"])
            self.assertNotIn(secret[:8], event["detail"])
        self.assertLessEqual(len(event["detail"]), len("Bash: ") + guard_log.DETAIL_CHARS)

    def test_a_secret_cut_by_the_length_limit_is_masked_before_the_cut(self) -> None:
        command = "x" * (guard_log.DETAIL_CHARS - 20) + f" {GITHUB_TOKEN}"
        detail = guard_log.detail("Bash", command)
        self.assertNotIn(GITHUB_TOKEN[:12], detail)

    def test_a_failed_write_counts_a_gap_and_keeps_the_decision(self) -> None:
        self.state.mkdir()
        (self.state / "ledger.sqlite").mkdir()
        output = json.loads(self._guard("kubectl delete pod web-1"))
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "ask")
        self.assertEqual(guard_log.gap_count(self.state), 1)
        self.assertIn("guard_log", (self.state / "hook-errors.log").read_text())
        (self.state / "ledger.sqlite").rmdir()
        self._guard("kubectl delete pod web-2")
        self.assertEqual(guard_report(self.config)["telemetry_gaps"], 1)

    def test_config_change_logs_one_row(self) -> None:
        self._hook(CONFIG_CHANGE, {"session_id": SID, "source": "user_settings", "file_path": "/tmp/settings.json"})
        events = self._events()
        self.assertEqual([(e["rule"], e["decision"], e["detail"]) for e in events],
                         [("config:change", "log", "user_settings /tmp/settings.json")])


class ReportTests(GuardTelemetryCase):
    def test_counts_per_rule_for_a_day_and_a_week_with_a_label(self) -> None:
        self._register()
        self._guard("kubectl delete pod a")
        self._guard("kubectl delete pod b")
        conn = sqlite3.connect(self.state / "ledger.sqlite")
        with conn:
            conn.execute("update guard_events set ts=? where id=1", (guard_log.time.strftime(
                guard_log.STAMP, time.gmtime(time.time() - 3 * 86400)),))
        conn.close()
        report = guard_report(self.config)
        [rule] = report["rules"]
        self.assertEqual((rule["ask_24h"], rule["ask_7d"], rule["deny_7d"]), (1, 2, 0))
        self.assertEqual(rule["label"], "Destructive cluster commands:")
        self.assertEqual(rule["last_session"], SID)
        self.assertEqual(report["unguarded"], [])

    def test_editing_the_standing_block_flags_running_sessions(self) -> None:
        claude_md = self.claude / "CLAUDE.md"
        claude_md.write_text(f"mine\n{guard_log.MARK_START}\nrule one\n{guard_log.MARK_END}\n")
        self._register()
        self.assertEqual(guard_report(self.config)["stale_sessions"], [])
        claude_md.write_text(claude_md.read_text().replace("mine", "edited outside the block"))
        self.assertEqual(guard_report(self.config)["stale_sessions"], [])
        claude_md.write_text(claude_md.read_text().replace("rule one", "rule two"))
        stale = guard_report(self.config)["stale_sessions"]
        self.assertEqual([item["session_id"] for item in stale], [SID])

    def test_a_session_that_never_registered_is_flagged_unguarded(self) -> None:
        self._register(SID)
        self._guard("kubectl delete pod a", session=SID)
        self._guard("kubectl delete pod a", session=OTHER)
        ledger.claim_path("claims-only-session", str(self.root / "x.py"), self.config)
        report = guard_report(self.config)
        self.assertEqual({item["session_id"] for item in report["unguarded"]}, {OTHER, "claims-only-session"})
        bare = [rule for rule in report["rules"] if rule["rule"] == "unguarded:bare"]
        self.assertEqual(bare[0]["warn_7d"], 2)

    def test_guard_code_changing_mid_session_shows_as_drift(self) -> None:
        self._register()
        self._guard("kubectl delete pod a")
        self.assertEqual(guard_report(self.config)["live_drift"], [])
        self.patterns.write_text(self.patterns.read_text() + "terraform\\s+destroy\n")
        self._guard("kubectl delete pod a")
        self.assertEqual(guard_report(self.config)["live_drift"], [{"session_id": SID, "fingerprints": 2}])

    def test_session_start_rolls_old_events_into_daily_counts(self) -> None:
        self._guard("kubectl delete pod a")
        old = time.strftime(guard_log.STAMP, time.gmtime(time.time() - 40 * 86400))
        conn = sqlite3.connect(self.state / "ledger.sqlite")
        with conn:
            conn.execute("update guard_events set ts=?", (old,))
        conn.close()
        self._guard("kubectl delete pod b")
        guard_log.record_session_start(SID, self.state)
        guard_log.record_session_start(SID, self.state)
        self.assertEqual(len(self._events()), 1)
        conn = sqlite3.connect(self.state / "ledger.sqlite")
        try:
            daily = conn.execute("select day, rule, deny, ask, warn from guard_daily").fetchall()
        finally:
            conn.close()
        self.assertEqual(daily, [(old[:10], guard_log.pattern_rule("kubectl\\s+delete"), 0, 1, 0)])

    def test_no_ledger_is_reported_unavailable(self) -> None:
        self.assertEqual(guard_report(self.config), {"available": False, "reason": "no ledger yet"})

    def test_session_start_hook_records_fingerprints(self) -> None:
        # A copy of the workbench, so the hook's background self-update never touches this clone.
        workbench = self.root / "workbench"
        shutil.copytree(REPO / "agent_workbench", workbench / "agent_workbench")
        for part in ("hooks", "gates"):
            shutil.copytree(REPO / "harness" / part, workbench / "harness" / part)
        shutil.copy(REPO / "run_cli.py", workbench / "run_cli.py")
        (self.root / "empty").mkdir()
        self.env["AGENT_WORKBENCH_INDEX_ROOTS"] = str(self.root / "empty")
        self._hook(workbench / "harness" / "hooks" / "session-start.sh", {"session_id": SID, "source": "startup"})
        conn = sqlite3.connect(self.state / "ledger.sqlite")
        try:
            row = conn.execute("select fp_start from session_fingerprints where session_id=?", (SID,)).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        self.assertNotIn("guard_log", (self.state / "hook-errors.log").read_text())


class FailClosedTests(GuardTelemetryCase):
    """Whatever state .state, the error log or the ledger is in, the decision is printed."""

    def setUp(self) -> None:
        super().setUp()
        self.addCleanup(self._restore_modes)

    def _restore_modes(self) -> None:
        for path in (self.state, self.state / "hook-errors.log"):
            if path.exists() and not path.is_symlink():
                path.chmod(0o755 if path.is_dir() else 0o644)

    def _assert_asks(self) -> None:
        output = self._guard("kubectl delete pod web-1")
        self.assertEqual(json.loads(output)["hookSpecificOutput"]["permissionDecision"], "ask", output)

    def test_unwritable_log_file(self) -> None:
        self.state.mkdir()
        (self.state / "hook-errors.log").write_text("")
        (self.state / "hook-errors.log").chmod(0o444)
        self._assert_asks()
        self.assertEqual(len(self._events()), 1)

    def test_missing_state_dir(self) -> None:
        self._assert_asks()
        self.assertEqual(len(self._events()), 1)

    def test_unwritable_state_dir(self) -> None:
        self.state.mkdir()
        self.state.chmod(0o555)
        self._assert_asks()

    def test_state_dir_is_a_file(self) -> None:
        self.state.write_text("not a directory")
        self._assert_asks()

    def test_locked_ledger(self) -> None:
        self._guard("kubectl delete pod warm-up")
        conn = sqlite3.connect(self.state / "ledger.sqlite", isolation_level=None)
        conn.execute("begin exclusive")
        try:
            self._assert_asks()
        finally:
            conn.execute("rollback")
            conn.close()
        self.assertEqual(guard_log.gap_count(self.state), 1)

    def test_deny_survives_an_unwritable_log_file(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        for args in (["init", "-q"], ["config", "user.name", "T"], ["config", "user.email", "t@example.com"]):
            subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        (repo / "new.py").write_text(f"KEY = '{AWS_KEY}'\n")
        subprocess.run(["git", "add", "new.py"], cwd=repo, check=True, capture_output=True)
        self.state.mkdir()
        (self.state / "hook-errors.log").write_text("")
        (self.state / "hook-errors.log").chmod(0o444)
        output = json.loads(self._guard("git commit -m add", cwd=repo))
        self.assertEqual(output["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_config_change_still_records_with_an_unwritable_log_file(self) -> None:
        self.state.mkdir()
        (self.state / "hook-errors.log").write_text("")
        (self.state / "hook-errors.log").chmod(0o444)
        self._hook(CONFIG_CHANGE, {"session_id": SID, "source": "user_settings"})
        self.assertEqual([e["rule"] for e in self._events()], ["config:change"])


SLACK_TOKEN = "xoxb-" + "123456789012-" + "abcDEF123456"
SK_ANT = "sk-" + "ant-api03-" + "Zx9Yw8" * 6
JWT = "ey" + "JhbGciOiJIUzI1NiJ9.ey" + "JzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U"
KEY_HEADER = "-----BEGIN " + "RSA PRIVATE KEY-----"
# (command, the secret that must not survive)
REDACTION_CASES = [
    ("curl -H 'Authorization: Basic YWRtaW46aHVudGVyMg=='", "YWRtaW46aHVudGVyMg"),
    ("curl -H 'Authorization: Bearer abc123short'", "abc123short"),
    (f"export ANTHROPIC={SK_ANT}", SK_ANT[:16]),
    (f"echo {SK_ANT}", SK_ANT[:16]),
    ("DB_PASS=hunter2 ./run", "hunter2"),
    ("export PRIVATE_KEY=abcdef0123456789", "abcdef0123456789"),
    ("mysql -u root -phunter2 prod", "hunter2"),
    ("mysqldump --host db -phunter2 app", "hunter2"),
    ("curl -u admin:hunter2 https://api.example.com", "hunter2"),
    ("curl --user admin:hunter2 https://api.example.com", "hunter2"),
    ("sshpass -p hunter2 ssh host", "hunter2"),
    ("curl -H 'Cookie: session=0f9e8d7c6b5a' https://x.example.com", "0f9e8d7c6b5a"),
    (f"curl -H 'X-Token: {JWT}'", "dozjgNryP4J3"),
    (f"aws configure set key {AWS_KEY}", AWS_KEY),
    ("AWS=" + "ASIA" + "Q7" * 8, "ASIA" + "Q7" * 8),
    (f"git push https://{GITHUB_TOKEN}@github.com/o/r", GITHUB_TOKEN),
    ("git clone https://glpat0123456789abcdefghij@git.example.com/o/r", "glpat0123456789abcdefghij"),
    (f"echo {SLACK_TOKEN}", SLACK_TOKEN),
    ("echo xox" + "b-123456-abcdef", "123456-abcdef"),
    (f"echo '{KEY_HEADER} MIIBOgIBAAJBAKj34'", "MIIBOgIB"),
    ("mongosh mongodb://app:pw1234@db.example.com", "pw1234"),
    ("git clone https://deploy:s3cretpass@git.example.com/r.git", "s3cretpass"),
    ("deploy --token tok-abc-123", "tok-abc-123"),
    ("deploy --password 'hunter2'", "hunter2"),
    ("DB_PASSWORD='tok-abc-123' ./migrate", "tok-abc-123"),
    ("api_key=abcd1234 ./sync", "abcd1234"),
    ('password: "correcthorsebattery"', "correcthorsebattery"),
]
KEPT = ["ssh://git@git.example.com/repo", "MAX_TOKENS=4096", "path=/usr/local", "mkdir -p build", "git log -p HEAD"]


class RedactionTableTests(unittest.TestCase):
    def test_every_secret_shape_is_masked_in_detail(self) -> None:
        for command, secret in REDACTION_CASES:
            with self.subTest(command=command):
                self.assertNotIn(secret, redact(command))
                self.assertNotIn(secret, guard_log.detail("Bash", command))

    def test_near_misses_are_kept(self) -> None:
        for text in KEPT:
            self.assertEqual(redact(text), text)

    def test_scanners_still_exports_the_one_pattern_set(self) -> None:
        from agent_workbench import redaction, scanners

        self.assertIs(scanners.REDACT_PATTERNS, redaction.REDACT_PATTERNS)
        self.assertIs(scanners.SECRET_PATTERNS, redaction.SECRET_PATTERNS)


class GapCounterTests(unittest.TestCase):
    def test_parallel_failures_lose_no_counts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = (
                "import sys; sys.path.insert(0, sys.argv[1]); import guard_log, pathlib\n"
                "for _ in range(25): guard_log.count_gap(pathlib.Path(sys.argv[2]))"
            )
            procs = [
                subprocess.Popen([sys.executable, "-c", script, str(REPO / "harness" / "hooks" / "lib"), tmp])
                for _ in range(8)
            ]
            for proc in procs:
                self.assertEqual(proc.wait(timeout=60), 0)
            self.assertEqual(guard_log.gap_count(Path(tmp)), 200)


if __name__ == "__main__":
    unittest.main()
