"""Refuses state databases outside the directories a test owns."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shikiru.store.database import Database

if TYPE_CHECKING:
    from collections.abc import Iterable
    from pathlib import Path

    import pytest

_OUTSIDE_MESSAGE = "a test may open only state databases under its temporary directories: {path}"


def confine_state_databases(monkeypatch: pytest.MonkeyPatch, roots: Iterable[Path]) -> None:
    """Make `Database` refuse any path not inside one of `roots`, before it creates anything."""
    allowed = tuple(root.resolve() for root in roots)
    original_init = Database.__init__

    def confined_init(self: Database, path: Path, **options: bool) -> None:
        if not any(path.resolve().is_relative_to(root) for root in allowed):
            message = _OUTSIDE_MESSAGE.format(path=path)
            raise RuntimeError(message)
        original_init(self, path, **options)

    monkeypatch.setattr(Database, "__init__", confined_init)
