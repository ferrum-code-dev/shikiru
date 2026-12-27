from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from fake_agent.agent import create as create_fake_agent

from shikiru.agents.contracts import Rung
from shikiru.agents.registry import AgentRegistry
from shikiru.config.settings import (
    AgentConfig,
    ComplexityName,
    ImplementerConfig,
    ImplementerLevelsConfig,
    RolesConfig,
    Settings,
)
from shikiru.domain.events import EventKind
from shikiru.domain.ladder import effective_level, pick_rung
from shikiru.domain.scheduling import WaitReason
from shikiru.domain.steps import Transition
from shikiru.domain.tasks import EscalationReason, Mode, Role, Status, Step
from shikiru.store.escalations import fetch_open_escalations
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore
from tests.support.clock import LONG_AGO, FakeClock
from tests.support.engine import FAKE_AGENT_ALIAS, FAKE_AGENT_NAME, FAKE_RUNG, set_role_script
from tests.support.factories import TASK_CREATED_AT
from tests.support.flow import build_flow, build_flow_task, flow_settings, init_project_repo
from tests.support.waiting import MEDIUM_WAIT_SECONDS, wait_until_advancing

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.support.engine import EngineEnv
    from tests.support.tmux import TmuxServer

_AGENT_THIRD = "fake3"
_LOW_RUNG = FAKE_RUNG
_NORMAL_RUNG = Rung(agent=FAKE_AGENT_ALIAS, model="fake-normal", effort=None)
_HIGH_RUNG = Rung(agent=_AGENT_THIRD, model="fake-high", effort=None)
_TURN_ENDED_KINDS = [EventKind.TURN_COMPLETED, EventKind.TURN_FAILED, EventKind.TURN_STOPPED]


@pytest.fixture
async def engine_env(in_process_undecorated_engine_env: EngineEnv) -> EngineEnv:
    """Skip tmux decoration: these tests assert engine state, not pane titles."""
    return in_process_undecorated_engine_env


def _levels_flow_settings(
    *,
    low: list[Rung] | None = None,
    normal: list[Rung] | None = None,
    high: list[Rung] | None = None,
    escalate_after: int = 1,
    unavailable_max_retries: int = 0,
) -> Settings:
    base = flow_settings()
    retries = base.orchestration.retries.model_copy(
        update={"unavailable_max_retries": unavailable_max_retries}
    )
    orchestration = base.orchestration.model_copy(update={"retries": retries})
    implementer = ImplementerConfig(
        levels=ImplementerLevelsConfig(
            low=low or [_LOW_RUNG],
            normal=normal or [_NORMAL_RUNG],
            high=high or [_HIGH_RUNG],
        ),
        escalate_after=escalate_after,
    )
    return Settings.model_validate(
        {
            **dict(base),
            "agents": {
                **base.agents,
                FAKE_AGENT_ALIAS: AgentConfig(),
                _AGENT_THIRD: AgentConfig(),
            },
            "orchestration": orchestration,
            "roles": RolesConfig(
                leader=base.roles.leader,
                implementer=implementer,
                helper=base.roles.helper,
            ),
        }
    )


def _registry() -> AgentRegistry:
    registry = AgentRegistry()
    for agent in (FAKE_AGENT_NAME, FAKE_AGENT_ALIAS, _AGENT_THIRD):
        registry.register(agent, create_fake_agent)
    return registry


def _idle(engine_env: EngineEnv, clock: FakeClock) -> Callable[[], bool]:
    events = EventLog(engine_env.connection, clock)

    def _check() -> bool:
        started = events.since(0, kinds=[EventKind.TURN_STARTED])
        ended = events.since(0, kinds=_TURN_ENDED_KINDS)
        return len(started) == len(ended)

    return _check


