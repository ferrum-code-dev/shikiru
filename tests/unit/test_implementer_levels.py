from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import FailureKind, Rung
from shikiru.config.loader import load_settings
from shikiru.config.settings import (
    AgentConfig,
    ComplexityName,
    ImplementerConfig,
    ImplementerLevelsConfig,
    RolesConfig,
    Settings,
)
from shikiru.domain.ladder import (
    effective_level,
    pick_rung,
    promote_implementer,
    select_candidate,
)
from shikiru.domain.recovery import (
    Escalate,
    Failed,
    RecoveryPolicy,
    RequeueForQuota,
    TurnCounters,
    decide,
)
from shikiru.domain.reports import DECISION_CHANGES_REQUESTED
from shikiru.domain.steps import next_step
from shikiru.domain.tasks import Counters, EscalationReason, Mode, Role, Step
from shikiru.errors import ConfigError
from tests.support.config import write_minimal_project
from tests.support.factories import (
    make_settings,
    make_task,
    make_triage_report,
    make_verdict,
)

if TYPE_CHECKING:
    from pathlib import Path

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_WAIT_LIMIT = _NOW + timedelta(seconds=300)

_LOW_1 = Rung(agent="agent_a", model="m-low-1", effort="low")
_LOW_2 = Rung(agent="agent_b", model="m-low-2", effort="medium")
_NORMAL_1 = Rung(agent="agent_c", model="m-normal-1", effort="high")
_NORMAL_2 = Rung(agent="agent_d", model="m-normal-2", effort="high")
_HIGH_1 = Rung(agent="agent_e", model="m-high-1", effort="high")
_HIGH_2 = Rung(agent="agent_f", model="m-high-2", effort="max")

_LEVELS_PROJECT = """
[project]
name = "demo"

[agents.claude]
[agents.codex]
[agents.muse]

[roles.leader]
ladder = ["claude:opus:high", "codex:gpt-5:high"]

[roles.implementer.levels]
low = ["muse:ember:medium", "codex:luna:high"]
normal = ["claude:haiku:high", "codex:luna:max"]
high = ["codex:terra:high", "claude:sonnet:high"]

[roles.helper]
ladder = ["claude:haiku:low"]
"""


def _levels_settings(
    *,
    low: list[Rung] | None = None,
    normal: list[Rung] | None = None,
    high: list[Rung] | None = None,
    leader: list[Rung] | None = None,
    escalate_after: int = 2,
) -> Settings:
    base = make_settings(
        agents={
            name: AgentConfig()
            for name in (
                "claude",
                "codex",
                "agent_a",
                "agent_b",
                "agent_c",
                "agent_d",
                "agent_e",
                "agent_f",
            )
        },
        leader_ladder=leader,
    )
    implementer = ImplementerConfig(
        levels=ImplementerLevelsConfig(
            low=low or [_LOW_1, _LOW_2],
            normal=normal or [_NORMAL_1, _NORMAL_2],
            high=high or [_HIGH_1, _HIGH_2],
        ),
        escalate_after=escalate_after,
    )
    return Settings.model_validate(
        {
            **dict(base),
            "roles": RolesConfig(
                leader=base.roles.leader,
                implementer=implementer,
                helper=base.roles.helper,
            ),
        }
    )


