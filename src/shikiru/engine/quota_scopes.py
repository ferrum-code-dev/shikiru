"""Resolves each rung to the quota scope its blocks and windows are kept under."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shikiru.agents.contracts import quota_scoping_for
from shikiru.domain.quota_scopes import agent_of

if TYPE_CHECKING:
    from shikiru.agents.contracts import Rung
    from shikiru.engine.agents import AgentPool


class QuotaScopes:
    """Asks each rung's agent plugin for the quota scope of the rung's model."""

    def __init__(self, agents: AgentPool) -> None:
        """Resolve scopes through the plugins `agents` builds."""
        self._agents = agents

    def of(self, rung: Rung) -> str:
        """Return the quota scope of `rung`: its model group, or the agent name if none applies."""
        scoping = quota_scoping_for(self._agents.get(rung.agent))
        return rung.agent if scoping is None else scoping.quota_scope(rung.model)

    def covered_scopes(self, scope: str) -> tuple[str, ...]:
        """Return the scopes whose windows a block on `scope` is exhausted on.

        A group's block covers its own scope; an agent's whole-quota block covers the agent and
        every group scope the agent reports.
        """
        agent = agent_of(scope)
        if scope != agent:
            return (scope,)
        scoping = quota_scoping_for(self._agents.get(agent))
        return (agent,) if scoping is None else (agent, *scoping.quota_scopes())