async def _drive(flow_task: asyncio.Task[None], clock: FakeClock, engine_env: EngineEnv) -> None:
    await wait_until_advancing(
        clock,
        flow_task.done,
        MEDIUM_WAIT_SECONDS,
        jump_while=_idle(engine_env, clock),
    )
    await flow_task


async def test_implementer_level_persists_and_legacy_rows_default_to_complexity(
    engine_env: EngineEnv,
) -> None:
    await init_project_repo(engine_env.project_root)
    task = await build_flow_task(
        engine_env,
        title="persisted level",
        mode=Mode.IMPLEMENT,
        complexity="high",
    )

    loaded = engine_env.tasks.require(task.id)
    assert loaded.implementer_level == "high"

    engine_env.connection.execute(
        "UPDATE tasks SET implementer_level = NULL WHERE id = ?", (task.id,)
    )
    legacy = engine_env.tasks.require(task.id)
    assert legacy.implementer_level is None
    assert effective_level(legacy) == "high"
    assert pick_rung(legacy, Role.IMPLEMENTER, _levels_flow_settings()) == _HIGH_RUNG


async def test_borrowing_higher_level_does_not_overwrite_stored_level_and_returns_on_next_step(
    engine_env: EngineEnv, tmux_server: TmuxServer
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = _levels_flow_settings(
        low=[_NORMAL_RUNG],
        normal=[_HIGH_RUNG],
        high=[_HIGH_RUNG],
        escalate_after=2,
    )
    await init_project_repo(engine_env.project_root)
    task = await build_flow_task(
        engine_env,
        title="borrow then return",
        mode=Mode.IMPLEMENT,
        complexity="low",
    )
    QuotaStore(engine_env.connection).block(
        _NORMAL_RUNG.agent, clock.now() + timedelta(hours=2), "quota", LONG_AGO
    )
    await set_role_script(
        tmux_server,
        Role.IMPLEMENTER,
        [{"kind": "accept"}, {"kind": "accept"}],
    )
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [{"kind": "changes_requested"}, {"kind": "accept"}],
    )
    flow = build_flow(engine_env, settings, clock=clock, registry=_registry())

    def _clear_block_after_first_implement() -> bool:
        events = EventLog(engine_env.connection, clock)
        completed = events.since(0, task_id=task.id, kinds=[EventKind.TURN_COMPLETED])
        if any(event.data.get("step") == Step.IMPLEMENT.value for event in completed):
            QuotaStore(engine_env.connection).clear_block(_NORMAL_RUNG.agent)
        return False

    flow_task = asyncio.create_task(flow.flow.run(task.id))
    await wait_until_advancing(
        clock,
        lambda: _clear_block_after_first_implement() or flow_task.done(),
        MEDIUM_WAIT_SECONDS,
        jump_while=_idle(engine_env, clock),
    )
    await flow_task

    final = engine_env.tasks.require(task.id)
    assert final.implementer_level == "low"
    events = EventLog(engine_env.connection, clock)
    impl_turns = [
        event.data["agent"]
        for event in events.since(0, task_id=task.id, kinds=[EventKind.TURN_STARTED])
        if event.data.get("role") == Role.IMPLEMENTER.value
    ]
    assert impl_turns == [_HIGH_RUNG.agent, _NORMAL_RUNG.agent]


