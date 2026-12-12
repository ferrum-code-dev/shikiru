"""A Claude turn stopped after its accepted report keeps the usage its calls reported."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from shikiru.agents.contracts import (
    AgentContext,
    AgentSignal,
    Rung,
    SessionStarted,
    ToolFinished,
    TurnFailed,
    TurnSpec,
    UsageReported,
)
from shikiru.plugins.agents.claude.agent import create
from shikiru.process import SubprocessRunner
from tests.support.clock import FakeClock
from tests.support.factories import TASK_CREATED_AT
from tests.support.waiting import finish_within

if TYPE_CHECKING:
    import pytest

    from shikiru.agents.contracts import Turn

_FIXTURE = (
    Path(__file__).parents[1]
    / "fixtures"
    / "agents"
    / "claude"
    / "turn_report_stop_live_redacted.jsonl"
)
_MODEL = "claude-haiku-5-5"
_CONSUME_TIMEOUT_SECONDS = 30
_STOPPED_TOKENS = (260, 1242, 19_695_420, 239_017)


def _install_lingering_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lines = _FIXTURE.read_text(encoding="utf-8").splitlines()
    program = (
        f"#!{sys.executable}\n"
        "import signal\n"
        f"for line in {lines!r}:\n"
        "    print(line, flush=True)\n"
        "signal.pause()\n"
    )
    executable_dir = tmp_path / "bin"
    executable_dir.mkdir()
    executable = executable_dir / "claude"
    executable.write_text(program, encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{executable_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))


def _spec(tmp_path: Path) -> TurnSpec:
    run_dir = tmp_path / "run"
    turn_dir = tmp_path / "turn"
    run_dir.mkdir()
    turn_dir.mkdir()
    return TurnSpec(
        rung=Rung(agent="claude", model=_MODEL),
        role="implementer",
        prompt="submit the report",
        cwd=tmp_path,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={},
        session_id=None,
        usage=None,
    )


async def _consume_until_report_stop(turn: Turn) -> list[AgentSignal]:
    collected: list[AgentSignal] = []
    async for signal in turn.signals():
        collected.append(signal)
        if isinstance(signal, ToolFinished):
            await turn.stop()
    return collected


async def test_a_report_stop_keeps_the_usage_its_calls_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_lingering_claude(tmp_path, monkeypatch)
    agent = create(
        AgentContext(options={}, runner=SubprocessRunner(), clock=FakeClock(TASK_CREATED_AT))
    )
    turn = await agent.start_turn(_spec(tmp_path))

    signals = await finish_within(
        _consume_until_report_stop(turn), timeout=_CONSUME_TIMEOUT_SECONDS
    )

    assert isinstance(signals[0], SessionStarted)
    assert not any(isinstance(signal, TurnFailed) for signal in signals)
    [usage] = [signal.usage for signal in signals if isinstance(signal, UsageReported)]
    assert (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    ) == _STOPPED_TOKENS
    assert usage.cost_usd is None
