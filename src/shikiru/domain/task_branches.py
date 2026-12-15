"""Pure rules for task branch templates and Jira identification."""

from __future__ import annotations

import re

from shikiru.branch_templates import validate_branch_template

JIRA_ID_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]*-[0-9]+)(?![A-Za-z0-9])", re.ASCII
)
_NO_JIRA_PATTERN = re.compile(
    r"\b(?:NO\s*-\s*JIRA|no\s+(?:jira\s+)?(?:ticket|issue)|"
    r"without\s+(?:a\s+)?jira\s+(?:ticket|issue)|jira\s*[:=]\s*(?:none|no))\b",
    re.IGNORECASE | re.ASCII,
)
_DESIGNATED_TICKET_PATTERN = re.compile(
    r"\b(?:main|initiating|primary)\s+(?:jira\s+)?(?:ticket|issue)\s*"
    r"(?:is\s+|[:=]\s*)?([A-Za-z][A-Za-z0-9]*-[0-9]+)\b",
    re.IGNORECASE | re.ASCII,
)
_CONTEXT_TICKET_PATTERN = re.compile(
    r"\b(?:context(?:ual)?\s+(?:jira\s+)?(?:ticket|issue)|for\s+context)\s*"
    r"(?:is\s+|[:=]\s*)?([A-Za-z][A-Za-z0-9]*-[0-9]+)\b",
    re.IGNORECASE | re.ASCII,
)
JIRA_ANSWER_ERROR = "enter one Jira key such as ABC-123, or NO-JIRA"
NO_JIRA = "NO-JIRA"
_JIRA_PLACEHOLDER = "{jira_id}"


def render_branch_template(template: str, *, task_id: str, slug: str, jira_id: str | None) -> str:
    """Substitute the validated placeholders literally without normalizing the output."""
    validate_branch_template(template)
    values = {"task_id": task_id, "slug": slug, "jira_id": jira_id or ""}
    return re.sub(r"\{([^{}]+)\}", lambda match: values[match.group(1)], template)


def template_uses_jira(template: str | None) -> bool:
    """Return whether the configured template requires a Jira selection."""
    return template is not None and _JIRA_PLACEHOLDER in template


def normalize_jira_answer(value: str) -> str:
    """Normalize one operator supplied Jira key or the explicit `NO-JIRA` sentinel."""
    answer = value.strip()
    if answer.upper() == NO_JIRA:
        return NO_JIRA
    if JIRA_ID_PATTERN.fullmatch(answer):
        return answer.upper()
    raise ValueError(JIRA_ANSWER_ERROR)


def identify_jira(request: str) -> str | None:
    """Resolve only a sole, clearly designated ticket or explicit no-ticket statement."""
    keys = {match.group(1).upper() for match in JIRA_ID_PATTERN.finditer(request)}
    designated = {match.group(1).upper() for match in _DESIGNATED_TICKET_PATTERN.finditer(request)}
    contextual = {match.group(1).upper() for match in _CONTEXT_TICKET_PATTERN.finditer(request)}
    no_jira = _NO_JIRA_PATTERN.search(request) is not None
    if no_jira:
        if designated or keys - contextual:
            return None
        return NO_JIRA
    if len(designated) == 1:
        return next(iter(designated))
    if designated:
        return None
    if len(keys) == 1:
        return next(iter(keys))
    return None
