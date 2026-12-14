"""One self-contained HTML export of the brain graph, and the page assets the bench serves it with."""

from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from typing import Any

from . import graph
from .config import WorkbenchConfig

WEB_DIR = Path(__file__).resolve().parent / "web"
VENDOR_SCRIPT = "vendor/force-graph.min.js"
# force-graph injects two <style> elements at load, empty first and then filled; these
# hashes (the empty string, then each stylesheet) let CSP allow exactly those.
VENDOR_STYLE_HASHES = (
    "'sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU='",
    "'sha256-jtRRMYY2VbEXuBKbHvqM1/fPT8vazFrEooXdvwUK4y8='",
    "'sha256-9xjtvxMT1ApHlgn9ohbh2FNfvK5Tqtzy94BjfXBeMSY='",
)


def export_html(config: WorkbenchConfig, out: str, redact: bool = True) -> dict[str, Any]:
    """One HTML file with the page, the renderer and every note inlined; it opens offline.

    Secrets the redactor recognises are masked unless `redact` is False.
    """
    if not config.brain_path.exists():
        return {"error": f"no brain at {config.brain_path}"}
    conn = graph.connect_readonly(config.brain_path)
    try:
        data = graph.build(conn, include_resolved=True, include_superseded=True, with_content=True)
    finally:
        conn.close()
    if redact:
        graph.redact_text(data)
    css = (WEB_DIR / "app.css").read_text(encoding="utf-8")
    scripts = [(WEB_DIR / name).read_text(encoding="utf-8") for name in (VENDOR_SCRIPT, "app.js")]
    for text, tag in ((css, "</style"), *((script, "</script") for script in scripts)):
        if tag in text.lower():
            raise ValueError(f"an inlined asset contains {tag!r} and would close its own element")
    csp = (
        "default-src 'none'; "
        f"script-src {' '.join(_hash(text) for text in scripts)}; "
        f"style-src {_hash(css)} {' '.join(VENDOR_STYLE_HASHES)}; "
        "img-src data:; base-uri 'none'; form-action 'none'"
    )
    head = (
        f'<meta http-equiv="Content-Security-Policy" content="{csp}">\n'
        f"<style>{css}</style>"
    )
    body = (
        f'<script type="application/json" id="graph-data">{embed_json(data)}</script>\n'
        + "\n".join(f"<script>{text}</script>" for text in scripts)
    )
    page = _page(head, body)
    target = Path(out).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(page, encoding="utf-8")
    return {"path": str(target), "notes": len(data["nodes"]), "edges": len(data["edges"])}


def embed_json(data: Any) -> str:
    """JSON safe inside a <script> element: no '<', '>' or '&' can close it or open a comment."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    for raw, escaped in (("<", "\\u003c"), (">", "\\u003e"), ("&", "\\u0026"), ("\u2028", "\\u2028"), ("\u2029", "\\u2029")):
        text = text.replace(raw, escaped)
    return text


def _page(head: str, body: str) -> str:
    template = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    return template.replace("<!--head-->", head).replace("<!--scripts-->", body)


def _hash(text: str) -> str:
    return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode() + "'"
