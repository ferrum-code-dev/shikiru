"""Ready-set computation and dispatch gating."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum, auto
from graphlib import CycleError, TopologicalSorter
from typing import TYPE_CHECKING

from shikiru.domain.ladder import (
    candidate_rungs,
    move_up,
    persisted_excluded_rungs,
    pick_rung,
    select_candidate,
    uses_first_free_selection,
)
from shikiru.domain.quota_scopes import agent_scope, covering_scope, is_blocked
from shikiru.domain.steps import task_acting_role
from shikiru.domain.tasks import Role, Status

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from datetime import datetime

    from shikiru.agents.contracts import Rung
    from shikiru.config.settings import Settings
    from shikiru.domain.tasks import Task


class WaitReason(StrEnum):
    """Why a task is waiting instead of running."""

    PAUSED = auto()
    DEPENDENCY = auto()
    SLOT = auto()
    RESOURCES = auto()
    QUOTA = auto()
    PR_OPEN = "PR open"


@dataclass(frozen=True)
class TaskScopes:
    """The quota scope each task's Leader and Implementer rungs resolve to."""

    leader: str
    implementer: str


@dataclass(frozen=True)
class SchedulingGates:
    """Pure data the scheduler gathers before a dispatch pass."""

    free_slots: frozenset[int]
    resources_ok: bool
    blocked_scopes: frozenset[str]
    scopes: Mapping[str, TaskScopes]


@dataclass(frozen=True)
class Dispatch:
    """A task to dispatch into `slot`."""

    task_id: str
    slot: int


@dataclass(frozen=True)
class ReadySchedule:
    """The result of one scheduling pass."""

    dispatches: tuple[Dispatch, ...]
    wait_reasons: Mapping[str, WaitReason]
    dependency_cancelled: tuple[str, ...]


def find_dependency_cycle(dependencies: Mapping[str, Iterable[str]]) -> tuple[str, ...]:
    """Return the task ids on one dependency cycle (a self-edge included), or none."""
    try:
        TopologicalSorter(dependencies).prepare()
    except CycleError as error:
        return tuple(dict.fromkeys(error.args[1]))
    return ()


def dispatch_sort_key(task: Task) -> tuple[bool, int, int]:
    """Order `task` the way dispatch does: requeued first, then priority, then submit order."""
    return (task.requeued_at is None, -task.priority, task.seq)


def occupied_slot_ids(tasks: Sequence[Task]) -> frozenset[int]:
    """Return distinct slots held by running or integrating tasks."""
    return frozenset(
        task.slot
        for task in tasks
        if task.status in (Status.RUNNING, Status.INTEGRATING) and task.slot is not None
    )


def task_scopes(
    task: Task, settings: Settings, scope_of: Callable[[Rung], str] = agent_scope
) -> TaskScopes:
    """Resolve the quota scopes of the Leader and Implementer rungs `task` would use next."""
    return TaskScopes(
        leader=scope_of(pick_rung(task, Role.LEADER, settings)),
        implementer=scope_of(pick_rung(task, Role.IMPLEMENTER, settings)),
    )


def quota_blocked_scopes(scopes: TaskScopes, blocked_until: Mapping[str, datetime]) -> list[str]:
    """Return each blocked block that holds for a role of `scopes`, once each, Leader first."""
    covering = (covering_scope(role, blocked_until) for role in (scopes.leader, scopes.implementer))
    return list(dict.fromkeys(blocking for blocking in covering if blocking is not None))


def quota_blocking_scope(scopes: TaskScopes, blocked_until: Mapping[str, datetime]) -> str | None:
    """Return the blocked scope that holds for `scopes` with the latest deadline; Leader wins."""
    blocked = quota_blocked_scopes(scopes, blocked_until)
    return max(blocked, key=blocked_until.__getitem__, default=None)


def earliest_quota_blocking_scope(
    task: Task,
    settings: Settings,
    blocked_until: Mapping[str, datetime],
    scope_of: Callable[[Rung], str] = agent_scope,
) -> str | None:
    """Return the wake scope for a quota-blocked task across its eligible candidates.

    For a role using first-free selection without a manual pin, the task wakes as soon as any
    candidate's scope resets, so that role's wake scope is the earliest-resetting candidate.
    When both roles are blocked, the later of the two wake scopes gates dispatch; Leader wins ties.
    """
    role_scopes: list[str] = []
    for role in (Role.LEADER, Role.IMPLEMENTER):
        if uses_first_free_selection(role, settings) and role not in task.overrides:
            excluded = persisted_excluded_rungs(task, role, settings)
            candidates = [
                rung for rung in candidate_rungs(task, role, settings) if rung not in excluded
            ]
            covering = [covering_scope(scope_of(rung), blocked_until) for rung in candidates]
            if candidates and all(scope is not None for scope in covering):
                blocked = [scope for scope in covering if scope is not None]
                if blocked:
                    role_scopes.append(min(blocked, key=blocked_until.__getitem__))
                continue
        blocking = covering_scope(scope_of(pick_rung(task, role, settings)), blocked_until)
        if blocking is not None:
            role_scopes.append(blocking)
    return max(role_scopes, key=blocked_until.__getitem__, default=None)


