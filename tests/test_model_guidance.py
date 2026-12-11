from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_workbench import cli, knowledge, model_guidance, prompt_recall
from agent_workbench.config import WorkbenchConfig

REPO = Path(__file__).resolve().parents[1]
GUIDANCE = REPO / "harness" / "model-guidance"
HEADER = "Prompting guidance for"

GUIDE = """---
models: [claude-test-1-0]
aliases: [tester]
source: https://platform.claude.com/docs/en/build-with-claude/prompt-engineering/prompting-claude-test-1-0
fetched: 2026-01-01
source_sha256: {sha}
---

## all
- All bullet. [§calibrate-effort]

## interactive
- Interactive bullet. [§progress]

## unattended
- Unattended bullet. [§finish]

## lead
- Lead bullet. [§teams]

## member

## subagent
- Subagent bullet. [§finish]
"""
PAGE = "# Prompting\n## Calibrate effort\nSee [x](https://example.invalid/p#progress) and [y](https://example.invalid/p#finish).\n## Teams\n"


def write_guide(directory: Path, text: str | None = None, name: str = "claude-test-1-0.md") -> Path:
    import hashlib

    path = directory / name
    path.write_text(text if text is not None else GUIDE.format(sha=hashlib.sha256(PAGE.encode()).hexdigest()))
    return path


class ShippedGuidanceTests(unittest.TestCase):
    def test_the_four_model_files_pass_the_validator(self) -> None:
        names = sorted(path.name for path in GUIDANCE.glob("claude-*.md"))
        self.assertEqual(names, ["claude-fable-5-2.md", "claude-haiku-5-5.md", "claude-opus-5-5.md", "claude-sonnet-5-5.md"])
        self.assertEqual(model_guidance.validate(GUIDANCE), [])
        result = subprocess.run(["python3", str(GUIDANCE / "validate.py")], capture_output=True, text=True, timeout=30)
        self.assertEqual((result.returncode, result.stdout), (0, ""))

    def test_rendered_blocks_drop_anchors_and_keep_mode_sections_apart(self) -> None:
        interactive = model_guidance.interactive_guidance("claude-opus-5-5")
        unattended = model_guidance.unattended_guidance("claude-opus-5-5")
        self.assertNotIn("[§", interactive + unattended)
        self.assertIn("one line what you are about to do", interactive)
        self.assertNotIn("one line what you are about to do", unattended)
        self.assertIn("Take the step", unattended)
        self.assertNotIn("Take the step", interactive)
        self.assertIn("Time matters", model_guidance.interactive_guidance("claude-opus-5-5", role="lead"))


class ValidatorTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def test_a_good_file_passes(self) -> None:
        write_guide(self.dir)
        self.assertEqual(model_guidance.validate(self.dir), [])

    def test_a_bullet_without_an_anchor_is_named(self) -> None:
        write_guide(self.dir, GUIDE.format(sha="0" * 64).replace("Lead bullet. [§teams]", "Lead bullet."))
        self.assertEqual(model_guidance.validate(self.dir), ["claude-test-1-0.md: ## lead bullet has no [§anchor]: Lead bullet."])

    def test_a_block_over_budget_is_named(self) -> None:
        write_guide(self.dir, GUIDE.format(sha="0" * 64).replace("Subagent bullet.", "Subagent bullet " + "x" * 400))
        self.assertEqual(model_guidance.validate(self.dir), [
            f"claude-test-1-0.md: subagent block is "
            f"{model_guidance.rendered_sizes(model_guidance.load(self.dir / 'claude-test-1-0.md'))['subagent']} chars, over 400"
        ])

    def test_missing_frontmatter_and_sections_are_named(self) -> None:
        write_guide(self.dir, GUIDE.format(sha="0" * 64).replace("fetched: 2026-01-01\n", "").replace("## member\n", ""))
        problems = model_guidance.validate(self.dir)
        self.assertIn("claude-test-1-0.md: frontmatter lacks fetched", problems)
        self.assertIn("claude-test-1-0.md: no ## member section", problems)


