"""Muse in the init wizard: selectable ladders, the runtime default and the slow catalog error."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from textual.widgets import Static

import shikiru.agents.registry as registry_module
from shikiru.agents.contracts import RUNTIME_DEFAULT_MODEL
from shikiru.plugins.agents.muse.agent import create as create_muse
from tests.integration.dashboard_wizard_support import (
    LADDER_SCOPES,
    WIZARD_SIZE,
    app_with_agents,
    click_button,
    click_next,
    create_catalog_without_headless_agent,
    git_project,
    no_entry_points,
    private_doctor_runtime,
    set_scope_text,
)
from tests.integration.fake_muse import install_fake_muse
from tests.support.waiting import LONG_WAIT_SECONDS, UI_WAIT_SECONDS, wait_until

if TYPE_CHECKING:
    from pathlib import Path

    from _pytest.monkeypatch import MonkeyPatch


pytestmark = pytest.mark.asyncio

_MUSE = "muse"
_LEGACY = "legacy"
_LEGACY_DEFAULT_TEXT = f"{_LEGACY}:{RUNTIME_DEFAULT_MODEL}"
_CATALOG_ERROR_PREFIX = "Model discovery unavailable for muse"


@pytest.fixture(autouse=True)
def _only_registered_agents(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(registry_module, "entry_points", no_entry_points)


async def test_the_runtime_default_is_rejected_for_a_catalog_that_does_not_declare_it(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    await git_project(tmp_path)
    private_doctor_runtime(monkeypatch, tmp_path)
    app = await app_with_agents(tmp_path, {_LEGACY: create_catalog_without_headless_agent})

    async with app.run_test(size=WIZARD_SIZE) as pilot:
        await click_next(pilot, "#wizard-page-1")
        await set_scope_text(pilot, LADDER_SCOPES[0], _LEGACY_DEFAULT_TEXT)
        await click_next(pilot)
        problem = pilot.app.query_one("#ladder-problem", Static)
        await wait_until(lambda: bool(str(problem.render()).strip()), timeout=UI_WAIT_SECONDS)
        assert pilot.app.query_one("#wizard-page-1").display
        await click_button(pilot, "#wizard-cancel")


async def test_a_muse_serve_that_never_answers_shows_the_catalog_error(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    await git_project(tmp_path)
    private_doctor_runtime(monkeypatch, tmp_path)
    install_fake_muse(tmp_path, monkeypatch, serve_answers=False)
    app = await app_with_agents(tmp_path, {_MUSE: create_muse})

    async with app.run_test(size=WIZARD_SIZE) as pilot:
        await click_next(pilot, "#wizard-page-1")
        guidance = pilot.app.query_one("#ladder-guidance", Static)
        await wait_until(
            lambda: _CATALOG_ERROR_PREFIX in str(guidance.render()),
            timeout=LONG_WAIT_SECONDS,
        )
        assert _CATALOG_ERROR_PREFIX in str(guidance.render())
        await click_button(pilot, "#wizard-cancel")
