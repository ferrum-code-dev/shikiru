"""Revalidates persisted quota blocks against fresh evidence from the agent plugins."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from shikiru.agents.contracts import quota_probe_for, quota_scoping_for
from shikiru.domain.events import EventKind
from shikiru.domain.quota_blocks import block_released
from shikiru.domain.quota_scopes import agent_of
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
EARLIEST_READING = datetime.min.replace(tzinfo=UTC)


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
        for block in self._active_blocks_of(agent, now):
            if self._released(agent, block.scope, block.blocked_at, partitions, now):
                self._quotas.clear_block(block.scope)
                self._events.append(
                    EventKind.QUOTA_CLEARED,
                    message=f"{block.scope} quota block cleared",
                    data={"agent": agent, "scope": block.scope, "reason": QUOTA_RELEASE_REASON},
                )
        for scope, scope_windows in partitions.items():
            for window in scope_windows:
                self._quotas.record(scope, window)

    def _active_blocks_of(self, agent: str, now: datetime) -> list[AgentBlock]:
        return [
            block for block in self._quotas.active_blocks(now) if agent_of(block.scope) == agent
        ]

    def _released(
        self,
        agent: str,
        scope: str,
        blocked_at: datetime,
        partitions: Mapping[str, Sequence[QuotaWindow]],
        now: datetime,
    ) -> bool:
        """Return whether the readings prove the block on `scope` obsolete.

        A block on the agent's whole quota needs fresh evidence for every group scope the agent
        reports, and its exhausted windows are those of all scopes of the agent. Any other block
        needs fresh evidence for its own scope only.
        """
        required = self._required_scopes(agent, scope)
        if any(not _fresh(partitions.get(needed, ()), blocked_at) for needed in required):
            return False
        covered = (agent, *required) if scope == agent else (scope,)
        stored = [window for name in covered for window in self._quotas.windows_for(name)]
        reading = [window for name in covered for window in partitions.get(name, ())]
        return block_released(blocked_at=blocked_at, stored=stored, reading=reading, now=now)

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

    async def probe_exhausted(self, scope: str) -> None:
        """Read the usage of the agent of `scope` once after a turn on `scope` ran out of quota.

        Only an agent that splits its quota by scope is read, so the exhausted windows of each
        group are stored before the block they justify; the other agents keep their behaviour.
        A probe already running for the agent is awaited first. The read is bounded and isolated
        like every probe, so a failure is recorded as a fault and changes no block.
        """
        agent = agent_of(scope)
        plugin = self._agents.get(agent)
        probe = quota_probe_for(plugin)
        if probe is None or quota_scoping_for(plugin) is None:
            return
        async with self._faults.isolate(f"{QUOTA_REFRESH_SCOPE} {agent}"):
            running = self._probes.get(agent)
            if running is not None and not running.task.done():
                await asyncio.wait({running.task})
            reading = await self._read(agent, probe, EARLIEST_READING)
            if reading is not None:
                self.observe(agent, reading.windows)

    async def probe_after_turn(self, scope: str) -> None:
        """Read the usage of the agent of `scope` once after a successful turn.

        Only an agent that splits its quota by scope is read. The returned windows are stored
        under their group scopes for the status report without clearing any quota block or
        changing rung choice. A probe already running for the agent is awaited first. The read
        is bounded and isolated like every probe, so a failure never fails the turn.
        """
        agent = agent_of(scope)
        plugin = self._agents.get(agent)
        probe = quota_probe_for(plugin)
        if probe is None or quota_scoping_for(plugin) is None:
            return
        async with self._faults.isolate(f"{QUOTA_REFRESH_SCOPE} {agent}"):
            running = self._probes.get(agent)
            if running is not None and not running.task.done():
                await asyncio.wait({running.task})
            reading = await self._read(agent, probe, EARLIEST_READING)
            if reading is not None:
                partitions = _partition(agent, reading.windows)
                for scope_name, windows in partitions.items():
                    for window in windows:
                        self._quotas.record(scope_name, window)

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
