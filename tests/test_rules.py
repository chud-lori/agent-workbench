from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agent_workbench import cli, rules
from agent_workbench.config import WorkbenchConfig


class ContextualRuleTests(unittest.TestCase):
    """A correction is knowledge about how to behave, and it has a scope.

    The two acceptance criteria from issue #22 are the last two tests here: a
    rule comes back when its context returns even if the wording shares nothing
    with the correction, and two contexts can hold opposite rules for the same
    situation.
    """

    def _config(self, tmp: str) -> WorkbenchConfig:
        return WorkbenchConfig(workbench_home=Path(tmp))

    def test_a_rule_needs_a_statement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = rules.remember_rule("   ", config=self._config(tmp))
            self.assertFalse(result["stored"])

    def test_a_malformed_scope_key_is_refused_with_the_known_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = rules.remember_rule("x", scope=["runtime upgrade"], config=self._config(tmp))
            self.assertFalse(result["stored"])
            self.assertIn("repo", result["known_types"])

    def test_a_global_rule_is_stored_but_warned_about(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = rules.remember_rule("never overclaim", config=self._config(tmp))
            self.assertTrue(result["stored"])
            self.assertEqual(result["scope"], "global")
            self.assertIn("applies everywhere", result["warning"])

    def test_restating_a_rule_in_the_same_scope_sharpens_it(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            first = rules.remember_rule(
                "only test what the upgrade changed",
                scope=["workstream:runtime-upgrade"],
                example="skipped the full suite on service A",
                config=config,
            )
            second = rules.remember_rule(
                "only test what the upgrade actually changed",
                scope=["workstream:runtime-upgrade"],
                example="again on service B",
                config=config,
            )
            self.assertEqual(second["id"], first["id"])
            self.assertTrue(second["amended"])
            held = rules.rules_in_force(context=["workstream:runtime-upgrade"], config=config)["rules"]
            self.assertEqual(len(held), 1)
            self.assertIn("service A", held[0]["example"])
            self.assertIn("service B", held[0]["example"])

    def test_the_same_statement_in_another_scope_is_a_separate_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            a = rules.remember_rule("use the full id", scope=["audience:qa"], config=config)
            b = rules.remember_rule("use the full id", scope=["audience:client"], config=config)
            self.assertNotEqual(a["id"], b["id"])

    def test_a_rule_applies_only_when_every_scope_key_is_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule(
                "paste the full command", scope=["repo:svc", "audience:qa"], config=config
            )
            partial = rules.rules_in_force(context=["repo:svc"], config=config)["rules"]
            self.assertEqual(partial, [])
            both = rules.rules_in_force(context=["repo:svc", "audience:qa"], config=config)["rules"]
            self.assertEqual(len(both), 1)

    def test_declaring_two_contexts_inherits_the_rules_of_each(self) -> None:
        # The whole inheritance mechanism: no parent pointers, just the key set.
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("diff-driven scope", scope=["workstream:runtime-upgrade"], config=config)
            rules.remember_rule("never push to main", scope=["repo:svc"], config=config)
            held = rules.rules_in_force(context=["repo:svc", "workstream:runtime-upgrade"], config=config)["rules"]
            self.assertEqual(len(held), 2)

    def test_a_more_specific_rule_sorts_above_a_less_specific_one(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("be careful", config=config)
            narrow = rules.remember_rule("be careful here", scope=["repo:svc", "task:deploy"], config=config)
            held = rules.rules_in_force(context=["repo:svc", "task:deploy"], config=config)["rules"]
            self.assertEqual(held[0]["id"], narrow["id"])

    def test_a_repo_rule_outranks_a_workstream_rule_at_equal_specificity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("workstream says one thing", scope=["workstream:w"], config=config)
            repo_rule = rules.remember_rule("repo says another thing", scope=["repo:svc"], config=config)
            held = rules.rules_in_force(context=["repo:svc", "workstream:w"], config=config)["rules"]
            self.assertEqual(held[0]["id"], repo_rule["id"])

    def test_overlapping_statements_at_equal_standing_are_reported_as_conflicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("write the summary in english", scope=["repo:a"], config=config)
            rules.remember_rule("write the summary in indonesian", scope=["repo:b"], config=config)
            report = rules.rules_in_force(context=["repo:a", "repo:b"], config=config)
            self.assertIn("conflicts", report)

    def test_rules_that_say_different_things_are_not_a_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("never push to main", scope=["repo:a"], config=config)
            rules.remember_rule("stage files by name", scope=["repo:a"], config=config)
            report = rules.rules_in_force(context=["repo:a"], config=config)
            self.assertNotIn("conflicts", report)

    def test_surfacing_is_counted_and_a_correction_is_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            stored = rules.remember_rule("use the full id", scope=["audience:qa"], config=config)
            rules.rules_in_force(context=["audience:qa"], config=config)
            rules.rule_feedback(stored["id"], "corrected", config=config)
            view = rules.context_view("audience:qa", config=config)
            self.assertEqual(view["rules"][0]["surfaced_count"], 1)
            self.assertEqual(view["rules"][0]["corrected_count"], 1)

    def test_an_unknown_feedback_outcome_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            stored = rules.remember_rule("x", scope=["repo:a"], config=config)
            result = rules.rule_feedback(stored["id"], "applied", config=config)
            self.assertFalse(result["recorded"])

    def test_a_retired_rule_stops_being_in_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            stored = rules.remember_rule("obsolete rule", scope=["repo:a"], config=config)
            rules.rule_feedback(stored["id"], "retire", config=config)
            self.assertEqual(rules.rules_in_force(context=["repo:a"], config=config)["rules"], [])

    def test_a_context_view_flags_a_rule_that_has_never_been_surfaced(self) -> None:
        # Scoped to two keys that never co-occur in practice, so it can never
        # fire. That is the mis-scoping the flag exists to expose.
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            unreachable = rules.remember_rule(
                "never shown anywhere", scope=["repo:a", "audience:nobody"], config=config
            )
            rules.rules_in_force(context=["repo:a"], config=config)
            view = rules.context_view("repo:a", config=config)
            self.assertIn(unreachable["id"], view["never_surfaced"])

    def test_a_context_view_flags_a_rule_that_keeps_being_corrected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            failing = rules.remember_rule("keeps being wrong", scope=["repo:a"], config=config)
            rules.rules_in_force(context=["repo:a"], config=config)
            for _ in range(2):
                rules.rule_feedback(failing["id"], "corrected", config=config)
            view = rules.context_view("repo:a", config=config)
            self.assertIn(failing["id"], view["failing"])
            self.assertNotIn(failing["id"], view.get("never_surfaced", []))

    def test_a_context_key_must_be_well_formed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = rules.context_view("repo", config=self._config(tmp))
            self.assertIn("error", result)

    def test_a_rule_returns_on_context_even_when_the_wording_shares_nothing(self) -> None:
        # Acceptance criterion: the next task in the same context gets the rule
        # without the user repeating it, and text similarity would not find it.
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule(
                "state the evidence for every test claim",
                scope=["workstream:runtime-upgrade"],
                why="saying tested without running it burned a release",
                config=config,
            )
            held = rules.rules_in_force(
                prompt="is this ready for handoff?",
                context=["workstream:runtime-upgrade"],
                config=config,
            )["rules"]
            self.assertEqual(len(held), 1)
            self.assertEqual(held[0]["matched_by"], "scope")

    def test_two_contexts_hold_opposite_rules_for_the_same_situation(self) -> None:
        # Acceptance criterion: each context gets its own answer.
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("write it in casual indonesian", scope=["audience:teammate"], config=config)
            rules.remember_rule("write it in formal english", scope=["audience:client"], config=config)
            teammate = rules.rules_in_force(context=["audience:teammate"], config=config)["rules"]
            client = rules.rules_in_force(context=["audience:client"], config=config)["rules"]
            self.assertEqual([r["statement"] for r in teammate], ["write it in casual indonesian"])
            self.assertEqual([r["statement"] for r in client], ["write it in formal english"])

    def test_a_rule_stored_before_the_index_existed_is_backfilled(self) -> None:
        # An existing brain must adopt the indexed lookup without a migration
        # step the user has to run.
        import sqlite3
        import time

        from agent_workbench import brain

        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            conn = brain._connect(config)
            try:
                conn.execute(rules.RULES_SCHEMA)
                conn.execute(
                    "insert into rules(statement,scope,trigger,created_at) values (?,?,?,?)",
                    ("legacy rule", "repo:svc audience:qa", "handoff", int(time.time())),
                )
                conn.commit()
            finally:
                conn.close()
            held = rules.rules_in_force(context=["repo:svc", "audience:qa"], config=config)["rules"]
            self.assertEqual([rule["statement"] for rule in held], ["legacy rule"])
            self.assertEqual(rules.rules_in_force(context=["repo:svc"], config=config)["rules"], [])

    def test_amending_a_rule_reindexes_its_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("use the full id", scope=["audience:qa"], config=config)
            rules.remember_rule("use the full id always", scope=["audience:qa"], trigger=["runbook"], config=config)
            held = rules.rules_in_force(prompt="write the runbook", config=config)["rules"]
            self.assertEqual(len(held), 1)
            self.assertEqual(held[0]["matched_by"], "trigger")

    def test_a_retired_rule_leaves_no_index_rows_behind(self) -> None:
        from agent_workbench import brain

        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            stored = rules.remember_rule("obsolete", scope=["repo:a"], trigger=["x"], config=config)
            rules.rule_feedback(stored["id"], "retire", config=config)
            conn = brain._connect(config)
            try:
                for table in ("rule_scope", "rule_trigger"):
                    rows = conn.execute(f"select 1 from {table} where rule_id=?", (stored["id"],)).fetchall()
                    self.assertEqual(rows, [], f"{table} kept a row for a retired rule")
            finally:
                conn.close()

    def test_the_lookup_is_driven_off_an_index_not_a_table_scan(self) -> None:
        """The hot path: the UserPromptSubmit hook runs this on every turn.

        Asserting the plan rather than a timing, because a timing test on 200
        rows proves nothing and fails on a loaded machine.
        """
        from agent_workbench import brain

        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("global one", config=config)
            rules.remember_rule("scoped one", scope=["repo:svc", "audience:qa"], config=config)
            for index in range(50):
                rules.remember_rule(f"noise {index}", scope=[f"repo:other{index}"], config=config)
            conn = brain._connect(config)
            try:
                rules._ensure_tables(conn)
                sql, params = rules._candidate_sql(["audience:qa", "repo:svc"], [])
                plan = [row[3] for row in conn.execute(f"explain query plan {sql}", params)]
            finally:
                conn.close()
            self.assertFalse(
                [step for step in plan if step.startswith("SCAN rules")],
                f"the candidate lookup scans every rule: {plan}",
            )

    def test_a_partial_context_returns_only_the_global_rule(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("holds everywhere", config=config)
            rules.remember_rule("needs both keys", scope=["repo:svc", "audience:qa"], config=config)
            held = rules.rules_in_force(context=["repo:svc"], config=config)["rules"]
            self.assertEqual([rule["statement"] for rule in held], ["holds everywhere"])

    def test_a_trigger_word_surfaces_a_rule_whose_context_is_not_declared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule(
                "paste the full command, never a placeholder",
                scope=["audience:qa"],
                trigger=["runbook", "handoff"],
                config=config,
            )
            held = rules.rules_in_force(prompt="write the handoff doc", config=config)["rules"]
            self.assertEqual(len(held), 1)
            self.assertEqual(held[0]["matched_by"], "trigger")


    def test_forgetting_a_rule_deletes_it_and_its_index_rows(self) -> None:
        from agent_workbench import brain

        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            stored = rules.remember_rule("wrong scope", scope=["repo:a"], trigger=["x"], config=config)
            result = rules.forget_rule(stored["id"], config=config)
            self.assertTrue(result["matched"])
            self.assertEqual(result["statement"], "wrong scope")
            self.assertEqual(result["scope"], "repo:a")
            conn = brain._connect(config)
            try:
                for table, column in (("rules", "id"), ("rule_scope", "rule_id"), ("rule_trigger", "rule_id")):
                    rows = conn.execute(f"select 1 from {table} where {column}=?", (stored["id"],)).fetchall()
                    self.assertEqual(rows, [], f"{table} kept a row for a forgotten rule")
            finally:
                conn.close()

    def test_forgetting_an_unknown_rule_reports_no_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("keep me", scope=["repo:a"], config=config)
            result = rules.forget_rule(999, config=config)
            self.assertFalse(result["matched"])
            self.assertIn("brain_forget", result["warning"])

    def test_note_and_rule_ids_are_independent_when_deleting(self) -> None:
        """Issue #49: brain_forget(48) meant for rule 48 silently deleted note 48."""
        from agent_workbench import brain

        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            note = brain.remember("a July decision", kind="decision", project="demo", config=config)
            rule = rules.remember_rule("a rule", scope=["repo:demo"], config=config)
            self.assertEqual(note["id"], rule["id"])

            forgot_rule = rules.forget_rule(rule["id"], config=config)
            self.assertEqual(forgot_rule["statement"], "a rule")
            self.assertEqual(brain.get_notes([note["id"]], config=config)["notes"][0]["content"], "a July decision")

            other_rule = rules.remember_rule("another rule", scope=["repo:demo"], config=config)
            forgot_note = brain.forget(note["id"], config=config)
            self.assertTrue(forgot_note["deleted"])
            self.assertEqual(
                (forgot_note["kind"], forgot_note["project"], forgot_note["title"]),
                ("decision", "demo", "a July decision"),
            )
            held = rules.rules_in_force(context=["repo:demo"], config=config)["rules"]
            self.assertEqual([held_rule["id"] for held_rule in held], [other_rule["id"]])

    def test_a_forgotten_rule_id_is_never_reissued(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            first = rules.remember_rule("first", scope=["repo:a"], config=config)
            second = rules.remember_rule("second", scope=["repo:b"], config=config)
            self.assertEqual((first["id"], second["id"]), (1, 2))
            rules.forget_rule(second["id"], config=config)
            third = rules.remember_rule("third", scope=["repo:c"], config=config)
            self.assertEqual(third["id"], 3)

    def test_an_existing_brain_seeds_the_rule_sequence_before_any_delete(self) -> None:
        from agent_workbench import brain

        with tempfile.TemporaryDirectory() as tmp:
            config = self._config(tmp)
            rules.remember_rule("first", scope=["repo:a"], config=config)
            rules.remember_rule("second", scope=["repo:b"], config=config)
            conn = brain._connect(config)
            try:
                conn.execute("drop table rule_seq")
                conn.commit()
            finally:
                conn.close()
            rules.forget_rule(2, config=config)
            self.assertEqual(rules.remember_rule("third", scope=["repo:c"], config=config)["id"], 3)


SWALLOWED = (
    'Ask before pushing</statement>\n<parameter name="why">The branch is shared</why>\n'
    '<parameter name="example">A push rewrote a teammate\'s commit</example>\n'
    '<parameter name="scope">["repo:demo"]</parameter>\n<parameter name="trigger">["push"]</parameter>\n</invoke>'
)
REPO = Path(__file__).resolve().parents[1]


class RuleInputTests(unittest.TestCase):
    def _config(self, tmp: str) -> WorkbenchConfig:
        return WorkbenchConfig(workbench_home=Path(tmp))

    def test_an_overlong_statement_is_refused_naming_the_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = rules.remember_rule("x" * (rules.STATEMENT_MAX_CHARS + 1), config=self._config(tmp))
            self.assertFalse(result["stored"])
            self.assertTrue(result["error"].startswith("statement "))
            self.assertTrue(rules.remember_rule("x" * rules.STATEMENT_MAX_CHARS, config=self._config(tmp))["stored"])

    def test_a_statement_holding_tool_call_markup_is_refused_naming_the_field(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for tag in ("<parameter", "</statement>", "</why>", "</parameter>"):
                result = rules.remember_rule(f"ask first {tag} more", config=self._config(tmp))
                self.assertFalse(result["stored"], tag)
                self.assertTrue(result["error"].startswith("statement "), tag)
                self.assertIn(tag, result["error"])
            self.assertFalse(self._config(tmp).brain_path.exists())

    def test_the_cli_and_mcp_entry_points_return_the_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "AGENT_WORKBENCH_STATE_DIR": tmp}
            out = subprocess.run(
                ["python3", str(REPO / "run_cli.py"), "rule", "ask first</statement>"],
                capture_output=True, text=True, env=env, timeout=30,
            )
            self.assertIn("statement contains tool-call markup", json.loads(out.stdout)["error"])
            call = {
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "brain_rule_remember", "arguments": {"statement": "ask first</why>"}},
            }
            out = subprocess.run(
                ["python3", str(REPO / "run_mcp.py")],
                input=json.dumps(call) + "\n", capture_output=True, text=True, env=env, timeout=30,
            )
            result = json.loads(out.stdout)["result"]["structuredContent"]
            self.assertFalse(result["stored"])
            self.assertIn("statement contains tool-call markup", result["error"])


class RulesRepairTests(unittest.TestCase):
    """Rows written before input validation existed, inserted directly as they were found."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = WorkbenchConfig(workbench_home=Path(self.tmp.name))
        self.clean = rules.remember_rule("keep commits small", config=self.config)["id"]
        self.broken = rules.remember_rule("placeholder for a swallowed rule", config=self.config)["id"]
        self.partial = rules.remember_rule(
            "placeholder that already has an example", scope=["repo:other"], example="kept example", config=self.config
        )["id"]
        conn = rules._connect(self.config)
        conn.execute("update rules set statement=? where id=?", (SWALLOWED, self.broken))
        conn.execute(
            "update rules set statement=? where id=?",
            ('Run the suite</statement>\n<parameter name="why">CI is slow</parameter>\n<parameter name="example">a newer case</example>\n'
            '<parameter name="scope">["repo:other"]</parameter>', self.partial),
        )
        conn.commit()
        conn.close()

    def _row(self, rule_id: int) -> dict:
        conn = rules._connect(self.config)
        conn.row_factory = rules.sqlite3.Row
        try:
            return dict(conn.execute("select * from rules where id=?", (rule_id,)).fetchone())
        finally:
            conn.close()

    def test_a_dry_run_reports_the_split_and_changes_nothing(self) -> None:
        before = self._row(self.broken)
        report = rules.repair_rules(config=self.config)
        self.assertFalse(report["applied"])
        self.assertEqual([repair["id"] for repair in report["repairs"]], [self.broken, self.partial])
        self.assertEqual(
            report["repairs"][0]["after"],
            {
                "statement": "Ask before pushing",
                "why": "The branch is shared",
                "example": "A push rewrote a teammate's commit",
                "scope": "repo:demo",
                "trigger": "push",
            },
        )
        self.assertEqual(
            report["repairs"][1]["after"],
            {"statement": "Run the suite", "why": "CI is slow", "example": "kept example\na newer case"},
        )
        self.assertEqual(self._row(self.broken), before)

    def test_the_cli_dry_run_prints_a_diff(self) -> None:
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch.object(
            cli, "WorkbenchConfig", return_value=self.config
        ):
            cli.main(["rules-repair"])
        text = out.getvalue()
        self.assertIn(f"rule#{self.broken}", text)
        self.assertIn("+ statement: Ask before pushing", text)
        self.assertIn("- scope: global", text)
        self.assertIn('-   <parameter name="why">The branch is shared</why>', text)
        self.assertIn("Dry run: 2 rule(s) would change", text)
        self.assertEqual(self._row(self.broken)["statement"], SWALLOWED)

    def test_apply_writes_the_split_and_reindexes_the_scope(self) -> None:
        rules.repair_rules(apply=True, config=self.config)
        row = self._row(self.broken)
        self.assertEqual(row["statement"], "Ask before pushing")
        self.assertEqual(row["scope"], "repo:demo")
        self.assertEqual(self._row(self.partial)["example"], "kept example\na newer case")
        self.assertEqual(self._row(self.partial)["scope"], "repo:other")
        conn = rules._connect(self.config)
        try:
            keys = [r[0] for r in conn.execute("select key from rule_scope where rule_id=?", (self.broken,))]
            tokens = [r[0] for r in conn.execute("select token from rule_trigger where rule_id=?", (self.broken,))]
        finally:
            conn.close()
        self.assertEqual((keys, tokens), (["repo:demo"], ["push"]))
        in_force = rules.rules_in_force(context=["repo:demo"], config=self.config)["rules"]
        self.assertIn(self.broken, [rule["id"] for rule in in_force])
        elsewhere = rules.rules_in_force(context=["repo:x"], config=self.config)["rules"]
        self.assertNotIn(self.broken, [rule["id"] for rule in elsewhere])
        self.assertEqual(rules.repair_rules(config=self.config)["repairs"], [])
        self.assertEqual(self._row(self.clean)["statement"], "keep commits small")


class RulesRepairEdgeTests(unittest.TestCase):
    """Rows the repair must not truncate, and swallowed arguments it cannot place."""

    ROWS = {
        100: ("Reject a rule whose statement contains </statement> or similar markup, and tell the user which field", "repo:x", None),
        101: ('Always run tests first</statement>\n<parameter name="why">said so</parameter>\n'
              '<parameter name="scope">["agent-workbench"]</parameter>', "global", None),
        102: ('Prefer X</statement>\n<parameter name="why">w</parameter>\n'
              '<parameter name="trigger">["deploy","release"]</parameter>', "repo:x", "old"),
        103: ('Prefer Y</statement>\n<parameter name="why">w2</parameter>\n'
              '<parameter name="scope">["repo:x","task:t"]</parameter>', "repo:x", None),
        104: ('Prefer Z</statement>\n<parameter name="project">proj</parameter>\n<parameter name="why">w3</parameter>', "repo:x", None),
        105: ('Prefer Q</parameter>\n<parameter name="why">w4</parameter>', "repo:x", None),
        106: ('Quote <parameter name="why"> tags literally when documenting them', "repo:x", None),
        107: ('Ask before deleting</statement>\n<parameter name="why">It is hard to undo</why>\n'
              '<parameter name="example">A cache wipe lost a build</example>\n<parameter name="scope">["repo:demo"]\n', "global", None),
        108: ('Prefer W</statement>\n<parameter name="why">unclosed in the middle\n<parameter name="example">e</example>', "repo:x", None),
    }

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = WorkbenchConfig(workbench_home=Path(self.tmp.name))
        rules.remember_rule("seed", scope=["repo:x"], config=self.config)
        conn = rules._connect(self.config)
        for rule_id, (statement, scope, trigger) in self.ROWS.items():
            conn.execute(
                "insert into rules(id, statement, scope, trigger, created_at, updated_at) values (?, ?, ?, ?, 0, 0)",
                (rule_id, statement, scope, trigger),
            )
        conn.commit()
        conn.close()

    def _statement(self, rule_id: int) -> str:
        conn = rules._connect(self.config)
        try:
            return conn.execute("select statement from rules where id=?", (rule_id,)).fetchone()[0]
        finally:
            conn.close()

    def test_a_rule_that_only_mentions_markup_is_left_alone(self) -> None:
        report = rules.repair_rules(config=self.config)
        touched = [r["id"] for r in report["repairs"]] + [m["id"] for m in report["manual"]]
        self.assertNotIn(100, touched)

    def test_prose_that_does_not_parse_as_arguments_is_not_repaired(self) -> None:
        report = rules.repair_rules(config=self.config)
        self.assertNotIn(106, [r["id"] for r in report["repairs"]])
        self.assertIn(106, [m["id"] for m in report["manual"]])

    def test_arguments_that_cannot_be_placed_send_the_row_to_manual_repair(self) -> None:
        manual = {m["id"]: " ".join(m["reasons"]) for m in rules.repair_rules(config=self.config)["manual"]}
        self.assertIn('["agent-workbench"]', manual[101])
        self.assertIn('["deploy","release"]', manual[102])
        self.assertIn('["repo:x","task:t"]', manual[103])
        self.assertIn("project", manual[104])

    def test_a_swallow_opened_by_a_parameter_close_is_split_clean(self) -> None:
        repairs = {r["id"]: r["after"] for r in rules.repair_rules(config=self.config)["repairs"]}
        self.assertEqual(repairs[105], {"statement": "Prefer Q", "why": "w4"})

    def test_an_unclosed_last_argument_running_to_the_end_is_split(self) -> None:
        repairs = {r["id"]: r["after"] for r in rules.repair_rules(config=self.config)["repairs"]}
        self.assertEqual(
            repairs[107],
            {"statement": "Ask before deleting", "why": "It is hard to undo", "example": "A cache wipe lost a build", "scope": "repo:demo"},
        )
        self.assertEqual(sorted(repairs), [105, 107])

    def test_an_unclosed_argument_in_the_middle_still_needs_manual_repair(self) -> None:
        self.assertIn(108, [m["id"] for m in rules.repair_rules(config=self.config)["manual"]])

    def test_apply_leaves_every_manual_row_unchanged(self) -> None:
        rules.repair_rules(apply=True, config=self.config)
        for rule_id in (100, 101, 102, 103, 104, 106, 108):
            self.assertEqual(self._statement(rule_id), self.ROWS[rule_id][0], rule_id)
        self.assertEqual(self._statement(105), "Prefer Q")

    def test_the_cli_dry_run_names_rows_left_for_manual_repair(self) -> None:
        with mock.patch("sys.stdout", new_callable=io.StringIO) as out, mock.patch.object(
            cli, "WorkbenchConfig", return_value=self.config
        ):
            cli.main(["rules-repair"])
        text = out.getvalue()
        self.assertIn("rule#103 needs manual repair, left unchanged:", text)
        self.assertIn("Dry run: 2 rule(s) would change; 6 need manual repair.", text)


if __name__ == "__main__":
    unittest.main()
