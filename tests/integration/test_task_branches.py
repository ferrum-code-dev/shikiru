from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from shikiru.config.settings import RepoConfig
from shikiru.domain.commands import AnswerResolution, Resolve
from shikiru.domain.escalation import EscalationStatus
from shikiru.domain.task_branches import NO_JIRA
from shikiru.domain.tasks import EscalationReason, Status
from shikiru.engine.handlers.base import HandlerContext
from shikiru.engine.handlers.escalations import ResolveHandler
from shikiru.engine.task_branches import TaskBranchReservation
from shikiru.errors import CommandRejectedError, TaskBranchCollisionError
from shikiru.process import SubprocessRunner
from shikiru.store.database import Database, transaction
from shikiru.store.escalations import EscalationStore
from shikiru.store.events import EventLog
from shikiru.store.runs import RunStore
from shikiru.store.tasks import TaskStore
from shikiru.workspace.git import Git
from shikiru.workspace.roots import TaskRootBuilder, branch_name
from tests.support.clock import FakeClock
from tests.support.engine import build_raiser
from tests.support.factories import make_settings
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


async def _git_project(path: Path) -> None:
    runner = SubprocessRunner()
    await init_repo(runner, path)
    (path / "README.md").write_text("base\n")
    await commit_all(runner, path, "initial commit")


def _settings(template: str):
    return make_settings().model_copy(update={"repo": RepoConfig(branch_template=template)})


async def test_template_without_jira_reserves_a_branch_without_prompting(
    connection: Connection, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    clock = FakeClock(START)
    tasks = TaskStore(connection, clock)
    task = seed_task(
        connection,
        clock,
        title="Update parser",
        request="Coordinate ABC-1 with DEF-2 before updating the parser.",
    )
    settings = _settings("feature/{task_id}-{slug}")
    planner = TaskBranchReservation(
        tasks=tasks,
        git=Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT),
        project_root=project,
        settings=settings,
        escalations=build_raiser(connection, clock, project),
    )

    reservation = await planner.reserve(task)

    assert reservation is not None
    assert reservation.branch == "feature/T-1-update-parser"
    assert tasks.require(task.id).jira_id is None
    assert EscalationStore(connection, clock).list_open() == []


async def test_main_ticket_wins_over_context_tickets_and_is_persisted_with_reservation(
    connection: Connection, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    clock = FakeClock(START)
    tasks = TaskStore(connection, clock)
    task = seed_task(
        connection,
        clock,
        title="Update parser",
        request="Main Jira ticket: abc-12. Context ticket DEF-3 tracks a dependency.",
    )
    settings = _settings("feature/{jira_id}-{slug}")
    planner = TaskBranchReservation(
        tasks=tasks,
        git=Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT),
        project_root=project,
        settings=settings,
        escalations=build_raiser(connection, clock, project),
    )

    reservation = await planner.reserve(task)

    saved = tasks.require(task.id)
    assert reservation is not None
    assert reservation.branch == "feature/ABC-12-update-parser"
    assert saved.jira_id == "ABC-12"
    assert saved.reserved_branch == reservation.branch


@pytest.mark.parametrize(
    "request_text",
    [
        "Context ticket ABC-12 tracks a dependency.",
        "Context tickets are ABC-12 and DEF-3 background work.",
    ],
)
async def test_context_only_tickets_escalate_before_branch_reservation(
    connection: Connection, tmp_path: Path, request_text: str
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    clock = FakeClock(START)
    tasks = TaskStore(connection, clock)
    task = seed_task(connection, clock, title="Update parser", request=request_text)
    planner = TaskBranchReservation(
        tasks=tasks,
        git=Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT),
        project_root=project,
        settings=_settings("feature/{jira_id}-{slug}"),
        escalations=build_raiser(connection, clock, project),
    )

    reservation = await planner.reserve(task)

    assert reservation is None
    assert tasks.require(task.id).jira_id is None
    assert tasks.require(task.id).reserved_branch is None
    escalations = EscalationStore(connection, clock).list_open()
    assert len(escalations) == 1
    assert escalations[0].reason is EscalationReason.JIRA_IDENTIFICATION


