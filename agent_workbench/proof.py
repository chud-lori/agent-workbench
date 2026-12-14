"""Proof for cue runs: the prompt header and footer, and the dispatcher's re-check of the typed records.

A run's final reply ends with a ```json fence that harness/agents/cue-run.md defines. Each `done` record is
re-checked here without a model; anything that cannot be re-checked leaves the item unproven.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shlex
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import CLONE_ROOT

VALIDATOR = CLONE_ROOT / "harness" / "agents" / "validate_return.py"
SCHEMA = "cue-run"
COMMAND_TIMEOUT_S = 60
GH_TIMEOUT_S = 30
DEADLINE_S = 120
MAX_RECORDS = 20
FILE_MAX_BYTES = 50_000_000
GITHUB_REMOTE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+?)(?:\.git)?/?"
)
# The only commands re-run: git reads. Any other tool would read its config from the folder the run just wrote.
GIT_READS = ("status", "diff", "log", "rev-parse", "show")
# Reads that recurse into submodules unless told not to.
GIT_SUBMODULE_READS = ("status", "diff")
# Arguments that write a file or run a program the folder's config names.
GIT_REFUSED_ARGS = ("--output", "--ext-diff", "--textconv")
# Every git config key a re-run may find in the folder's own config; any other could name a program to run.
GIT_LOCAL_KEYS = re.compile(
    r"core\.(repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|precomposeunicode|symlinks|autocrlf|eol)"
    r"|extensions\.objectformat|user\.(name|email)|init\.defaultbranch"
    r"|remote\.[^\n]+\.(url|fetch|pushurl)|branch\.[^\n]+\.(remote|merge|rebase)"
)
# The dispatcher's config for a git re-run: no system or global config, and nothing it could launch.
GIT_FLAGS = (
    "--no-pager", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.pager=cat",
    "-c", "core.sshCommand=false", "-c", "protocol.allow=never", "-c", "status.submoduleSummary=false",
)
GIT_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_OPTIONAL_LOCKS": "0",
           "GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat", "LC_ALL": "C"}
# What `gh <kind> view` field holds the state a record names.
GH_FIELDS = {"pr": "state", "issue": "state", "run": "conclusion"}
FOOTER = (
    "\n\nWhen you finish, end your final reply with a ```json fence holding {\"records\": [...]}, one record per "
    "claim, in the shape harness/agents/cue-run.md defines: claim, status (done, failed or blocked), type, and the "
    "evidence for that type. type file: path and sha256. type cite: cite as path:line. type command: command, a "
    "git status, diff, log, rev-parse or show the dispatcher may re-run, and exit_code. type gh: gh as pr:<n>, "
    "issue:<n> or run:<id>, and state. Paths are relative to this folder, and a file or cite counts only if this run "
    "wrote it, and only beside a command or gh record. The dispatcher re-checks every done record; a claim it cannot "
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


def check(
    text: str, cwd: str, commands: list[list[str]], *, started_at: float, gh_repo: str | None = None,
    deadline_s: float = DEADLINE_S,
) -> tuple[str, list[str], bool]:
    """(verdict, problems, reported_failure) for a run's final reply.

    verdict is proof_ok, proof_warning or no_report. commands are the exact argvs a human declared re-runnable,
    started_at is when the run began, and gh_repo is the repository pinned when the item was queued.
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
    if len(records) > MAX_RECORDS:
        return "proof_warning", [f"{len(records)} records; at most {MAX_RECORDS} are re-checked"], False
    deadline = time.monotonic() + deadline_s
    problems = []
    for index, record in enumerate(records):
        if record["status"] != "done":
            continue
        if time.monotonic() >= deadline:
            problems.append(f"proof {index}: not re-checked within {deadline_s:.0f}s")
            continue
        try:
            problem = verify(record, cwd, commands, started_at=started_at, gh_repo=gh_repo, deadline=deadline)
        except OSError as exc:
            problem = f"could not re-check: {exc}"
        if problem:
            problems.append(f"proof {index}: {problem}")
    done = [record["type"] for record in records if record["status"] == "done"]
    # A file or cite shows what the run wrote, which the run controls; only a re-run or gh's state shows the outcome.
    if done and not problems and not set(done) & {"command", "gh"}:
        problems.append("file and cite records show only what the run wrote; add a command or gh record")
    failed = any(record["status"] != "done" for record in records)
    return ("proof_warning" if problems else "proof_ok"), problems, failed


