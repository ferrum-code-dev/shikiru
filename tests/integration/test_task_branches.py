"""Task branch submission and reservation against real Git and SQLite."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from shikiru.config.settings import RepoConfig
from shikiru.domain.commands import Submit
from shikiru.engine.task_branches import TaskBranchReservation
from shikiru.errors import TaskBranchCollisionError
from shikiru.paths import task_root
from shikiru.process import SubprocessRunner
from shikiru.store.commands import CommandQueue
from shikiru.store.database import Database
from shikiru.store.tasks import TaskStore
from shikiru.workspace.git import Git
from shikiru.workspace.roots import TaskRootBuilder, branch_name
from tests.support.clock import FakeClock
from tests.support.git_repo import GIT_COMMAND_TIMEOUT, commit_all, init_repo
from tests.support.schema import (
    database_at_schema,
    insert_legacy_task_with_repo,
    insert_legacy_task_without_repo,
)
from tests.support.store import seed_task
from tests.support.workspace import task_root_builder

if TYPE_CHECKING:
    from pathlib import Path

    from tests.support.store import Connection

START = datetime(2026, 1, 1, tzinfo=UTC)
_LEGACY_SCHEMA = 26
_TASK_TITLE = "Update parser"


async def _git_project(path: Path) -> None:
    runner = SubprocessRunner()
    await init_repo(runner, path)
    (path / "README.md").write_text("base\n")
    await commit_all(runner, path, "initial commit")


def _builder(project_root: Path) -> TaskRootBuilder:
    return task_root_builder(SubprocessRunner(), project_root, RepoConfig())


def _reservation(
    connection: Connection, project_root: Path, clock: FakeClock
) -> TaskBranchReservation:
    return TaskBranchReservation(
        tasks=TaskStore(connection, clock),
        git=Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT),
        project_root=project_root,
    )


async def test_submit_branch_is_reserved_and_used_for_the_task_root(
    connection: Connection, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    clock = FakeClock(START)
    queue = CommandQueue(connection, clock)
    queued = queue.append(
        Submit(title=_TASK_TITLE, request="custom workspace", branch="users/alex")
    )
    assert isinstance(queued.command, Submit)
    tasks = TaskStore(connection, clock)
    task = tasks.insert_from_submit(queued.command)

    reservation = await _reservation(connection, project, clock).reserve(task)
    assert reservation.branch == "users/alex"
    assert reservation.owned is False
    assert tasks.require(task.id).reserved_branch == "users/alex"
    assert task.id == "T-1"

    repo = await _builder(project).build(
        task.id,
        task.title,
        branch=reservation.branch,
        branch_owned=reservation.owned,
    )
    tasks.set_repo(task.id, repo)

    assert repo.branch == "users/alex"
    assert (
        await Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT).branch_owner(
            project, repo.branch
        )
        == task.id
    )
    assert await Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT).worktree_exists(
        project, task_root(project, task.id)
    )


async def test_omitted_submit_branch_keeps_the_existing_generated_name(
    connection: Connection, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    clock = FakeClock(START)
    task = seed_task(connection, clock, title=_TASK_TITLE)

    reservation = await _reservation(connection, project, clock).reserve(task)

    assert reservation.branch == branch_name(task.id, task.title)
    assert TaskStore(connection, clock).require(task.id).reserved_branch == reservation.branch


async def test_git_invalid_submit_branch_is_rejected_before_root_creation(
    connection: Connection, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    clock = FakeClock(START)
    task = seed_task(connection, clock, title=_TASK_TITLE, branch="invalid..name")

    with pytest.raises(TaskBranchCollisionError, match="Git rejects task branch name"):
        await _reservation(connection, project, clock).reserve(task)

    git = Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT)
    assert await git.local_branch_sha(project, "invalid..name") is None
    assert not await git.worktree_exists(project, task_root(project, task.id))


async def test_existing_local_branch_collision_preserves_the_ref_and_creates_no_worktree(
    connection: Connection, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    runner = SubprocessRunner()
    git = Git(runner, command_timeout=GIT_COMMAND_TIMEOUT)
    await runner.run(
        ["git", "branch", "users/alex", "main"],
        timeout=GIT_COMMAND_TIMEOUT,
        cwd=project,
        check=True,
    )
    branch_sha = await git.local_branch_sha(project, "users/alex")
    clock = FakeClock(START)
    task = seed_task(connection, clock, title=_TASK_TITLE, branch="users/alex")
    reservation = await _reservation(connection, project, clock).reserve(task)

    with pytest.raises(TaskBranchCollisionError, match="without ownership evidence"):
        await _builder(project).build(
            task.id,
            task.title,
            branch=reservation.branch,
            branch_owned=reservation.owned,
        )

    assert await git.local_branch_sha(project, "users/alex") == branch_sha
    assert not await git.worktree_exists(project, task_root(project, task.id))


def test_submissions_cannot_reserve_the_same_branch_twice(connection: Connection) -> None:
    clock = FakeClock(START)
    seed_task(connection, clock, title="first", branch="users/alex")
    queue = CommandQueue(connection, clock)
    queued = queue.append(Submit(title="second", request="second", branch="users/alex"))
    assert isinstance(queued.command, Submit)

    with pytest.raises(TaskBranchCollisionError, match="already reserved by task T-1"):
        TaskStore(connection, clock).insert_from_submit(queued.command)

    assert [task.id for task in TaskStore(connection, clock).list_all()] == ["T-1"]


def test_migration_keeps_saved_repo_branch_authoritative(tmp_path: Path) -> None:
    path = tmp_path / "legacy.db"
    database_at_schema(path, _LEGACY_SCHEMA)
    insert_legacy_task_with_repo(path, branch="old/T-1")

    migrated = Database(path).connect_and_migrate()
    try:
        task = TaskStore(migrated, FakeClock(START)).require("T-1")
    finally:
        migrated.close()

    assert task.repo is not None
    assert task.repo.branch == task.reserved_branch == "old/T-1"
    assert task.branch_owned


async def test_migration_does_not_adopt_an_ambiguous_pre_upgrade_branch(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    branch = branch_name("T-1", _TASK_TITLE)
    runner = SubprocessRunner()
    await runner.run(
        ["git", "branch", branch], timeout=GIT_COMMAND_TIMEOUT, cwd=project, check=True
    )
    path = tmp_path / "legacy.db"
    database_at_schema(path, _LEGACY_SCHEMA)
    insert_legacy_task_without_repo(path)

    connection = Database(path).connect_and_migrate()
    try:
        tasks = TaskStore(connection, FakeClock(START))
        task = tasks.require("T-1")
        reservation = await _reservation(connection, project, FakeClock(START)).reserve(task)

        with pytest.raises(TaskBranchCollisionError, match="without ownership evidence"):
            await _builder(project).build(
                task.id,
                task.title,
                branch=reservation.branch,
                branch_owned=reservation.owned,
            )
        assert await Git(runner, command_timeout=GIT_COMMAND_TIMEOUT).branch_exists(project, branch)
    finally:
        connection.close()