async def test_rework_promotion_skips_current_rung_in_promoted_level(
    engine_env: EngineEnv, tmux_server: TmuxServer
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = _levels_flow_settings(
        low=[_LOW_RUNG],
        normal=[_LOW_RUNG, _NORMAL_RUNG],
        high=[_HIGH_RUNG],
        escalate_after=1,
    )
    await init_project_repo(engine_env.project_root)
    task = await build_flow_task(
        engine_env,
        title="promote skipping same rung",
        mode=Mode.IMPLEMENT,
        complexity="low",
    )
    await set_role_script(
        tmux_server,
        Role.IMPLEMENTER,
        [{"kind": "accept"}, {"kind": "accept"}],
    )
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [{"kind": "changes_requested"}, {"kind": "accept"}],
    )
    flow = build_flow(engine_env, settings, clock=clock, registry=_registry())

    flow_task = asyncio.create_task(flow.flow.run(task.id))
    await _drive(flow_task, clock, engine_env)

    final = engine_env.tasks.require(task.id)
    assert final.implementer_level == "normal"
    events = EventLog(engine_env.connection, clock)
    impl_turns = [
        (event.data["agent"], event.data["model"])
        for event in events.since(0, task_id=task.id, kinds=[EventKind.TURN_STARTED])
        if event.data.get("role") == Role.IMPLEMENTER.value
    ]
    assert impl_turns == [
        (_LOW_RUNG.agent, _LOW_RUNG.model),
        (_NORMAL_RUNG.agent, _NORMAL_RUNG.model),
    ]


@pytest.mark.parametrize(
    "with_quota_candidate", [True, False], ids=["mixed-quota-auth", "auth-only"]
)
async def test_exhaustion_waits_on_mixed_quota_and_auth_and_escalates_on_auth_only(
    engine_env: EngineEnv, tmux_server: TmuxServer, *, with_quota_candidate: bool
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = _levels_flow_settings(
        low=[_LOW_RUNG],
        normal=[_NORMAL_RUNG],
        high=[_HIGH_RUNG],
    )
    await init_project_repo(engine_env.project_root)
    task = await build_flow_task(
        engine_env,
        title="exhaustion policy",
        mode=Mode.IMPLEMENT,
        complexity="normal",
    )
    script: list[dict[str, object]]
    if with_quota_candidate:
        QuotaStore(engine_env.connection).block(
            _HIGH_RUNG.agent, clock.now() + timedelta(hours=1), "quota", LONG_AGO
        )
        script = [{"kind": "fail", "failure_kind": "auth"}]
    else:
        script = [
            {"kind": "fail", "failure_kind": "auth"},
            {"kind": "fail", "failure_kind": "auth"},
        ]
    await set_role_script(tmux_server, Role.IMPLEMENTER, script)
    flow = build_flow(engine_env, settings, clock=clock, registry=_registry())

    flow_task = asyncio.create_task(flow.flow.run(task.id))
    await _drive(flow_task, clock, engine_env)

    final = engine_env.tasks.require(task.id)
    if with_quota_candidate:
        assert final.status is Status.QUEUED
        assert final.wait_reason == WaitReason.QUOTA.value
        assert final.slot is None
        assert not fetch_open_escalations(engine_env.connection)
        quota_waits = EventLog(engine_env.connection, clock).since(
            0, task_id=task.id, kinds=[EventKind.QUOTA_WAIT]
        )
        assert len(quota_waits) == 1
        assert quota_waits[0].data["scope"] == _HIGH_RUNG.agent
    else:
        assert final.status is Status.ESCALATED
        [escalation] = fetch_open_escalations(engine_env.connection)
        assert escalation.reason is EscalationReason.AGENT_AUTH


@pytest.mark.parametrize(
    ("complexity", "expected_level"),
    [
        pytest.param("high", "high", id="high-pool"),
        pytest.param("low", "normal", id="low-to-normal"),
    ],
)
async def test_second_rework_after_promotion_keeps_excluded_rung_out_of_selection(
    engine_env: EngineEnv,
    tmux_server: TmuxServer,
    complexity: ComplexityName,
    expected_level: ComplexityName,
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = _levels_flow_settings(
        low=[_NORMAL_RUNG],
        normal=[_NORMAL_RUNG, _HIGH_RUNG],
        high=[_NORMAL_RUNG, _HIGH_RUNG],
        escalate_after=2,
    )
    await init_project_repo(engine_env.project_root)
    task = await build_flow_task(
        engine_env,
        title="sticky promotion",
        mode=Mode.IMPLEMENT,
        complexity=complexity,
    )
    await set_role_script(
        tmux_server,
        Role.IMPLEMENTER,
        [{"kind": "accept"}, {"kind": "accept"}, {"kind": "accept"}, {"kind": "accept"}],
    )
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            {"kind": "changes_requested"},
            {"kind": "changes_requested"},
            {"kind": "changes_requested"},
            {"kind": "accept"},
        ],
    )
    flow = build_flow(engine_env, settings, clock=clock, registry=_registry())

    flow_task = asyncio.create_task(flow.flow.run(task.id))
    await _drive(flow_task, clock, engine_env)

    final = engine_env.tasks.require(task.id)
    assert final.implementer_level == expected_level
    assert final.implementer_excluded_rungs == [_NORMAL_RUNG]
    events = EventLog(engine_env.connection, clock)
    impl_turns = [
        (event.data["agent"], event.data["model"])
        for event in events.since(0, task_id=task.id, kinds=[EventKind.TURN_STARTED])
        if event.data.get("role") == Role.IMPLEMENTER.value
    ]
    assert impl_turns == [
        (_NORMAL_RUNG.agent, _NORMAL_RUNG.model),
        (_NORMAL_RUNG.agent, _NORMAL_RUNG.model),
        (_HIGH_RUNG.agent, _HIGH_RUNG.model),
        (_HIGH_RUNG.agent, _HIGH_RUNG.model),
    ]


