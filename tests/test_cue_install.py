from __future__ import annotations

import importlib.util
import json
import os
import plistlib
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_workbench import cues
from agent_workbench.config import WorkbenchConfig

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("install_notify", REPO / "harness" / "install_notify.py")
install_notify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install_notify)


class InstallCuesTests(unittest.TestCase):
    """Every scheduler call goes to a stub; nothing is installed on this machine."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / "home"
        self.state = self.root / "state"
        env = mock.patch.dict(os.environ, {"AGENT_WORKBENCH_STATE_DIR": str(self.state)})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("XDG_CONFIG_HOME", None)
        self.calls: list[list[str]] = []
        self.crontab = ""
        self.systemd = False

    def run_stub(self, args, input=None):
        self.calls.append(args)
        if args[:2] == ["crontab", "-l"]:
            if not self.crontab:
                return subprocess.CompletedProcess(args, 1, "", "crontab: no crontab for user")
            return subprocess.CompletedProcess(args, 0, self.crontab, "")
        if args[:2] == ["crontab", "-"]:
            self.crontab = input
        if args[:3] == ["systemctl", "--user", "show-environment"]:
            return subprocess.CompletedProcess(args, 0 if self.systemd else 1, "", "")
        return subprocess.CompletedProcess(args, 0, "", "")

    def which(self, name: str) -> str | None:
        if name in ("systemctl", "loginctl"):
            return f"/usr/bin/{name}" if self.systemd else None
        return "/usr/bin/crontab" if name == "crontab" else None

    def agents(self) -> Path:
        return self.home / "Library" / "LaunchAgents"

    def test_local_mode_on_macos_replaces_the_notifier_with_the_tick_timer(self) -> None:
        os.environ["PATH"] = "/opt/node/bin:/usr/bin"
        install_notify.install(self.home, "Darwin", self.run_stub)
        notifier = plistlib.loads((self.agents() / "agent-workbench.notify-due.plist").read_bytes())
        self.assertEqual(notifier["EnvironmentVariables"], {"AGENT_WORKBENCH_STATE_DIR": str(self.state)})
        self.assertTrue((self.agents() / "agent-workbench.notify-due.plist").exists())
        which = lambda name: "/opt/tools/claude" if name == "claude" else None
        install_notify.install_cues(self.home, "Darwin", "local", self.run_stub, which)
        self.assertFalse((self.agents() / "agent-workbench.notify-due.plist").exists())
        tick = plistlib.loads((self.agents() / "agent-workbench.cue-tick.plist").read_bytes())
        self.assertEqual(tick["ProgramArguments"][-2:], ["cue", "tick"])
        self.assertEqual(tick["StartInterval"], 120)
        self.assertEqual(tick["EnvironmentVariables"], {
            "AGENT_WORKBENCH_STATE_DIR": str(self.state),
            "AGENT_WORKBENCH_CLAUDE_BIN": "/opt/tools/claude",
            "PATH": "/opt/node/bin:/usr/bin",
        })
        entries = json.loads((self.state / "crew" / "os-entries.json").read_text())
        self.assertEqual((entries["mode"], [entry["job"] for entry in entries["entries"]]), ("local", ["cue-tick"]))
        self.assertEqual((self.state / "crew" / "os-entries.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads((self.state / "crew" / "dispatcher.json").read_text())["mode"], "local")
        self.assertEqual(
            install_notify.install(self.home, "Darwin", self.run_stub),
            ["the cue dispatcher notifies due reminders itself - nothing installed"],
        )

    def test_a_missing_claude_is_reported(self) -> None:
        changes = install_notify.install_cues(self.home, "Darwin", "local", self.run_stub, lambda name: None)
        self.assertTrue(any(change.startswith("claude is not on PATH") for change in changes), changes)

    def test_a_refused_dispatcher_json_is_replaced_not_trusted(self) -> None:
        crew = self.state / "crew"
        crew.mkdir(parents=True)
        path = crew / "dispatcher.json"
        for content, mode in ((json.dumps({"mode": "local", "claude": "/tmp/elsewhere/claude", "alert_argv": ["x"]}), 0o666), ("{not json", 0o600)):
            path.write_text(content)
            os.chmod(path, mode)
            changes = install_notify.install_cues(self.home, "Darwin", "server", self.run_stub, self.which)
            self.assertEqual(json.loads(path.read_text()), {"mode": "server"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertTrue(any("replaced with the mode alone" in change for change in changes), changes)

    def test_an_accepted_dispatcher_json_keeps_its_settings(self) -> None:
        crew = self.state / "crew"
        crew.mkdir(parents=True)
        path = crew / "dispatcher.json"
        path.write_text(json.dumps({"mode": "local", "max_concurrent": 3}))
        os.chmod(path, 0o600)
        install_notify.install_cues(self.home, "Darwin", "server", self.run_stub, self.which)
        self.assertEqual(json.loads(path.read_text()), {"mode": "server", "max_concurrent": 3})

    def test_server_mode_on_macos_keeps_the_loop_alive(self) -> None:
        install_notify.install_cues(self.home, "Darwin", "server", self.run_stub, self.which)
        loop = plistlib.loads((self.agents() / "agent-workbench.cue-run.plist").read_bytes())
        self.assertEqual((loop["KeepAlive"], loop["RunAtLoad"]), ({"SuccessfulExit": False}, True))
        self.assertNotIn("StartInterval", loop)
        deadman = plistlib.loads((self.agents() / "agent-workbench.cue-deadman.plist").read_bytes())
        self.assertEqual((deadman["ProgramArguments"][-3:], deadman["StartInterval"]), (["cue", "deadman", "--restart"], 300))
        self.assertIn(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(self.agents() / "agent-workbench.cue-run.plist")], self.calls)

    def test_server_mode_on_linux_uses_supervised_units_and_linger(self) -> None:
        self.systemd = True
        install_notify.install_cues(self.home, "Linux", "server", self.run_stub, self.which)
        units = self.home / ".config" / "systemd" / "user"
        service = (units / "agent-workbench-cue-run.service").read_text()
        for line in ("Restart=on-failure", "KillMode=process", "WantedBy=default.target"):
            self.assertIn(line, service)
        self.assertFalse((units / "agent-workbench-cue-run.timer").exists())
        self.assertIn("Persistent=true", (units / "agent-workbench-cue-deadman.timer").read_text())
        self.assertIn(["systemctl", "--user", "enable", "--now", "agent-workbench-cue-run.service"], self.calls)
        self.assertIn(["loginctl", "enable-linger"], self.calls)
        install_notify.remove_all(self.home, "Linux", self.run_stub, self.which)
        self.assertEqual(list(units.iterdir()), [])
        self.assertFalse((self.state / "crew" / "os-entries.json").exists())

    def test_server_mode_without_systemd_installs_nothing_for_the_loop(self) -> None:
        changes = install_notify.install_cues(self.home, "Linux", "server", self.run_stub, self.which)
        self.assertIn("cue-run needs systemd user units to supervise it - nothing installed", changes)
        self.assertNotIn("cue run", self.crontab)

    def test_os_diff_reports_a_hand_edited_crontab_line_and_apply_restores_it(self) -> None:
        self.crontab = "0 1 * * * backup\n"
        install_notify.install_cues(self.home, "Linux", "local", self.run_stub, self.which)
        clean = install_notify.diff(self.home, "Linux", self.run_stub, self.which)
        self.assertEqual([clean[key] for key in ("missing", "changed", "unmanaged", "both")], [[], [], [], []])
        self.crontab = self.crontab.replace("*/2 * * * *", "*/30 * * * *")
        self.crontab += "* * * * * python3 /opt/wb/run_cli.py cue tick\n"
        report = install_notify.diff(self.home, "Linux", self.run_stub, self.which)
        self.assertEqual([entry["job"] for entry in report["changed"]], ["cue-tick"])
        self.assertIn("*/30", report["changed"][0]["now"])
        self.assertEqual([entry["line"] for entry in report["unmanaged"]], ["* * * * * python3 /opt/wb/run_cli.py cue tick"])
        before = self.crontab
        install_notify.diff(self.home, "Linux", self.run_stub, self.which)
        self.assertEqual(self.crontab, before, "os-diff wrote without --apply")
        install_notify.apply(self.home, "Linux", self.run_stub, self.which)
        self.assertEqual(install_notify.diff(self.home, "Linux", self.run_stub, self.which)["changed"], [])
        self.assertIn("0 1 * * * backup", self.crontab)

    def test_os_diff_reports_missing_changed_and_jobs_in_both_places(self) -> None:
        install_notify.install_cues(self.home, "Darwin", "local", self.run_stub, self.which)
        plist = self.agents() / "agent-workbench.cue-tick.plist"
        plist.write_bytes(plist.read_bytes().replace(b"<integer>120</integer>", b"<integer>600</integer>"))
        (self.agents() / "agent-workbench.notify-due.plist").write_bytes(b"x")
        self.crontab = "0 3 * * * /usr/local/bin/backup --all\n"
        report = cues.os_diff(
            WorkbenchConfig(workbench_home=self.state), home=self.home, system="Darwin", run=self.run_stub, which=self.which
        )
        self.assertEqual([entry["job"] for entry in report["changed"]], ["cue-tick"])
        self.assertTrue(any(item["job"] == "notify-due" for item in report["both"]))
        plist.unlink()
        self.assertEqual(
            [entry["job"] for entry in install_notify.diff(self.home, "Darwin", self.run_stub, self.which)["missing"]], ["cue-tick"]
        )

    def test_a_command_cue_also_in_crontab_runs_in_both_places(self) -> None:
        install_notify.install_cues(self.home, "Linux", "local", self.run_stub, self.which)
        self.crontab += "0 3 * * * /usr/local/bin/backup --all\n"
        report = install_notify.diff(self.home, "Linux", self.run_stub, self.which, commands=[["/usr/local/bin/backup", "--all"]])
        self.assertEqual([item["job"] for item in report["both"]], ["/usr/local/bin/backup --all"])


class SetupFlagTests(unittest.TestCase):
    def test_setup_installs_dispatcher_units_only_behind_their_flags(self) -> None:
        text = (REPO / "setup.sh").read_text()
        cues_block = re.search(r'^if \[ "\$CUES" = "y" \]; then\n(.*?)\nfi\n', text, re.S | re.M)
        crew_block = re.search(r'^if \[ "\$CREW" = "y" \]; then\n(.*?)\nfi\n', text, re.S | re.M)
        self.assertIn("install_notify.py\" --cues local", cues_block.group(1))
        self.assertIn("install_notify.py\" --cues server", crew_block.group(1))
        self.assertIn("CUES=n\n", text)
        self.assertNotIn("--cues", text.replace(cues_block.group(0), "").replace(crew_block.group(0), "").split("--- Pick harnesses")[1])

    def test_setup_refuses_both_modes_at_once(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            proc = subprocess.run(
                ["bash", str(REPO / "setup.sh"), "--cues", "--crew"], capture_output=True, text=True, timeout=30,
                env={**os.environ, "HOME": home}, stdin=subprocess.DEVNULL,
            )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("pick one", proc.stderr)

    def test_uninstall_removes_every_job(self) -> None:
        self.assertIn('install_notify.py" --remove', (REPO / "uninstall.sh").read_text())
        self.assertEqual(
            {job.name for job in install_notify.ALL_JOBS}, {"notify-due", "cue-tick", "cue-run", "cue-deadman"}
        )


class RunIdentityTests(unittest.TestCase):
    def test_the_run_env_names_are_the_registry_launch_names(self) -> None:
        from agent_workbench import ledger

        self.assertEqual(cues.RUN_ENV["run_id"], ledger.LAUNCH_ENV["run_id"])
        self.assertEqual(set(cues.RUN_ENV.values()), {
            "AGENT_WORKBENCH_RUN_ID", "AGENT_WORKBENCH_CUE_ID", "AGENT_WORKBENCH_CHAIN_ID", "AGENT_WORKBENCH_CUE_DEPTH",
        })


if __name__ == "__main__":
    unittest.main()
