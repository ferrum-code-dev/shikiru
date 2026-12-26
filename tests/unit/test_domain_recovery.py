from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from shikiru.agents.contracts import FailureKind, QuotaWindow
from shikiru.domain.recovery import (
    QUOTA_MARGIN,
    QUOTA_PROBE,
    Backoff,
    Completed,
    Escalate,
    Failed,
    NextRung,
    ProtocolError,
    RecoveryPolicy,
    RequeueForQuota,
    ResumeTurn,
    RetryTurn,
    Stalled,
    TurnCounters,
    TurnResult,
    WaitForQuota,
    decide,
    with_known_quota_reset,
)
from shikiru.domain.tasks import EscalationReason
from tests.support.factories import make_settings, make_verdict

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_DEFAULT_RETRIES = make_settings().orchestration.retries


def _policy(
    *,
    now: datetime = _NOW,
    max_quota_wait: timedelta = timedelta(hours=8),
    has_next_rung: bool = False,
    has_next_rung_different_agent: bool = False,
    unavailable_initial_seconds: float = _DEFAULT_RETRIES.unavailable_initial_seconds,
    unavailable_multiplier: float = _DEFAULT_RETRIES.unavailable_multiplier,
    unavailable_max_seconds: float = _DEFAULT_RETRIES.unavailable_max_seconds,
    unavailable_max_retries: int = _DEFAULT_RETRIES.unavailable_max_retries,
    quota_wait_exhausted: bool = False,
) -> RecoveryPolicy:
    return RecoveryPolicy(
        now=now,
        max_quota_wait=max_quota_wait,
        has_next_rung=has_next_rung,
        has_next_rung_different_agent=has_next_rung_different_agent,
        unavailable_initial_seconds=unavailable_initial_seconds,
        unavailable_multiplier=unavailable_multiplier,
        unavailable_max_seconds=unavailable_max_seconds,
        unavailable_max_retries=unavailable_max_retries,
        quota_wait_exhausted=quota_wait_exhausted,
    )


@pytest.mark.parametrize(
    ("kind", "resets_at", "policy", "counters", "expected"),
    [
        (
            FailureKind.QUOTA,
            _NOW + timedelta(minutes=10),
            _policy(),
            TurnCounters(),
            WaitForQuota(_NOW + timedelta(minutes=10) + QUOTA_MARGIN),
        ),
        (
            FailureKind.QUOTA,
            None,
            _policy(),
            TurnCounters(),
            WaitForQuota(_NOW + QUOTA_PROBE),
        ),
        (
            FailureKind.QUOTA,
            _NOW + timedelta(hours=9),
            _policy(has_next_rung_different_agent=True),
            TurnCounters(),
            NextRung(different_agent=True),
        ),
        (
            FailureKind.QUOTA,
            _NOW + timedelta(hours=9),
            _policy(),
            TurnCounters(),
            RequeueForQuota(_NOW + timedelta(hours=9) + QUOTA_MARGIN),
        ),
        (
            FailureKind.QUOTA,
            _NOW + timedelta(minutes=10),
            _policy(quota_wait_exhausted=True),
            TurnCounters(),
            RequeueForQuota(_NOW + timedelta(minutes=10) + QUOTA_MARGIN),
        ),
        (
            FailureKind.QUOTA,
            _NOW + timedelta(minutes=10),
            _policy(quota_wait_exhausted=True, has_next_rung_different_agent=True),
            TurnCounters(),
            NextRung(different_agent=True),
        ),
        (
            FailureKind.QUOTA,
            None,
            _policy(max_quota_wait=timedelta(seconds=300)),
            TurnCounters(),
            RequeueForQuota(_NOW + QUOTA_PROBE),
        ),
        (
            FailureKind.UNAVAILABLE,
            None,
            _policy(),
            TurnCounters(),
            Backoff(timedelta(seconds=30)),
        ),
        (
            FailureKind.UNAVAILABLE,
            None,
            _policy(has_next_rung=True),
            TurnCounters(unavailable_retries=3),
            NextRung(different_agent=False),
        ),
        (
            FailureKind.AUTH,
            None,
            _policy(),
            TurnCounters(),
            Escalate(EscalationReason.AGENT_AUTH),
        ),
        (
            FailureKind.AUTH,
            None,
            _policy(has_next_rung=True, has_next_rung_different_agent=True),
            TurnCounters(),
            NextRung(different_agent=True),
        ),
        (
            FailureKind.OTHER,
            None,
            _policy(),
            TurnCounters(),
            RetryTurn(),
        ),
        (
            FailureKind.OTHER,
            None,
            _policy(),
            TurnCounters(other_retries=1),
            Escalate(EscalationReason.AGENT_ERROR),
        ),
        (
            FailureKind.OTHER,
            None,
            _policy(),
            TurnCounters(),
            Escalate(EscalationReason.AGENT_ERROR),
        ),
    ],
    ids=[
        "quota-reset-margin",
        "quota-unknown-reset",
        "quota-next-agent",
        "quota-requeues-beyond-limit",
        "quota-wait-exhausted-requeues",
        "quota-wait-exhausted-switches",
        "quota-unknown-reset-beyond-limit-requeues",
        "unavailable-backoff",
        "unavailable-next-rung",
        "auth-escalates",
        "auth-moves-to-an-eligible-agent",
        "other-retries",
        "other-retry-exhausted",
        "unclassified-fails-fast",
    ],
)
def test_failure_recovery_actions(
    kind: FailureKind,
    resets_at: datetime | None,
    policy: RecoveryPolicy,
    counters: TurnCounters,
    expected: object,
) -> None:
    failure = Failed(
        kind, resets_at, "", unclassified=kind is FailureKind.OTHER and expected != RetryTurn()
    )

    assert decide(failure, counters, policy) == expected


