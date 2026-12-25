from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from agent_workbench import skill_packs
from agent_workbench.config import WorkbenchConfig

REPO = Path(__file__).resolve().parents[1]


class SkillPackBriefTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / ".claude"
        (self.home / "plugins").mkdir(parents=True)
        self.config = WorkbenchConfig(claude_home=self.home)
        self.skill = Path(self.tmp.name) / "cache" / "pstack" / "1.0" / "skills" / "poteto-mode" / "SKILL.md"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _install(self, enabled: bool = True, file: bool = True) -> None:
        if file:
            self.skill.parent.mkdir(parents=True)
            self.skill.write_text("# mode\n")
        root = str(self.skill.parents[2])
        (self.home / "plugins" / "installed_plugins.json").write_text(
            json.dumps({"version": 2, "plugins": {"pstack@cursor-plugins": [{"scope": "user", "installPath": root}]}})
        )
        (self.home / "settings.json").write_text(json.dumps({"enabledPlugins": {"pstack@cursor-plugins": enabled}}))

    def test_an_installed_pack_names_its_mode_skill(self) -> None:
        self._install()
        out = skill_packs.session_brief('{"source": "startup"}', self.config)
        self.assertIn(str(self.skill), out)
        self.assertIn(str(self.skill), skill_packs.session_brief('{"source": "compact"}', self.config))

    def test_nothing_without_the_pack_on_resume_or_when_disabled(self) -> None:
        self.assertEqual(skill_packs.session_brief('{"source": "startup"}', self.config), "")
        self._install(enabled=False)
        self.assertEqual(skill_packs.session_brief('{"source": "startup"}', self.config), "")
        self._install(enabled=True, file=False)
        self.assertEqual(skill_packs.session_brief('{"source": "resume"}', self.config), "")

    def test_a_missing_skill_file_or_bad_json_prints_nothing(self) -> None:
        (self.home / "plugins" / "installed_plugins.json").write_text("{not json")
        self.assertEqual(skill_packs.session_brief("{}", self.config), "")
        self._install(file=False)
        self.assertEqual(skill_packs.session_brief("{}", self.config), "")

    def test_the_session_start_hook_prints_the_pointer(self) -> None:
        self._install()
        workbench = Path(self.tmp.name) / "workbench"
        shutil.copytree(REPO / "agent_workbench", workbench / "agent_workbench")
        shutil.copytree(REPO / "harness" / "hooks", workbench / "harness" / "hooks")
        shutil.copy(REPO / "run_cli.py", workbench / "run_cli.py")
        env = {**os.environ, "AGENT_WORKBENCH_CLAUDE_HOME": str(self.home),
               "AGENT_WORKBENCH_STATE_DIR": str(Path(self.tmp.name) / "state")}
        out = subprocess.run(
            ["bash", str(workbench / "harness" / "hooks" / "session-start.sh")],
            input='{"session_id": "s1", "source": "startup"}', capture_output=True, text=True, env=env, timeout=60,
        ).stdout
        self.assertIn(str(self.skill), out)


if __name__ == "__main__":
    unittest.main()
