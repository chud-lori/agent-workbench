#!/usr/bin/env python3
"""Reject review findings that do not carry the evidence their rule demands.

`rules.md` says every rule names its required evidence, but saying it is not
enforcing it: an unchecked rule decays into taste one review at a time. This
reads the findings a review produced and fails when a record cannot support
itself.

    python3 validate_findings.py findings.json        # or - for stdin
    python3 validate_findings.py findings.json --repo . --diff change.diff

--repo checks that each confirmed finding points at a real line of a file inside
the checkout. --diff checks that it points at a line the change added, unless
the record says `"pre_existing": true`.

Stdlib only, like the rest of the workbench. Exit 0 when every record holds up,
1 when any does not, 2 when the input cannot be read.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import sys
from pathlib import Path
from typing import NamedTuple

RULES = Path(__file__).with_name("rules.md")

# Borrowed verdict vocabulary: a finding either stands with a trace, names the
# single fact that would settle it, or records something disproved.
VERDICTS = ("confirmed", "needs_validation", "rejected")

REQUIRED = {
    "confirmed": ("rule", "path", "line", "failure", "fix"),
    "needs_validation": ("rule", "path", "unresolved"),
    "rejected": ("rule", "path", "disproved_by"),
}


HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class Change(NamedTuple):
    added: dict[str, set[int]]
    renamed: dict[str, str]
    deleted: set[str]


def _diff_path(header: str) -> str | None:
    path = header[4:].split("\t")[0].strip()
    if path == "/dev/null":
        return None
    return path[2:] if path.startswith(("a/", "b/")) else path


def parse_diff(text: str) -> Change:
    """Added line numbers per file on the new side; ValueError when the diff is malformed."""
    change = Change({}, {}, set())
    old = new = None
    old_left = new_left = line = 0
    in_file = False
    for number, raw in enumerate(text.splitlines(), 1):
        if old_left or new_left:
            tag = raw[:1]
            if tag == "\\":
                continue
            # An empty line is a context line whose trailing space was stripped.
            if tag not in ("", " ", "+", "-"):
                raise ValueError(f"diff line {number}: hunk ends before its header's line count")
            takes_old, takes_new = tag != "+", tag != "-"
            if (takes_old and not old_left) or (takes_new and not new_left):
                raise ValueError(f"diff line {number}: hunk holds more lines than its header says")
            if tag == "+":
                change.added[new].add(line)
            old_left -= takes_old
            new_left -= takes_new
            line += takes_new
            continue
        if raw.startswith("diff --git "):
            old = new = None
            in_file = False
        elif raw.startswith("--- "):
            old = _diff_path(raw)
        elif raw.startswith("+++ "):
            new = _diff_path(raw)
            in_file = True
            if new is None:
                change.deleted.add(old)
            else:
                change.added.setdefault(new, set())
                if old and old != new:
                    change.renamed[old] = new
        elif raw.startswith("rename from "):
            old = raw[len("rename from "):]
        elif raw.startswith("rename to "):
            new = raw[len("rename to "):]
            in_file = True
            change.added.setdefault(new, set())
            change.renamed[old] = new
        elif raw.startswith("@@"):
            match = HUNK.match(raw)
            if not match or not in_file:
                raise ValueError(f"diff line {number}: unreadable hunk header {raw[:60]!r}")
            old_left = int(match.group(1) or 1)
            line = int(match.group(2))
            new_left = int(match.group(3) or 1) if new is not None else 0
        elif raw.startswith(("+", "-", " ")):
            raise ValueError(f"diff line {number}: hunk line outside any hunk")
    if old_left or new_left:
        raise ValueError("diff ends inside a hunk")
    if not change.added and not change.deleted:
        raise ValueError("no file headers found; not a unified diff")
    return change


def locate(record: dict, repo: Path | None, change: Change | None) -> list[str]:
    """Check a confirmed record's path and line against the checkout and the diff."""
    path = posixpath.normpath(str(record["path"]))
    try:
        line = int(record["line"])
    except ValueError:
        return [f"{path}: line must be a single line number, got {record['line']!r}"]
    where = f"{path}:{line}"

    if repo is not None:
        if Path(path).is_absolute():
            return [f"{where}: path must be relative to the repository"]
        target = (repo / path).resolve()
        if not target.is_relative_to(repo):
            return [f"{where}: path escapes the repository"]
        if not target.is_file():
            return [f"{where}: no such file in the repository"]
        data = target.read_bytes()
        count = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
        if not 1 <= line <= count:
            return [f"{where}: line is not in the file, which has {count} line(s)"]

    if change is not None:
        if path in change.renamed:
            return [f"{where}: the diff renames this file to {change.renamed[path]}; point at the new path"]
        if path in change.deleted:
            return [f"{where}: the diff deletes this file"]
        if record.get("pre_existing") is not True and line not in change.added.get(path, ()):
            return [f"{where}: not a line the diff added; mark it \"pre_existing\": true if the finding is about untouched code"]
    return []


