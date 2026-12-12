from __future__ import annotations

import json
import signal
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from shikiru.agents.contracts import (
    COST_BASIS_API_EQUIVALENT,
    COST_BASIS_UNKNOWN,
    AgentSignal,
    SessionStarted,
    TurnEnded,
    TurnFailed,
    Usage,
    UsageReported,
)
from shikiru.agents.sdk.reset_time import ResetTimeParser
from shikiru.plugins.agents.claude.turn import ClaudeTurnParser
from tests.support.clock import FakeClock

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "claude"
_STOPPED_TURN = _FIXTURES / "turn_report_stop_live_redacted.jsonl"
_RESUMED_TURN = _FIXTURES / "turn_report_resume_live_redacted.jsonl"
_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_MODEL = "claude-haiku-5-5"
_OTHER_MODEL = "claude-sonnet-5-5"
_SESSION = "session-report-stop"
_STOPPED_EXIT_CODE = -signal.SIGTERM
_CACHE_READ = 100
_CACHE_WRITE = 50

_STOPPED_TOKENS = (260, 1242, 19_695_420, 239_017)
_SESSION_TOKENS = (294, 133_742, 24_248_408, 269_398)
_SESSION_COST_USD = 1.64529244


def _lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


def _json(record: dict[str, Any]) -> str:
    return json.dumps(record, separators=(",", ":"))


def _tokens_record(*, input_tokens: int, output_tokens: int) -> dict[str, int]:
    return {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_input_tokens": _CACHE_READ,
        "cache_creation_input_tokens": _CACHE_WRITE,
    }


def _call(message_id: str, *, input_tokens: int, output_tokens: int) -> str:
    usage = _tokens_record(input_tokens=input_tokens, output_tokens=output_tokens)
    return _json(
        {"type": "assistant", "message": {"id": message_id, "content": [], "usage": usage}}
    )


def _init() -> str:
    return _json({"type": "system", "subtype": "init", "session_id": _SESSION})


def _success(
    *,
    delta: dict[str, int],
    cumulative: dict[str, dict[str, Any]] | None,
    cost: float | None = None,
) -> str:
    record: dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "result": "Done",
        "model_usage_since_last_result": {_MODEL: delta},
    }
    if cumulative is not None:
        record["modelUsage"] = cumulative
    if cost is not None:
        record["total_cost_usd"] = cost
    return _json(record)


def _model_usage(
    input_tokens: int, output_tokens: int, cache_read: int, cache_write: int
) -> dict[str, int]:
    return {
        "inputTokens": input_tokens,
        "outputTokens": output_tokens,
        "cacheReadInputTokens": cache_read,
        "cacheCreationInputTokens": cache_write,
    }


def _parser(*, initial_usage: Usage | None = None, resumed: bool = False) -> ClaudeTurnParser:
    clock = FakeClock(_NOW)
    return ClaudeTurnParser(
        session_id=_SESSION,
        model=_MODEL,
        initial_usage=initial_usage,
        clock=clock,
        reset_time=ResetTimeParser(clock),
        resumed=resumed,
    )


def _feed(parser: ClaudeTurnParser, lines: list[str]) -> list[AgentSignal]:
    return [signal for line in lines for signal in parser.feed(line)]


def _usage_signals(signals: list[AgentSignal]) -> list[Usage]:
    return [signal.usage for signal in signals if isinstance(signal, UsageReported)]


def _tokens(usage: Usage) -> tuple[int, int, int, int]:
    return (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    )


def _stopped_signals(parser: ClaudeTurnParser, lines: list[str]) -> list[AgentSignal]:
    return [*_feed(parser, lines), *parser.finish(_STOPPED_EXIT_CODE, "", interrupted=True)]


def _stopped_usage() -> Usage:
    [usage] = _usage_signals(_stopped_signals(_parser(), _lines(_STOPPED_TURN)))
    return usage


def test_a_stopped_turn_after_its_report_reports_the_observed_totals() -> None:
    usage = _stopped_usage()

    assert _tokens(usage) == _STOPPED_TOKENS
    assert usage.cost_usd is None
    assert usage.cost_basis == COST_BASIS_UNKNOWN
    assert usage.context_used_pct is None


def test_resuming_the_stopped_session_reconciles_to_claudes_cumulative_totals() -> None:
    resumed = _parser(initial_usage=_stopped_usage(), resumed=True)

    signals = [*_feed(resumed, _lines(_RESUMED_TURN)), *resumed.finish(0, "")]

    [usage] = _usage_signals(signals)
    assert _tokens(usage) == _SESSION_TOKENS
    assert usage.cost_usd == _SESSION_COST_USD
    assert usage.cost_basis == COST_BASIS_API_EQUIVALENT
    assert isinstance(signals[-1], TurnEnded)


