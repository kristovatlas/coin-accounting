"""The app's version (PLAN §8, THREAT_MODEL T-503, T-507), which every report embeds.

The project isn't installed as a package (`[tool.uv] package = false`), so there is no package metadata
to read it from: this constant is the one place the code holds it, and a test pins it to
`pyproject.toml`'s `version`.
"""

from __future__ import annotations

from typing import Final

APP_VERSION: Final = "1.0.0rc1"

__all__ = ["APP_VERSION"]
