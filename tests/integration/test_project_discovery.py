"""Project discovery from a task worktree and from the owning project's own directories."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from shikiru.cli.app import app
from shikiru.errors import EXIT_NOT_INITIALISED
from shikiru.paths import state_db_path
from shikiru.store.database import Database
from tests.support.config import write_minimal_project

TASK_WORKTREE = Path(".shikiru") / "worktrees" / "T-1"


@pytest.fixture
def owner(tmp_path: Path) -> Path:
    """An initialized project whose state database is already at the latest schema."""
    project = tmp_path / "owner"
    project.mkdir()
    write_minimal_project(project)
    Database(state_db_path(project)).connect_and_migrate().close()
    (project / "src").mkdir()
    (project / TASK_WORKTREE / "src").mkdir(parents=True)
    return project


@pytest.mark.parametrize(
    "inside",
    [
        pytest.param(TASK_WORKTREE, id="worktree-root"),
        pytest.param(TASK_WORKTREE / "src", id="worktree-subdirectory"),
        pytest.param(Path(".shikiru") / "worktrees", id="worktrees-directory"),
    ],
)
def test_a_task_worktree_never_selects_its_owning_project(
    owner: Path, inside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(owner / inside)

    result = CliRunner().invoke(app, ["task"])

    assert result.exit_code == EXIT_NOT_INITIALISED
    assert "inside a task worktree" in " ".join(result.output.split())


def test_a_task_worktree_reaches_its_owner_when_the_owner_is_named(
    owner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(owner / TASK_WORKTREE)

    result = CliRunner().invoke(app, ["--json", "--project", str(owner), "task"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == []


def test_a_directory_inside_the_owning_project_still_selects_it(
    owner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(owner / "src")

    result = CliRunner().invoke(app, ["--json", "task"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == []
