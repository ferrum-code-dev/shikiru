"""Project usage Limits shows live Muse limits and saved Codex quota windows."""

from __future__ import annotations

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


def _ms(moment: datetime) -> int:
    return int(moment.timestamp() * _MILLISECONDS_PER_SECOND)


def _window(percent: str, reset: datetime) -> str:
    return f'{{"usedPercent": {percent}, "resetsAtMs": {_ms(reset)}}}'


def _usage(observed_at: datetime, five_hour: str = "null", weekly: str = "null") -> str:
    return (
        f'{{"allowance": {{"window": {five_hour}, "weekly": {weekly}, '
        f'"asOfMs": {_ms(observed_at)}}}}}'
    )


_LIVE_USAGE = _usage(
    _START, _window("50", _START + timedelta(hours=5)), _window("25", _START + timedelta(days=7))
)
_OVERFLOW_USAGE = _usage(_START, _window("9" * 400, _START + timedelta(hours=5)))


def _usage_app(reader: StateReader, tmp_path: Path, project_extra: str = "") -> DashboardApp:
    project = write_minimal_project(tmp_path, project_extra)
    return dashboard_app(reader, project, FakeClock(_START), widget_names=["usage"])


def _limits(panel: UsagePanel) -> list[str]:
    rows = ["".join(char for char, _ in cells).rstrip() for cells in rendered_lines(panel)]
    return [" ".join(row.split()) for row in rows[rows.index("Limits") + 1 :]]


def _has(rows: list[str], *parts: str) -> bool:
    return any(all(part in row for part in parts) for row in rows)


async def _limits_with(
    pilot: Pilot[None], app: DashboardApp, expected_rows: tuple[tuple[str, ...], ...]
) -> list[str]:
    await open_usage_details(pilot)
    await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
    panel = app.screen.query_one(UsagePanel)
    await wait_until(
        lambda: all(_has(_limits(panel), *parts) for parts in expected_rows),
        timeout=_WAIT_SECONDS,
    )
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
        rows = await _limits_with(pilot, app, (("codex", "64%"),))

    assert _has(rows, "codex", "5h", "64%")
    assert _has(rows, "7d", "31%")
    assert not _has(rows, "codex usage unavailable")


@pytest.mark.usefixtures("connection")
@pytest.mark.parametrize(
    ("usage_stdout", "expected_rows"),
    [
        pytest.param(_LIVE_USAGE, (("muse", "5h", "50%"), ("7d", "25%")), id="live"),
        pytest.param('{"allowance": null}', (("muse usage unavailable",),), id="missing"),
        pytest.param(
            _OVERFLOW_USAGE,
            (("muse usage unavailable",), ("codex usage unavailable",)),
            id="overflow",
        ),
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
        rows = await _limits_with(pilot, app, expected_rows)

    assert all(_has(rows, *parts) for parts in expected_rows)
    assert reader.list_quota_agents() == []
