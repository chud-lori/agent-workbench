"""Secret shapes and the redactor, imported by scanners and by the guard hook; imports only re, so the hook stays fast."""

from __future__ import annotations

import re

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("MongoDB URI with credentials", re.compile(r"mongodb(?:\+srv)?://(?P<secret>[^:\s/]+:[^@\s]+)@", re.I)),
    ("AWS access key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "Private key block",
        re.compile(
            r"-----BEGIN (?:RSA |EC |OPENSSH |)PRIVATE KEY-----"
            r"(?:[\s\S]*?-----END (?:RSA |EC |OPENSSH |)PRIVATE KEY-----|[\s\S]*\Z)"
        ),
    ),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b")),
    (
        "Generic API token assignment",
        re.compile(r"(?i)\b(api[_-]?key|secret|token|password)\b\s*[:=]\s*['\"](?P<secret>[^'\"]{12,})['\"]"),
    ),
]
# Broader shapes for masking text the bench shows and guard events store. Doctor does not scan
# with them: a placeholder such as API_KEY=xyz in a .env.example would be a false critical finding.
REDACT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    *SECRET_PATTERNS,
    ("AWS temporary access key", re.compile(r"\bASIA[0-9A-Z]{16}\b")),
    ("Slack token, short form", re.compile(r"\bxox[abposr]-[0-9]{6,}-[0-9A-Za-z-]{6,}")),
    ("Bearer token", re.compile(r"(?i)\bbearer\s+(?P<secret>[A-Za-z0-9._~+/=-]{16,})")),
    ("Authorization header", re.compile(r"(?i)\bauthorization\s*:\s*(?:basic|digest|token|bearer)\s+(?P<secret>[^\s'\"]+)")),
    ("Cookie header", re.compile(r"(?i)\b(?:set-)?cookie\s*:\s*(?P<secret>[^'\"\n]+)")),
    ("URL with a password", re.compile(r"(?i)\b(?!mongodb)[a-z][a-z0-9+.-]*://(?P<secret>[^\s/?#@:]+:[^\s/?#@]+)@")),
    ("URL with a token as user", re.compile(r"(?i)\b[a-z][a-z0-9+.-]*://(?P<secret>[A-Za-z0-9_-]{20,})@")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})\b")),
    ("sk- API key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("JSON Web Token", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")),
    (
        "Secret in a KEY=value line",
        re.compile(
            r"(?i)\b[A-Z0-9_.-]*(?:SECRET|TOKEN|PASS|PWD|KEY|AUTH|CREDENTIAL)[A-Z0-9_.-]*="
            r"['\"]?(?P<secret>(?![0-9]+\b)[^\s'\"]+)"
        ),
    ),
    (
        "Secret in a command-line flag",
        re.compile(r"(?i)--(?:password|passwd|pass|token|secret|api-key|apikey)\s+['\"]?(?P<secret>[^\s'\"]+)"),
    ),
    ("Password after -p", re.compile(r"\b(?:mysql\w*|mariadb\w*|sshpass)\b[^|;&\n]*?\s-p\s*(?P<secret>[^\s'\"-][^\s'\"]*)")),
    ("Password after -u user:", re.compile(r"(?:\s|^)(?:-u|--user)[\s=]+['\"]?[^\s:'\"]*:(?P<secret>[^\s'\"]+)")),
]
REDACTED = "[redacted]"


def redact(text: str) -> str:
    """Mask every REDACT_PATTERNS match; a pattern with a `secret` group keeps the text around it."""
    for _label, pattern in REDACT_PATTERNS:
        text = pattern.sub(_mask, text)
    return text


def _mask(match: re.Match[str]) -> str:
    if "secret" not in match.re.groupindex or match.group("secret") is None:
        return REDACTED
    start, end = (offset - match.start() for offset in match.span("secret"))
    return match.group(0)[:start] + REDACTED + match.group(0)[end:]
