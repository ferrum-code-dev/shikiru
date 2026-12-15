from __future__ import annotations

import pytest

from shikiru.domain.task_branches import (
    NO_JIRA,
    identify_jira,
    normalize_jira_answer,
    render_branch_template,
    validate_branch_template,
)


def test_branch_template_repeats_supported_fields_and_keeps_empty_slug() -> None:
    template = "feature/{jira_id}/{task_id}-{slug}-{slug}"

    assert validate_branch_template(template) == template
    assert (
        render_branch_template(template, task_id="T-7", slug="", jira_id="ABC-123")
        == "feature/ABC-123/T-7--"
    )


@pytest.mark.parametrize(
    "template",
    ["", "feature/release", "feature/{unknown}", "feature/{slug:2}", "feature/{task_id!r}"],
)
def test_branch_template_rejects_fields_and_format_syntax_outside_the_contract(
    template: str,
) -> None:
    with pytest.raises(ValueError, match="supported placeholder"):
        validate_branch_template(template)


@pytest.mark.parametrize(
    "request_text",
    ["Implement the change for ABC-12 and coordinate with DEF-3", "ABC-12 or DEF-3"],
)
def test_jira_identification_leaves_multiple_undesignated_tickets_unresolved(
    request_text: str,
) -> None:
    assert identify_jira(request_text) is None


def test_jira_identification_uses_only_the_designated_initiating_ticket() -> None:
    request = "Main Jira ticket: abc-12. Context ticket DEF-3 tracks the dependency."

    assert identify_jira(request) == "ABC-12"


@pytest.mark.parametrize(
    "request_text",
    [
        "Context ticket ABC-12 tracks a dependency.",
        "Contextual issue DEF-3 is background.",
        "Context tickets are ABC-12 and DEF-3.",
        "For context: ABC-12 and DEF-3 track related work.",
    ],
)
def test_contextual_tickets_never_decide_the_initiating_jira(request_text: str) -> None:
    assert identify_jira(request_text) is None


def test_jira_identification_accepts_a_sole_ticket_and_explicit_no_jira() -> None:
    assert identify_jira("Please implement ABC-12.") == "ABC-12"
    assert identify_jira("This request has an explicit NO-JIRA decision.") == NO_JIRA
    assert identify_jira("The task has no Jira ticket.") == NO_JIRA
    assert identify_jira("NO-JIRA applies; context ticket ABC-12 is not initiating.") == NO_JIRA
    assert identify_jira("NO-JIRA applies; context tickets are ABC-12 and DEF-3.") == NO_JIRA


def test_jira_identification_rejects_contradictory_no_jira_and_ticket_evidence() -> None:
    request = "NO-JIRA was requested, but the main ticket is ABC-12."

    assert identify_jira(request) is None


@pytest.mark.parametrize(
    ("answer", "expected"),
    [(" abc-12 ", "ABC-12"), ("no-jira", NO_JIRA), ("NO-JIRA", NO_JIRA)],
)
def test_jira_answers_normalize_one_key_or_the_sentinel(answer: str, expected: str) -> None:
    assert normalize_jira_answer(answer) == expected


@pytest.mark.parametrize("answer", ["", "ABC-1 DEF-2", "please use ABC-1", "12-ABC"])
def test_jira_answers_reject_prose_and_multiple_or_invalid_keys(answer: str) -> None:
    with pytest.raises(ValueError, match="one Jira key"):
        normalize_jira_answer(answer)
