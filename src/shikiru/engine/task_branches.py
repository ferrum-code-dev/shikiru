"""Resolve Jira family decisions and reserve task branch names before Git work begins."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from shikiru.domain.steps import Transition
from shikiru.domain.task_branches import (
    identify_jira,
    render_branch_template,
    template_uses_jira,
)
from shikiru.domain.tasks import EscalationReason
from shikiru.errors import InvariantError
from shikiru.workspace.roots import branch_name, slugify

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.config.settings import Settings
    from shikiru.domain.tasks import Task
    from shikiru.engine.escalations import EscalationRaiser
    from shikiru.store.tasks import TaskStore
    from shikiru.workspace.git import Git

JIRA_IDENTIFICATION_QUESTION = (
    "Choose the initiating Jira ticket for this task family. Enter one Jira key such as "
    "ABC-123, or enter NO-JIRA; NO-JIRA is recommended. Context tickets in the request do not "
    "choose the branch."
)
JIRA_IDENTIFICATION_ATTEMPTED = (
    "The initiating request did not identify exactly one initiating ticket or explicitly select "
    "NO-JIRA. No branch or worktree has been created."
)


@dataclass(frozen=True)
class BranchReservation:
    """The durable branch name and whether the task already owns its Git ref."""

    branch: str
    owned: bool


class TaskBranchReservation:
    """Select a family's Jira value and persist a task's first branch before preparing its root."""

    def __init__(
        self,
        *,
        tasks: TaskStore,
        git: Git,
        project_root: Path,
        settings: Settings,
        escalations: EscalationRaiser,
    ) -> None:
        """Inject task persistence, Git ref validation and durable escalation handling."""
        self._tasks = tasks
        self._git = git
        self._project_root = project_root
        self._settings = settings
        self._escalations = escalations

    async def reserve(self, task: Task) -> BranchReservation | None:
        """Return the saved branch reservation, escalating when Jira evidence is ambiguous."""
        if task.repo is not None:
            return BranchReservation(task.repo.branch, True)
        if task.reserved_branch is not None:
            return BranchReservation(task.reserved_branch, task.branch_owned)

        template = task.branch_template or self._settings.repo.branch_template
        jira_id: str | None = None
        if template is not None and template_uses_jira(template):
            root = self._tasks.family_root(task.id)
            jira_id = root.jira_id
            if jira_id is None:
                jira_id = identify_jira(root.request)
            if jira_id is None:
                await self._escalate_jira(task, template)
                return None

        branch = (
            branch_name(task.id, task.title)
            if template is None
            else render_branch_template(
                template,
                task_id=task.id,
                slug=slugify(task.title),
                jira_id=jira_id,
            )
        )
        await self._git.validate_branch_name(self._project_root, branch)
        reserved = self._tasks.reserve_branch(task.id, branch, jira_id=jira_id)
        if reserved.repo is not None:
            return BranchReservation(reserved.repo.branch, True)
        if reserved.reserved_branch is None:
            message = f"{task.id} has no branch reservation after it was stored"
            raise InvariantError(message)
        return BranchReservation(reserved.reserved_branch, reserved.branch_owned)

    async def _escalate_jira(self, task: Task, template: str) -> None:
        transition = Transition.escalate_current(task, EscalationReason.JIRA_IDENTIFICATION)

        def apply_state() -> Task:
            self._tasks.reserve_branch_template(task.id, template)
            self._tasks.apply_transition(task.id, transition)
            self._tasks.set_slot(task.id, None)
            self._tasks.set_wait_reason(task.id, None)
            return self._tasks.require(task.id)

        await self._escalations.raise_escalation(
            task,
            step=transition.step,
            reason=EscalationReason.JIRA_IDENTIFICATION,
            question=JIRA_IDENTIFICATION_QUESTION,
            attempted=JIRA_IDENTIFICATION_ATTEMPTED,
            reports=(),
            facts="",
            view_tail="",
            apply_state=apply_state,
        )