def verify(
    record: dict[str, Any], cwd: str, commands: list[list[str]], *, started_at: float, gh_repo: str | None = None,
    deadline: float | None = None,
) -> str | None:
    """Why one done record does not re-check, or None when it does."""
    deadline = time.monotonic() + DEADLINE_S if deadline is None else deadline
    kind = record["type"]
    if kind in ("file", "cite"):
        name = record.get("path") if kind == "file" else str(record.get("cite") or "").rpartition(":")[0]
        path = _inside(cwd, name)
        if path is None:
            return f"{kind} {name!r} is not a file inside the run's folder"
        info = path.stat()
        # A file the run did not write proves nothing about what the run did.
        if info.st_mtime < started_at:
            return f"{name} was not written during this run"
        if info.st_size > FILE_MAX_BYTES:
            return f"{name} is over {FILE_MAX_BYTES} bytes"
        return _file(record, path) if kind == "file" else _cite(record, path)
    if kind == "command":
        return _rerun(record, cwd, commands, deadline)
    if kind == "gh":
        return _gh(record, cwd, gh_repo, deadline)
    return f"a {kind} record cannot be re-checked"


def _file(record: dict[str, Any], path: Path) -> str | None:
    if not isinstance(record.get("sha256"), str):
        return "a file record needs sha256"
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    found = digest.hexdigest()
    return None if found == record["sha256"].lower() else f"{record['path']} sha256 is {found}, not the claimed one"


def _cite(record: dict[str, Any], path: Path) -> str | None:
    line = str(record.get("cite") or "").rpartition(":")[2]
    if not line.isdigit() or int(line) < 1:
        return f"cite {record.get('cite')!r} is not path:line"
    with open(path, "rb") as handle:
        count = sum(1 for _ in handle)
    return None if int(line) <= count else f"{path.name} has {count} lines, not {line}"


def _inside(cwd: str, name: Any) -> Path | None:
    if not isinstance(name, str) or not name:
        return None
    base = os.path.realpath(cwd)
    path = os.path.realpath(os.path.join(base, name))
    if not path.startswith(base + os.sep) or not os.path.isfile(path):
        return None
    return Path(path)


def _left(deadline: float, cap: float) -> float:
    return max(0.0, min(cap, deadline - time.monotonic()))


def _rerun(record: dict[str, Any], cwd: str, commands: list[list[str]], deadline: float) -> str | None:
    try:
        argv = shlex.split(str(record.get("command") or ""))
    except ValueError as exc:
        return f"command does not parse: {exc}"
    # Exact match only: extra arguments can turn a read-only command into a write.
    if not argv or argv not in commands:
        return f"command {record.get('command')!r} is not declared re-runnable in proof-commands.json"
    refused = _git_refused(argv, cwd, deadline)
    if refused:
        return refused
    expected = record.get("exit_code", 0)
    try:
        proc = subprocess.run(
            [argv[0], *GIT_FLAGS, argv[1], *(["--ignore-submodules=all"] if argv[1] in GIT_SUBMODULE_READS else []),
             *argv[2:]], cwd=cwd, env=_git_env(), stdin=subprocess.DEVNULL, capture_output=True,
            timeout=_left(deadline, COMMAND_TIMEOUT_S),
        )
    except subprocess.TimeoutExpired:
        return "command ran past its time"
    except OSError as exc:
        return f"command could not start: {exc}"
    return None if proc.returncode == expected else f"command exited {proc.returncode}, not {expected}"