async def test_promotion_exclusion_survives_quota_requeue_before_next_step(
    engine_env: EngineEnv, tmux_server: TmuxServer
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    settings = _levels_flow_settings(
        low=[_NORMAL_RUNG],
        normal=[_NORMAL_RUNG, _HIGH_RUNG],
        high=[_HIGH_RUNG],
        escalate_after=1,
    )
    await init_project_repo(engine_env.project_root)
    task = await build_flow_task(
        engine_env,
        title="requeue after promotion",
        mode=Mode.IMPLEMENT,
        complexity="low",
    )
    await set_role_script(
        tmux_server,
        Role.IMPLEMENTER,
        [{"kind": "accept"}, {"kind": "accept"}],
    )
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [{"kind": "changes_requested"}, {"kind": "accept"}],
    )
    QuotaStore(engine_env.connection).block(
        _HIGH_RUNG.agent, clock.now() + timedelta(hours=2), "quota", LONG_AGO
    )
    flow = build_flow(engine_env, settings, clock=clock, registry=_registry())

    first_run = asyncio.create_task(flow.flow.run(task.id))
    await _drive(first_run, clock, engine_env)

    requeued = engine_env.tasks.require(task.id)
    assert requeued.status is Status.QUEUED
    assert requeued.wait_reason == WaitReason.QUOTA.value
    assert requeued.implementer_level == "normal"
    assert requeued.implementer_excluded_rungs == [_NORMAL_RUNG]

    QuotaStore(engine_env.connection).clear_block(_HIGH_RUNG.agent)
    engine_env.tasks.set_wait_reason(task.id, None)
    engine_env.tasks.apply_transition(
        task.id, Transition.stay(requeued, step=requeued.step, status=Status.RUNNING)
    )
    second_run = asyncio.create_task(flow.flow.run(task.id))
    await _drive(second_run, clock, engine_env)

    final = engine_env.tasks.require(task.id)
    assert final.implementer_level == "normal"
    assert final.implementer_excluded_rungs == [_NORMAL_RUNG]
    events = EventLog(engine_env.connection, clock)
    impl_turns = [
        (event.data["agent"], event.data["model"])
        for event in events.since(0, task_id=task.id, kinds=[EventKind.TURN_STARTED])
        if event.data.get("role") == Role.IMPLEMENTER.value
    ]
    assert impl_turns == [
        (_NORMAL_RUNG.agent, _NORMAL_RUNG.model),
        (_HIGH_RUNG.agent, _HIGH_RUNG.model),
    ]
