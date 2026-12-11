#!/usr/bin/env python3
"""Check the model guidance files: frontmatter, sections, a [§anchor] on every bullet, and the injection budgets.

    python3 harness/model-guidance/validate.py

Exit 0 when every file holds up, 1 with one problem per line otherwise. Stdlib only.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from agent_workbench.model_guidance import validate  # noqa: E402


def main() -> int:
    problems = validate(Path(__file__).resolve().parent)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
