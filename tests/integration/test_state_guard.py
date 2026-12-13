"""The suite cannot open a state database outside its temporary directories, even in a child."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from shikiru.errors import InvariantError
from shikiru.process import SubprocessRunner
from shikiru.store.database import Database
from tests.support.waiting import MEDIUM_WAIT_SECONDS

REFUSAL_TEXT = "temporary directories"
OPEN_DATABASE_SCRIPT = (
    "import sys\n"
    "from pathlib import Path\n"
    "from shikiru.store.database import Database\n"
    "Database(Path(sys.argv[1])).connect_and_migrate()\n"
)
PYTHON_ISOLATED_FLAG = "-P"
SCRIPT_FLAG = "-c"


def _outside_the_temporary_directories() -> Path:
    return Path(__file__).resolve().parents[2] / ".shikiru" / "state.db"


def test_a_state_database_outside_the_temporary_directories_is_refused() -> None:
    outside = _outside_the_temporary_directories()

    with pytest.raises(InvariantError, match=REFUSAL_TEXT):
        Database(outside).connect_and_migrate()

    assert not outside.exists()


@pytest.mark.asyncio
async def test_a_child_process_is_refused_the_same_way() -> None:
    outside = _outside_the_temporary_directories()

    completed = await SubprocessRunner().run(
        (sys.executable, PYTHON_ISOLATED_FLAG, SCRIPT_FLAG, OPEN_DATABASE_SCRIPT, str(outside)),
        timeout=MEDIUM_WAIT_SECONDS,
    )

    assert completed.returncode != 0
    assert REFUSAL_TEXT in completed.stderr
    assert not outside.exists()
