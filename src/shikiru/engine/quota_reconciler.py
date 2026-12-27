"""Revalidates persisted quota blocks against fresh evidence from the agent plugins."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from shikiru.agents.contracts import quota_probe_for, quota_scoping_for
from shikiru.domain.events import EventKind
from shikiru.domain.quota_blocks import block_released, is_refusal_reading, matches_block_reset
from shikiru.domain.quota_scopes import agent_of, covers
from shikiru.domain.quota_waits import QuotaAction, ScheduledQuotaAction
from shikiru.engine.quota_probe_threads import QuotaProbeThreads

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from shikiru.agents.contracts import QuotaProbe, QuotaReading, QuotaWindow
    from shikiru.clock import Clock
    from shikiru.config.settings import QuotaRefreshConfig
    from shikiru.engine.agents import AgentPool
    from shikiru.engine.fault_reporter import FaultReporter
    from shikiru.engine.quota_schedule import QuotaSchedule
    from shikiru.store.events import EventLog
    from shikiru.store.quotas import AgentBlock, QuotaStore

QUOTA_REFRESH_SCOPE = "quota refresh"
QUOTA_RELEASE_REASON = "newer quota reading shows available quota"


@dataclass(frozen=True, slots=True)
class _Probe:
    blocks: Mapping[str, datetime]
    task: asyncio.Task[None]
    demanded: bool


def _fresh(windows: Sequence[QuotaWindow], blocked_at: datetime) -> bool:
    return any(window.observed_at > blocked_at for window in windows)


def _partition(agent: str, windows: Sequence[QuotaWindow]) -> dict[str, list[QuotaWindow]]:
    """Group `windows` by the quota scope each belongs to; the agent's own scope when unset.

    Windows of another agent's scope are dropped: they cannot release or record anything here.
    """
    partitions: dict[str, list[QuotaWindow]] = {}
    for window in windows:
        scope = agent if window.scope is None else window.scope
        if agent_of(scope) == agent:
            partitions.setdefault(scope, []).append(window)
    return partitions


class QuotaReconciler:
    """Releases a quota block when a newer applicable reading shows its quota is available.

    A reading counts for a scope only when it was observed after that scope's block and covers
    every window the block was exhausted on. A block on an agent's whole quota, which covers
    every model group, is released only by a reading that covers every group the agent reports.
    Out-of-turn probes run beside the caller on a bounded interval, one per agent at a time and
    each for a bounded time, covering every block on that agent; an explicit requeue forces one,
    and a probe that fails or times out is recorded as an engine fault.
    """

    def __init__(
        self,
        *,
        quotas: QuotaStore,
        agents: AgentPool,
        events: EventLog,
        clock: Clock,
        settings: QuotaRefreshConfig,
        faults: FaultReporter,
        schedule: QuotaSchedule,
    ) -> None:
        """Probe through `agents`, persist in `quotas`, record outcomes in `events`.

        The next examination or retry of each block is recorded in `schedule`.
        """
        self._quotas = quotas
        self._agents = agents
        self._events = events
        self._clock = clock
        self._settings = settings
        self._faults = faults
        self._probed_at: dict[str, datetime] = {}
        self._probes: dict[str, _Probe] = {}
        self._threads = QuotaProbeThreads()
        self._schedule = schedule

    def observe(self, agent: str, windows: Sequence[QuotaWindow]) -> None:
        """Record `windows` of `agent` by scope, first releasing each block they prove obsolete."""
        now = self._clock.now()
        partitions = _partition(agent, windows)
        remaining_blocks: list[AgentBlock] = []
        for block in self._active_blocks_of(agent, now):
            if self._released(agent, block, partitions):
                self._quotas.clear_block(block.scope)
                self._events.append(
                    EventKind.QUOTA_CLEARED,
                    message=f"{block.scope} quota block cleared",
                    data={"agent": agent, "scope": block.scope, "reason": QUOTA_RELEASE_REASON},
                )
            else:
                remaining_blocks.append(block)
        stored_by_scope = (
            {
                scope: {window.name: window for window in self._quotas.windows_for(scope)}
                for scope in partitions
            }
            if remaining_blocks
            else {}
        )
        for scope, scope_windows in partitions.items():
            for window in scope_windows:
                if not self._protects_causing_window(
                    scope, window, remaining_blocks, stored_by_scope
                ):
                    self._quotas.record(scope, window)

    def record_refusal(self, refused_scope: str, windows: Sequence[QuotaWindow]) -> None:
        """Record `windows` captured at a quota refusal for scopes covered by `refused_scope`."""
        agent = agent_of(refused_scope)
        for scope, scope_windows in _partition(agent, windows).items():
            if not covers(refused_scope, scope):
                continue
            for window in scope_windows:
                self._quotas.record(scope, window)

    def _active_blocks_of(self, agent: str, now: datetime) -> list[AgentBlock]:
        return [
            block for block in self._quotas.active_blocks(now) if agent_of(block.scope) == agent
        ]

    def _released(
        self,
        agent: str,
        block: AgentBlock,
        partitions: Mapping[str, Sequence[QuotaWindow]],
    ) -> bool:
        """Return whether the readings prove `block` obsolete.

        A block on the agent's whole quota needs fresh evidence for every group scope the agent
        reports, and its causing window(s) come from all scopes of the agent. Any other block
        needs fresh evidence for its own scope only.
        """
        required = self._required_scopes(agent, block.scope)
        if any(not _fresh(partitions.get(needed, ()), block.blocked_at) for needed in required):
            return False
        covered = (agent, *required) if block.scope == agent else (block.scope,)
        stored = [window for name in covered for window in self._quotas.windows_for(name)]
        reading = [window for name in covered for window in partitions.get(name, ())]
        return block_released(
            blocked_at=block.blocked_at,
            until=block.until,
            stored=stored,
            reading=reading,
        )

    def _protects_causing_window(
        self,
        scope: str,
        window: QuotaWindow,
        blocks: Sequence[AgentBlock],
        stored_by_scope: Mapping[str, Mapping[str, QuotaWindow]],
    ) -> bool:
        stored = stored_by_scope.get(scope, {}).get(window.name)
        if stored is None:
            return False
        return any(
            covers(block.scope, scope)
            and matches_block_reset(stored, block.until)
            and is_refusal_reading(stored, block.blocked_at)
            for block in blocks
        )

    def _required_scopes(self, agent: str, scope: str) -> tuple[str, ...]:
        if scope != agent:
            return (scope,)
        scoping = quota_scoping_for(self._agents.get(agent))
        return (agent,) if scoping is None else scoping.quota_scopes()

    def request_refresh(
        self, scope: str, *, demanded_at: datetime | None = None
    ) -> asyncio.Task[None] | None:
        """Start a supervised probe of the agent of `scope` while its block is in effect.

        Never waits for the probe. Probes at most once per interval per agent, unless
        `demanded_at`, such as a task requeue, is later than the last probe; a demanded probe is
        not delayed by the interval, and a requeue that arrives during a running probe of the same
        block makes that probe demanded. One probe covers every block on its agent. Never twice at
        once for the same agent; a probe whose covered block has since been replaced is cancelled.
        Returns the running probe, or `None` when nothing was started or the block is not
        examined.
        """
        now = self._clock.now()
        block = self._quotas.block_for(scope)
        if block is None or block.until <= now:
            return None
        agent = agent_of(scope)
        last = self._probed_at.get(agent)
        demanded = demanded_at is not None and (last is None or demanded_at > last)
        running = self._probes.get(agent)
        if running is not None and not running.task.done():
            if running.blocks.get(scope) == block.blocked_at:
                if demanded and not running.demanded:
                    self._probes[agent] = _Probe(running.blocks, running.task, demanded=True)
                return running.task
            running.task.cancel()
        interval = timedelta(seconds=self._settings.interval_seconds)
        if last is not None and now - last < interval and not demanded:
            return None
        blocks = {active.scope: active.blocked_at for active in self._active_blocks_of(agent, now)}
        self._probed_at[agent] = now
        task = asyncio.Task(self._probe(agent, blocks, now + interval), eager_start=True)
        self._probes[agent] = _Probe(blocks, task, demanded=demanded)
        return task

    async def refresh(self, scope: str, *, demanded_at: datetime | None = None) -> None:
        """Probe the agent of `scope` as `request_refresh` does and wait until the probe ends."""
        task = self.request_refresh(scope, demanded_at=demanded_at)
        if task is not None:
            await asyncio.wait({task})

    @property
    def probing(self) -> bool:
        """Return whether any probe is still running."""
        return any(not probe.task.done() for probe in self._probes.values())

    def awaiting_demanded_probe(self, block: AgentBlock) -> bool:
        """Return whether a requeue-demanded probe that covers `block` is still running."""
        probe = self._probes.get(agent_of(block.scope))
        return (
            probe is not None
            and probe.demanded
            and probe.blocks.get(block.scope) == block.blocked_at
            and not probe.task.done()
        )

    async def shutdown(self) -> None:
        """Cancel every probe in flight and wait until each has ended."""
        tasks = [probe.task for probe in self._probes.values()]
        self._probes.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _probe(
        self, agent: str, blocks: Mapping[str, datetime], next_check: datetime
    ) -> None:
        async with self._faults.isolate(f"{QUOTA_REFRESH_SCOPE} {agent}"):
            for scope in blocks:
                self.expect_check(scope, next_check)
            probe = quota_probe_for(self._agents.get(agent))
            if probe is None:
                return
            reading = await self._read(agent, probe, min(blocks.values(), default=next_check))
            if reading is not None:
                self.observe(agent, reading.windows)

    async def _read(self, agent: str, probe: QuotaProbe, since: datetime) -> QuotaReading | None:
        timeout = self._settings.timeout_seconds
        read = self._threads.start(agent, probe.read_quota, since)
        timer = asyncio.create_task(self._clock.sleep(timeout))
        try:
            await asyncio.wait({read, timer}, return_when=asyncio.FIRST_COMPLETED)
            if not read.done():
                message = f"quota probe did not answer within {timeout} seconds"
                raise TimeoutError(message)
            return read.result()
        finally:
            read.cancel()
            timer.cancel()
            await asyncio.gather(read, timer, return_exceptions=True)

    def expect_check(self, scope: str, at: datetime) -> None:
        """Record that the block on `scope` is next examined at `at`, or retried when it lifts.

        A scope whose agent's plugin cannot probe is not examined: its block is retried when it
        lifts.
        """
        block = self._quotas.block_for(scope)
        if block is None:
            return
        probeable = quota_probe_for(self._agents.get(agent_of(scope))) is not None
        if block.until <= at or not probeable:
            scheduled = ScheduledQuotaAction(QuotaAction.RETRY, block.until, block.blocked_at)
        else:
            scheduled = ScheduledQuotaAction(QuotaAction.NEXT_CHECK, at, block.blocked_at)
        self._schedule.record(scope, scheduled)

    @property
    def interval_seconds(self) -> float:
        """Return the longest an obsolete block can go unnoticed while someone waits on it."""
        return self._settings.interval_seconds
