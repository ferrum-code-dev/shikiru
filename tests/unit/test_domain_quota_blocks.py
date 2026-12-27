from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest

from shikiru.agents.contracts import QuotaWindow
from shikiru.domain.quota_blocks import block_released, with_active_blocks
from shikiru.domain.recovery import QUOTA_MARGIN

_BLOCKED_AT = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
_FIVE_HOUR_RESET = _BLOCKED_AT + timedelta(hours=4)
_WEEKLY_RESET = _BLOCKED_AT + timedelta(days=3)
_UNTIL_WEEKLY = _WEEKLY_RESET + QUOTA_MARGIN
_UNTIL_FIVE_HOUR = _FIVE_HOUR_RESET + QUOTA_MARGIN
_FRESH = _BLOCKED_AT + timedelta(minutes=10)
_STALE = _BLOCKED_AT - timedelta(hours=1)
_STORED_WEEKLY_CAUSE = [
    QuotaWindow("5h", 40.0, _FIVE_HOUR_RESET, _BLOCKED_AT),
    QuotaWindow("7d", 99.0, _WEEKLY_RESET, _BLOCKED_AT),
]
_STORED_FIVE_HOUR_CAUSE = [
    QuotaWindow("5h", 99.47, _FIVE_HOUR_RESET + timedelta(seconds=1), _BLOCKED_AT),
    QuotaWindow("7d", 20.0, _WEEKLY_RESET, _BLOCKED_AT),
]


@dataclass(frozen=True)
class _Block:
    scope: str
    until: datetime


def _window(
    name: str,
    used: float,
    resets_at: datetime | None = None,
    observed_at: datetime = _FRESH,
    *,
    scope: str | None = None,
) -> QuotaWindow:
    return QuotaWindow(name, used, resets_at, observed_at, scope=scope)


@pytest.mark.parametrize(
    ("until", "stored", "reading", "released"),
    [
        pytest.param(
            _UNTIL_WEEKLY,
            _STORED_WEEKLY_CAUSE,
            [_window("5h", 3.0, _FIVE_HOUR_RESET), _window("7d", 99.0, _WEEKLY_RESET)],
            False,
            id="equal-usage-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            _STORED_WEEKLY_CAUSE,
            [_window("5h", 3.0, _FIVE_HOUR_RESET), _window("7d", 99.5, _WEEKLY_RESET)],
            False,
            id="higher-usage-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            _STORED_WEEKLY_CAUSE,
            [_window("5h", 3.0, _FIVE_HOUR_RESET), _window("7d", 98.5, _WEEKLY_RESET)],
            True,
            id="lower-usage-releases-block",
        ),
        pytest.param(
            _UNTIL_FIVE_HOUR,
            _STORED_FIVE_HOUR_CAUSE,
            [_window("5h", 50.0, _FIVE_HOUR_RESET), _window("7d", 20.0, _WEEKLY_RESET)],
            True,
            id="reset-within-tolerance-releases-on-lower-usage",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            _STORED_WEEKLY_CAUSE,
            [_window("5h", 0.0, _FIVE_HOUR_RESET), _window("7d", 99.0, _WEEKLY_RESET)],
            False,
            id="other-window-lower-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            _STORED_WEEKLY_CAUSE,
            [_window("5h", 0.0, _FIVE_HOUR_RESET)],
            False,
            id="causing-window-missing-from-reading-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            _STORED_WEEKLY_CAUSE,
            [_window("5h", 100.0, _FIVE_HOUR_RESET), _window("7d", 0.0, _WEEKLY_RESET)],
            False,
            id="other-window-exhausted-in-fresh-reading-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            [],
            [_window("5h", 0.0, _FIVE_HOUR_RESET), _window("7d", 0.0, _WEEKLY_RESET)],
            False,
            id="no-refusal-reading-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            [QuotaWindow("7d", 99.0, _WEEKLY_RESET, _STALE)],
            [_window("7d", 0.0, _WEEKLY_RESET)],
            False,
            id="stale-stored-reading-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            [QuotaWindow("7d", 99.0, _WEEKLY_RESET, _BLOCKED_AT + timedelta(seconds=10))],
            [_window("7d", 0.0, _WEEKLY_RESET)],
            False,
            id="stored-reading-after-block-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            [QuotaWindow("7d", 100.0, None, _BLOCKED_AT)],
            [_window("7d", 0.0, None)],
            False,
            id="unidentifiable-causing-window-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            _STORED_WEEKLY_CAUSE,
            [_window("7d", 0.0, _WEEKLY_RESET, _BLOCKED_AT)],
            False,
            id="reading-observed-at-block-instant-keeps-block",
        ),
        pytest.param(
            _UNTIL_WEEKLY,
            _STORED_WEEKLY_CAUSE,
            [_window("7d", 0.0, _WEEKLY_RESET, _STALE)],
            False,
            id="reading-older-than-block-keeps-block",
        ),
        pytest.param(
            _UNTIL_FIVE_HOUR,
            [
                _window("Gemini 5h", 99.47, _FIVE_HOUR_RESET, _BLOCKED_AT, scope="agy:gemini"),
                _window("Claude 5h", 10.0, _WEEKLY_RESET, _BLOCKED_AT, scope="agy:claude-gpt"),
            ],
            [
                _window("Gemini 5h", 99.47, _FIVE_HOUR_RESET, _FRESH, scope="agy:gemini"),
                _window("Claude 5h", 0.0, _WEEKLY_RESET, _FRESH, scope="agy:claude-gpt"),
            ],
            False,
            id="agent-wide-other-group-lower-keeps-block",
        ),
    ],
)
def test_block_released_compares_causing_window_against_refusal_reading(
    until: datetime,
    stored: list[QuotaWindow],
    reading: list[QuotaWindow],
    released: bool,
) -> None:
    assert (
        block_released(
            blocked_at=_BLOCKED_AT,
            until=until,
            stored=stored,
            reading=reading,
        )
        is released
    )


def test_with_active_blocks_marks_only_the_causing_window_as_full() -> None:
    windows = [
        _window("Gemini 5h", 99.47, _FIVE_HOUR_RESET, _BLOCKED_AT, scope="agy:gemini"),
        _window("Gemini 7d", 20.0, _WEEKLY_RESET, _BLOCKED_AT, scope="agy:gemini"),
        _window("Claude 5h", 15.0, _FIVE_HOUR_RESET, _BLOCKED_AT, scope="agy:claude-gpt"),
    ]
    displayed = with_active_blocks("agy", windows, [_Block("agy:gemini", _UNTIL_FIVE_HOUR)])

    assert [(window.name, window.used_pct) for window in displayed] == [
        ("Gemini 5h", 100.0),
        ("Gemini 7d", 20.0),
        ("Claude 5h", 15.0),
    ]
