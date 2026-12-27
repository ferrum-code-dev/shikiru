"""Rung selection, move-up rules and counter resets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from shikiru.config.settings import LEVEL_ORDER
from shikiru.domain.quota_scopes import agent_scope, covering_scope, is_blocked
from shikiru.domain.tasks import DEFAULT_COMPLEXITY, Counters, Role, Task

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from datetime import datetime

    from shikiru.agents.contracts import Rung
    from shikiru.config.settings import ComplexityName, Settings

REJECTIONS_FIELD = "rejections_on_rung"


def effective_level(task: Task) -> ComplexityName:
    """Return `task`'s persisted Implementer level, falling back to its complexity level."""
    return task.implementer_level or task.complexity or DEFAULT_COMPLEXITY


def persisted_excluded_rungs(task: Task, role: Role, settings: Settings) -> frozenset[Rung]:
    """Return the rungs persisted as excluded for `role` on `task`."""
    if role is Role.IMPLEMENTER and settings.roles.implementer.uses_levels:
        return frozenset(task.implementer_excluded_rungs)
    return frozenset()


def uses_first_free_selection(role: Role, settings: Settings) -> bool:
    """Return whether `role` uses first-free candidate selection under `settings`."""
    return settings.roles.implementer.uses_levels and role in (Role.LEADER, Role.IMPLEMENTER)


def candidate_rungs(task: Task, role: Role, settings: Settings) -> list[Rung]:
    """Return the ordered candidate rungs for `role` on `task`."""
    if role is Role.LEADER:
        return list(settings.roles.leader.ladder)
    if role is Role.IMPLEMENTER:
        if settings.roles.implementer.uses_levels:
            return settings.roles.implementer.candidate_rungs(effective_level(task))
        return settings.roles.implementer.ladder_for(task.complexity or DEFAULT_COMPLEXITY)
    return list(settings.roles.helper.ladder)


def pick_rung(task: Task, role: Role, settings: Settings) -> Rung:
    """Resolve `role`'s rung: the operator override, else the ladder at `rung_index[role]`."""
    override = task.overrides.get(role)
    if override is not None:
        return override
    ladder = candidate_rungs(task, role, settings)
    index = task.rung_index.get(role, 0)
    return ladder[index] if 0 <= index < len(ladder) else ladder[0]


def reset_for_rung_change(counters: Counters) -> Counters:
    """`rejections_on_rung` resets whenever the Implementer's rung changes."""
    return counters.model_copy(update={REJECTIONS_FIELD: 0})


def reset_for_new_iteration(counters: Counters) -> Counters:
    """`consults` resets at the start of every implement/verify iteration."""
    return counters.model_copy(update={"consults": 0})


def reset_for_integration_attempt(counters: Counters) -> Counters:
    """`conflict_rounds` resets at the start of every integration attempt."""
    return counters.model_copy(update={"conflict_rounds": 0})


@dataclass(frozen=True)
class RungMove:
    """The new `rung_index`, the override to clear, `counters` and optional level promotion."""

    rung_index: dict[Role, int]
    cleared_overrides: dict[Role, Rung]
    counters: Counters
    implementer_level: ComplexityName | None = None
    implementer_excluded_rungs: list[Rung] | None = None


@dataclass(frozen=True)
class CandidateSelection:
    """First free candidate index, or the earliest quota-blocked candidate when none is free."""

    index: int | None
    earliest_quota_scope: str | None = None
    earliest_quota_until: datetime | None = None


def select_candidate(
    task: Task,
    role: Role,
    settings: Settings,
    blocked_until: Mapping[str, datetime],
    wait_limit: datetime,
    *,
    excluded_agents: frozenset[str] = frozenset(),
    excluded_rungs: frozenset[Rung] = frozenset(),
    excluded_scopes: frozenset[str] = frozenset(),
    min_index: int = 0,
    respect_override: bool = False,
    scope_of: Callable[[Rung], str] = agent_scope,
) -> CandidateSelection:
    """Select the first free candidate rung, treating a quota reset within `wait_limit` as free.

    When no candidate is free, report the earliest quota reset among candidates that were not
    excluded by auth or outage failures, so mixed quota and auth/outage failures wait for quota.
    """
    if respect_override and role in task.overrides:
        override = task.overrides[role]
        if override.agent in excluded_agents or override in excluded_rungs:
            return CandidateSelection(index=None)
        scope = scope_of(override)
        blocking = covering_scope(scope, blocked_until)
        if is_blocked(scope, excluded_scopes) or (
            blocking is not None and blocked_until[blocking] > wait_limit
        ):
            return CandidateSelection(
                index=None,
                earliest_quota_scope=blocking,
                earliest_quota_until=blocked_until[blocking] if blocking is not None else None,
            )
        return CandidateSelection(index=task.rung_index.get(role, 0))

    candidates = candidate_rungs(task, role, settings)
    all_excluded_rungs = excluded_rungs | persisted_excluded_rungs(task, role, settings)
    earliest_scope: str | None = None
    earliest_until: datetime | None = None
    for index in range(min_index, len(candidates)):
        rung = candidates[index]
        if rung.agent in excluded_agents or rung in all_excluded_rungs:
            continue
        scope = scope_of(rung)
        blocking = covering_scope(scope, blocked_until)
        quota_blocked = is_blocked(scope, excluded_scopes) or (
            blocking is not None and blocked_until[blocking] > wait_limit
        )
        if quota_blocked:
            if blocking is not None:
                until = blocked_until[blocking]
                if earliest_until is None or until < earliest_until:
                    earliest_until = until
                    earliest_scope = blocking
            continue
        return CandidateSelection(index=index)
    return CandidateSelection(
        index=None,
        earliest_quota_scope=earliest_scope,
        earliest_quota_until=earliest_until,
    )


