"""The test suite cannot open a state database outside its temporary directories."""

from __future__ import annotations

from pathlib import Path

import pytest

from shikiru.store.database import Database


def test_a_state_database_outside_the_temporary_directories_is_refused() -> None:
    outside = Path(__file__).resolve().parents[2] / ".shikiru" / "state.db"

    with pytest.raises(RuntimeError, match="temporary directories"):
        Database(outside).connect_and_migrate()

    assert not outside.exists()
