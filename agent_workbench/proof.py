"""Proof for cue runs: the prompt header and footer, and the dispatcher's re-check of the typed records.

A run's final reply ends with a ```json fence that harness/agents/cue-run.md defines. Each `done` record is
re-checked here without a model; anything that cannot be re-checked leaves the item unproven.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .config import CLONE_ROOT

VALIDATOR = CLONE_ROOT / "harness" / "agents" / "validate_return.py"
SCHEMA = "cue-run"
COMMAND_TIMEOUT_S = 60
GH_TIMEOUT_S = 30
# What `gh <kind> view` field holds the state a record names.
GH_FIELDS = {"pr": "state", "issue": "state", "run": "conclusion"}
FOOTER = (
    "\n\nWhen you finish, end your final reply with a ```json fence holding {\"records\": [...]}, one record per "
    "claim, in the shape harness/agents/cue-run.md defines: claim, status (done, failed or blocked), type, and the "
    "evidence for that type. type file: path and sha256. type cite: cite as path:line. type command: command, a "
    "read-only check the dispatcher may re-run, and exit_code. type gh: gh as pr:<n>, issue:<n> or run:<id>, and "
    "state. Paths are relative to this folder. The dispatcher re-checks every done record; a claim it cannot "
    "re-check does not count as done."
)


def run_prompt(prompt: str, label: str, require_proof: bool) -> str:
    """The prompt a run is launched with: a fixed header, so it never starts with / or !, and the proof footer."""
    return f"[agent-workbench {label}]\n{prompt}" + (FOOTER if require_proof else "")


def _validator() -> Any:
    spec = importlib.util.spec_from_file_location("validate_return", VALIDATOR)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(text: str, cwd: str, commands: list[list[str]]) -> tuple[str, list[str], bool]:
    """(verdict, problems, reported_failure) for a run's final reply.

    verdict is proof_ok, proof_warning or no_report. commands are the argv prefixes a human declared
    re-runnable.
    """
    validator = _validator()
    try:
        payload = validator.extract_records(text or "")
    except ValueError as exc:
        return "no_report", [str(exc)], False
    errors = validator.validate(SCHEMA, text)
    if errors:
        return "proof_warning", errors, False
    records = payload["records"] if isinstance(payload, dict) else payload
    problems = []
    for index, record in enumerate(records):
        if record["status"] != "done":
            continue
        try:
            problem = verify(record, cwd, commands)
        except OSError as exc:
            problem = f"could not re-check: {exc}"
        if problem:
            problems.append(f"proof {index}: {problem}")
    failed = any(record["status"] != "done" for record in records)
    return ("proof_warning" if problems else "proof_ok"), problems, failed


def verify(record: dict[str, Any], cwd: str, commands: list[list[str]]) -> str | None:
    """Why one done record does not re-check, or None when it does."""
    kind = record["type"]
    if kind == "file":
        path = _inside(cwd, record.get("path"))
        if path is None:
            return f"file {record.get('path')!r} is not a file inside the run's folder"
        if not isinstance(record.get("sha256"), str):
            return "a file record needs sha256"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return None if digest == record["sha256"].lower() else f"{record['path']} sha256 is {digest}, not the claimed one"
    if kind == "cite":
        name, _, line = str(record.get("cite") or "").rpartition(":")
        path = _inside(cwd, name)
        if path is None or not line.isdigit() or int(line) < 1:
            return f"cite {record.get('cite')!r} is not path:line for a file inside the run's folder"
        with open(path, "rb") as handle:
            count = sum(1 for _ in handle)
        return None if int(line) <= count else f"{name} has {count} lines, not {line}"
    if kind == "command":
        return _rerun(record, cwd, commands)
    if kind == "gh":
        return _gh(record, cwd)
    return f"a {kind} record cannot be re-checked"


def _inside(cwd: str, name: Any) -> Path | None:
    if not isinstance(name, str) or not name:
        return None
    base = os.path.realpath(cwd)
    path = os.path.realpath(os.path.join(base, name))
    if not path.startswith(base + os.sep) or not os.path.isfile(path):
        return None
    return Path(path)


def _rerun(record: dict[str, Any], cwd: str, commands: list[list[str]]) -> str | None:
    try:
        argv = shlex.split(str(record.get("command") or ""))
    except ValueError as exc:
        return f"command does not parse: {exc}"
    if not argv or not any(argv[: len(prefix)] == prefix for prefix in commands):
        return f"command {record.get('command')!r} is not declared re-runnable in proof-commands.json"
    expected = record.get("exit_code", 0)
    try:
        proc = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=COMMAND_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return f"command ran past {COMMAND_TIMEOUT_S}s"
    except OSError as exc:
        return f"command could not start: {exc}"
    return None if proc.returncode == expected else f"command exited {proc.returncode}, not {expected}"


def _gh(record: dict[str, Any], cwd: str) -> str | None:
    kind, _, number = str(record.get("gh") or "").partition(":")
    if kind not in GH_FIELDS or not number.isdigit():
        return f"gh {record.get('gh')!r} is not pr:<n>, issue:<n> or run:<id>"
    if not isinstance(record.get("state"), str):
        return "a gh record needs state"
    gh = shutil.which("gh")
    if gh is None:
        return "gh is not installed, so the state cannot be re-read"
    argv = [gh, kind, "view", number, "--json", GH_FIELDS[kind], "-q", f".{GH_FIELDS[kind]}"]
    if isinstance(record.get("repo"), str) and record["repo"]:
        argv += ["-R", record["repo"]]
    try:
        proc = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=GH_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return f"gh ran past {GH_TIMEOUT_S}s"
    except OSError as exc:
        return f"gh could not start: {exc}"
    if proc.returncode != 0:
        return f"gh exited {proc.returncode}: {proc.stderr.strip()[:200]}"
    state = proc.stdout.strip()
    return None if state.lower() == record["state"].lower() else f"gh says {kind} {number} is {state!r}, not {record['state']!r}"
