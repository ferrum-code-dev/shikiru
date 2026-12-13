from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from rich.cells import cell_len
from rich.console import Console, RenderableType

from shikiru.dashboard.blocker_rows import blocker_rows
from shikiru.dashboard.briefing_view import header_text
from shikiru.dashboard.contract import (
    QuotaWaitView,
    TaskBlockerView,
    TaskDetailView,
    TaskReferenceView,
    TaskRelationshipsView,
)
from shikiru.dashboard.fold_bodies import NO_CRITERIA, DescriptionBody
from shikiru.domain.scheduling import WaitReason
from shikiru.domain.tasks import Status
from shikiru.ui.glyphs import GLYPH_WARNING
from shikiru.ui.strip import TaskStripData
from shikiru.ui.tokens import ALERT_COLOR, AMBER, SECONDARY_TEXT_COLOR, STYLE_BOLD

if TYPE_CHECKING:
    from rich.text import Text

    from shikiru.config.settings import ComplexityName

NOW = datetime(2026, 1, 1, tzinfo=UTC)
_BOLD_AMBER = f"{STYLE_BOLD} {AMBER}"
_BOLD_ALERT = f"{STYLE_BOLD} {ALERT_COLOR}"
_BOLD_GREY = f"{STYLE_BOLD} {SECONDARY_TEXT_COLOR}"
_PLAIN_GREY = f"not {STYLE_BOLD} {SECONDARY_TEXT_COLOR}"


def _detail(**overrides: Any) -> TaskDetailView:
    fields: dict[str, Any] = {
        "task_id": "T-1",
        "title": "Ship parser",
        "status": Status.QUEUED.value,
        "status_reason": None,
        "mode": "implement",
        "step": "implement",
        "acting_role": "implementer",
        "iteration": 1,
        "holds": (),
        "wait_reason": None,
        "ownership": (),
        "request": "",
        "acceptance_criteria": (),
        "progress": TaskStripData(task_id="T-1", title="Ship parser"),
        "latest_report": None,
        "latest_verdict": None,
        "branch": None,
        "worktree_path": "",
        "window_id": None,
        "sessions": (),
    }
    fields.update(overrides)
    return TaskDetailView(**fields)


def _reference(task_id: str, title: str, status: str) -> TaskReferenceView:
    return TaskReferenceView(
        task_id=task_id, title=title, status=status, status_reason=None, mode=None
    )


def _relationships(blocking: tuple[TaskReferenceView, ...]) -> TaskRelationshipsView:
    parent = _reference("T-0", "Parent", Status.QUEUED.value)
    return TaskRelationshipsView(
        family_parent=parent,
        family_root=parent,
        family_children=(),
        family_child_count=0,
        dependencies=blocking,
        dependency_count=len(blocking),
        blocking_dependencies=blocking,
        blocking_dependency_count=len(blocking),
        dependents=(),
        dependent_count=0,
        replacements=(),
        replacement_count=0,
        family_outcomes=(),
        page_offset=0,
        page_size=10,
        has_more=False,
    )


def _styles(text: Text, fragment: str) -> set[str]:
    start = text.plain.index(fragment)
    end = start + len(fragment)
    return {str(span.style) for span in text.spans if span.start < end and span.end > start}


def _rendered_lines(renderable: RenderableType) -> list[str]:
    console = Console(width=80, record=True, color_system=None, file=io.StringIO())
    console.print(renderable)
    return [line for line in console.export_text().splitlines() if line.strip()]


_SLOT_BLOCKER = TaskBlockerView(
    kind=WaitReason.SLOT.value,
    headline="Waits for a slot",
    details=("Starts when a slot frees.",),
)
_DEPENDENCY_BLOCKER = TaskBlockerView(
    kind=WaitReason.DEPENDENCY.value,
    headline="Waiting on dependency · T-2 queued",
)
_QUOTA_BLOCKER = TaskBlockerView(
    kind=WaitReason.QUOTA.value,
    headline="claude quota",
    details=("Waits for reset; the block lifts within max_quota_wait.",),
    quota_wait=QuotaWaitView(
        agent="claude",
        until=NOW + timedelta(minutes=80),
        refresh_at=NOW + timedelta(minutes=5),
    ),
)