class LookupTests(unittest.TestCase):
    def test_exact_id_alias_and_suffixed_ids_find_the_file(self) -> None:
        for model in ("claude-opus-5-5", "opus", "claude-opus-5-5[1m]", "claude-opus-5-5-20261101", "Claude-Opus-5-5"):
            self.assertEqual(model_guidance.lookup(model)["stem"], "claude-opus-5-5", model)
        self.assertEqual(model_guidance.lookup("claude-mythos-5-2")["stem"], "claude-fable-5-2")

    def test_an_unknown_or_newer_model_gets_nothing(self) -> None:
        for model in ("claude-opus-5-6", "claude-opus-4-8", "some-other-model", "", None):
            self.assertIsNone(model_guidance.lookup(model), model)
            self.assertEqual(model_guidance.interactive_guidance(model), "")
            self.assertEqual(model_guidance.subagent_guidance(model), "")
            self.assertEqual(model_guidance.unattended_guidance(model), "")

    def test_a_family_file_is_the_last_resort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            write_guide(directory)
            self.assertIsNone(model_guidance.lookup("claude-test-1-1", directory))
            write_guide(directory, GUIDE.format(sha="0" * 64).replace("claude-test-1-0]", "claude-test]"), "claude-test.md")
            self.assertEqual(model_guidance.lookup("claude-test-1-1", directory)["stem"], "claude-test")
            self.assertEqual(model_guidance.lookup("claude-test-1-0", directory)["stem"], "claude-test-1-0")


class SourceCheckTests(unittest.TestCase):
    def test_an_unchanged_source_reports_no_change_so_the_refresh_opens_no_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            write_guide(Path(tmp))
            report = model_guidance.source_check("claude-test-1-0", PAGE, Path(tmp))
            self.assertEqual((report["changed"], report["missing_anchors"]), (False, []))
            edited = model_guidance.source_check("claude-test-1-0", PAGE.replace("## Teams\n", ""), Path(tmp))
            self.assertEqual((edited["changed"], edited["missing_anchors"]), (True, ["teams"]))
            self.assertIn("error", model_guidance.source_check("claude-nothing-1-0", PAGE, Path(tmp)))


class StatusTests(unittest.TestCase):
    def test_stale_files_and_recent_models_without_a_file_are_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as guides:
            config = WorkbenchConfig(workbench_home=Path(tmp))
            write_guide(Path(guides))
            fetched = time.mktime(time.strptime("2026-01-01", "%Y-%m-%d"))
            fresh = model_guidance.guidance_status(config, Path(guides), now=fetched + 86400)
            self.assertEqual(fresh, {"stale": [], "models_without_guidance": []})
            prompt_recall.record_session_model("s1", "claude-test-1-0", config)
            prompt_recall.record_session_model("s2", "claude-new-2-0", config)
            conn = sqlite3.connect(Path(tmp) / "ledger.sqlite")
            conn.execute("create table sessions(session_id text primary key, started_at text not null, model text)")
            now = time.time()
            conn.execute("insert into sessions values('s3', ?, 'claude-ledger-3-0')", (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),))
            conn.execute("insert into sessions values('s4', '2020-01-01T00:00:00Z', 'claude-old-1-0')")
            conn.commit()
            conn.close()
            status = model_guidance.guidance_status(config, Path(guides), now=now)
            self.assertEqual(status["stale"], ["claude-test-1-0.md"])
            self.assertEqual(status["models_without_guidance"], ["claude-ledger-3-0", "claude-new-2-0"])


class SubagentGuidanceTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name)
        self.config = WorkbenchConfig(workbench_home=self.state)
        home = self.state / "home"
        (home / "agents").mkdir(parents=True)
        patcher = mock.patch.object(model_guidance, "CLAUDE_HOME", home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def spawn(self, tool_input: dict, agent_type: str = "general-purpose") -> str:
        pre = {"session_id": "s1", "hook_event_name": "PreToolUse", "tool_name": "Agent",
               "tool_input": {"prompt": "look at it", "subagent_type": agent_type, **tool_input}}
        self.assertEqual(cli._subagent_brief(json.dumps(pre), self.config), "")
        start = {"session_id": "s1", "hook_event_name": "SubagentStart", "agent_type": agent_type, "cwd": str(self.state)}
        out = cli._subagent_brief(json.dumps(start), self.config)
        return json.loads(out)["hookSpecificOutput"]["additionalContext"] if out else ""

    def test_the_spawn_model_wins_then_the_agent_file_then_the_parent(self) -> None:
        prompt_recall.record_session_model("s1", "claude-opus-5-5", self.config)
        context = self.spawn({"model": "haiku"})
        self.assertTrue(context.startswith(f"{HEADER} claude-haiku-5-5"), context)
        self.assertLessEqual(len(context), cli.SUBAGENT_CONTEXT_CHARS)
        project_agents = self.state / ".claude" / "agents"
        project_agents.mkdir(parents=True)
        (project_agents / "checker.md").write_text("---\nname: checker\nmodel: sonnet\n---\nbody\n")
        self.assertIn("claude-sonnet-5-5", self.spawn({}, "checker"))
        (project_agents / "checker.md").write_text("---\nname: checker\nmodel: inherit\n---\nbody\n")
        self.assertIn("claude-opus-5-5", self.spawn({}, "checker"))
        self.assertIn("claude-opus-5-5", self.spawn({}))

    def test_a_non_utf8_agent_file_is_skipped(self) -> None:
        project_agents = self.state / ".claude" / "agents"
        project_agents.mkdir(parents=True)
        (project_agents / "broken.md").write_bytes(b"---\nname: \xff\n---\n")
        (project_agents / "checker.md").write_text("---\nname: checker\nmodel: sonnet\n---\nbody\n")
        self.assertIn("claude-sonnet-5-5", self.spawn({}, "checker"))

    def test_a_guidance_failure_keeps_recall_and_rules(self) -> None:
        from agent_workbench.rules import remember_rule

        remember_rule("state the assumption before the change", config=self.config)
        import contextlib
        import io

        errors = io.StringIO()
        with mock.patch.object(cli, "subagent_guidance", side_effect=RuntimeError("boom")), contextlib.redirect_stderr(errors):
            context = self.spawn({"model": "haiku"})
        self.assertIn("boom", errors.getvalue())
        self.assertIn("state the assumption", context)
        self.assertNotIn(HEADER, context)

    def test_an_unknown_model_adds_nothing(self) -> None:
        prompt_recall.record_session_model("s1", "claude-unknown-9-9", self.config)
        self.assertEqual(self.spawn({}), "")


class HookTests(unittest.TestCase):
    """Runs the real hooks from a copy of the workbench, so the session-start self-update never touches this clone."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.workbench = root / "workbench"
        shutil.copytree(REPO / "agent_workbench", self.workbench / "agent_workbench")
        shutil.copytree(REPO / "harness" / "hooks", self.workbench / "harness" / "hooks")
        shutil.copytree(GUIDANCE, self.workbench / "harness" / "model-guidance")
        shutil.copy(REPO / "run_cli.py", self.workbench / "run_cli.py")
        self.state = root / "state"
        (root / "empty").mkdir()
        self.env = dict(os.environ, AGENT_WORKBENCH_STATE_DIR=str(self.state), AGENT_WORKBENCH_INDEX_ROOTS=str(root / "empty"))
        self.env.pop(model_guidance.UNATTENDED_ENV, None)
        self.env.pop(model_guidance.ROLE_ENV, None)
        self.cwd = root / "empty"

    def hook(self, name: str, payload: dict, **env: str) -> str:
        result = subprocess.run(
            ["bash", str(self.workbench / "harness" / "hooks" / name)],
            input=json.dumps(payload), capture_output=True, text=True, env={**self.env, **env}, cwd=self.cwd, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def start(self, source: str, model: str | None = None, **env: str) -> str:
        payload = {"session_id": "s1", "hook_event_name": "SessionStart", "source": source}
        return self.hook("session-start.sh", {**payload, **({"model": model} if model else {})}, **env)

    def test_startup_compact_and_clear_inject_the_block_and_resume_does_not(self) -> None:
        self.assertEqual(self.start("startup", "claude-opus-5-5").count(f"{HEADER} claude-opus-5-5"), 1)
        self.assertNotIn(HEADER, self.start("resume", "claude-opus-5-5"))
        # The payload can omit model after a clear, so the recorded one is used.
        self.assertIn(f"{HEADER} claude-opus-5-5", self.start("clear"))
        self.assertIn(f"{HEADER} claude-opus-5-5", self.start("compact", "claude-opus-5-5"))

    def test_an_unknown_model_gets_no_guidance(self) -> None:
        self.assertNotIn(HEADER, self.start("startup", "claude-unknown-9-9"))
        self.assertNotIn(HEADER, self.start("startup"))

    def test_a_headless_run_gets_the_unattended_block_exactly_once(self) -> None:
        appended = model_guidance.unattended_guidance("claude-opus-5-5")
        self.assertIn("Take the step", appended)
        self.assertLessEqual(len(appended), model_guidance.BUDGETS["unattended"])
        for source in ("startup", "compact"):
            self.assertNotIn(HEADER, self.start(source, "claude-opus-5-5", **{model_guidance.UNATTENDED_ENV: "1"}))

    def test_a_model_switch_injects_the_new_block_once(self) -> None:
        self.start("startup", "claude-opus-5-5")
        switch = {"session_id": "s1", "hook_event_name": "PostModelSwitch", "from_model": "claude-opus-5-5",
                  "to_model": "claude-sonnet-5-5", "source": "user"}
        out = self.hook("model-switch.sh", switch)
        self.assertEqual(out.count(HEADER), 1)
        self.assertIn(f"{HEADER} claude-sonnet-5-5", out)
        self.assertEqual(self.hook("model-switch.sh", {**switch, "source": "resume"}), "")
        self.assertEqual(self.hook("model-switch.sh", {**switch, "to_model": "claude-unknown-9-9"}), "")

    def test_a_switch_before_any_other_hook_still_prints_the_block(self) -> None:
        switch = {"session_id": "s8", "hook_event_name": "PostModelSwitch", "to_model": "claude-opus-5-5", "source": "user"}
        self.assertFalse(self.state.exists())
        self.assertIn(f"{HEADER} claude-opus-5-5", self.hook("model-switch.sh", switch))

    def test_a_resume_restoring_a_model_prints_nothing_even_after_the_record_expired(self) -> None:
        restore = {"session_id": "s9", "hook_event_name": "PostModelSwitch", "from_model": "claude-sonnet-5-5",
                   "to_model": "claude-opus-5-5", "source": "resume"}
        self.assertEqual(self.hook("model-switch.sh", restore), "")

    def test_a_crew_role_adds_its_section(self) -> None:
        lead = self.start("startup", "claude-opus-5-5", **{model_guidance.ROLE_ENV: "lead"})
        self.assertIn("Time matters", lead)
        self.assertNotIn("Time matters", self.start("startup", "claude-opus-5-5"))
        switch = {"session_id": "s2", "hook_event_name": "PostModelSwitch", "to_model": "claude-opus-5-5", "source": "user"}
        member = self.hook("model-switch.sh", switch, **{model_guidance.ROLE_ENV: "member"})
        self.assertIn("Put status notes in the same message", member)


class HealthTests(unittest.TestCase):
    def test_injected_block_size_names_a_guidance_block_over_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = WorkbenchConfig(workbench_home=Path(tmp))
            from agent_workbench.brain import remember

            remember("a note so the brain exists", config=config)
            with mock.patch.dict(model_guidance.BUDGETS, {"subagent": 10}):
                report = knowledge.brain_health(tmp, checks=["injected_block_size"])
            samples = report["checks"][0]["sample_ids"]
            self.assertIn("guidance:claude-opus-5-5:subagent", samples)

    def test_the_session_start_measure_includes_rules_and_reminders_and_writes_no_counters(self) -> None:
        from agent_workbench.brain import remember
        from agent_workbench.rules import remember_rule

        with tempfile.TemporaryDirectory() as tmp:
            config = WorkbenchConfig(workbench_home=Path(tmp))
            remember("pay the invoice for the test account", kind="todo", due="2020-01-02", config=config)
            remember_rule("state the assumption before the change", config=config)
            block = knowledge._session_start_block(config)
            self.assertIn("state the assumption before the change", block)
            self.assertIn("Reminders due now", block)
            self.assertIn(HEADER, block)
            surfaced = "select sum(surfaced_count) from rules"
            conn = sqlite3.connect(config.brain_path)
            before = conn.execute(surfaced).fetchone()[0]
            with mock.patch.dict(knowledge.BLOCK_BUDGETS, {"session_start": len(block) - 1}):
                report = knowledge.brain_health(tmp, checks=["injected_block_size"])
            self.assertIn("session_start", report["checks"][0]["sample_ids"])
            self.assertEqual(conn.execute(surfaced).fetchone()[0], before)
            conn.close()


if __name__ == "__main__":
    unittest.main()
