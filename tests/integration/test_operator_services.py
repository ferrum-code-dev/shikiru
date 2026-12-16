from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import QuotaWindow, Usage
from shikiru.bootstrap import build_operator
from shikiru.cli.app import status_loop
from shikiru.cli.context import CliState
from shikiru.cli.render import status_renderable
from shikiru.config.loader import load_settings
from shikiru.domain.commands import (
    COMMAND_POLL_SECONDS,
    CommandStatus,
    Prioritize,
    ResolutionKind,
    Submit,
)
from shikiru.domain.engine_uptime import ENGINE_PID_FIELD, ENGINE_PROCESS_STARTED_AT_FIELD
from shikiru.domain.escalation import RESOLUTION_CONSEQUENCES
from shikiru.domain.events import EventKind
from shikiru.domain.reports import ConsultAnswer
from shikiru.domain.steps import Transition, first_step
from shikiru.domain.tasks import EscalationReason, Hold, RepoState, Role, Status, Step
from shikiru.engine.daemon import EngineLock
from shikiru.errors import DatabaseError
from shikiru.operator.commands import (
    COMMAND_ACK_WAIT_SECONDS,
    AckStatus,
    OperatorCommands,
)
from shikiru.operator.events import EventFeed
from shikiru.operator.queries import PEEK_TAIL_LINES, OperatorQueries, OperatorQueryError
from shikiru.paths import engine_lock_path, run_dir, state_db_path
from shikiru.store.commands import CommandQueue
from shikiru.store.database import Database, transaction
from shikiru.store.escalations import EscalationStore
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore
from shikiru.store.runs import RunStore
from shikiru.store.tasks import TaskStore
from shikiru.view_log import view_log_path
from shikiru.workspace.reports import InvalidTurnReportError
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.escalations import seed_escalation
from tests.support.factories import LEADER_RUNG, LEADER_RUNG_2
from tests.support.render import plain_text, task_text
from tests.support.store import seed_task
from tests.support.waiting import scaled, wait_until

_TIMEOUT_1_0_SECONDS = 1.0
LOCKED_DATABASE_WAIT_MILLISECONDS = 50

if TYPE_CHECKING:
    from shikiru.store.reader import StateReader
    from tests.support.store import Connection

pytestmark = pytest.mark.asyncio

START = datetime(2026, 1, 1, tzinfo=UTC)
STATUS_UPTIME_SECONDS = 12


async def test_commands_report_queued_when_engine_is_down(connection: Connection) -> None:
    clock = FakeClock(START)
    queue = CommandQueue(connection, clock)
    commands = OperatorCommands(queue, clock, engine_up=lambda: False)

    ack = await commands.submit_task("queued request")

    assert ack.status is AckStatus.QUEUED
    assert ack.message
    assert ack.result == {"task_id": "T-1"}
    assert len(queue.pending()) == 1


async def test_submit_command_keeps_an_operator_selected_branch(connection: Connection) -> None:
    clock = FakeClock(START)
    queue = CommandQueue(connection, clock)
    commands = OperatorCommands(queue, clock, engine_up=lambda: False)

    await commands.submit_task("queued request", branch="users/alex")

    command = queue.pending()[0].command
    assert isinstance(command, Submit)
    assert command.task_id == "T-1"
    assert command.branch == "users/alex"


async def test_commands_distinguish_ack_timeout_from_engine_down(
    connection: Connection, reader: StateReader
) -> None:
    clock = FakeClock(START)
    queue = CommandQueue(connection, clock)
    down_ack = await OperatorCommands(queue, clock, engine_up=lambda: False).submit_task(
        "engine down"
    )
    commands = OperatorCommands(queue, clock, engine_up=lambda: True)
    pending = asyncio.create_task(commands.send(Prioritize(task_id="T-1", priority=5)))

    await wait_until(clock.has_pending_sleep, timeout=_TIMEOUT_1_0_SECONDS)
    clock.advance(COMMAND_ACK_WAIT_SECONDS)
    ack = await pending

    assert ack.status is AckStatus.QUEUED
    assert ack.message
    assert down_ack.message
    assert ack.message != down_ack.message
    applied_result = {"priority": 5}
    queue.mark_done(ack.id, applied_result)
    stored = reader.command_status(ack.id)
    assert stored is not None
    assert stored.status is CommandStatus.DONE
    assert stored.result == applied_result


