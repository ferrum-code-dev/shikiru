"""Runs a step's turn to its transition, the boundary every turn shares."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from shikiru.config.settings import LEVEL_ORDER
from shikiru.domain.ladder import effective_level, pick_rung
from shikiru.domain.recovery import ProtocolError, TurnCounters
from shikiru.domain.reports import (
    DECISION_CHANGES_REQUESTED,
    ConsultAnswer,
    FeedbackAnalysis,
    ImplementationReport,
    Verdict,
)
from shikiru.domain.steps import Transition, next_step
from shikiru.domain.tasks import EscalationReason, Role, Status, Step
from shikiru.engine.events import emit_rung_changed, emit_turn_failed
from shikiru.engine.turn_loop import TurnOverrides, TurnsStopped
from shikiru.errors import InvariantError, UsageError

if TYPE_CHECKING:
    from shikiru.agents.contracts import Rung
    from shikiru.config.settings import Settings
    from shikiru.domain.feedback import FeedbackInput
    from shikiru.domain.reports import Report, ReportKind
    from shikiru.domain.steps import Outcome
    from shikiru.domain.tasks import Task
    from shikiru.engine.acceptance import AcceptanceGuard
    from shikiru.engine.escalation_filing import EscalationFiler
    from shikiru.engine.transitions import TransitionWriter
    from shikiru.engine.turn_execution import TurnExecution
    from shikiru.engine.turn_loop import TurnLoop
    from shikiru.prompts.renderer import PromptName
    from shikiru.store.escalations import EscalationStore
    from shikiru.store.events import EventLog


class TurnStopped(Exception):
    """Stop a caller's sequence after its task escalates or pauses."""


class StepRunner:
    """Runs a step's turn, settles its report and applies the transition the report earns."""

    def __init__(
        self,
        *,
        loop: TurnLoop,
        acceptance: AcceptanceGuard,
        escalations: EscalationFiler,
        writer: TransitionWriter,
        events: EventLog,
        escalation_store: EscalationStore,
        settings: Settings,
    ) -> None:
        """Run turns through `loop`, guard acceptance, then transition or escalate."""
        self._loop = loop
        self._acceptance = acceptance
        self._escalations = escalations
        self._writer = writer
        self._events = events
        self._escalation_store = escalation_store
        self._settings = settings
        self._promoted_skip: dict[str, tuple[int, Rung, int]] = {}

    async def run_step(
        self,
        task: Task,
        step: Step,
        counters: TurnCounters,
        *,
        conflict_context: str | None = None,
        force_new_turn: bool = False,
    ) -> tuple[Task, TurnCounters, bool]:
        """Run one domain step through its turn and recovery loop; report whether it stopped."""
        if force_new_turn:
            self._loop.forget_resume(task.id)
        resume_step = (
            self._escalation_store.consult_resume_step(task.id)
            if step is Step.CONSULT and task.counters.consults == 0
            else None
        )
        skip_rung: Rung | None = None
        min_index = 0
        if step is Step.IMPLEMENT:
            promoted = self._promoted_skip.pop(task.id, None)
            if promoted is not None and promoted[0] == task.iteration:
                _, skip_rung, min_index = promoted
        result = await self._loop.run(
            task,
            step,
            counters,
            TurnOverrides(
                conflict_context=conflict_context,
                skip_rung=skip_rung,
                min_index=min_index,
            ),
        )
        if isinstance(result, TurnsStopped):
            return result.task, result.counters, True
        outcome = await self._acceptance.settle(result.task, result.report, result.execution)
        try:
            current, escalated = await self.advance(result.task, outcome, resume_step=resume_step)
        except UsageError as error:
            escalated_task = await self._escalate_scope_change_protocol(
                result.task,
                step,
                outcome,
                error,
                execution=result.execution,
            )
            return escalated_task, TurnCounters(), True
        return current, TurnCounters(), escalated

    async def run_report_turn(
        self,
        task: Task,
        *,
        role: Role,
        template: PromptName,
        kind: ReportKind,
        feedback: FeedbackInput | None = None,
        conflict_context: str | None = None,
    ) -> tuple[Task, ImplementationReport | Verdict | FeedbackAnalysis]:
        """Run one integration report through the shared turn and recovery loop."""
        result = await self._loop.run(
            task,
            Step.INTEGRATE,
            TurnCounters(),
            TurnOverrides(
                role=role,
                template=template,
                kind=kind,
                feedback=feedback,
                conflict_context=conflict_context,
            ),
        )
        if isinstance(result, TurnsStopped):
            raise TurnStopped
        report: Report = result.report
        if not isinstance(report, ImplementationReport | Verdict | FeedbackAnalysis):
            message = f"{result.task.id} integration turn returned an unexpected report"
            raise InvariantError(message)
        return result.task, await self._acceptance.settle(result.task, report, result.execution)

    async def advance(
        self,
        task: Task,
        outcome: Outcome,
        *,
        role: Role | None = None,
        resume_step: Step | None = None,
    ) -> tuple[Task, bool]:
        """Apply the transition `outcome` earns `task`; report whether it escalated."""
        transition = next_step(task, outcome, self._settings)
        if (
            isinstance(outcome, ConsultAnswer)
            and transition.status is not Status.ESCALATED
            and resume_step is not None
            and resume_step is not Step.TRIAGE
        ):
            status = Status.INTEGRATING if resume_step is Step.INTEGRATE else Status.RUNNING
            transition = replace(transition, step=resume_step, status=status)
        if transition.status is Status.ESCALATED:
            escalated = await self._escalations.escalate(task, transition, outcome, role=role)
            return escalated, True
        updated = await self._writer.apply(task, transition, outcome)
        if isinstance(outcome, Verdict):
            if (
                outcome.decision == DECISION_CHANGES_REQUESTED
                and self._settings.roles.implementer.uses_levels
                and transition.implementer_level is not None
            ):
                old_rung = pick_rung(task, Role.IMPLEMENTER, self._settings)
                min_index = (
                    updated.rung_index.get(Role.IMPLEMENTER, 0)
                    if transition.implementer_level == LEVEL_ORDER[-1]
                    and effective_level(task) == LEVEL_ORDER[-1]
                    else 0
                )
                self._promoted_skip[task.id] = (updated.iteration, old_rung, min_index)
            self._emit_rung_moves(task, updated, outcome.decision)
        return updated, False

    def _emit_rung_moves(self, task: Task, updated: Task, reason: str) -> None:
        """Record any rung a verdict transition moved, so the move is visible in history."""
        for role in Role:
            old_rung = pick_rung(task, role, self._settings)
            new_rung = pick_rung(updated, role, self._settings)
            if old_rung != new_rung:
                emit_rung_changed(
                    self._events, updated, role, old_rung, new_rung, data={"reason": reason}
                )

    async def _escalate_scope_change_protocol(
        self,
        task: Task,
        step: Step,
        outcome: Outcome,
        error: UsageError,
        *,
        execution: TurnExecution,
    ) -> Task:
        emit_turn_failed(
            self._events,
            task,
            step,
            ProtocolError(),
            rung=execution.rung,
            run_id=execution.run_id,
            turn=execution.turn_dir.name,
            role=execution.role,
        )
        transition = Transition.escalate(task, EscalationReason.AGENT_PROTOCOL, step=step)
        return await self._escalations.escalate(task, transition, outcome, question=str(error))
