"""Resolves each rung to the quota scope its blocks and windows are kept under."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shikiru.agents.contracts import quota_scoping_for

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
