from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from agent_workbench import brain, code_index, knowledge, ledger, mcp_server, rules
from agent_workbench.config import WorkbenchConfig

REPO = Path(__file__).resolve().parents[1]
DAY = 24 * 3600
WORDS = (
    "queue worker retry cache deploy cluster invoice ledger schema migration index token session "
    "billing export report service handler timeout replica backup restore alert dashboard config"
).split()


def _sentence(rng: random.Random, words: int) -> str:
    return " ".join(rng.choice(WORDS) for _ in range(words))


class Fixture:
    """A generated brain, code index and ledger under one temp state dir."""

    def __init__(self, root: Path, notes: int = 40, *, stats_age_days: int = 60) -> None:
        self.state = root / "state"
        self.state.mkdir()
        self.repo = (root / "shop").resolve()
        (self.repo / "src").mkdir(parents=True)
        (self.repo / "src" / "app.py").write_text("".join(f"line {n}\n" for n in range(10)))
        self.config = WorkbenchConfig(workbench_home=self.state)
        self.now = int(time.time())
        self.rng = random.Random(7)
        conn = brain._connect(self.config)
        rules._ensure_tables(conn)
        rows = []
        for note_id in range(1, notes + 1):
            created = self.now - (note_id % 60) * DAY - 3600
            rows.append((note_id, _sentence(self.rng, 40 + note_id % 200), "fact", "shop", "", created, None, None))
        conn.executemany(
            "insert into notes(rowid, content, kind, project, tags, created_at, resolved_at, superseded_by) "
            "values (?,?,?,?,?,?,?,?)",
            rows,
        )
        conn.executemany(
            "insert into note_stats(note_id, recall_count, last_recalled_at) values (?, 1, ?)",
            [(note_id, self.now - stats_age_days * DAY) for note_id in range(1, notes + 1, 3)],
        )
        conn.commit()
        conn.close()
        self.next_id = notes + 1
        self._write_index()
        self._write_ledger()

    def note(self, content: str, *, project: str = "shop", created_ago_days: int = 40, **columns) -> int:
        note_id = self.next_id
        self.next_id += 1
        conn = brain._connect(self.config)
        conn.execute(
            "insert into notes(rowid, content, kind, project, tags, created_at, resolved_at, superseded_by) "
            "values (?,?,?,?,?,?,?,?)",
            (
                note_id,
                content,
                columns.get("kind", "fact"),
                project,
                "",
                self.now - created_ago_days * DAY,
                columns.get("resolved_at"),
                columns.get("superseded_by"),
            ),
        )
        conn.commit()
        conn.close()
        return note_id

    def rule(self, statement: str, *, why: str | None = "a reason", scope: str = "global", **counters) -> int:
        conn = brain._connect(self.config)
        rules._ensure_tables(conn)
        rule_id = rules._next_rule_id(conn)
        conn.execute(
            "insert into rules(id, statement, why, scope, created_at, surfaced_count, corrected_count) values (?,?,?,?,?,?,?)",
            (
                rule_id,
                statement,
                why,
                scope,
                self.now - counters.get("age_days", 30) * DAY,
                counters.get("surfaced", 3),
                counters.get("corrected", 0),
            ),
        )
        rules._reindex(conn, rule_id, scope, None)
        conn.commit()
        conn.close()
        return rule_id

    def _write_index(self) -> None:
        conn = sqlite3.connect(self.config.index_path)
        code_index._init_db(conn)
        conn.execute(
            "insert into repos(path, name, language, package_files, updated_at) values (?,?,?,?,?)",
            (str(self.repo), "shop", "python", "[]", self.now),
        )
        conn.commit()
        conn.close()

    def _write_ledger(self) -> None:
        conn = sqlite3.connect(ledger.ledger_path(self.config))
        conn.execute(ledger.SESSIONS_SCHEMA)
        conn.execute(
            "insert into sessions(session_id, repo, branch, started_at) values (?,?,?,?)",
            ("s1", str(self.repo.parent / "billing-api"), "main", "2026-01-01T00:00:00Z"),
        )
        conn.commit()
        conn.close()

    def run(self, checks=None) -> dict:
        return knowledge.brain_health(self.state, checks=checks)

    def check(self, name: str) -> dict:
        return self.run([name])["checks"][0]


