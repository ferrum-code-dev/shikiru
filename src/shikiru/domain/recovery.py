"""Recovery decisions for every non-completed turn result."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from shikiru.agents.contracts import FailureKind, exhausted_reset
from shikiru.domain.tasks import EscalationReason

if TYPE_CHECKING:
    from collections.abc import Sequence

    from shikiru.agents.contracts import QuotaWindow, Rung
    from shikiru.domain.reports import Report

MAX_STALL_RECOVERIES_PER_TURN = 2
OTHER_RETRIES_PER_TURN = 1
QUOTA_MARGIN = timedelta(seconds=60)
QUOTA_PROBE = timedelta(minutes=15)


@dataclass(frozen=True)
class Completed:
    """A turn that produced a valid report, possibly rebuilt by the Helper."""

    report: Report
    rebuilt: bool = False


@dataclass(frozen=True)
class Failed:
    """A turn the agent reported as failed, with its normalized failure kind."""

    kind: FailureKind
    resets_at: datetime | None
    message: str
    unclassified: bool = False


@dataclass(frozen=True)
class Stalled:
    """No stream signal arrived within the configured timeout."""


@dataclass(frozen=True)
class ProtocolError:
    """The turn ended without a report even after nudges and a Helper rebuild attempt."""


TurnResult = Completed | Failed | Stalled | ProtocolError


@dataclass(frozen=True)
class TurnCounters:
    """In-memory counters for the current turn only; a restart resets them."""

    stall_recoveries: int = 0
    unavailable_retries: int = 0
    other_retries: int = 0
    auth_failed_agents: frozenset[str] = frozenset()
    unavailable_agents: frozenset[str] = frozenset()
    unavailable_rungs: frozenset[Rung] = frozenset()


@dataclass(frozen=True)
class RecoveryPolicy:
    """What `decide` needs beyond the result and counters: time and ladder availability."""

    now: datetime
    max_quota_wait: timedelta
    has_next_rung: bool
    has_next_rung_different_agent: bool
    unavailable_initial_seconds: float
    unavailable_multiplier: float
    unavailable_max_seconds: float
    unavailable_max_retries: int
    quota_wait_exhausted: bool = False
    quota_wait_until: datetime | None = None


@dataclass(frozen=True)
class WaitForQuota:
    """Block the agent until `until`, then resume the step on the same session."""

    until: datetime


@dataclass(frozen=True)
class RequeueForQuota:
    """Queue the task until `until` and free its slot, keeping its step and worktree."""

    until: datetime


@dataclass(frozen=True)
class Backoff:
    """Retry the same rung after `delay`."""

    delay: timedelta


@dataclass(frozen=True)
class NextRung:
    """Move to the next rung, optionally requiring a different agent."""

    different_agent: bool


@dataclass(frozen=True)
class ResumeTurn:
    """Resume the same agent session with the continue prompt."""


@dataclass(frozen=True)
class RetryTurn:
    """Re-run the current turn on the live session."""


@dataclass(frozen=True)
class Escalate:
    """Raise an escalation with `reason`."""

    reason: EscalationReason


Action = WaitForQuota | RequeueForQuota | Backoff | NextRung | ResumeTurn | RetryTurn | Escalate


def quota_block_until(resets_at: datetime | None, now: datetime) -> datetime:
    """Return the agent-block deadline for a quota failure."""
    return (resets_at + QUOTA_MARGIN) if resets_at is not None else (now + QUOTA_PROBE)


def with_known_quota_reset(
    result: TurnResult, windows: Sequence[QuotaWindow], now: datetime
) -> TurnResult:
    """Fill a quota failure's missing reset from the exhausted `windows`, when they name one."""
    if (
        not isinstance(result, Failed)
        or result.kind is not FailureKind.QUOTA
        or result.resets_at is not None
    ):
        return result
    resets_at = exhausted_reset(windows, now)
    return result if resets_at is None else replace(result, resets_at=resets_at)


def _quota_action(resets_at: datetime | None, policy: RecoveryPolicy) -> Action:
    until = quota_block_until(resets_at, policy.now)
    if not policy.quota_wait_exhausted and until - policy.now <= policy.max_quota_wait:
        return WaitForQuota(until=until)
    if policy.has_next_rung_different_agent:
        return NextRung(different_agent=True)
    requeue_until = (
        min(until, policy.quota_wait_until) if policy.quota_wait_until is not None else until
    )
    return RequeueForQuota(until=requeue_until)


def _decide_unavailable(counters: TurnCounters, policy: RecoveryPolicy) -> Action:
    if counters.unavailable_retries < policy.unavailable_max_retries:
        delay = policy.unavailable_initial_seconds
        for _ in range(counters.unavailable_retries):
            if delay >= policy.unavailable_max_seconds / policy.unavailable_multiplier:
                delay = policy.unavailable_max_seconds
                break
            delay *= policy.unavailable_multiplier
        return Backoff(delay=timedelta(seconds=min(delay, policy.unavailable_max_seconds)))
    if policy.has_next_rung:
        return NextRung(different_agent=False)
    if policy.quota_wait_until is not None:
        return RequeueForQuota(until=policy.quota_wait_until)
    return Escalate(EscalationReason.LADDER_EXHAUSTED)


def _decide_failure(result: Failed, counters: TurnCounters, policy: RecoveryPolicy) -> Action:
    action: Action
    if result.unclassified:
        action = Escalate(EscalationReason.AGENT_ERROR)
    elif result.kind is FailureKind.QUOTA:
        action = _quota_action(result.resets_at, policy)
    elif result.kind is FailureKind.UNAVAILABLE:
        action = _decide_unavailable(counters, policy)
    elif result.kind is FailureKind.AUTH:
        if policy.has_next_rung_different_agent:
            action = NextRung(different_agent=True)
        elif policy.quota_wait_until is not None:
            action = RequeueForQuota(until=policy.quota_wait_until)
        else:
            action = Escalate(EscalationReason.AGENT_AUTH)
    elif result.kind is FailureKind.OTHER and counters.other_retries < OTHER_RETRIES_PER_TURN:
        action = RetryTurn()
    else:
        action = Escalate(EscalationReason.AGENT_ERROR)
    return action


def decide(result: TurnResult, counters: TurnCounters, policy: RecoveryPolicy) -> Action:
    """Map a non-`Completed` turn result to the action recovery should take."""
    if isinstance(result, Failed):
        return _decide_failure(result, counters, policy)
    if isinstance(result, Stalled):
        if counters.stall_recoveries < MAX_STALL_RECOVERIES_PER_TURN:
            return ResumeTurn()
        return Escalate(EscalationReason.AGENT_STUCK)
    if isinstance(result, ProtocolError):
        return Escalate(EscalationReason.AGENT_PROTOCOL)
    message = "recovery.decide is only for non-Completed turn results"
    raise ValueError(message)
