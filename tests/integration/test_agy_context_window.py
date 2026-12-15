"""Antigravity CLI context occupancy: the window from `agy acp`, the share from the transcript."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

import psutil
import pytest

from shikiru.agents.contracts import (
    AgentContext,
    ContextWindowReported,
    EvidenceFault,
    EvidenceRecovered,
    Rung,
    TurnEnded,
    TurnSpec,
    Usage,
    UsageReported,
)
from shikiru.plugins.agents.agy import window as window_module
from shikiru.plugins.agents.agy.agent import create
from shikiru.plugins.agents.agy.transcript import transcript_path
from shikiru.plugins.agents.agy.window import CONTEXT_WINDOW_SCOPE
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import (
    install_fake_acp,
    install_fake_agy,
    install_fake_stream,
    record_invocations,
)
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from shikiru.agents.contracts import AgentSignal

_CONVERSATION_ID = "00000000-0000-7000-9000-0000000000c2"
_MODEL = "claude-sonnet-5-5"
_EFFORT = "low"
_MODEL_ID = "claude-sonnet-5-5-low"
_WINDOW = 1_000_000
_PROMPT = "review the change"
_ACP_INVOCATION = ["acp"]
_ACP_STARTED = "started"
_SET_MODEL = "set-model"
_EARLIER_CALL = (9795, 0, 113)
_TURN_CALL = (2194, 7756, 54)
_TURN_SHARE_PCT = (2194 + 7756 + 54) / _WINDOW * 100
_CUMULATIVE_SHARE_PCT = (9795 + 113 + 2194 + 7756 + 54) / _WINDOW * 100
_LOOKUP_PREFIX = "context window lookup failed"
_SHORT_TIMEOUT_SECONDS = 1.0


def _stream(text: str = "Done.\n") -> str:
    usage = {
        "input_tokens": _TURN_CALL[0],
        "output_tokens": _TURN_CALL[2],
        "thinking_tokens": 0,
        "cache_read_tokens": _TURN_CALL[1],
        "total_tokens": sum(_TURN_CALL),
    }
    step = {
        "conversation_id": _CONVERSATION_ID,
        "step_index": 1,
        "state": "DONE",
        "step_type": "agent_response",
        "text_delta": text,
        "usage": usage,
    }
    records: list[dict[str, Any]] = [
        {"event": "init", "conversation_id": _CONVERSATION_ID, "init": {"model": _MODEL}},
        {"event": "step_update", "step_update": step},
        {
            "event": "result",
            "result": {"conversation_id": _CONVERSATION_ID, "status": "SUCCESS", "response": text},
        },
    ]
    return "".join(json.dumps(record) + "\n" for record in records)


def _planner(input_tokens: int, cache_read_tokens: int, output_tokens: int) -> dict[str, object]:
    return {
        "step_index": 1,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "model": _MODEL,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "cache_write_tokens": 0,
    }


def _append_calls(home: Path, *calls: tuple[int, int, int]) -> None:
    path = transcript_path(home, _CONVERSATION_ID)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as transcript:
        for call in calls:
            transcript.write(json.dumps(_planner(*call)) + "\n")


def _spec(
    tmp_path: Path,
    *,
    rung: Rung | None = None,
    session_id: str | None = None,
    context_window: int | None = None,
) -> TurnSpec:
    repo = tmp_path / "repo"
    run_dir = tmp_path / "run"
    turn_dir = run_dir / "turns" / "01"
    for directory in (repo, turn_dir):
        directory.mkdir(parents=True, exist_ok=True)
    return TurnSpec(
        rung=rung or Rung(agent="agy", model=_MODEL, effort=_EFFORT),
        role="implementer",
        prompt=_PROMPT,
        cwd=repo,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={},
        session_id=session_id,
        usage=None,
        context_window=context_window,
    )


def _invocations(log: Path) -> list[dict[str, Any]]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _acp_events(log: Path, event: str) -> list[dict[str, Any]]:
    return [record for record in _invocations(log) if record.get("event") == event]


def _model_ids_set(log: Path) -> list[object]:
    return [record["modelId"] for record in _acp_events(log, _SET_MODEL)]


def _acp_runs(log: Path) -> list[dict[str, Any]]:
    return [record for record in _invocations(log) if record.get("argv") == _ACP_INVOCATION]


def _usage_of(signals: Sequence[AgentSignal]) -> Usage:
    return next(signal.usage for signal in signals if isinstance(signal, UsageReported))


async def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    spec: TurnSpec,
    *,
    acp_mode: str = "ok",
    earlier_calls: Sequence[tuple[int, int, int]] = (),
    transcript_calls: Sequence[tuple[int, int, int]] = (),
) -> tuple[list[AgentSignal], Path, Path]:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_acp(monkeypatch, mode=acp_mode, size=_WINDOW)
    install_fake_stream(monkeypatch, stream=_stream())
    log = tmp_path / "invocations.jsonl"
    record_invocations(monkeypatch, log)
    home = tmp_path / "agy-home"
    if earlier_calls:
        _append_calls(home, *earlier_calls)
    agent = create(AgentContext(options={}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO)))
    turn = await agent.start_turn(spec)
    if transcript_calls:
        _append_calls(home, *transcript_calls)
    signals = [signal async for signal in turn.signals()]
    return signals, log, home


@pytest.mark.asyncio
async def test_the_first_turn_on_a_model_reports_its_window_and_its_last_calls_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals, log, _ = await _run(
        tmp_path,
        monkeypatch,
        _spec(tmp_path, session_id=_CONVERSATION_ID),
        earlier_calls=[_EARLIER_CALL],
        transcript_calls=[_TURN_CALL],
    )

    assert signals.index(ContextWindowReported(_WINDOW)) < signals.index(TurnEnded("Done.\n"))
    assert EvidenceRecovered(scope=CONTEXT_WINDOW_SCOPE) in signals
    assert _model_ids_set(log) == [_MODEL_ID]
    assert _usage_of(signals).context_used_pct == pytest.approx(_TURN_SHARE_PCT)
    assert _usage_of(signals).context_used_pct != pytest.approx(_CUMULATIVE_SHARE_PCT)
    assert not any(
        isinstance(signal, EvidenceFault) and signal.scope == CONTEXT_WINDOW_SCOPE
        for signal in signals
    )


@pytest.mark.asyncio
async def test_the_lookup_leaves_no_session_or_process_behind(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, log, home = await _run(tmp_path, monkeypatch, _spec(tmp_path))

    started = _acp_events(log, _ACP_STARTED)
    assert len(started) == 1
    assert not psutil.pid_exists(cast("int", started[0]["pid"]))
    assert list((home / "conversations").iterdir()) == []
    assert [entry.name for entry in (home / "brain").iterdir()] == []


@pytest.mark.asyncio
async def test_a_stored_window_is_used_without_a_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals, log, _ = await _run(
        tmp_path,
        monkeypatch,
        _spec(tmp_path, session_id=_CONVERSATION_ID, context_window=_WINDOW),
        earlier_calls=[_EARLIER_CALL],
        transcript_calls=[_TURN_CALL],
    )

    assert _acp_runs(log) == []
    assert not any(isinstance(signal, ContextWindowReported) for signal in signals)
    assert EvidenceRecovered(scope=CONTEXT_WINDOW_SCOPE) in signals
    assert _usage_of(signals).context_used_pct == pytest.approx(_TURN_SHARE_PCT)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "effort", "looked_up_as"),
    [
        pytest.param(_MODEL, _EFFORT, _MODEL_ID, id="effort-suffix"),
        pytest.param(_MODEL, None, _MODEL, id="bare-model-without-effort"),
        pytest.param("default", None, None, id="runtime-default-is-not-looked-up"),
    ],
)
async def test_the_window_is_looked_up_for_the_model_the_rung_names(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    model: str,
    effort: str | None,
    looked_up_as: str | None,
) -> None:
    signals, log, _ = await _run(
        tmp_path,
        monkeypatch,
        _spec(tmp_path, rung=Rung(agent="agy", model=model, effort=effort)),
    )

    if looked_up_as is None:
        assert _acp_runs(log) == []
        assert _usage_of(signals).context_used_pct is None
    else:
        assert _model_ids_set(log) == [looked_up_as]
        assert ContextWindowReported(_WINDOW) in signals


@pytest.mark.asyncio
async def test_a_refused_model_switch_leaves_the_window_unknown_and_the_turn_completes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals, _, home = await _run(
        tmp_path,
        monkeypatch,
        _spec(tmp_path, session_id=_CONVERSATION_ID),
        acp_mode="reject_model",
        earlier_calls=[_EARLIER_CALL],
        transcript_calls=[_TURN_CALL],
    )

    assert not any(isinstance(signal, ContextWindowReported) for signal in signals)
    faults = [
        signal
        for signal in signals
        if isinstance(signal, EvidenceFault) and signal.scope == CONTEXT_WINDOW_SCOPE
    ]
    assert len(faults) == 1
    assert faults[0].message.startswith(_LOOKUP_PREFIX)
    assert faults[0].scope == CONTEXT_WINDOW_SCOPE
    assert "Unknown model ID" in faults[0].message
    assert signals[-1] == TurnEnded("Done.\n")
    assert _usage_of(signals).context_used_pct is None
    assert list((home / "conversations").iterdir()) == []


@pytest.mark.asyncio
async def test_a_lookup_that_never_answers_is_stopped_and_its_session_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(window_module, "CONTEXT_WINDOW_TIMEOUT_SECONDS", _SHORT_TIMEOUT_SECONDS)
    signals, log, home = await _run(tmp_path, monkeypatch, _spec(tmp_path), acp_mode="hang")

    faults = [
        signal
        for signal in signals
        if isinstance(signal, EvidenceFault) and signal.scope == CONTEXT_WINDOW_SCOPE
    ]
    assert len(faults) == 1
    assert faults[0].message.startswith(_LOOKUP_PREFIX)
    assert faults[0].scope == CONTEXT_WINDOW_SCOPE
    assert signals[-1] == TurnEnded("Done.\n")
    started = _acp_events(log, _ACP_STARTED)
    assert not psutil.pid_exists(cast("int", started[0]["pid"]))
    assert list((home / "conversations").iterdir()) == []
    assert [entry.name for entry in (home / "brain").iterdir()] == []


@pytest.mark.asyncio
async def test_a_turn_without_a_transcript_reports_the_window_but_no_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals, _, _ = await _run(tmp_path, monkeypatch, _spec(tmp_path))

    assert ContextWindowReported(_WINDOW) in signals
    assert EvidenceRecovered(scope=CONTEXT_WINDOW_SCOPE) in signals
    assert _usage_of(signals).context_used_pct is None
