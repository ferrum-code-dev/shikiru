"""A Claude implementer turn stopped by the engine after its report keeps the usage it reported."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from shikiru.domain.events import EventKind
from shikiru.domain.tasks import Mode, Role, Step
from shikiru.plugins.agents.claude.agent import create as create_claude_agent
from tests.support.engine import build_registry
from tests.support.flow import build_flow, build_flow_task, flow_settings, init_project_repo
from tests.support.waiting import finish_within

if TYPE_CHECKING:
    import pytest

    from shikiru.config.settings import Settings
    from shikiru.domain.runs import Run
    from shikiru.domain.tasks import Task
    from tests.support.engine import EngineEnv
    from tests.support.flow import FlowEnv

_FLOW_TIMEOUT_SECONDS = 60
_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "claude"
_STOPPED_TURN = _FIXTURES / "turn_report_stop_live_redacted.jsonl"
_FAKE_CLAUDE = Path(__file__).parents[1] / "support" / "fake_report_stop_claude.py"
_STOPPED_TURN_ENV = "SHIKIRU_TEST_CLAUDE_STOPPED_TURN"
_PID_FILE_ENV = "SHIKIRU_TEST_CLAUDE_PID_FILE"
_STOPPED_TOKENS = (260, 1242, 19_695_420, 239_017)


def _settings() -> Settings:
    settings = flow_settings()
    orchestration = settings.orchestration.model_copy(update={"report_grace_seconds": 0})
    return settings.model_copy(update={"orchestration": orchestration})


def _install_fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    cli_dir = tmp_path / "bin"
    cli_dir.mkdir()
    cli = cli_dir / "claude"
    cli.write_text(
        f"#!{sys.executable}\n{_FAKE_CLAUDE.read_text(encoding='utf-8')}", encoding="utf-8"
    )
    cli.chmod(0o755)
    pid_file = tmp_path / "claude.pid"
    monkeypatch.setenv("PATH", f"{cli_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv(_STOPPED_TURN_ENV, str(_STOPPED_TURN))
    monkeypatch.setenv(_PID_FILE_ENV, str(pid_file))
    return pid_file


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _turns_started(flow_env: FlowEnv, task: Task, step: Step) -> int:
    started = flow_env.events.since(0, kinds=[EventKind.TURN_STARTED], task_id=task.id)
    return sum(event.data["step"] == step.value for event in started)


def _implementer_run(engine_env: EngineEnv, task_id: str) -> Run:
    [run] = [run for run in engine_env.runs.for_task(task_id) if run.role is Role.IMPLEMENTER]
    return run


async def test_a_report_stop_persists_the_stopped_turns_usage_and_completes_the_report(
    engine_env: EngineEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await init_project_repo(engine_env.project_root)
    task = await build_flow_task(engine_env, mode=Mode.IMPLEMENT)
    pid_file = _install_fake_claude(tmp_path, monkeypatch)
    registry = build_registry()
    registry.register("fake", create_claude_agent)
    flow_env = build_flow(engine_env, _settings(), registry=registry)

    await finish_within(flow_env.flow.run(task.id), timeout=_FLOW_TIMEOUT_SECONDS)

    final = engine_env.tasks.get(task.id)
    assert final is not None
    assert final.step is Step.INTEGRATE
    assert _turns_started(flow_env, task, Step.IMPLEMENT) == 1
    assert not _is_alive(int(pid_file.read_text(encoding="utf-8")))
    usage = _implementer_run(engine_env, task.id).usage
    assert (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    ) == _STOPPED_TOKENS
    assert usage.cost_usd is None
