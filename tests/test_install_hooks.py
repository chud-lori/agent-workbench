from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]

spec = importlib.util.spec_from_file_location("install_hooks", REPO / "harness" / "install_hooks.py")
install_hooks = importlib.util.module_from_spec(spec)
spec.loader.exec_module(install_hooks)


class InstallHooksTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.settings = Path(self.tmp.name) / "settings.json"

    def read(self) -> dict:
        return json.loads(self.settings.read_text())

    def test_fresh_install_wires_every_hook(self) -> None:
        # A claude that cannot run installs everything, whatever version this machine has.
        changes = install_hooks.install(self.settings, claude=str(Path(self.tmp.name) / "missing"))
        self.assertEqual(len(changes), len(install_hooks.HOOK_SPECS))
        cfg = self.read()
        self.assertEqual(
            set(cfg["hooks"]),
            {"SessionStart", "UserPromptSubmit", "Stop", "PreToolUse", "PostToolUse", "SubagentStart", "PostModelSwitch",
             "ConfigChange", "PermissionRequest"},
        )
        self.assertIn("harness/hooks/model-switch.sh", cfg["hooks"]["PostModelSwitch"][0]["hooks"][0]["command"])
        session = cfg["hooks"]["SessionStart"][0]
        self.assertEqual(session["matcher"], "startup|resume|clear|compact")
        self.assertIn("harness/hooks/session-start.sh", session["hooks"][0]["command"])
        self.assertEqual(cfg["hooks"]["PreToolUse"][0]["matcher"], "Bash")

    def test_post_model_switch_needs_a_claude_code_that_knows_it(self) -> None:
        stub = Path(self.tmp.name) / "claude"
        for version, wired in (("2.1.250", False), ("2.1.251", True), ("2.2.0", True)):
            stub.write_text(f"#!/bin/sh\necho '{version} (Claude Code)'\n")
            stub.chmod(0o755)
            self.settings.unlink(missing_ok=True)
            install_hooks.install(self.settings, claude=str(stub))
            self.assertEqual("PostModelSwitch" in self.read()["hooks"], wired, version)
            self.assertIn("SessionStart", self.read()["hooks"])
        self.settings.unlink()
        install_hooks.install(self.settings, claude=str(Path(self.tmp.name) / "missing"))
        self.assertIn("PostModelSwitch", self.read()["hooks"])

    def test_subagent_recall_is_wired_on_agent_spawn_and_subagent_start(self) -> None:
        install_hooks.install(self.settings)
        cfg = self.read()
        agent = [e for e in cfg["hooks"]["PreToolUse"] if e.get("matcher") == "Agent"]
        self.assertEqual(len(agent), 1)
        self.assertIn("harness/hooks/subagent-recall.sh", agent[0]["hooks"][0]["command"])
        (start,) = cfg["hooks"]["SubagentStart"]
        self.assertNotIn("matcher", start)
        self.assertIn("harness/hooks/subagent-recall.sh", start["hooks"][0]["command"])

    def test_reinstall_is_idempotent(self) -> None:
        install_hooks.install(self.settings)
        before = self.read()
        changes = install_hooks.install(self.settings)
        self.assertEqual(changes, [])
        self.assertEqual(self.read(), before)

    def test_upgrades_matcherless_session_start_entry(self) -> None:
        # An existing install (pre-compaction-matcher) gains the matcher in place.
        self.settings.write_text(json.dumps({
            "hooks": {"SessionStart": [{"hooks": [{
                "type": "command",
                "command": "bash /old/clone/harness/hooks/session-start.sh",
                "timeout": 20,
                "statusMessage": "Loading brain notes",
            }]}]},
            "other": {"kept": True},
        }))
        install_hooks.install(self.settings)
        cfg = self.read()
        session_entries = [
            e for e in cfg["hooks"]["SessionStart"]
            if any("session-start.sh" in h["command"] for h in e["hooks"])
        ]
        self.assertEqual(len(session_entries), 1)  # upgraded, not duplicated
        self.assertEqual(session_entries[0]["matcher"], "startup|resume|clear|compact")
        # Command path re-pointed at this clone; unrelated settings untouched.
        self.assertIn(str(REPO), session_entries[0]["hooks"][0]["command"])
        self.assertEqual(cfg["other"], {"kept": True})

    def test_remove_strips_only_our_hooks(self) -> None:
        install_hooks.install(self.settings)
        cfg = self.read()
        cfg["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": "echo third-party"}]})
        self.settings.write_text(json.dumps(cfg))

        install_hooks.remove(self.settings)
        cfg = self.read()
        self.assertEqual(list(cfg["hooks"]), ["Stop"])
        self.assertEqual(cfg["hooks"]["Stop"][0]["hooks"][0]["command"], "echo third-party")

    def test_default_hook_set_is_unchanged(self) -> None:
        self.assertEqual(
            [(event, matcher, script) for event, matcher, script, _, _ in install_hooks.HOOK_SPECS],
            [
                ("SessionStart", "startup|resume|clear|compact", "session-start.sh"),
                ("UserPromptSubmit", None, "prompt-recall.sh"),
                ("Stop", None, "stop-memory-checkpoint.sh"),
                ("PreToolUse", "Bash", "pretooluse-guard.sh"),
                ("PreToolUse", "Edit|Write|MultiEdit|NotebookEdit|Read|Grep|Glob|Agent", "crew-guard.sh"),
                ("PermissionRequest", None, "permission-request.sh"),
                ("PreToolUse", "Agent", "subagent-recall.sh"),
                ("PostToolUse", "Edit|Write|MultiEdit|NotebookEdit", "claim-edit.sh"),
                ("PreToolUse", "Bash", "run-writes.sh"),
                ("PostToolUse", "Edit|Write|MultiEdit|NotebookEdit|Bash", "run-writes.sh"),
                ("SubagentStart", None, "subagent-recall.sh"),
                ("PostModelSwitch", None, "model-switch.sh"),
                ("ConfigChange", None, "config-change.sh"),
            ],
        )
        install_hooks.install(self.settings)
        self.assertNotIn("session-state.sh", self.settings.read_text())
        self.assertNotIn("statusLine", self.read())

    def test_crew_install_adds_state_hooks_and_wraps_the_status_line(self) -> None:
        self.settings.write_text(json.dumps({"statusLine": {"type": "command", "command": "~/bin/my line.sh", "padding": 1}}))
        missing = str(Path(self.tmp.name) / "missing")
        changes = install_hooks.install(self.settings, crew=True, claude=missing)
        self.assertEqual(len(changes), len(install_hooks.HOOK_SPECS) + len(install_hooks.CREW_HOOK_SPECS) + 1)
        cfg = self.read()
        for event in ("PermissionRequest", "Notification", "StopFailure", "SessionEnd"):
            commands = [hook["command"] for entry in cfg["hooks"][event] for hook in entry["hooks"]]
            self.assertTrue(any("harness/hooks/session-state.sh" in command for command in commands), event)
        self.assertEqual(len(cfg["hooks"]["Stop"]), 2)
        ask = [e for e in cfg["hooks"]["PreToolUse"] if e.get("matcher") == "AskUserQuestion"]
        self.assertEqual(len(ask), 1)
        self.assertEqual(cfg["statusLine"]["padding"], 1)
        self.assertEqual(install_hooks._wrapped_statusline(cfg), "~/bin/my line.sh")
        self.assertEqual(install_hooks.install(self.settings, crew=True, claude=missing), [])

        install_hooks.remove(self.settings)
        self.assertEqual(self.read(), {"statusLine": {"type": "command", "command": "~/bin/my line.sh", "padding": 1}})

    def test_crew_install_without_a_status_line_adds_one_that_remove_takes_out(self) -> None:
        install_hooks.install(self.settings, crew=True)
        self.assertEqual(install_hooks._wrapped_statusline(self.read()), "")
        install_hooks.remove(self.settings)
        self.assertNotIn("statusLine", self.read())

    def test_remove_on_empty_settings_is_a_noop(self) -> None:
        self.assertEqual(install_hooks.remove(self.settings), [])
        self.assertFalse(self.settings.exists())


if __name__ == "__main__":
    unittest.main()