class FixtureTestCase(unittest.TestCase):
    notes = 40
    stats_age_days = 60

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fx = Fixture(Path(tmp.name), self.notes, stats_age_days=self.stats_age_days)
        self.fx.notes = self.notes


class EveryCheckTests(FixtureTestCase):
    """A fixture that trips every daily check, at the size of a real brain."""

    notes = 2600

    def setUp(self) -> None:
        super().setUp()
        fx = self.fx
        gone = fx.note("an old claim", resolved_at=fx.now)
        fx.note(f"cites fact#{gone} and brain#999999, see src/app.py:3 and src/app.py:99 and src/gone.py:1")
        fx.note("x" * 9000)
        fx.note("a recent idea", created_ago_days=1)
        fx.note("an unindexed project note", project="ghost")
        fx.rule("always run the full suite before pushing a branch")
        fx.rule("always run the full suite before pushing any branch")
        fx.rule("store the answer </statement> <parameter name=why>")
        fx.rule("never force push", why=None)
        fx.rule("prefer small pull requests", corrected=2)
        fx.rule("name the queue after its consumer", surfaced=0)

    def test_a_daily_run_on_a_real_sized_brain_is_fast_and_every_check_has_samples(self) -> None:
        with mock.patch.object(knowledge, "STANDING_LINES_BUDGET", 1):
            started = time.perf_counter()
            report = self.fx.run()
            elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 3.0)
        self.assertEqual([check["check"] for check in report["checks"]], list(knowledge.DAILY_CHECKS))
        for check in report["checks"]:
            with self.subTest(check=check["check"]):
                self.assertGreater(check["count"], 0)
                self.assertTrue(check["sample_ids"])
                self.assertLessEqual(len(check["sample_ids"]), knowledge.HEALTH_SAMPLE_SIZE)
                self.assertIn(check["severity"], {"info", "warn", "high"})
                self.assertIsInstance(check["cost_ms"], int)
                self.assertFalse(check["suppressed"])
                self.assertIsNone(check["reason"])


class ReadOnlyTests(FixtureTestCase):
    def test_the_brain_is_opened_read_only_and_left_unchanged(self) -> None:
        self.fx.note("cites fact#1 at src/app.py:3")
        self.fx.rule("never skip review", why=None, scope="repo:shop")
        before = hashlib.sha256(self.fx.config.brain_path.read_bytes()).hexdigest()
        opened: list[str] = []
        real_connect = sqlite3.connect

        def spy(database, *args, **kwargs):
            opened.append(str(database))
            return real_connect(database, *args, **kwargs)

        roots = WorkbenchConfig(repo_root=self.fx.repo, projects_root=self.fx.repo)
        with mock.patch("sqlite3.connect", spy), mock.patch.object(knowledge, "default_config", return_value=roots):
            self.fx.run(knowledge.WEEKLY_CHECKS)
            knowledge.stores(self.fx.state)
        # The weekly copy is also named brain.sqlite, but not under state/.
        touching = [target for target in opened if target.split("?")[0].endswith("state/brain.sqlite")]
        self.assertTrue(touching)
        for target in touching:
            self.assertIn("mode=ro", target)
        self.assertEqual(hashlib.sha256(self.fx.config.brain_path.read_bytes()).hexdigest(), before)


