"""In-process daemon command acknowledgement and stop semantics."""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import fcntl
import json
import logging
import os
import stat
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fake_agent.turns import FAKE_PROCESS_CAPTURE_FILENAME, FAKE_PROCESS_CAPTURE_MARKER

from shikiru.agents.contracts import FailureKind, Rung, role_dir
from shikiru.bootstrap import build_engine
from shikiru.config.loader import validate_project_config_text
from shikiru.config.settings import (
    AgentConfig,
    LoggingConfig,
    RepoConfig,
)
from shikiru.domain.commands import (
    AcceptResolution,
    AnswerResolution,
    Cancel,
    CancelResolution,
    HandBack,
    Pause,
    Prioritize,
    Resolve,
    Resume,
    Retry,
    RetryResolution,
    Say,
    SetRung,
    Stop,
    Submit,
    TakeOver,
)
from shikiru.domain.escalation import EscalationStatus, options_for
from shikiru.domain.events import EventKind
from shikiru.domain.reports import CURRENT_TURN_LINK_NAME, REPORT_FILENAME
from shikiru.domain.scheduling import WaitReason
from shikiru.domain.steps import Transition
from shikiru.domain.tasks import (
    Counters,
    EscalationReason,
    Hold,
    Mode,
    RepoState,
    Role,
    Status,
    StatusReason,
    Step,
    Task,
)
from shikiru.engine.daemon import EngineAlreadyRunningError, EngineLock, engine_is_running
from shikiru.engine.notifier import Notifier
from shikiru.engine.quota_reconciler import QUOTA_REFRESH_SCOPE
from shikiru.engine.takeover import HAND_BACK_MESSAGE
from shikiru.errors import CommandTimeoutError
from shikiru.paths import engine_lock_path
from shikiru.process import SubprocessRunner
from shikiru.store.commands import CommandQueue, CommandStatus
from shikiru.store.database import Database
from shikiru.store.escalations import EscalationStore, fetch_open_escalations
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore
from shikiru.store.runs import RunStore
from shikiru.store.tasks import TaskStore
from shikiru.tmux.client import Tmux
from shikiru.tmux.decorator import PANE_COLOR_OPTION
from shikiru.tmux.session import SessionView
from shikiru.ui.stream import StreamLine
from shikiru.ui.tokens import HOLD_COLOR, OPERATOR_COLOR
from shikiru.view_log import CLI_VIEW_COMMAND, view_log_path
from shikiru.workspace.git import Git
from shikiru.workspace.github import GitHub, PullRequestState
from shikiru.workspace.reports import load_turn_report
from shikiru.workspace.roots import run_dir, task_root
from tests.support.clock import FakeClock
from tests.support.config import MINIMAL_PROJECT_CONFIG
from tests.support.engine import (
    FAKE_RUNG,
    build_raiser,
    build_registry,
    build_tmux,
    engine_settings,
    pr_poll_seconds,
    set_role_script,
    set_script,
    wait_for_command,
)
from tests.support.factories import CPU_UNCAPPED_PCT, TASK_CREATED_AT
from tests.support.flow import init_project_repo
from tests.support.git_repo import GIT_COMMAND_TIMEOUT
from tests.support.github import MergeStyle, add_bare_remote, merge_on_remote
from tests.support.permissions import requires_enforced_permissions
from tests.support.spawn_hook import processes_in_flight
from tests.support.store import reopen_command, seed_task
from tests.support.waiting import (
    LONG_WAIT_SECONDS,
    MEDIUM_WAIT_SECONDS,
    UI_WAIT_SECONDS,
    stop_engine,
    wait_until,
    wait_until_advancing,
)
from tests.support.workspace import task_root_builder

_TIMEOUT_20_SECONDS = 20
_TIMEOUT_40_SECONDS = 40
_BROKEN_BRANCH = "shikiru/broken"

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence

    from shikiru.agents.registry import AgentRegistry
    from shikiru.config.settings import Settings
    from shikiru.domain.commands import Command
    from shikiru.domain.runs import Run
    from shikiru.process import ProcessResult
    from shikiru.store.commands import CommandOutcome, QueuedCommand
    from tests.support.github import FakeGitHub
    from tests.support.store import Connection
    from tests.support.tmux import TmuxServer

_RESPAWN_PANE = "respawn-pane"
_READ_ONLY_DIRECTORY = 0o500
_WRITABLE_DIRECTORY = 0o700
_SECOND_RUNG = Rung(agent="fake", model="fake-2", effort=None)
_FAILED_REPORT_EXIT_CODE = 2
_POLLS_BEFORE_ASSERTING = 2
_PANE_COMMAND_FORMAT = "#{pane_current_command}"
_FAKE_REPL_PROCESS = "python"
_TAKEOVER_REPL_WAIT_SECONDS = 15.0


@dataclass(frozen=True)
class _ResolutionCase:
    reason: EscalationReason
    step: Step
    resolution: AnswerResolution | RetryResolution | AcceptResolution | CancelResolution
    expected_step: Step
    expected_status: Status
    expected_command_status: CommandStatus
    expected_escalation_status: EscalationStatus
    expected_override: Rung | None = None


@dataclass(frozen=True)
class _TakeoverRungCase:
    selected_rung: Rung
    interactive_model: str
    interactive_effort: str | None
    next_rung: Rung | None
    resumed_agent: str
    resumed_model: str
    preserves_session: bool


_TAKEOVER_RUNG_CASES = (
    pytest.param(
        _TakeoverRungCase(
            selected_rung=Rung(agent="fake", model="fake-2", effort="high"),
            interactive_model="fake-2",
            interactive_effort="high",
            next_rung=Rung(agent="fake", model="fake-3", effort="low"),
            resumed_agent="fake",
            resumed_model="fake-3",
            preserves_session=True,
        ),
        id="same-agent-model-and-effort-apply-to-takeover-and-next-turn",
    ),
    pytest.param(
        _TakeoverRungCase(
            selected_rung=Rung(agent="fake2", model="fake-next", effort="high"),
            interactive_model=FAKE_RUNG.model,
            interactive_effort=FAKE_RUNG.effort,
            next_rung=None,
            resumed_agent="fake2",
            resumed_model="fake-next",
            preserves_session=False,
        ),
        id="different-agent-takeover-keeps-owned-session-for-next-turn-handoff",
    ),
)


async def _append_and_wait(
    command: Command, queue: CommandQueue, clock: FakeClock
) -> CommandOutcome:
    return await wait_for_command(queue.append(command), queue, clock)


async def _submit(command: Submit, queue: CommandQueue, clock: FakeClock) -> str:
    outcome = await _append_and_wait(command, queue, clock)
    assert outcome.result is not None
    return str(outcome.result["task_id"])


def _required_task(tasks: TaskStore, task_id: str) -> Task:
    task = tasks.get(task_id)
    assert task is not None
    return task


