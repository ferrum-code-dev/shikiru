"""The rule deciding when fresh quota evidence releases a provider quota block."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from shikiru.agents.contracts import QUOTA_EXHAUSTED_PCT, is_exhausted
from shikiru.domain.quota_scopes import covers
from shikiru.domain.recovery import QUOTA_MARGIN

if TYPE_CHECKING:
    from collections.abc import Sequence

    from shikiru.agents.contracts import QuotaWindow

RESET_MATCH_TOLERANCE = timedelta(seconds=60)
REFUSAL_READING_TOLERANCE = timedelta(seconds=60)


class ActiveQuotaBlock(Protocol):
    """An active quota block's scope and deadline."""

    @property
    def scope(self) -> str:
        """Return the quota scope held by this block."""
        ...

    @property
    def until(self) -> datetime:
        """Return when this block lifts."""
        ...


def matches_block_reset(window: QuotaWindow, until: datetime) -> bool:
    """Return whether `window`'s reset time matches the refusal behind a block ending at `until`."""
    if window.resets_at is None:
        return False
    return abs(window.resets_at - (until - QUOTA_MARGIN)) <= RESET_MATCH_TOLERANCE


def is_refusal_reading(window: QuotaWindow, blocked_at: datetime) -> bool:
    """Return whether `window` was observed at or before the refusal that set `blocked_at`."""
    return timedelta(0) <= blocked_at - window.observed_at <= REFUSAL_READING_TOLERANCE


def causing_windows(
    *,
    until: datetime,
    blocked_at: datetime,
    stored: Sequence[QuotaWindow],
) -> tuple[QuotaWindow, ...]:
    """Return the refusal readings in `stored` for the window(s) that caused the block."""
    return tuple(
        window
        for window in stored
        if matches_block_reset(window, until) and is_refusal_reading(window, blocked_at)
    )


def block_released(
    *,
    blocked_at: datetime,
    until: datetime,
    stored: Sequence[QuotaWindow],
    reading: Sequence[QuotaWindow],
) -> bool:
    """Return whether `reading` proves the block set at `blocked_at` until `until` no longer holds.

    Only the window(s) that caused the block — identified by matching the refusal reset time
    (`until - QUOTA_MARGIN` within `RESET_MATCH_TOLERANCE`) and observed at the refusal (within
    `REFUSAL_READING_TOLERANCE` of `blocked_at`) — are compared. Without such a refusal reading,
    the block stays until its deadline. A block is released only when `reading` supplies a newer
    sample (`observed_at > blocked_at` and `observed_at > stored.observed_at`) for every causing
    window with strictly lower `used_pct` than the refusal reading.
    """
    causing = causing_windows(until=until, blocked_at=blocked_at, stored=stored)
    if not causing:
        return False
    fresh_by_key: dict[tuple[str | None, str], QuotaWindow] = {}
    for window in reading:
        if window.observed_at <= blocked_at:
            continue
        key = (window.scope, window.name)
        existing = fresh_by_key.get(key)
        if existing is None or window.observed_at > existing.observed_at:
            fresh_by_key[key] = window
    if not fresh_by_key or any(is_exhausted(window) for window in fresh_by_key.values()):
        return False
    for baseline in causing:
        candidate = fresh_by_key.get((baseline.scope, baseline.name))
        if candidate is None:
            return False
        if candidate.observed_at <= baseline.observed_at:
            return False
        if candidate.used_pct >= baseline.used_pct:
            return False
    return True


def with_active_blocks(
    agent: str,
    windows: Sequence[QuotaWindow],
    blocks: Sequence[ActiveQuotaBlock],
) -> list[QuotaWindow]:
    """Return `windows` with any window causing an active block in `blocks` shown as 100% used."""
    if not blocks or not windows:
        return list(windows)
    displayed: list[QuotaWindow] = []
    for window in windows:
        window_scope = agent if window.scope is None else window.scope
        blocked = any(
            covers(block.scope, window_scope) and matches_block_reset(window, block.until)
            for block in blocks
        )
        displayed.append(replace(window, used_pct=QUOTA_EXHAUSTED_PCT) if blocked else window)
    return displayed
