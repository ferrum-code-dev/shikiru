"""Report Antigravity CLI quota evidence alongside turn signals."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shikiru.agents.contracts import (
    EvidenceFault,
    EvidenceRecovered,
    FailureKind,
    QuotaReported,
    TurnEnded,
    TurnFailed,
)
from shikiru.errors import ShikiruError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from shikiru.agents.contracts import AgentSignal, QuotaWindow, Turn

QUOTA_USAGE_SCOPE = "quota usage"
_USAGE_FAILED_PREFIX = "quota usage lookup failed: "


class QuotaReportingTurn:
    """Wrap a turn with quota evidence from Antigravity CLI usage."""

    def __init__(
        self, turn: Turn, usage_limits: Callable[[], Awaitable[tuple[QuotaWindow, ...]]]
    ) -> None:
        """Read usage through `usage_limits` before eligible terminal signals."""
        self._turn = turn
        self._usage_limits = usage_limits

    @property
    def pid(self) -> int:
        """Return the wrapped turn's process id."""
        return self._turn.pid

    async def signals(self) -> AsyncIterator[AgentSignal]:
        """Forward signals, reporting quota before eligible terminal signals."""
        async for signal in self._turn.signals():
            if isinstance(signal, TurnEnded) or (
                isinstance(signal, TurnFailed) and signal.kind is FailureKind.QUOTA
            ):
                try:
                    windows = await self._usage_limits()
                except (OSError, ShikiruError) as error:
                    yield EvidenceFault(f"{_USAGE_FAILED_PREFIX}{error}", scope=QUOTA_USAGE_SCOPE)
                else:
                    yield QuotaReported(windows)
                    yield EvidenceRecovered(scope=QUOTA_USAGE_SCOPE)
            yield signal

    async def stop(self) -> None:
        """Stop the wrapped turn."""
        await self._turn.stop()
