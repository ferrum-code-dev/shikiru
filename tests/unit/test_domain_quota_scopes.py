"""Quota scope rules: which block holds for a rung, and how scoped moves and gates choose."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import Rung
from shikiru.config.settings import AgentConfig
from shikiru.domain.ladder import move_up
from shikiru.domain.quota_scopes import covering_scope, covers
from shikiru.domain.scheduling import SchedulingGates, TaskScopes, WaitReason, pick_ready
from shikiru.domain.tasks import Role, Status
from tests.support.factories import make_settings, make_task

if TYPE_CHECKING:
    from collections.abc import Mapping

    from shikiru.config.settings import Settings

AGY = "agy"
GEMINI = "agy:gemini"
CLAUDE_GPT = "agy:claude-gpt"
GEMINI_RUNG = Rung(agent=AGY, model="gemini-4-hydrogen-low")
GEMINI_HIGH_RUNG = Rung(agent=AGY, model="gemini-4-hydrogen-high")
CLAUDE_RUNG = Rung(agent=AGY, model="claude-sonnet-5-5-low")
UNKNOWN_RUNG = Rung(agent=AGY, model="default")
_EARLIER = datetime(2026, 12, 14, tzinfo=UTC)
_LATER = datetime(2026, 12, 15, tzinfo=UTC)


def _scope(rung: Rung) -> str:
    if rung.model.startswith("gemini-"):
        return GEMINI
    if rung.model.startswith("claude-"):
        return CLAUDE_GPT
    return AGY


def _settings(ladder: list[Rung]) -> Settings:
    return make_settings(implementer_ladder=ladder, agents={AGY: AgentConfig()})


@pytest.mark.parametrize(
    ("block", "scope", "expected"),
    [
        pytest.param("claude", "claude", True, id="same-scope"),
        pytest.param(AGY, GEMINI, True, id="agent-wide-block-holds-every-group"),
        pytest.param(GEMINI, AGY, True, id="group-block-holds-the-unknown-group-rung"),
        pytest.param(GEMINI, GEMINI, True, id="same-group"),
        pytest.param(GEMINI, CLAUDE_GPT, False, id="other-group-stays-healthy"),
        pytest.param("claude", "codex", False, id="other-agent"),
        pytest.param(AGY, "claude", False, id="agent-wide-block-of-another-agent"),
        pytest.param(GEMINI, "claude", False, id="group-block-of-another-agent"),
    ],
)
def test_a_block_holds_for_a_scope_by_its_agent_and_group(
    block: str, scope: str, expected: bool
) -> None:
    assert covers(block, scope) is expected


@pytest.mark.parametrize(
    ("deadlines", "scope", "expected"),
    [
        pytest.param({GEMINI: _LATER, AGY: _EARLIER}, GEMINI, GEMINI, id="own-group-is-later"),
        pytest.param({AGY: _LATER, GEMINI: _EARLIER}, GEMINI, AGY, id="agent-wide-is-later"),
        pytest.param({GEMINI: _LATER}, CLAUDE_GPT, None, id="healthy-group-has-no-block"),
    ],
)
def test_the_covering_block_is_the_one_with_the_latest_deadline(
    deadlines: Mapping[str, datetime], scope: str, expected: str | None
) -> None:
    assert covering_scope(scope, deadlines) == expected


@pytest.mark.parametrize(
    ("ladder", "current_index", "blocked", "expected_index"),
    [
        pytest.param(
            [GEMINI_RUNG, CLAUDE_RUNG], 0, {GEMINI}, 1, id="exhausted-group-moves-to-the-other"
        ),
        pytest.param(
            [GEMINI_RUNG, GEMINI_HIGH_RUNG, CLAUDE_RUNG],
            0,
            set[str](),
            2,
            id="same-group-rung-is-not-a-different-scope",
        ),
        pytest.param([GEMINI_RUNG, CLAUDE_RUNG], 0, {AGY}, None, id="agent-wide-block-stops-all"),
        pytest.param(
            [GEMINI_RUNG, CLAUDE_RUNG], 0, {GEMINI, CLAUDE_GPT}, None, id="every-group-blocked"
        ),
        pytest.param(
            [GEMINI_RUNG, UNKNOWN_RUNG],
            0,
            {GEMINI},
            None,
            id="unknown-group-rung-is-held-by-a-group-block",
        ),
    ],
)
def test_a_quota_move_chooses_another_scope_and_skips_blocked_ones(
    ladder: list[Rung], current_index: int, blocked: set[str], expected_index: int | None
) -> None:
    task = make_task(rung_index={Role.IMPLEMENTER: current_index})
    move = move_up(
        task,
        Role.IMPLEMENTER,
        _settings(ladder),
        different_agent=True,
        blocked_scopes=frozenset(blocked),
        scope_of=_scope,
    )

    assert (None if move is None else move.rung_index[Role.IMPLEMENTER]) == expected_index


@pytest.mark.parametrize(
    ("leader", "implementer", "blocked", "dispatched"),
    [
        pytest.param(GEMINI, GEMINI, {GEMINI}, False, id="exhausted-group-waits"),
        pytest.param(CLAUDE_GPT, CLAUDE_GPT, {GEMINI}, True, id="healthy-group-dispatches"),
        pytest.param(CLAUDE_GPT, CLAUDE_GPT, {AGY}, False, id="legacy-agent-wide-block-waits"),
        pytest.param(CLAUDE_GPT, GEMINI, {GEMINI}, False, id="implementer-group-blocked-waits"),
    ],
)
def test_a_queued_task_waits_only_on_a_scope_one_of_its_roles_is_blocked_on(
    leader: str, implementer: str, blocked: set[str], dispatched: bool
) -> None:
    task = make_task(status=Status.QUEUED)
    gates = SchedulingGates(
        free_slots=frozenset({0}),
        resources_ok=True,
        blocked_scopes=frozenset(blocked),
        scopes={task.id: TaskScopes(leader=leader, implementer=implementer)},
    )

    schedule = pick_ready([task], gates)

    assert bool(schedule.dispatches) is dispatched
    if not dispatched:
        assert schedule.wait_reasons[task.id] is WaitReason.QUOTA
