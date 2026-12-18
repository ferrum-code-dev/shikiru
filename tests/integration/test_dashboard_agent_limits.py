"""Project usage Limits combines Muse readings and saved Codex quota windows."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import QuotaWindow
from shikiru.plugins.widgets.usage import UsagePanel
from shikiru.store.quotas import QuotaStore
from tests.integration.fake_muse import install_fake_muse
from tests.support.cells import rendered_lines
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import dashboard_app, open_usage_details
from tests.support.waiting import wait_until

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from textual.pilot import Pilot

    from shikiru.dashboard.app import DashboardApp
    from shikiru.store.reader import StateReader
    from tests.support.store import Connection

_START = datetime(2026, 12, 12, tzinfo=UTC)
_WIDE = (100, 40)
_WAIT_SECONDS = 5
_MILLISECONDS_PER_SECOND = 1000
_MUSE_PROJECT = "\n[agents.muse]\n"


def _usage_json(
    observed_at: datetime,
    five_hour: tuple[int, datetime] | None,
    weekly: tuple[int, datetime] | None,
) -> str:
    def window(value: tuple[int, datetime] | None) -> dict[str, int] | None:
        if value is None:
            return None
        percent, reset = value
        return {
            "usedPercent": percent,
            "resetsAtMs": int(reset.timestamp() * _MILLISECONDS_PER_SECOND),
        }

    return json.dumps(
        {
            "allowance": {
                "window": window(five_hour),
                "weekly": window(weekly),
                "asOfMs": int(observed_at.timestamp() * _MILLISECONDS_PER_SECOND),
            }
        }
    )


def _overflowing_usage_json() -> str:
    usage = _usage_json(_START, (50, _START + timedelta(hours=5)), None)
    return usage.replace('"usedPercent": 50', f'"usedPercent": {"9" * 400}')


def _usage_app(reader: StateReader, tmp_path: Path, project_extra: str = "") -> DashboardApp:
    project = write_minimal_project(tmp_path, project_extra)
    return dashboard_app(reader, project, FakeClock(_START), widget_names=["usage"])


def _limits(panel: UsagePanel) -> list[str]:
    rows = ["".join(char for char, _ in cells).rstrip() for cells in rendered_lines(panel)]
    return [" ".join(row.split()) for row in rows[rows.index("Limits") + 1 :]]


def _has(rows: list[str], *parts: str) -> bool:
    return any(all(part in row for part in parts) for row in rows)


async def _visible_limits(
    pilot: Pilot[None], app: DashboardApp, expected: Callable[[list[str]], bool]
) -> list[str]:
    await open_usage_details(pilot)
    await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
    panel = app.screen.query_one(UsagePanel)
    await wait_until(lambda: expected(_limits(panel)), timeout=_WAIT_SECONDS)
    return _limits(panel)


async def test_popup_shows_saved_codex_limits_without_recorded_runs(
    connection: Connection, reader: StateReader, tmp_path: Path
) -> None:
    quotas = QuotaStore(connection)
    quotas.record("codex", QuotaWindow("5h", 64.0, _START + timedelta(hours=5), _START))
    quotas.record("codex", QuotaWindow("7d", 31.0, _START + timedelta(days=7), _START))
    connection.commit()
    app = _usage_app(reader, tmp_path)

    async with app.run_test(size=_WIDE) as pilot:
        rows = await _visible_limits(pilot, app, lambda lines: _has(lines, "codex", "64%"))
        assert _has(rows, "codex", "5h", "64%")
        assert _has(rows, "7d", "31%")
        assert not _has(rows, "codex usage unavailable")


@pytest.mark.usefixtures("connection")
async def test_popup_shows_codex_unavailable_without_saved_windows(
    reader: StateReader, tmp_path: Path
) -> None:
    app = _usage_app(reader, tmp_path)

    async with app.run_test(size=_WIDE) as pilot:
        rows = await _visible_limits(
            pilot, app, lambda lines: _has(lines, "codex usage unavailable")
        )
        assert _has(rows, "codex usage unavailable")


@pytest.mark.usefixtures("connection")
@pytest.mark.parametrize(
    ("usage_stdout", "expected_rows"),
    [
        pytest.param(
            _usage_json(
                _START,
                (50, _START + timedelta(hours=5)),
                (25, _START + timedelta(days=7)),
            ),
            (("muse", "5h", "50%"), ("7d", "25%")),
            id="live",
        ),
        pytest.param('{"allowance": null}', (("muse usage unavailable",),), id="unavailable"),
        pytest.param(_overflowing_usage_json(), (("muse usage unavailable",),), id="overflow"),
    ],
)
async def test_popup_shows_muse_limits_without_saved_windows(
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    usage_stdout: str,
    expected_rows: tuple[tuple[str, ...], ...],
) -> None:
    install_fake_muse(tmp_path, monkeypatch, usage_stdout=usage_stdout)
    app = _usage_app(reader, tmp_path, _MUSE_PROJECT)

    async with app.run_test(size=_WIDE) as pilot:
        rows = await _visible_limits(pilot, app, lambda lines: _has(lines, *expected_rows[0]))
        assert all(_has(rows, *parts) for parts in expected_rows)
    assert reader.list_quota_agents() == []


async def test_popup_keeps_newer_saved_muse_windows_when_live_read_is_stale_and_partial(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    quotas = QuotaStore(connection)
    quotas.record("muse", QuotaWindow("5h", 82.0, _START + timedelta(hours=8), _START))
    quotas.record("muse", QuotaWindow("12h", 73.0, _START + timedelta(days=9), _START))
    connection.commit()
    install_fake_muse(
        tmp_path,
        monkeypatch,
        usage_stdout=_usage_json(
            _START - timedelta(minutes=5),
            (50, _START + timedelta(hours=5)),
            (41, _START + timedelta(days=6)),
        ),
    )
    app = _usage_app(reader, tmp_path, _MUSE_PROJECT)

    async with app.run_test(size=_WIDE) as pilot:
        rows = await _visible_limits(pilot, app, lambda lines: _has(lines, "7d", "41%"))
        assert _has(rows, "5h", "82%", "8h 0m")
        assert _has(rows, "12h", "73%", "9d 0h 0m")
        assert not _has(rows, "50%")
        assert _has(rows, "7d", "41%", "6d 0h 0m")
