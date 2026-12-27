"""Muse and Antigravity CLI setup during `init`: offered agent, config, wizard and doctor."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

import pytest
from fake_agent.agent import create as create_fake_agent
from textual.widgets import Static

import shikiru.agents.registry as registry_module
from shikiru.agents.contracts import RUNTIME_DEFAULT_MODEL, Rung
from shikiru.agents.registry import AgentRegistry
from shikiru.config.loader import load_settings
from shikiru.operator.detectors import ProjectDetectors
from shikiru.operator.doctor import Doctor
from shikiru.operator.plugin_checks import PluginChecks
from shikiru.operator.probe import AgentProbe
from shikiru.plugins.agents.agy.agent import create as create_agy
from shikiru.plugins.agents.muse.agent import create as create_muse
from shikiru.plugins.agents.muse.options import API_KEY_ENV_VAR
from shikiru.process import SubprocessRunner
from shikiru.workspace.caches import CacheCloner
from shikiru.workspace.git import Git
from tests.integration.dashboard_wizard_support import (
    LADDER_SCOPES,
    WIZARD_SIZE,
    advance_orchestration_to_finish,
    app_with_agents,
    click_button,
    click_next,
    doctor_text,
    git_project,
    no_entry_points,
    private_doctor_runtime,
    set_scope_text,
    wait_for_finish_then_exit,
)
from tests.integration.fake_agy import install_fake_agy, remove_agy_from_path
from tests.integration.fake_muse import install_fake_muse, remove_muse_from_path
from tests.support.clock import LONG_AGO, FakeClock
from tests.support.git_repo import CACHE_COPY_TIMEOUT, GIT_COMMAND_TIMEOUT
from tests.support.waiting import LONG_WAIT_SECONDS, UI_WAIT_SECONDS, wait_until

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from _pytest.monkeypatch import MonkeyPatch

    from shikiru.agents.contracts import AgentFactory
    from shikiru.operator.detectors import InitWizardResult

pytestmark = pytest.mark.asyncio

_FAKE = "fake"
_CONFIG_DIRECTORY = ".shikiru"
_CONFIG_FILENAME = "config.toml"
_SYNTHETIC_API_KEY = "synthetic-test-key"
_AGY_LEGACY_RUNG = "agy:gemini-4-hydrogen-low"
_AGY_LEGACY_REPLACEMENT = "agy:gemini-4-hydrogen:low"


@pytest.fixture(autouse=True)
def _only_registered_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry_module, "entry_points", no_entry_points)


def _registry(agents: Mapping[str, AgentFactory]) -> AgentRegistry:
    registry = AgentRegistry()
    for name, factory in agents.items():
        registry.register(name, factory)
    return registry


def _detectors(root: Path, agents: Mapping[str, AgentFactory]) -> ProjectDetectors:
    runner = SubprocessRunner()
    clock = FakeClock(LONG_AGO)
    return ProjectDetectors(
        root,
        git=Git(runner, command_timeout=GIT_COMMAND_TIMEOUT),
        plugin_checks=PluginChecks(_registry(agents), runner, clock),
        cache_cloner=CacheCloner(runner, cow_args=None, copy_timeout=CACHE_COPY_TIMEOUT),
    )


def _doctor(root: Path, agents: Mapping[str, AgentFactory]) -> Doctor:
    runner = SubprocessRunner()
    clock = FakeClock(LONG_AGO)
    registry = _registry(agents)
    return Doctor(
        root,
        cache_cloner=CacheCloner(runner, cow_args=None, copy_timeout=CACHE_COPY_TIMEOUT),
        git=Git(runner, command_timeout=GIT_COMMAND_TIMEOUT),
        runner=runner,
        clock=clock,
        plugin_checks=PluginChecks(registry, runner, clock),
        probe=AgentProbe(registry, runner, clock),
    )


@dataclass(frozen=True)
class _AgentSetup:
    name: str
    factory: AgentFactory
    install: Callable[..., None]
    remove: Callable[[MonkeyPatch], None]


AGENT_SETUPS = [
    pytest.param(
        _AgentSetup("muse", create_muse, install_fake_muse, remove_muse_from_path), id="muse"
    ),
    pytest.param(_AgentSetup("agy", create_agy, install_fake_agy, remove_agy_from_path), id="agy"),
]


@pytest.mark.parametrize("setup", AGENT_SETUPS)
async def test_the_agent_is_offered_when_installed_and_logged_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: _AgentSetup
) -> None:
    await git_project(tmp_path)
    setup.install(tmp_path, monkeypatch)

    project = await _detectors(tmp_path, {setup.name: setup.factory}).detect()

    assert project.agents == (setup.name,)


@pytest.mark.parametrize("setup", AGENT_SETUPS)
@pytest.mark.parametrize("scenario", ["missing", "logged_out"])
async def test_the_agent_is_absent_when_missing_or_logged_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: _AgentSetup, scenario: str
) -> None:
    await git_project(tmp_path)
    if scenario == "missing":
        setup.remove(monkeypatch)
    else:
        setup.install(tmp_path, monkeypatch, logged_in=False)

    project = await _detectors(
        tmp_path, {setup.name: setup.factory, _FAKE: create_fake_agent}
    ).detect()

    assert project.agents == (_FAKE,)


@pytest.mark.parametrize("setup", AGENT_SETUPS)
async def test_initialized_config_declares_the_agent_on_the_runtime_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: _AgentSetup
) -> None:
    await git_project(tmp_path)
    setup.install(tmp_path, monkeypatch)

    config_path = await _detectors(tmp_path, {setup.name: setup.factory}).initialize()

    assert f"[agents.{setup.name}]" in config_path.read_text(encoding="utf-8")
    assert config_path == tmp_path / _CONFIG_DIRECTORY / _CONFIG_FILENAME
    settings = load_settings(tmp_path)
    assert Rung(agent=setup.name, model=RUNTIME_DEFAULT_MODEL) in settings.ladder_rungs()


@pytest.mark.parametrize("setup", AGENT_SETUPS)
async def test_doctor_accepts_the_runtime_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: _AgentSetup
) -> None:
    await git_project(tmp_path)
    setup.install(tmp_path, monkeypatch)
    await _detectors(tmp_path, {setup.name: setup.factory}).initialize()
    private_doctor_runtime(monkeypatch, tmp_path)

    report = await _doctor(tmp_path, {setup.name: setup.factory}).run()

    agent_checks = [check for check in report.checks if setup.name in check.name]
    assert agent_checks
    assert all(check.ok for check in agent_checks), [
        (check.name, check.detail) for check in agent_checks if not check.ok
    ]


@pytest.mark.parametrize("setup", AGENT_SETUPS)
async def test_the_agent_is_selectable_for_every_ladder_and_the_written_config_uses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: _AgentSetup
) -> None:
    await git_project(tmp_path)
    private_doctor_runtime(monkeypatch, tmp_path)
    setup.install(tmp_path, monkeypatch)
    app = await app_with_agents(tmp_path, {setup.name: setup.factory})
    default_text = f"{setup.name}:{RUNTIME_DEFAULT_MODEL}"

    async with app.run_test(size=WIZARD_SIZE) as pilot:
        await click_next(pilot, "#wizard-page-1")
        for scope in LADDER_SCOPES:
            await set_scope_text(pilot, scope, default_text)
        await click_next(pilot, "#wizard-page-2")
        await click_next(pilot, "#wizard-page-3")
        await click_next(pilot, "#wizard-page-4")
        await advance_orchestration_to_finish(pilot)
        await click_button(pilot, "#wizard-finish")
        config_path = tmp_path / _CONFIG_DIRECTORY / _CONFIG_FILENAME
        await wait_until(config_path.is_file, timeout=UI_WAIT_SECONDS)
        await wait_until(
            lambda: bool(doctor_text(app.query_one("#doctor-report", Static)).strip()),
            timeout=LONG_WAIT_SECONDS,
        )
        await wait_for_finish_then_exit(pilot)

    result = cast("InitWizardResult", app.return_value)
    settings = load_settings(tmp_path)
    rung = Rung(agent=setup.name, model=RUNTIME_DEFAULT_MODEL)
    assert settings.roles.leader.ladder == [rung]
    assert settings.roles.helper.ladder == [rung]
    assert settings.roles.implementer.levels is not None
    assert settings.roles.implementer.levels.low == [rung]
    assert settings.roles.implementer.levels.normal == [rung]
    assert settings.roles.implementer.levels.high == [rung]
    assert result.doctor_report is not None
    agent_checks = [check for check in result.doctor_report.checks if setup.name in check.name]
    assert agent_checks
    assert all(check.ok for check in agent_checks)


async def test_muse_is_offered_when_only_the_api_key_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await git_project(tmp_path)
    install_fake_muse(tmp_path, monkeypatch, logged_in=False)
    monkeypatch.setenv(API_KEY_ENV_VAR, _SYNTHETIC_API_KEY)

    project = await _detectors(tmp_path, {"muse": create_muse}).detect()

    assert project.agents == ("muse",)


async def test_normal_doctor_names_the_unified_rung_for_a_legacy_agy_rung(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await git_project(tmp_path)
    install_fake_agy(tmp_path, monkeypatch)
    config_path = await _detectors(tmp_path, {"agy": create_agy}).initialize()
    config_path.write_text(
        config_path.read_text(encoding="utf-8").replace('"agy:default"', f'"{_AGY_LEGACY_RUNG}"'),
        encoding="utf-8",
    )
    private_doctor_runtime(monkeypatch, tmp_path)

    report = await _doctor(tmp_path, {"agy": create_agy}).run()

    choice_checks = [check for check in report.checks if _AGY_LEGACY_REPLACEMENT in check.detail]
    assert choice_checks
    assert all(not check.ok for check in choice_checks)