class StaleTests(FixtureTestCase):
    stats_age_days = 15

    def test_stale_is_suppressed_while_recall_stats_are_young(self) -> None:
        check = self.fx.check("stale_30d")
        self.assertTrue(check["suppressed"])
        self.assertIn("15 days", check["reason"])

    def test_stale_reports_notes_once_stats_are_thirty_days_old(self) -> None:
        old_note = 37
        self._recalled(old_note, days_ago=31)
        fresh = self.fx.note("written today", created_ago_days=0)
        check = self.fx.check("stale_30d")
        self.assertFalse(check["suppressed"])
        self.assertNotIn(fresh, check["sample_ids"])
        self._recalled(old_note, days_ago=2)
        self.assertEqual(self.fx.check("stale_30d")["count"], check["count"] - 1)

    def _recalled(self, note_id: int, days_ago: int) -> None:
        conn = sqlite3.connect(self.fx.config.brain_path)
        conn.execute("update note_stats set last_recalled_at=? where note_id=?", (self.fx.now - days_ago * DAY, note_id))
        conn.commit()
        conn.close()

    def test_suppressed_counts_stay_out_of_the_trend(self) -> None:
        report = self.fx.run(["stale_30d", "changed_7d"])
        conn = sqlite3.connect(ledger.ledger_path(self.fx.config))
        rows = conn.execute('select run_at, "check", count, sample_ids_json from brain_health_runs').fetchall()
        conn.close()
        changed = report["checks"][1]
        self.assertEqual(rows, [(report["generated_at"], "changed_7d", changed["count"], json.dumps(changed["sample_ids"]))])


