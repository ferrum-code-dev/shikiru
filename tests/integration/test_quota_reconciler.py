"""Quota block reconciliation against real SQLite and the fake agent."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from shikiru.agents.contracts import QuotaWindow
from shikiru.domain.quota_scopes import agent_scope
from shikiru.domain.recovery import QUOTA_MARGIN
from shikiru.engine.agents import AgentPool
from shikiru.operator.queries import OperatorQueries
from shikiru.process import SubprocessRunner
from shikiru.store.database import Database
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore
from shikiru.store.reader import StateReader
from tests.support.clock import FakeClock
from tests.support.dashboard import StubServices, state_views
from tests.support.engine import build_reconciler, build_registry, fake_engine_settings
from tests.support.factories import TASK_CREATED_AT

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
