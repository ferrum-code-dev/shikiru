"""Environment variables that a fake CLI run must not inherit from the test process."""

from __future__ import annotations

_FAKE_CLI_PREFIX = "SHIKIRU_FAKE_"
_TASK_VARIABLES = frozenset({"SHIKIRU_TASK", "SHIKIRU_PROJECT", "SHIKIRU_SLOT"})


def is_fake_cli_variable(name: str) -> bool:
    """Return whether `name` is a fake-CLI or task variable that tests isolate."""
    return name.startswith(_FAKE_CLI_PREFIX) or name in _TASK_VARIABLES