@pytest.mark.parametrize(
    ("counters", "expected"),
    [
        (TurnCounters(stall_recoveries=0), ResumeTurn()),
        (TurnCounters(stall_recoveries=2), Escalate(EscalationReason.AGENT_STUCK)),
    ],
)
def test_stall_resumes_then_escalates_after_the_limit(
    counters: TurnCounters, expected: object
) -> None:
    assert decide(Stalled(), counters, _policy()) == expected


def test_protocol_error_escalates() -> None:
    assert decide(ProtocolError(), TurnCounters(), _policy()) == Escalate(
        EscalationReason.AGENT_PROTOCOL
    )


def test_default_unavailable_backoff_preserves_existing_three_delays() -> None:
    failure = Failed(FailureKind.UNAVAILABLE, None, "model at capacity")
    policy = _policy(has_next_rung=True)

    assert [
        decide(failure, TurnCounters(unavailable_retries=attempt), policy) for attempt in range(3)
    ] == [
        Backoff(timedelta(seconds=30)),
        Backoff(timedelta(seconds=120)),
        Backoff(timedelta(seconds=300)),
    ]
    assert decide(failure, TurnCounters(unavailable_retries=3), policy) == NextRung(
        different_agent=False
    )


def test_custom_unavailable_backoff_uses_exponential_delays_capped_at_maximum() -> None:
    failure = Failed(FailureKind.UNAVAILABLE, None, "model at capacity")
    policy = _policy(
        has_next_rung=True,
        unavailable_initial_seconds=2,
        unavailable_multiplier=3,
        unavailable_max_seconds=10,
        unavailable_max_retries=4,
    )

    assert [
        decide(failure, TurnCounters(unavailable_retries=attempt), policy) for attempt in range(4)
    ] == [
        Backoff(timedelta(seconds=2)),
        Backoff(timedelta(seconds=6)),
        Backoff(timedelta(seconds=10)),
        Backoff(timedelta(seconds=10)),
    ]
    assert decide(failure, TurnCounters(unavailable_retries=4), policy) == NextRung(
        different_agent=False
    )


def test_zero_unavailable_retries_moves_to_the_next_rung_immediately() -> None:
    failure = Failed(FailureKind.UNAVAILABLE, None, "model at capacity")
    policy = _policy(has_next_rung=True, unavailable_max_retries=0)

    assert decide(failure, TurnCounters(), policy) == NextRung(different_agent=False)


def test_very_large_finite_multiplier_caps_without_overflow() -> None:
    failure = Failed(FailureKind.UNAVAILABLE, None, "model at capacity")
    policy = _policy(
        has_next_rung=True,
        unavailable_initial_seconds=1,
        unavailable_multiplier=1e308,
        unavailable_max_seconds=10,
        unavailable_max_retries=2,
    )

    assert decide(failure, TurnCounters(unavailable_retries=1), policy) == Backoff(
        timedelta(seconds=10)
    )


def test_decide_rejects_a_completed_result() -> None:
    with pytest.raises(ValueError, match="non-Completed"):
        decide(Completed(report=make_verdict()), TurnCounters(), _policy())


def _window(resets_at: datetime | None, used_pct: float = 100.0) -> QuotaWindow:
    return QuotaWindow(name="5h", used_pct=used_pct, resets_at=resets_at, observed_at=_NOW)


_SOONER = _NOW + timedelta(minutes=30)
_LATER = _NOW + timedelta(hours=1)


@pytest.mark.parametrize(
    ("result", "windows", "expected"),
    [
        (
            Failed(FailureKind.QUOTA, _LATER, ""),
            [_window(_SOONER)],
            Failed(FailureKind.QUOTA, _LATER, ""),
        ),
        (
            Failed(FailureKind.QUOTA, None, ""),
            [_window(None)],
            Failed(FailureKind.QUOTA, None, ""),
        ),
        (
            Failed(FailureKind.QUOTA, None, ""),
            [_window(_NOW - timedelta(minutes=1)), _window(_NOW)],
            Failed(FailureKind.QUOTA, None, ""),
        ),
        (
            Failed(FailureKind.QUOTA, None, ""),
            [_window(_LATER), _window(None), _window(_SOONER)],
            Failed(FailureKind.QUOTA, _LATER, ""),
        ),
        (
            Failed(FailureKind.QUOTA, None, ""),
            [_window(_SOONER, used_pct=11.0), _window(_LATER)],
            Failed(FailureKind.QUOTA, _LATER, ""),
        ),
        (
            Failed(FailureKind.QUOTA, None, ""),
            [_window(_SOONER, used_pct=11.0)],
            Failed(FailureKind.QUOTA, None, ""),
        ),
        (
            Failed(FailureKind.UNAVAILABLE, None, ""),
            [_window(_SOONER)],
            Failed(FailureKind.UNAVAILABLE, None, ""),
        ),
        (Stalled(), [_window(_SOONER)], Stalled()),
    ],
    ids=[
        "explicit-reset-kept",
        "null-windows-ignored",
        "expired-windows-ignored",
        "latest-exhausted-reset-chosen",
        "available-window-skipped-for-the-exhausted-one",
        "only-available-windows-leave-it-unknown",
        "other-kinds-untouched",
        "non-failure-untouched",
    ],
)
def test_known_quota_reset_fills_only_a_missing_future_reset(
    result: TurnResult, windows: list[QuotaWindow], expected: TurnResult
) -> None:
    assert with_known_quota_reset(result, windows, _NOW) == expected
