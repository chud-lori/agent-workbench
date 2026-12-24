"""Points a session at the installed principles pack, whose skills load only from a slash command."""

from __future__ import annotations

import json
from pathlib import Path

from .config import WorkbenchConfig, default_config

PACK_PREFIX = "pstack@"
MODE_SKILL = Path("skills") / "poteto-mode" / "SKILL.md"


def mode_skill(claude_home: Path) -> Path | None:
    """The operating-mode SKILL.md of an installed, enabled principles pack, or None."""
    try:
        plugins = json.loads((claude_home / "plugins" / "installed_plugins.json").read_text(encoding="utf-8"))["plugins"]
        enabled = json.loads((claude_home / "settings.json").read_text(encoding="utf-8")).get("enabledPlugins", {})
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None
    for key, installs in plugins.items():
        if not key.startswith(PACK_PREFIX) or enabled.get(key) is False:
            continue
        for install in installs if isinstance(installs, list) else []:
            path = Path(str(install.get("installPath", ""))) / MODE_SKILL
            if install.get("installPath") and path.is_file():
                return path
    return None


def session_brief(payload: str, config: WorkbenchConfig | None = None) -> str:
    """The SessionStart line naming the pack's operating mode; empty on resume or when the pack is absent."""
    try:
        source = json.loads(payload).get("source")
    except (ValueError, AttributeError):
        source = None
    if source == "resume":
        return ""
    path = mode_skill((config or default_config()).claude_home)
    if path is None:
        return ""
    return (
        f"Engineering principles pack installed. Read {path} now and work by it this session; "
        "before applying a principle, read its own SKILL.md in full from the skills folder beside it."
    )
