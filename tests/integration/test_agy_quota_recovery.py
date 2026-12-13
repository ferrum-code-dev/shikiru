"""Antigravity CLI quota exhaustion: a fresh usage read follows, and only proven groups release."""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import (
    QUOTA_WINDOW_FIVE_HOUR,
    QUOTA_WINDOW_SEVEN_DAY,
    RUNTIME_DEFAULT_MODEL,
    FailureKind,
    Rung,
    Usage,
)
from shikiru.agents.registry import AgentRegistry
from shikiru.config.loader import load_settings
from shikiru.domain.events import EventKind
from shikiru.domain.ladder import pick_rung
from shikiru.domain.recovery import QUOTA_MARGIN, Failed, TurnCounters
from shikiru.domain.reports import ReportKind
from shikiru.domain.tasks import EscalationReason, Role, Step
from shikiru.engine.agents import AgentPool
from shikiru.engine.quota_scopes import QuotaScopes
from shikiru.engine.recovery import TurnRecovery
from shikiru.engine.turn_execution import TurnExecution
from shikiru.process import SubprocessRunner
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore
from shikiru.store.tasks import TaskStore
from tests.integration.fake_agy import install_fake_agy, install_fake_usage, record_invocations
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.engine import build_reconciler, build_writer
from tests.support.store import seed_task
from tests.support.waiting import wait_until

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from shikiru.config.settings import Settings
    from shikiru.engine.quota_reconciler import QuotaReconciler
    from shikiru.engine.recovery import RecoveryStep
    from tests.support.store import Connection

_START = datetime(2026, 12, 13, tzinfo=UTC)
_WEEKLY_RESET = _START + timedelta(days=2)
_FIVE_HOUR_RESET = _START + timedelta(hours=5)
_RESETS = {"weekly": _WEEKLY_RESET, "5h": _FIVE_HOUR_RESET}
_STORED_NAMES = {"weekly": QUOTA_WINDOW_SEVEN_DAY, "5h": QUOTA_WINDOW_FIVE_HOUR}
_AGY_PROJECT = "\n[agents.agy]\n"
_GEMINI_GROUP = "Gemini Models"
_CLAUDE_GROUP = "Claude and GPT models"
_GEMINI = Rung(agent="agy", model="gemini-4-hydrogen", effort="low")
_CLAUDE = Rung(agent="agy", model="claude-sonnet-5-5", effort="low")
_DEFAULT = Rung(agent="agy", model=RUNTIME_DEFAULT_MODEL, effort="low")
_GEMINI_SCOPE = "agy:gemini"
_CLAUDE_SCOPE = "agy:claude-gpt"
_AGENT_SCOPE = "agy"
_USAGE_READ = "usage"
_WAIT_SECONDS = 30
_EXHAUSTED = 0.0
_HEALTHY = 1.0
_NO_USAGE = Usage(
    input_tokens=0,
    output_tokens=0,
    cache_read_tokens=0,
    cache_write_tokens=0,
    cost_usd=None,
    cost_basis="unknown",
    context_used_pct=None,
)


def _group(name: str, remaining: Mapping[str, float]) -> dict[str, object]:
    return {
        "name": name,
        "buckets": [
            {
                "window": window,
                "remaining_fraction": fraction,
                "reset_time": _RESETS[window].isoformat(),
            }
            for window, fraction in remaining.items()
        ],
    }


def _report(*groups: dict[str, object]) -> str:
    return json.dumps({"status": "SUCCESS", "command": {"data": {"groups": list(groups)}}})


def _both_groups(*, gemini: float, claude: float) -> str:
    return _report(
        _group(_GEMINI_GROUP, dict.fromkeys(_RESETS, gemini)),
        _group(_CLAUDE_GROUP, dict.fromkeys(_RESETS, claude)),
    )


def _recovery(
    connection: Connection, clock: FakeClock, project: Path, ladder: Sequence[Rung]
) -> tuple[TurnRecovery, Settings, QuotaReconciler]:
    settings = load_settings(write_minimal_project(project, _AGY_PROJECT))
    implementer = settings.roles.implementer.model_copy(update={"ladder": list(ladder)})
    settings = settings.model_copy(
        update={"roles": settings.roles.model_copy(update={"implementer": implementer})}
    )
    pool = AgentPool(AgentRegistry().create, SubprocessRunner(), settings, clock)
    events = EventLog(connection, clock)
    reconciler = build_reconciler(
        quotas=QuotaStore(connection),
        agents=pool,
        events=events,
        clock=clock,
        settings=settings,
    )
    recovery = TurnRecovery(
        tasks=TaskStore(connection, clock),
        events=events,
        quota=QuotaStore(connection),
        reconciler=reconciler,
        scopes=QuotaScopes(pool),
        clock=clock,
        writer=build_writer(connection, clock, project),
        settings=settings,
    )
    return recovery, settings, reconciler


def _quota_failure(task_id: str, rung: Rung, turn_dir: Path) -> TurnExecution:
    return TurnExecution(
        result=Failed(kind=FailureKind.QUOTA, resets_at=None, message="quota exhausted"),
        task_id=task_id,
        role=Role.IMPLEMENTER,
        turn_dir=turn_dir,
        rung=rung,
        run_id=1,
        usage_before=_NO_USAGE,
        usage_after=_NO_USAGE,
        kind=ReportKind.IMPLEMENTATION,
    )


