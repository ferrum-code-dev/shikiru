"""The private cache directory that holds the temporary projects of end-to-end tests."""

from __future__ import annotations

from pathlib import Path

E2E_PROJECTS_PARENT = Path.home() / ".cache" / "shikiru-e2e"
