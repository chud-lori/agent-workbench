"""Per-model prompting guidance from harness/model-guidance/, rendered for the hooks and for headless runs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from .config import CLAUDE_HOME, CLONE_ROOT, WorkbenchConfig, default_config


GUIDANCE_DIR = CLONE_ROOT / "harness" / "model-guidance"
SECTIONS = ("all", "interactive", "unattended", "lead", "member", "subagent")
FRONTMATTER_KEYS = ("models", "aliases", "source", "fetched", "source_sha256")
MAX_BULLETS = 6
# Chars of rendered text, header included.
BUDGETS = {"interactive": 900, "subagent": 400, "unattended": 2000}
STALE_DAYS = 30
SEEN_DAYS = 7
# A dispatcher that passes unattended_guidance() through --append-system-prompt sets this to 1,
# so the SessionStart hook does not add the interactive block on top.
UNATTENDED_ENV = "AGENT_WORKBENCH_UNATTENDED"
# lead or member, set in the launch environment of a crew session.
ROLE_ENV = "AGENT_WORKBENCH_ROLE"

_ANCHOR = re.compile(r"\s*\[§([a-z0-9]+(?:-[a-z0-9]+)*)\]$")
_SUFFIX = re.compile(r"(\[[^\]]*\]|-\d{8})$")
_VERSION = re.compile(r"(-\d+)+$")


def load(path: Path) -> dict[str, Any]:
    """Frontmatter and sections of one guidance file; bullets keep their anchors."""
    text = path.read_text(encoding="utf-8")
    meta: dict[str, Any] = {}
    sections: dict[str, list[str]] = {}
    body = text
    if text.startswith("---\n"):
        head, _, body = text[4:].partition("\n---\n")
        for line in head.splitlines():
            key, sep, value = line.partition(":")
            if not sep:
                continue
            value = value.strip()
            if value.startswith("["):
                meta[key.strip()] = [item.strip() for item in value.strip("[]").split(",") if item.strip()]
            else:
                meta[key.strip()] = value
    current = None
    for line in body.splitlines():
        if line.startswith("## "):
            current = line[3:].strip()
            sections.setdefault(current, [])
        elif current and line.startswith("- "):
            sections[current].append(line[2:].strip())
        elif current and line.startswith("  ") and sections[current]:
            sections[current][-1] += " " + line.strip()
    return {"path": path, "stem": path.stem, "meta": meta, "sections": sections}


def guidance_files(directory: Path | None = None) -> list[dict[str, Any]]:
    return [load(path) for path in sorted((directory or GUIDANCE_DIR).glob("claude-*.md"))]


def lookup(model: str | None, directory: Path | None = None) -> dict[str, Any] | None:
    """The file for a model id: exact id or alias, then the id without its suffix, then its family. Never a guess."""
    if not model:
        return None
    files = guidance_files(directory)
    names = {}
    for guide in files:
        for name in [guide["stem"], *guide["meta"].get("models", []), *guide["meta"].get("aliases", [])]:
            names.setdefault(name.lower(), guide)
    model = model.strip().lower()
    bare = _SUFFIX.sub("", model)
    for candidate in (model, bare, _VERSION.sub("", bare)):
        if candidate in names:
            return names[candidate]
    return None


def render(guide: dict[str, Any], sections: tuple[str, ...]) -> str:
    bullets = [_ANCHOR.sub("", bullet) for name in sections for bullet in guide["sections"].get(name, [])]
    if not bullets:
        return ""
    return "\n".join([f"Prompting guidance for {guide['stem']} (Anthropic's guide for this model):", *(f"- {b}" for b in bullets)])


def interactive_guidance(model: str | None, role: str | None = None, directory: Path | None = None) -> str:
    """The SessionStart block: all + interactive, plus lead or member inside a crew."""
    guide = lookup(model, directory)
    extra = (role,) if role in ("lead", "member") else ()
    return render(guide, ("all", "interactive", *extra)) if guide else ""


def subagent_guidance(model: str | None, directory: Path | None = None) -> str:
    guide = lookup(model, directory)
    return render(guide, ("subagent",)) if guide else ""


def unattended_guidance(model: str | None, directory: Path | None = None) -> str:
    """Text for `claude -p --append-system-prompt`; empty for a model with no file.

    The caller also sets UNATTENDED_ENV=1 in the run's environment, so the hook does not send a second copy.
    """
    guide = lookup(model, directory)
    return render(guide, ("all", "unattended")) if guide else ""


def rendered_sizes(guide: dict[str, Any]) -> dict[str, int]:
    """The largest rendering of each budgeted block for one file."""
    return {
        "interactive": max(len(render(guide, ("all", "interactive", *role))) for role in ((), ("lead",), ("member",))),
        "subagent": len(render(guide, ("subagent",))),
        "unattended": len(render(guide, ("all", "unattended"))),
    }


def validate(directory: Path | None = None) -> list[str]:
    """Problems with the guidance files: frontmatter, sections, anchors and budgets."""
    problems = []
    files = guidance_files(directory)
    if not files:
        problems.append("no claude-*.md guidance files")
    claimed: dict[str, str] = {}
    for guide in files:
        name, meta, sections = guide["path"].name, guide["meta"], guide["sections"]
        problems += [f"{name}: frontmatter lacks {key}" for key in FRONTMATTER_KEYS if not meta.get(key)]
        if not str(meta.get("source", "")).startswith("https://platform.claude.com/docs/"):
            problems.append(f"{name}: source is not an Anthropic docs page")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(meta.get("fetched", ""))):
            problems.append(f"{name}: fetched is not YYYY-MM-DD")
        if not re.fullmatch(r"[0-9a-f]{64}", str(meta.get("source_sha256", ""))):
            problems.append(f"{name}: source_sha256 is not a sha256 hex digest")
        for model in [*meta.get("models", []), *meta.get("aliases", [])]:
            if claimed.setdefault(model.lower(), name) != name:
                problems.append(f"{name}: {model} is also claimed by {claimed[model.lower()]}")
        problems += [f"{name}: unknown section {section}" for section in sections if section not in SECTIONS]
        problems += [f"{name}: no ## {section} section" for section in SECTIONS if section not in sections]
        for section in ("all", "subagent"):
            if section in sections and not sections[section]:
                problems.append(f"{name}: ## {section} has no bullets")
        for section, bullets in sections.items():
            if len(bullets) > MAX_BULLETS:
                problems.append(f"{name}: ## {section} has {len(bullets)} bullets, over {MAX_BULLETS}")
            problems += [f"{name}: ## {section} bullet has no [§anchor]: {b[:60]}" for b in bullets if not _ANCHOR.search(b)]
        for block, size in rendered_sizes(guide).items():
            if size > BUDGETS[block]:
                problems.append(f"{name}: {block} block is {size} chars, over {BUDGETS[block]}")
    return problems


def source_check(model: str, page_text: str, directory: Path | None = None) -> dict[str, Any]:
    """Compare a freshly fetched source page with a guidance file: hash, and anchors the page no longer has."""
    guide = lookup(model, directory)
    if not guide:
        return {"error": f"no guidance file for {model}"}
    digest = hashlib.sha256(page_text.encode("utf-8")).hexdigest()
    anchors = {match.group(1) for name in SECTIONS for b in guide["sections"].get(name, []) if (match := _ANCHOR.search(b))}
    known = {_slug(line.lstrip("#")) for line in page_text.splitlines() if line.startswith("#")}
    known |= set(re.findall(r"#([a-z0-9-]+)\)", page_text))
    return {
        "file": guide["path"].name,
        "changed": digest != guide["meta"].get("source_sha256"),
        "sha256": digest,
        "missing_anchors": sorted(anchors - known),
    }


def _slug(heading: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", heading.strip().lower()).strip("-")


def guidance_status(config: WorkbenchConfig | None = None, directory: Path | None = None, now: float | None = None) -> dict[str, Any]:
    """Offline: files fetched over STALE_DAYS ago, and models seen in the last SEEN_DAYS with no file."""
    config = config or default_config()
    now = time.time() if now is None else now
    stale = []
    for guide in guidance_files(directory):
        try:
            fetched = time.mktime(time.strptime(str(guide["meta"].get("fetched")), "%Y-%m-%d"))
        except ValueError:
            stale.append(guide["path"].name)
            continue
        if now - fetched > STALE_DAYS * 86400:
            stale.append(guide["path"].name)
    unmatched = sorted(model for model in _models_seen(config, now) if not lookup(model, directory))
    return {"stale": stale, "models_without_guidance": unmatched}


def _models_seen(config: WorkbenchConfig, now: float) -> set[str]:
    from .ledger import STAMP, ledger_path
    from .prompt_recall import session_models

    seen = set(session_models(config).values())
    path = ledger_path(config)
    if not path.exists():
        return seen
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
    try:
        columns = {row[1] for row in conn.execute("pragma table_info(sessions)")}
        if "model" in columns:
            since = time.strftime(STAMP, time.gmtime(now - SEEN_DAYS * 86400))
            seen |= {row[0] for row in conn.execute("select model from sessions where model is not null and started_at >= ?", (since,))}
    finally:
        conn.close()
    return seen


def agent_file_model(agent_type: str, cwd: str | None = None) -> str:
    """The model: line of the agent file whose name: is agent_type, project agents first."""
    directories = ([Path(cwd) / ".claude" / "agents"] if cwd else []) + [CLAUDE_HOME / "agents"]
    for directory in directories:
        try:
            paths = sorted(directory.glob("*.md"))
        except OSError:
            continue
        for path in paths:
            try:
                head = path.read_text(encoding="utf-8").split("\n---", 1)[0]
            except (OSError, UnicodeDecodeError):
                continue
            fields = dict(line.partition(":")[::2] for line in head.splitlines() if ":" in line)
            if fields.get("name", "").strip() == agent_type:
                return fields.get("model", "").strip()
    return ""


def hook_brief(payload_text: str, config: WorkbenchConfig | None = None, unattended: bool = False) -> str:
    """The guidance block a SessionStart or PostModelSwitch payload calls for, recording the session's model."""
    from .prompt_recall import record_session_model, session_models

    config = config or default_config()
    try:
        payload = json.loads(payload_text)
    except ValueError:
        return ""
    if not isinstance(payload, dict) or not isinstance(payload.get("session_id"), str):
        return ""
    session_id = payload["session_id"]
    recorded = session_models(config).get(session_id, "")
    role = os.environ.get(ROLE_ENV)
    event = payload.get("hook_event_name")
    if event == "PostModelSwitch":
        model = payload.get("to_model")
        if not isinstance(model, str) or not model or model == recorded:
            return ""
        record_session_model(session_id, model, config)
        # A resumed transcript already holds the block for the model it restores.
        if unattended or payload.get("source") == "resume":
            return ""
        return interactive_guidance(model, role)
    if event != "SessionStart":
        return ""
    model = payload.get("model") if isinstance(payload.get("model"), str) else ""
    if model and model != recorded:
        record_session_model(session_id, model, config)
    # A resumed or forked transcript already holds the block it was given.
    if unattended or payload.get("source") not in ("startup", "compact", "clear"):
        return ""
    return interactive_guidance(model or recorded, role)
