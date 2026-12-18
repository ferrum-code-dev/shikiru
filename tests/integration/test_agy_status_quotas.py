"""Agy status aggregates all scopes and post-turn saves windows without changing blocks."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import (
    QUOTA_WINDOW_FIVE_HOUR,
    QUOTA_WINDOW_SEVEN_DAY,
    AgentContext,
    AgentSignal,
    EvidenceFault,
    EvidenceRecovered,
    FailureKind,
    QuotaReported,
    QuotaWindow,
    Rung,
    TurnEnded,
    TurnFailed,
    TurnSpec,
)
from shikiru.agents.registry import AgentRegistry
from shikiru.config.loader import load_settings
from shikiru.domain.events import EventKind
from shikiru.domain.tasks import Role
from shikiru.engine.agents import AgentPool
from shikiru.engine.monitor import TurnMonitor
from shikiru.engine.quota_scopes import QuotaScopes
from shikiru.engine.sessions import SessionManager
from shikiru.engine.turn_processes import TurnProcesses
from shikiru.operator.queries import OperatorQueries
from shikiru.plugins.agents.agy.agent import create
from shikiru.process import SubprocessRunner
from shikiru.store.context_windows import ContextWindowStore
from shikiru.store.events import EventLog
from shikiru.store.quotas import QuotaStore, fetch_quotas, fetch_quotas_for_agent
from shikiru.store.runs import RunStore
from tests.integration.fake_agy import (
    install_fake_agy,
    install_fake_stream,
    install_fake_usage,
    record_invocations,
)
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.engine import NoopPaneDecorator, build_reconciler, create_running_task

if TYPE_CHECKING:
    from pathlib import Path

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
    connection: Connection, reader: StateReader, tmp_path: Path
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
    assert {(window.name, window.scope) for window in quotas["agy"]} == {
        (f"{_GEMINI_GROUP} 5h", _GEMINI),
        (f"{_GEMINI_GROUP} 7d", _GEMINI),
        (f"{_CLAUDE_GROUP} 5h", _CLAUDE),
        (f"{_CLAUDE_GROUP} 7d", _CLAUDE),
        ("agent-wide 7d", None),
    }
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

    queries = _queries_for(reader, clock, tmp_path)
    _, status_quotas = queries.usage_and_quotas()
    assert sorted(w.name for w in status_quotas["agy"]) == names
    assert sorted(w.name for w in queries.status().quotas["agy"]) == names


def _window(name: str, used: float, observed: datetime) -> QuotaWindow:
    return QuotaWindow(name=name, used_pct=used, resets_at=None, observed_at=observed)


def _queries_for(reader: StateReader, clock: FakeClock, tmp: Path) -> OperatorQueries:
    return OperatorQueries(
        reader,
        project="demo",
        project_root=tmp,
        engine_up=lambda: False,
        max_parallel=2,
        pr_check_max_attempts=3,
        clock=clock,
    )


def run_turn(error: str | None = None) -> str:
    session = "00000000-0000-7000-9000-0000000000c1"
    result = {
        "conversation_id": session,
        "status": "ERROR" if error else "SUCCESS",
        "response": "done",
    }
    if error:
        result["error"] = error
    return "".join(
        json.dumps(item) + "\n"
        for item in (
            {"event": "init", "conversation_id": session, "init": {"model": "gemini-4-hydrogen"}},
            {"event": "result", "result": result},
        )
    )


async def collect_turn(
    tmp_path: Path, clock: FakeClock, monkeypatch: pytest.MonkeyPatch, error: str | None = None
) -> list[AgentSignal]:
    install_fake_stream(monkeypatch, stream=run_turn(error))
    turn_dir = tmp_path / "run" / "turn"
    turn_dir.mkdir(parents=True, exist_ok=True)
    spec = TurnSpec(
        rung=Rung(agent="agy", model="gemini-4-hydrogen", effort="low"),
        role="implementer",
        prompt="test",
        cwd=tmp_path,
        run_dir=turn_dir.parent,
        turn_dir=turn_dir,
        add_dirs=(),
        env={},
        session_id=None,
        usage=None,
        context_window=1000000,
    )
    agent = create(AgentContext(options={}, runner=SubprocessRunner(), clock=clock))
    turn = await agent.start_turn(spec)
    return [signal async for signal in turn.signals()]


async def test_after_normal_turn_status_lists_both_groups(
    connection: Connection, reader: StateReader, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_usage(monkeypatch, stdout=_both(gemini=0.9, claude=0.85))
    log = tmp_path / "argv.jsonl"
    record_invocations(monkeypatch, log)
    clock = FakeClock(_START)
    reconciler, _, _ = _reconciler(connection, clock, tmp_path)
    signals = await collect_turn(tmp_path, clock, monkeypatch)
    assert isinstance(signals[-1], TurnEnded)
    assert isinstance(signals[-2], EvidenceRecovered)
    assert isinstance(signals[-3], QuotaReported)
    reconciler.observe("agy", signals[-3].windows)
    assert len(QuotaStore(connection).windows_for(_GEMINI)) == 2
    assert len(QuotaStore(connection).windows_for(_CLAUDE)) == 2
    assert len(_queries_for(reader, clock, tmp_path).status().quotas["agy"]) == 4
    assert sum('"usage"' in line for line in log.read_text().splitlines()) == 1


@pytest.mark.parametrize(("usage", "exit_code"), [("", 1), ("not json", 0)])
async def test_usage_fault_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, usage: str, exit_code: int
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    clock = FakeClock(_START)
    install_fake_usage(monkeypatch, stdout=usage, exit_code=exit_code)
    signals = await collect_turn(tmp_path, clock, monkeypatch)
    assert isinstance(signals[-2], EvidenceFault)
    assert isinstance(signals[-1], TurnEnded)
    install_fake_usage(monkeypatch, stdout=_both(gemini=0.8, claude=0.7))
    signals = await collect_turn(tmp_path, clock, monkeypatch)
    assert isinstance(signals[-2], EvidenceRecovered)
    assert isinstance(signals[-1], TurnEnded)


async def test_non_quota_failure_does_not_read_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    log = tmp_path / "argv.jsonl"
    record_invocations(monkeypatch, log)
    signals = await collect_turn(tmp_path, FakeClock(_START), monkeypatch, "authentication failed")
    assert isinstance(signals[-1], TurnFailed)
    assert signals[-1].kind is not FailureKind.QUOTA
    assert not any('"usage"' in line for line in log.read_text().splitlines())


async def test_monitor_records_usage_fault_then_recovers_and_stores_windows(
    connection: Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=run_turn())
    install_fake_usage(monkeypatch, stdout="malformed")
    clock = FakeClock(_START)
    settings = load_settings(write_minimal_project(tmp_path, "\n[agents.agy]\n"))
    runner = SubprocessRunner()
    pool = AgentPool(AgentRegistry().create, runner, settings, clock)
    quotas = QuotaStore(connection)
    events = EventLog(connection, clock)
    reconciler = build_reconciler(
        quotas=quotas, agents=pool, events=events, clock=clock, settings=settings
    )
    runs = RunStore(connection, clock)
    task = await create_running_task(
        connection, clock, title="quota evidence", pane_id="%fake", role=Role.IMPLEMENTER
    )
    rung = Rung(agent="agy", model="gemini-4-hydrogen", effort="low")
    run = runs.start(task.id, Role.IMPLEMENTER, rung)
    sessions = SessionManager(runs=runs, agents=pool, project_root=tmp_path, settings=settings)

    async def refresh_titles(_task: object) -> None:
        return None

    monitor = TurnMonitor(
        sessions=sessions,
        runs=runs,
        windows=ContextWindowStore(connection),
        quotas=reconciler,
        events=events,
        clock=clock,
        settings=settings,
        decorator=NoopPaneDecorator(),
        refresh_titles=refresh_titles,
        processes=TurnProcesses(runner=runner, clock=clock, project_root=tmp_path),
    )
    turn_dir = tmp_path / "turn"
    run_dir = tmp_path / "run"
    turn_dir.mkdir()
    run_dir.mkdir()
    agent = pool.get("agy")
    spec = TurnSpec(
        rung=rung,
        role="implementer",
        prompt="test",
        cwd=tmp_path,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={},
        session_id=None,
        usage=None,
        context_window=1000000,
    )

    async def execute() -> object:
        turn = await agent.start_turn(spec)
        return await monitor.run(
            turn,
            agent=agent,
            task=task,
            role=Role.IMPLEMENTER,
            rung=rung,
            run_id=run.id,
            turn_dir=turn_dir,
            run_dir=run_dir,
            report_submitted=lambda: False,
        )

    assert isinstance(await execute(), TurnEnded)
    faults = events.since(0, kinds=[EventKind.ENGINE_FAULT])
    assert len(faults) == 1
    assert "quota usage" in str(faults[0].data)
    install_fake_usage(monkeypatch, stdout=_both(gemini=0.8, claude=0.7))
    assert isinstance(await execute(), TurnEnded)
    assert len(events.since(0, kinds=[EventKind.ENGINE_RECOVERED])) == 1
    assert len(quotas.windows_for(_GEMINI)) == 2
    assert len(quotas.windows_for(_CLAUDE)) == 2