def quota_wait_reroutes(
    task: Task,
    settings: Settings,
    blocked_until: Mapping[str, datetime],
    wait_limit: datetime,
    scope_of: Callable[[Rung], str] = agent_scope,
) -> bool:
    """Return whether the scheduler moves `task` to another scope: its block outlasts `wait_limit`.

    A role moves when the block on its scope outlasts `wait_limit` and a free candidate exists.
    This is the rule the scheduler applies to queued tasks.
    """
    for role in (Role.LEADER, Role.IMPLEMENTER):
        blocking = covering_scope(scope_of(pick_rung(task, role, settings)), blocked_until)
        if blocking is None or blocked_until[blocking] <= wait_limit:
            continue
        if uses_first_free_selection(role, settings):
            selection = select_candidate(
                task,
                role,
                settings,
                blocked_until,
                wait_limit,
                respect_override=True,
                scope_of=scope_of,
            )
            if selection.index is not None and selection.index != task.rung_index.get(role, 0):
                return True
            continue
        moved = move_up(
            task,
            role,
            settings,
            different_agent=True,
            blocked_scopes=frozenset(blocked_until),
            respect_override=True,
            scope_of=scope_of,
        )
        if moved is not None:
            return True
    return False


def running_quota_wait_moves(
    task: Task,
    settings: Settings,
    block_until: datetime,
    budget_ends: datetime,
    blocked_scopes: frozenset[str],
    *,
    scope_of: Callable[[Rung], str] = agent_scope,
) -> bool:
    """Return whether a running turn's quota wait moves `task` to another scope when it gives up.

    The engine fixes the wait's deadline at `budget_ends` when the wait starts. It gives up only
    if the block still outlasts that deadline, and then moves the acting role to another free
    candidate when one exists, the rule the engine's recovery applies.
    """
    if block_until <= budget_ends:
        return False
    role = task_acting_role(task)
    if uses_first_free_selection(role, settings):
        current_scope = scope_of(pick_rung(task, role, settings))
        blocked_until = dict.fromkeys(blocked_scopes, block_until)
        selection = select_candidate(
            task,
            role,
            settings,
            blocked_until,
            budget_ends,
            excluded_scopes=frozenset({current_scope}),
            respect_override=True,
            scope_of=scope_of,
        )
        return selection.index is not None
    moved = move_up(
        task,
        role,
        settings,
        different_agent=True,
        blocked_scopes=blocked_scopes,
        respect_override=True,
        scope_of=scope_of,
    )
    return moved is not None


def _group_queued_tasks(
    tasks: Sequence[Task], by_id: Mapping[str, Task]
) -> tuple[list[Task], dict[str, WaitReason], list[str]]:
    ready: list[Task] = []
    wait_reasons: dict[str, WaitReason] = {}
    dependency_cancelled: list[str] = []
    for task in tasks:
        if task.status != Status.QUEUED:
            continue
        if task.held:
            wait_reasons[task.id] = WaitReason.PAUSED
            continue
        deps = [by_id[dep_id] for dep_id in task.depends_on]
        if any(dep.status == Status.CANCELLED for dep in deps):
            dependency_cancelled.append(task.id)
            continue
        if all(dep.status == Status.DONE for dep in deps):
            ready.append(task)
        else:
            wait_reasons[task.id] = WaitReason.DEPENDENCY
    return ready, wait_reasons, dependency_cancelled


def pick_ready(tasks: Sequence[Task], gates: SchedulingGates) -> ReadySchedule:
    """Return the ready set in dispatch order, gated by slots, resources and quota.

    `tasks` is every task the caller tracks, so dependency statuses can be looked up by id; an
    id that isn't in `tasks` is a caller bug and raises `KeyError`, as does a ready task missing
    from `gates.scopes`.

    Ready tasks are ordered with `requeued_at` set first, then `priority` descending, then `seq`.
    Slot and resources are gates shared by the whole pass: the first one that fails stops
    dispatch there, and every task from that point on shares its `wait_reason`, since a
    lower-priority task never dispatches ahead of a blocked one. Quota is scoped to one task at a
    time (a quota block is the only cross-task effect, but it is still per-scope, not
    per-pass): a quota-blocked task is skipped and dispatch continues with the next one.
    """
    by_id = {task.id: task for task in tasks}
    ready, wait_reasons, dependency_cancelled = _group_queued_tasks(tasks, by_id)

    ordered = sorted(ready, key=dispatch_sort_key)
    remaining_slots = set(gates.free_slots)
    dispatches: list[Dispatch] = []
    stopped_reason: WaitReason | None = None

    for task in ordered:
        if stopped_reason is not None:
            wait_reasons[task.id] = stopped_reason
            continue
        if not remaining_slots:
            stopped_reason = WaitReason.SLOT
            wait_reasons[task.id] = stopped_reason
            continue
        if not gates.resources_ok:
            stopped_reason = WaitReason.RESOURCES
            wait_reasons[task.id] = stopped_reason
            continue
        scopes = gates.scopes[task.id]
        if is_blocked(scopes.leader, gates.blocked_scopes) or is_blocked(
            scopes.implementer, gates.blocked_scopes
        ):
            wait_reasons[task.id] = WaitReason.QUOTA
            continue
        slot = task.slot if task.slot in remaining_slots else min(remaining_slots)
        remaining_slots.discard(slot)
        dispatches.append(Dispatch(task_id=task.id, slot=slot))

    return ReadySchedule(
        dispatches=tuple(dispatches),
        wait_reasons=wait_reasons,
        dependency_cancelled=tuple(dependency_cancelled),
    )