async def test_in_process_engine_acknowledges_commands_and_stops_before_dispatch(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings()
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    registry: AgentRegistry = build_registry()
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=registry,
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    queue = CommandQueue(connection, clock)
    engine_task = asyncio.create_task(engine.run())

    submitted = queue.append(Submit(title="queued task", request="queued task"))
    outcome = await wait_for_command(submitted, queue, clock)
    assert outcome.status is CommandStatus.DONE
    task_id = str(outcome.result["task_id"]) if outcome.result is not None else ""
    assert task_id

    prioritized = await _append_and_wait(Prioritize(task_id=task_id, priority=9), queue, clock)
    assert prioritized.status is CommandStatus.DONE
    paused = await _append_and_wait(Pause(task_id=task_id), queue, clock)
    assert paused.status is CommandStatus.DONE
    task = _required_task(tasks, task_id)
    assert task.priority == 9
    assert Hold.PAUSED in task.holds
    resumed = await _append_and_wait(Resume(task_id=task_id), queue, clock)
    assert resumed.status is CommandStatus.DONE
    task = _required_task(tasks, task_id)
    assert Hold.PAUSED not in task.holds
    rung = await _append_and_wait(
        SetRung(task_id=task_id, role=Role.IMPLEMENTER, rung=_SECOND_RUNG), queue, clock
    )
    assert rung.status is CommandStatus.DONE
    task = _required_task(tasks, task_id)
    assert task.overrides[Role.IMPLEMENTER] == _SECOND_RUNG
    task = _required_task(tasks, task_id)
    tasks.apply_transition(
        task_id,
        dataclasses.replace(
            Transition.stay(task, step=task.step, status=task.status),
            counters=Counters(rejections_on_rung=2, consults=3, conflict_rounds=4),
        ),
    )
    retried = await _append_and_wait(Retry(task_id=task_id), queue, clock)
    assert retried.status is CommandStatus.DONE
    task = _required_task(tasks, task_id)
    assert task.status is Status.QUEUED
    assert task.counters == Counters(rejections_on_rung=2)
    cancelled = await _append_and_wait(Cancel(task_id=task_id), queue, clock)
    assert cancelled.status is CommandStatus.DONE
    stopped = await _append_and_wait(Stop(), queue, clock)
    assert stopped.status is CommandStatus.DONE

    await engine_task
    events = EventLog(connection, clock).since(0, task_id=task_id)
    task = _required_task(tasks, task_id)
    assert task.status is Status.CANCELLED
    assert not any(event.kind is EventKind.TASK_STARTED for event in events)
    assert any(event.kind is EventKind.TASK_CANCELLED for event in events)
    connection.close()


async def test_unexpected_flow_error_escalates_without_stopping_engine(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT)
    tmux = build_tmux(tmux_server)
    await init_project_repo(tmp_path)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    queue = CommandQueue(connection, clock)
    submitted = queue.append(Submit(title="corrupt history", request="run"))
    assert isinstance(submitted.command, Submit)
    task = tasks.insert_from_submit(submitted.command)
    queue.mark_done(submitted.id, {"task_id": task.id})
    turn_dir = run_dir(tmp_path, task.id) / "turns" / "00-stale"
    turn_dir.mkdir(parents=True)
    (turn_dir / "engine-verdict.json").write_text("{}")
    engine_task = asyncio.create_task(engine.run())
    try:

        async def escalated() -> bool:
            return (
                (current := tasks.get(task.id)) is not None
                and current.status is Status.ESCALATED
                and bool(fetch_open_escalations(connection))
            )

        await wait_until_advancing(clock, escalated, MEDIUM_WAIT_SECONDS, step_seconds=0.25)
        assert not engine_task.done()
        escalation = fetch_open_escalations(connection)[0]
        assert escalation.reason is EscalationReason.ENGINE_ERROR
        await _append_and_wait(Stop(), queue, clock)
        await engine_task
    finally:
        if not engine_task.done():
            engine.request_stop()
            clock.advance(1)
            await engine_task
        connection.close()


async def test_stop_before_first_pass_prevents_same_batch_dispatch(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT)
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    queue = CommandQueue(connection, clock)
    submitted = queue.append(Submit(title="stop batch", request="stop batch"))
    stopped = queue.append(Stop())
    engine_task = asyncio.create_task(engine.run())

    submit_outcome = await wait_for_command(submitted, queue, clock)
    stop_outcome = await wait_for_command(stopped, queue, clock)
    assert submit_outcome.status is CommandStatus.DONE
    assert stop_outcome.status is CommandStatus.DONE
    await engine_task

    task_id = str(submit_outcome.result["task_id"]) if submit_outcome.result is not None else ""
    task = TaskStore(connection, clock).get(task_id)
    assert task is not None
    assert task.status is Status.QUEUED
    assert task.window_id is None
    assert not EventLog(connection, clock).since(0, kinds=[EventKind.TASK_STARTED])
    connection.close()


def test_engine_lock_is_exclusive(tmp_path: Path) -> None:
    lock_path = tmp_path / ".shikiru" / "engine.lock"
    lock = EngineLock(lock_path)
    with lock:
        assert engine_is_running(lock_path)
        assert EngineLock.identity_if_running(lock_path) == lock.identity
        assert EngineLock.pid_if_running(lock_path) == lock.identity.pid
        with pytest.raises(EngineAlreadyRunningError):
            EngineLock(lock_path).acquire()
    assert not engine_is_running(lock_path)
    assert EngineLock.identity_if_running(lock_path) is None


async def test_an_engine_started_while_a_liveness_probe_holds_the_lock_waits_and_takes_it(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        engine_settings(),
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    lock_path = engine_lock_path(tmp_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    probe = lock_path.open("a+")
    fcntl.flock(probe.fileno(), fcntl.LOCK_EX)
    engine_task = asyncio.create_task(engine.run())
    try:
        await wait_until(clock.has_pending_sleep, timeout=MEDIUM_WAIT_SECONDS)

        fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
        probe.close()
        await wait_until_advancing(clock, lambda: engine_is_running(lock_path), MEDIUM_WAIT_SECONDS)
    finally:
        engine.request_stop()
        await wait_until_advancing(clock, engine_task.done, MEDIUM_WAIT_SECONDS)
    await engine_task


def test_liveness_check_does_not_create_a_missing_lock_path(tmp_path: Path) -> None:
    lock_path = tmp_path / ".shikiru" / "engine.lock"

    assert not engine_is_running(lock_path)
    assert not lock_path.exists()


async def test_engine_log_captures_child_errors_and_detaches_on_shutdown(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    engine = build_engine(
        tmp_path, engine_settings(), tmux=build_tmux(tmux_server), registry=build_registry()
    )
    log_path = tmp_path / ".shikiru" / "logs" / "engine.log"
    child_logger = logging.getLogger("shikiru.engine.test")
    child_logger.error("child module failure")
    engine.request_stop()
    await engine.run()
    child_logger.error("after engine shutdown")

    log_contents = log_path.read_text()
    assert "child module failure" in log_contents
    assert "after engine shutdown" not in log_contents


async def test_an_engine_error_in_a_task_escalates_it_and_the_daemon_keeps_running(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    await init_project_repo(tmp_path)
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT)
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    queue = CommandQueue(connection, clock)
    submitted = queue.append(Submit(title="broken root", request="broken root"))
    assert isinstance(submitted.command, Submit)
    task = tasks.insert_from_submit(submitted.command)
    queue.mark_done(submitted.id, {"task_id": task.id})
    tasks.apply_transition(task.id, Transition.stay(task, step=Step.VERIFY, status=Status.QUEUED))
    tasks.set_repo(
        task.id,
        RepoState(base="missing", base_ref="missing", base_sha="0" * 40, branch=_BROKEN_BRANCH),
    )
    runner = SubprocessRunner()
    git = Git(runner, command_timeout=GIT_COMMAND_TIMEOUT)
    revision = await git.rev_parse(tmp_path, "HEAD")
    await git.create_owned_branch(tmp_path, _BROKEN_BRANCH, revision, task.id)
    await task_root_builder(runner, tmp_path, RepoConfig()).build(
        task.id,
        task.title,
        branch=_BROKEN_BRANCH,
        branch_owned=True,
    )
    engine_task = asyncio.create_task(engine.run())
    try:

        async def escalated() -> bool:
            return bool(fetch_open_escalations(connection))

        await wait_until_advancing(clock, escalated, _TIMEOUT_20_SECONDS, step_seconds=0.25)
        escalations = fetch_open_escalations(connection)
        assert [row.reason for row in escalations] == [EscalationReason.ENGINE_ERROR]
        packet = await asyncio.to_thread(Path(escalations[0].packet_path).read_text)
        assert "missing" in packet
        stop_outcome = await _append_and_wait(Stop(), queue, clock)
        assert stop_outcome.status is CommandStatus.DONE
        await engine_task
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


@pytest.mark.parametrize("packet_recorded", [False, True], ids=["no-escalation", "missing-packet"])
async def test_a_restarted_engine_gives_every_escalated_task_one_actionable_escalation(
    tmp_path: Path, tmux_server: TmuxServer, *, packet_recorded: bool
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings()
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    queue = CommandQueue(connection, clock)
    submitted = queue.append(Submit(title="orphaned", request="orphaned"))
    assert isinstance(submitted.command, Submit)
    task = tasks.insert_from_submit(submitted.command)
    queue.mark_done(submitted.id, {"task_id": task.id})
    tasks.apply_transition(
        task.id, Transition.stay(task, step=Step.IMPLEMENT, status=Status.ESCALATED)
    )
    tasks.set_slot(task.id, 1)
    if packet_recorded:
        EscalationStore(connection, clock).open(
            task.id,
            step=Step.IMPLEMENT,
            reason=EscalationReason.AGENT_ERROR,
            headline="lost packet",
            packet_path=str(tmp_path / ".shikiru" / "runs" / task.id / "escalations" / "E-1.md"),
            options=options_for(EscalationReason.AGENT_ERROR),
        )
    engine_task = asyncio.create_task(engine.run())
    try:
        stop_outcome = await _append_and_wait(Stop(), queue, clock)
        assert stop_outcome.status is CommandStatus.DONE
        await engine_task
        [escalation] = fetch_open_escalations(connection)
        assert escalation.task_id == task.id
        assert await asyncio.to_thread(Path(escalation.packet_path).read_text)
        assert _required_task(tasks, task.id).status is Status.ESCALATED
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(
            _ResolutionCase(
                EscalationReason.DECISION_REQUIRED,
                Step.IMPLEMENT,
                AnswerResolution(text="use the safer parser"),
                Step.CONSULT,
                Status.QUEUED,
                CommandStatus.DONE,
                EscalationStatus.RESOLVED,
            ),
            id="answer-queues-consult",
        ),
        pytest.param(
            _ResolutionCase(
                EscalationReason.INTEGRATION_BLOCKED,
                Step.INTEGRATE,
                AnswerResolution(text="CI was rerun, check again"),
                Step.CONSULT,
                Status.QUEUED,
                CommandStatus.DONE,
                EscalationStatus.RESOLVED,
            ),
            id="instructions-on-integration-block",
        ),
        pytest.param(
            _ResolutionCase(
                EscalationReason.ITERATIONS_EXHAUSTED,
                Step.VERIFY,
                AcceptResolution(),
                Step.INTEGRATE,
                Status.QUEUED,
                CommandStatus.DONE,
                EscalationStatus.RESOLVED,
            ),
            id="accept-queues-integration",
        ),
        pytest.param(
            _ResolutionCase(
                EscalationReason.AGENT_ERROR,
                Step.IMPLEMENT,
                RetryResolution(rung=_SECOND_RUNG),
                Step.IMPLEMENT,
                Status.QUEUED,
                CommandStatus.DONE,
                EscalationStatus.RESOLVED,
                expected_override=_SECOND_RUNG,
            ),
            id="retry-keeps-step-and-applies-rung",
        ),
        pytest.param(
            _ResolutionCase(
                EscalationReason.DECISION_REQUIRED,
                Step.IMPLEMENT,
                CancelResolution(),
                Step.IMPLEMENT,
                Status.CANCELLED,
                CommandStatus.DONE,
                EscalationStatus.RESOLVED,
            ),
            id="cancel-finishes-task",
        ),
        pytest.param(
            _ResolutionCase(
                EscalationReason.AGENT_ERROR,
                Step.IMPLEMENT,
                AcceptResolution(),
                Step.IMPLEMENT,
                Status.ESCALATED,
                CommandStatus.REJECTED,
                EscalationStatus.OPEN,
            ),
            id="invalid-resolution-keeps-escalation-open",
        ),
    ],
)
async def test_resolution_commands_persist_task_and_escalation_outcomes(
    tmp_path: Path, tmux_server: TmuxServer, case: _ResolutionCase
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings()
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    queue = CommandQueue(connection, clock)
    submitted = queue.append(Submit(title="resolve me", request="resolve me"))
    assert isinstance(submitted.command, Submit)
    task = tasks.insert_from_submit(submitted.command)
    queue.mark_done(submitted.id, {"task_id": task.id})
    tasks.apply_transition(
        task.id,
        Transition.stay(task, step=case.step, status=Status.ESCALATED),
    )
    tasks.set_slot(task.id, 1)
    events = EventLog(connection, clock)
    escalation_store = EscalationStore(connection, clock)
    escalation = await build_raiser(connection, clock, tmp_path, tmux=tmux).raise_escalation(
        task,
        step=case.step,
        reason=case.reason,
        question="choose",
        attempted="test",
        reports=(),
        facts="",
        view_tail="",
        apply_state=lambda: task,
    )
    resolve = queue.append(Resolve(escalation_id=escalation.id, resolution=case.resolution))
    stop = queue.append(Stop())
    engine_task = asyncio.create_task(engine.run())
    try:
        resolve_outcome = await wait_for_command(resolve, queue, clock)
        stop_outcome = await wait_for_command(stop, queue, clock)
        assert resolve_outcome.status is case.expected_command_status
        assert stop_outcome.status is CommandStatus.DONE
        await engine_task

        updated = tasks.get(task.id)
        assert updated is not None
        assert updated.status is case.expected_status
        assert updated.step is case.expected_step
        assert updated.overrides.get(Role.IMPLEMENTER) == case.expected_override
        persisted_escalation = escalation_store.get(escalation.id)
        assert persisted_escalation is not None
        assert persisted_escalation.status is case.expected_escalation_status
        task_events = events.since(0, task_id=task.id)
        resolved_events = [
            event for event in task_events if event.kind is EventKind.ESCALATION_RESOLVED
        ]
        assert bool(resolved_events) is (
            case.expected_escalation_status is EscalationStatus.RESOLVED
        )
        cancelled_events = [
            event for event in task_events if event.kind is EventKind.TASK_CANCELLED
        ]
        assert bool(cancelled_events) is (case.expected_status is Status.CANCELLED)
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


@dataclass
class _Escalated:
    operator: _Operator
    escalations: EscalationStore
    task: Task
    escalation_id: str
    tmux: Tmux
    session: str
    tasks: TaskStore
    restart_engine: Callable[[], Awaitable[None]]

    async def strand_window(self, tmp_path: Path) -> None:
        pane = await SessionView(self.tmux).create_task_window(
            self.session, window_name=self.task.id, cwd=tmp_path
        )
        window_id = await self.tmux.window_id(pane)
        await self.tmux.kill_window(window_id)
        self.tasks.set_window(self.task.id, window_id)

    def escalation_status(self) -> EscalationStatus:
        escalation = self.escalations.get(self.escalation_id)
        assert escalation is not None
        return escalation.status

    def resolved_events(self) -> int:
        events = self.operator.events.since(0, kinds=[EventKind.ESCALATION_RESOLVED])
        return len(events)


@asynccontextmanager
async def _escalated_task(tmp_path: Path, tmux_server: TmuxServer) -> AsyncGenerator[_Escalated]:
    clock = FakeClock(TASK_CREATED_AT)
    tmux = build_tmux(tmux_server)
    session = await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))

    def start_engine() -> asyncio.Task[None]:
        engine = build_engine(
            tmp_path,
            engine_settings(),
            clock=clock,
            tmux=tmux,
            registry=build_registry(),
        )
        return asyncio.create_task(engine.run())

    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    queue = CommandQueue(connection, clock)
    submitted = queue.append(Submit(title="stale me", request="stale me"))
    assert isinstance(submitted.command, Submit)
    task = tasks.insert_from_submit(submitted.command)
    queue.mark_done(submitted.id, {"task_id": task.id})
    tasks.apply_transition(
        task.id, Transition.stay(task, step=Step.IMPLEMENT, status=Status.ESCALATED)
    )
    tasks.set_slot(task.id, 1)
    runs = RunStore(connection, clock)
    escalations = EscalationStore(connection, clock)
    escalation = await build_raiser(connection, clock, tmp_path).raise_escalation(
        task,
        step=Step.IMPLEMENT,
        reason=EscalationReason.AGENT_ERROR,
        question="choose",
        attempted="test",
        reports=(),
        facts="",
        view_tail="",
        apply_state=lambda: task,
    )
    operator = _Operator(
        tasks, runs, EventLog(connection, clock), queue, clock, tmux_server, connection, tmp_path
    )
    engine_task = start_engine()

    async def restart_engine() -> None:
        nonlocal engine_task
        await stop_engine(engine_task, clock)
        engine_task = start_engine()

    try:
        yield _Escalated(
            operator, escalations, task, escalation.id, tmux, session, tasks, restart_engine
        )
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


async def _open_pull_request_of(escalated: _Escalated, project_root: Path) -> None:
    url = await GitHub(SubprocessRunner()).create_pull_request(
        project_root, base="main", head="shikiru/T-1-stale-me", title="stale me", body="summary"
    )
    escalated.operator.events.append(
        EventKind.PR_OPENED,
        task_id=escalated.task.id,
        message="opened",
        data={"url": url, "branch": "shikiru/T-1-stale-me", "commits": ["c1"]},
    )


@pytest.mark.parametrize(
    "command",
    [Cancel(task_id="T-1"), Resolve(escalation_id="E-1", resolution=CancelResolution())],
    ids=["cancel", "resolve"],
)
async def test_cancelling_a_task_closes_its_open_pull_request(
    tmp_path: Path, tmux_server: TmuxServer, fake_github: FakeGitHub, command: Cancel | Resolve
) -> None:
    async with _escalated_task(tmp_path, tmux_server) as escalated:
        await _open_pull_request_of(escalated, tmp_path)

        outcome = await escalated.operator.send(command)
        await _until_closed(escalated, fake_github)

        assert outcome.status is CommandStatus.DONE
        assert _withdrawn(escalated) == 1


async def _until_closed(escalated: _Escalated, fake_github: FakeGitHub) -> None:
    await escalated.operator.advance_until(
        lambda: (
            fake_github.pull_requests()[0]["state"] == PullRequestState.CLOSED
            and _withdrawn(escalated) == 1
        )
    )


def _withdrawn(escalated: _Escalated) -> int:
    return len(escalated.operator.events.since(0, kinds=[EventKind.PR_WITHDRAWN]))


async def test_a_pending_quota_probe_neither_delays_commands_nor_an_independent_task(
    tmp_path: Path, tmux_server: TmuxServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    await init_project_repo(tmp_path)
    set_script(monkeypatch, [{"kind": "stall"}])
    clock = FakeClock(TASK_CREATED_AT)
    source = tmp_path / "quota-source.fifo"
    os.mkfifo(source)
    base = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT, max_parallel=2)
    settings = base.model_copy(
        update={
            "agents": {
                "fake": AgentConfig(options={"quota_file": str(source)}),
                "fake2": AgentConfig(),
            },
        }
    )
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    queue = CommandQueue(connection, clock)
    quotas = QuotaStore(connection)
    quotas.block("fake", clock.now() + timedelta(days=3), "quota", clock.now())
    blocked = seed_task(connection, clock, title="behind the block")
    free = Rung(agent="fake2", model="fake-1", effort=None)
    independent = seed_task(connection, clock, title="independent", leader=free, implementer=free)
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    engine_task = asyncio.create_task(engine.run())
    writer: int | None = None

    def reader_waiting() -> bool:
        nonlocal writer
        try:
            writer = os.open(source, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            if error.errno != errno.ENXIO:
                raise
            return False
        return True

    try:
        await wait_until_advancing(clock, reader_waiting, _TAKEOVER_REPL_WAIT_SECONDS)
        acknowledged = await _append_and_wait(
            Submit(title="while probing", request="while probing"), queue, clock
        )

        assert acknowledged.status is CommandStatus.DONE
        await wait_until_advancing(
            clock,
            lambda: _required_task(tasks, independent.id).status is not Status.QUEUED,
            _TAKEOVER_REPL_WAIT_SECONDS,
        )
        assert _required_task(tasks, blocked.id).status is Status.QUEUED
        faults = EventLog(connection, clock).since(0, kinds=[EventKind.ENGINE_FAULT])
        assert not any(event.data.get("scope") == f"{QUOTA_REFRESH_SCOPE} fake" for event in faults)
        assert writer is not None
        reading = {
            "observed_at": clock.now().isoformat(),
            "windows": [{"name": "weekly", "used_pct": 0, "resets_at": None}],
        }
        os.write(writer, json.dumps(reading).encode())
        os.close(writer)
        writer = None
        await wait_until_advancing(
            clock, lambda: quotas.block_for("fake") is None, _TAKEOVER_REPL_WAIT_SECONDS
        )
    finally:
        if writer is not None:
            os.close(writer)
        await _append_and_wait(Stop(), queue, clock)
        await engine_task
        connection.close()


async def test_a_slow_pull_request_close_does_not_delay_the_commands_behind_it(
    tmp_path: Path, tmux_server: TmuxServer, fake_github: FakeGitHub
) -> None:
    async with _escalated_task(tmp_path, tmux_server) as escalated:
        operator = escalated.operator
        await _open_pull_request_of(escalated, tmp_path)
        fake_github.hold("close")

        cancelled = await operator.send(Cancel(task_id=escalated.task.id))
        await operator.advance_until(lambda: fake_github.calls("close") == 1)
        other = await operator.send(Submit(title="behind the close", request="behind the close"))

        assert cancelled.status is CommandStatus.DONE
        assert other.status is CommandStatus.DONE
        assert fake_github.pull_requests()[0]["state"] == PullRequestState.OPEN

        fake_github.release("close")
        await _until_closed(escalated, fake_github)


async def test_a_pull_request_close_that_failed_is_retried_and_repeated_after_a_restart(
    tmp_path: Path, tmux_server: TmuxServer, fake_github: FakeGitHub
) -> None:
    attempts = engine_settings().orchestration.network.pr_close_attempts
    async with _escalated_task(tmp_path, tmux_server) as escalated:
        operator = escalated.operator
        await _open_pull_request_of(escalated, tmp_path)
        fake_github.fail_next("close", attempts)

        outcome = await operator.send(Cancel(task_id=escalated.task.id))
        await operator.advance_until(
            lambda: fake_github.calls("close") == attempts and processes_in_flight() == 0
        )
        await operator.advance_until(
            lambda: bool(operator.events.since(0, kinds=[EventKind.ENGINE_FAULT]))
        )

        assert outcome.status is CommandStatus.DONE
        assert fake_github.pull_requests()[0]["state"] == PullRequestState.OPEN
        assert _withdrawn(escalated) == 0

        await escalated.restart_engine()
        await _until_closed(escalated, fake_github)

        assert _withdrawn(escalated) == 1


@pytest.mark.parametrize(
    ("direct", "expected_status"),
    [(Cancel, Status.CANCELLED), (Retry, Status.QUEUED)],
    ids=["cancel", "retry"],
)
async def test_direct_cancel_and_retry_settle_the_escalation_so_a_stale_resolve_is_rejected(
    tmp_path: Path,
    tmux_server: TmuxServer,
    direct: type[Cancel | Retry],
    expected_status: Status,
) -> None:
    async with _escalated_task(tmp_path, tmux_server) as escalated:
        operator, task_id = escalated.operator, escalated.task.id

        direct_outcome = await operator.send(direct(task_id=task_id))
        stale = await operator.send(
            Resolve(escalation_id=escalated.escalation_id, resolution=RetryResolution())
        )

        assert direct_outcome.status is CommandStatus.DONE
        assert stale.status is CommandStatus.REJECTED
        assert operator.task(task_id).status is expected_status
        assert escalated.escalation_status() is EscalationStatus.RESOLVED
        assert escalated.resolved_events() == 0


async def test_cancelling_a_task_keeps_a_dirty_worktree_and_tells_the_operator_where_it_is(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _escalated_task(tmp_path, tmux_server) as escalated:
        operator, task_id = escalated.operator, escalated.task.id
        await init_project_repo(tmp_path)
        builder = task_root_builder(SubprocessRunner(), tmp_path, RepoConfig())
        escalated.tasks.set_repo(task_id, await builder.build(task_id, escalated.task.title))
        dirty = task_root(tmp_path, task_id) / "TODO.md"
        dirty.write_text("tracker entry\n")

        outcome = await operator.send(
            Resolve(escalation_id=escalated.escalation_id, resolution=CancelResolution())
        )

        assert outcome.status is CommandStatus.DONE
        assert outcome.result is not None
        assert outcome.result["kept_worktree"] == str(task_root(tmp_path, task_id))
        assert dirty.read_text() == "tracker entry\n"
        assert operator.task(task_id).status is Status.CANCELLED


async def test_a_resolved_escalation_cannot_be_resolved_again(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _escalated_task(tmp_path, tmux_server) as escalated:
        operator = escalated.operator
        first = await operator.send(
            Resolve(escalation_id=escalated.escalation_id, resolution=CancelResolution())
        )

        again = await operator.send(
            Resolve(escalation_id=escalated.escalation_id, resolution=RetryResolution())
        )

        assert first.status is CommandStatus.DONE
        assert again.status is CommandStatus.REJECTED
        assert operator.task(escalated.task.id).status is Status.CANCELLED
        assert escalated.resolved_events() == 1


async def test_a_title_refresh_failure_after_resolve_does_not_reject_the_applied_resolution(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _escalated_task(tmp_path, tmux_server) as escalated:
        await escalated.operator.send(Prioritize(task_id=escalated.task.id, priority=1))
        await escalated.strand_window(tmp_path)
        outcome = await escalated.operator.send(
            Resolve(escalation_id=escalated.escalation_id, resolution=RetryResolution())
        )

        assert outcome.status is CommandStatus.DONE
        assert escalated.operator.task(escalated.task.id).status is Status.QUEUED
        assert escalated.escalation_status() is EscalationStatus.RESOLVED
        assert escalated.resolved_events() == 1


async def test_retry_resolution_drops_only_cancelled_dependencies(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings()
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    queue = CommandQueue(connection, clock)
    tasks = TaskStore(connection, clock)

    def insert_task(title: str, dependencies: list[str] | None = None) -> Task:
        queued = queue.append(Submit(title=title, request=title, depends_on=dependencies or []))
        assert isinstance(queued.command, Submit)
        task = tasks.insert_from_submit(queued.command)
        queue.mark_done(queued.id, {"task_id": task.id})
        return task

    cancelled_dependency = insert_task("cancelled dependency")
    completed_dependency = insert_task("completed dependency")
    tasks.apply_transition(
        cancelled_dependency.id,
        Transition.stay(cancelled_dependency, step=Step.IMPLEMENT, status=Status.CANCELLED),
    )
    tasks.apply_transition(
        completed_dependency.id,
        Transition.stay(completed_dependency, step=Step.IMPLEMENT, status=Status.DONE),
    )
    task = insert_task(
        "retry task", dependencies=[cancelled_dependency.id, completed_dependency.id]
    )
    tasks.apply_transition(
        task.id, Transition.stay(task, step=Step.IMPLEMENT, status=Status.ESCALATED)
    )
    tasks.set_slot(task.id, 1)
    escalation = await build_raiser(connection, clock, tmp_path).raise_escalation(
        task,
        step=Step.IMPLEMENT,
        reason=EscalationReason.DEPENDENCY_CANCELLED,
        question="retry?",
        attempted="a dependency was cancelled",
        reports=(),
        facts="",
        view_tail="",
        apply_state=lambda: task,
    )
    resolve = queue.append(Resolve(escalation_id=escalation.id, resolution=RetryResolution()))
    stop = queue.append(Stop())
    engine_task = asyncio.create_task(engine.run())
    try:
        resolve_outcome = await wait_for_command(resolve, queue, clock)
        stop_outcome = await wait_for_command(stop, queue, clock)
        assert resolve_outcome.status is CommandStatus.DONE
        assert stop_outcome.status is CommandStatus.DONE
        await engine_task

        retried = tasks.get(task.id)
        assert retried is not None
        assert retried.depends_on == [completed_dependency.id]
        assert retried.step is Step.IMPLEMENT
        assert retried.status is Status.QUEUED
        persisted_escalation = EscalationStore(connection, clock).get(escalation.id)
        assert persisted_escalation is not None
        assert persisted_escalation.status is EscalationStatus.RESOLVED
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


async def test_superseded_task_uses_shared_terminal_cleanup(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    await init_project_repo(tmp_path)
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [{"kind": "supersede", "new_tasks": [{"title": "replacement", "request": "redo"}]}],
    )
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT)
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    queue = CommandQueue(connection, clock)
    engine_task = asyncio.create_task(engine.run())
    try:
        submitted = queue.append(
            Submit(
                title="replace this task",
                request="replace this task",
                mode=Mode.IMPLEMENT,
            )
        )
        outcome = await wait_for_command(submitted, queue, clock)
        task_id = str(outcome.result["task_id"]) if outcome.result is not None else ""
        assert task_id

        async def cleaned() -> bool:
            task = tasks.get(task_id)
            if task is None or task.status_reason is not StatusReason.SUPERSEDED:
                return False
            window_closed = task.window_id is None or not await tmux.target_exists(task.window_id)
            return window_closed and not task_root(tmp_path, task_id).exists()

        await wait_until_advancing(clock, cleaned, _TIMEOUT_40_SECONDS, step_seconds=0.25)
        superseded = tasks.get(task_id)
        assert superseded is not None
        assert superseded.status is Status.CANCELLED
        assert superseded.status_reason is StatusReason.SUPERSEDED
        assert superseded.window_id is not None
        assert not await tmux.target_exists(superseded.window_id)
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


async def test_engine_observes_two_in_process_flows_in_parallel(
    tmp_path: Path, tmux_server: TmuxServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    await init_project_repo(tmp_path)
    set_script(monkeypatch, [{"kind": "stall"}])
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT, max_parallel=2)
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    queue = CommandQueue(connection, clock)
    first = queue.append(Submit(title="parallel one", request="parallel one", mode=Mode.IMPLEMENT))
    second = queue.append(Submit(title="parallel two", request="parallel two", mode=Mode.IMPLEMENT))
    engine_task = asyncio.create_task(engine.run())

    first_outcome = await wait_for_command(first, queue, clock)
    second_outcome = await wait_for_command(second, queue, clock)
    first_id = str(first_outcome.result["task_id"]) if first_outcome.result is not None else ""
    second_id = str(second_outcome.result["task_id"]) if second_outcome.result is not None else ""

    async def both_started() -> bool:
        started = EventLog(connection, clock).since(0, kinds=[EventKind.TASK_STARTED])
        runs = RunStore(connection, clock)
        started_ids = {event.task_id for event in started}
        live_ids = {
            task_id
            for task_id in (first_id, second_id)
            if runs.get_live(task_id, Role.IMPLEMENTER) is not None
        }
        return started_ids == {first_id, second_id} and live_ids == {first_id, second_id}

    await wait_until_advancing(clock, both_started, MEDIUM_WAIT_SECONDS, step_seconds=0.25)
    first_task = TaskStore(connection, clock).get(first_id)
    second_task = TaskStore(connection, clock).get(second_id)
    assert first_task is not None
    assert second_task is not None
    assert {first_task.slot, second_task.slot} == {0, 1}

    stopped = queue.append(Stop())
    stop_outcome = await wait_for_command(stopped, queue, clock)
    assert stop_outcome.status is CommandStatus.DONE
    await engine_task
    connection.close()


async def _wait_for_session(runs: RunStore, clock: FakeClock, task_id: str) -> Run:
    async def session_live() -> bool:
        run = runs.get_live(task_id, Role.IMPLEMENTER)
        return run is not None and run.session_id is not None

    await wait_until_advancing(clock, session_live, MEDIUM_WAIT_SECONDS, step_seconds=0.25)
    run = runs.get_live(task_id, Role.IMPLEMENTER)
    assert run is not None
    return run


async def _wait_for_repl(tmux_server: TmuxServer, pane: str) -> None:
    async def repl_running() -> bool:
        shown = await tmux_server.run("display-message", "-p", "-t", pane, _PANE_COMMAND_FORMAT)
        return shown.stdout.strip().lower().startswith(_FAKE_REPL_PROCESS)

    await wait_until(repl_running, _TAKEOVER_REPL_WAIT_SECONDS)


async def test_take_over_holds_only_that_task_and_hand_back_resumes_its_session(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    await init_project_repo(tmp_path)
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "stall"}, {"kind": "accept"}])
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT, max_parallel=2)
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    runs = RunStore(connection, clock)
    events = EventLog(connection, clock)
    queue = CommandQueue(connection, clock)
    engine_task = asyncio.create_task(engine.run())
    try:
        task_id = await _submit(
            Submit(title="take me", request="take me", mode=Mode.IMPLEMENT), queue, clock
        )
        other_id = await _submit(
            Submit(title="leave me", request="leave me", mode=Mode.IMPLEMENT), queue, clock
        )

        run = await _wait_for_session(runs, clock, task_id)
        session_id = run.session_id
        step = _required_task(tasks, task_id).step

        taken = await _append_and_wait(
            TakeOver(task_id=task_id, role=Role.IMPLEMENTER), queue, clock
        )

        assert taken.status is CommandStatus.DONE
        assert Hold.INTERVENTION in _required_task(tasks, task_id).holds
        assert Hold.INTERVENTION not in _required_task(tasks, other_id).holds
        taken_run = runs.get_taken_over(task_id, Role.IMPLEMENTER)
        assert taken_run is not None
        assert taken_run.session_id == session_id
        held = _required_task(tasks, task_id).holds
        again = await _append_and_wait(
            TakeOver(task_id=task_id, role=Role.IMPLEMENTER), queue, clock
        )
        assert again.status is CommandStatus.REJECTED
        assert len(events.since(0, kinds=[EventKind.TAKEN_OVER], task_id=task_id)) == 1
        assert (
            _required_task(tasks, task_id).holds,
            runs.get_taken_over(task_id, Role.IMPLEMENTER),
        ) == (held, taken_run)

        pane = _required_task(tasks, task_id).panes[Role.IMPLEMENTER]
        await _wait_for_repl(tmux_server, pane)
        await tmux_server.run("send-keys", "-t", pane, "/exit", "Enter")

        async def handed_back_and_advanced() -> bool:
            task = _required_task(tasks, task_id)
            handed = events.since(0, kinds=[EventKind.HANDED_BACK], task_id=task_id)
            return bool(handed) and task.step is not step and Hold.INTERVENTION not in task.holds

        await wait_until_advancing(
            clock, handed_back_and_advanced, UI_WAIT_SECONDS, step_seconds=0.25
        )
        resumed = runs.get_live(task_id, Role.IMPLEMENTER)
        assert resumed is not None
        assert resumed.id == run.id
        assert resumed.session_id == session_id
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


def _status_polls(fake_github: FakeGitHub) -> int:
    """Count the pull request wait's status reads, the `pr view` calls that read its state."""
    return sum(
        any(argument.startswith("state,") for argument in argv) for argv in fake_github.argv("view")
    )


@pytest.mark.parametrize("enabled", [False, True], ids=["disabled", "enabled"])
async def test_the_auto_merge_setting_decides_whether_the_engine_requests_a_merge(
    enabled: bool,
    tmp_path: Path,
    tmux_server: TmuxServer,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    remote_dir = tmp_path_factory.mktemp("remote") / "origin.git"
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT)
    orchestration = settings.orchestration.model_copy(
        update={"integration": "pr", "pr_auto_merge": enabled}
    )
    settings = settings.model_copy(update={"orchestration": orchestration})
    async with _operator_session(
        tmp_path,
        tmux_server,
        settings=settings,
        remote_dir=remote_dir,
        implementer_script=[{"kind": "accept"}, {"kind": "stall"}],
    ) as (operator, task_id, _run):

        def waiting_on_pull_request() -> bool:
            task = operator.task(task_id)
            return (
                len(fake_github.pull_requests()) == 1
                and task.status is Status.INTEGRATING
                and task.wait_reason == WaitReason.PR_OPEN.value
            )

        await operator.advance_until(waiting_on_pull_request)
        await operator.advance_until(lambda: _status_polls(fake_github) >= _POLLS_BEFORE_ASSERTING)
        requests = [argv for argv in fake_github.argv("merge") if "--auto" in argv]

        if not enabled:
            assert requests == []
            assert fake_github.auto_merge(1) is None
            return
        assert len(requests) == 1
        request = fake_github.auto_merge(1)
        assert request is not None
        assert request["method"] == "SQUASH"


async def test_take_over_repeats_while_the_pull_request_waits_for_its_merge(
    tmp_path: Path,
    tmux_server: TmuxServer,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    remote_dir = tmp_path_factory.mktemp("remote") / "origin.git"
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT)
    settings = settings.model_copy(
        update={"orchestration": settings.orchestration.model_copy(update={"integration": "pr"})}
    )
    async with _operator_session(
        tmp_path,
        tmux_server,
        settings=settings,
        remote_dir=remote_dir,
        implementer_script=[{"kind": "accept"}, {"kind": "stall"}],
    ) as (operator, task_id, run):

        def waiting_on_pull_request() -> bool:
            task = operator.task(task_id)
            return (
                len(fake_github.pull_requests()) == 1
                and task.status is Status.INTEGRATING
                and task.slot is None
                and task.wait_reason == WaitReason.PR_OPEN.value
            )

        await operator.advance_until(waiting_on_pull_request)
        pane = operator.task(task_id).panes[Role.IMPLEMENTER]

        for handbacks in (1, 2):
            taken = await operator.send(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))
            assert taken.status is CommandStatus.DONE
            assert Hold.INTERVENTION in operator.task(task_id).holds
            owned = operator.runs.get_taken_over(task_id, Role.IMPLEMENTER)
            assert owned is not None
            assert (owned.id, owned.session_id) == (run.id, run.session_id)
            await _wait_for_repl(operator.tmux_server, pane)

            handed = await operator.send(HandBack(task_id=task_id, role=Role.IMPLEMENTER))
            assert handed.status is CommandStatus.DONE
            assert Hold.INTERVENTION not in operator.task(task_id).holds
            assert operator.runs.get_taken_over(task_id, Role.IMPLEMENTER) is None
            assert len(operator.message_files(task_id, HAND_BACK_MESSAGE)) == handbacks
            resumed = operator.runs.get_live(task_id, Role.IMPLEMENTER)
            assert resumed is not None
            assert (resumed.id, resumed.session_id) == (run.id, run.session_id)

        pull = fake_github.pull_requests()[0]
        fake_github.merge(
            1, await merge_on_remote(remote_dir, pull["base"], pull["head"], MergeStyle.SQUASH)
        )
        await wait_until_advancing(
            operator.clock,
            lambda: operator.task(task_id).status is Status.DONE,
            LONG_WAIT_SECONDS,
            step_seconds=pr_poll_seconds(),
        )


@pytest.mark.parametrize("case", _TAKEOVER_RUNG_CASES)
async def test_an_escalated_rung_change_reaches_the_interactive_and_next_turn_processes(
    tmp_path: Path,
    tmux_server: TmuxServer,
    case: _TakeoverRungCase,
) -> None:
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT)
    implementer = settings.roles.implementer.model_copy(update={"ladder": [FAKE_RUNG]})
    agents = {**settings.agents, "fake2": AgentConfig()}
    settings = settings.model_copy(
        update={
            "roles": settings.roles.model_copy(update={"implementer": implementer}),
            "agents": agents,
        }
    )
    async with _operator_session(
        tmp_path,
        tmux_server,
        titled=True,
        settings=settings,
        implementer_script=[
            {"kind": "accept"},
            {"kind": "fail", "failure_kind": FailureKind.AUTH.value},
            {"kind": "accept"},
        ],
        leader_script=[{"kind": "changes_requested"}],
    ) as (operator, task_id, original_run):
        await operator.advance_until(lambda: operator.task(task_id).status is Status.ESCALATED)
        original_session_id = original_run.session_id
        assert original_session_id is not None
        run_directory = run_dir(operator.project_root, task_id)
        capture = run_directory / FAKE_PROCESS_CAPTURE_FILENAME

        await _select_takeover_rung(operator, task_id, case)
        (run_directory / FAKE_PROCESS_CAPTURE_MARKER).touch()

        taken = await operator.send(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))
        assert taken.status is CommandStatus.DONE
        pane_pid, invocations = await _assert_taken_over_rung(
            operator=operator,
            tmux_server=tmux_server,
            task_id=task_id,
            original_run=original_run,
            original_session_id=original_session_id,
            case=case,
            capture=capture,
        )

        if case.next_rung is not None:
            next_rung = case.next_rung
            changed_again = await operator.send(
                SetRung(task_id=task_id, role=Role.IMPLEMENTER, rung=next_rung)
            )
            assert changed_again.status is CommandStatus.DONE

            async def title_keeps_effective_and_pending_rungs() -> bool:
                title = await operator.pane_title(task_id, Role.IMPLEMENTER)
                return (
                    f"fake:{case.interactive_model}/high" in title
                    and f"next {next_rung.agent}:{next_rung.model}/low" in title
                )

            await wait_until(title_keeps_effective_and_pending_rungs, _TAKEOVER_REPL_WAIT_SECONDS)
            assert await operator.pane_pid(task_id, Role.IMPLEMENTER) == pane_pid
            assert [
                json.loads(line) for line in capture.read_text(encoding="utf-8").splitlines()
            ] == invocations

        handed_back = await operator.send(HandBack(task_id=task_id, role=Role.IMPLEMENTER))
        assert handed_back.status is CommandStatus.DONE
        [escalation] = EscalationStore(operator.connection, operator.clock).list_open()
        turns_before_retry = operator.turns(task_id)
        retried = await operator.send(
            Resolve(escalation_id=escalation.id, resolution=RetryResolution())
        )
        assert retried.status is CommandStatus.DONE

        expected_resume_rung = case.next_rung or case.selected_rung
        expected_agent = case.resumed_agent
        expected_model = case.resumed_model
        view_path = run_dir(operator.project_root, task_id) / "implementer" / "view.jsonl"

        def resumed_turn_started() -> bool:
            if operator.turns(task_id) <= turns_before_retry or not view_path.is_file():
                return False
            return any(
                (row := json.loads(line))["signal"] == "SessionStarted"
                and row["rung"]
                == {
                    "agent": expected_resume_rung.agent,
                    "model": expected_resume_rung.model,
                    "effort": expected_resume_rung.effort,
                }
                for line in view_path.read_text(encoding="utf-8").splitlines()
            )

        await operator.advance_until(resumed_turn_started)
        resumed_run = max(
            (
                run
                for run in operator.runs.for_task(task_id)
                if run.role is Role.IMPLEMENTER and run.agent == expected_agent
            ),
            key=lambda run: run.id,
        )
        expected_session_id = (
            original_session_id if case.preserves_session else resumed_run.session_id
        )
        assert expected_session_id is not None

        def resumed_process_started() -> bool:
            return any(
                (invocation := json.loads(line))["command"] == "turn"
                and invocation["session_id"] == expected_session_id
                and invocation["model"] == expected_model
                and invocation["effort"] == expected_resume_rung.effort
                for line in capture.read_text(encoding="utf-8").splitlines()
            )

        await wait_until(resumed_process_started, _TAKEOVER_REPL_WAIT_SECONDS)
        assert resumed_run.model == expected_model
        if case.preserves_session:
            assert resumed_run.id == original_run.id
            assert resumed_run.session_id == original_session_id
        else:
            assert resumed_run.id != original_run.id
            assert resumed_run.session_id != original_session_id


