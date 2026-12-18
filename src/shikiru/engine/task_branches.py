"""Reserve explicit or generated task branch names before Git work begins."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from shikiru.errors import InvariantError
from shikiru.workspace.roots import branch_name

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.domain.tasks import Task
    from shikiru.store.tasks import TaskStore
    from shikiru.workspace.git import Git


@dataclass(frozen=True)
class BranchReservation:
    """The durable branch name and whether the task already owns its Git ref."""

    branch: str
    owned: bool


class TaskBranchReservation:
    """Persist a submitted or generated branch before preparing the task root."""

    def __init__(self, *, tasks: TaskStore, git: Git, project_root: Path) -> None:
        """Inject task persistence and Git validation for the project repository."""
        self._tasks = tasks
        self._git = git
        self._project_root = project_root

    async def reserve(self, task: Task) -> BranchReservation:
        """Return the task's saved branch or create its original generated branch reservation."""
        if task.repo is not None:
            branch = task.repo.branch
            await self._git.validate_branch_name(self._project_root, branch)
            return BranchReservation(branch, True)

        branch = task.reserved_branch or branch_name(task.id, task.title)
        await self._git.validate_branch_name(self._project_root, branch)
        reserved = self._tasks.reserve_branch(task.id, branch)
        if reserved.repo is not None:
            return BranchReservation(reserved.repo.branch, True)
        if reserved.reserved_branch is None:
            message = f"{task.id} has no branch reservation after it was stored"
            raise InvariantError(message)
        return BranchReservation(reserved.reserved_branch, reserved.branch_owned)
