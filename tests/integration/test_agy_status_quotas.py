"""Agy status aggregates all scopes and post-turn saves windows without changing blocks."""

from __future__ import annotations

import json
import pathlib
import tempfile
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from shikiru.agents.contracts import (
    QUOTA_WINDOW_FIVE_HOUR,
    QUOTA_WINDOW_SEVEN_DAY,
    Message,
    QuotaWindow,
    Rung,
    TurnEnded,
)
from shikiru.agents.registry import AgentRegistry
from shikiru.config.loader import load_settings
from shikiru.domain.events import EventKind
from shikiru.domain.ladder import pick_rung
from shikiru.domain.tasks import Role
from shikiru.engine.agents import AgentPool
from shikiru.engine.monitor import TurnMonitor
from shikiru.engine.quota_scopes import QuotaScopes
from shikiru.engine.sessions import SessionManager
from shikiru.engine.turn_processes import TurnProcesses
from shikiru.operator.queries import OperatorQueries
from shikiru.process import SubprocessRunner
from shikiru.store.context_windows import ContextWindowStore
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore, fetch_quotas, fetch_quotas_for_agent
from shikiru.store.runs import RunStore
from tests.integration.fake_agy import install_fake_agy, install_fake_usage, record_invocations
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.engine import (
    NoopPaneDecorator,
    build_reconciler,
    create_running_task,
)
from tests.support.store import seed_task

if TYPE_CHECKING:
    from pathlib import Path

    import pytest

    from shikiru.engine.quota_reconciler import QuotaReconciler
    from shikiru.store.reader import StateReader
    from tests.support.store import Connection

_START = datetime(2026, 12, 13, tzinfo=UTC)
_WEEKLY_RESET = _START + timedelta(days=2)
_FIVE_HOUR_RESET = _START + timedelta(hours=5)
_GEMINI_GROUP = "Gemini Models"
_CLAUDE_GROUP = "Claude and GPT models"
_GEMINI = "agy:gemini"
_CLAUDE = "agy:claude-gpt"
_AGY = "agy"
_STORED = {"weekly": QUOTA_WINDOW_SEVEN_DAY, "5h": QUOTA_WINDOW_FIVE_HOUR}
_RESETS = {"weekly": _WEEKLY_RESET, "5h": _FIVE_HOUR_RESET}
_WAIT = 30


def _group(name: str, remaining: dict[str, float]) -> dict[str, object]:
    return {
        "name": name,
        "buckets": [
            {"window": w, "remaining_fraction": f, "reset_time": _RESETS[w].isoformat()}
            for w, f in remaining.items()
        ],
    }


def _report(*groups: dict[str, object]) -> str:
    return json.dumps({"status": "SUCCESS", "command": {"data": {"groups": list(groups)}}})


def _both(gemini: float, claude: float) -> str:
    return _report(
        _group(_GEMINI_GROUP, dict.fromkeys(_RESETS, gemini)),
        _group(_CLAUDE_GROUP, dict.fromkeys(_RESETS, claude)),
    )


def _reconciler(
    connection: Connection, clock: FakeClock, project: Path
) -> tuple[QuotaReconciler, QuotaScopes, object]:
    settings = load_settings(write_minimal_project(project, "\n[agents.agy]\n"))
    pool = AgentPool(AgentRegistry().create, SubprocessRunner(), settings, clock)
    reconciler = build_reconciler(
        quotas=QuotaStore(connection),
        agents=pool,
        events=EventLog(connection, clock),
        clock=clock,
        settings=settings,
    )
    return reconciler, QuotaScopes(pool), pool