async def _assert_taken_over_rung(
    operator: _Operator,
    *,
    tmux_server: TmuxServer,
    task_id: str,
    original_run: Run,
    original_session_id: str,
    case: _TakeoverRungCase,
    capture: Path,
) -> tuple[str, list[dict[str, Any]]]:
    expected_invocation = {
        "command": "interactive",
        "session_id": original_session_id,
        "model": case.interactive_model,
        "effort": case.interactive_effort,
    }

    def interactive_invocation_started() -> bool:
        if not capture.is_file():
            return False
        capture_text = capture.read_text(encoding="utf-8")
        if not capture_text.endswith("\n"):
            return False
        return expected_invocation in [json.loads(line) for line in capture_text.splitlines()]

    await wait_until(interactive_invocation_started, _TAKEOVER_REPL_WAIT_SECONDS)
    pane = operator.task(task_id).panes[Role.IMPLEMENTER]
    await _wait_for_repl(tmux_server, pane)
    capture_text = await asyncio.to_thread(capture.read_text, encoding="utf-8")
    invocations = [json.loads(line) for line in capture_text.splitlines()]
    owned = operator.runs.get_taken_over(task_id, Role.IMPLEMENTER)
    assert owned is not None
    expected_live_rung = (
        case.selected_rung if case.selected_rung.agent == original_run.agent else FAKE_RUNG
    )
    assert (owned.agent, owned.model, owned.effort, owned.session_id) == (
        original_run.agent,
        expected_live_rung.model,
        expected_live_rung.effort,
        original_session_id,
    )
    pane_pid = await operator.pane_pid(task_id, Role.IMPLEMENTER)
    current_title = await operator.pane_title(task_id, Role.IMPLEMENTER)
    assert f"fake:{expected_live_rung.model}/" in current_title
    if case.selected_rung.agent != original_run.agent:
        assert (
            f"next {case.selected_rung.agent}:{case.selected_rung.model}/"
            f"{case.selected_rung.effort}"
        ) in current_title
    return pane_pid, invocations


