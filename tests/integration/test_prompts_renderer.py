from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from shikiru.domain.acceptance import ACCEPTANCE_CRITERIA_HEADING
from shikiru.domain.fencing import fence
from shikiru.prompts.renderer import (
    REPORT_INSTRUCTION,
    PromptName,
    PromptRenderer,
)

if TYPE_CHECKING:
    from pathlib import Path

_REQUEST = "Add retries to the flaky parser"
_WORKSPACE = "/projects/demo/.shikiru/worktrees/T-7"
_PLANS_DIR = "/projects/demo/.shikiru/plans"
_BASE = "release-7"
_FEEDBACK_PROMPTS = (
    PromptName.FEEDBACK_ANALYSIS,
    PromptName.FEEDBACK_REWORK,
    PromptName.FEEDBACK_VERIFY,
)
_FENCING_REPORT_JSON = '{"note": "closes a ```` fence early"}'


def _full_context(name: PromptName) -> dict[str, Any]:
    context: dict[str, Any] = {
        "request": _REQUEST,
        "task_id": "T-7",
        "workspace": _WORKSPACE,
        "trackers": ["tasks/plan.md", "tasks/todo.md"],
        "reports": [{"label": "Implementation", "json": _FENCING_REPORT_JSON}],
        "required_mode": "",
        "operator_messages": [],
    }
    if name is PromptName.CONSULT:
        context["question"] = "Which retry library should I use?"
        context["operator_decision"] = None
    if name is PromptName.TRIAGE:
        context["operator_decision"] = None
    if name in (PromptName.VERIFY, PromptName.PULL_REQUEST_DESCRIPTION):
        context["facts"] = "git log --oneline base..HEAD"
        context["base"] = _BASE
        context["final_round"] = False
    if name in _FEEDBACK_PROMPTS:
        context["mode"] = "implement"
        context["operator_decision"] = None
        context["feedback_snapshot"] = "{}"
        context["feedback_analysis"] = "{}"
        context["feedback_work"] = ['{"id": "w1"}']
        context["facts"] = "git log --oneline base..HEAD"
        context["base"] = _BASE
        context["final_round"] = False
    if name in (PromptName.CONFLICTS, PromptName.FOREIGN_HEAD):
        context["conflict"] = ""
    if name in (PromptName.CONFLICTS, PromptName.HANDOFF, PromptName.FOREIGN_HEAD):
        context["facts"] = "git status --porcelain"
    return context


@pytest.mark.parametrize("name", list(PromptName))
def test_every_template_renders_the_request_the_workspace_fenced_reports_and_ends_with_the_report(
    tmp_path: Path, name: PromptName
) -> None:
    renderer = PromptRenderer(tmp_path)

    rendered = renderer.render(name, _full_context(name))

    assert _REQUEST in rendered
    assert f"`{_WORKSPACE}`" in rendered
    assert fence(_FENCING_REPORT_JSON, "json") in rendered
    assert rendered.rstrip().endswith(REPORT_INSTRUCTION)


@pytest.mark.parametrize("name", [PromptName.TRIAGE, PromptName.PLAN])
def test_triage_and_planning_name_the_acceptance_criteria_heading_the_dashboard_reads(
    tmp_path: Path, name: PromptName
) -> None:
    rendered = PromptRenderer(tmp_path).render(name, _full_context(name))

    assert f"## {ACCEPTANCE_CRITERIA_HEADING}" in rendered


def test_verify_points_the_leader_at_the_diff_against_the_base(tmp_path: Path) -> None:
    rendered = PromptRenderer(tmp_path).render(PromptName.VERIFY, _full_context(PromptName.VERIFY))

    assert f"git diff {_BASE}...HEAD" in rendered


@pytest.mark.parametrize(
    "name",
    [
        PromptName.IMPLEMENT,
        PromptName.REWORK,
        PromptName.FEEDBACK_REWORK,
        PromptName.CONFLICTS,
        PromptName.PLAN,
        PromptName.VERIFY,
        PromptName.FEEDBACK_VERIFY,
    ],
)
def test_committing_turns_follow_project_convention_or_default_to_conventional_commits(
    tmp_path: Path, name: PromptName
) -> None:
    rendered = " ".join(PromptRenderer(tmp_path).render(name, _full_context(name)).split())

    assert "target project's" in rendered
    assert "documented" in rendered
    assert "Conventional Commits" in rendered
    assert "if none is" in rendered
    if name is PromptName.FEEDBACK_VERIFY:
        assert "no task reference" in rendered
    else:
        assert "Task: T-7" in rendered


@pytest.mark.parametrize("name", list(PromptName))
def test_every_template_shows_the_trackers_line_and_no_plans_folder_when_trackers_are_set(
    tmp_path: Path, name: PromptName
) -> None:
    rendered = PromptRenderer(tmp_path).render(name, _full_context(name))

    assert "Trackers: `tasks/plan.md`, `tasks/todo.md`" in rendered
    assert "Plans folder:" not in rendered


@pytest.mark.parametrize("name", list(PromptName))
def test_every_template_shows_the_plans_folder_and_no_trackers_line_without_trackers(
    tmp_path: Path, name: PromptName
) -> None:
    context = _full_context(name)
    context["trackers"] = []
    context["plans_dir"] = _PLANS_DIR
    rendered = PromptRenderer(tmp_path).render(name, context)

    assert f"Plans folder: `{_PLANS_DIR}`" in rendered
    assert "Trackers:" not in rendered


def test_tracker_updates_are_not_asked_for_when_there_are_no_trackers(tmp_path: Path) -> None:
    renderer = PromptRenderer(tmp_path)
    for name in (PromptName.IMPLEMENT, PromptName.REWORK, PromptName.FEEDBACK_REWORK):
        context = _full_context(name)
        context["trackers"] = []
        context["plans_dir"] = _PLANS_DIR
        rendered = renderer.render(name, context)

        assert "keep the trackers current" not in rendered


def test_a_project_override_replaces_the_packaged_template(tmp_path: Path) -> None:
    overrides_dir = tmp_path / ".shikiru" / "prompts"
    overrides_dir.mkdir(parents=True)
    (overrides_dir / "triage.md.j2").write_text("CUSTOM {{ request }}\n{{ report_instruction }}\n")
    renderer = PromptRenderer(tmp_path)

    rendered = renderer.render(
        PromptName.TRIAGE, {"request": _REQUEST, "trackers": [], "reports": []}
    )

    assert rendered.startswith("CUSTOM")
