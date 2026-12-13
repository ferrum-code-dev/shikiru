"""Quota scopes: the keys quota blocks and windows are stored under.

A scope is an agent's name, or `<agent>:<group>` for a plugin that splits its quota by model
group. The agent name alone is the agent-wide scope: it covers every group of that agent and is
also the scope of a rung whose group cannot be identified.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from shikiru.agents.contracts import QUOTA_SCOPE_SEPARATOR

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from datetime import datetime

    from shikiru.agents.contracts import Rung


def agent_scope(rung: Rung) -> str:
    """Return the scope of `rung` when its agent has no finer quota scopes: the agent name."""
    return rung.agent


def agent_of(scope: str) -> str:
    """Return the agent a scope belongs to."""
    return scope.partition(QUOTA_SCOPE_SEPARATOR)[0]


def covers(block_scope: str, scope: str) -> bool:
    """Return whether a block on `block_scope` holds for rungs whose scope is `scope`.

    An agent-wide block covers each of that agent's scopes. A rung whose group is unknown, on
    the agent-wide scope, is held by a block on any of its groups, so it is never chosen as a
    fallback while any group of the agent is blocked. Otherwise the scopes must be equal.
    """
    agent = agent_of(scope)
    if agent_of(block_scope) != agent:
        return False
    return block_scope == scope or agent in {block_scope, scope}


def is_blocked(scope: str, blocked_scopes: Iterable[str]) -> bool:
    """Return whether any of `blocked_scopes` holds for rungs of `scope`."""
    return any(covers(blocked, scope) for blocked in blocked_scopes)


def covering_scope(scope: str, deadlines: Mapping[str, datetime]) -> str | None:
    """Return the blocked scope holding for `scope` with the latest deadline, or `None`.

    `deadlines` maps each blocked scope to its deadline; a tie keeps the scope listed first.
    """
    covering = [blocked for blocked in deadlines if covers(blocked, scope)]
    return max(covering, key=deadlines.__getitem__, default=None)
