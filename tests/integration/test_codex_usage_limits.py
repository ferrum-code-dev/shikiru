"""Codex rollout readings reach the Project usage Limits rows without stored quota windows."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import QuotaWindow
from shikiru.plugins.agents.codex.options import CODEX_HOME_ENV_VAR
from shikiru.plugins.widgets.usage import UsagePanel
from shikiru.store.quotas import QuotaStore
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
_CODEX_LIMIT_ID = "codex"
_OTHER_LIMIT_ID = "other"
_OUT_OF_RANGE_RESET = "9999999999999999999999999999999999999999999999999"
_INFINITE_PERCENT_JSON = "1e999"
_JSON_INTEGER_DIGITS = 5000


def _quota_event(
    limit_id: str,
    *,
    primary: dict[str, object] | None,
    secondary: dict[str, object] | None,
    timestamp: datetime | None,
) -> str:
    event: dict[str, object] = {
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "rate_limits": {
                "limit_id": limit_id,
                "primary": primary,
                "secondary": secondary,
            },
        },
    }
    if timestamp is not None:
        event["timestamp"] = timestamp.isoformat()
    return json.dumps(event)


def _event_with_raw_primary_percent(raw_percent: str, timestamp: datetime) -> str:
    event = _quota_event(
        _CODEX_LIMIT_ID,
        primary={
            "used_percent": 5,
            "window_minutes": 300,
            "resets_at": (_START + timedelta(hours=5)).isoformat(),
        },
        secondary={
            "used_percent": 3,
            "window_minutes": 10080,
            "resets_at": (_START + timedelta(days=7)).isoformat(),
        },
        timestamp=timestamp,
    )
    return event.replace('"used_percent": 5', f'"used_percent": {raw_percent}', 1)


def _write_rollout(
    home: Path,
    name: str,
    events: tuple[str, ...],
    written_at: datetime,
) -> Path:
    path = home / "sessions" / "2026" / "12" / "12" / f"rollout-{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(events) + "\n", encoding="utf-8")
    timestamp = written_at.timestamp()
    os.utime(path, (timestamp, timestamp))
    return path


def _limits(panel: UsagePanel) -> list[str]:
    lines = ["".join(char for char, _ in cells).rstrip() for cells in rendered_lines(panel)]
    return lines[lines.index("Limits") + 1 :] if "Limits" in lines else []


@pytest.mark.usefixtures("connection")
async def test_popup_shows_latest_codex_bucket_without_stored_quota_windows(
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "codex-home"
    rollout_dir = home / "sessions" / "2026" / "12" / "12"
    rollout_dir.mkdir(parents=True)
    (rollout_dir / "rollout-current.jsonl").write_text(
        "\n".join(
            (
                _quota_event(
                    _CODEX_LIMIT_ID,
                    primary={
                        "used_percent": 62,
                        "window_minutes": 300,
                        "resets_at": (_START + timedelta(hours=5)).isoformat(),
                    },
                    secondary={
                        "used_percent": 30,
                        "window_minutes": 10080,
                        "resets_at": (_START + timedelta(days=7)).isoformat(),
                    },
                    timestamp=_START,
                ),
                _quota_event(
                    _OTHER_LIMIT_ID,
                    primary=None,
                    secondary=None,
                    timestamp=_START + timedelta(minutes=1),
                ),
            )
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(CODEX_HOME_ENV_VAR, str(home))
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path),
        FakeClock(_START),
        widget_names=["usage"],
    )

    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(
            lambda: (
                any("62%" in line for line in _limits(panel))
                and any("30%" in line for line in _limits(panel))
            ),
            timeout=_WAIT_SECONDS,
        )

        lines = _limits(panel)
        assert any("codex" in line and "5h" in line and "62%" in line for line in lines)
        assert any("7d" in line and "30%" in line for line in lines)
        assert not any("codex usage unavailable" in line for line in lines)

    assert reader.list_quota_agents() == []


@pytest.mark.usefixtures("connection")
async def test_popup_shows_codex_unavailable_when_no_rollout_has_limits(
    reader: StateReader, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "codex-home"
    (home / "sessions").mkdir(parents=True)
    monkeypatch.setenv(CODEX_HOME_ENV_VAR, str(home))
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path),
        FakeClock(_START),
        widget_names=["usage"],
    )

    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(
            lambda: any("codex usage unavailable" in line for line in _limits(panel)),
            timeout=_WAIT_SECONDS,
        )
        assert any("codex usage unavailable" in line for line in _limits(panel))

    assert reader.list_quota_agents() == []


@pytest.mark.usefixtures("connection")
async def test_popup_finds_older_usable_sample_when_newer_rollouts_have_no_codex_limits(
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "codex-home"
    _write_rollout(
        home,
        "old-untimestamped",
        (
            _quota_event(
                _CODEX_LIMIT_ID,
                primary={
                    "used_percent": 62,
                    "window_minutes": 300,
                    "resets_at": (_START + timedelta(hours=5)).isoformat(),
                },
                secondary={
                    "used_percent": 30,
                    "window_minutes": 10080,
                    "resets_at": (_START + timedelta(days=7)).isoformat(),
                },
                timestamp=None,
            ),
        ),
        _START - timedelta(minutes=2),
    )
    _write_rollout(
        home,
        "newer-file-older-provider-time",
        (
            _quota_event(
                _CODEX_LIMIT_ID,
                primary={
                    "used_percent": 9,
                    "window_minutes": 300,
                    "resets_at": (_START + timedelta(hours=4)).isoformat(),
                },
                secondary={
                    "used_percent": 8,
                    "window_minutes": 10080,
                    "resets_at": (_START + timedelta(days=6)).isoformat(),
                },
                timestamp=_START - timedelta(minutes=10),
            ),
        ),
        _START - timedelta(minutes=1),
    )
    _write_rollout(
        home,
        "current-empty",
        (
            _quota_event(
                _OTHER_LIMIT_ID,
                primary=None,
                secondary=None,
                timestamp=_START,
            ),
        ),
        _START,
    )
    monkeypatch.setenv(CODEX_HOME_ENV_VAR, str(home))
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path),
        FakeClock(_START),
        widget_names=["usage"],
    )

    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(
            lambda: (
                any("62%" in line for line in _limits(panel))
                and any("30%" in line for line in _limits(panel))
            ),
            timeout=_WAIT_SECONDS,
        )

        lines = _limits(panel)
        assert any("codex" in line and "5h" in line and "62%" in line for line in lines)
        assert any("7d" in line and "30%" in line for line in lines)
        assert any("62%" in line and "5h 0m" in line for line in lines)
        assert any("30%" in line and "7d 0h 0m" in line for line in lines)
        assert any("observed 2m ago" in line for line in lines)
        assert not any(
            "9%" in line or "8%" in line or "usage unavailable" in line for line in lines
        )

    assert reader.list_quota_agents() == []


@pytest.mark.usefixtures("connection")
async def test_popup_skips_malformed_codex_events_after_a_usable_sample(
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "codex-home"
    _write_rollout(
        home,
        "malformed-after-valid",
        (
            _quota_event(
                _CODEX_LIMIT_ID,
                primary={
                    "used_percent": 62,
                    "window_minutes": 300,
                    "resets_at": (_START + timedelta(hours=5)).isoformat(),
                },
                secondary={
                    "used_percent": 30,
                    "window_minutes": 10080,
                    "resets_at": (_START + timedelta(days=7)).isoformat(),
                },
                timestamp=_START - timedelta(minutes=2),
            ),
            _quota_event(
                _CODEX_LIMIT_ID,
                primary={
                    "used_percent": 38,
                    "window_minutes": 300,
                    "resets_at": (_START + timedelta(hours=4)).isoformat(),
                },
                secondary={
                    "used_percent": 19,
                    "window_minutes": 10080,
                    "resets_at": (_START + timedelta(days=6)).isoformat(),
                },
                timestamp=_START - timedelta(minutes=3),
            ),
            _quota_event(
                _CODEX_LIMIT_ID,
                primary={
                    "used_percent": "invalid",
                    "window_minutes": 300,
                    "resets_at": (_START + timedelta(hours=4)).isoformat(),
                },
                secondary={
                    "used_percent": 19,
                    "window_minutes": 10080,
                    "resets_at": (_START + timedelta(days=6)).isoformat(),
                },
                timestamp=_START - timedelta(minutes=1),
            ),
            _quota_event(
                _CODEX_LIMIT_ID,
                primary={
                    "used_percent": 5,
                    "window_minutes": 300,
                    "resets_at": _OUT_OF_RANGE_RESET,
                },
                secondary={
                    "used_percent": 3,
                    "window_minutes": 10080,
                    "resets_at": (_START + timedelta(days=6)).isoformat(),
                },
                timestamp=_START,
            ),
            _event_with_raw_primary_percent(
                _INFINITE_PERCENT_JSON,
                _START + timedelta(minutes=1),
            ),
            _event_with_raw_primary_percent(
                "9" * _JSON_INTEGER_DIGITS,
                _START + timedelta(minutes=2),
            ),
        ),
        _START,
    )
    monkeypatch.setenv(CODEX_HOME_ENV_VAR, str(home))
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path),
        FakeClock(_START),
        widget_names=["usage"],
    )

    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(
            lambda: (
                any("62%" in line for line in _limits(panel))
                and any("30%" in line for line in _limits(panel))
            ),
            timeout=_WAIT_SECONDS,
        )

        lines = _limits(panel)
        assert any("62%" in line and "5h 0m" in line for line in lines)
        assert any("30%" in line and "7d 0h 0m" in line for line in lines)
        assert any("observed 2m ago" in line for line in lines)
        assert not any(
            "38%" in line or "19%" in line or "usage unavailable" in line for line in lines
        )

    assert reader.list_quota_agents() == []


@pytest.mark.usefixtures("connection")
async def test_popup_shows_codex_unavailable_when_all_numeric_samples_are_unusable(
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "codex-home"
    _write_rollout(
        home,
        "unusable-numbers",
        (
            _event_with_raw_primary_percent(_INFINITE_PERCENT_JSON, _START),
            _event_with_raw_primary_percent(
                "9" * _JSON_INTEGER_DIGITS,
                _START + timedelta(minutes=1),
            ),
        ),
        _START,
    )
    monkeypatch.setenv(CODEX_HOME_ENV_VAR, str(home))
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path),
        FakeClock(_START),
        widget_names=["usage"],
    )

    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(
            lambda: any("codex usage unavailable" in line for line in _limits(panel)),
            timeout=_WAIT_SECONDS,
        )
        assert any("codex usage unavailable" in line for line in _limits(panel))

    assert reader.list_quota_agents() == []


@pytest.mark.usefixtures("connection")
async def test_popup_keeps_newer_stored_windows_when_codex_read_is_stale(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed_at = _START - timedelta(minutes=1)
    quotas = QuotaStore(connection)
    quotas.record("codex", QuotaWindow("5h", 84.0, _START + timedelta(hours=8), observed_at))
    quotas.record("codex", QuotaWindow("7d", 72.0, _START + timedelta(days=9), observed_at))
    connection.commit()
    home = tmp_path / "codex-home"
    _write_rollout(
        home,
        "stale",
        (
            _quota_event(
                _CODEX_LIMIT_ID,
                primary={
                    "used_percent": 20,
                    "window_minutes": 300,
                    "resets_at": (_START + timedelta(hours=5)).isoformat(),
                },
                secondary={
                    "used_percent": 25,
                    "window_minutes": 120,
                    "resets_at": (_START + timedelta(hours=2)).isoformat(),
                },
                timestamp=_START - timedelta(minutes=5),
            ),
        ),
        _START,
    )
    monkeypatch.setenv(CODEX_HOME_ENV_VAR, str(home))
    app = dashboard_app(
        reader,
        write_minimal_project(tmp_path),
        FakeClock(_START),
        widget_names=["usage"],
    )

    async with app.run_test(size=_WIDE) as pilot:
        await open_usage_details(pilot)
        await wait_until(lambda: bool(app.screen.query(UsagePanel)), timeout=_WAIT_SECONDS)
        panel = app.screen.query_one(UsagePanel)
        await wait_until(
            lambda: any("2h" in line and "25%" in line for line in _limits(panel)),
            timeout=_WAIT_SECONDS,
        )

        lines = _limits(panel)
        assert any("5h" in line and "84%" in line for line in lines)
        assert any("7d" in line and "72%" in line for line in lines)
        assert any("2h" in line and "25%" in line for line in lines)
        assert any("84%" in line and "8h 0m" in line for line in lines)
        assert any("72%" in line and "9d 0h 0m" in line for line in lines)
        assert any("25%" in line and "2h 0m" in line for line in lines)
        assert not any("20%" in line for line in lines)

    assert reader.list_quota_agents() == ["codex"]
