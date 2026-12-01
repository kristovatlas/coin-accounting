"""Where the tests find the repository's own files (pyproject.toml, PLAN.md, docs/).

By walking up, not by a fixed depth: mutation runs copy `backend/tests/` into `backend/mutants/`
(`make mutation`, backend/setup.cfg), one directory deeper, where a fixed `parents[n]` would land
inside `backend/`.
"""

from __future__ import annotations

from pathlib import Path


def repo_root() -> Path:
    """The nearest directory above this file that holds `PLAN.md` and `pyproject.toml`."""
    for parent in Path(__file__).resolve().parents:
        if (parent / "PLAN.md").is_file() and (parent / "pyproject.toml").is_file():
            return parent
    raise FileNotFoundError("no repository root (PLAN.md and pyproject.toml) above the tests")