def promote_implementer(task: Task, settings: Settings) -> RungMove | None:
    """Promote the Implementer after rework rejections.

    With `levels`, advances up one level skipping the current `(agent, model, effort)`, or
    advances to the next distinct rung in `high` when already at `high`. Without `levels`,
    falls back to `move_up`.
    """
    implementer = settings.roles.implementer
    if not implementer.uses_levels:
        return move_up(task, Role.IMPLEMENTER, settings)
    current_rung = pick_rung(task, Role.IMPLEMENTER, settings)
    current_level = effective_level(task)
    cleared = (
        {Role.IMPLEMENTER: task.overrides[Role.IMPLEMENTER]}
        if Role.IMPLEMENTER in task.overrides
        else {}
    )
    counters = reset_for_rung_change(task.counters)
    if current_level != LEVEL_ORDER[-1]:
        next_level = LEVEL_ORDER[LEVEL_ORDER.index(current_level) + 1]
        candidates = implementer.candidate_rungs(next_level)
        for index, rung in enumerate(candidates):
            if rung != current_rung:
                return RungMove(
                    rung_index={**task.rung_index, Role.IMPLEMENTER: index},
                    cleared_overrides=cleared,
                    counters=counters,
                    implementer_level=next_level,
                    implementer_excluded_rungs=[current_rung],
                )
        return None
    pool = implementer.level_rungs(LEVEL_ORDER[-1])
    next_excluded = list(dict.fromkeys([*task.implementer_excluded_rungs, current_rung]))
    excluded_set = frozenset(next_excluded)
    start = (
        0 if Role.IMPLEMENTER in task.overrides else task.rung_index.get(Role.IMPLEMENTER, 0) + 1
    )
    for index in range(start, len(pool)):
        if pool[index] not in excluded_set:
            return RungMove(
                rung_index={**task.rung_index, Role.IMPLEMENTER: index},
                cleared_overrides=cleared,
                counters=counters,
                implementer_level=LEVEL_ORDER[-1],
                implementer_excluded_rungs=next_excluded,
            )
    return None


def move_up(
    task: Task,
    role: Role,
    settings: Settings,
    *,
    different_agent: bool = False,
    blocked_scopes: frozenset[str] = frozenset(),
    allow_earlier: bool = True,
    respect_override: bool = False,
    scope_of: Callable[[Rung], str] = agent_scope,
) -> RungMove | None:
    """Advance `role` one rung up its ladder from the rung currently resolved by `pick_rung`.

    Comparing against the resolved rung, not `ladder[rung_index]`, matters because that rung may
    be an operator override; `different_agent=True` then skips ladder rungs on that override's
    agent too. Moving up clears `role`'s override as observed in `task`: an automatic move replaces
    a manual pin, since keeping it would make the move a no-op and could loop recovery on a
    blocked agent. The store clears it only while it still equals that observed rung, so a pin the
    operator set since survives. When `respect_override=True` and `role` has a manual override,
    no automatic move happens and `None` is returned so the task waits on the pinned rung.
    For the Implementer, `rejections_on_rung` also resets, since it counts rework at one rung.
    A rung whose quota scope `blocked_scopes` holds for is skipped (see `covers`), and so is
    every rung of an agent named there. `scope_of` gives each rung's quota scope.

    With `different_agent=True` a rung in the current quota scope is skipped, so the move goes to
    another scope: another agent, or another model group of the same agent. Rungs above the
    current one come first, then the rungs from the bottom of the ladder up, so a role parked on
    the last rung can return to an earlier scope that is no longer blocked. `allow_earlier=False`
    drops that second leg, so the move only ever goes up.

    Returns `None` once no rung satisfies the constraints; the caller then keeps the task on its
    current rung.
    """
    if respect_override and role in task.overrides:
        return None
    ladder = candidate_rungs(task, role, settings)
    current_scope = scope_of(pick_rung(task, role, settings))
    current_index = task.rung_index.get(role, 0)
    above = range(current_index + 1, len(ladder))
    below = range(current_index + 1) if different_agent and allow_earlier else range(0)
    for index in (*above, *below):
        candidate = ladder[index]
        scope = scope_of(candidate)
        if is_blocked(scope, blocked_scopes):
            continue
        if different_agent and scope == current_scope:
            continue
        rung_index = dict(task.rung_index)
        rung_index[role] = index
        cleared = {role: task.overrides[role]} if role in task.overrides else {}
        counters = (
            reset_for_rung_change(task.counters) if role is Role.IMPLEMENTER else task.counters
        )
        return RungMove(rung_index=rung_index, cleared_overrides=cleared, counters=counters)
    return None
