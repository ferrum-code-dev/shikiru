"""Quota block reconciliation against real SQLite and the fake agent."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from shikiru.agents.contracts import FailureKind, QuotaWindow, Rung, Usage
from shikiru.domain.quota_scopes import agent_scope
from shikiru.domain.recovery import QUOTA_MARGIN, Failed, TurnCounters
from shikiru.domain.reports import ReportKind
from shikiru.domain.tasks import Role, Step
from shikiru.engine.agents import AgentPool
from shikiru.engine.quota_scopes import QuotaScopes
from shikiru.engine.recovery import TurnRecovery
from shikiru.engine.turn_execution import TurnExecution
from shikiru.operator.queries import OperatorQueries
from shikiru.process import SubprocessRunner
from shikiru.store.database import Database
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore
from shikiru.store.reader import StateReader
from shikiru.store.tasks import TaskStore
from tests.support.clock import FakeClock
from tests.support.dashboard import StubServices, state_views
from tests.support.engine import (
    build_reconciler,
    build_registry,
    build_writer,
    fake_engine_settings,
)
from tests.support.factories import TASK_CREATED_AT
from tests.support.store import seed_task

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.engine.quota_reconciler import QuotaReconciler
    from tests.support.store import Connection

_AGENT = "fake"
_BLOCK_LENGTH = timedelta(days=3)
_FIVE_HOUR_LENGTH = timedelta(hours=4)


def _reconciler(connection: Connection, clock: FakeClock) -> QuotaReconciler:
    settings = fake_engine_settings()
    return build_reconciler(
        quotas=QuotaStore(connection),
        agents=AgentPool(build_registry().create, SubprocessRunner(), settings, clock),
        events=EventLog(connection, clock),
        clock=clock,
        settings=settings,
    )


def test_an_older_available_reading_does_not_clear_a_block_over_newer_exhaustion(
    connection: Connection,
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    quotas = QuotaStore(connection)
    reset = clock.now() + _BLOCK_LENGTH
    quotas.block(_AGENT, reset + QUOTA_MARGIN, "quota", clock.now())
    older = clock.now() + timedelta(seconds=60)
    clock.advance(120)
    quotas.record(_AGENT, QuotaWindow("7d", 100.0, reset, clock.now()))
    clock.advance(60)

    _reconciler(connection, clock).observe(_AGENT, [QuotaWindow("7d", 0.0, reset, older)])

    assert quotas.block_for(_AGENT) is not None
    assert [window.used_pct for window in quotas.windows_for(_AGENT)] == [100.0]


def test_a_block_whose_causing_window_cannot_be_identified_stays_until_deadline(
    connection: Connection,
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    quotas = QuotaStore(connection)
    quotas.record(_AGENT, QuotaWindow("7d", 100.0, None, clock.now()))
    quotas.block(_AGENT, clock.now() + timedelta(hours=1), "quota", clock.now())
    clock.advance(60)
    five_hours = QuotaWindow("5h", 2.0, clock.now() + _FIVE_HOUR_LENGTH, clock.now())

    reconciler = _reconciler(connection, clock)
    reconciler.observe(_AGENT, [five_hours, QuotaWindow("7d", 0.0, None, clock.now())])

    assert quotas.block_for(_AGENT) is not None


def test_equal_or_higher_usage_and_other_window_drop_keep_the_block(
    connection: Connection,
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    quotas = QuotaStore(connection)
    five_hour_reset = clock.now() + _FIVE_HOUR_LENGTH
    weekly_reset = clock.now() + _BLOCK_LENGTH
    refusal_time = clock.now()
    quotas.record(_AGENT, QuotaWindow("5h", 30.0, five_hour_reset, refusal_time))
    quotas.record(_AGENT, QuotaWindow("7d", 99.0, weekly_reset, refusal_time))
    quotas.block(_AGENT, weekly_reset + QUOTA_MARGIN, "quota", refusal_time)
    reconciler = _reconciler(connection, clock)

    clock.advance(300)
    reconciler.observe(
        _AGENT,
        [
            QuotaWindow("5h", 0.0, five_hour_reset, clock.now()),
            QuotaWindow("7d", 99.0, weekly_reset, clock.now()),
        ],
    )
    assert quotas.block_for(_AGENT) is not None

    clock.advance(300)
    reconciler.observe(
        _AGENT,
        [
            QuotaWindow("5h", 0.0, five_hour_reset, clock.now()),
            QuotaWindow("7d", 99.5, weekly_reset, clock.now()),
        ],
    )
    assert quotas.block_for(_AGENT) is not None
    stored = {window.name: window for window in quotas.windows_for(_AGENT)}
    assert stored["7d"].used_pct == 99.0
    assert stored["7d"].observed_at == refusal_time
    assert stored["5h"].used_pct == 0.0


def test_lower_usage_on_the_causing_window_releases_the_block_early(
    connection: Connection,
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    quotas = QuotaStore(connection)
    five_hour_reset = clock.now() + _FIVE_HOUR_LENGTH
    quotas.record(_AGENT, QuotaWindow("5h", 99.47, five_hour_reset, clock.now()))
    quotas.block(_AGENT, five_hour_reset + QUOTA_MARGIN, "quota", clock.now())

    clock.advance(300)
    _reconciler(connection, clock).observe(
        _AGENT,
        [QuotaWindow("5h", 50.0, five_hour_reset, clock.now())],
    )

    assert quotas.block_for(_AGENT) is None
    assert [window.used_pct for window in quotas.windows_for(_AGENT)] == [50.0]


def test_refusal_reading_survives_non_releasing_probe_and_engine_restart(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    clock = FakeClock(TASK_CREATED_AT)
    five_hour_reset = clock.now() + _FIVE_HOUR_LENGTH
    refusal_time = clock.now()

    first = Database(db_path).connect_and_migrate()
    try:
        quotas = QuotaStore(first)
        quotas.record(_AGENT, QuotaWindow("5h", 99.47, five_hour_reset, refusal_time))
        quotas.block(_AGENT, five_hour_reset + QUOTA_MARGIN, "quota", refusal_time)
        clock.advance(300)
        _reconciler(first, clock).observe(
            _AGENT,
            [QuotaWindow("5h", 99.8, five_hour_reset, clock.now())],
        )
        first.commit()
        assert quotas.block_for(_AGENT) is not None
    finally:
        first.close()

    restarted = Database(db_path).connect_and_migrate()
    try:
        quotas = QuotaStore(restarted)
        reconciler = _reconciler(restarted, clock)
        clock.advance(300)
        reconciler.observe(_AGENT, [QuotaWindow("5h", 99.6, five_hour_reset, clock.now())])
        assert quotas.block_for(_AGENT) is not None

        clock.advance(300)
        reconciler.observe(_AGENT, [QuotaWindow("5h", 99.0, five_hour_reset, clock.now())])
        assert quotas.block_for(_AGENT) is None
        assert [window.used_pct for window in quotas.windows_for(_AGENT)] == [99.0]
    finally:
        restarted.close()


def test_active_block_displays_causing_window_as_full_in_status_and_dashboard(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    clock = FakeClock(TASK_CREATED_AT)
    five_hour_reset = clock.now() + _FIVE_HOUR_LENGTH
    weekly_reset = clock.now() + _BLOCK_LENGTH
    settings = fake_engine_settings()

    database = Database(db_path)
    connection = database.connect_and_migrate()
    reader = StateReader(database, clock)
    try:
        quotas = QuotaStore(connection)
        quotas.record(_AGENT, QuotaWindow("5h", 3.0, five_hour_reset, clock.now()))
        quotas.record(_AGENT, QuotaWindow("7d", 99.0, weekly_reset, clock.now()))
        quotas.block(_AGENT, weekly_reset + QUOTA_MARGIN, "quota", clock.now())
        connection.commit()

        queries = OperatorQueries(
            reader,
            project="demo",
            project_root=tmp_path,
            engine_up=lambda: True,
            max_parallel=2,
            pr_check_max_attempts=3,
            clock=clock,
            settings=settings,
            quota_scope_of=agent_scope,
        )
        status_windows = {
            window.name: window.used_pct for window in queries.status().quotas[_AGENT]
        }
        assert status_windows == {"5h": 3.0, "7d": 100.0}

        views = state_views(reader, tmp_path, clock, StubServices(), settings=settings)
        [agent_usage] = views.usage()
        dashboard_windows = {window.name: window.used_pct for window in agent_usage.quotas}
        assert dashboard_windows == {"5h": 3.0, "7d": 100.0}

        stored = {window.name: window.used_pct for window in quotas.windows_for(_AGENT)}
        assert stored == {"5h": 3.0, "7d": 99.0}

        quotas.clear_block(_AGENT)
        connection.commit()
        assert {window.name: window.used_pct for window in queries.status().quotas[_AGENT]} == {
            "5h": 3.0,
            "7d": 99.0,
        }
        [cleared_usage] = views.usage()
        assert {window.name: window.used_pct for window in cleared_usage.quotas} == {
            "5h": 3.0,
            "7d": 99.0,
        }
    finally:
        reader.close()
        connection.close()


def test_no_refusal_reading_block_records_later_readings_for_stale_and_missing_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "state.db"
    clock = FakeClock(TASK_CREATED_AT)
    reset = clock.now() + _BLOCK_LENGTH
    settings = fake_engine_settings()

    database = Database(db_path)
    connection = database.connect_and_migrate()
    reader = StateReader(database, clock)
    try:
        quotas = QuotaStore(connection)
        reconciler = _reconciler(connection, clock)

        quotas.record(_AGENT, QuotaWindow("7d", 60.0, reset, clock.now() - timedelta(hours=1)))
        quotas.block(_AGENT, reset + QUOTA_MARGIN, "quota", clock.now())
        clock.advance(60)
        reconciler.observe(_AGENT, [QuotaWindow("7d", 97.0, reset, clock.now())])
        assert quotas.block_for(_AGENT) is not None
        assert [window.used_pct for window in quotas.windows_for(_AGENT)] == [97.0]

        quotas.clear_block(_AGENT)
        connection.execute("DELETE FROM quotas")
        quotas.block(_AGENT, reset + QUOTA_MARGIN, "quota", clock.now())
        clock.advance(60)
        reconciler.observe(_AGENT, [QuotaWindow("7d", 97.0, reset, clock.now())])
        connection.commit()
        assert quotas.block_for(_AGENT) is not None
        assert [window.used_pct for window in quotas.windows_for(_AGENT)] == [97.0]

        queries = OperatorQueries(
            reader,
            project="demo",
            project_root=tmp_path,
            engine_up=lambda: True,
            max_parallel=2,
            pr_check_max_attempts=3,
            clock=clock,
            settings=settings,
            quota_scope_of=agent_scope,
        )
        assert {window.name: window.used_pct for window in queries.status().quotas[_AGENT]} == {
            "7d": 100.0
        }
    finally:
        reader.close()
        connection.close()


async def test_repeated_refusal_during_active_block_updates_refusal_baseline(
    connection: Connection,
    tmp_path: Path,
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = fake_engine_settings()
    pool = AgentPool(build_registry().create, SubprocessRunner(), settings, clock)
    quotas = QuotaStore(connection)
    events = EventLog(connection, clock)
    reconciler = build_reconciler(
        quotas=quotas,
        agents=pool,
        events=events,
        clock=clock,
        settings=settings,
    )
    recovery = TurnRecovery(
        tasks=TaskStore(connection, clock),
        events=events,
        quota=quotas,
        reconciler=reconciler,
        scopes=QuotaScopes(pool),
        clock=clock,
        writer=build_writer(connection, clock, tmp_path),
        settings=settings,
    )
    first_task = seed_task(connection, clock, title="first refusal")
    second_task = seed_task(connection, clock, title="second refusal")
    rung = Rung(agent=_AGENT, model="fake-1", effort=None)
    no_usage = Usage(0, 0, 0, 0, None, "unknown", None)
    turn_dir = tmp_path / "turn"
    turn_dir.mkdir()
    reset = clock.now() + _FIVE_HOUR_LENGTH

    first_reading = (QuotaWindow("5h", 99.0, reset, clock.now()),)
    reconciler.observe(_AGENT, first_reading)
    await recovery.recover(
        first_task,
        Step.IMPLEMENT,
        Role.IMPLEMENTER,
        TurnExecution(
            result=Failed(kind=FailureKind.QUOTA, resets_at=reset, message="quota exhausted"),
            task_id=first_task.id,
            role=Role.IMPLEMENTER,
            turn_dir=turn_dir,
            rung=rung,
            run_id=1,
            usage_before=no_usage,
            usage_after=no_usage,
            kind=ReportKind.IMPLEMENTATION,
            quota_windows=first_reading,
        ),
        TurnCounters(),
    )
    assert quotas.block_for(_AGENT) is not None

    clock.advance(300)
    second_reading = (QuotaWindow("5h", 99.0, reset, clock.now()),)
    reconciler.observe(_AGENT, second_reading)
    await recovery.recover(
        second_task,
        Step.IMPLEMENT,
        Role.IMPLEMENTER,
        TurnExecution(
            result=Failed(kind=FailureKind.QUOTA, resets_at=reset, message="quota exhausted"),
            task_id=second_task.id,
            role=Role.IMPLEMENTER,
            turn_dir=turn_dir,
            rung=rung,
            run_id=2,
            usage_before=no_usage,
            usage_after=no_usage,
            kind=ReportKind.IMPLEMENTATION,
            quota_windows=second_reading,
        ),
        TurnCounters(),
    )
    assert quotas.block_for(_AGENT) is not None
    assert [window.observed_at for window in quotas.windows_for(_AGENT)] == [clock.now()]

    clock.advance(60)
    reconciler.observe(_AGENT, [QuotaWindow("5h", 10.0, reset, clock.now())])
    assert quotas.block_for(_AGENT) is None
