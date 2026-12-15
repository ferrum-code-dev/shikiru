"""Dependency-free syntax rules shared by configuration validation and branch rendering."""

from __future__ import annotations

BRANCH_TEMPLATE_FIELDS = frozenset({"task_id", "slug", "jira_id"})
_TEMPLATE_ERROR = (
    "repo.branch_template must be non-empty, contain at least one supported placeholder, "
    "and use only {task_id}, {slug}, or {jira_id} without format syntax"
)
_LEFT_BRACE = "{"
_RIGHT_BRACE = "}"


def validate_branch_template(template: str) -> str:
    """Validate the literal placeholder syntax accepted by `[repo].branch_template`."""
    if not template:
        raise ValueError(_TEMPLATE_ERROR)
    fields: list[str] = []
    index = 0
    while index < len(template):
        character = template[index]
        if character == _RIGHT_BRACE:
            raise ValueError(_TEMPLATE_ERROR)
        if character != _LEFT_BRACE:
            index += 1
            continue
        end = template.find(_RIGHT_BRACE, index + 1)
        if end == -1:
            raise ValueError(_TEMPLATE_ERROR)
        field = template[index + 1 : end]
        if field not in BRANCH_TEMPLATE_FIELDS:
            raise ValueError(_TEMPLATE_ERROR)
        fields.append(field)
        index = end + 1
    if not fields:
        raise ValueError(_TEMPLATE_ERROR)
    return template