def test_status_lists_all_scopes_under_agent_name(
    connection: Connection, reader: StateReader
) -> None:
    clock = FakeClock(_START)
    store = QuotaStore(connection)
    store.record(_GEMINI, _window(f"{_GEMINI_GROUP} 5h", 10.0, clock.now()))
    store.record(_GEMINI, _window(f"{_GEMINI_GROUP} 7d", 20.0, clock.now()))
    store.record(_CLAUDE, _window(f"{_CLAUDE_GROUP} 5h", 30.0, clock.now()))
    store.record(_CLAUDE, _window(f"{_CLAUDE_GROUP} 7d", 40.0, clock.now()))
    store.record(_AGY, _window("agent-wide 7d", 5.0, clock.now()))
    connection.commit()

    quotas = reader.list_quotas(["agy"])
    names = sorted(w.name for w in quotas["agy"])
    assert names == sorted(
        [
            f"{_GEMINI_GROUP} 5h",
            f"{_GEMINI_GROUP} 7d",
            f"{_CLAUDE_GROUP} 5h",
            f"{_CLAUDE_GROUP} 7d",
            "agent-wide 7d",
        ]
    )
    assert reader.list_quota_agents() == ["agy"]
    assert sorted(w.name for w in fetch_quotas(connection, _GEMINI)) == [
        f"{_GEMINI_GROUP} 5h",
        f"{_GEMINI_GROUP} 7d",
    ]
    assert sorted(w.name for w in fetch_quotas(connection, _CLAUDE)) == [
        f"{_CLAUDE_GROUP} 5h",
        f"{_CLAUDE_GROUP} 7d",
    ]
    assert [w.name for w in fetch_quotas(connection, _AGY)] == ["agent-wide 7d"]
    assert sorted(w.name for w in fetch_quotas_for_agent(connection, "agy")) == names
    assert sorted(w.name for w in fetch_quotas_for_agent(connection, _GEMINI)) == [
        f"{_GEMINI_GROUP} 5h",
        f"{_GEMINI_GROUP} 7d",
    ]

    queries = _queries_for(reader, clock)
    _, status_quotas = queries.usage_and_quotas()
    assert sorted(w.name for w in status_quotas["agy"]) == names
    assert sorted(w.name for w in queries.status().quotas["agy"]) == names


def _window(name: str, used: float, observed: datetime) -> QuotaWindow:
    return QuotaWindow(name=name, used_pct=used, resets_at=None, observed_at=observed)


def _queries_for(reader: StateReader, clock: FakeClock) -> OperatorQueries:
    tmp = pathlib.Path(tempfile.mkdtemp())
    return OperatorQueries(
        reader,
        project="demo",
        project_root=tmp,
        engine_up=lambda: False,
        max_parallel=2,
        pr_check_max_attempts=3,
        clock=clock,
    )


async def test_after_normal_turn_status_lists_both_groups(
    connection: Connection, reader: StateReader, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_both(gemini=0.9, claude=0.85))
    log = tmp_path / "argv.jsonl"
    record_invocations(monkeypatch, log)
    clock = FakeClock(_START)
    reconciler, _, _ = _reconciler(connection, clock, tmp_path)

    await reconciler.probe_after_turn(_GEMINI)

    quotas = QuotaStore(connection)
    assert sorted(w.name for w in quotas.windows_for(_GEMINI)) == [
        f"{_GEMINI_GROUP} 5h",
        f"{_GEMINI_GROUP} 7d",
    ]
    assert sorted(w.name for w in quotas.windows_for(_CLAUDE)) == [
        f"{_CLAUDE_GROUP} 5h",
        f"{_CLAUDE_GROUP} 7d",
    ]
    reads = [line for line in log.read_text(encoding="utf-8").splitlines() if "usage" in line]
    assert len(reads) == 1

    clock2 = clock
    queries = _queries_for(reader, clock2)
    status = queries.status()
    assert sorted(w.name for w in status.quotas["agy"]) == sorted(
        [
            f"{_GEMINI_GROUP} 5h",
            f"{_GEMINI_GROUP} 7d",
            f"{_CLAUDE_GROUP} 5h",
            f"{_CLAUDE_GROUP} 7d",
        ]
    )
    install_fake_usage(monkeypatch, stdout=_both(gemini=0.0, claude=0.9))
    await reconciler.probe_after_turn(_GEMINI)
    status2 = queries.status()
    exhausted = [w for w in status2.quotas["agy"] if w.used_pct >= 100]
    assert {w.name for w in exhausted} == {f"{_GEMINI_GROUP} 5h", f"{_GEMINI_GROUP} 7d"}
    assert all(w.resets_at is not None for w in exhausted)


async def test_failed_post_turn_read_does_not_fail_and_records_fault(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout="", exit_code=1)
    clock = FakeClock(_START)
    reconciler, _, _ = _reconciler(connection, clock, tmp_path)
    events = EventLog(connection, clock)

    await reconciler.probe_after_turn(_GEMINI)

    assert QuotaStore(connection).windows_for(_GEMINI) == []
    faults = events.since(0, kinds=[EventKind.ENGINE_FAULT])
    assert len(faults) == 1


