"""Validation of the action flags shared by commands that act on one subject."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from shikiru.errors import UsageError

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence


@dataclass(frozen=True)
class Modifier:
    """An option that refines some actions and is meaningless with any other."""

    option: str
    given: bool
    actions: frozenset[str]


def chosen_action[A: str](
    *,
    subject: str | None,
    actions: Mapping[A, bool],
    modifiers: Sequence[Modifier] = (),
    list_options: Mapping[str, bool] | None = None,
    subjectless_actions: Collection[A] = (),
) -> A | None:
    """Return the one action requested, or `None` for the list and show forms.

    Raises `UsageError` when several actions are given, an action lacks its subject, a modifier
    accompanies an action it does not refine, or a list-only option accompanies a subject or
    action.
    """
    requested = [action for action, given in actions.items() if given]
    if len(requested) > 1:
        message = f"choose only one action: {', '.join(requested)}"
        raise UsageError(message)
    action = requested[0] if requested else None
    if action is not None and subject is None and action not in subjectless_actions:
        message = f"{action} requires an ID"
        raise UsageError(message)
    for modifier in modifiers:
        if modifier.given and action not in modifier.actions:
            message = f"{modifier.option} only applies with {', '.join(sorted(modifier.actions))}"
            raise UsageError(message)
    for option, given in (list_options or {}).items():
        if given and (subject is not None or action is not None):
            message = f"{option} only applies when listing, without an ID or action"
            raise UsageError(message)
    return action