async def test_commands_return_done_ack_after_engine_marks_command(
    connection: Connection,
) -> None:
    clock = FakeClock(START)
    queue = CommandQueue(connection, clock)
    commands = OperatorCommands(queue, clock, engine_up=lambda: True)
    pending = asyncio.create_task(commands.send(Prioritize(task_id="T-1", priority=5)))

    await wait_until(clock.has_pending_sleep, timeout=_TIMEOUT_1_0_SECONDS)
    queued = queue.pending()[0]
    queue.mark_done(queued.id, {"accepted": True})
    clock.advance(COMMAND_POLL_SECONDS)
    ack = await pending

    assert ack.status is AckStatus.DONE
    assert ack.result == {"accepted": True}


async def test_a_command_queued_while_the_database_is_locked_fails_as_a_shikiru_error(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "state.db")
    holder = database.connect_and_migrate()
    client = database.connect_and_migrate()
    client.execute(f"PRAGMA busy_timeout = {round(scaled(LOCKED_DATABASE_WAIT_MILLISECONDS))}")
    clock = FakeClock(START)
    commands = OperatorCommands(CommandQueue(client, clock), clock, engine_up=lambda: True)

    with transaction(holder, immediate=True), pytest.raises(DatabaseError):
        await commands.submit_task("while locked")

    assert CommandQueue(client, clock).pending() == []
    holder.close()
    client.close()


def _queries(
    project_root: Path, reader: StateReader, clock: FakeClock | None = None
) -> OperatorQueries:
    return OperatorQueries(
        reader,
        project="demo",
        project_root=project_root,
        engine_up=lambda: False,
        max_parallel=2,
        pr_check_max_attempts=3,
        clock=clock or FakeClock(START),
    )


def _record_status_quota_windows(connection: Connection) -> None:
    quotas = QuotaStore(connection)
    for agent, name, used_pct in (
        ("codex", "5h", 42.5),
        ("codex", "7d", 28.0),
        ("claude", "5h", 52.0),
        ("claude", "7d", 20.0),
    ):
        quotas.record(
            agent,
            QuotaWindow(name=name, used_pct=used_pct, resets_at=None, observed_at=START),
        )


def _write_status_task_evidence(project_root: Path, task_id: str) -> Path:
    turns_dir = project_root / ".shikiru" / "runs" / task_id / "turns"
    reports = (
        (
            "01-triage-i0",
            "triage",
            (
                '{"title":"triage","mode":"implement","complexity":"normal",'
                '"acceptance_criteria":[],"references":[]}'
            ),
        ),
        (
            "02-implement-i0",
            "implementation",
            (
                '{"status":"completed","summary":"latest implementation",'
                '"commits":[],"tests":[],"trackers_updated":false,"risks":[]}'
            ),
        ),
    )
    for turn, kind, report in reports:
        turn_dir = turns_dir / turn
        turn_dir.mkdir(parents=True)
        (turn_dir / "report.kind").write_text(kind)
        (turn_dir / "report.json").write_text(report)
    engine_output = project_root / ".shikiru" / "logs" / "engine.out"
    engine_output.parent.mkdir(parents=True)
    engine_output.write_text("startup failed")
    return engine_output


async def test_status_uptime_uses_live_engine_lock_and_recorded_start_event(
    tmp_path: Path,
) -> None:
    write_minimal_project(tmp_path)
    clock = FakeClock(START)
    services = build_operator(tmp_path, load_settings(tmp_path), clock=clock)
    connection = Database(state_db_path(tmp_path)).connect_and_migrate()
    lock_path = engine_lock_path(tmp_path)

    try:
        with EngineLock(lock_path) as lock:
            EventLog(connection, clock).append(
                EventKind.ENGINE_STARTED,
                message="engine started",
                data={
                    ENGINE_PID_FIELD: lock.identity.pid,
                    ENGINE_PROCESS_STARTED_AT_FIELD: lock.identity.started_at,
                },
            )
            clock.advance(STATUS_UPTIME_SECONDS)

            assert services.queries.status().engine_up
            assert services.queries.current_engine_uptime_seconds() == STATUS_UPTIME_SECONDS

        assert not services.queries.status().engine_up
        assert services.queries.current_engine_uptime_seconds() is None
    finally:
        connection.close()
        services.close()


