"""Engine report and operator handoffs through the Antigravity CLI adapter."""

from __future__ import annotations

import asyncio
import json
import os
from typing import TYPE_CHECKING, cast

import pytest

from shikiru.agents.contracts import Rung, role_dir
from shikiru.agents.registry import AgentRegistry
from shikiru.bootstrap import build_engine
from shikiru.config.settings import AgentConfig
from shikiru.domain.commands import HandBack, Submit, TakeOver
from shikiru.domain.events import EventKind
from shikiru.domain.tasks import Role, Status
from shikiru.paths import run_dir
from shikiru.plugins.agents.agy.agent import create as create_agy
from shikiru.store.commands import CommandQueue, CommandStatus
from shikiru.store.database import Database
from shikiru.store.events import EventLog
from shikiru.store.runs import RunStore
from shikiru.store.tasks import TaskStore
from shikiru.tmux.session import SessionView
from tests.integration.fake_agy import ARGV_LOG_ENV, ENGINE_MODE_ENV, install_fake_engine_agy
from tests.support.clock import FakeClock
from tests.support.engine import build_tmux, engine_settings, wait_for_command
from tests.support.factories import CPU_UNCAPPED_PCT, TASK_CREATED_AT
from tests.support.flow import init_project_repo
from tests.support.waiting import stop_engine, wait_until_advancing

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.config.settings import Settings
    from shikiru.domain.commands import Command
    from shikiru.store.commands import CommandOutcome
    from tests.support.tmux import TmuxServer

_MODEL = "gemini-4-hydrogen"
_EFFORT = "low"
_LEADER_SESSION = "00000000-0000-7000-9000-000000000101"
_IMPLEMENTER_SESSION = "00000000-0000-7000-9000-000000000102"
_WAIT_SECONDS = 30


def _settings() -> Settings:
    settings = engine_settings(max_cpu_pct=CPU_UNCAPPED_PCT, max_parallel=1)
    rung = Rung(agent="agy", model=_MODEL, effort=_EFFORT)
    roles = settings.roles.model_copy(
        update={
            "leader": settings.roles.leader.model_copy(update={"ladder": [rung]}),
            "implementer": settings.roles.implementer.model_copy(update={"ladder": [rung]}),
            "helper": settings.roles.helper.model_copy(update={"ladder": [rung]}),
        }
    )
    orchestration = settings.orchestration.model_copy(
        update={"report_grace_seconds": 0, "shutdown_seconds": 2}
    )
    return settings.model_copy(
        update={
            "roles": roles,
            "agents": {"agy": AgentConfig()},
            "orchestration": orchestration,
        }
    )


