from __future__ import annotations

from typing import TYPE_CHECKING

from shikiru.domain.events import EventKind
from shikiru.domain.reports import ReportKind
from shikiru.engine.events import emit_turn_started
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore
from tests.support.clock import LONG_AGO

if TYPE_CHECKING:
    from datetime import datetime

    from shikiru.agents.contracts import Rung
    from shikiru.domain.events import Event
    from shikiru.domain.tasks import Role, Task
    from tests.support.clock import FakeClock
    from tests.support.store import Connection

QUOTA_EVENT_DELAY_SECONDS = 1


def record_turn_start(
    connection: Connection,
    clock: FakeClock,
    task: Task,
    role: Role,
    rung: Rung,
) -> None:
    assert task.step is not None
    emit_turn_started(
        EventLog(connection, clock), task, task.step, role, rung, kind=ReportKind.IMPLEMENTATION
    )


def record_quota_wait(
    connection: Connection,
    clock: FakeClock,
    task: Task,
    *,
    role: Role,
    rung: Rung,
    until: datetime,
    failure_reset: datetime | None = None,
    scope: str | None = None,
) -> tuple[Event, Event]:
    """Record a quota failure and block of `rung` on `scope`, which defaults to the rung's agent."""
    record_turn_start(connection, clock, task, role, rung)
    blocked_scope = rung.agent if scope is None else scope
    assert task.step is not None
    events = EventLog(connection, clock)
    failure = events.append(
        EventKind.TURN_FAILED,
        task_id=task.id,
        message="quota",
        data={
            "kind": "quota",
            "step": task.step.value,
            "resets_at": failure_reset.isoformat() if failure_reset is not None else None,
        },
    )
    clock.advance(QUOTA_EVENT_DELAY_SECONDS)
    quota_block = events.append(
        EventKind.QUOTA_BLOCKED,
        task_id=task.id,
        message="quota wait",
        data={
            "agent": rung.agent,
            "model": rung.model,
            "scope": blocked_scope,
            "until": until.isoformat(),
        },
    )
    QuotaStore(connection).block(blocked_scope, until, "quota", LONG_AGO)
    return failure, quota_block
