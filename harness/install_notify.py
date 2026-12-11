#!/usr/bin/env python3
"""Install or remove the opt-in job that shows a desktop notification when a reminder falls due.

Every 5 minutes the job runs `run_cli.py notify-due`, which notifies each due
reminder once. macOS gets a launchd agent; Linux a systemd user timer, or a
crontab line where systemd is absent. setup.sh runs this only with --notify,
and uninstall.sh runs --remove. Stdlib only.

Usage:
    python3 install_notify.py            # install or refresh the job
    python3 install_notify.py --remove   # remove it
"""
from __future__ import annotations

import argparse
import os
import platform
import plistlib
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Callable

WORKBENCH = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKBENCH))

from agent_workbench.config import WORKBENCH_HOME  # noqa: E402

LABEL = "agent-workbench.notify-due"
UNIT = "agent-workbench-notify-due"
INTERVAL_SECONDS = 300
CRON_MARK = "# agent-workbench notify-due"
# The job runs outside the shell profile, so a custom state dir has to travel with it.
PASSED_ENV = ("AGENT_WORKBENCH_STATE_DIR",)

Runner = Callable[..., subprocess.CompletedProcess]


def _run(args: list[str], input: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(args, input=input, capture_output=True, text=True, timeout=30, check=False)


def _command() -> list[str]:
    return [sys.executable, str(WORKBENCH / "run_cli.py"), "notify-due"]


def _env() -> dict[str, str]:
    return {name: os.environ[name] for name in PASSED_ENV if os.environ.get(name)}


def _log_path() -> Path:
    return Path(os.environ.get("AGENT_WORKBENCH_STATE_DIR") or WORKBENCH_HOME).expanduser() / "notify-due.log"


def install(home: Path, system: str, run: Runner = _run, which: Callable[[str], str | None] = shutil.which) -> list[str]:
    if system == "Darwin":
        return _install_launchd(home, run)
    if system == "Linux":
        if which("systemctl") and run(["systemctl", "--user", "show-environment"]).returncode == 0:
            return _install_systemd(home, run)
        if which("crontab"):
            return _install_cron(run)
        return ["no scheduler found (neither systemd user units nor crontab) - nothing installed"]
    return [f"desktop notifications are not supported on {system} - nothing installed"]


def remove(home: Path, system: str, run: Runner = _run, which: Callable[[str], str | None] = shutil.which) -> list[str]:
    if system == "Darwin":
        return _remove_launchd(home, run)
    if system == "Linux":
        changes = _remove_systemd(home, run)
        if which("crontab"):
            changes += _remove_cron(run)
        return changes
    return []


def _plist_path(home: Path) -> Path:
    return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _install_launchd(home: Path, run: Runner) -> list[str]:
    log = str(_log_path())
    spec: dict = {
        "Label": LABEL,
        "ProgramArguments": _command(),
        "StartInterval": INTERVAL_SECONDS,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    if _env():
        spec["EnvironmentVariables"] = _env()
    path = _plist_path(home)
    data = plistlib.dumps(spec)
    if path.exists() and path.read_bytes() == data:
        return [f"launchd agent already current at {path}"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    domain = f"gui/{os.getuid()}"
    # A loaded older copy has to go first, or bootstrap refuses the label.
    run(["launchctl", "bootout", f"{domain}/{LABEL}"])
    loaded = run(["launchctl", "bootstrap", domain, str(path)])
    if loaded.returncode != 0:
        return [f"wrote {path}, but launchctl bootstrap failed: {(loaded.stderr or '').strip()}"]
    return [f"installed launchd agent {path} (every {INTERVAL_SECONDS // 60} minutes)"]


def _remove_launchd(home: Path, run: Runner) -> list[str]:
    path = _plist_path(home)
    if not path.exists():
        return []
    run(["launchctl", "bootout", f"gui/{os.getuid()}/{LABEL}"])
    path.unlink()
    return [f"removed launchd agent {path}"]


def _systemd_dir(home: Path) -> Path:
    config_home = os.environ.get("XDG_CONFIG_HOME")
    return (Path(config_home) if config_home else home / ".config") / "systemd" / "user"


def _systemd_quote(value: str) -> str:
    # systemd expands % specifiers even inside quotes.
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _install_systemd(home: Path, run: Runner) -> list[str]:
    unit_dir = _systemd_dir(home)
    unit_dir.mkdir(parents=True, exist_ok=True)
    env_lines = "".join(f"Environment={_systemd_quote(f'{k}={v}')}\n" for k, v in _env().items())
    (unit_dir / f"{UNIT}.service").write_text(
        "[Unit]\nDescription=agent-workbench: notify reminders that fell due\n\n"
        f"[Service]\nType=oneshot\n{env_lines}ExecStart={' '.join(_systemd_quote(arg) for arg in _command())}\n"
    )
    (unit_dir / f"{UNIT}.timer").write_text(
        "[Unit]\nDescription=agent-workbench: check reminders every few minutes\n\n"
        f"[Timer]\nOnBootSec=2min\nOnUnitActiveSec={INTERVAL_SECONDS}s\n\n[Install]\nWantedBy=timers.target\n"
    )
    run(["systemctl", "--user", "daemon-reload"])
    enabled = run(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"])
    if enabled.returncode != 0:
        return [f"wrote units in {unit_dir}, but enabling the timer failed: {(enabled.stderr or '').strip()}"]
    return [f"installed systemd user timer {UNIT}.timer (every {INTERVAL_SECONDS // 60} minutes)"]


def _remove_systemd(home: Path, run: Runner) -> list[str]:
    unit_dir = _systemd_dir(home)
    units = [unit_dir / f"{UNIT}.timer", unit_dir / f"{UNIT}.service"]
    if not any(unit.exists() for unit in units):
        return []
    run(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"])
    for unit in units:
        if unit.exists():
            unit.unlink()
    run(["systemctl", "--user", "daemon-reload"])
    return [f"removed systemd user timer {UNIT}.timer"]


def _cron_line() -> str:
    env = " ".join(f"{k}={shlex.quote(v)}" for k, v in _env().items())
    command = " ".join(shlex.quote(arg) for arg in _command())
    line = f"*/{INTERVAL_SECONDS // 60} * * * * {env + ' ' if env else ''}{command} >>{shlex.quote(str(_log_path()))} 2>&1"
    # An unescaped % ends the command in a crontab line.
    return line.replace("%", "\\%") + f" {CRON_MARK}"


def _crontab_lines(run: Runner) -> list[str] | None:
    """Current crontab lines; empty when the user has none, None when it cannot be read."""
    listed = run(["crontab", "-l"])
    if listed.returncode == 0:
        return listed.stdout.splitlines()
    return [] if "no crontab" in (listed.stderr or "").lower() else None


def _install_cron(run: Runner) -> list[str]:
    lines = _crontab_lines(run)
    if lines is None:
        return ["could not read the crontab - nothing installed"]
    kept = [line for line in lines if CRON_MARK not in line]
    wanted = kept + [_cron_line()]
    if wanted == lines:
        return ["crontab line already current"]
    written = run(["crontab", "-"], input="\n".join(wanted) + "\n")
    if written.returncode != 0:
        return [f"writing the crontab failed: {(written.stderr or '').strip()}"]
    return [f"installed crontab line (every {INTERVAL_SECONDS // 60} minutes)"]


def _remove_cron(run: Runner) -> list[str]:
    lines = _crontab_lines(run)
    if not lines:
        return []
    kept = [line for line in lines if CRON_MARK not in line]
    if kept == lines:
        return []
    written = run(["crontab", "-"], input="\n".join(kept) + "\n" if kept else "")
    if written.returncode != 0:
        return [f"removing the crontab line failed: {(written.stderr or '').strip()}"]
    return ["removed crontab line"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--remove", action="store_true", help="remove the job")
    args = parser.parse_args(argv)
    action = remove if args.remove else install
    for change in action(Path.home(), platform.system()) or ["no reminder notification job installed - nothing to remove"]:
        print(change)
    return 0


if __name__ == "__main__":
    sys.exit(main())