async def _select_takeover_rung(operator: _Operator, task_id: str, case: _TakeoverRungCase) -> None:
    changed = await operator.send(
        SetRung(task_id=task_id, role=Role.IMPLEMENTER, rung=case.selected_rung)
    )
    assert changed.status is CommandStatus.DONE
    expected = f"next {case.selected_rung.agent}:{case.selected_rung.model}/high"

    async def rung_is_visible() -> bool:
        return expected in await operator.pane_title(task_id, Role.IMPLEMENTER)

    await wait_until(rung_is_visible, _TAKEOVER_REPL_WAIT_SECONDS)
    before_takeover = await operator.pane_title(task_id, Role.IMPLEMENTER)
    assert "fake:fake-1/" in before_takeover
    assert expected in before_takeover


def _failed_report_row(signal_path: Path) -> dict[str, Any] | None:
    if not signal_path.is_file():
        return None
    rows = [json.loads(line) for line in signal_path.read_text().splitlines()]
    return next(
        (
            row
            for row in rows
            if row.get("signal") == "ToolFinished"
            and row.get("outcome") == "failure"
            and row.get("exit_code") == _FAILED_REPORT_EXIT_CODE
        ),
        None,
    )


async def _assert_failed_report_is_live(
    *,
    tmp_path: Path,
    task_id: str,
    other_id: str,
    role_path: Path,
    other_role_path: Path,
    signal_path: Path,
    tasks: TaskStore,
    events: EventLog,
) -> tuple[dict[str, Any], Path]:
    await wait_until(
        lambda: _failed_report_row(signal_path) is not None, timeout=MEDIUM_WAIT_SECONDS
    )
    failed_row = _failed_report_row(signal_path)
    assert failed_row is not None
    failed_turn = failed_row["turn"]
    failed_turn_dir = run_dir(tmp_path, task_id) / "turns" / failed_turn
    assert not (failed_turn_dir / REPORT_FILENAME).exists()
    assert (role_path / "turn.pid").is_file()
    assert (other_role_path / "turn.pid").is_file()
    assert _required_task(tasks, task_id).status is Status.RUNNING
    assert _required_task(tasks, other_id).status is Status.RUNNING
    assert not any(
        event.kind is EventKind.TURN_FAILED for event in events.since(0, task_id=task_id)
    )
    assert not any(event.kind is EventKind.NUDGE for event in events.since(0, task_id=task_id))
    failure_view = StreamLine(Role.IMPLEMENTER).render(failed_row)[-1].plain
    assert "failure" in failure_view
    assert f"exit {_FAILED_REPORT_EXIT_CODE}" in failure_view
    assert str(failed_turn_dir) not in failure_view
    return failed_row, failed_turn_dir