class CheckTests(FixtureTestCase):
    def test_changed_counts_created_and_amended_notes(self) -> None:
        created = self.fx.note("new", created_ago_days=2)
        stamp = time.strftime("%Y-%m-%d", time.localtime(self.fx.now))
        amended = self.fx.note(f"old\n\n[AMENDED {stamp}] corrected", created_ago_days=90)
        untouched = self.fx.note("old and quiet", created_ago_days=90)
        samples = self.fx.check("changed_7d")["sample_ids"]
        self.assertIn(created, samples)
        self.assertIn(amended, samples)
        self.assertNotIn(untouched, samples)

    def test_dangling_counts_missing_resolved_and_superseded_targets(self) -> None:
        resolved = self.fx.note("done", resolved_at=self.fx.now)
        newer = self.fx.note("current")
        older = self.fx.note("outdated", superseded_by=newer)
        citer = self.fx.note(f"see fact#{resolved}, fact#{older}, brain#888888 and fact#{newer}")
        check = self.fx.check("dangling_brain_ref")
        self.assertEqual(check["count"], 3)
        self.assertEqual(check["sample_ids"], [citer])

    def test_dead_paths_flag_missing_files_and_lines_past_the_end(self) -> None:
        good = self.fx.note("see src/app.py:10 and ./src/app.py:1")
        long_line = self.fx.note("see src/app.py:11")
        missing = self.fx.note("see src/gone.py:4")
        absolute = self.fx.note(f"see {self.fx.repo / 'nope' / 'x.py'}:1")
        prefixed = self.fx.note("see shop/src/app.py:2")
        elsewhere = self.fx.note("see src/gone.py:4", project="ghost")
        check = self.fx.check("dead_path_ref")
        self.assertEqual(sorted(check["sample_ids"]), [long_line, missing, absolute])
        self.assertNotIn(good, check["sample_ids"])
        self.assertNotIn(prefixed, check["sample_ids"])
        self.assertNotIn(elsewhere, check["sample_ids"])

    def test_not_indexed_names_note_and_ledger_projects_missing_from_the_index(self) -> None:
        self.fx.note("x", project="ghost")
        self.assertEqual(self.fx.check("not_indexed")["sample_ids"], ["billing-api", "ghost"])

    def test_not_indexed_is_suppressed_without_an_index(self) -> None:
        self.fx.config.index_path.unlink()
        check = self.fx.check("not_indexed")
        self.assertTrue(check["suppressed"])
        self.assertIn("index", check["reason"])

    def test_near_duplicate_rules_and_notes_that_restate_a_rule(self) -> None:
        first = self.fx.rule("always rebase onto main before opening a pull request")
        second = self.fx.rule("always rebase onto main before opening any pull request")
        self.fx.rule("write the changelog entry last")
        echo = self.fx.note("always rebase onto main before opening a pull request please", kind="preference")
        self.assertEqual(
            sorted(self.fx.check("rule_near_dup")["sample_ids"]),
            sorted([f"rule#{first} rule#{second}", f"rule#{first} preference#{echo}", f"rule#{second} preference#{echo}"]),
        )

    def test_rule_counter_and_shape_checks(self) -> None:
        markup = self.fx.rule("do the thing </why> extra")
        bloated = self.fx.rule("word " * 130, why="")
        explained = self.fx.rule("word " * 130, why="kept long on purpose")
        quiet = self.fx.rule("rename branches after merge", surfaced=0, age_days=20)
        young = self.fx.rule("tag releases", surfaced=0, age_days=3)
        wrong = self.fx.rule("squash every commit", corrected=2)
        once = self.fx.rule("pin dependencies", corrected=1)
        absolute = self.fx.rule("Never deploy on a Friday", why="  ")
        reasoned = self.fx.rule("always write tests", why="regressions")
        retired = self.fx.rule("never use tabs", why=None)
        rules.rule_feedback(retired, "retire", config=self.fx.config)
        self.assertEqual(self.fx.check("rule_corrupt")["sample_ids"], [markup, bloated])
        self.assertNotIn(explained, self.fx.check("rule_corrupt")["sample_ids"])
        self.assertEqual(self.fx.check("rule_never_surfaced")["sample_ids"], [quiet])
        self.assertNotIn(young, self.fx.check("rule_never_surfaced")["sample_ids"])
        self.assertEqual(self.fx.check("rule_corrected")["sample_ids"], [wrong])
        self.assertNotIn(once, self.fx.check("rule_corrected")["sample_ids"])
        self.assertEqual(self.fx.check("absolute_rule_without_why")["sample_ids"], [absolute])
        self.assertNotIn(reasoned, self.fx.check("absolute_rule_without_why")["sample_ids"])

    def test_notes_over_eight_kilobytes_largest_first(self) -> None:
        big = self.fx.note("y" * 9000)
        bigger = self.fx.note("z" * 12000)
        self.fx.note("y" * 8000)
        self.assertEqual(self.fx.check("note_size")["sample_ids"], [bigger, big])

    def test_standing_instructions_are_measured_from_the_clone(self) -> None:
        self.assertEqual(self.fx.check("standing_instructions_size")["count"], 0)
        with mock.patch.object(knowledge, "STANDING_LINES_BUDGET", 1):
            self.assertEqual(self.fx.check("standing_instructions_size")["sample_ids"], ["harness/standing-instructions.md"])

    def test_a_brain_without_rules_or_stats_tables_still_runs(self) -> None:
        conn = sqlite3.connect(self.fx.config.brain_path)
        conn.execute("drop table rules")
        conn.execute("drop table note_stats")
        conn.commit()
        conn.close()
        report = self.fx.run()
        by_name = {check["check"]: check for check in report["checks"]}
        self.assertEqual(by_name["rule_corrupt"]["count"], 0)
        self.assertTrue(by_name["stale_30d"]["suppressed"])

    def test_unknown_checks_and_a_missing_brain_report_instead_of_raising(self) -> None:
        self.assertIn("unknown check(s): nope", self.fx.run(["nope"])["error"])
        with tempfile.TemporaryDirectory() as empty:
            self.assertEqual(knowledge.brain_health(empty)["checks"], [])


