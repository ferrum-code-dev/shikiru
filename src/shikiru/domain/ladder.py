"""Rung selection, move-up rules and counter resets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from shikiru.domain.quota_scopes import agent_scope, is_blocked
from shikiru.domain.tasks import DEFAULT_COMPLEXITY, Counters, Role, Task

if TYPE_CHECKING:
    from collections.abc import Callable

    from shikiru.agents.contracts import Rung
    from shikiru.config.settings import Settings

REJECTIONS_FIELD = "rejections_on_rung"


def _ladder_for(role: Role, task: Task, settings: Settings) -> list[Rung]:
    if role is Role.LEADER:
        return settings.roles.leader.ladder
    if role is Role.IMPLEMENTER:
        return settings.roles.implementer.ladder_for(task.complexity or DEFAULT_COMPLEXITY)
    return settings.roles.helper.ladder


def pick_rung(task: Task, role: Role, settings: Settings) -> Rung:
    """Resolve `role`'s rung: the operator override, else the ladder at `rung_index[role]`."""
    override = task.overrides.get(role)
    if override is not None:
        return override
    ladder = _ladder_for(role, task, settings)
    return ladder[task.rung_index.get(role, 0)]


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
    """The new `rung_index`, the override to clear and `counters` after moving a role up."""

    rung_index: dict[Role, int]
    cleared_overrides: dict[Role, Rung]
    counters: Counters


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
    ladder = _ladder_for(role, task, settings)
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