async def _assert_targeted_takeover(
    *,
    task_id: str,
    other_id: str,
    run: Run,
    session_id: str,
    failed_row: dict[str, Any],
    settings: Any,
    tasks: TaskStore,
    runs: RunStore,
    queue: CommandQueue,
    clock: FakeClock,
) -> None:
    takeover = await _append_and_wait(
        TakeOver(task_id=task_id, role=Role.IMPLEMENTER), queue, clock
    )
    assert takeover.status is CommandStatus.DONE
    assert Hold.INTERVENTION in _required_task(tasks, task_id).holds
    assert Hold.INTERVENTION not in _required_task(tasks, other_id).holds
    taken_run = runs.get_taken_over(task_id, Role.IMPLEMENTER)
    assert taken_run is not None
    assert taken_run.id == run.id
    assert taken_run.session_id == session_id
    failed_at = datetime.fromisoformat(failed_row["ts"])
    assert clock.now() < failed_at + timedelta(seconds=settings.orchestration.timeouts.stall)


async def _assert_same_session_handback(
    *,
    task_id: str,
    role_path: Path,
    run: Run,
    session_id: str,
    failed_turn_dir: Path,
    runs: RunStore,
    queue: CommandQueue,
    clock: FakeClock,
) -> None:
    handed_back = await _append_and_wait(
        HandBack(task_id=task_id, role=Role.IMPLEMENTER), queue, clock
    )
    assert handed_back.status is CommandStatus.DONE
    current_turn = role_path / CURRENT_TURN_LINK_NAME

    async def resumed_report_is_valid() -> bool:
        return current_turn.is_symlink() and load_turn_report(current_turn.resolve()) is not None

    await wait_until(resumed_report_is_valid, timeout=MEDIUM_WAIT_SECONDS)
    resumed = runs.get_live(task_id, Role.IMPLEMENTER)
    assert resumed is not None
    assert resumed.id == run.id
    assert resumed.session_id == session_id
    assert current_turn.resolve() != failed_turn_dir


async def test_failed_report_command_stays_live_until_targeted_takeover_and_same_session_handback(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    await init_project_repo(tmp_path)
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "failed_report_submission"}])
    clock = FakeClock(TASK_CREATED_AT)
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT, max_parallel=2)
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    runs = RunStore(connection, clock)
    events = EventLog(connection, clock)
    queue = CommandQueue(connection, clock)
    engine_task = asyncio.create_task(engine.run())
    try:
        task_id = await _submit(
            Submit(title="failed report", request="failed report", mode=Mode.IMPLEMENT),
            queue,
            clock,
        )
        other_id = await _submit(
            Submit(title="other task", request="other task", mode=Mode.IMPLEMENT),
            queue,
            clock,
        )
        run = await _wait_for_session(runs, clock, task_id)
        await _wait_for_session(runs, clock, other_id)
        session_id = run.session_id
        assert session_id is not None
        role_path = role_dir(run_dir(tmp_path, task_id), Role.IMPLEMENTER.value)
        other_role_path = role_dir(run_dir(tmp_path, other_id), Role.IMPLEMENTER.value)
        signal_path = view_log_path(run_dir(tmp_path, task_id), Role.IMPLEMENTER.value)
        failed_row, failed_turn_dir = await _assert_failed_report_is_live(
            tmp_path=tmp_path,
            task_id=task_id,
            other_id=other_id,
            role_path=role_path,
            other_role_path=other_role_path,
            signal_path=signal_path,
            tasks=tasks,
            events=events,
        )
        await _assert_targeted_takeover(
            task_id=task_id,
            other_id=other_id,
            run=run,
            session_id=session_id,
            failed_row=failed_row,
            settings=settings,
            tasks=tasks,
            runs=runs,
            queue=queue,
            clock=clock,
        )
        await _assert_same_session_handback(
            task_id=task_id,
            role_path=role_path,
            run=run,
            session_id=session_id,
            failed_turn_dir=failed_turn_dir,
            runs=runs,
            queue=queue,
            clock=clock,
        )
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


async def test_hand_back_clears_the_operator_colour_from_the_pane(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    await init_project_repo(tmp_path)
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "stall"}])
    clock = FakeClock(TASK_CREATED_AT)
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT),
        clock=clock,
        tmux=tmux,
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    events = EventLog(connection, clock)
    queue = CommandQueue(connection, clock)
    engine_task = asyncio.create_task(engine.run())
    try:
        task_id = await _submit(
            Submit(title="take me", request="take me", mode=Mode.IMPLEMENT), queue, clock
        )
        await _wait_for_session(RunStore(connection, clock), clock, task_id)
        await _append_and_wait(TakeOver(task_id=task_id, role=Role.IMPLEMENTER), queue, clock)
        pane = _required_task(tasks, task_id).panes[Role.IMPLEMENTER]
        assert await _pane_color(tmux_server, pane) == OPERATOR_COLOR
        await _append_and_wait(Pause(task_id=task_id), queue, clock)

        await tmux_server.run("send-keys", "-t", pane, "/exit", "Enter")

        async def handed_back_on_hold() -> bool:
            pane = _required_task(tasks, task_id).panes[Role.IMPLEMENTER]
            return await _pane_color(tmux_server, pane) == HOLD_COLOR

        await wait_until_advancing(clock, handed_back_on_hold, UI_WAIT_SECONDS, step_seconds=0.25)
        assert events.since(0, kinds=[EventKind.HANDED_BACK], task_id=task_id)
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


@dataclass(frozen=True)
class _Operator:
    tasks: TaskStore
    runs: RunStore
    events: EventLog
    queue: CommandQueue
    clock: FakeClock
    tmux_server: TmuxServer
    connection: Connection
    project_root: Path

    async def send(self, command: Command) -> CommandOutcome:
        return await _append_and_wait(command, self.queue, self.clock)

    async def replay(self, queued: QueuedCommand) -> CommandOutcome:
        reopen_command(self.connection, queued.id)
        return await wait_for_command(queued, self.queue, self.clock)

    def task(self, task_id: str) -> Task:
        return _required_task(self.tasks, task_id)

    def message_files(self, task_id: str, text: str) -> list[Path]:
        return [
            path
            for path in run_dir(self.project_root, task_id).rglob("*.md")
            if path.read_text() == text
        ]

    def turns(self, task_id: str) -> int:
        return len(self.events.since(0, kinds=[EventKind.TURN_STARTED], task_id=task_id))

    def run_ids(self, task_id: str) -> list[int]:
        return [run.id for run in self.runs.for_task(task_id)]

    async def pane_pid(self, task_id: str, role: Role) -> str:
        return await self._pane_format(task_id, role, "#{pane_pid}")

    async def pane_title(self, task_id: str, role: Role) -> str:
        return await self._pane_format(task_id, role, "#{pane_title}")

    async def _pane_format(self, task_id: str, role: Role, format_string: str) -> str:
        pane = self.task(task_id).panes[role]
        result = await self.tmux_server.run("display-message", "-p", "-t", pane, format_string)
        return result.stdout.strip()

    async def advance_until(self, condition: Callable[[], bool]) -> None:
        async def reached() -> bool:
            return condition()

        await wait_until_advancing(self.clock, reached, UI_WAIT_SECONDS, step_seconds=0.25)