async def test_post_turn_read_does_not_clear_blocks_or_change_rung(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_both(gemini=1.0, claude=1.0))
    clock = FakeClock(_START)
    settings = load_settings(write_minimal_project(tmp_path, "\n[agents.agy]\n"))
    ladder = [
        Rung(agent="agy", model="gemini-4-hydrogen", effort="low"),
        Rung(agent="agy", model="claude-sonnet-5-5", effort="low"),
    ]
    implementer = settings.roles.implementer.model_copy(update={"ladder": ladder})
    settings = settings.model_copy(
        update={"roles": settings.roles.model_copy(update={"implementer": implementer})}
    )
    pool = AgentPool(AgentRegistry().create, SubprocessRunner(), settings, clock)
    events = EventLog(connection, clock)
    quotas = QuotaStore(connection)
    quotas.block(_GEMINI, clock.now() + timedelta(days=3), "quota", clock.now())
    reconciler = build_reconciler(
        quotas=quotas, agents=pool, events=events, clock=clock, settings=settings
    )
    scopes = QuotaScopes(pool)
    task = seed_task(connection, clock)
    before = pick_rung(task, Role.IMPLEMENTER, settings)

    await reconciler.probe_after_turn(_GEMINI)

    assert quotas.block_for(_GEMINI) is not None
    after = pick_rung(task, Role.IMPLEMENTER, settings)
    assert after == before
    assert scopes.of(after) == _GEMINI


class _StubTurn:
    def __init__(self, last_message: str) -> None:
        self._last = last_message

    @property
    def pid(self) -> int:
        return 12345

    def signals(self):  # type: ignore[no-untyped-def]
        async def _gen():
            yield Message("hello")
            yield TurnEnded(self._last)

        return _gen()

    async def stop(self) -> None:
        return None


async def test_turn_monitor_reads_usage_once_after_turn_ended(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_both(gemini=0.8, claude=0.7))
    log = tmp_path / "argv.jsonl"
    record_invocations(monkeypatch, log)
    clock = FakeClock(_START)
    settings = load_settings(write_minimal_project(tmp_path, "\n[agents.agy]\n"))
    pool = AgentPool(AgentRegistry().create, SubprocessRunner(), settings, clock)
    quotas = QuotaStore(connection)
    events = EventLog(connection, clock)
    reconciler = build_reconciler(
        quotas=quotas, agents=pool, events=events, clock=clock, settings=settings
    )
    windows = ContextWindowStore(connection)
    runs = RunStore(connection, clock)
    fake_pane = "%fake-pane-1"
    task = await create_running_task(
        connection, clock, title="t", pane_id=fake_pane, role=Role.IMPLEMENTER
    )
    run = runs.start(
        task.id, Role.IMPLEMENTER, Rung(agent="agy", model="gemini-4-hydrogen", effort="low")
    )
    sessions = SessionManager(runs=runs, agents=pool, project_root=tmp_path, settings=settings)
    decorator = NoopPaneDecorator()

    monitor = TurnMonitor(
        sessions=sessions,
        runs=runs,
        windows=windows,
        quotas=reconciler,
        events=events,
        clock=clock,
        settings=settings,
        decorator=decorator,
        refresh_titles=lambda _task: __import__("asyncio").coroutine(lambda: None)(),  # type: ignore[arg-type]
        processes=TurnProcesses(runner=SubprocessRunner(), clock=clock, project_root=tmp_path),
    )

    async def _noop(_task: object) -> None:
        return None

    object.__setattr__(monitor, "_refresh_titles", _noop)
    turn_dir = tmp_path / "turn"
    turn_dir.mkdir(exist_ok=True)
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    agent = pool.get("agy")
    rung = Rung(agent="agy", model="gemini-4-hydrogen", effort="low")

    terminal = await monitor.run(
        _StubTurn("done"),  # type: ignore[arg-type]
        agent=agent,
        task=task,
        role=Role.IMPLEMENTER,
        rung=rung,
        run_id=run.id,
        turn_dir=turn_dir,
        run_dir=run_dir,
        report_submitted=lambda: False,
    )

    assert isinstance(terminal, TurnEnded)
    assert sorted(w.name for w in quotas.windows_for(_GEMINI)) == [
        f"{_GEMINI_GROUP} 5h",
        f"{_GEMINI_GROUP} 7d",
    ]
    assert sorted(w.name for w in quotas.windows_for(_CLAUDE)) == [
        f"{_CLAUDE_GROUP} 5h",
        f"{_CLAUDE_GROUP} 7d",
    ]
    reads = [line for line in log.read_text(encoding="utf-8").splitlines() if "usage" in line]
    assert len(reads) == 1
