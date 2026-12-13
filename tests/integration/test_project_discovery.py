"""Project discovery from a task worktree and from the owning project's own directories."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from shikiru.cli.app import app
from shikiru.errors import EXIT_NOT_INITIALISED
from shikiru.paths import state_db_path
from shikiru.process import SubprocessRunner
from shikiru.store.database import Database
from tests.support.config import write_minimal_project
from tests.support.waiting import MEDIUM_WAIT_SECONDS

TASK_WORKTREE = Path(".shikiru") / "worktrees" / "T-1"
REPORT_ROLE = "leader"
REPORT_PAYLOAD = {
    "decision": "accept",
    "summary": "Looks good",
    "commit_subject": "feat: finish the change",
}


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


def test_attach_from_a_task_worktree_does_not_name_the_owning_project(
    owner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(owner / TASK_WORKTREE)

    result = CliRunner().invoke(app, ["attach"])

    assert result.exit_code != 0
    assert str(owner) not in result.output


@pytest.mark.asyncio
async def test_a_report_from_a_task_worktree_is_accepted_without_naming_a_project(
    owner: Path, tmp_path: Path
) -> None:
    run_dir = tmp_path / "runs" / "T-1"
    turn_dir = run_dir / "turns" / "03-verify-i1"
    turn_dir.mkdir(parents=True)
    (turn_dir / "report.kind").write_text("verdict")
    role_dir = run_dir / REPORT_ROLE
    role_dir.mkdir(parents=True)
    (role_dir / "current_turn").symlink_to(turn_dir, target_is_directory=True)
    report_file = tmp_path / "report.json"
    report_file.write_text(json.dumps(REPORT_PAYLOAD))
    environment = {
        **os.environ,
        "SHIKIRU_RUN_DIR": str(run_dir),
        "SHIKIRU_ROLE": REPORT_ROLE,
    }

    result = await SubprocessRunner().run(
        (sys.executable, "-m", "shikiru", "report", "--file", str(report_file)),
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=owner / TASK_WORKTREE,
        env=environment,
    )

    assert result.returncode == 0
    assert "report accepted" in result.stdout


def test_mcp_from_a_task_worktree_refuses_without_a_named_project(
    owner: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(owner / TASK_WORKTREE)

    refused = CliRunner().invoke(app, ["mcp"])

    assert refused.exit_code == EXIT_NOT_INITIALISED
    assert "inside a task worktree" in " ".join(refused.output.split())


@pytest.mark.asyncio
async def test_mcp_from_a_task_worktree_serves_the_project_it_names(owner: Path) -> None:
    served = await SubprocessRunner().run(
        (sys.executable, "-m", "shikiru", "--project", str(owner), "mcp"),
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=owner / TASK_WORKTREE,
        input_text="",
    )

    assert served.returncode == 0