@asynccontextmanager
async def _operator_session(
    tmp_path: Path,
    tmux_server: TmuxServer,
    *,
    tmux_override: Tmux | None = None,
    titled: bool = False,
    settings: Settings | None = None,
    remote_dir: Path | None = None,
    implementer_script: list[dict[str, object]] | None = None,
    leader_script: list[dict[str, object]] | None = None,
) -> AsyncGenerator[tuple[_Operator, str, Run]]:
    await init_project_repo(tmp_path)
    await set_role_script(
        tmux_server,
        Role.IMPLEMENTER,
        implementer_script
        if implementer_script is not None
        else [{"kind": "stall"}, {"kind": "accept"}],
    )
    if leader_script is not None:
        await set_role_script(tmux_server, Role.LEADER, leader_script)
    clock = FakeClock(TASK_CREATED_AT)
    tmux = tmux_override if tmux_override is not None else build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    resolved_settings = settings or engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT)
    if remote_dir is not None:
        await add_bare_remote(tmp_path, remote_dir, resolved_settings.repo.remote)
    if titled:
        packaged_titles = validate_project_config_text(MINIMAL_PROJECT_CONFIG).dashboard.titles
        resolved_settings = resolved_settings.model_copy(
            update={
                "dashboard": resolved_settings.dashboard.model_copy(
                    update={"titles": packaged_titles}
                )
            }
        )
    engine = build_engine(
        tmp_path,
        resolved_settings,
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    operator = _Operator(
        TaskStore(connection, clock),
        RunStore(connection, clock),
        EventLog(connection, clock),
        CommandQueue(connection, clock),
        clock,
        tmux_server,
        connection,
        tmp_path,
    )
    engine_task = asyncio.create_task(engine.run())
    try:
        task_id = await _submit(
            Submit(title="own me", request="own me", mode=Mode.IMPLEMENT),
            operator.queue,
            clock,
        )
        run = await _wait_for_session(operator.runs, clock, task_id)
        yield operator, task_id, run
    finally:
        await stop_engine(engine_task, clock)
        connection.close()


class _InteractivePaneRunner(SubprocessRunner):
    def __init__(self) -> None:
        self.failure: Exception | None = None

    async def run(self, argv: Sequence[str], **kwargs: Any) -> ProcessResult:
        if self.failure is not None and _RESPAWN_PANE in argv and CLI_VIEW_COMMAND not in argv:
            raise self.failure
        return await super().run(argv, **kwargs)


async def test_a_take_over_whose_pane_cannot_be_started_changes_nothing_and_can_be_retried(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    runner = _InteractivePaneRunner()
    tmux = Tmux(runner, socket=tmux_server.socket_name, env=tmux_server.env)
    async with _operator_session(tmp_path, tmux_server, tmux_override=tmux) as (
        operator,
        task_id,
        run,
    ):
        runner.failure = CommandTimeoutError(("tmux",), 5.0)

        failed = await operator.send(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))

        assert failed.status is CommandStatus.REJECTED
        assert Hold.INTERVENTION not in operator.task(task_id).holds
        assert operator.runs.get_taken_over(task_id, Role.IMPLEMENTER) is None
        assert operator.runs.get_live(task_id, Role.IMPLEMENTER) is not None
        runner.failure = None

        retried = await operator.send(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))

        assert retried.status is CommandStatus.DONE
        assert Hold.INTERVENTION in operator.task(task_id).holds
        owned = operator.runs.get_taken_over(task_id, Role.IMPLEMENTER)
        assert owned is not None
        assert owned.id == run.id


async def test_a_turn_stopped_by_a_pause_is_recorded_as_stopped_not_left_running(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, _run):
        paused = await operator.send(Pause(task_id=task_id, now=True))

        turn_events = operator.events.since(
            0, kinds=[EventKind.TURN_STARTED, EventKind.TURN_STOPPED], task_id=task_id
        )

        assert paused.status is CommandStatus.DONE
        assert [event.kind for event in turn_events] == [
            EventKind.TURN_STARTED,
            EventKind.TURN_STOPPED,
        ]


async def test_replaying_a_take_over_never_respawns_its_live_interactive_pane(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, _run):
        sent = operator.queue.append(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))
        await wait_for_command(sent, operator.queue, operator.clock)
        live_pid = await operator.pane_pid(task_id, Role.IMPLEMENTER)

        replayed = await operator.replay(sent)

        assert replayed.status is CommandStatus.DONE
        assert await operator.pane_pid(task_id, Role.IMPLEMENTER) == live_pid


async def test_a_takeover_lost_with_the_tmux_server_is_handed_back_with_a_notified_event(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server, titled=True) as (operator, task_id, run):
        await operator.send(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))
        await tmux_server.run("kill-server", check=False)

        await operator.advance_until(
            lambda: bool(operator.events.since(0, kinds=[EventKind.HANDED_BACK], task_id=task_id))
        )

        lost = operator.events.since(0, kinds=[EventKind.TAKEOVER_LOST], task_id=task_id)
        assert [event.data["role"] for event in lost] == [Role.IMPLEMENTER.value]
        assert Notifier.wants(lost[0])
        assert Hold.INTERVENTION not in operator.task(task_id).holds
        assert operator.runs.get_taken_over(task_id, Role.IMPLEMENTER) is None
        resumed = operator.runs.get_live(task_id, Role.IMPLEMENTER)
        assert resumed is not None
        assert resumed.id == run.id

        async def retitled() -> bool:
            title = await operator.pane_title(task_id, Role.IMPLEMENTER)
            return title.startswith("Implementer") and "operator" not in title

        await wait_until(retitled, timeout=MEDIUM_WAIT_SECONDS)
        title = await operator.pane_title(task_id, Role.IMPLEMENTER)
        assert title.startswith("Implementer")
        assert "operator" not in title


@pytest.mark.parametrize("paused", [False, True], ids=["running", "paused"])
async def test_resume_is_rejected_while_a_role_is_taken_over(
    tmp_path: Path, tmux_server: TmuxServer, paused: bool
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, run):
        if paused:
            await operator.send(Pause(task_id=task_id))
        taken = await operator.send(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))
        assert taken.status is CommandStatus.DONE
        holds = operator.task(task_id).holds
        pid = await operator.pane_pid(task_id, Role.IMPLEMENTER)
        turns = operator.turns(task_id)

        resumed = await operator.send(Resume(task_id=task_id))

        assert resumed.status is CommandStatus.REJECTED
        assert operator.task(task_id).holds == holds
        assert await operator.pane_pid(task_id, Role.IMPLEMENTER) == pid
        owned = operator.runs.get_taken_over(task_id, Role.IMPLEMENTER)
        assert owned is not None
        assert (owned.id, owned.session_id) == (run.id, run.session_id)
        assert operator.run_ids(task_id) == [run.id]
        assert operator.turns(task_id) == turns


async def test_a_partial_hand_back_keeps_the_intervention_hold_until_the_last_role_returns(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, run):
        leader = operator.runs.start(task_id, Role.LEADER, FAKE_RUNG)
        operator.runs.set_session(leader.id, "leader-session", None)
        step = operator.task(task_id).step
        for role in (Role.IMPLEMENTER, Role.LEADER):
            taken = await operator.send(TakeOver(task_id=task_id, role=role))
            assert taken.status is CommandStatus.DONE
        turns = operator.turns(task_id)
        leader_pid = await operator.pane_pid(task_id, Role.LEADER)

        handed = await operator.send(HandBack(task_id=task_id, role=Role.IMPLEMENTER))

        assert handed.status is CommandStatus.DONE
        assert operator.task(task_id).holds == {Hold.INTERVENTION}
        assert operator.runs.get_taken_over(task_id, Role.LEADER) is not None
        assert await operator.pane_pid(task_id, Role.LEADER) == leader_pid
        assert operator.turns(task_id) == turns
        assert operator.task(task_id).step is step

        await operator.send(HandBack(task_id=task_id, role=Role.LEADER))
        await operator.advance_until(lambda: operator.task(task_id).step is not step)

        assert operator.task(task_id).holds == frozenset()
        resumed = operator.runs.get_live(task_id, Role.IMPLEMENTER)
        assert resumed is not None
        assert (resumed.id, resumed.session_id) == (run.id, run.session_id)


async def test_pause_survives_a_takeover_and_its_hand_back_until_resume(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, run):
        step = operator.task(task_id).step
        await operator.send(Pause(task_id=task_id))
        await operator.send(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))
        turns = operator.turns(task_id)

        await operator.send(HandBack(task_id=task_id, role=Role.IMPLEMENTER))

        assert operator.task(task_id).holds == {Hold.PAUSED}
        assert operator.turns(task_id) == turns
        assert operator.run_ids(task_id) == [run.id]

        resumed = await operator.send(Resume(task_id=task_id))
        assert resumed.status is CommandStatus.DONE
        await operator.advance_until(lambda: operator.task(task_id).step is not step)
        live = operator.runs.get_live(task_id, Role.IMPLEMENTER)
        assert live is not None
        assert (live.id, live.session_id) == (run.id, run.session_id)


async def _pane_color(tmux_server: TmuxServer, pane: str) -> str:
    result = await tmux_server.run("show-options", "-p", "-v", "-t", pane, PANE_COLOR_OPTION)
    return result.stdout.strip()


async def test_replaying_an_acknowledged_say_neither_duplicates_the_message_nor_its_event(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, _run):
        text = "use the new helper"
        sent = operator.queue.append(Say(task_id=task_id, role=Role.IMPLEMENTER, text=text))
        first = await wait_for_command(sent, operator.queue, operator.clock)

        replayed = await operator.replay(sent)

        assert (first.status, replayed.status) == (CommandStatus.DONE, CommandStatus.DONE)
        assert len(operator.message_files(task_id, text)) == 1
        queued = operator.events.since(0, kinds=[EventKind.OPERATOR_MESSAGE], task_id=task_id)
        assert len(queued) == 1


async def test_replaying_an_acknowledged_submit_returns_its_task_without_a_second_one(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, _task_id, _run):
        sent = operator.queue.append(Submit(title="once", request="once", mode=Mode.IMPLEMENT))
        first = await wait_for_command(sent, operator.queue, operator.clock)

        replayed = await operator.replay(sent)

        assert (first.status, replayed.status) == (CommandStatus.DONE, CommandStatus.DONE)
        assert replayed.result == first.result
        assert first.result is not None
        queued = operator.events.since(0, kinds=[EventKind.TASK_QUEUED])
        assert [event.task_id for event in queued].count(first.result["task_id"]) == 1


async def test_replaying_an_acknowledged_hand_back_is_a_no_op_success(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, run):
        await operator.send(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))
        sent = operator.queue.append(HandBack(task_id=task_id, role=Role.IMPLEMENTER))
        first = await wait_for_command(sent, operator.queue, operator.clock)

        replayed = await operator.replay(sent)

        assert (first.status, replayed.status) == (CommandStatus.DONE, CommandStatus.DONE)
        handed = operator.events.since(0, kinds=[EventKind.HANDED_BACK], task_id=task_id)
        assert len(handed) == 1
        assert len(operator.message_files(task_id, HAND_BACK_MESSAGE)) == 1
        live = operator.runs.get_live(task_id, Role.IMPLEMENTER)
        assert live is not None
        assert live.id == run.id


async def _acknowledged_twice(
    operator: _Operator, command: Command
) -> tuple[CommandOutcome, CommandOutcome]:
    sent = operator.queue.append(command)
    first = await wait_for_command(sent, operator.queue, operator.clock)
    return first, await operator.replay(sent)


async def test_replaying_an_acknowledged_retry_leaves_the_restarted_turn_running(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, _run):
        turns = operator.turns(task_id)
        sent = operator.queue.append(Retry(task_id=task_id))
        first = await wait_for_command(sent, operator.queue, operator.clock)
        await operator.advance_until(lambda: operator.turns(task_id) > turns)
        restarted_turns = operator.turns(task_id)

        replayed = await operator.replay(sent)

        assert (first.status, replayed.status) == (CommandStatus.DONE, CommandStatus.DONE)
        assert operator.task(task_id).status is not Status.QUEUED
        assert operator.turns(task_id) == restarted_turns
        assert len(operator.events.since(0, kinds=[EventKind.TASK_RETRIED])) == 1


