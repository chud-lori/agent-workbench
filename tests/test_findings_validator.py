from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
VALIDATOR = REPO / "harness" / "skills" / "pr-review" / "validate_findings.py"


def run(records, *args: str) -> subprocess.CompletedProcess:
    payload = records if isinstance(records, str) else json.dumps(records)
    return subprocess.run(
        [sys.executable, str(VALIDATOR), "-", *args], input=payload, capture_output=True, text=True
    )


CONFIRMED = {
    "verdict": "confirmed",
    "rule": "CR-01",
    "path": "app/handler.py",
    "line": 42,
    "failure": "a crafted name reaches the query unescaped",
    "fix": "bind the parameter",
}


class FindingsValidatorTests(unittest.TestCase):
    """The point of the validator: a finding that cannot support itself fails
    here rather than reaching the author as a confident claim."""

    def test_a_complete_confirmed_finding_passes(self) -> None:
        self.assertEqual(run([CONFIRMED]).returncode, 0)

    def test_empty_findings_is_a_valid_clean_review(self) -> None:
        result = run([])
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_confirmed_without_its_trace_fails(self) -> None:
        for missing in ("line", "failure", "fix"):
            record = {k: v for k, v in CONFIRMED.items() if k != missing}
            result = run([record])
            self.assertEqual(result.returncode, 1, f"{missing} was not required")
            self.assertIn(missing, result.stderr)

    def test_unknown_rule_id_fails(self) -> None:
        # Citing a rule nobody can look up defeats the numbering.
        result = run([{**CONFIRMED, "rule": "CR-99"}])
        self.assertEqual(result.returncode, 1)
        self.assertIn("not defined in rules.md", result.stderr)

    def test_needs_validation_must_not_carry_severity(self) -> None:
        record = {"verdict": "needs_validation", "rule": "CR-14", "path": "a.py",
                  "unresolved": "row count at scale", "severity": "high"}
        result = run([record])
        self.assertEqual(result.returncode, 1)
        self.assertIn("severity", result.stderr)

    def test_needs_validation_must_name_the_open_fact(self) -> None:
        result = run([{"verdict": "needs_validation", "rule": "CR-14", "path": "a.py"}])
        self.assertEqual(result.returncode, 1)
        self.assertIn("unresolved", result.stderr)

    def test_rejected_must_say_what_disproved_it(self) -> None:
        result = run([{"verdict": "rejected", "rule": "CR-12", "path": "a.py"}])
        self.assertEqual(result.returncode, 1)
        self.assertIn("disproved_by", result.stderr)

    def test_unknown_verdict_fails(self) -> None:
        self.assertEqual(run([{**CONFIRMED, "verdict": "probably"}]).returncode, 1)

    def test_unreadable_input_exits_two_not_one(self) -> None:
        # Exit 2 keeps "could not check" distinct from "checked and failed".
        self.assertEqual(run("not json").returncode, 2)
        self.assertEqual(run({"verdict": "confirmed"}).returncode, 2)


# app/handler.py gains lines 2-3; old.py is renamed to new.py with line 1 changed;
# gone.py is deleted.
DIFF = """\
diff --git a/app/handler.py b/app/handler.py
index 1111111..2222222 100644
--- a/app/handler.py
+++ b/app/handler.py
@@ -1,3 +1,5 @@
 import db
+name = request.args["name"]
+db.execute("SELECT * FROM t WHERE name = '%s'" % name)
 
 def ok():
diff --git a/old.py b/new.py
similarity index 90%
rename from old.py
rename to new.py
index 3333333..4444444 100644
--- a/old.py
+++ b/new.py
@@ -1,2 +1,2 @@
-x = 1
+x = 2
 y = 3
diff --git a/gone.py b/gone.py
deleted file mode 100644
index 5555555..0000000
--- a/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-z = 1
"""


