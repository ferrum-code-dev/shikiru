"""Maps Antigravity CLI models and usage groups to the quota scopes Shikiru blocks on."""

from __future__ import annotations

from shikiru.agents.contracts import QUOTA_SCOPE_SEPARATOR
from shikiru.plugins.agents.agy.options import AGY_COMMAND

GEMINI_GROUP = "Gemini Models"
CLAUDE_AND_GPT_GROUP = "Claude and GPT models"
GEMINI_SCOPE = f"{AGY_COMMAND}{QUOTA_SCOPE_SEPARATOR}gemini"
CLAUDE_AND_GPT_SCOPE = f"{AGY_COMMAND}{QUOTA_SCOPE_SEPARATOR}claude-gpt"
GROUP_SCOPES = {GEMINI_GROUP: GEMINI_SCOPE, CLAUDE_AND_GPT_GROUP: CLAUDE_AND_GPT_SCOPE}
MODEL_FAMILY_SCOPES = (
    ("gemini-", GEMINI_SCOPE),
    ("claude-", CLAUDE_AND_GPT_SCOPE),
    ("gpt-", CLAUDE_AND_GPT_SCOPE),
)


def model_scope(model: str) -> str:
    """Return the scope of a model by its family: Gemini, Claude or GPT.

    The families match the members `agy usage --json` lists for each group. A model of another
    family, such as the `default` rung, has no identified group, so it takes the agent-wide scope.
    """
    for prefix, scope in MODEL_FAMILY_SCOPES:
        if model.startswith(prefix):
            return scope
    return AGY_COMMAND