def known_rules(text: str) -> set[str]:
    return {m.group(1) for m in re.finditer(r"^\|\s*(CR-\d{2})\s*\|", text, re.M)}


def check(record: dict, index: int, rules: set[str],
          repo: Path | None = None, change: Change | None = None) -> list[str]:
    where = record.get("path") or f"record {index}"
    errors = []

    verdict = record.get("verdict")
    if verdict not in VERDICTS:
        return [f"{where}: verdict must be one of {', '.join(VERDICTS)}, got {verdict!r}"]

    for field in REQUIRED[verdict]:
        value = record.get(field)
        if not (isinstance(value, str) and value.strip()) and not isinstance(value, int):
            errors.append(f"{where}: {verdict} record needs a non-empty {field!r}")

    rule = record.get("rule")
    if isinstance(rule, str) and rule not in rules:
        errors.append(f"{where}: cites {rule}, which is not defined in rules.md")

    # A severity on an unresolved record reads as a judgement nobody has earned.
    if verdict == "needs_validation" and record.get("severity"):
        errors.append(f"{where}: needs_validation must not carry a severity")

    if verdict == "confirmed" and not errors and (repo or change):
        errors += locate(record, repo, change)
    return errors


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("findings", help="findings JSON file, or - for stdin")
    parser.add_argument("--repo", help="checkout at the change's head; confirmed locations must exist in it")
    parser.add_argument("--diff", help="unified diff of the change; confirmed lines must be ones it added")
    args = parser.parse_args(argv[1:])
    try:
        raw = sys.stdin.read() if args.findings == "-" else Path(args.findings).read_text()
        records = json.loads(raw)
    except (OSError, ValueError) as exc:
        print(f"cannot read findings: {exc}", file=sys.stderr)
        return 2
    if not isinstance(records, list):
        print("findings must be a JSON array (use [] for a clean review)", file=sys.stderr)
        return 2

    repo = Path(args.repo).resolve() if args.repo else None
    if repo is not None and not repo.is_dir():
        print(f"cannot read repo: {args.repo} is not a directory", file=sys.stderr)
        return 2
    change = None
    if args.diff:
        try:
            change = parse_diff(Path(args.diff).read_text(errors="replace"))
        except (OSError, ValueError) as exc:
            print(f"cannot read diff: {exc}", file=sys.stderr)
            return 2

    rules = known_rules(RULES.read_text()) if RULES.exists() else set()
    try:
        errors = [e for i, r in enumerate(records) if isinstance(r, dict)
                  for e in check(r, i, rules, repo, change)]
    except OSError as exc:
        print(f"cannot read a finding's file: {exc}", file=sys.stderr)
        return 2
    errors += [f"record {i}: not an object" for i, r in enumerate(records) if not isinstance(r, dict)]

    for error in errors:
        print(error, file=sys.stderr)
    if errors:
        print(f"\n{len(errors)} problem(s) in {len(records)} finding(s)", file=sys.stderr)
        return 1
    print(f"{len(records)} finding(s) validated")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