def _read_log(path: Path) -> list[dict[str, object]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def _command(command: Command, queue: CommandQueue, clock: FakeClock) -> CommandOutcome:
    queued = queue.append(command)
    return await wait_for_command(queued, queue, clock)


def _argv(row: dict[str, object]) -> list[str]:
    value = row.get("argv")
    assert isinstance(value, list)
    parts = cast("list[object]", value)
    assert all(isinstance(part, str) for part in parts)
    return cast("list[str]", value)


def _assert_completed_flow(
    tmp_path: Path,
    task_id: str,
    invocation_log: Path,
    runs: RunStore,
    events: EventLog,
) -> None:
    log = _read_log(invocation_log)
    leader_turns = [
        row
        for row in log
        if row.get("kind") == "headless" and row.get("role") == "leader" and "argv" in row
    ]
    assert len(leader_turns) == 3
    leader_argv = [_argv(row) for row in leader_turns]
    assert "--conversation" not in leader_argv[0]
    assert all(
        argv[argv.index("--conversation") + 1] == _LEADER_SESSION for argv in leader_argv[1:]
    )
    implementer_turns = [
        row
        for row in log
        if row.get("kind") == "headless" and row.get("role") == "implementer" and "argv" in row
    ]
    assert len(implementer_turns) == 1
    assert "--conversation" not in _argv(implementer_turns[0])

    leader_view = role_dir(run_dir(tmp_path, task_id), Role.LEADER.value) / "view.jsonl"
    starts = [
        json.loads(line)["session_id"]
        for line in leader_view.read_text(encoding="utf-8").splitlines()
        if json.loads(line).get("signal") == "SessionStarted"
    ]
    assert starts == [_LEADER_SESSION, _LEADER_SESSION, _LEADER_SESSION]

    task_run_dir = run_dir(tmp_path, task_id)
    reports = list(task_run_dir.joinpath("turns").glob("*/report.json"))
    report_kinds = {report_path.parent / "report.kind" for report_path in reports}
    report_turns_by_kind = {
        "triage": Role.LEADER.value,
        "implementation": Role.IMPLEMENTER.value,
        "verdict": Role.LEADER.value,
    }
    report_turns = {
        (
            report_turns_by_kind[(report_path.parent / "report.kind").read_text().strip()],
            report_path.parent.name,
        )
        for report_path in reports
    }
    stopped_turns = {
        (str(row["role"]), str(row["turn"]))
        for row in log
        if row.get("event") == "terminated"
        and row.get("kind") == "headless"
        and row.get("turn") is not None
    }
    assert len(reports) == 3
    assert {path.read_text().strip() for path in report_kinds} == set(report_turns_by_kind)
    assert report_turns <= stopped_turns
    leader_runs = [run for run in runs.for_task(task_id) if run.role is Role.LEADER]
    implementer_runs = [run for run in runs.for_task(task_id) if run.role is Role.IMPLEMENTER]
    assert len(leader_runs) == len(implementer_runs) == 1
    assert leader_runs[0].session_id == _LEADER_SESSION
    assert implementer_runs[0].session_id == _IMPLEMENTER_SESSION
    assert not any(
        event.kind is EventKind.TURN_FAILED for event in events.since(0, task_id=task_id)
    )


@pytest.mark.asyncio
async def test_default_flow_report_stop_and_takeover_handback_keep_agy_session(
    tmp_path: Path,
    tmux_server: TmuxServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await init_project_repo(tmp_path)
    session_ids = {"leader": _LEADER_SESSION, "implementer": _IMPLEMENTER_SESSION}
    invocation_log = tmp_path / "agy-invocations.jsonl"
    install_fake_engine_agy(
        tmp_path,
        monkeypatch,
        log=invocation_log,
        hold_first_role="leader",
        session_ids=session_ids,
    )
    for name, value in (
        ("PATH", os.environ["PATH"]),
        (ARGV_LOG_ENV, str(invocation_log)),
        (ENGINE_MODE_ENV, "1"),
    ):
        monkeypatch.setitem(tmux_server.env, name, value)
        await tmux_server.run("set-environment", "-g", name, value)
    clock = FakeClock(TASK_CREATED_AT)
    settings = _settings()
    tmux = build_tmux(tmux_server)
    await SessionView(tmux).ensure("test", tmp_path, home_command=("/bin/sh",))
    registry = AgentRegistry()
    registry.register("agy", create_agy)
    engine = build_engine(tmp_path, settings, clock=clock, tmux=tmux, registry=registry)
    connection = Database(tmp_path / ".shikiru" / "state.db").connect_and_migrate()
    tasks = TaskStore(connection, clock)
    runs = RunStore(connection, clock)
    events = EventLog(connection, clock)
    queue = CommandQueue(connection, clock)
    engine_task = asyncio.create_task(engine.run())
    try:
        submitted = await _command(
            Submit(title="Resumed review", request="Complete the requested change"),
            queue,
            clock,
        )
        assert submitted.status is CommandStatus.DONE
        assert submitted.result is not None
        task_id = str(submitted.result["task_id"])

        async def leader_session_started() -> bool:
            run = runs.get_live(task_id, Role.LEADER)
            return run is not None and run.session_id == _LEADER_SESSION

        await wait_until_advancing(clock, leader_session_started, _WAIT_SECONDS, step_seconds=0.25)
        original_run = runs.get_live(task_id, Role.LEADER)
        assert original_run is not None

        takeover = await _command(TakeOver(task_id=task_id, role=Role.LEADER), queue, clock)
        assert takeover.status is CommandStatus.DONE
        owned = runs.get_taken_over(task_id, Role.LEADER)
        assert owned is not None
        assert (owned.id, owned.session_id) == (original_run.id, _LEADER_SESSION)

        async def interactive_process_started() -> bool:
            return any(
                row.get("kind") == "interactive"
                and row.get("role") == Role.LEADER.value
                and _LEADER_SESSION in _argv(row)
                for row in _read_log(invocation_log)
            )

        await wait_until_advancing(
            clock, interactive_process_started, _WAIT_SECONDS, step_seconds=0.25
        )

        handback = await _command(HandBack(task_id=task_id, role=Role.LEADER), queue, clock)
        assert handback.status is CommandStatus.DONE

        async def task_integrated() -> bool:
            task = tasks.get(task_id)
            return task is not None and task.status is Status.DONE

        await wait_until_advancing(clock, task_integrated, _WAIT_SECONDS, step_seconds=0.25)

        _assert_completed_flow(tmp_path, task_id, invocation_log, runs, events)
    finally:
        await stop_engine(engine_task, clock)
        connection.close()