def _git_env() -> dict[str, str]:
    return {**{key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR") if key in os.environ}, **GIT_ENV}


def _git_refused(argv: list[str], cwd: str, deadline: float) -> str | None:
    """Why a declared argv may not be re-run in this folder: not a git read, a writing flag, or config that runs things."""
    if argv[0] != "git" or len(argv) < 2 or argv[1] not in GIT_READS:
        return f"only git {', '.join(GIT_READS)} are re-run; other tools read config from the run's folder"
    for arg in argv[2:]:
        if arg.split("=", 1)[0] in GIT_REFUSED_ARGS:
            return f"git {arg} may write or run a program, so it is not re-run"
    try:
        proc = subprocess.run(
            ["git", *GIT_FLAGS, "config", "--local", "--no-includes", "--name-only", "--list"], cwd=cwd, env=_git_env(),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=_left(deadline, COMMAND_TIMEOUT_S),
        )
    except subprocess.TimeoutExpired:
        return "git config ran past its time"
    except OSError as exc:
        return f"git could not start: {exc}"
    if proc.returncode not in (0, 1):
        return f"the folder's git config cannot be read: {proc.stderr.strip()[:200]}"
    unknown = sorted({key for key in proc.stdout.splitlines() if not GIT_LOCAL_KEYS.fullmatch(key.lower())})
    if unknown:
        return f"the folder's git config sets {', '.join(unknown[:5])}, which a re-run would obey; not re-run"
    # A submodule has its own config, which git reads when it recurses and nothing above checked.
    try:
        proc = subprocess.run(
            ["git", *GIT_FLAGS, "ls-files", "--stage"], cwd=cwd, env=_git_env(), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=_left(deadline, COMMAND_TIMEOUT_S),
        )
    except subprocess.TimeoutExpired:
        return "git ls-files ran past its time"
    if proc.returncode != 0:
        return f"the folder's git index cannot be read: {proc.stderr.strip()[:200]}"
    if any(line.startswith("160000 ") for line in proc.stdout.splitlines()):
        return "the folder has a submodule, whose own git config a re-run would obey; not re-run"
    return None


def _gh(record: dict[str, Any], cwd: str, gh_repo: str | None, deadline: float) -> str | None:
    kind, _, number = str(record.get("gh") or "").partition(":")
    if kind not in GH_FIELDS or not number.isdigit():
        return f"gh {record.get('gh')!r} is not pr:<n>, issue:<n> or run:<id>"
    if not isinstance(record.get("state"), str):
        return "a gh record needs state"
    # The record's own repo is ignored: the run could point it at a repository it controls.
    if not gh_repo:
        return "no GitHub repository was pinned for this folder when the item was queued"
    gh = shutil.which("gh")
    if gh is None:
        return "gh is not installed, so the state cannot be re-read"
    argv = [gh, kind, "view", number, "-R", gh_repo, "--json", GH_FIELDS[kind], "-q", f".{GH_FIELDS[kind]}"]
    try:
        proc = subprocess.run(
            argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=_left(deadline, GH_TIMEOUT_S)
        )
    except subprocess.TimeoutExpired:
        return "gh ran past its time"
    except OSError as exc:
        return f"gh could not start: {exc}"
    if proc.returncode != 0:
        return f"gh exited {proc.returncode}: {proc.stderr.strip()[:200]}"
    state = proc.stdout.strip()
    return None if state.lower() == record["state"].lower() else f"gh says {kind} {number} is {state!r}, not {record['state']!r}"


def pinned_repo(folder: str) -> str | None:
    """owner/name of the folder's GitHub origin, read when an item is queued; None when there is none."""
    try:
        proc = subprocess.run(
            ["git", *GIT_FLAGS, "-C", folder, "remote", "get-url", "origin"], capture_output=True, text=True, timeout=5,
            stdin=subprocess.DEVNULL, env=_git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = GITHUB_REMOTE.fullmatch(proc.stdout.strip()) if proc.returncode == 0 else None
    return f"{match.group('owner')}/{match.group('name')}" if match else None
