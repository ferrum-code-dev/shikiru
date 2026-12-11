"""Antigravity CLI in the init wizard: selectable ladders, runtime default, catalog error."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from textual.widgets import Static

import shikiru.agents.registry as registry_module
from shikiru.agents.contracts import RUNTIME_DEFAULT_MODEL, Rung
from shikiru.config.loader import load_settings
from shikiru.plugins.agents.agy.agent import create as create_agy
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
from tests.integration.fake_agy import install_fake_agy
from tests.support.waiting import LONG_WAIT_SECONDS, UI_WAIT_SECONDS, wait_until

if TYPE_CHECKING:
    from pathlib import Path

    from _pytest.monkeypatch import MonkeyPatch

    from shikiru.operator.detectors import InitWizardResult

pytestmark = pytest.mark.asyncio

_AGY = "agy"
_AGY_DEFAULT_TEXT = f"{_AGY}:{RUNTIME_DEFAULT_MODEL}"
_MODEL = "gemini-4-hydrogen"
_EFFORT = "low"
_AGY_LOW_TEXT = f"{_AGY}:{_MODEL}:{_EFFORT}"
_CONFIG_DIRECTORY = ".shikiru"
_CONFIG_FILENAME = "config.toml"
_CATALOG_ERROR_PREFIX = "Model discovery unavailable for agy"


@pytest.fixture(autouse=True)
def _only_registered_agents(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(registry_module, "entry_points", no_entry_points)


async def test_agy_is_selectable_for_every_ladder_and_the_written_config_uses_it(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    await git_project(tmp_path)
    private_doctor_runtime(monkeypatch, tmp_path)
    install_fake_agy(tmp_path, monkeypatch)
    app = await app_with_agents(tmp_path, {_AGY: create_agy})

    async with app.run_test(size=WIZARD_SIZE) as pilot:
        await click_next(pilot, "#wizard-page-1")
        for scope in LADDER_SCOPES:
            await set_scope_text(pilot, scope, _AGY_DEFAULT_TEXT)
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
    agy_rung = Rung(agent=_AGY, model=RUNTIME_DEFAULT_MODEL)
    assert settings.roles.leader.ladder == [agy_rung]
    assert settings.roles.helper.ladder == [agy_rung]
    assert settings.roles.implementer.ladder == [agy_rung]
    assert result.doctor_report is not None
    agy_checks = [check for check in result.doctor_report.checks if _AGY in check.name]
    assert agy_checks
    assert all(check.ok for check in agy_checks)


async def test_a_unified_model_and_effort_rung_is_written_and_reloaded(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    await git_project(tmp_path)
    private_doctor_runtime(monkeypatch, tmp_path)
    install_fake_agy(tmp_path, monkeypatch)
    app = await app_with_agents(tmp_path, {_AGY: create_agy})
    typed = {
        LADDER_SCOPES[0]: _AGY_LOW_TEXT,
        LADDER_SCOPES[1]: _AGY_LOW_TEXT,
        LADDER_SCOPES[-1]: _AGY_LOW_TEXT,
    }

    async with app.run_test(size=WIZARD_SIZE) as pilot:
        await click_next(pilot, "#wizard-page-1")
        for scope in LADDER_SCOPES:
            await set_scope_text(pilot, scope, typed.get(scope, _AGY_DEFAULT_TEXT))
        await click_next(pilot, "#wizard-page-2")
        await click_next(pilot, "#wizard-page-3")
        await click_next(pilot, "#wizard-page-4")
        await advance_orchestration_to_finish(pilot)
        await click_button(pilot, "#wizard-finish")
        config_path = tmp_path / _CONFIG_DIRECTORY / _CONFIG_FILENAME
        await wait_until(config_path.is_file, timeout=UI_WAIT_SECONDS)
        await wait_for_finish_then_exit(pilot)

    config_text = (tmp_path / _CONFIG_DIRECTORY / _CONFIG_FILENAME).read_text(encoding="utf-8")
    assert config_text.count(f'"{_AGY_LOW_TEXT}"') == len(typed)
    settings = load_settings(tmp_path)
    low_rung = Rung(agent=_AGY, model=_MODEL, effort=_EFFORT)
    assert settings.roles.leader.ladder == [low_rung]
    assert settings.roles.helper.ladder == [low_rung]
    assert settings.roles.implementer.ladder == [low_rung]


async def test_a_failing_models_command_shows_the_catalog_error(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    await git_project(tmp_path)
    private_doctor_runtime(monkeypatch, tmp_path)
    install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGY_MODELS_EXIT", "1")
    app = await app_with_agents(tmp_path, {_AGY: create_agy})

    async with app.run_test(size=WIZARD_SIZE) as pilot:
        await click_next(pilot, "#wizard-page-1")
        guidance = pilot.app.query_one("#ladder-guidance", Static)
        await wait_until(
            lambda: _CATALOG_ERROR_PREFIX in str(guidance.render()),
            timeout=LONG_WAIT_SECONDS,
        )
        assert _CATALOG_ERROR_PREFIX in str(guidance.render())
        await click_button(pilot, "#wizard-cancel")