async def test_explicit_no_jira_ignores_context_ticket_in_initiating_request(
    connection: Connection, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    clock = FakeClock(START)
    tasks = TaskStore(connection, clock)
    task = seed_task(
        connection,
        clock,
        title="Update parser",
        request="NO-JIRA applies. Context ticket ABC-12 tracks a dependency.",
    )
    planner = TaskBranchReservation(
        tasks=tasks,
        git=Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT),
        project_root=project,
        settings=_settings("feature/{jira_id}-{slug}"),
        escalations=build_raiser(connection, clock, project),
    )

    reservation = await planner.reserve(task)

    assert reservation is not None
    assert reservation.branch == "feature/NO-JIRA-update-parser"
    assert tasks.require(task.id).jira_id == NO_JIRA
    assert EscalationStore(connection, clock).list_open() == []


async def test_ambiguous_jira_escalation_rejects_bad_answers_and_resumes_without_agent_turn(
    connection: Connection, tmp_path: Path
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    clock = FakeClock(START)
    tasks = TaskStore(connection, clock)
    escalations = EscalationStore(connection, clock)
    events = EventLog(connection, clock)
    task = seed_task(
        connection,
        clock,
        title="Update parser",
        request="Coordinate ABC-1 with DEF-2 before updating the parser.",
    )
    settings = _settings("feature/{jira_id}-{slug}")
    git = Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT)
    raiser = build_raiser(connection, clock, project)
    planner = TaskBranchReservation(
        tasks=tasks,
        git=git,
        project_root=project,
        settings=settings,
        escalations=raiser,
    )

    assert await planner.reserve(task) is None
    escalated = tasks.require(task.id)
    escalation = escalations.list_open()[0]
    assert escalated.status is Status.ESCALATED
    assert escalated.branch_template == "feature/{jira_id}-{slug}"
    assert escalation.reason is EscalationReason.JIRA_IDENTIFICATION
    assert escalation.options[0].recommended

    async def no_op(*_args: object) -> None:
        return None

    context = HandlerContext(
        tasks=tasks,
        escalations=escalations,
        events=events,
        runs=RunStore(connection, clock),
        project_root=project,
        cancel_task=no_op,
        start_task=no_op,
        finish_task=no_op,
        stop_engine=lambda: None,
        refresh_titles=no_op,
        atomically=lambda: transaction(connection),
    )
    handler = ResolveHandler(context)
    with pytest.raises(CommandRejectedError, match="one Jira key"):
        await handler.handle(
            Resolve(
                command_id=41,
                escalation_id=escalation.id,
                resolution=AnswerResolution(text="ABC-1 and DEF-2"),
            )
        )

    assert tasks.require(task.id).status is Status.ESCALATED
    still_open = escalations.get(escalation.id)
    assert still_open is not None
    assert still_open.status is EscalationStatus.OPEN

    await handler.handle(
        Resolve(
            command_id=42,
            escalation_id=escalation.id,
            resolution=AnswerResolution(text=" no-jira "),
        )
    )
    resumed = tasks.require(task.id)
    changed_settings = _settings("hotfix/{task_id}-{jira_id}")
    resumed_planner = TaskBranchReservation(
        tasks=tasks,
        git=git,
        project_root=project,
        settings=changed_settings,
        escalations=raiser,
    )
    reservation = await resumed_planner.reserve(resumed)

    assert resumed.status is Status.QUEUED
    assert resumed.jira_id == NO_JIRA
    assert reservation is not None
    assert reservation.branch == "feature/NO-JIRA-update-parser"
    assert tasks.require(task.id).branch_template == "feature/{jira_id}-{slug}"
    assert RunStore(connection, clock).for_task(task.id) == []


def test_migration_keeps_saved_repo_branch_authoritative_and_jira_unresolved(
    tmp_path: Path,
) -> None:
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
    assert task.branch_template is None
    assert task.branch_owned
    assert task.jira_id is None


async def test_migration_does_not_adopt_an_ambiguous_pre_upgrade_branch(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    await _git_project(project)
    branch = branch_name("T-1", "Update parser")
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
        clock = FakeClock(START)
        git = Git(runner, command_timeout=GIT_COMMAND_TIMEOUT)
        planner = TaskBranchReservation(
            tasks=tasks,
            git=git,
            project_root=project,
            settings=make_settings(),
            escalations=build_raiser(connection, clock, project),
        )
        reservation = await planner.reserve(task)
        builder: TaskRootBuilder = task_root_builder(runner, project, RepoConfig())

        assert reservation is not None
        assert reservation.branch == branch
        with pytest.raises(TaskBranchCollisionError, match="without ownership evidence"):
            await builder.build(
                task.id,
                task.title,
                branch=reservation.branch,
                branch_owned=reservation.owned,
            )
        assert await git.branch_exists(project, branch)
        assert not (project / ".shikiru" / "worktrees" / task.id).exists()
    finally:
        connection.close()