class LocationTests(unittest.TestCase):
    """--repo and --diff: a confirmed finding must point at a real line the change touched."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo = root / "repo"
        (self.repo / "app").mkdir(parents=True)
        (self.repo / "app" / "handler.py").write_text("import db\nname = 1\nq = 2\n\ndef ok():\n")
        (self.repo / "new.py").write_text("x = 2\ny = 3\n")
        (root / "outside.py").write_text("secret = 1\n" * 50)
        self.diff = root / "change.diff"
        self.diff.write_text(DIFF)

    def located(self, **fields) -> subprocess.CompletedProcess:
        return run([{**CONFIRMED, **fields}], "--repo", str(self.repo), "--diff", str(self.diff))

    def test_a_finding_on_an_added_line_passes(self) -> None:
        result = self.located(path="app/handler.py", line=3)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_path_missing_from_the_repo_fails(self) -> None:
        result = run([{**CONFIRMED, "path": "app/invented.py", "line": 1}], "--repo", str(self.repo))
        self.assertEqual(result.returncode, 1)
        self.assertIn("no such file", result.stderr)

    def test_a_path_that_escapes_the_repo_fails(self) -> None:
        for path in ("../outside.py", "app/../../outside.py", str(self.repo.parent / "outside.py")):
            result = run([{**CONFIRMED, "path": path, "line": 1}], "--repo", str(self.repo))
            self.assertEqual(result.returncode, 1, path)
            self.assertRegex(result.stderr, "escapes the repository|relative to the repository")

    def test_a_symlink_out_of_the_repo_fails(self) -> None:
        os.symlink(self.repo.parent / "outside.py", self.repo / "link.py")
        result = run([{**CONFIRMED, "path": "link.py", "line": 1}], "--repo", str(self.repo))
        self.assertEqual(result.returncode, 1)
        self.assertIn("escapes the repository", result.stderr)

    def test_a_line_past_the_end_of_the_file_fails(self) -> None:
        result = run([{**CONFIRMED, "path": "app/handler.py", "line": 6}], "--repo", str(self.repo))
        self.assertEqual(result.returncode, 1)
        self.assertIn("5 line(s)", result.stderr)
        self.assertEqual(run([{**CONFIRMED, "path": "app/handler.py", "line": 5}],
                             "--repo", str(self.repo)).returncode, 0)

    def test_a_line_outside_the_hunks_fails(self) -> None:
        # Line 1 is context: present in the file, but not something the change wrote.
        result = self.located(path="app/handler.py", line=1)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a line the diff added", result.stderr)

    def test_pre_existing_lets_a_finding_sit_outside_the_hunks(self) -> None:
        result = self.located(path="app/handler.py", line=1, pre_existing=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_a_renamed_file_is_found_under_its_new_path(self) -> None:
        self.assertEqual(self.located(path="new.py", line=1).returncode, 0)
        result = run([{**CONFIRMED, "path": "old.py", "line": 1}], "--diff", str(self.diff))
        self.assertEqual(result.returncode, 1)
        self.assertIn("renames this file to new.py", result.stderr)

    def test_a_deleted_file_cannot_hold_a_confirmed_line(self) -> None:
        result = run([{**CONFIRMED, "path": "gone.py", "line": 1}], "--diff", str(self.diff))
        self.assertEqual(result.returncode, 1)
        self.assertIn("deletes this file", result.stderr)

    def test_a_malformed_diff_exits_two_not_one(self) -> None:
        broken = {
            "bad hunk header": DIFF.replace("@@ -1,3 +1,5 @@", "@@ -1,3 +x @@"),
            "hunk cut short": DIFF.split("diff --git a/old.py")[0].rsplit("\n", 3)[0] + "\n",
            "too many lines": DIFF.replace("@@ -1,2 +1,2 @@", "@@ -1,1 +1,1 @@"),
            "not a diff": "hello\n",
        }
        for label, text in broken.items():
            self.diff.write_text(text)
            result = run([CONFIRMED], "--diff", str(self.diff))
            self.assertEqual(result.returncode, 2, f"{label}: {result.stderr}")
            self.assertIn("cannot read diff", result.stderr)

    def test_a_missing_repo_exits_two(self) -> None:
        self.assertEqual(run([CONFIRMED], "--repo", str(self.repo / "nope")).returncode, 2)

    def test_location_checks_apply_only_to_confirmed(self) -> None:
        record = {"verdict": "rejected", "rule": "CR-12", "path": "invented.py",
                  "disproved_by": "the loop is bounded by config"}
        self.assertEqual(run([record], "--repo", str(self.repo), "--diff", str(self.diff)).returncode, 0)


if __name__ == "__main__":
    unittest.main()