def test_repeated_records_of_one_call_are_counted_once_with_the_latest_snapshot() -> None:
    parser = _parser()
    signals = _stopped_signals(
        parser,
        [
            _init(),
            _call("msg-a", input_tokens=2, output_tokens=1),
            _call("msg-a", input_tokens=2, output_tokens=5),
            _call("msg-b", input_tokens=3, output_tokens=7),
            _call("msg-b", input_tokens=3, output_tokens=7),
        ],
    )

    [usage] = _usage_signals(signals)
    assert _tokens(usage) == (5, 12, 2 * _CACHE_READ, 2 * _CACHE_WRITE)


def test_reconciling_a_stopped_turn_raises_each_category_to_the_session_total_across_models() -> (
    None
):
    stopped_signals = _stopped_signals(
        _parser(),
        [
            _init(),
            _call("msg-main", input_tokens=10, output_tokens=2),
            _call("msg-other", input_tokens=5, output_tokens=3),
        ],
    )
    [stopped_usage] = _usage_signals(stopped_signals)
    resumed = _parser(initial_usage=stopped_usage, resumed=True)
    resumed_lines = [
        _init(),
        _call("msg-resumed", input_tokens=1, output_tokens=4),
        _success(
            delta=_model_usage(1, 4, _CACHE_READ, _CACHE_WRITE),
            cumulative={
                _MODEL: _model_usage(11, 44, 2 * _CACHE_READ, 2 * _CACHE_WRITE),
                _OTHER_MODEL: _model_usage(5, 30, _CACHE_READ, _CACHE_WRITE),
            },
        ),
    ]

    signals = [*_feed(resumed, resumed_lines), *resumed.finish(0, "")]

    [usage] = _usage_signals(signals)
    assert _tokens(usage) == (16, 74, 3 * _CACHE_READ, 3 * _CACHE_WRITE)


def test_a_stopped_resumed_turn_keeps_the_cost_recorded_by_earlier_turns() -> None:
    completed = _parser()
    completed_signals = [
        *_feed(completed, [_init(), _call("msg-1", input_tokens=2, output_tokens=3)]),
        *_feed(
            completed,
            [
                _success(
                    delta=_model_usage(2, 3, _CACHE_READ, _CACHE_WRITE),
                    cumulative={
                        _MODEL: {
                            **_model_usage(2, 3, _CACHE_READ, _CACHE_WRITE),
                            "costBasis": "list",
                        }
                    },
                    cost=0.5,
                )
            ],
        ),
        *completed.finish(0, ""),
    ]
    [earlier] = _usage_signals(completed_signals)
    assert earlier.cost_usd == 0.5
    stopped = _parser(initial_usage=earlier, resumed=True)

    stopped_signals = _stopped_signals(
        stopped, [_init(), _call("msg-2", input_tokens=2, output_tokens=7)]
    )

    [usage] = _usage_signals(stopped_signals)
    assert usage.cost_usd == earlier.cost_usd
    assert usage.cost_basis == earlier.cost_basis


@pytest.mark.parametrize("with_cumulative", [True, False])
def test_successive_results_in_one_session_add_each_turn_once(*, with_cumulative: bool) -> None:
    first_delta = _model_usage(2, 3, 10, 4)
    second_delta = _model_usage(2, 7, 20, 6)
    first = _parser()
    first_signals = [
        *_feed(first, [_init(), _call("msg-1", input_tokens=2, output_tokens=3)]),
        *_feed(
            first,
            [
                _success(
                    delta=first_delta,
                    cumulative={_MODEL: first_delta} if with_cumulative else None,
                )
            ],
        ),
        *first.finish(0, ""),
    ]
    [first_usage] = _usage_signals(first_signals)
    second = _parser(initial_usage=first_usage, resumed=True)

    second_signals = [
        *_feed(second, [_init(), _call("msg-2", input_tokens=2, output_tokens=7)]),
        *_feed(
            second,
            [
                _success(
                    delta=second_delta,
                    cumulative={_MODEL: _model_usage(4, 10, 30, 10)} if with_cumulative else None,
                )
            ],
        ),
        *second.finish(0, ""),
    ]

    [usage] = _usage_signals(second_signals)
    assert _tokens(usage) == (4, 10, 30, 10)


def test_an_interrupted_turn_without_usage_evidence_reports_no_usage() -> None:
    parser = _parser()
    signals = _stopped_signals(
        parser, [_init(), _json({"type": "assistant", "message": {"content": []}})]
    )

    assert signals == [SessionStarted(_SESSION)]


def test_an_interrupted_turn_without_a_result_ends_without_a_failure() -> None:
    signals = _stopped_signals(_parser(), _lines(_STOPPED_TURN))

    assert not any(isinstance(signal, TurnFailed) for signal in signals)
