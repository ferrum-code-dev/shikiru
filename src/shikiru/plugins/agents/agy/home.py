"""Antigravity CLI's local conversation data directory."""

from __future__ import annotations

import os
from pathlib import Path

GEMINI_HOME_ENV_VAR = "GEMINI_HOME"
_ANTIGRAVITY_CLI_HOME = Path(".gemini") / "antigravity-cli"


def agy_home() -> Path:
    """Return the Antigravity CLI home used for session transcript discovery."""
    configured = os.environ.get(GEMINI_HOME_ENV_VAR)
    return Path(configured) if configured else Path.home() / _ANTIGRAVITY_CLI_HOME
