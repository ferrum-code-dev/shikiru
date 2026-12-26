"""Recovery of a turn that ended without a report: retries, quota waits and rung moves."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from shikiru.agents.contracts import FailureKind
from shikiru.clock import to_local
from shikiru.domain.events import EventKind
from shikiru.domain.ladder import move_up, pick_rung
from shikiru.domain.quota_scopes import agent_of
from shikiru.domain.quota_waits import quota_wait_notification
from shikiru.domain.recovery import (
    QUOTA_MARGIN,
    Backoff,
    Escalate,
    Failed,
    NextRung,
    RecoveryPolicy,
    RequeueForQuota,
    ResumeTurn,
    RetryTurn,
    TurnCounters,
    WaitForQuota,
    decide,
    quota_block_until,
    with_known_quota_reset,
)
from shikiru.domain.scheduling import WaitReason
from shikiru.domain.steps import Transition
from shikiru.domain.tasks import EscalationReason, Status
from shikiru.engine.events import emit_rung_changed, emit_turn_failed
from shikiru.engine.turn_context import ORDINARY_TURN, NextTurn

if TYPE_CHECKING:
    from datetime import datetime

    from shikiru.clock import Clock
    from shikiru.config.settings import Settings
    from shikiru.domain.recovery import Action, TurnResult
    from shikiru.domain.tasks import Role, Step, Task
    from shikiru.engine.quota_reconciler import QuotaReconciler
    from shikiru.engine.quota_scopes import QuotaScopes
    from shikiru.engine.transitions import TransitionWriter
    from shikiru.engine.turn_execution import TurnExecution
    from shikiru.store.events import EventLog
    from shikiru.store.quotas import QuotaStore
    from shikiru.store.tasks import TaskStore

QUOTA_BLOCK_REASON = "quota"
_QUOTA_WAIT_EXHAUSTED_MESSAGE = "quota wait exceeded"
_CONTINUE = NextTurn(continue_turn=True)


@dataclass(frozen=True)
class RecoveryStep:
    """What the flow does after a failed turn: run again, re-decide on `execution` or escalate."""

    task: Task
    counters: TurnCounters
    execution: TurnExecution | None = None
    escalation: EscalationReason | None = None
    requeued: bool = False
    next_turn: NextTurn = ORDINARY_TURN


class TurnRecovery:
    """Decides and carries out the recovery of a failed turn; escalation stays with the flow."""

    def __init__(
        self,
        *,
        tasks: TaskStore,
        events: EventLog,
        quota: QuotaStore,
        reconciler: QuotaReconciler,
        scopes: QuotaScopes,
        clock: Clock,
        writer: TransitionWriter,
        settings: Settings,
    ) -> None:
        """Recover through the ladder, the quota blocks and the clock."""
        self._tasks = tasks
        self._events = events
        self._quota = quota
        self._reconciler = reconciler
        self._scopes = scopes
        self._clock = clock
        self._writer = writer
        self._settings = settings

    async def recover(
        self,
        task: Task,
        step: Step,
        role: Role,
        execution: TurnExecution,
        counters: TurnCounters,
    ) -> RecoveryStep:
        """Apply the recovery `domain.recovery.decide` chooses for `execution`'s failed result."""
        execution = self._with_known_reset(execution)
        result = execution.result
        if isinstance(result, Failed) and result.kind is FailureKind.AUTH:
            counters = dataclasses.replace(
                counters, auth_failed_agents=counters.auth_failed_agents | {execution.rung.agent}
            )
        if (
            isinstance(result, Failed)
            and result.kind is FailureKind.UNAVAILABLE
            and counters.unavailable_retries
            >= self._settings.orchestration.retries.unavailable_max_retries
        ):
            counters = dataclasses.replace(
                counters, unavailable_agents=counters.unavailable_agents | {execution.rung.agent}
            )
        emit_turn_failed(
            self._events,
            task,
            step,
            result,
            rung=execution.rung,
            run_id=execution.run_id,
            turn=execution.turn_dir.name,
            role=execution.role,
        )
        is_quota = isinstance(result, Failed) and result.kind is FailureKind.QUOTA
        action = decide(
            result,
            counters,
            self._policy(
                task,
                role,
                counters,
                quota_wait_exhausted=execution.quota_wait_exhausted,
                respect_override=is_quota,
            ),
        )
        if isinstance(result, Failed) and result.kind is FailureKind.QUOTA:
            self._block_quota(task, role, result.resets_at)
        return await self._apply(
            task, step, role, execution=execution, counters=counters, action=action
        )

    def _with_known_reset(self, execution: TurnExecution) -> TurnExecution:
        scope = self._scopes.of(execution.rung)
        windows = [
            window
            for covered in self._scopes.covered_scopes(scope)
            for window in self._quota.windows_for(covered)
        ]
        result = with_known_quota_reset(execution.result, windows, self._clock.now())
        return dataclasses.replace(execution, result=result)

    def _policy(
        self,
        task: Task,
        role: Role,
        counters: TurnCounters,
        *,
        quota_wait_exhausted: bool,
        respect_override: bool = False,
    ) -> RecoveryPolicy:
        current = move_up(
            task,
            role,
            self._settings,
            blocked_scopes=counters.auth_failed_agents,
            scope_of=self._scopes.of,
        )
        blocked = self._blocked_scopes() | counters.auth_failed_agents
        if counters.auth_failed_agents:
            blocked |= counters.unavailable_agents
        different = move_up(
            task,
            role,
            self._settings,
            different_agent=True,
            blocked_scopes=blocked,
            respect_override=respect_override,
            scope_of=self._scopes.of,
        )
        retries = self._settings.orchestration.retries
        return RecoveryPolicy(
            now=self._clock.now(),
            max_quota_wait=timedelta(seconds=self._settings.orchestration.timeouts.max_quota_wait),
            has_next_rung=current is not None,
            has_next_rung_different_agent=different is not None,
            unavailable_initial_seconds=retries.unavailable_initial_seconds,
            unavailable_multiplier=retries.unavailable_multiplier,
            unavailable_max_seconds=retries.unavailable_max_seconds,
            unavailable_max_retries=retries.unavailable_max_retries,
            quota_wait_exhausted=quota_wait_exhausted,
        )

    async def _apply(
        self,
        task: Task,
        step: Step,
        role: Role,
        *,
        execution: TurnExecution,
        counters: TurnCounters,
        action: Action,
    ) -> RecoveryStep:
        if isinstance(action, NextRung):
            return await self._next_rung(
                task, step, role, execution.result, action=action, counters=counters
            )
        if isinstance(action, RequeueForQuota):
            return await self._requeue_for_quota(task, step, role, action.until)
        if isinstance(action, Escalate):
            return RecoveryStep(task, TurnCounters(), escalation=action.reason)
        return await self._retry(task, role, execution, counters, action)

    async def _retry(
        self,
        task: Task,
        role: Role,
        execution: TurnExecution,
        counters: TurnCounters,
        action: WaitForQuota | Backoff | ResumeTurn | RetryTurn,
    ) -> RecoveryStep:
        if isinstance(action, RetryTurn):
            return RecoveryStep(
                task, dataclasses.replace(counters, other_retries=counters.other_retries + 1)
            )
        if isinstance(action, Backoff):
            await self._clock.sleep(action.delay.total_seconds())
            retried = dataclasses.replace(
                counters, unavailable_retries=counters.unavailable_retries + 1
            )
            return RecoveryStep(self._tasks.require(task.id), retried)
        if isinstance(action, ResumeTurn):
            resumed = dataclasses.replace(counters, stall_recoveries=counters.stall_recoveries + 1)
            return RecoveryStep(self._tasks.require(task.id), resumed, next_turn=_CONTINUE)
        terminal = await self._wait_for_quota(task, role)
        if terminal is None:
            return RecoveryStep(self._tasks.require(task.id), counters, next_turn=_CONTINUE)
        exhausted = dataclasses.replace(execution, result=terminal, quota_wait_exhausted=True)
        return RecoveryStep(self._tasks.require(task.id), counters, execution=exhausted)

    async def _next_rung(
        self,
        task: Task,
        step: Step,
        role: Role,
        result: TurnResult,
        *,
        action: NextRung,
        counters: TurnCounters,
    ) -> RecoveryStep:
        blocked = counters.auth_failed_agents
        if action.different_agent:
            blocked |= self._blocked_scopes()
            if counters.auth_failed_agents:
                blocked |= counters.unavailable_agents
        updated = await self._move_rung(
            task, step, role, action.different_agent, result=result, blocked_scopes=blocked
        )
        if updated is not None:
            return RecoveryStep(
                updated,
                TurnCounters(
                    auth_failed_agents=counters.auth_failed_agents,
                    unavailable_agents=counters.unavailable_agents,
                ),
                next_turn=NextTurn(handoff=action.different_agent),
            )
        if isinstance(result, Failed) and result.kind is FailureKind.QUOTA:
            until = quota_block_until(result.resets_at, self._clock.now())
            return await self._requeue_for_quota(task, step, role, until)
        reason = (
            EscalationReason.AGENT_AUTH
            if isinstance(result, Failed) and result.kind is FailureKind.AUTH
            else EscalationReason.LADDER_EXHAUSTED
        )
        return RecoveryStep(task, TurnCounters(), escalation=reason)

    async def _requeue_for_quota(
        self, task: Task, step: Step, role: Role, until: datetime
    ) -> RecoveryStep:
        previous_status = task.status
        self._tasks.set_slot(task.id, None)
        self._tasks.set_wait_reason(task.id, WaitReason.QUOTA)
        transition = Transition.stay(task, step=step, status=Status.QUEUED)
        updated = await self._writer.apply(task, transition, None)
        rung = pick_rung(updated, role, self._settings)
        scope = self._scopes.of(rung)
        now = self._clock.now()
        self._events.append(
            EventKind.QUOTA_WAIT,
            task_id=task.id,
            message=quota_wait_notification(task.id, to_local(until), to_local(now)),
            data={
                "agent": agent_of(scope),
                "scope": scope,
                "until": until.isoformat(),
                "previous_status": previous_status.value,
            },
        )
        return RecoveryStep(updated, TurnCounters(), requeued=True)

    async def _move_rung(
        self,
        task: Task,
        step: Step,
        role: Role,
        different_agent: bool,
        *,
        result: TurnResult,
        blocked_scopes: frozenset[str],
    ) -> Task | None:
        is_quota = isinstance(result, Failed) and result.kind is FailureKind.QUOTA
        move = move_up(
            task,
            role,
            self._settings,
            different_agent=different_agent,
            blocked_scopes=blocked_scopes,
            respect_override=is_quota,
            scope_of=self._scopes.of,
        )
        if move is None:
            return None
        old_rung = pick_rung(task, role, self._settings)
        transition = dataclasses.replace(
            Transition.stay(task, step=step, status=task.status),
            counters=move.counters,
            rung_index=move.rung_index,
            cleared_overrides=move.cleared_overrides,
        )
        updated = await self._writer.apply(task, transition, None)
        new_rung = pick_rung(updated, role, self._settings)
        emit_rung_changed(
            self._events,
            task,
            role,
            old_rung,
            new_rung,
            data={"different_agent": different_agent, "result": type(result).__name__},
        )
        return updated

    def _blocked_scopes(self) -> frozenset[str]:
        return frozenset(block.scope for block in self._quota.active_blocks(self._clock.now()))

    def _block_quota(self, task: Task, role: Role, resets_at: datetime | None) -> None:
        rung = pick_rung(task, role, self._settings)
        scope = self._scopes.of(rung)
        now = self._clock.now()
        until = quota_block_until(resets_at, now)
        self._quota.block(scope, until, QUOTA_BLOCK_REASON, now)
        self._events.append(
            EventKind.QUOTA_BLOCKED,
            task_id=task.id,
            message=f"{scope} quota blocked until {until.isoformat()}",
            data={
                "agent": rung.agent,
                "model": rung.model,
                "scope": scope,
                "until": until.isoformat(),
                "reason": QUOTA_BLOCK_REASON,
            },
        )

    async def _wait_for_quota(self, task: Task, role: Role) -> Failed | None:
        scope = self._scopes.of(pick_rung(task, role, self._settings))
        deadline = self._clock.now() + timedelta(
            seconds=self._settings.orchestration.timeouts.max_quota_wait
        )
        while True:
            current = self._quota.block_for(scope)
            now = self._clock.now()
            if current is None:
                return None
            if current.until > now:
                if now >= deadline:
                    return Failed(
                        kind=FailureKind.QUOTA,
                        resets_at=current.until - QUOTA_MARGIN,
                        message=_QUOTA_WAIT_EXHAUSTED_MESSAGE,
                    )
                remaining = min(current.until, deadline) - now
                delay = min(remaining.total_seconds(), self._reconciler.interval_seconds)
                self._reconciler.expect_check(scope, now + timedelta(seconds=delay))
                await self._clock.sleep(delay)
                await self._reconciler.refresh(scope)
                continue
            self._quota.clear_block(scope)
            self._events.append(
                EventKind.QUOTA_CLEARED,
                task_id=task.id,
                message=f"{scope} quota block cleared",
                data={"agent": agent_of(scope), "scope": scope},
            )
            return None