async def test_status_shows_an_expired_full_window_as_unknown_and_keeps_the_stored_reading(
    connection: Connection, reader: StateReader, tmp_path: Path
) -> None:
    clock = FakeClock(START)
    QuotaStore(connection).record(
        "codex",
        QuotaWindow(
            name="5h",
            used_pct=100.0,
            resets_at=START + timedelta(hours=1),
            observed_at=START,
        ),
    )
    clock.advance(timedelta(hours=2).total_seconds())

    output = plain_text(
        status_renderable(
            _queries(tmp_path, reader, clock).human_status(),
            width=80,
            uptime_seconds=None,
            quota_warn_pct=50,
            quota_alert_pct=90,
        )
    )

    assert "--% resets unknown" in output
    assert "100%" not in output
    assert reader.list_quotas(["codex"])["codex"][0].used_pct == 100.0


async def test_status_watch_redraws_when_a_quota_reset_passes_without_a_state_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_minimal_project(tmp_path)
    clock = FakeClock(START)
    services = build_operator(tmp_path, load_settings(tmp_path), clock=clock)
    connection = Database(state_db_path(tmp_path)).connect_and_migrate()
    QuotaStore(connection).record(
        "codex",
        QuotaWindow(
            name="5h",
            used_pct=100.0,
            resets_at=START + timedelta(hours=1),
            observed_at=START,
        ),
    )
    watcher = asyncio.create_task(
        status_loop(
            services,
            CliState(project=str(tmp_path), json_output=False, overrides=()),
            True,
            quota_warn_pct=50,
            quota_alert_pct=90,
            clock=clock,
        )
    )
    redraws: list[str] = []

    def drain() -> str:
        redraws.append(capsys.readouterr().out)
        return "".join(redraws)

    try:
        await wait_until(lambda: "100%" in drain(), timeout=_TIMEOUT_1_0_SECONDS)
        redraws.clear()
        await wait_until(clock.has_pending_sleep, timeout=_TIMEOUT_1_0_SECONDS)

        clock.advance(timedelta(hours=2).total_seconds())

        await wait_until(lambda: "5h" in drain(), timeout=_TIMEOUT_1_0_SECONDS)
        output = "".join(redraws)
        assert "--% resets unknown" in output
        assert "100%" not in output
    finally:
        watcher.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watcher
        connection.close()
        services.close()


async def test_status_uses_dispatch_order_and_excludes_escalated_slots(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
) -> None:
    clock = FakeClock(START)
    first = seed_task(connection, clock, title="first", priority=1)
    second = seed_task(connection, clock, title="second", priority=9)
    third = seed_task(connection, clock, title="third", priority=0)
    queued_task = seed_task(connection, clock, title="priority", priority=5)
    escalated_task = seed_task(connection, clock, title="escalated")
    tasks = TaskStore(connection, clock)
    tasks.set_requeued(first.id)
    tasks.apply_transition(second.id, first_step(second))
    tasks.set_slot(second.id, 1)
    escalated = Transition.stay(escalated_task, step=escalated_task.step, status=Status.ESCALATED)
    tasks.apply_transition(escalated_task.id, escalated)
    tasks.set_slot(escalated_task.id, 2)

    view = _queries(tmp_path, reader).status()

    assert [task.id for task in view.queued_tasks] == [first.id, queued_task.id, third.id]
    assert [task.id for task in view.active_tasks] == [second.id, escalated_task.id]
    assert view.slots.active == 1


