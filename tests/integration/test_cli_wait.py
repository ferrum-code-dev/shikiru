from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from shikiru.bootstrap import build_operator
from shikiru.cli.escalation import wait_until_open
from shikiru.cli.escalation import wait_until_settled as wait_until_resolved
from shikiru.cli.task import wait_until_settled
from shikiru.config.loader import load_settings
from shikiru.domain.escalation import EscalationStatus, options_for
from shikiru.domain.steps import Transition
from shikiru.domain.tasks import EscalationReason, Status, Step
from shikiru.errors import EXIT_WAIT_TIMEOUT, WaitTimeoutError
from shikiru.operator.queries import EscalationNotFoundError, TaskNotFoundError
from shikiru.paths import state_db_path
from shikiru.store.database import Database
from shikiru.store.escalations import EscalationStore
from shikiru.store.reader import DASHBOARD_CHANGE_POLL_SECONDS
from shikiru.store.tasks import TaskStore
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.store import seed_task
from tests.support.waiting import (
    SHORT_WAIT_SECONDS,
    finish_within,
    wait_until,
    wait_until_advancing,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from shikiru.operator.services import OperatorServices
    from tests.support.store import Connection

pytestmark = pytest.mark.asyncio

START = datetime(2026, 1, 1, tzinfo=UTC)
TIMEOUT_SECONDS = 3.0


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(START)


@pytest.fixture
def services(tmp_path: Path, clock: FakeClock) -> Iterator[OperatorServices]:
    write_minimal_project(tmp_path)
    operator = build_operator(tmp_path, load_settings(tmp_path), clock=clock)
    try:
        yield operator
    finally:
        operator.close()


@pytest.fixture
def connection(tmp_path: Path) -> Iterator[Connection]:
    opened = Database(state_db_path(tmp_path)).connect_and_migrate()
    try:
        yield opened
    finally:
        opened.close()


def _set_status(connection: Connection, clock: FakeClock, task_id: str, status: Status) -> None:
    tasks = TaskStore(connection, clock)
    task = tasks.require(task_id)
    tasks.apply_transition(task_id, Transition.stay(task, step=Step.IMPLEMENT, status=status))


def _seed(connection: Connection, clock: FakeClock, status: Status) -> str:
    task = seed_task(connection, clock)
    _set_status(connection, clock, task.id, status)
    return task.id


@pytest.mark.parametrize("status", [Status.DONE, Status.CANCELLED, Status.ESCALATED])
async def test_wait_returns_at_once_for_a_task_that_needs_nothing_more(
    tmp_path: Path,
    services: OperatorServices,
    connection: Connection,
    clock: FakeClock,
    status: Status,
) -> None:
    task_id = _seed(connection, clock, status)

    settled = await finish_within(
        wait_until_settled(services, clock, task_id, TIMEOUT_SECONDS, tmp_path), SHORT_WAIT_SECONDS
    )

    assert settled.status is status
    assert clock.now() == START


@pytest.mark.parametrize("status", [Status.QUEUED, Status.RUNNING, Status.INTEGRATING])
async def test_wait_keeps_polling_while_the_task_is_in_progress_and_wakes_on_settling(
    tmp_path: Path,
    services: OperatorServices,
    connection: Connection,
    clock: FakeClock,
    status: Status,
) -> None:
    task_id = _seed(connection, clock, status)
    waiting = asyncio.create_task(
        wait_until_settled(services, clock, task_id, TIMEOUT_SECONDS, tmp_path)
    )

    await wait_until(clock.has_pending_sleep, timeout=SHORT_WAIT_SECONDS)
    assert not waiting.done()
    _set_status(connection, clock, task_id, Status.DONE)
    clock.advance(DASHBOARD_CHANGE_POLL_SECONDS)

    settled = await finish_within(waiting, SHORT_WAIT_SECONDS)
    assert settled.status is Status.DONE


async def test_wait_gives_up_exactly_at_the_timeout(
    tmp_path: Path, services: OperatorServices, connection: Connection, clock: FakeClock
) -> None:
    task_id = _seed(connection, clock, Status.RUNNING)
    waiting = asyncio.create_task(
        wait_until_settled(services, clock, task_id, TIMEOUT_SECONDS, tmp_path)
    )

    await wait_until_advancing(clock, waiting.done, timeout=SHORT_WAIT_SECONDS)

    with pytest.raises(WaitTimeoutError) as raised:
        await waiting
    assert raised.value.exit_code == EXIT_WAIT_TIMEOUT
    assert clock.now() == START + timedelta(seconds=TIMEOUT_SECONDS)


async def test_wait_rejects_an_unknown_task(
    tmp_path: Path, services: OperatorServices, clock: FakeClock
) -> None:
    with pytest.raises(TaskNotFoundError):
        await finish_within(
            wait_until_settled(services, clock, "T-999", TIMEOUT_SECONDS, tmp_path),
            SHORT_WAIT_SECONDS,
        )


def _open_escalation(connection: Connection, clock: FakeClock) -> str:
    task = seed_task(connection, clock)
    return (
        EscalationStore(connection, clock)
        .open(
            task.id,
            step=Step.IMPLEMENT,
            reason=EscalationReason.DECISION_REQUIRED,
            headline="needs a decision",
            packet_path=f"runs/{task.id}/escalations/E-1.md",
            options=options_for(EscalationReason.DECISION_REQUIRED),
        )
        .id
    )


async def test_escalation_wait_returns_at_once_when_one_is_open(
    services: OperatorServices, connection: Connection, clock: FakeClock
) -> None:
    escalation_id = _open_escalation(connection, clock)

    opened = await finish_within(
        wait_until_open(services, clock, TIMEOUT_SECONDS), SHORT_WAIT_SECONDS
    )

    assert [view.escalation.id for view in opened] == [escalation_id]
    assert clock.now() == START


async def test_escalation_wait_wakes_when_one_opens(
    services: OperatorServices, connection: Connection, clock: FakeClock
) -> None:
    waiting = asyncio.create_task(wait_until_open(services, clock, TIMEOUT_SECONDS))

    await wait_until(clock.has_pending_sleep, timeout=SHORT_WAIT_SECONDS)
    assert not waiting.done()
    escalation_id = _open_escalation(connection, clock)
    clock.advance(DASHBOARD_CHANGE_POLL_SECONDS)

    opened = await finish_within(waiting, SHORT_WAIT_SECONDS)
    assert [view.escalation.id for view in opened] == [escalation_id]


async def test_escalation_wait_gives_up_exactly_at_the_timeout(
    services: OperatorServices, clock: FakeClock
) -> None:
    waiting = asyncio.create_task(wait_until_open(services, clock, TIMEOUT_SECONDS))

    await wait_until_advancing(clock, waiting.done, timeout=SHORT_WAIT_SECONDS)

    with pytest.raises(WaitTimeoutError) as raised:
        await waiting
    assert raised.value.exit_code == EXIT_WAIT_TIMEOUT
    assert clock.now() == START + timedelta(seconds=TIMEOUT_SECONDS)


async def test_escalation_wait_by_id_wakes_when_it_is_resolved(
    tmp_path: Path, services: OperatorServices, connection: Connection, clock: FakeClock
) -> None:
    escalation_id = _open_escalation(connection, clock)
    waiting = asyncio.create_task(
        wait_until_resolved(services, clock, escalation_id, TIMEOUT_SECONDS, tmp_path)
    )

    await wait_until(clock.has_pending_sleep, timeout=SHORT_WAIT_SECONDS)
    assert not waiting.done()
    EscalationStore(connection, clock).resolve(escalation_id, "answered")
    clock.advance(DASHBOARD_CHANGE_POLL_SECONDS)

    settled = await finish_within(waiting, SHORT_WAIT_SECONDS)
    assert settled.escalation.status is EscalationStatus.RESOLVED


async def test_escalation_wait_by_id_returns_at_once_when_already_resolved(
    tmp_path: Path, services: OperatorServices, connection: Connection, clock: FakeClock
) -> None:
    escalation_id = _open_escalation(connection, clock)
    EscalationStore(connection, clock).resolve(escalation_id, "answered")

    settled = await finish_within(
        wait_until_resolved(services, clock, escalation_id, TIMEOUT_SECONDS, tmp_path),
        SHORT_WAIT_SECONDS,
    )

    assert settled.escalation.status is EscalationStatus.RESOLVED
    assert clock.now() == START


async def test_escalation_wait_by_id_rejects_an_unknown_escalation(
    tmp_path: Path, services: OperatorServices, clock: FakeClock
) -> None:
    with pytest.raises(EscalationNotFoundError):
        await finish_within(
            wait_until_resolved(services, clock, "E-999", TIMEOUT_SECONDS, tmp_path),
            SHORT_WAIT_SECONDS,
        )