async def test_task_retry_does_not_reuse_an_answer_after_its_consult_completed(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    question_a = "Which parser policy should I use?"
    question_b = "Which cache policy should I use?"
    operator_answer = "Keep the parser strict"
    async with _operator_session(
        tmp_path,
        tmux_server,
        implementer_script=[
            {"kind": "needs_decision", "question": question_a},
            {"kind": "needs_decision", "question": question_b},
        ],
        leader_script=[
            {
                "kind": "escalate",
                "question": "Which parser policy should the Operator choose?",
            },
            {"kind": "accept"},
            {"kind": "fail", "failure_kind": "auth"},
            {"kind": "accept"},
        ],
    ) as (operator, task_id, _run):
        escalations = EscalationStore(operator.connection, operator.clock)
        await operator.advance_until(lambda: bool(escalations.list_open()))
        [decision_escalation] = escalations.list_open()
        resolved = await operator.send(
            Resolve(
                escalation_id=decision_escalation.id,
                resolution=AnswerResolution(text=operator_answer),
            )
        )
        assert resolved.status is CommandStatus.DONE

        await operator.advance_until(
            lambda: (
                len(operator.events.since(0, kinds=[EventKind.ESCALATION], task_id=task_id)) >= 2
            )
        )
        open_escalations = escalations.list_open()
        assert any(
            escalation.reason is EscalationReason.AGENT_AUTH for escalation in open_escalations
        ), [(escalation.id, escalation.reason) for escalation in open_escalations]
        prompt_paths_before_retry = sorted(run_dir(tmp_path, task_id).glob("turns/*/prompt.md"))
        assert any(operator_answer in path.read_text() for path in prompt_paths_before_retry)
        turns_before_retry = operator.turns(task_id)
        retried = await operator.send(Retry(task_id=task_id))
        assert retried.status is CommandStatus.DONE

        def turn_prompts() -> list[Path]:
            return sorted(run_dir(tmp_path, task_id).glob("turns/*/prompt.md"))

        await operator.advance_until(lambda: operator.turns(task_id) > turns_before_retry)

        retry_prompt = turn_prompts()[-1].read_text()
        assert question_b in retry_prompt
        assert operator_answer not in retry_prompt


@dataclass(frozen=True)
class _Replay:
    command: Command
    event: EventKind
    applied: Callable[[Task], bool]


_REPLAYS = {
    "cancel": _Replay(
        Cancel(task_id="T-1"),
        EventKind.TASK_CANCELLED,
        lambda task: task.status is Status.CANCELLED,
    ),
    "set_rung": _Replay(
        SetRung(task_id="T-1", role=Role.IMPLEMENTER, rung=_SECOND_RUNG),
        EventKind.RUNG_CHANGED,
        lambda task: task.overrides[Role.IMPLEMENTER] == _SECOND_RUNG,
    ),
    "pause": _Replay(
        Pause(task_id="T-1", now=True),
        EventKind.HOLD_SET,
        lambda task: task.holds == frozenset({Hold.PAUSED}),
    ),
}


@pytest.mark.parametrize("replay", _REPLAYS.values(), ids=_REPLAYS.keys())
async def test_replaying_an_acknowledged_state_command_appends_no_second_event(
    tmp_path: Path, tmux_server: TmuxServer, replay: _Replay
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, _run):
        first, replayed = await _acknowledged_twice(operator, replay.command)

        assert (first.status, replayed.status) == (CommandStatus.DONE, CommandStatus.DONE)
        assert replay.applied(operator.task(task_id))
        assert len(operator.events.since(0, kinds=[replay.event])) == 1


async def test_replaying_a_take_over_whose_pane_was_lost_respawns_it_without_a_second_event(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _operator_session(tmp_path, tmux_server) as (operator, task_id, run):
        sent = operator.queue.append(TakeOver(task_id=task_id, role=Role.IMPLEMENTER))
        first = await wait_for_command(sent, operator.queue, operator.clock)
        pane = operator.task(task_id).panes[Role.IMPLEMENTER]
        await tmux_server.run("respawn-pane", "-k", "-t", pane, "/bin/sh")
        lost_pid = await operator.pane_pid(task_id, Role.IMPLEMENTER)

        replayed = await operator.replay(sent)

        assert (first.status, replayed.status) == (CommandStatus.DONE, CommandStatus.DONE)
        assert await operator.pane_pid(task_id, Role.IMPLEMENTER) != lost_pid
        assert len(operator.events.since(0, kinds=[EventKind.TAKEN_OVER])) == 1
        assert operator.task(task_id).holds == {Hold.INTERVENTION}
        owned = operator.runs.get_taken_over(task_id, Role.IMPLEMENTER)
        assert owned is not None
        assert owned.id == run.id


async def test_replaying_an_acknowledged_resolve_reports_it_without_a_second_event(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with _escalated_task(tmp_path, tmux_server) as escalated:
        operator = escalated.operator

        first, replayed = await _acknowledged_twice(
            operator,
            Resolve(escalation_id=escalated.escalation_id, resolution=CancelResolution()),
        )

        assert (first.status, replayed.status) == (CommandStatus.DONE, CommandStatus.DONE)
        assert operator.task(escalated.task.id).status is Status.CANCELLED
        assert escalated.resolved_events() == 1


@requires_enforced_permissions
@pytest.mark.parametrize(
    "command",
    [Cancel(task_id="T-1"), Resolve(escalation_id="E-1", resolution=CancelResolution())],
    ids=["cancel", "resolve"],
)
async def test_a_cleanup_failure_after_a_committed_cancel_does_not_reject_it(
    tmp_path: Path, tmux_server: TmuxServer, command: Cancel | Resolve
) -> None:
    async with _escalated_task(tmp_path, tmux_server) as escalated:
        locked = task_root(tmp_path, escalated.task.id) / "locked"
        locked.mkdir(parents=True)
        (locked / "file").write_text("x")
        locked.chmod(_READ_ONLY_DIRECTORY)
        try:
            outcome = await escalated.operator.send(command)
        finally:
            locked.chmod(_WRITABLE_DIRECTORY)

        assert outcome.status is CommandStatus.DONE
        assert escalated.operator.task(escalated.task.id).status is Status.CANCELLED
        faults = escalated.operator.events.since(0, kinds=[EventKind.ENGINE_FAULT])
        assert [fault.task_id for fault in faults] == [escalated.task.id]


_LOOSE_DIRECTORY = 0o755
_LOOSE_FILE = 0o644
_NO_GROUP_OR_OTHER = 0o077
_AGENT_OWNED = "fake_state"


def _modes_below(state_dir: Path) -> dict[Path, int]:
    modes: dict[Path, int] = {}
    for directory, subdirectories, names in state_dir.walk():
        if directory.name == _AGENT_OWNED:
            subdirectories.clear()
            continue
        files = [] if directory.name == "worktrees" else names
        subdirectories[:] = [] if directory.name == "worktrees" else subdirectories
        for path in (directory, *(directory / name for name in files)):
            if not path.is_symlink():
                modes[path] = stat.S_IMODE(path.stat().st_mode)
    return modes


async def test_a_running_engine_keeps_every_shikiru_file_and_directory_owner_only(
    tmp_path: Path, tmux_server: TmuxServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    await init_project_repo(tmp_path)
    state_dir = tmp_path / ".shikiru"
    old_run = state_dir / "runs" / "T-0"
    old_run.mkdir(parents=True)
    worktree_file = state_dir / "worktrees" / "T-0" / "src.py"
    worktree_file.parent.mkdir(parents=True)
    worktree_file.write_text("x = 1\n")
    old_log = old_run / "implementer" / "view.jsonl"
    old_log.parent.mkdir()
    old_log.write_text("{}\n")
    for path in (state_dir, state_dir / "runs", old_run, old_log.parent):
        path.chmod(_LOOSE_DIRECTORY)
    old_log.chmod(_LOOSE_FILE)
    worktree_file.chmod(_LOOSE_FILE)
    set_script(monkeypatch, [{"kind": "stall"}])
    clock = FakeClock(TASK_CREATED_AT)
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    engine = build_engine(
        tmp_path,
        engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT),
        clock=clock,
        tmux=tmux,
        registry=build_registry(),
    )
    connection = Database(state_dir / "state.db").connect_and_migrate()
    queue = CommandQueue(connection, clock)
    engine_task = asyncio.create_task(engine.run())
    submitted = await _submit(
        Submit(title="private", request="private", mode=Mode.IMPLEMENT), queue, clock
    )
    await _wait_for_session(RunStore(connection, clock), clock, submitted)
    new_view = run_dir(tmp_path, submitted) / "implementer" / "view.jsonl"

    async def viewed() -> bool:
        return new_view.exists()

    await wait_until_advancing(clock, viewed, MEDIUM_WAIT_SECONDS, step_seconds=0.25)
    modes = _modes_below(state_dir)
    await _append_and_wait(Stop(), queue, clock)
    await engine_task
    connection.close()

    assert {state_dir / "state.db-wal", state_dir / "logs" / "engine.log", new_view} <= modes.keys()
    for path, mode in {**modes, **_modes_below(state_dir)}.items():
        assert mode & _NO_GROUP_OR_OTHER == 0, (path, oct(mode))
        if path.is_dir():
            assert mode == _WRITABLE_DIRECTORY, (path, oct(mode))
    assert stat.S_IMODE(worktree_file.stat().st_mode) == _LOOSE_FILE


async def test_the_engine_log_rotates_at_the_configured_size_and_keeps_a_bounded_number_of_files(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    max_bytes, backups = 400, 2
    settings = engine_settings().model_copy(
        update={
            "logging": LoggingConfig(engine_log_max_bytes=max_bytes, engine_log_backups=backups)
        }
    )
    engine = build_engine(
        tmp_path, settings, tmux=build_tmux(tmux_server), registry=build_registry()
    )
    logger = logging.getLogger("shikiru.engine.test")
    for number in range(100):
        logger.error("line %03d %s", number, "x" * 40)
    engine.request_stop()
    await engine.run()

    logs = sorted((tmp_path / ".shikiru" / "logs").iterdir())
    assert [path.name for path in logs] == ["engine.log", "engine.log.1", "engine.log.2"]
    assert all(path.stat().st_size <= max_bytes for path in logs)
    assert all(stat.S_IMODE(path.stat().st_mode) & _NO_GROUP_OR_OTHER == 0 for path in logs)
    assert "line 099" in logs[0].read_text()
