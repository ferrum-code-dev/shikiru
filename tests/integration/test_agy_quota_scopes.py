"""Antigravity CLI quota blocks are released per model group, from fresh `agy usage` readings."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import QuotaWindow, Rung
from shikiru.agents.registry import AgentRegistry
from shikiru.config.loader import load_settings
from shikiru.engine.agents import AgentPool
from shikiru.engine.quota_scopes import QuotaScopes
from shikiru.process import SubprocessRunner
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore
from tests.integration.fake_agy import install_fake_agy, install_fake_usage, record_invocations
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.engine import build_reconciler

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from shikiru.engine.quota_reconciler import QuotaReconciler
    from tests.support.store import Connection

_START = datetime(2026, 12, 13, tzinfo=UTC)
_BLOCK_LENGTH = timedelta(days=3)
_RESET = _START + _BLOCK_LENGTH - timedelta(seconds=60)
_AGY_PROJECT = "\n[agents.agy]\n"
_GEMINI = "agy:gemini"
_CLAUDE_GPT = "agy:claude-gpt"
_AGENT_WIDE = "agy"
_USAGE_ARGV = ["usage", "--json"]
_GEMINI_GROUP = "Gemini Models"
_CLAUDE_GROUP = "Claude and GPT models"


def _usage(remaining: Mapping[str, float | None], *, reset_time: datetime | None = _RESET) -> str:
    groups = [
        {
            "name": name,
            "buckets": [
                {
                    "window": window,
                    "remaining_fraction": fraction,
                    "reset_time": None if reset_time is None else reset_time.isoformat(),
                }
                for window in ("weekly", "5h")
            ],
        }
        for name, fraction in (
            (_GEMINI_GROUP, remaining["gemini"]),
            (_CLAUDE_GROUP, remaining["claude"]),
        )
        if fraction is not None
    ]
    return json.dumps({"status": "SUCCESS", "command": {"data": {"groups": groups}}})


def _reconciler(
    connection: Connection, clock: FakeClock, project: Path
) -> tuple[QuotaReconciler, QuotaScopes]:
    settings = load_settings(write_minimal_project(project, _AGY_PROJECT))
    pool = AgentPool(AgentRegistry().create, SubprocessRunner(), settings, clock)
    reconciler = build_reconciler(
        quotas=QuotaStore(connection),
        agents=pool,
        events=EventLog(connection, clock),
        clock=clock,
        settings=settings,
    )
    return reconciler, QuotaScopes(pool)


def _block(connection: Connection, clock: FakeClock, scope: str) -> None:
    quotas = QuotaStore(connection)
    now = clock.now()
    if scope in {_GEMINI, _AGENT_WIDE}:
        quotas.record(
            _GEMINI,
            QuotaWindow(f"{_GEMINI_GROUP} 5h", 99.5, _RESET, now, scope=_GEMINI),
        )
    if scope in {_CLAUDE_GPT, _AGENT_WIDE}:
        quotas.record(
            _CLAUDE_GPT,
            QuotaWindow(f"{_CLAUDE_GROUP} 5h", 99.5, _RESET, now, scope=_CLAUDE_GPT),
        )
    quotas.block(scope, now + _BLOCK_LENGTH, "quota", now)


@pytest.mark.parametrize(
    ("scope", "remaining", "released"),
    [
        pytest.param(_GEMINI, {"gemini": 1.0, "claude": 0.0}, True, id="group-recovered"),
        pytest.param(_GEMINI, {"gemini": 0.0, "claude": 1.0}, False, id="group-still-exhausted"),
        pytest.param(
            _CLAUDE_GPT, {"gemini": 1.0, "claude": 0.0}, False, id="other-group-recovered"
        ),
        pytest.param(_CLAUDE_GPT, {"gemini": 0.0, "claude": 1.0}, True, id="claude-recovered"),
        pytest.param(_AGENT_WIDE, {"gemini": 1.0, "claude": 1.0}, True, id="every-group-recovered"),
        pytest.param(_AGENT_WIDE, {"gemini": 1.0, "claude": 0.0}, False, id="one-group-stays-out"),
        pytest.param(_AGENT_WIDE, {"gemini": 0.0, "claude": 1.0}, False, id="gemini-stays-out"),
    ],
)
async def test_a_fresh_reading_releases_only_the_block_whose_groups_it_proves_available(
    connection: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    scope: str,
    remaining: dict[str, float],
    released: bool,
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_usage(remaining))
    clock = FakeClock(_START)
    reconciler, _ = _reconciler(connection, clock, tmp_path)
    _block(connection, clock, scope)
    clock.advance(60)

    await reconciler.refresh(scope)

    assert (QuotaStore(connection).block_for(scope) is None) is released


async def test_a_partial_agent_wide_reading_never_releases_the_block(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_usage({"gemini": 1.0, "claude": None}))
    clock = FakeClock(_START)
    reconciler, _ = _reconciler(connection, clock, tmp_path)
    _block(connection, clock, _AGENT_WIDE)
    clock.advance(60)

    await reconciler.refresh(_AGENT_WIDE)

    assert QuotaStore(connection).block_for(_AGENT_WIDE) is not None


async def test_a_reading_no_newer_than_the_block_releases_nothing(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_usage({"gemini": 1.0, "claude": 1.0}))
    clock = FakeClock(_START)
    reconciler, _ = _reconciler(connection, clock, tmp_path)
    _block(connection, clock, _GEMINI)

    await reconciler.refresh(_GEMINI)

    assert QuotaStore(connection).block_for(_GEMINI) is not None


async def test_an_unusable_report_keeps_the_block(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout="", exit_code=1)
    clock = FakeClock(_START)
    reconciler, _ = _reconciler(connection, clock, tmp_path)
    _block(connection, clock, _GEMINI)
    clock.advance(60)

    await reconciler.refresh(_GEMINI)

    assert QuotaStore(connection).block_for(_GEMINI) is not None


async def test_one_probe_reads_usage_once_for_every_blocked_group(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_usage({"gemini": 1.0, "claude": 1.0}))
    log = tmp_path / "argv.jsonl"
    record_invocations(monkeypatch, log)
    clock = FakeClock(_START)
    reconciler, _ = _reconciler(connection, clock, tmp_path)
    _block(connection, clock, _GEMINI)
    _block(connection, clock, _CLAUDE_GPT)
    clock.advance(60)

    await reconciler.refresh(_GEMINI)

    reads = [line for line in log.read_text(encoding="utf-8").splitlines() if "usage" in line]
    assert len(reads) == 1
    assert QuotaStore(connection).active_blocks(clock.now()) == []


async def test_each_group_window_is_recorded_under_its_own_scope(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_usage({"gemini": 0.5, "claude": 0.25}))
    clock = FakeClock(_START)
    reconciler, _ = _reconciler(connection, clock, tmp_path)
    _block(connection, clock, _GEMINI)
    clock.advance(60)

    await reconciler.refresh(_GEMINI)

    quotas = QuotaStore(connection)
    assert sorted(window.name for window in quotas.windows_for(_GEMINI)) == [
        f"{_GEMINI_GROUP} 5h",
        f"{_GEMINI_GROUP} 7d",
    ]
    assert sorted(window.name for window in quotas.windows_for(_CLAUDE_GPT)) == [
        f"{_CLAUDE_GROUP} 5h",
        f"{_CLAUDE_GROUP} 7d",
    ]
    assert quotas.windows_for(_AGENT_WIDE) == []


@pytest.mark.parametrize(
    ("model", "scope"),
    [
        pytest.param("gemini-4-hydrogen-low", _GEMINI, id="gemini-rung"),
        pytest.param("claude-sonnet-5-5-low", _CLAUDE_GPT, id="claude-rung"),
        pytest.param("default", _AGENT_WIDE, id="runtime-default-rung"),
    ],
)
def test_a_rung_resolves_to_the_quota_scope_of_its_model_group(
    connection: Connection, tmp_path: Path, model: str, scope: str
) -> None:
    clock = FakeClock(_START)
    _, scopes = _reconciler(connection, clock, tmp_path)

    assert scopes.of(Rung(agent="agy", model=model)) == scope


def test_a_refusal_on_one_group_does_not_overwrite_another_blocked_groups_refusal_reading(
    connection: Connection, tmp_path: Path
) -> None:
    clock = FakeClock(_START)
    reconciler, _ = _reconciler(connection, clock, tmp_path)
    quotas = QuotaStore(connection)
    claude_refusal_time = clock.now()
    _block(connection, clock, _CLAUDE_GPT)

    clock.advance(10)
    gemini_refusal_time = clock.now()
    both_groups = (
        QuotaWindow(f"{_GEMINI_GROUP} 5h", 99.5, _RESET, gemini_refusal_time, scope=_GEMINI),
        QuotaWindow(f"{_CLAUDE_GROUP} 5h", 99.5, _RESET, gemini_refusal_time, scope=_CLAUDE_GPT),
    )
    reconciler.observe(_AGENT_WIDE, both_groups)
    reconciler.record_refusal(_GEMINI, both_groups)
    quotas.block(_GEMINI, gemini_refusal_time + _BLOCK_LENGTH, "quota", gemini_refusal_time)

    [claude_stored] = quotas.windows_for(_CLAUDE_GPT)
    assert claude_stored.observed_at == claude_refusal_time

    clock.advance(60)
    reconciler.observe(
        _AGENT_WIDE,
        (
            QuotaWindow(f"{_GEMINI_GROUP} 5h", 99.5, _RESET, clock.now(), scope=_GEMINI),
            QuotaWindow(f"{_CLAUDE_GROUP} 5h", 10.0, _RESET, clock.now(), scope=_CLAUDE_GPT),
        ),
    )
    assert quotas.block_for(_CLAUDE_GPT) is None
    assert quotas.block_for(_GEMINI) is not None
