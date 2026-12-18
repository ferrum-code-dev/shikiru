"""Antigravity CLI model-group limits reach the Project usage Limits rows and nothing else."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import QuotaWindow
from shikiru.config.loader import load_settings
from shikiru.plugins.agents.agy.quota import CLAUDE_AND_GPT_SCOPE, GEMINI_SCOPE
from shikiru.plugins.widgets.usage import UsagePanel
from shikiru.store.quotas import QuotaStore
from shikiru.ui.glyphs import GAUGE_GLYPHS
from tests.integration.fake_agy import install_fake_agy, install_fake_usage, record_invocations
from tests.support.cells import rendered_lines
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import dashboard_app, live_agent_limits, open_usage_details
from tests.support.waiting import wait_until

if TYPE_CHECKING:
    from shikiru.store.reader import StateReader
    from tests.support.store import Connection

_START = datetime(2026, 12, 12, tzinfo=UTC)
_WIDE = (100, 40)
_WAIT_SECONDS = 5
_AGY_PROJECT = "\n[agents.agy]\n"
_USAGE_ARGV = ["usage", "--json"]
_USAGE_JSON = (
    Path(__file__).parents[1] / "fixtures" / "agents" / "agy" / "usage_two_groups.json"
).read_text(encoding="utf-8")
_LIMITS = [
    "agy",
    "  Gemini Models",
    f"    5h {GAUGE_GLYPHS[2]} 50% resets 1d 1h 12m",
    f"    7d {GAUGE_GLYPHS[1]} 25% resets 6d 15h 24m",
    "  Claude and GPT models",
    f"    5h {GAUGE_GLYPHS[0]} 10% resets 1d 1h 47m",
    f"    7d {GAUGE_GLYPHS[0]} 0% resets unknown",
    "observed now",
]
_UNAVAILABLE = ["agy usage unavailable"]
_CLAUDE_5H = "Claude and GPT models 5h"
_GEMINI_5H = "Gemini Models 5h"

pytestmark = pytest.mark.usefixtures("claude_only_project")


def _lines(panel: UsagePanel) -> list[str]:
    return ["".join(char for char, _ in cells).rstrip() for cells in rendered_lines(panel)]


def _limits(panel: UsagePanel) -> list[str]:
    lines = _lines(panel)
    return lines[lines.index("Limits") + 1 :] if "Limits" in lines else []


def _has(rows: list[str], *parts: str) -> bool:
    return any(all(part in row for part in parts) for row in rows)


@pytest.mark.usefixtures("connection")
async def test_popup_lists_each_model_group_window_with_percent_and_reset_without_a_task(
    reader: StateReader, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_USAGE_JSON)
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path, _AGY_PROJECT),
        FakeClock(_START),
        widget_names=["usage"],
    )
    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(lambda: _limits(panel) == _LIMITS, timeout=_WAIT_SECONDS)
    assert reader.list_quota_agents() == []


_NO_GROUPS = json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}})


@pytest.mark.usefixtures("connection")
@pytest.mark.parametrize(
    ("stdout", "exit_code"),
    [
        pytest.param("", 1, id="command-fails"),
        pytest.param(_NO_GROUPS, 0, id="no-model-groups"),
    ],
)
async def test_failed_or_unusable_usage_shows_unavailable_and_no_invented_figure(
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    exit_code: int,
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=stdout, exit_code=exit_code)
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path, _AGY_PROJECT),
        FakeClock(_START),
        widget_names=["usage"],
    )
    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(lambda: _limits(panel) == _UNAVAILABLE, timeout=_WAIT_SECONDS)
        assert "%" not in "\n".join(_lines(panel))


async def test_saved_windows_keep_their_scope_and_the_newest_observation(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    saved = QuotaStore(connection)
    saved.record(
        CLAUDE_AND_GPT_SCOPE,
        QuotaWindow(_CLAUDE_5H, 40.0, _START + timedelta(days=2), _START + timedelta(hours=1)),
    )
    saved.record(
        GEMINI_SCOPE,
        QuotaWindow(_GEMINI_5H, 30.0, _START + timedelta(days=3), _START - timedelta(hours=1)),
    )
    saved.record(GEMINI_SCOPE, QuotaWindow(_CLAUDE_5H, 20.0, _START + timedelta(days=4), _START))
    connection.commit()
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_USAGE_JSON)
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path, _AGY_PROJECT),
        FakeClock(_START),
        widget_names=["usage"],
    )
    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(lambda: _has(_limits(panel), "7d", "25%"), timeout=_WAIT_SECONDS)
        rows = _limits(panel)
    assert _has(rows, "5h", "40%", "2d 0h 0m")
    assert not _has(rows, "5h", "10%")
    assert _has(rows, "5h", "50%", "1d 1h 12m")
    assert not _has(rows, "5h", "30%")
    assert _has(rows, "5h", "20%", "4d 0h 0m")


async def test_agy_usage_is_read_in_the_background_once_per_cache_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_USAGE_JSON)
    log = tmp_path / "argv.jsonl"
    record_invocations(monkeypatch, log)
    clock = FakeClock(_START)
    settings = load_settings(write_minimal_project(tmp_path, _AGY_PROJECT))
    interval = settings.dashboard.agent_limits_cache_seconds
    limits = live_agent_limits(clock, settings)

    limits.refresh()
    assert limits.readings() == {}
    await wait_until(lambda: "agy" in limits.readings(), timeout=_WAIT_SECONDS)
    limits.refresh()
    assert _usage_runs(log) == 1

    clock.advance(interval + 1)
    limits.refresh()
    await wait_until(lambda: _usage_runs(log) == 2, timeout=_WAIT_SECONDS)


def _usage_runs(log: Path) -> int:
    if not log.exists():
        return 0
    records = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    return sum(1 for record in records if record.get("argv") == _USAGE_ARGV)