@pytest.mark.parametrize(
    ("blocker", "cause", "details"),
    [
        pytest.param(_SLOT_BLOCKER, "Waits for a slot", ("Starts when a slot frees.",), id="slot"),
        pytest.param(
            _DEPENDENCY_BLOCKER, "Waiting on dependency · T-2 queued", (), id="dependency"
        ),
        pytest.param(
            _QUOTA_BLOCKER,
            "claude quota",
            ("Waits for reset; the block lifts within max_quota_wait.",),
            id="quota",
        ),
    ],
)
def test_blocker_headline_has_an_amber_glyph_and_normal_cause_with_grey_details(
    blocker: TaskBlockerView, cause: str, details: tuple[str, ...]
) -> None:
    rows = blocker_rows(_detail(blockers=(blocker,)), NOW)

    label, (headline,) = rows[0]
    assert label.plain == "Blockers"
    assert _styles(headline, GLYPH_WARNING) == {_BOLD_AMBER}
    assert not any(AMBER in style for style in _styles(headline, cause))
    assert cause in headline.plain
    for index, detail in enumerate(details, start=1):
        _, (detail_text,) = rows[index]
        assert detail_text.plain == detail
        assert detail_text.style == SECONDARY_TEXT_COLOR


def test_a_quota_wait_headline_counts_down_to_the_clock_it_is_worded_for() -> None:
    _, (headline,) = blocker_rows(_detail(blockers=(_QUOTA_BLOCKER,)), NOW)[0]

    assert "in 1h 20m" in headline.plain


def test_a_blocker_waiting_on_a_cancelled_dependency_paints_glyph_and_headline_alert() -> None:
    cancelled = _reference("T-2", "Add database", Status.CANCELLED.value)
    view = _detail(
        blockers=(_DEPENDENCY_BLOCKER,),
        relationships=_relationships((cancelled,)),
    )

    _, (headline,) = blocker_rows(view, NOW)[0]

    assert _styles(headline, GLYPH_WARNING) == {_BOLD_ALERT}
    assert _styles(headline, _DEPENDENCY_BLOCKER.headline) == {ALERT_COLOR}


def test_a_blocker_waiting_on_a_live_dependency_stays_amber() -> None:
    queued = _reference("T-2", "Add database", Status.QUEUED.value)
    view = _detail(blockers=(_DEPENDENCY_BLOCKER,), relationships=_relationships((queued,)))

    _, (headline,) = blocker_rows(view, NOW)[0]

    assert _styles(headline, GLYPH_WARNING) == {_BOLD_AMBER}


def test_occupant_status_column_aligns_by_terminal_cells_for_wide_titles() -> None:
    occupants = (
        TaskReferenceView("T-2", "abc", Status.QUEUED.value, None, None),
        TaskReferenceView("T-3", "数据库", Status.RUNNING.value, None, None),
    )
    blocker = TaskBlockerView(kind=WaitReason.SLOT.value, headline="Waits", related_tasks=occupants)

    rows = blocker_rows(_detail(blockers=(blocker,)), NOW)
    occupant_lines = [text for _, (text,) in rows[1:]]

    status_columns = {
        cell_len(line.plain[: line.plain.index(status)])
        for line, status in zip(occupant_lines, ("queued", "running"), strict=True)
    }
    assert len(status_columns) == 1


_COMPLEXITY_CASES = [
    pytest.param("low", "Low", id="low"),
    pytest.param("normal", "Normal", id="normal"),
    pytest.param("high", "High", id="high"),
]


@pytest.mark.parametrize(("complexity", "shown"), _COMPLEXITY_CASES)
def test_recorded_complexity_follows_the_title_with_its_level_bold_and_the_word_grey(
    complexity: ComplexityName, shown: str
) -> None:

    header = header_text(_detail(complexity=complexity), NOW, compact=False)

    assert header.plain.splitlines()[0] == f"T-1 · Ship parser · {shown} complexity"
    assert _styles(header, shown) == {_BOLD_GREY}
    assert _styles(header, "complexity") == {_PLAIN_GREY}


def test_compact_header_keeps_the_recorded_complexity_on_the_title_line() -> None:
    header = header_text(_detail(complexity="high"), NOW, compact=True)

    assert header.plain.splitlines()[0] == "T-1 · Ship parser · High complexity"


def test_unset_complexity_leaves_the_title_without_a_suffix() -> None:
    header = header_text(_detail(complexity=None), NOW, compact=False)

    assert header.plain.splitlines()[0] == "T-1 · Ship parser"


def test_description_lists_the_criteria_and_drops_the_request_section_they_came_from() -> None:
    view = _detail(
        request="Make the parser strict\n\n## Acceptance criteria\n- from the request\n",
        acceptance_criteria=("rejects bad input", "keeps good input"),
    )

    assert _rendered_lines(DescriptionBody(view)) == [
        "Make the parser strict",
        "Acceptance criteria",
        "• rejects bad input",
        "• keeps good input",
    ]


def test_description_without_criteria_shows_the_notice_under_the_request() -> None:
    view = _detail(request="Make the parser strict\n\n- a list that is not criteria\n")

    assert _rendered_lines(DescriptionBody(view)) == [
        "Make the parser strict",
        "- a list that is not criteria",
        "Acceptance criteria",
        NO_CRITERIA,
    ]