async def _exhaust(
    connection: Connection,
    clock: FakeClock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    ladder: Sequence[Rung],
    usage: str,
    rung: Rung,
) -> tuple[RecoveryStep, Settings, QuotaReconciler]:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=usage)
    recovery, settings, reconciler = _recovery(connection, clock, tmp_path, ladder)
    task = seed_task(connection, clock, title="quota recovery")
    turn_dir = tmp_path / "turn"
    turn_dir.mkdir(exist_ok=True)
    step = await recovery.recover(
        task,
        Step.IMPLEMENT,
        Role.IMPLEMENTER,
        _quota_failure(task.id, rung, turn_dir),
        TurnCounters(),
    )
    return step, settings, reconciler


async def test_exhausting_a_group_reads_usage_once_and_moves_to_the_other_group(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "argv.jsonl"
    record_invocations(monkeypatch, log)
    clock = FakeClock(_START)

    step, settings, _ = await _exhaust(
        connection,
        clock,
        tmp_path,
        monkeypatch,
        ladder=[_GEMINI, _CLAUDE],
        usage=_both_groups(gemini=_EXHAUSTED, claude=_HEALTHY),
        rung=_GEMINI,
    )

    quotas = QuotaStore(connection)
    reads = [line for line in log.read_text(encoding="utf-8").splitlines() if _USAGE_READ in line]
    assert len(reads) == 1
    assert step.escalation is None
    assert pick_rung(step.task, Role.IMPLEMENTER, settings) == _CLAUDE
    gemini_block = quotas.block_for(_GEMINI_SCOPE)
    assert gemini_block is not None
    assert gemini_block.until == _WEEKLY_RESET + QUOTA_MARGIN
    assert quotas.block_for(_CLAUDE_SCOPE) is None
    assert {window.name for window in quotas.windows_for(_GEMINI_SCOPE)} == {
        f"{_GEMINI_GROUP} {_STORED_NAMES[window]}" for window in _RESETS
    }
    assert {window.name for window in quotas.windows_for(_CLAUDE_SCOPE)} == {
        f"{_CLAUDE_GROUP} {_STORED_NAMES[window]}" for window in _RESETS
    }


async def test_exhausting_the_unknown_group_blocks_every_agy_rung(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(_START)

    step, _, _ = await _exhaust(
        connection,
        clock,
        tmp_path,
        monkeypatch,
        ladder=[_DEFAULT, _CLAUDE],
        usage=_both_groups(gemini=_EXHAUSTED, claude=_HEALTHY),
        rung=_DEFAULT,
    )

    quotas = QuotaStore(connection)
    assert quotas.block_for(_AGENT_SCOPE) is not None
    assert step.escalation is EscalationReason.QUOTA_EXHAUSTED
    assert quotas.block_for(_CLAUDE_SCOPE) is None


async def test_a_failed_post_exhaustion_read_is_a_fault_and_still_blocks_the_group(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = FakeClock(_START)
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout="", exit_code=1)
    recovery, _, _ = _recovery(connection, clock, tmp_path, [_GEMINI, _CLAUDE])
    task = seed_task(connection, clock, title="failed read")
    turn_dir = tmp_path / "turn"
    turn_dir.mkdir(exist_ok=True)
    quotas = QuotaStore(connection)
    events = EventLog(connection, clock)
    recovering = asyncio.create_task(
        recovery.recover(
            task,
            Step.IMPLEMENT,
            Role.IMPLEMENTER,
            _quota_failure(task.id, _GEMINI, turn_dir),
            TurnCounters(),
        )
    )

    await wait_until(
        lambda: (
            quotas.block_for(_GEMINI_SCOPE) is not None
            and bool(events.since(0, kinds=[EventKind.ENGINE_FAULT]))
        ),
        timeout=_WAIT_SECONDS,
    )
    recovering.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await recovering

    assert quotas.windows_for(_GEMINI_SCOPE) == []
    assert len(events.since(0, kinds=[EventKind.ENGINE_FAULT])) == 1


@pytest.mark.parametrize(
    ("reading", "released"),
    [
        pytest.param(
            _report(_group(_GEMINI_GROUP, {"5h": _HEALTHY})),
            False,
            id="partial-group-reading-keeps-the-block",
        ),
        pytest.param(
            _report(_group(_GEMINI_GROUP, {"weekly": _HEALTHY, "5h": _HEALTHY})),
            True,
            id="full-group-reading-releases-the-block",
        ),
    ],
)
async def test_a_later_reading_releases_the_group_only_when_it_covers_the_exhausted_windows(
    connection: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    reading: str,
    released: bool,
) -> None:
    clock = FakeClock(_START)
    _, _, reconciler = await _exhaust(
        connection,
        clock,
        tmp_path,
        monkeypatch,
        ladder=[_GEMINI, _CLAUDE],
        usage=_both_groups(gemini=_EXHAUSTED, claude=_HEALTHY),
        rung=_GEMINI,
    )
    install_fake_usage(monkeypatch, stdout=reading)
    clock.advance(60)

    await reconciler.refresh(_GEMINI_SCOPE)

    assert (QuotaStore(connection).block_for(_GEMINI_SCOPE) is None) is released
