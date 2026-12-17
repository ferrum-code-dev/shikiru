"""Muse allowance readings reach the Project usage Limits rows without stored quota windows."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from shikiru.plugins.agents.codex.options import CODEX_HOME_ENV_VAR
from shikiru.plugins.widgets.usage import UsagePanel
from tests.integration.fake_muse import install_fake_muse
from tests.support.cells import rendered_lines
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import dashboard_app, open_usage_details
from tests.support.waiting import wait_until

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.store.reader import StateReader

_START = datetime(2026, 12, 12, tzinfo=UTC)
_WIDE = (100, 40)
_WAIT_SECONDS = 5
_MUSE_PROJECT = "\n[agents.muse]\n"
_MILLISECONDS_PER_SECOND = 1000
_SECONDS_PER_HOUR = 60 * 60
_SECONDS_PER_DAY = 24 * _SECONDS_PER_HOUR


def _usage_json() -> str:
    observed_at = int(_START.timestamp() * _MILLISECONDS_PER_SECOND)
    return json.dumps(
        {
            "schemaVersion": 1,
            "allowance": {
                "tier": "Muse Code Everyday Usage",
                "window": {
                    "usedPercent": 50,
                    "resetsAtMs": observed_at + 5 * _SECONDS_PER_HOUR * _MILLISECONDS_PER_SECOND,
                },
                "weekly": {
                    "usedPercent": 25,
                    "resetsAtMs": observed_at + 7 * _SECONDS_PER_DAY * _MILLISECONDS_PER_SECOND,
                },
                "asOfMs": observed_at,
                "source": "mint",
            },
            "reason": None,
            "hint": None,
        }
    )


def _limits(panel: UsagePanel) -> list[str]:
    lines = ["".join(char for char, _ in cells).rstrip() for cells in rendered_lines(panel)]
    return (
        [" ".join(line.split()) for line in lines[lines.index("Limits") + 1 :]]
        if "Limits" in lines
        else []
    )


@pytest.mark.usefixtures("connection")
async def test_popup_shows_muse_allowance_without_stored_quota_windows(
    reader: StateReader, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_muse(tmp_path, monkeypatch, usage_stdout=_usage_json())
    monkeypatch.setenv(CODEX_HOME_ENV_VAR, str(tmp_path / "codex-home"))
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path, _MUSE_PROJECT),
        FakeClock(_START),
        widget_names=["usage"],
    )

    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(
            lambda: (
                any("50%" in line for line in _limits(panel))
                and any("25%" in line for line in _limits(panel))
            ),
            timeout=_WAIT_SECONDS,
        )

        lines = _limits(panel)
        assert any("muse" in line and "5h" in line and "50%" in line for line in lines)
        assert any("7d" in line and "25%" in line for line in lines)
        assert not any("muse usage unavailable" in line for line in lines)

    assert reader.list_quota_agents() == []


@pytest.mark.usefixtures("connection")
async def test_popup_shows_muse_unavailable_when_allowance_is_missing(
    reader: StateReader, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_muse(
        tmp_path,
        monkeypatch,
        usage_stdout=json.dumps({"schemaVersion": 1, "allowance": None, "reason": None}),
    )
    monkeypatch.setenv(CODEX_HOME_ENV_VAR, str(tmp_path / "codex-home"))
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path, _MUSE_PROJECT),
        FakeClock(_START),
        widget_names=["usage"],
    )

    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(
            lambda: any("muse usage unavailable" in line for line in _limits(panel)),
            timeout=_WAIT_SECONDS,
        )
        assert any("muse usage unavailable" in line for line in _limits(panel))

    assert reader.list_quota_agents() == []
