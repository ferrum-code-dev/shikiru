"""Only the engine and `restart` migrate a state database; other entry points refuse old ones."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from shikiru.bootstrap import build_mcp_server
from shikiru.cli.app import app
from shikiru.clock import SystemClock
from shikiru.errors import DatabaseError
from shikiru.paths import state_db_path
from shikiru.store.database import Database
from shikiru.store.reader import StateReader
from tests.support.config import write_minimal_project
from tests.support.schema import KNOWN_SCHEMA_VERSION, database_at_schema, user_version

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

OLDER_SCHEMA_VERSION = KNOWN_SCHEMA_VERSION - 1
BACKUPS_DIR = "backups"


@pytest.fixture
def older_project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    write_minimal_project(root)
    database_at_schema(state_db_path(root), OLDER_SCHEMA_VERSION)
    return root


def _cli_refusal(*arguments: str) -> Callable[[Path], str]:
    def refuse(root: Path) -> str:
        result = CliRunner().invoke(app, ["--project", str(root), *arguments])
        assert result.exit_code != 0
        return " ".join(result.output.split())

    return refuse


def _mcp_refusal(root: Path) -> str:
    with pytest.raises(DatabaseError) as refused:
        build_mcp_server(root)
    return str(refused.value)


def _dashboard_refusal(root: Path) -> str:
    with pytest.raises(DatabaseError) as refused:
        StateReader(Database(state_db_path(root)), SystemClock())
    return str(refused.value)


@pytest.mark.parametrize(
    "refuse",
    [
        pytest.param(_cli_refusal("status"), id="cli-status"),
        pytest.param(_cli_refusal("submit", "Implement the plan"), id="cli-submit"),
        pytest.param(_cli_refusal("task"), id="cli-task"),
        pytest.param(_mcp_refusal, id="mcp"),
        pytest.param(_dashboard_refusal, id="dashboard"),
    ],
)
def test_an_older_database_is_refused_unchanged_with_a_restart_hint(
    older_project: Path, refuse: Callable[[Path], str]
) -> None:
    message = refuse(older_project)

    assert "shikiru restart" in message
    assert user_version(state_db_path(older_project)) == OLDER_SCHEMA_VERSION
    assert not (state_db_path(older_project).parent / BACKUPS_DIR).exists()
