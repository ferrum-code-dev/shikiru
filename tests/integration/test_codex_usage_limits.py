"""Codex rollout readings reach the Project usage Limits rows without stored quota windows."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from shikiru.plugins.agents.codex.options import CODEX_HOME_ENV_VAR
from shikiru.plugins.widgets.usage import UsagePanel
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
_CODEX_LIMIT_ID = "codex"
_OTHER_LIMIT_ID = "other"


def _quota_event(
    limit_id: str,
    *,
    primary: dict[str, object] | None,
    secondary: dict[str, object] | None,
    timestamp: datetime,
) -> str:
    return json.dumps(
        {
            "type": "event_msg",
            "timestamp": timestamp.isoformat(),
            "payload": {
                "type": "token_count",
                "rate_limits": {
                    "limit_id": limit_id,
                    "primary": primary,
                    "secondary": secondary,
                },
            },
        }
    )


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
