"""Consumes one headless turn stream and records its facts and live view."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING

from shikiru.agents.contracts import (
    AgentSignal,
    Compacted,
    ContextWindowReported,
    EvidenceFault,
    EvidenceRecovered,
    Message,
    QuotaReported,
    SessionStarted,
    ToolFinished,
    ToolStarted,
    Turn,
    TurnEnded,
    TurnFailed,
    UsageReported,
)
from shikiru.domain.activity import is_stalled, seconds_until_stall
from shikiru.domain.events import EventKind
from shikiru.domain.faults import (
    DETAIL_KEY,
    ERROR_KEY,
    FAULT_EVENT_KINDS,
    RECOVERABLE_KEY,
    REPEAT_KEY,
    SCOPE_KEY,
    open_fault_streaks,
)
from shikiru.domain.recovery import ProtocolError, Stalled
from shikiru.private import append_private_text, make_private_dir
from shikiru.ui.glyphs import GLYPH_STALLED, ROLE_GLYPHS
from shikiru.ui.tokens import HOLD_COLOR, ROLE_COLORS
from shikiru.view_log import (
    VIEW_RUNG_KEY,
    VIEW_SIGNAL_KEY,
    VIEW_TIME_KEY,
    VIEW_TURN_KEY,
    view_log_path,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

    from shikiru.agents.contracts import Agent, QuotaWindow, Rung
    from shikiru.clock import Clock
    from shikiru.config.settings import Settings
    from shikiru.domain.tasks import Role, Task
    from shikiru.engine.quota_reconciler import QuotaReconciler
    from shikiru.engine.sessions import SessionManager
    from shikiru.engine.turn_processes import TurnProcesses
    from shikiru.store.context_windows import ContextWindowStore
    from shikiru.store.events import EventLog
    from shikiru.store.runs import RunStore
    from shikiru.tmux.decorator import PaneDecorator

_LINE_ENDING = "\n"
_EVIDENCE_SCOPE_SUFFIX = "session log"


@dataclass(frozen=True)
class _Drained:
    tool_running: bool
    pending_signal: asyncio.Task[AgentSignal]
    terminal: TurnEnded | TurnFailed | None
    timed_out: bool


class _ReportGrace:
    """Times the short wait for an agent to end its own turn once its report is submitted."""

    def __init__(self, clock: Clock, seconds: float) -> None:
        self._clock = clock
        self._seconds = seconds
        self._seen_at: datetime | None = None

    def remaining(self) -> float:
        if self._seen_at is None:
            return math.inf
        elapsed = (self._clock.now() - self._seen_at).total_seconds()
        return max(0.0, self._seconds - elapsed)

    def expired(self, report_submitted: Callable[[], bool]) -> bool:
        if self._seen_at is None and report_submitted():
            self._seen_at = self._clock.now()
        return self._seen_at is not None and self.remaining() <= 0


class TurnMonitor:
    """Read a turn's signals once, persist run facts and stop a stalled process."""

    def __init__(
        self,
        *,
        sessions: SessionManager,
        runs: RunStore,
        windows: ContextWindowStore,
        quotas: QuotaReconciler,
        events: EventLog,
        clock: Clock,
        settings: Settings,
        decorator: PaneDecorator,
        refresh_titles: Callable[[Task], Awaitable[None]],
        processes: TurnProcesses,
    ) -> None:
        self._sessions = sessions
        self._runs = runs
        self._windows = windows
        self._quotas = quotas
        self._events = events
        self._clock = clock
        self._settings = settings
        self._decorator = decorator
        self._refresh_titles = refresh_titles
        self._processes = processes

    def process_recorder(self, run_dir: Path, role: Role) -> Callable[[int], None]:
        """Return the callback recording each process of `role`'s turn as it is spawned."""
        return partial(self._processes.record, run_dir, role)

    async def run(
        self,
        turn: Turn,
        *,
        agent: Agent,
        task: Task,
        role: Role,
        rung: Rung,
        run_id: int,
        turn_dir: Path,
        run_dir: Path,
        report_submitted: Callable[[], bool],
        on_quota: Callable[[tuple[QuotaWindow, ...]], None] | None = None,
    ) -> TurnEnded | TurnFailed | Stalled | ProtocolError:
        """Consume `turn` through its terminal signal, or stop it when it stalls.

        `report_submitted` is checked after every non-terminal signal and every poll tick. When it
        first holds, the agent gets `report_grace_seconds` to end its own turn, which keeps its
        final usage and message. After that the turn is stopped and its remaining signals drained
        within the shutdown bound. The agent's own terminal signal, failure included, wins;
        without one the turn ends as if the agent had finished. A drain that outlasts the bound
        means shutdown is unconfirmed, so the turn is `Stalled` instead of consuming the report.
        An error from stopping propagates.
        """
        iterator = turn.signals()
        last_message = ""
        grace = _ReportGrace(self._clock, self._settings.orchestration.report_grace_seconds)
        last_signal_at = self._clock.now()
        tool_running = False
        pending_signal = asyncio.create_task(_next_signal(iterator))
        try:
            await self._decorator.set_pane_state(
                task.panes[role], color=ROLE_COLORS[role], glyph=ROLE_GLYPHS[role]
            )
            while True:
                now = self._clock.now()
                timeouts = self._settings.orchestration.timeouts
                if is_stalled(last_signal_at, tool_running, now, timeouts):
                    await turn.stop()
                    drained = await self._drain_stopped_turn(
                        pending_signal,
                        iterator,
                        turn_dir=turn_dir,
                        run_dir=run_dir,
                        agent=agent,
                        task=task,
                        role=role,
                        rung=rung,
                        run_id=run_id,
                        tool_running=tool_running,
                        on_quota=on_quota,
                    )
                    tool_running, pending_signal = drained.tool_running, drained.pending_signal
                    return await self._stalled(task, role)
                poll_timeout = min(
                    self._settings.orchestration.poll_seconds,
                    seconds_until_stall(last_signal_at, tool_running, now, timeouts),
                    grace.remaining(),
                )
                signal_ready = await self._wait_for_signal(pending_signal, poll_timeout)
                if signal_ready:
                    signal = pending_signal.result()
                    pending_signal = asyncio.create_task(_next_signal(iterator))
                    last_signal_at = self._clock.now()
                    self._append_view(run_dir, turn_dir, role, rung, signal)
                    last_message = signal.text if isinstance(signal, Message) else last_message
                    tool_running, terminal = await self._record_signal(
                        signal,
                        agent=agent,
                        task=task,
                        role=role,
                        rung=rung,
                        run_id=run_id,
                        run_dir=run_dir,
                        tool_running=tool_running,
                        on_quota=on_quota,
                    )
                    if terminal is not None:
                        return terminal
                if grace.expired(report_submitted):
                    return await self._stop_for_report(
                        turn,
                        pending_signal,
                        iterator,
                        last_message,
                        turn_dir=turn_dir,
                        run_dir=run_dir,
                        agent=agent,
                        task=task,
                        role=role,
                        rung=rung,
                        run_id=run_id,
                        tool_running=tool_running,
                        on_quota=on_quota,
                    )
        except StopAsyncIteration:
            return ProtocolError()
        except asyncio.CancelledError:
            await turn.stop()
            drained = await asyncio.shield(
                self._drain_stopped_turn(
                    pending_signal,
                    iterator,
                    turn_dir=turn_dir,
                    run_dir=run_dir,
                    agent=agent,
                    task=task,
                    role=role,
                    rung=rung,
                    run_id=run_id,
                    tool_running=tool_running,
                    on_quota=on_quota,
                )
            )
            pending_signal = drained.pending_signal
            raise
        except BaseException:
            await turn.stop()
            raise
        finally:
            if not pending_signal.done():
                pending_signal.cancel()
            await asyncio.gather(pending_signal, return_exceptions=True)
            self._processes.clear(run_dir, role)

    async def _stalled(self, task: Task, role: Role) -> Stalled:
        await self._decorator.set_pane_state(
            task.panes[role], color=HOLD_COLOR, glyph=GLYPH_STALLED
        )
        return Stalled()

    async def _stop_for_report(
        self,
        turn: Turn,
        pending_signal: asyncio.Task[AgentSignal],
        iterator: AsyncIterator[AgentSignal],
        last_message: str,
        *,
        turn_dir: Path,
        run_dir: Path,
        agent: Agent,
        task: Task,
        role: Role,
        rung: Rung,
        run_id: int,
        tool_running: bool,
        on_quota: Callable[[tuple[QuotaWindow, ...]], None] | None = None,
    ) -> TurnEnded | TurnFailed | Stalled:
        await turn.stop()
        drained = await self._drain_stopped_turn(
            pending_signal,
            iterator,
            turn_dir=turn_dir,
            run_dir=run_dir,
            agent=agent,
            task=task,
            role=role,
            rung=rung,
            run_id=run_id,
            tool_running=tool_running,
            on_quota=on_quota,
        )
        if drained.timed_out:
            return await self._stalled(task, role)
        if drained.terminal is None:
            synthetic = TurnEnded(last_message, stopped=True)
            self._append_view(run_dir, turn_dir, role, rung, synthetic)
            return synthetic
        return drained.terminal

    async def _drain_stopped_turn(
        self,
        pending_signal: asyncio.Task[AgentSignal],
        iterator: AsyncIterator[AgentSignal],
        *,
        turn_dir: Path,
        run_dir: Path,
        agent: Agent,
        task: Task,
        role: Role,
        rung: Rung,
        run_id: int,
        tool_running: bool,
        on_quota: Callable[[tuple[QuotaWindow, ...]], None] | None = None,
    ) -> _Drained:
        try:
            async with asyncio.timeout(self._settings.orchestration.shutdown_seconds):  # noqa: TID251 # keep: product deadline
                while True:
                    try:
                        signal = await pending_signal
                    except StopAsyncIteration:
                        return _Drained(tool_running, pending_signal, None, timed_out=False)
                    self._append_view(run_dir, turn_dir, role, rung, signal)
                    tool_running, terminal = await self._record_signal(
                        signal,
                        agent=agent,
                        task=task,
                        role=role,
                        rung=rung,
                        run_id=run_id,
                        run_dir=run_dir,
                        tool_running=tool_running,
                        on_quota=on_quota,
                    )
                    if terminal is not None:
                        return _Drained(tool_running, pending_signal, terminal, timed_out=False)
                    pending_signal = asyncio.create_task(_next_signal(iterator))
        except TimeoutError:
            if not pending_signal.done():
                pending_signal.cancel()
            await asyncio.gather(pending_signal, return_exceptions=True)
            return _Drained(tool_running, pending_signal, None, timed_out=True)

    async def _record_signal(
        self,
        signal: AgentSignal,
        *,
        agent: Agent,
        task: Task,
        role: Role,
        rung: Rung,
        run_id: int,
        run_dir: Path,
        tool_running: bool,
        on_quota: Callable[[tuple[QuotaWindow, ...]], None] | None = None,
    ) -> tuple[bool, TurnEnded | TurnFailed | None]:
        if isinstance(signal, SessionStarted):
            self._sessions.record_session_started(
                run_id=run_id,
                agent=agent,
                session_id=signal.session_id,
                run_dir=run_dir,
                rung=rung,
            )
            await self._refresh_titles(task)
        elif isinstance(signal, Message):
            self._runs.set_last_message(run_id, signal.text)
        elif isinstance(signal, UsageReported):
            self._runs.record_usage(run_id, signal.usage)
            await self._refresh_titles(task)
        elif isinstance(signal, ContextWindowReported):
            self._windows.record(rung.agent, rung.model, signal.tokens)
        elif isinstance(signal, ToolStarted):
            tool_running = True
        elif isinstance(signal, ToolFinished):
            tool_running = False
        elif isinstance(signal, TurnEnded):
            self._runs.set_last_message(run_id, signal.last_message)
            return tool_running, signal
        elif isinstance(signal, TurnFailed):
            return tool_running, signal
        else:
            await self._record_auxiliary_signal(
                signal, agent=agent, task=task, role=role, on_quota=on_quota
            )
        return tool_running, None

    async def _record_auxiliary_signal(
        self,
        signal: AgentSignal,
        *,
        agent: Agent,
        task: Task,
        role: Role,
        on_quota: Callable[[tuple[QuotaWindow, ...]], None] | None = None,
    ) -> None:
        if isinstance(signal, QuotaReported):
            self._quotas.observe(agent.name, signal.windows)
            if on_quota is not None:
                on_quota(signal.windows)
        elif isinstance(signal, Compacted):
            self._events.append(
                EventKind.COMPACTED,
                task_id=task.id,
                message=f"{task.id} {role.value} compacted context",
                data={
                    "role": role.value,
                    "pre_tokens": signal.pre_tokens,
                    "post_tokens": signal.post_tokens,
                },
            )
        elif isinstance(signal, EvidenceFault):
            self._events.append(
                EventKind.ENGINE_FAULT,
                task_id=task.id,
                message=f"{task.id} {role.value} {signal.message}",
                data={
                    SCOPE_KEY: _evidence_scope(role, signal.scope),
                    ERROR_KEY: EvidenceFault.__name__,
                    RECOVERABLE_KEY: True,
                    REPEAT_KEY: 1,
                    DETAIL_KEY: signal.message,
                },
            )
        elif isinstance(signal, EvidenceRecovered):
            scope = _evidence_scope(role, signal.scope)
            open_faults = open_fault_streaks(
                self._events.since(
                    0,
                    kinds=FAULT_EVENT_KINDS,
                    task_id=task.id,
                )
            )
            if any(fault.scope == scope for fault in open_faults):
                self._events.append(
                    EventKind.ENGINE_RECOVERED,
                    task_id=task.id,
                    message=f"{scope} recovered",
                    data={SCOPE_KEY: scope},
                )

    async def _wait_for_signal(
        self, signal_task: asyncio.Task[AgentSignal], timeout: float
    ) -> bool:
        timer_task = asyncio.create_task(self._clock.sleep(timeout))
        try:
            done, _ = await asyncio.wait(
                {signal_task, timer_task}, return_when=asyncio.FIRST_COMPLETED
            )
            return signal_task in done
        finally:
            if not timer_task.done():
                timer_task.cancel()
            await asyncio.gather(timer_task, return_exceptions=True)

    def _append_view(
        self, run_dir: Path, turn_dir: Path, role: Role, rung: Rung, signal: AgentSignal
    ) -> None:
        path = view_log_path(run_dir, role.value)
        make_private_dir(path.parent)
        row = {
            VIEW_TIME_KEY: self._clock.now().isoformat(),
            VIEW_TURN_KEY: turn_dir.name,
            VIEW_RUNG_KEY: asdict(rung),
            VIEW_SIGNAL_KEY: type(signal).__name__,
            **asdict(signal),
        }
        append_private_text(path, json.dumps(row, default=_json_value) + _LINE_ENDING)


def _evidence_scope(role: Role, scope: str | None) -> str:
    return f"{role.value} {scope or _EVIDENCE_SCOPE_SUFFIX}"


def _json_value(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Enum):
        return str(value.value)
    message = f"cannot encode {type(value).__name__} in a turn view"
    raise TypeError(message)


async def _next_signal(signals: AsyncIterator[AgentSignal]) -> AgentSignal:
    return await signals.__anext__()
