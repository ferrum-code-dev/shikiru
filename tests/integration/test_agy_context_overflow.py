"""Antigravity CLI context overflow: one native compaction, then at most one retry."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

import pytest

from shikiru.agents.contracts import (
    AgentContext,
    Compacted,
    FailureKind,
    Rung,
    TurnEnded,
    TurnFailed,
    TurnSpec,
    UsageReported,
)
from shikiru.agents.sdk.turn import TurnProcessResult
from shikiru.plugins.agents.agy.agent import AgyAgent, create
from shikiru.plugins.agents.agy.turn import AgyTurnSequence
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import (
    install_fake_agy,
    install_scripted_streams,
    record_invocations,
)
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from shikiru.agents.contracts import AgentSignal

_CONVERSATION_ID = "00000000-0000-7000-9000-0000000000c1"
_MODEL = "claude-sonnet-5-5"
_EFFORT = "low"
_PROMPT = "review the change"
_COMPACT_OVERRIDE = "80%"
_OVERFLOW_REASON = "context length exceeded for the current conversation"
_COMPACT_PROMPT = "/compact"
_TOKENS_OVERFLOW = (900, 25)
_TOKENS_COMPACTION = (1794, 436)
_TOKENS_RETRY = (300, 12)


def _lines(*records: dict[str, object]) -> str:
    return "".join(json.dumps(record) + "\n" for record in records)


def _init() -> dict[str, object]:
    return {"event": "init", "conversation_id": _CONVERSATION_ID, "init": {"model": _MODEL}}


def _step(
    step_type: str, state: str, usage: tuple[int, int] | None = None, **fields: object
) -> dict[str, object]:
    step: dict[str, object] = {
        "conversation_id": _CONVERSATION_ID,
        "step_index": 1,
        "state": state,
        "step_type": step_type,
        **fields,
    }
    if usage is not None:
        step["usage"] = {
            "input_tokens": usage[0],
            "output_tokens": usage[1],
            "thinking_tokens": 0,
            "cache_read_tokens": 0,
            "total_tokens": sum(usage),
        }
    return {"event": "step_update", "step_update": step}


def _result(status: str, **fields: object) -> dict[str, object]:
    return {
        "event": "result",
        "result": {"conversation_id": _CONVERSATION_ID, "status": status, **fields},
    }


def _overflow_stream() -> str:
    return _lines(
        _init(),
        _step("agent_response", "DONE", _TOKENS_OVERFLOW),
        _result("ERROR", response="", error=_OVERFLOW_REASON, usage=_usage(_TOKENS_OVERFLOW)),
    )


def _compacted_stream() -> str:
    return _lines(
        _init(),
        _step("checkpoint", "DONE", _TOKENS_COMPACTION),
        _result("SUCCESS", response="", usage=_usage(_TOKENS_COMPACTION)),
    )


def _uncompacted_stream() -> str:
    return _lines(_init(), _result("SUCCESS", response="", usage=_usage((0, 0))))


def _compaction_error_stream(reason: str) -> str:
    return _lines(_init(), _result("ERROR", response="", error=reason))


def _success_stream(text: str) -> str:
    return _lines(
        _init(),
        _step("agent_response", "DONE", _TOKENS_RETRY, text_delta=text),
        _result("SUCCESS", response=text, usage=_usage(_TOKENS_RETRY)),
    )


def _quota_stream() -> str:
    return _lines(
        _init(),
        _result("ERROR", response="", error="quota exhausted. Resets in 1h0m0s."),
    )


def _usage(tokens: tuple[int, int]) -> dict[str, int]:
    return {
        "input_tokens": tokens[0],
        "output_tokens": tokens[1],
        "thinking_tokens": 0,
        "cache_read_tokens": 0,
        "total_tokens": sum(tokens),
    }


def _spec(tmp_path: Path) -> TurnSpec:
    repo = tmp_path / "repo"
    run_dir = tmp_path / "run"
    turn_dir = run_dir / "turns" / "01"
    for directory in (repo, turn_dir):
        directory.mkdir(parents=True, exist_ok=True)
    return TurnSpec(
        rung=Rung(agent="agy", model=_MODEL, effort=_EFFORT),
        role="implementer",
        prompt=_PROMPT,
        cwd=repo,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={},
        session_id=None,
        usage=None,
    )


def _agent() -> AgyAgent:
    return create(AgentContext(options={}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO)))


async def _run(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    responses: Sequence[tuple[str, int]],
) -> tuple[list[AgentSignal], list[dict[str, object]]]:
    install_fake_agy(tmp_path, monkeypatch)
    install_scripted_streams(monkeypatch, tmp_path, responses)
    log = tmp_path / "invocations.jsonl"
    record_invocations(monkeypatch, log)
    turn = await _agent().start_turn(_spec(tmp_path))
    signals = [signal async for signal in turn.signals()]
    records: list[dict[str, object]] = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
    ]
    invocations = [record for record in records if "--output-format" in _argv(record)]
    return signals, invocations


def _argv(invocation: dict[str, object]) -> list[str]:
    value = invocation["argv"]
    assert isinstance(value, list)
    return [item for item in cast("list[object]", value) if isinstance(item, str)]


def _prompt_argument(invocation: dict[str, object]) -> str:
    return _argv(invocation)[-1]


@pytest.mark.asyncio
async def test_an_overflow_compacts_the_conversation_and_retries_the_turn_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals, invocations = await _run(
        tmp_path,
        monkeypatch,
        [(_overflow_stream(), 1), (_compacted_stream(), 0), (_success_stream("Done.\n"), 0)],
    )

    assert len(invocations) == 3
    assert _prompt_argument(invocations[1]) == _COMPACT_PROMPT
    assert _prompt_argument(invocations[2]).endswith(_PROMPT)
    for invocation in invocations[1:]:
        argv = _argv(invocation)
        assert argv[argv.index("--conversation") + 1] == _CONVERSATION_ID
    assert {invocation["compact"] for invocation in invocations} == {_COMPACT_OVERRIDE}
    assert Compacted() in signals
    assert signals[-1] == TurnEnded("Done.\n")
    assert not any(isinstance(signal, TurnFailed) for signal in signals)


@pytest.mark.asyncio
async def test_the_retried_turn_reports_each_process_usage_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals, _ = await _run(
        tmp_path,
        monkeypatch,
        [(_overflow_stream(), 1), (_compacted_stream(), 0), (_success_stream("Done.\n"), 0)],
    )

    reports = [signal.usage for signal in signals if isinstance(signal, UsageReported)]
    total_input = sum(tokens[0] for tokens in (_TOKENS_OVERFLOW, _TOKENS_COMPACTION, _TOKENS_RETRY))
    total_output = sum(
        tokens[1] for tokens in (_TOKENS_OVERFLOW, _TOKENS_COMPACTION, _TOKENS_RETRY)
    )
    assert reports[-1].input_tokens == total_input
    assert reports[-1].output_tokens == total_output


@pytest.mark.asyncio
async def test_a_compaction_that_records_no_checkpoint_keeps_the_overflow_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals, invocations = await _run(
        tmp_path,
        monkeypatch,
        [(_overflow_stream(), 1), (_uncompacted_stream(), 0)],
    )

    assert len(invocations) == 2
    failure = signals[-1]
    assert isinstance(failure, TurnFailed)
    assert failure.kind is FailureKind.OTHER
    assert _OVERFLOW_REASON in failure.message
    assert "compaction did not complete: no compaction was recorded" in failure.message


@pytest.mark.asyncio
async def test_an_unsupported_compaction_keeps_the_overflow_failure_without_a_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unsupported = "command /compact is not recognized in print mode"
    signals, invocations = await _run(
        tmp_path,
        monkeypatch,
        [(_overflow_stream(), 1), (_compaction_error_stream(unsupported), 1)],
    )

    assert len(invocations) == 2
    failure = signals[-1]
    assert isinstance(failure, TurnFailed)
    assert _OVERFLOW_REASON in failure.message
    assert unsupported in failure.message
    assert not any(isinstance(signal, Compacted) for signal in signals)


@pytest.mark.asyncio
async def test_an_overflow_after_the_retry_fails_without_a_second_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals, invocations = await _run(
        tmp_path,
        monkeypatch,
        [(_overflow_stream(), 1), (_compacted_stream(), 0), (_overflow_stream(), 1)],
    )

    assert len(invocations) == 3
    failure = signals[-1]
    assert isinstance(failure, TurnFailed)
    assert failure.kind is FailureKind.OTHER
    assert _OVERFLOW_REASON in failure.message


@pytest.mark.asyncio
async def test_a_quota_failure_is_not_compacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signals, invocations = await _run(tmp_path, monkeypatch, [(_quota_stream(), 3)])

    assert len(invocations) == 1
    failure = signals[-1]
    assert isinstance(failure, TurnFailed)
    assert failure.kind is FailureKind.QUOTA


def test_an_overflow_before_a_conversation_is_known_is_not_compacted(tmp_path: Path) -> None:
    spec = _spec(tmp_path)
    sequence = AgyTurnSequence(
        args=(), base_environment={}, clock=FakeClock(LONG_AGO), compact_at_pct=80
    )
    sequence.start(spec)
    overflow = TurnProcessResult(
        signals=(TurnFailed(FailureKind.OTHER, _OVERFLOW_REASON, None),), exit_code=1, stderr=""
    )

    assert sequence.advance(spec, overflow) is None