class WeeklyTests(FixtureTestCase):
    def test_injected_blocks_over_budget_are_named_and_counters_are_untouched(self) -> None:
        for n in range(5):
            self.fx.rule(f"short rule {n}", scope="repo:shop")
        self.assertEqual(self.fx.check("injected_block_size")["sample_ids"], [])
        # A sixth fits the char cap but not the brief's five-rule limit.
        self.fx.rule("short rule 5", scope="repo:shop")
        conn = sqlite3.connect(self.fx.config.brain_path)
        before = conn.execute("select sum(surfaced_count) from rules").fetchone()[0]
        conn.close()
        self.assertEqual(self.fx.check("injected_block_size")["sample_ids"], ["rules:repo:shop"])
        conn = sqlite3.connect(self.fx.config.brain_path)
        self.assertEqual(conn.execute("select sum(surfaced_count) from rules").fetchone()[0], before)
        conn.close()
        with mock.patch.dict(knowledge.BLOCK_BUDGETS, {"session_start": 10}):
            self.assertIn("session_start", self.fx.check("injected_block_size")["sample_ids"])

    def test_a_rules_brief_that_drops_a_rule_at_its_char_cap_is_named(self) -> None:
        scope = "repo:a-storefront-service-with-a-long-name"
        for n in range(4):
            self.fx.rule(f"rule {n} " + "keep the wording of this rule deliberately long " * 6, scope=scope)

        def rules_over() -> list:
            # A near-full rules block also pushes the session_start total over; only the rules cap is under test here.
            return [sample for sample in self.fx.check("injected_block_size")["sample_ids"] if sample.startswith("rules:")]

        self.assertEqual(rules_over(), [])
        self.fx.rule("rule 4 " + "keep the wording of this rule deliberately long " * 6, scope=scope)
        self.assertEqual(rules_over(), [f"rules:{scope}"])

    def test_doc_dead_paths_reuse_the_doctor_scanner(self) -> None:
        (self.fx.repo / "AGENTS.md").write_text("# shop\nsee docs/missing/guide.md\n")
        roots = WorkbenchConfig(repo_root=self.fx.repo, projects_root=self.fx.state)
        with mock.patch.object(knowledge, "default_config", return_value=roots):
            self.assertEqual(self.fx.check("doc_dead_paths")["sample_ids"], [f"{self.fx.repo / 'AGENTS.md'}:2"])


class StoreMapTests(FixtureTestCase):
    def test_every_store_carries_the_registry_fields_and_live_sizes(self) -> None:
        found = {store["store"]: store for store in knowledge.stores(self.fx.state)}
        self.assertEqual(list(found), [store["store"] for store in knowledge.STORES])
        for store in found.values():
            self.assertIn(store["group"], {"brain", "rules", "harness", "playbooks"})
            for key in ("answers", "writers", "readers", "when", "path"):
                self.assertTrue(store[key])
        self.assertEqual(found["notes"]["items"], self.fx.notes)
        self.assertEqual(found["notes"]["size_bytes"], self.fx.config.brain_path.stat().st_size)
        self.assertEqual(found["session_ledger"]["items"], 1)
        self.assertIsNone(found["brain_health_runs"]["items"])
        self.assertIsNone(found["guard_patterns"]["size_bytes"])
        self.assertIsNone(found["standing_instructions"]["items"])
        self.assertGreater(found["skills"]["items"], 0)


class SurfaceTests(FixtureTestCase):
    def test_mcp_tool_is_listed_and_cli_prints_json(self) -> None:
        self.assertIn("brain_health", mcp_server.TOOLS)
        env = {"AGENT_WORKBENCH_STATE_DIR": str(self.fx.state), "PATH": "/usr/bin:/bin"}
        result = subprocess.run(
            [sys.executable, str(REPO / "run_cli.py"), "brain-health", "--json", "--check", "note_size"],
            capture_output=True,
            text=True,
            env=env,
            check=True,
        )
        self.assertEqual([check["check"] for check in json.loads(result.stdout)["checks"]], ["note_size"])
        stores = subprocess.run(
            [sys.executable, str(REPO / "run_cli.py"), "stores"], capture_output=True, text=True, env=env, check=True
        )
        self.assertIn("[brain] notes:", stores.stdout)


if __name__ == "__main__":
    unittest.main()
