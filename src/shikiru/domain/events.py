"""`EventKind`, the closed set of event kinds written to `events`."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum, auto
from typing import Any

from pydantic import Field

from shikiru.domain.tasks import DomainModel

STOP_REASON_KEY = "reason"


class EventKind(StrEnum):
    """Every event kind the engine can emit."""

    TASK_QUEUED = auto()
    TASK_STARTED = auto()
    DISPATCH_FAILED = auto()
    STEP_STARTED = auto()
    TURN_STARTED = auto()
    TURN_COMPLETED = auto()
    TURN_FAILED = auto()
    TURN_STOPPED = auto()
    NUDGE = auto()
    HELPER_ACTION = auto()
    RUNG_CHANGED = auto()
    COMPACTED = auto()
    QUOTA_BLOCKED = auto()
    QUOTA_WAIT = auto()
    QUOTA_CLEARED = auto()
    VERDICT = auto()
    SCOPE_CHANGE = auto()
    HOLD_SET = auto()
    HOLD_CLEARED = auto()
    TAKEN_OVER = auto()
    HANDED_BACK = auto()
    TAKEOVER_LOST = auto()
    OPERATOR_MESSAGE = auto()
    ESCALATION = auto()
    ESCALATION_RESOLVED = auto()
    INTEGRATION_STARTED = auto()
    INTEGRATION_APPLYING = auto()
    INTEGRATION_WAITING = auto()
    PR_OPENED = auto()
    PR_CONFLICT_DETECTED = auto()
    PR_CONFLICT_CLEARED = auto()
    PR_RUNNERLESS_RERUN = auto()
    PR_WITHDRAWN = auto()
    PR_AUTO_MERGE_REQUESTED = auto()
    PR_AUTO_MERGE_CANCELLED = auto()
    FEEDBACK_STARTED = auto()
    FEEDBACK_REBASE_STARTED = auto()
    FEEDBACK_PREPARED = auto()
    FEEDBACK_PUBLISHED = auto()
    FEEDBACK_HANDLED = auto()
    TASK_DONE = auto()
    TASK_RETRIED = auto()
    TASK_CANCELLED = auto()
    PANE_RESTORED = auto()
    ENGINE_STARTED = auto()
    ENGINE_STOPPED = auto()
    ENGINE_FAULT = auto()
    ENGINE_RECOVERED = auto()
    ENGINE_FAULT_DISMISSED = auto()


class Event(DomainModel):
    """One recorded event (mirrors the `events` table)."""

    id: int
    ts: datetime
    task_id: str | None = None
    kind: EventKind
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
