"""Resumed Antigravity CLI turns through the real streaming turn and a fake executable."""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import (
    AgentContext,
    FailureKind,
    Rung,
    SessionStarted,
    ToolStarted,
    TurnEnded,
    TurnFailed,
    TurnSpec,
)
from shikiru.operator.probe import REPORT_COMMAND
from shikiru.plugins.agents.agy.agent import AgyAgent, create
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import (
    hold_stream_open,
    install_fake_agy,
    install_fake_stream,
    record_invocations,
)
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from collections.abc import Sequence

    from shikiru.agents.contracts import AgentSignal

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "agy"
_RESUME_STREAM = (_FIXTURES / "turn_resume.jsonl").read_text(encoding="utf-8")
_CONVERSATION_ID = "00000000-0000-7000-9000-000000000001"
_OTHER_CONVERSATION_ID = "00000000-0000-7000-9000-0000000000aa"
_MODEL = "gemini-4-hydrogen"
_EFFORT = "low"
_COMPACT_OVERRIDE = "80%"
_ROLE = "implementer"
_HELD_SECONDS = 60.0


def _spec(tmp_path: Path, session_id: str | None, turn: str = "02") -> TurnSpec:
    repo = tmp_path / "repo"
    run_dir = tmp_path / "run"
    turn_dir = run_dir / "turns" / turn
    for directory in (repo, turn_dir):
        directory.mkdir(parents=True, exist_ok=True)
    return TurnSpec(
        rung=Rung(agent="agy", model=_MODEL, effort=_EFFORT),
        role=_ROLE,
        prompt="review the change",
        cwd=repo,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={},
        session_id=session_id,
        usage=None,
    )


def _resumed_spec(tmp_path: Path, session_id: str) -> TurnSpec:
    return _spec(tmp_path, session_id)


def _agent() -> AgyAgent:
    return create(AgentContext(options={}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO)))


async def _signals(spec: TurnSpec) -> Sequence[AgentSignal]:
    turn = await _agent().start_turn(spec)
    return [signal async for signal in turn.signals()]


def _report_stream() -> str:
    report_path = "/work/contract-report-input.json"
    records = [
        {"event": "init", "conversation_id": _CONVERSATION_ID, "init": {"model": _MODEL}},
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"parameters": {"CommandLine": f"{REPORT_COMMAND} {report_path}"}},
            },
        },
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"output": "Command exited with code 0.\n\nCommand output:\naccepted"},
            },
        },
    ]
    return "".join(json.dumps(record) + "\n" for record in records)


async def _stop_after_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[AgentSignal]:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=_report_stream())
    hold_stream_open(monkeypatch, _HELD_SECONDS)
    turn = await _agent().start_turn(_spec(tmp_path, None, "01"))
    signals: list[AgentSignal] = []
    async for signal in turn.signals():
        signals.append(signal)
        if isinstance(signal, ToolStarted) and REPORT_COMMAND in signal.invocation:
            await turn.stop()
    return signals


@pytest.mark.asyncio
async def test_a_resumed_turn_starts_its_requested_session_and_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=_RESUME_STREAM)

    signals = await _signals(_resumed_spec(tmp_path, _CONVERSATION_ID))

    assert signals[0] == SessionStarted(_CONVERSATION_ID)
    assert signals[-1] == TurnEnded("Resumed.\n")


@pytest.mark.asyncio
async def test_a_resumed_turn_that_starts_another_session_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=_RESUME_STREAM)

    signals = await _signals(_resumed_spec(tmp_path, _OTHER_CONVERSATION_ID))

    assert not any(isinstance(signal, SessionStarted) for signal in signals)
    assert isinstance(signals[-1], TurnFailed)
    assert signals[-1].kind is FailureKind.UNKNOWN
    assert "resumed turn emitted a different session id" in signals[-1].message


@pytest.mark.asyncio
async def test_a_resumed_turn_passes_the_conversation_model_effort_and_compaction_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=_RESUME_STREAM)
    log = tmp_path / "invocations.jsonl"
    record_invocations(monkeypatch, log)

    await _signals(_resumed_spec(tmp_path, _CONVERSATION_ID))

    invocation = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    argv = invocation["argv"]
    model_flag = argv.index("--model")
    assert argv[model_flag : model_flag + 4] == ["--model", _MODEL, "--effort", _EFFORT]
    assert argv[argv.index("--conversation") + 1] == _CONVERSATION_ID
    assert invocation["compact"] == _COMPACT_OVERRIDE


@pytest.mark.asyncio
async def test_a_report_triggered_stop_leaves_the_session_resumable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = await _stop_after_report(tmp_path, monkeypatch)
    assert signals[0] == SessionStarted(_CONVERSATION_ID)
    assert not any(isinstance(signal, TurnFailed) for signal in signals)

    hold_stream_open(monkeypatch, 0.0)
    install_fake_stream(monkeypatch, stream=_RESUME_STREAM)
    log = tmp_path / "invocations.jsonl"
    record_invocations(monkeypatch, log)
    resumed = await _signals(_resumed_spec(tmp_path, _CONVERSATION_ID))

    assert resumed[0] == SessionStarted(_CONVERSATION_ID)
    assert resumed[-1] == TurnEnded("Resumed.\n")
    resumed_argv = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])["argv"]
    assert resumed_argv[resumed_argv.index("--conversation") + 1] == _CONVERSATION_ID


@pytest.mark.asyncio
async def test_a_takeover_hands_the_same_session_back_to_the_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals = await _stop_after_report(tmp_path, monkeypatch)
    session_id = next(signal.session_id for signal in signals if isinstance(signal, SessionStarted))
    rung = Rung(agent="agy", model=_MODEL, effort=_EFFORT)

    takeover = _agent().interactive_command(session_id, tmp_path / "run", rung)

    assert takeover[takeover.index("--conversation") + 1] == session_id
    hold_stream_open(monkeypatch, 0.0)
    install_fake_stream(monkeypatch, stream=_RESUME_STREAM)
    handback = await _signals(_resumed_spec(tmp_path, session_id))
    assert handback[0] == SessionStarted(session_id)
    assert handback[-1] == TurnEnded("Resumed.\n")


@pytest.mark.asyncio
async def test_a_malformed_init_does_not_consume_the_first_valid_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    malformed_init = json.dumps({"event": "init", "init": {"model": _MODEL}}) + "\n"
    install_fake_stream(monkeypatch, stream=malformed_init + _RESUME_STREAM)

    signals = await _signals(_resumed_spec(tmp_path, _CONVERSATION_ID))

    assert signals[0] == SessionStarted(_CONVERSATION_ID)
    assert isinstance(signals[-1], TurnFailed)
    assert "malformed" in signals[-1].message
