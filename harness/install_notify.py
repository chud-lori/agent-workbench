#!/usr/bin/env python3
"""Install or remove the opt-in OS scheduler jobs: the reminder notifier and the cue dispatcher.

Every 5 minutes the notifier runs `run_cli.py notify-due`, which notifies each due
reminder once. macOS gets a launchd agent; Linux a systemd user timer, or a
crontab line where systemd is absent. setup.sh runs this only with --notify,
and uninstall.sh runs --remove. Stdlib only.

`--cues local` installs `cue tick` every 2 minutes instead; `--cues server` installs
`cue run` under a supervisor (launchd KeepAlive or a systemd service with
Restart=on-failure) plus `cue deadman` every 5 minutes. Either one removes the
notifier, because the dispatcher runs notify-due as an upkeep cue, and records
what it wrote in .state/crew/os-entries.json for `cue os-diff`.

Usage:
    python3 install_notify.py                 # install or refresh the notifier
    python3 install_notify.py --cues local    # the cue dispatcher, one pass per timer firing
    python3 install_notify.py --cues server   # the cue dispatcher loop, supervised, and its dead-man check
    python3 install_notify.py --remove        # remove every job this script installs
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable, NamedTuple

WORKBENCH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKBENCH))

from agent_workbench.config import WORKBENCH_HOME  # noqa: E402

LABEL = "agent-workbench.notify-due"
UNIT = "agent-workbench-notify-due"
INTERVAL_SECONDS = 300
CRON_MARK = "# agent-workbench notify-due"
# The job runs outside the shell profile, so a custom state dir has to travel with it.
PASSED_ENV = ("AGENT_WORKBENCH_STATE_DIR",)
CLAUDE_BIN_ENV = "AGENT_WORKBENCH_CLAUDE_BIN"
# The dispatcher launches claude, and the scheduler's own PATH may not reach it or the runtime it needs.
DISPATCHER_ENV = (CLAUDE_BIN_ENV, "PATH")

Runner = Callable[..., subprocess.CompletedProcess]


class Job(NamedTuple):
    name: str
    args: tuple[str, ...]
    description: str
    # None means a supervised long-running process instead of a timer.
    interval: int | None

    @property
    def label(self) -> str:
        return f"agent-workbench.{self.name}"

    @property
    def unit(self) -> str:
        return f"agent-workbench-{self.name}"

    @property
    def cron_mark(self) -> str:
        return f"# agent-workbench {self.name}"


NOTIFY = Job("notify-due", ("notify-due",), "notify reminders that fell due", INTERVAL_SECONDS)
CUE_TICK = Job("cue-tick", ("cue", "tick"), "one cue dispatcher pass", 120)
CUE_RUN = Job("cue-run", ("cue", "run"), "the cue dispatcher loop", None)
CUE_DEADMAN = Job("cue-deadman", ("cue", "deadman", "--restart"), "alert when the cue dispatcher stops ticking", 300)
MODE_JOBS = {"local": (CUE_TICK,), "server": (CUE_RUN, CUE_DEADMAN)}
ALL_JOBS = (NOTIFY, CUE_TICK, CUE_RUN, CUE_DEADMAN)


def _run(args: list[str], input: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=input, capture_output=True, text=True, timeout=30, check=False)


def _command(job: Job = NOTIFY) -> list[str]:
    return [sys.executable, str(WORKBENCH / "run_cli.py"), *job.args]


def _env(job: Job = NOTIFY) -> dict[str, str]:
    names = PASSED_ENV + (DISPATCHER_ENV if job is not NOTIFY else ())
    return {name: os.environ[name] for name in names if os.environ.get(name)}


def _state_dir() -> Path:
    return Path(os.environ.get("AGENT_WORKBENCH_STATE_DIR") or WORKBENCH_HOME).expanduser()


def _log_path(job: Job = NOTIFY) -> Path:
    return _state_dir() / f"{job.name}.log"


def install(
    home: Path, system: str, run: Runner = _run, which: Callable[[str], str | None] = shutil.which, job: Job = NOTIFY
) -> list[str]:
    if job is NOTIFY and _entries_file().exists():
        return ["the cue dispatcher notifies due reminders itself - nothing installed"]
    if system == "Darwin":
        return _install_launchd(home, run, job)
    if system == "Linux":
        if which("systemctl") and run(["systemctl", "--user", "show-environment"]).returncode == 0:
            return _install_systemd(home, run, job)
        if job.interval is None:
            return [f"{job.name} needs systemd user units to supervise it - nothing installed"]
        if which("crontab"):
            return _install_cron(run, job)
        return ["no scheduler found (neither systemd user units nor crontab) - nothing installed"]
    return [f"desktop notifications are not supported on {system} - nothing installed"]


def remove(
    home: Path, system: str, run: Runner = _run, which: Callable[[str], str | None] = shutil.which, job: Job = NOTIFY
) -> list[str]:
    if system == "Darwin":
        return _remove_launchd(home, run, job)
    if system == "Linux":
        changes = _remove_systemd(home, run, job)
        if which("crontab"):
            changes += _remove_cron(run, job)
        return changes
    return []


def install_cues(
    home: Path, system: str, mode: str, run: Runner = _run, which: Callable[[str], str | None] = shutil.which
) -> list[str]:
    """Install the dispatcher jobs for one mode, take out the other mode's and the notifier, and record them."""
    changes: list[str] = []
    claude = os.environ.get(CLAUDE_BIN_ENV) or which("claude")
    if claude:
        os.environ[CLAUDE_BIN_ENV] = os.path.abspath(claude)
    else:
        changes.append(f"claude is not on PATH - set {CLAUDE_BIN_ENV} to its full path and run this again; no run can start without it")
    for job in ALL_JOBS:
        if job not in MODE_JOBS[mode]:
            changes += remove(home, system, run, which, job)
    for job in MODE_JOBS[mode]:
        changes += install(home, system, run, which, job)
    if mode == "server" and system == "Linux" and which("loginctl"):
        # Without linger the user's units stop at logout and do not start at boot.
        lingered = run(["loginctl", "enable-linger"])
        if lingered.returncode != 0:
            changes.append(f"loginctl enable-linger failed: {(lingered.stderr or '').strip()}")
    changes += _write_settings_mode(mode)
    _write_entries(mode, entries(home, system, run, which, MODE_JOBS[mode]))
    return changes