def _write_project(tmp_path: Path, text: str) -> Path:
    config_path = tmp_path / ".shikiru" / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(text, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(
    "levels_toml",
    [
        pytest.param('low = ["claude:opus"]\nnormal = ["claude:opus"]\n', id="missing-high"),
        pytest.param('low = ["claude:opus"]\nhigh = ["claude:opus"]\n', id="missing-normal"),
        pytest.param('normal = ["claude:opus"]\nhigh = ["claude:opus"]\n', id="missing-low"),
        pytest.param(
            'low = []\nnormal = ["claude:opus"]\nhigh = ["claude:opus"]\n', id="empty-low"
        ),
        pytest.param(
            'low = ["claude:opus"]\nnormal = []\nhigh = ["claude:opus"]\n', id="empty-normal"
        ),
        pytest.param(
            'low = ["claude:opus"]\nnormal = ["claude:opus"]\nhigh = []\n', id="empty-high"
        ),
    ],
)
def test_levels_requires_all_three_non_empty_arrays(tmp_path: Path, levels_toml: str) -> None:
    project = _write_project(
        tmp_path,
        f"""
[project]
name = "demo"

[agents.claude]

[roles.leader]
ladder = ["claude:opus"]

[roles.implementer.levels]
{levels_toml}

[roles.helper]
ladder = ["claude:haiku"]
""",
    )

    with pytest.raises(ConfigError):
        load_settings(project)


def test_levels_ignores_legacy_ladder_and_complexity_in_config_file(tmp_path: Path) -> None:
    project = _write_project(
        tmp_path,
        _LEVELS_PROJECT
        + """
[roles.implementer]
ladder = ["ghost:old-model"]

[roles.implementer.complexity.high]
ladder = ["ghost:old-high"]
""",
    )

    settings = load_settings(project)

    assert settings.roles.implementer.uses_levels
    assert settings.roles.implementer.level_rungs("low") == [
        Rung(agent="muse", model="ember", effort="medium"),
        Rung(agent="codex", model="luna", effort="high"),
    ]
    assert "ghost" not in {rung.agent for rung in settings.ladder_rungs()}


@pytest.mark.parametrize("level", ["low", "normal", "high"])
def test_set_override_updates_implementer_level(tmp_path: Path, level: ComplexityName) -> None:
    project = _write_project(tmp_path, _LEVELS_PROJECT)

    settings = load_settings(
        project, overrides=(f'roles.implementer.levels.{level}=["claude:opus:max"]',)
    )

    assert settings.roles.implementer.level_rungs(level) == [
        Rung(agent="claude", model="opus", effort="max")
    ]


@pytest.mark.parametrize(
    "override",
    [
        'roles.implementer.ladder=["claude:opus"]',
        'roles.implementer.complexity.high.ladder=["claude:opus"]',
    ],
)
def test_set_override_rejects_legacy_ladder_or_complexity_when_levels_is_configured(
    tmp_path: Path, override: str
) -> None:
    project = _write_project(tmp_path, _LEVELS_PROJECT)

    with pytest.raises(ConfigError):
        load_settings(project, overrides=(override,))


def test_legacy_config_without_levels_continues_to_work(tmp_path: Path) -> None:
    project = write_minimal_project(tmp_path)

    settings = load_settings(project)

    assert not settings.roles.implementer.uses_levels
    assert settings.roles.implementer.ladder_for("normal")


def test_select_candidate_picks_first_free_in_level_then_higher_never_lower() -> None:
    settings = _levels_settings()
    task = make_task(complexity="normal", implementer_level="normal")
    blocked = {
        _NORMAL_1.agent: _NOW + timedelta(hours=1),
        _NORMAL_2.agent: _NOW + timedelta(hours=1),
    }

    selection = select_candidate(task, Role.IMPLEMENTER, settings, blocked, _WAIT_LIMIT)

    assert selection.index == 2
    assert settings.roles.implementer.candidate_rungs("normal")[selection.index] == _HIGH_1
    assert task.implementer_level == "normal"


def test_select_candidate_treats_reset_within_max_quota_wait_as_free() -> None:
    settings = _levels_settings()
    task = make_task(complexity="low", implementer_level="low")
    blocked = {
        _LOW_1.agent: _NOW + timedelta(hours=1),
        _LOW_2.agent: _WAIT_LIMIT,
    }

    selection = select_candidate(task, Role.IMPLEMENTER, settings, blocked, _WAIT_LIMIT)

    assert selection.index == 1
    assert settings.roles.implementer.candidate_rungs("low")[selection.index] == _LOW_2


def test_select_candidate_applies_first_free_selection_to_leader_ladder() -> None:
    settings = _levels_settings(leader=[_LOW_1, _LOW_2])
    task = make_task(rung_index={Role.LEADER: 1})
    blocked = {_LOW_1.agent: _WAIT_LIMIT}

    selection = select_candidate(task, Role.LEADER, settings, blocked, _WAIT_LIMIT)

    assert selection.index == 0


def test_select_candidate_respects_manual_rung_pin_when_blocked() -> None:
    settings = _levels_settings()
    task = make_task(
        complexity="low",
        implementer_level="low",
        overrides={Role.IMPLEMENTER: _LOW_1},
    )
    until = _NOW + timedelta(hours=1)
    blocked = {_LOW_1.agent: until}

    selection = select_candidate(
        task, Role.IMPLEMENTER, settings, blocked, _WAIT_LIMIT, respect_override=True
    )

    assert selection.index is None
    assert selection.earliest_quota_scope == _LOW_1.agent
    assert selection.earliest_quota_until == until


def test_select_candidate_distinguishes_quota_mixed_from_auth_outage_only() -> None:
    settings = _levels_settings(low=[_LOW_1], normal=[_NORMAL_1], high=[_HIGH_1])
    task = make_task(complexity="low", implementer_level="low")
    later = _NOW + timedelta(hours=2)
    sooner = _NOW + timedelta(minutes=30)

    mixed = select_candidate(
        task,
        Role.IMPLEMENTER,
        settings,
        {_LOW_1.agent: later, _HIGH_1.agent: sooner},
        _WAIT_LIMIT,
        excluded_agents=frozenset({_NORMAL_1.agent}),
    )
    assert mixed.index is None
    assert mixed.earliest_quota_scope == _HIGH_1.agent
    assert mixed.earliest_quota_until == sooner

    auth_and_outage = select_candidate(
        task,
        Role.IMPLEMENTER,
        settings,
        {},
        _WAIT_LIMIT,
        excluded_agents=frozenset({_LOW_1.agent, _NORMAL_1.agent}),
        excluded_rungs=frozenset({_HIGH_1}),
    )
    assert auth_and_outage.index is None
    assert auth_and_outage.earliest_quota_until is None


@pytest.mark.parametrize(
    ("kind", "quota_wait_until", "expected"),
    [
        (
            FailureKind.AUTH,
            _NOW + timedelta(minutes=30),
            RequeueForQuota(_NOW + timedelta(minutes=30)),
        ),
        (
            FailureKind.UNAVAILABLE,
            _NOW + timedelta(minutes=30),
            RequeueForQuota(_NOW + timedelta(minutes=30)),
        ),
        (FailureKind.AUTH, None, Escalate(EscalationReason.AGENT_AUTH)),
        (FailureKind.UNAVAILABLE, None, Escalate(EscalationReason.LADDER_EXHAUSTED)),
    ],
    ids=["auth-mixed-with-quota", "outage-mixed-with-quota", "auth-only", "outage-only"],
)
def test_decide_waits_when_quota_mixed_with_auth_or_outage_and_escalates_otherwise(
    kind: FailureKind, quota_wait_until: datetime | None, expected: object
) -> None:
    policy = RecoveryPolicy(
        now=_NOW,
        max_quota_wait=timedelta(seconds=300),
        has_next_rung=False,
        has_next_rung_different_agent=False,
        unavailable_initial_seconds=30,
        unavailable_multiplier=4,
        unavailable_max_seconds=300,
        unavailable_max_retries=0,
        quota_wait_until=quota_wait_until,
    )

    assert decide(Failed(kind, None, "failed"), TurnCounters(), policy) == expected


def test_promote_implementer_advances_level_skipping_current_rung_and_advances_within_high() -> (
    None
):
    settings = _levels_settings(
        low=[_LOW_1],
        normal=[_LOW_1, _NORMAL_2],
        high=[_HIGH_1, _HIGH_2],
    )
    low_task = make_task(
        complexity="low",
        implementer_level="low",
        rung_index={Role.IMPLEMENTER: 0},
        counters=Counters(rejections_on_rung=2),
    )

    promoted = promote_implementer(low_task, settings)

    assert promoted is not None
    assert promoted.implementer_level == "normal"
    assert promoted.rung_index[Role.IMPLEMENTER] == 1
    assert settings.roles.implementer.candidate_rungs("normal")[1] == _NORMAL_2
    assert promoted.counters.rejections_on_rung == 0

    high_task = make_task(
        complexity="high",
        implementer_level="high",
        rung_index={Role.IMPLEMENTER: 0},
        counters=Counters(rejections_on_rung=2),
    )
    promoted_high = promote_implementer(high_task, settings)
    assert promoted_high is not None
    assert promoted_high.implementer_level == "high"
    assert promoted_high.rung_index[Role.IMPLEMENTER] == 1

    exhausted_high = make_task(
        complexity="high",
        implementer_level="high",
        rung_index={Role.IMPLEMENTER: 1},
    )
    assert promote_implementer(exhausted_high, settings) is None


def test_triage_initializes_implementer_level_and_changes_requested_promotes_it() -> None:
    settings = _levels_settings(
        low=[_LOW_1],
        normal=[_LOW_1, _NORMAL_2],
        high=[_HIGH_1],
        escalate_after=2,
    )
    triaging = make_task(step=Step.TRIAGE, complexity=None, implementer_level=None)
    triaged = next_step(
        triaging,
        make_triage_report(mode=Mode.IMPLEMENT, complexity="low"),
        settings,
    )

    assert triaged.complexity == "low"
    assert triaged.implementer_level == "low"

    verifying = make_task(
        step=Step.VERIFY,
        iteration=2,
        complexity="low",
        implementer_level="low",
        counters=Counters(rejections_on_rung=1),
    )
    rework = next_step(
        verifying,
        make_verdict(decision=DECISION_CHANGES_REQUESTED),
        settings,
    )

    assert rework.implementer_level == "normal"
    assert rework.rung_index[Role.IMPLEMENTER] == 1
    assert rework.implementer_excluded_rungs == [_LOW_1]
    assert rework.counters.rejections_on_rung == 0


def test_effective_level_falls_back_to_complexity_when_implementer_level_is_unset() -> None:
    legacy_running = make_task(complexity="high", implementer_level=None)

    assert effective_level(legacy_running) == "high"
    assert pick_rung(legacy_running, Role.IMPLEMENTER, _levels_settings()) == _HIGH_1


def test_persisted_exclusions_replace_on_level_up_append_within_high_and_filter_selection() -> None:
    settings = _levels_settings(
        low=[_LOW_1],
        normal=[_LOW_1, _NORMAL_2],
        high=[_NORMAL_2, _HIGH_1, _HIGH_2],
    )
    normal_task = make_task(
        complexity="low",
        implementer_level="normal",
        implementer_excluded_rungs=[_LOW_1],
        rung_index={Role.IMPLEMENTER: 1},
    )
    assert select_candidate(normal_task, Role.IMPLEMENTER, settings, {}, _WAIT_LIMIT).index == 1

    promoted_to_high = promote_implementer(normal_task, settings)
    assert promoted_to_high is not None
    assert promoted_to_high.implementer_level == "high"
    assert promoted_to_high.implementer_excluded_rungs == [_NORMAL_2]
    assert promoted_to_high.rung_index[Role.IMPLEMENTER] == 1

    high_task = make_task(
        complexity="low",
        implementer_level="high",
        implementer_excluded_rungs=[_NORMAL_2],
        rung_index={Role.IMPLEMENTER: 1},
    )
    promoted_within_high = promote_implementer(high_task, settings)
    assert promoted_within_high is not None
    assert promoted_within_high.implementer_level == "high"
    assert promoted_within_high.implementer_excluded_rungs == [_NORMAL_2, _HIGH_1]
    assert promoted_within_high.rung_index[Role.IMPLEMENTER] == 2

    final_high = make_task(
        complexity="low",
        implementer_level="high",
        implementer_excluded_rungs=[_NORMAL_2, _HIGH_1],
        rung_index={Role.IMPLEMENTER: 2},
    )
    assert select_candidate(final_high, Role.IMPLEMENTER, settings, {}, _WAIT_LIMIT).index == 2
    assert promote_implementer(final_high, settings) is None