async def test_task_detail_contains_events_reports_branches_and_sessions(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
) -> None:
    clock = FakeClock(START)
    task = seed_task(connection, clock, title="literal [bold red] detail")
    other = seed_task(connection, clock, title="other project task")
    tasks = TaskStore(connection, clock)
    tasks.apply_transition(
        task.id,
        Transition.stay(task, step=Step.TRIAGE, status=Status.ESCALATED),
    )
    tasks.set_slot(task.id, 1)
    tasks.set_holds(task.id, frozenset({Hold.INTERVENTION}))
    branch = "shikiru/" + "very-long-branch-name-" * 5
    base_sha = "a" * 40
    tasks.set_repo(
        task.id,
        RepoState(base="main", base_ref="refs/heads/main", base_sha=base_sha, branch=branch),
    )
    tasks.apply_transition(
        other.id,
        Transition.stay(other, step=Step.TRIAGE, status=Status.RUNNING),
    )
    tasks.set_slot(other.id, 0)
    events = EventLog(connection, clock)
    events.append(
        EventKind.TASK_QUEUED,
        task_id=task.id,
        message="queued",
    )
    question = "Keep the parser strict?"
    escalation_headline = (
        f"{task.id} · {Step.TRIAGE.value} · {EscalationReason.DECISION_REQUIRED.value}: {question}"
    )
    events.append(
        EventKind.ESCALATION,
        task_id=task.id,
        message=f"{escalation_headline} · diagnostic detail: distinct event fact",
    )
    EscalationStore(connection, clock).open(
        task.id,
        step=Step.TRIAGE,
        reason=EscalationReason.DECISION_REQUIRED,
        headline=escalation_headline,
        packet_path="runs/T-1/escalations/E-1.md",
        options=(),
    )
    runs = RunStore(connection, clock)
    task_run = runs.start(task.id, Role.LEADER, LEADER_RUNG)
    runs.set_session(task_run.id, "session-with-a-long-id", None)
    usage_run = runs.start(other.id, Role.LEADER, LEADER_RUNG_2)
    runs.record_usage(usage_run.id, Usage(100, 50, 0, 0, 0.42, "billed", None))
    estimate_run = runs.start(other.id, Role.IMPLEMENTER, LEADER_RUNG_2)
    runs.record_usage(estimate_run.id, Usage(30, 10, 0, 0, 0.21, "api_equivalent", None))
    runs.start(other.id, Role.HELPER, LEADER_RUNG_2)
    connection.execute("UPDATE runs SET usage_reported = NULL WHERE id = ?", (usage_run.id,))
    _record_status_quota_windows(connection)
    engine_output = _write_status_task_evidence(tmp_path, task.id)

    queries = _queries(tmp_path, reader, clock)
    detail = queries.get_task(task.id)

    assert detail is not None
    assert len(detail.events) == 2
    assert detail.model_dump(mode="json")["reports"] == [
        {
            "turn": "01-triage-i0",
            "kind": "triage",
            "source": "agent",
            "data": {
                "title": "triage",
                "mode": "implement",
                "complexity": "normal",
                "acceptance_criteria": [],
                "references": [],
                "escalation": None,
            },
        },
        {
            "turn": "02-implement-i0",
            "kind": "implementation",
            "source": "agent",
            "data": {
                "status": "completed",
                "summary": "latest implementation",
                "commits": [],
                "tests": [],
                "trackers_updated": False,
                "risks": [],
                "question": "",
            },
        },
    ]
    project_outputs = {
        width: plain_text(
            status_renderable(
                queries.human_status(),
                width=width,
                uptime_seconds=None,
                quota_warn_pct=50,
                quota_alert_pct=90,
            ),
            width=width,
        )
        for width in (80, 60, 40)
    }
    task_outputs = {width: task_text(queries, task.id, width=width) for width in (80, 60, 40)}
    project_compact = {width: "".join(output.split()) for width, output in project_outputs.items()}
    task_compact = {width: "".join(output.split()) for width, output in task_outputs.items()}

    project_facts = (
        "T-1",
        "T-2",
        "unknown",
        str(engine_output),
        "codex",
        "claude",
        "42%",
        "28%",
        "52%",
        "20%",
    )
    missing_project_facts = {
        width: [
            "".join(fact.split()) for fact in project_facts if "".join(fact.split()) not in output
        ]
        for width, output in project_compact.items()
    }
    assert all(not facts for facts in missing_project_facts.values()), missing_project_facts
    task_facts = (
        "T-1 · literal [bold red] detail",
        "Escalated",
        "Triaging",
        "Leader",
        "intervention",
        question,
        "02-implement-i0 · implementation · completed: latest implementation",
        "2026-01-01T00:00:00+00:00",
        "escalation",
        "diagnostic detail: distinct event fact",
        branch,
        f"{branch} → main",
        "base sha a",
        "refs/heads/main",
        base_sha,
        "Leader",
        "session-with-a-long-id",
        "claude/opus",
        "live",
    )
    missing_task_facts = {
        width: ["".join(fact.split()) for fact in task_facts if "".join(fact.split()) not in output]
        for width, output in task_compact.items()
    }
    assert all(not facts for facts in missing_task_facts.values()), missing_task_facts
    assert all("01-triage-i0" not in output for output in task_compact.values())
    assert all("task_queued" not in output for output in task_compact.values())
    assert all(output.count(question) == 1 for output in task_outputs.values())
    assert all(
        output.index(question)
        < output.index("latest implementation")
        < output.index("diagnostic detail: distinct event fact")
        for output in task_outputs.values()
    )
    assert all(
        not any(
            "".join(fact.split()) in output
            for fact in ("T-2", "codex", "reset unknown", str(engine_output))
        )
        and "acting" not in output
        for output in task_compact.values()
    )


