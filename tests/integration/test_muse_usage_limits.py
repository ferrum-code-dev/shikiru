"""Muse allowance readings reach the Project usage Limits rows without stored quota windows."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import QuotaWindow
from shikiru.plugins.agents.codex.options import CODEX_HOME_ENV_VAR
from shikiru.plugins.widgets.usage import UsagePanel
from shikiru.store.quotas import QuotaStore
from tests.integration.fake_muse import install_fake_muse
from tests.support.cells import rendered_lines
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import dashboard_app, open_usage_details
from tests.support.waiting import wait_until

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.store.reader import StateReader
    from tests.support.store import Connection

_START = datetime(2026, 12, 12, tzinfo=UTC)
_WIDE = (100, 40)
_WAIT_SECONDS = 5
_MUSE_PROJECT = "\n[agents.muse]\n"
_MILLISECONDS_PER_SECOND = 1000
_OVERFLOWING_INTEGER_DIGITS = 400
_JSON_INTEGER_DIGITS = 5000
_DEFAULT_FIVE_HOUR = (50, _START + timedelta(hours=5))
_DEFAULT_WEEKLY = (25, _START + timedelta(days=7))


def _usage_json(
    *,
    observed_at: datetime = _START,
    five_hour: tuple[int, datetime] | None = _DEFAULT_FIVE_HOUR,
    weekly: tuple[int, datetime] | None = _DEFAULT_WEEKLY,
) -> str:
    observed_at_ms = int(observed_at.timestamp() * _MILLISECONDS_PER_SECOND)
    return json.dumps(
        {
            "schemaVersion": 1,
            "allowance": {
                "tier": "Muse Code Everyday Usage",
                "window": _usage_window(five_hour),
                "weekly": _usage_window(weekly),
                "asOfMs": observed_at_ms,
                "source": "mint",
            },
            "reason": None,
            "hint": None,
        }
    )


def _usage_window(window: tuple[int, datetime] | None) -> dict[str, int] | None:
    if window is None:
        return None
    used_percent, resets_at = window
    return {
        "usedPercent": used_percent,
        "resetsAtMs": int(resets_at.timestamp() * _MILLISECONDS_PER_SECOND),
    }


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


@pytest.mark.parametrize(
    "digit_count",
    [
        pytest.param(_OVERFLOWING_INTEGER_DIGITS, id="float-overflow"),
        pytest.param(_JSON_INTEGER_DIGITS, id="json-digit-limit"),
    ],
)
@pytest.mark.usefixtures("connection")
async def test_popup_shows_muse_unavailable_for_unusable_numeric_allowances(
    digit_count: int,
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    usage = _usage_json().replace(
        '"usedPercent": 50',
        f'"usedPercent": {"9" * digit_count}',
        1,
    )
    install_fake_muse(tmp_path, monkeypatch, usage_stdout=usage)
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


@pytest.mark.usefixtures("connection")
async def test_popup_keeps_newer_stored_windows_when_muse_read_is_stale_and_partial(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_at = _START - timedelta(minutes=1)
    quotas = QuotaStore(connection)
    quotas.record("muse", QuotaWindow("5h", 82.0, _START + timedelta(hours=8), observed_at))
    quotas.record("muse", QuotaWindow("12h", 73.0, _START + timedelta(days=9), observed_at))
    connection.commit()
    install_fake_muse(
        tmp_path,
        monkeypatch,
        usage_stdout=_usage_json(
            observed_at=_START - timedelta(minutes=5),
            five_hour=(50, _START + timedelta(hours=5)),
            weekly=(41, _START + timedelta(days=6)),
        ),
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
            lambda: any("7d" in line and "41%" in line for line in _limits(panel)),
            timeout=_WAIT_SECONDS,
        )

        lines = _limits(panel)
        assert any("5h" in line and "82%" in line for line in lines)
        assert any("12h" in line and "73%" in line for line in lines)
        assert any("7d" in line and "41%" in line for line in lines)
        assert any("82%" in line and "8h 0m" in line for line in lines)
        assert any("73%" in line and "9d 0h 0m" in line for line in lines)
        assert any("41%" in line and "6d 0h 0m" in line for line in lines)
        assert not any("50%" in line or "muse usage unavailable" in line for line in lines)