def remove_all(home: Path, system: str, run: Runner = _run, which: Callable[[str], str | None] = shutil.which) -> list[str]:
    changes: list[str] = []
    for job in ALL_JOBS:
        changes += remove(home, system, run, which, job)
    if _entries_file().exists():
        _entries_file().unlink()
        changes.append(f"removed {_entries_file()}")
    return changes


def _plist_path(home: Path, job: Job = NOTIFY) -> Path:
    return home / "Library" / "LaunchAgents" / f"{job.label}.plist"


def _plist(job: Job) -> bytes:
    log = str(_log_path(job))
    spec: dict = {
        "Label": job.label,
        "ProgramArguments": _command(job),
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    if job.interval is None:
        spec.update(KeepAlive={"SuccessfulExit": False}, RunAtLoad=True)
    else:
        spec["StartInterval"] = job.interval
    if _env(job):
        spec["EnvironmentVariables"] = _env(job)
    return plistlib.dumps(spec)


def _install_launchd(home: Path, run: Runner, job: Job = NOTIFY) -> list[str]:
    path = _plist_path(home, job)
    data = _plist(job)
    if path.exists() and path.read_bytes() == data:
        return [f"launchd agent already current at {path}"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    domain = f"gui/{os.getuid()}"
    # A loaded older copy has to go first, or bootstrap refuses the label.
    run(["launchctl", "bootout", f"{domain}/{job.label}"])
    loaded = run(["launchctl", "bootstrap", domain, str(path)])
    if loaded.returncode != 0:
        return [f"wrote {path}, but launchctl bootstrap failed: {(loaded.stderr or '').strip()}"]
    return [f"installed launchd agent {path} ({_cadence(job)})"]


def _cadence(job: Job) -> str:
    if job.interval is None:
        return "kept alive"
    return f"every {job.interval // 60} minutes"


def _remove_launchd(home: Path, run: Runner, job: Job = NOTIFY) -> list[str]:
    path = _plist_path(home, job)
    if not path.exists():
        return []
    run(["launchctl", "bootout", f"gui/{os.getuid()}/{job.label}"])
    path.unlink()
    return [f"removed launchd agent {path}"]


def _systemd_dir(home: Path) -> Path:
    config_home = os.environ.get("XDG_CONFIG_HOME")
    return (Path(config_home) if config_home else home / ".config") / "systemd" / "user"


def _systemd_quote(value: str) -> str:
    # systemd expands % specifiers even inside quotes.
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _units(job: Job) -> dict[str, str]:
    """File name to content for a job's systemd user units."""
    env_lines = "".join(f"Environment={_systemd_quote(f'{k}={v}')}\n" for k, v in _env(job).items())
    exec_start = f"ExecStart={' '.join(_systemd_quote(arg) for arg in _command(job))}\n"
    if job.interval is None:
        # KillMode=process: a restart of the loop leaves its runs alone; the next tick reaps them.
        return {
            f"{job.unit}.service": (
                f"[Unit]\nDescription=agent-workbench: {job.description}\n\n"
                f"[Service]\nType=simple\n{env_lines}{exec_start}Restart=on-failure\nRestartSec=10\nKillMode=process\n\n"
                "[Install]\nWantedBy=default.target\n"
            )
        }
    return {
        f"{job.unit}.service": (
            f"[Unit]\nDescription=agent-workbench: {job.description}\n\n[Service]\nType=oneshot\n{env_lines}{exec_start}"
        ),
        f"{job.unit}.timer": (
            f"[Unit]\nDescription=agent-workbench: {job.description}, on a timer\n\n"
            f"[Timer]\nOnBootSec=2min\nOnUnitActiveSec={job.interval}s\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n"
        ),
    }


def _install_systemd(home: Path, run: Runner, job: Job = NOTIFY) -> list[str]:
    unit_dir = _systemd_dir(home)
    unit_dir.mkdir(parents=True, exist_ok=True)
    for name, text in _units(job).items():
        (unit_dir / name).write_text(text)
    enable = f"{job.unit}.service" if job.interval is None else f"{job.unit}.timer"
    run(["systemctl", "--user", "daemon-reload"])
    enabled = run(["systemctl", "--user", "enable", "--now", enable])
    if enabled.returncode != 0:
        return [f"wrote units in {unit_dir}, but enabling {enable} failed: {(enabled.stderr or '').strip()}"]
    return [f"installed systemd user unit {enable} ({_cadence(job)})"]


def _remove_systemd(home: Path, run: Runner, job: Job = NOTIFY) -> list[str]:
    unit_dir = _systemd_dir(home)
    units = [unit_dir / f"{job.unit}.timer", unit_dir / f"{job.unit}.service"]
    if not any(unit.exists() for unit in units):
        return []
    enabled = f"{job.unit}.service" if job.interval is None else f"{job.unit}.timer"
    run(["systemctl", "--user", "disable", "--now", enabled])
    for unit in units:
        if unit.exists():
            unit.unlink()
    run(["systemctl", "--user", "daemon-reload"])
    return [f"removed systemd user unit {enabled}"]


def _cron_line(job: Job = NOTIFY) -> str:
    env = " ".join(f"{k}={shlex.quote(v)}" for k, v in _env(job).items())
    command = " ".join(shlex.quote(arg) for arg in _command(job))
    minutes = max(1, (job.interval or 60) // 60)
    line = f"*/{minutes} * * * * {env + ' ' if env else ''}{command} >>{shlex.quote(str(_log_path(job)))} 2>&1"
    # An unescaped % ends the command in a crontab line.
    return line.replace("%", "\\%") + f" {job.cron_mark}"


def _crontab_lines(run: Runner) -> list[str] | None:
    """Current crontab lines; empty when the user has none, None when it cannot be read."""
    listed = run(["crontab", "-l"])
    if listed.returncode == 0:
        return listed.stdout.splitlines()
    return [] if "no crontab" in (listed.stderr or "").lower() else None


def _install_cron(run: Runner, job: Job = NOTIFY) -> list[str]:
    lines = _crontab_lines(run)
    if lines is None:
        return ["could not read the crontab - nothing installed"]
    kept = [line for line in lines if not _cron_ours(line, job)]
    wanted = kept + [_cron_line(job)]
    if wanted == lines:
        return ["crontab line already current"]
    written = run(["crontab", "-"], input="\n".join(wanted) + "\n")
    if written.returncode != 0:
        return [f"writing the crontab failed: {(written.stderr or '').strip()}"]
    return [f"installed crontab line ({_cadence(job)})"]


def _cron_ours(line: str, job: Job) -> bool:
    return job.cron_mark in line


def _remove_cron(run: Runner, job: Job = NOTIFY) -> list[str]:
    lines = _crontab_lines(run)
    if not lines:
        return []
    kept = [line for line in lines if not _cron_ours(line, job)]
    if kept == lines:
        return []
    written = run(["crontab", "-"], input="\n".join(kept) + "\n" if kept else "")
    if written.returncode != 0:
        return [f"removing the crontab line failed: {(written.stderr or '').strip()}"]
    return ["removed crontab line"]


def _crew_dir() -> Path:
    return _state_dir() / "crew"


def _entries_file() -> Path:
    return _crew_dir() / "os-entries.json"


def _write_private(path: Path, data: dict) -> None:
    """Declared files are read only when the user alone can write them, so write them 0600."""
    _crew_dir().mkdir(parents=True, exist_ok=True)
    os.chmod(_crew_dir(), 0o700)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        handle.write(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)


def _write_settings_mode(mode: str) -> list[str]:
    """Set the mode in dispatcher.json. A file the dispatcher would refuse is replaced, never copied into a trusted one."""
    path = _crew_dir() / "dispatcher.json"
    try:
        info = path.stat()
        settings = json.loads(path.read_text()) if info.st_uid == os.getuid() and not info.st_mode & 0o077 else None
    except FileNotFoundError:
        settings = {}
    except (OSError, ValueError):
        settings = None
    changes = []
    if not isinstance(settings, dict):
        changes.append(f"{path} was not owned by you with mode 0600, or did not parse - replaced with the mode alone")
        settings = {}
    settings["mode"] = mode
    _write_private(path, settings)
    return changes


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def entries(
    home: Path, system: str, run: Runner = _run, which: Callable[[str], str | None] = shutil.which, jobs: tuple[Job, ...] = ()
) -> list[dict]:
    """Where each job now lives in the OS scheduler, with a hash or the line to compare against later."""
    found: list[dict] = []
    cron = _crontab_lines(run) if system == "Linux" and which("crontab") else []
    for job in jobs:
        candidates = [_plist_path(home, job)] if system == "Darwin" else [_systemd_dir(home) / name for name in _units(job)]
        on_disk = [path for path in candidates if path.exists()]
        for path in on_disk:
            scheduler = "launchd" if system == "Darwin" else "systemd"
            found.append({"job": job.name, "scheduler": scheduler, "path": str(path), "sha256": _sha(path.read_bytes())})
        if not on_disk:
            for line in cron or []:
                if _cron_ours(line, job):
                    found.append({"job": job.name, "scheduler": "cron", "line": line})
    return found


def _write_entries(mode: str, found: list[dict]) -> None:
    _write_private(_entries_file(), {"mode": mode, "entries": found})


def diff(
    home: Path,
    system: str,
    run: Runner = _run,
    which: Callable[[str], str | None] = shutil.which,
    commands: list[list[str]] | None = None,
) -> dict:
    """Compare the OS scheduler with os-entries.json: missing, changed, unmanaged, and jobs that run in both places."""
    try:
        declared = json.loads(_entries_file().read_text())
    except FileNotFoundError:
        declared = {"mode": None, "entries": []}
    recorded = declared.get("entries") or []
    report: dict = {"mode": declared.get("mode"), "missing": [], "changed": [], "unmanaged": [], "both": []}
    cron = (_crontab_lines(run) or []) if which("crontab") else []
    for entry in recorded:
        if entry["scheduler"] == "cron":
            job = next((job for job in ALL_JOBS if job.name == entry["job"]), None)
            current = [line for line in cron if job and _cron_ours(line, job)]
            if not current:
                report["missing"].append(entry)
            elif entry["line"] not in current:
                report["changed"].append({**entry, "now": current[0]})
            continue
        path = Path(entry["path"])
        if not path.exists():
            report["missing"].append(entry)
        elif _sha(path.read_bytes()) != entry["sha256"]:
            report["changed"].append(entry)
    known_paths = {entry.get("path") for entry in recorded}
    known_jobs = {entry["job"] for entry in recorded if entry["scheduler"] == "cron"}
    ours: list[tuple[str, str]] = []
    agents = home / "Library" / "LaunchAgents"
    if agents.is_dir():
        ours += [("launchd", str(path)) for path in sorted(agents.glob("agent-workbench.*.plist"))]
    units = _systemd_dir(home)
    if units.is_dir():
        ours += [("systemd", str(path)) for path in sorted(units.glob("agent-workbench-*"))]
    for scheduler, path in ours:
        if path not in known_paths:
            report["unmanaged"].append({"scheduler": scheduler, "path": path})
    for line in cron:
        job = next((job for job in ALL_JOBS if _cron_ours(line, job)), None)
        if (job and job.name not in known_jobs) or (not job and "run_cli.py" in line):
            report["unmanaged"].append({"scheduler": "cron", "line": line})
    if report["mode"]:
        if any(NOTIFY.name in (item.get("path") or item.get("line") or "") for item in report["unmanaged"]):
            report["both"].append({"job": NOTIFY.name, "detail": "runs from the OS scheduler and as the dispatcher's upkeep cue"})
        for argv in commands or []:
            text = " ".join(argv)
            for line in cron:
                if text and text in line:
                    report["both"].append({"job": text, "detail": f"a command cue and a crontab line: {line}"})
    return report


def apply(home: Path, system: str, run: Runner = _run, which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """Restore the declared mode's jobs and take out the notifier the dispatcher replaces; other entries are left alone."""
    try:
        mode = json.loads(_entries_file().read_text()).get("mode")
    except FileNotFoundError:
        return ["no os-entries.json - nothing declared, nothing applied"]
    if mode not in MODE_JOBS:
        return [f"os-entries.json names an unknown mode {mode!r} - nothing applied"]
    return install_cues(home, system, mode, run, which)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--remove", action="store_true", help="remove every job this script installs")
    parser.add_argument("--cues", choices=sorted(MODE_JOBS), help="install the cue dispatcher for this mode")
    args = parser.parse_args(argv)
    if args.remove:
        changes = remove_all(Path.home(), platform.system()) or ["no workbench scheduler job installed - nothing to remove"]
    elif args.cues:
        changes = install_cues(Path.home(), platform.system(), args.cues)
    else:
        changes = install(Path.home(), platform.system())
    for change in changes:
        print(change)
    return 0


if __name__ == "__main__":
    sys.exit(main())