async def test_task_detail_uses_a_valid_helper_rebuild_when_agent_report_is_invalid(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
) -> None:
    clock = FakeClock(START)
    task = seed_task(connection, clock, title="helper detail")
    turn_dir = tmp_path / ".shikiru" / "runs" / task.id / "turns" / "01-consult-i0"
    turn_dir.mkdir(parents=True)
    (turn_dir / "report.kind").write_text("consult")
    (turn_dir / "report.json").write_text("invalid")
    helper = ConsultAnswer(decision="answer", answer="Use the safe path")
    (turn_dir / "helper.json").write_text(helper.model_dump_json())

    detail = _queries(tmp_path, reader).get_task(task.id)

    assert detail is not None
    assert detail.model_dump(mode="json")["reports"] == [
        {
            "turn": "01-consult-i0",
            "kind": "consult",
            "source": "agent",
            "data": helper.model_dump(mode="json"),
        }
    ]


async def test_task_detail_surfaces_a_corrupt_report(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
) -> None:
    clock = FakeClock(START)
    task = seed_task(connection, clock, title="corrupt detail")
    turn_dir = tmp_path / ".shikiru" / "runs" / task.id / "turns" / "01-consult-i0"
    turn_dir.mkdir(parents=True)
    (turn_dir / "report.kind").write_text("consult")
    (turn_dir / "report.json").write_text("invalid")

    queries = _queries(tmp_path, reader)
    with pytest.raises(InvalidTurnReportError):
        queries.get_task(task.id)

    output = task_text(queries, task.id, width=80)

    assert task.id in output
    assert "invalid JSON in report" in output


async def test_missing_packet_and_session_are_operator_errors(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
) -> None:
    clock = FakeClock(START)
    task = seed_task(connection, clock, title="peek")
    escalation = EscalationStore(connection, clock).open(
        task.id,
        step=None,
        reason=EscalationReason.DECISION_REQUIRED,
        headline="question",
        packet_path="missing.packet",
        options=(),
    )
    queries = _queries(tmp_path, reader)

    view = queries.get_escalation(escalation.id)
    assert view is not None
    assert view.packet is None
    assert view.packet_error is not None
    assert view.question is None
    assert view.agent_options == []
    assert {resolution.kind for resolution in view.resolutions} == {ResolutionKind.ANSWER}
    assert view.escalation.id == escalation.id
    assert view.escalation.task_id == task.id
    assert view.escalation.headline == "question"
    assert queries.escalation_resolution_disabled_reason(escalation.id) is not None
    TaskStore(connection, clock).apply_transition(
        task.id,
        Transition.escalate(task, EscalationReason.DECISION_REQUIRED, step=Step.CONSULT),
    )
    assert queries.escalation_resolution_disabled_reason(escalation.id) is None
    with pytest.raises(OperatorQueryError):
        queries.peek_session(task.id)


async def test_escalation_view_reads_agent_options_and_resolutions_from_packet(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
) -> None:
    clock = FakeClock(START)
    task = seed_task(connection, clock, title="decide")
    escalation, packet = seed_escalation(
        connection,
        clock,
        task.id,
        tmp_path,
        EscalationReason.DECISION_REQUIRED,
        needs_input=True,
    )

    view = _queries(tmp_path, reader).get_escalation(escalation.id)

    assert view is not None
    assert view.packet == packet
    assert view.packet_error is None
    assert view.question == "Which behavior should remain?"
    assert [
        (option.label, option.recommended, option.needs_input) for option in view.agent_options
    ] == [("Keep existing behavior", True, False), ("Change behavior", False, True)]
    assert [(item.kind, item.recommended) for item in view.resolutions] == [
        (ResolutionKind.ANSWER, True),
        (ResolutionKind.CANCEL, False),
    ]
    assert view.resolutions[0].consequences == RESOLUTION_CONSEQUENCES[ResolutionKind.ANSWER]


