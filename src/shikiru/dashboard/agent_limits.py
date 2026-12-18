"""Display-only usage limits of configured agents, read in the background and cached."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from shikiru.agents.contracts import usage_limits_for
from shikiru.errors import ShikiruError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from datetime import datetime

    from shikiru.agents.contracts import QuotaWindow
    from shikiru.clock import Clock
    from shikiru.engine.agents import AgentPool

    UsageLimitsRead = Callable[[], Awaitable[tuple[QuotaWindow, ...]]]

_CODEX_AGENT = "codex"


@dataclass(frozen=True)
class _CachedLimits:
    checked_at: datetime
    windows: tuple[QuotaWindow, ...] | None


class AgentLimitsService:
    """Read configured agents' usage limits in the background, at most once per cache interval.

    Refreshing never waits for a read: `refresh` starts the reads that are due and `subscribe`
    tells listeners when one lands. A read that fails is cached as unavailable for the same
    interval, so a broken command is not run again on every refresh.
    """

    def __init__(
        self,
        agents: AgentPool,
        names: Sequence[str],
        clock: Clock,
        *,
        cache_ttl_seconds: float,
    ) -> None:
        """Build the configured `names` through `agents`, timing the cache with `clock`."""
        self._agents = agents
        self._names = tuple(names)
        self._clock = clock
        self._cache_ttl_seconds = cache_ttl_seconds
        self._cache: dict[str, _CachedLimits] = {}
        self._reads: dict[str, asyncio.Task[None]] = {}
        self._listeners: list[Callable[[], None]] = []

    def readings(self) -> dict[str, tuple[QuotaWindow, ...] | None]:
        """Return each read agent's latest windows, or `None` where they are unavailable."""
        return {name: cached.windows for name, cached in self._cache.items()}

    def refresh(self) -> None:
        """Start a background read for each agent whose reading is missing or past its interval."""
        now = self._clock.now()
        for name in self._names:
            if name in self._reads or self._is_fresh(name, now):
                continue
            read = self._reader(name, now)
            if read is None and name == _CODEX_AGENT:
                self._cache[name] = _CachedLimits(checked_at=now, windows=None)
            elif read is not None:
                self._reads[name] = asyncio.create_task(self._read(name, read))

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Call `listener` each time a read finishes, and return the function that removes it."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def _is_fresh(self, name: str, now: datetime) -> bool:
        cached = self._cache.get(name)
        return cached is not None and (now - cached.checked_at).total_seconds() < (
            self._cache_ttl_seconds
        )

    def _reader(self, name: str, now: datetime) -> UsageLimitsRead | None:
        try:
            agent = self._agents.get(name)
        except ShikiruError:
            self._cache[name] = _CachedLimits(checked_at=now, windows=None)
            return None
        return usage_limits_for(agent)

    async def _read(self, name: str, read: UsageLimitsRead) -> None:
        try:
            windows: tuple[QuotaWindow, ...] | None = await read()
        except OSError, ShikiruError:
            windows = None
        finally:
            del self._reads[name]
        self._cache[name] = _CachedLimits(checked_at=self._clock.now(), windows=windows)
        for listener in tuple(self._listeners):
            listener()