async def test_escalation_without_agent_proposal_lists_only_resolutions(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
) -> None:
    clock = FakeClock(START)
    task = seed_task(connection, clock, title="decide")
    escalation, _ = seed_escalation(
        connection,
        clock,
        task.id,
        tmp_path,
        EscalationReason.DECISION_REQUIRED,
        with_agent_request=False,
    )

    view = _queries(tmp_path, reader).get_escalation(escalation.id)

    assert view is not None
    assert view.packet_error is None
    assert view.question == "Which behavior should remain?"
    assert view.agent_options == []
    assert [(item.kind, item.recommended) for item in view.resolutions] == [
        (ResolutionKind.ANSWER, True),
        (ResolutionKind.CANCEL, False),
    ]


async def test_unparsable_packet_keeps_its_text_and_leaves_decision_fields_empty(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
) -> None:
    clock = FakeClock(START)
    task = seed_task(connection, clock, title="decide")
    escalation, _ = seed_escalation(
        connection, clock, task.id, tmp_path, EscalationReason.DECISION_REQUIRED
    )
    packet = "This file is not an escalation packet.\n"
    await asyncio.to_thread(Path(escalation.packet_path).write_text, packet)

    view = _queries(tmp_path, reader).get_escalation(escalation.id)

    assert view is not None
    assert view.packet == packet
    assert view.packet_error is None
    assert view.question is None
    assert view.agent_options == []
    assert {resolution.kind for resolution in view.resolutions} == {
        ResolutionKind.ANSWER,
        ResolutionKind.CANCEL,
    }


async def test_peek_reads_latest_run_and_view_log_tail(
    tmp_path: Path,
    connection: Connection,
    reader: StateReader,
) -> None:
    clock = FakeClock(START)
    task = seed_task(connection, clock, title="peek")
    runs = RunStore(connection, clock)
    stale = runs.start(task.id, Role.LEADER, LEADER_RUNG)
    runs.set_last_message(stale.id, "old")
    current = runs.start(task.id, Role.LEADER, LEADER_RUNG_2)
    runs.set_last_message(current.id, "latest")
    log = view_log_path(run_dir(tmp_path, task.id), Role.LEADER.value)
    log.parent.mkdir(parents=True)
    log.write_text("".join(f"line-{index}\n" for index in range(PEEK_TAIL_LINES + 5)))

    view = _queries(tmp_path, reader).peek_session(task.id, Role.LEADER)

    assert view is not None
    pane = view.panes[Role.LEADER.value]
    assert (pane.agent, pane.last_message) == (LEADER_RUNG_2.agent, "latest")
    assert pane.view == [f"line-{index}" for index in range(5, PEEK_TAIL_LINES + 5)]


async def test_event_feed_filters_and_zero_timeout_are_bounded(
    connection: Connection,
    reader: StateReader,
) -> None:
    clock = FakeClock(START)
    task = seed_task(connection, clock, title="events")
    event_log = EventLog(connection, clock)
    first = event_log.append(EventKind.TASK_QUEUED, task_id=task.id, message="queued")
    event_log.append(EventKind.TASK_DONE, task_id=task.id, message="done")
    feed = EventFeed(reader, clock)

    events = feed.read(first.id - 1, kinds=(EventKind.TASK_DONE,), task=task.id)
    waited = await feed.wait(first.id + 1, task=task.id, timeout=0)

    assert [event.kind for event in events] == [EventKind.TASK_DONE]
    assert waited == []


async def test_status_reports_how_many_run_directories_exist_and_their_size(
    connection: Connection, reader: StateReader, tmp_path: Path
) -> None:
    del connection
    for task_id, content in (("T-1", b"abc"), ("T-2", b"defgh")):
        evidence = run_dir(tmp_path, task_id) / "turns" / "1" / "evidence.log"
        evidence.parent.mkdir(parents=True)
        evidence.write_bytes(content)

    usage = _queries(tmp_path, reader).status().run_directories

    assert (usage.directories, usage.size_bytes) == (2, len(b"abc") + len(b"defgh"))
