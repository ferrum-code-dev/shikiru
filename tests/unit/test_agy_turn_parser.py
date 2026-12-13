"""Antigravity CLI `stream-json` turn parser behaviour over the recorded fixtures."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from shikiru.agents.contracts import (
    COST_BASIS_UNKNOWN,
    TOOL_DETAIL_MAX_CHARS,
    Compacted,
    ContextWindowReported,
    FailureKind,
    Message,
    SessionStarted,
    ToolFinished,
    ToolKind,
    ToolOutcome,
    ToolStarted,
    TurnEnded,
    TurnFailed,
    Usage,
    UsageReported,
)
from shikiru.domain.model_pricing import priced_usage
from shikiru.plugins.agents.agy.transcript import transcript_path
from shikiru.plugins.agents.agy.turn import (
    AgyTurnParser,
    anchored_prompt,
    classify_failure,
    tool_kind,
)
from tests.support.clock import FakeClock

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from shikiru.agents.contracts import AgentSignal

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "agy"
_NOW = datetime(2026, 12, 11, 13, 0, tzinfo=UTC)
_EXIT_OK = 0
_EXIT_FAILED = 1
_EXIT_QUOTA = 3
_SESSION_FIRST = "00000000-0000-7000-9000-000000000001"
_SESSION_TOOL = "00000000-0000-7000-9000-000000000002"
_SESSION_COMPACTED = "00000000-0000-7000-9000-000000000003"
_SESSION_STOPPED = "00000000-0000-7000-9000-000000000004"
_SESSION_QUOTA = "00000000-0000-7000-9000-000000000005"
_SESSION_CONTEXT = "00000000-0000-7000-9000-000000000006"
_SESSION_UNMAPPED = "00000000-0000-7000-9000-000000000007"
_SESSION_HEADLESS = "00000000-0000-7000-9000-000000000008"
_QUOTA_REASON = (
    "Individual quota reached. Please upgrade your subscription to increase your limits. "
    "Resets in 165h32m53s."
)
_CONTEXT_REASON = "context length exceeded for the current conversation"
_UNKNOWN_MODEL_REASON = (
    'invalid model selection (--model "gemini-4-hydrogen-ultra" --effort ""): model '
    "gemini-4-hydrogen-ultra is not recognized as a known model or custom model in settings"
)
_UNMAPPED_REASON = "model stopped with an unknown reason"
_TOOL_COMMAND = "git status"
_TOOL_OUTPUT_DETAIL = "On branch main"


def _fixture_lines(name: str) -> list[str]:
    return (_FIXTURES / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()


def _fixture_stderr(name: str) -> str:
    return (_FIXTURES / f"{name}.stderr.log").read_text(encoding="utf-8")


def _parse(
    name: str,
    exit_code: int,
    *,
    interrupted: bool = False,
    initial_usage: Usage | None = None,
) -> list[AgentSignal]:
    clock = FakeClock(_NOW)
    parser = AgyTurnParser(clock, initial_usage)
    signals: list[AgentSignal] = []
    for line in _fixture_lines(name):
        signals.extend(parser.feed(line))
    signals.extend(parser.finish(exit_code, _fixture_stderr(name), interrupted=interrupted))
    return signals


def _usage(input_tokens: int, output_tokens: int, cache_read_tokens: int) -> UsageReported:
    return UsageReported(
        Usage(input_tokens, output_tokens, cache_read_tokens, 0, None, COST_BASIS_UNKNOWN, None)
    )


@pytest.mark.parametrize(
    ("fixture", "exit_code"),
    [
        ("turn_first", _EXIT_OK),
        ("turn_resume", _EXIT_OK),
        ("turn_tool", _EXIT_OK),
        ("turn_compacted", _EXIT_OK),
    ],
    ids=["fresh", "resumed", "tool", "compacted"],
)
def test_headless_turns_report_no_context_occupancy_or_window(fixture: str, exit_code: int) -> None:
    signals = _parse(fixture, exit_code)

    assert not any(isinstance(signal, ContextWindowReported) for signal in signals)
    reported = [signal.usage for signal in signals if isinstance(signal, UsageReported)]
    assert reported
    assert all(usage.context_used_pct is None for usage in reported)


def test_first_turn_maps_init_steps_tools_usage_and_result() -> None:
    signals = _parse("turn_first", _EXIT_OK)

    assert signals == [
        SessionStarted(_SESSION_FIRST),
        Message("Running git status."),
        Message("\n"),
        ToolStarted("run_command", _TOOL_COMMAND, ToolKind.RAN),
        ToolFinished("run_command", ToolOutcome.SUCCESS, 0, _TOOL_OUTPUT_DETAIL),
        Message("Clean tree."),
        Message("\n"),
        _usage(11_989, 167, 7_756),
        TurnEnded("Clean tree.\n"),
    ]


def test_tool_error_and_command_exit_map_to_tool_failures() -> None:
    signals = _parse("turn_tool", _EXIT_OK)

    assert signals[0] == SessionStarted(_SESSION_TOOL)
    assert signals[1] == ToolStarted("read_file", "/workspace/missing.txt", ToolKind.READ)
    assert signals[2] == ToolFinished("read_file", ToolOutcome.FAILURE, None, "file does not exist")
    assert signals[3] == ToolStarted("run_command", _TOOL_COMMAND, ToolKind.RAN)
    assert signals[4] == ToolFinished(
        "run_command", ToolOutcome.FAILURE, 128, "fatal: not a git repository"
    )
    assert signals[-2] == _usage(5_400, 20, 100)
    assert signals[-1] == TurnEnded("Done.\n")


def test_resumed_usage_is_the_process_delta_not_the_cumulative_result() -> None:
    signals = _parse("turn_resume", _EXIT_OK)

    assert signals == [
        SessionStarted(_SESSION_FIRST),
        Message("Resumed."),
        Message("\n"),
        _usage(2_313, 76, 7_901),
        TurnEnded("Resumed.\n"),
    ]


def test_usage_accumulates_over_the_stored_base() -> None:
    base = Usage(10_000, 100, 900, 11, None, COST_BASIS_UNKNOWN, None)

    signals = _parse("turn_resume", _EXIT_OK, initial_usage=base)

    assert signals[-2] == UsageReported(
        Usage(12_313, 176, 8_801, 11, None, COST_BASIS_UNKNOWN, None)
    )


def test_checkpoint_compactions_and_their_usage_are_covered() -> None:
    signals = _parse("turn_compacted", _EXIT_OK)

    assert signals[0] == SessionStarted(_SESSION_COMPACTED)
    assert sum(isinstance(signal, Compacted) for signal in signals) == 2
    assert signals[-2] == _usage(624_377, 4_815, 642_465)


def test_stopped_turn_is_an_interruption_and_keeps_its_usage() -> None:
    signals = _parse("turn_stopped", _EXIT_FAILED, interrupted=True)

    assert signals == [
        SessionStarted(_SESSION_STOPPED),
        ToolStarted("run_command", "ls", ToolKind.RAN),
        ToolFinished("run_command", None, None, ""),
        _usage(9_809, 144, 0),
    ]


def test_interrupt_text_without_a_stop_is_an_unknown_failure() -> None:
    signals = _parse("turn_stopped", _EXIT_FAILED)

    assert signals[-1] == TurnFailed(FailureKind.UNKNOWN, "interrupted", None)


def test_unknown_model_fails_without_a_session() -> None:
    signals = _parse("turn_unknown_model", _EXIT_FAILED)

    assert len(signals) == 1
    failure = signals[0]
    assert isinstance(failure, TurnFailed)
    assert failure.kind is FailureKind.OTHER
    assert "is not recognized" in failure.message


def test_quota_failure_reports_the_duration_reset() -> None:
    signals = _parse("turn_quota", _EXIT_QUOTA)

    assert signals[0] == SessionStarted(_SESSION_QUOTA)
    assert signals[1] == _usage(1_000, 30, 200)
    failure = signals[-1]
    assert isinstance(failure, TurnFailed)
    assert failure.kind is FailureKind.QUOTA
    assert failure.resets_at == _NOW + timedelta(hours=165, minutes=32, seconds=53)


def test_malformed_record_is_an_unknown_failure() -> None:
    clock = FakeClock(_NOW)
    parser = AgyTurnParser(clock)

    signals = [*parser.feed("not json"), *parser.finish(_EXIT_FAILED, "")]

    assert signals == [
        TurnFailed(FailureKind.UNKNOWN, "Antigravity CLI emitted malformed JSONL", None)
    ]


def test_end_without_a_terminal_record_is_an_unknown_failure() -> None:
    clock = FakeClock(_NOW)
    parser = AgyTurnParser(clock)
    parser.feed(_fixture_lines("turn_first")[0])

    signals = parser.finish(_EXIT_OK, "")

    terminal = signals[-1]
    assert isinstance(terminal, TurnFailed)
    assert terminal.kind is FailureKind.UNKNOWN
    assert "without a terminal" in terminal.message


@pytest.mark.parametrize(
    ("reason", "kind"),
    [
        (("not logged in", FailureKind.AUTH)),
        (("user is not authenticated", FailureKind.AUTH)),
        (("HTTP 401 unauthorized", FailureKind.AUTH)),
        (("invalid credentials for this account", FailureKind.AUTH)),
        (("quota exceeded", FailureKind.QUOTA)),
        (("rate limit hit", FailureKind.QUOTA)),
        (("RESOURCE_EXHAUSTED: limit", FailureKind.QUOTA)),
        (("error code 429 received", FailureKind.QUOTA)),
        (("model x conflicts with --effort=high", FailureKind.OTHER)),
        (("context length exceeded", FailureKind.OTHER)),
        (("too many tokens in request", FailureKind.OTHER)),
        (("service overloaded", FailureKind.UNAVAILABLE)),
        (("temporarily unavailable", FailureKind.UNAVAILABLE)),
        (("service unavailable", FailureKind.UNAVAILABLE)),
        (("internal error talking to backend", FailureKind.UNAVAILABLE)),
        (("something entirely new", FailureKind.UNKNOWN)),
    ],
)
def test_failure_classification(reason: str, kind: FailureKind) -> None:
    clock = FakeClock(_NOW)
    failure = classify_failure(reason, clock.now())

    assert failure.kind is kind
    assert failure.message == reason


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("run_command", ToolKind.RAN),
        ("view_file", ToolKind.READ),
        ("read_file", ToolKind.READ),
        ("list_dir", ToolKind.READ),
        ("write_to_file", ToolKind.EDITED),
        ("replace_file_content", ToolKind.EDITED),
        ("multi_replace_file_content", ToolKind.EDITED),
        ("sed_file", ToolKind.EDITED),
        ("grep_search", ToolKind.SEARCHED),
        ("search_web", ToolKind.SEARCHED),
        ("unknown_tool", None),
    ],
)
def test_tool_kinds(name: str, kind: ToolKind | None) -> None:
    assert tool_kind(name) is kind


def test_a_resumed_process_starts_its_session_from_the_first_init_event() -> None:
    parser = AgyTurnParser(FakeClock(_NOW), session_id=_SESSION_FIRST)

    signals = [signal for line in _fixture_lines("turn_resume") for signal in parser.feed(line)]

    assert signals[0] == SessionStarted(_SESSION_FIRST)
    assert [signal for signal in signals if isinstance(signal, SessionStarted)] == [
        SessionStarted(_SESSION_FIRST)
    ]


def test_a_shell_tool_keeps_its_full_invocation_beyond_the_display_detail() -> None:
    command = "cd " + "/work/a-long-project-directory/" * 8 + " && git status"
    record = {
        "event": "step_update",
        "step_update": {
            "step_index": 3,
            "state": "ACTIVE",
            "step_type": "tool",
            "tool_name": "run_command",
            "tool_info": {"parameters": {"CommandLine": command}},
        },
    }
    parser = AgyTurnParser(FakeClock(_NOW), session_id=_SESSION_FIRST)

    signals = parser.feed(json.dumps(record))

    assert signals == [
        ToolStarted(
            "run_command",
            command[:TOOL_DETAIL_MAX_CHARS],
            ToolKind.RAN,
            command,
        )
    ]
    started = signals[0]
    assert isinstance(started, ToolStarted)
    assert started.invocation == command


def test_anchored_prompt_names_the_absolute_worktree() -> None:
    worktree = Path("/workspace/task")
    prompt = anchored_prompt(worktree, "do the turn")

    assert str(worktree) in prompt
    assert "git -C /workspace/task" in prompt
    assert prompt.endswith("do the turn")
    assert "never run them in any other directory" in prompt


def test_blank_and_unknown_event_lines_are_ignored() -> None:
    clock = FakeClock(_NOW)
    parser = AgyTurnParser(clock)

    assert parser.feed("") == []
    assert parser.feed(json.dumps({"event": "telemetry", "payload": {}})) == []
    assert parser.feed(_fixture_lines("turn_first")[0]) == [SessionStarted(_SESSION_FIRST)]


_FIRST_MODEL = "gemini-4-hydrogen-medium"
_FIRST_PRICES = {
    f"google/{_FIRST_MODEL}": {
        "pricing": {
            "prompt": "1",
            "completion": "2",
            "input_cache_read": "3",
            "input_cache_write": "4",
        }
    }
}


def _write_transcript(home: Path, session_id: str, lines: Sequence[dict[str, object]]) -> None:
    path = home / "brain" / session_id / ".system_generated" / "logs" / "transcript.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")


def _with_stream_cache_writes(lines: Sequence[str], cache_writes: int = 0) -> list[str]:
    records: list[str] = []
    reported_total = False
    for line in lines:
        record = json.loads(line)
        usage = record.get("step_update", {}).get("usage")
        if usage is not None:
            usage["cache_write_tokens"] = 0 if reported_total else cache_writes
            reported_total = True
        records.append(json.dumps(record))
    return records


def _parse_priced(
    name: str,
    exit_code: int,
    *,
    home: Path,
    prices: Mapping[str, Any] | None,
    session_id: str | None = None,
    initial_usage: Usage | None = None,
    transcript_lines: Sequence[dict[str, object]] = (),
    prior_lines: Sequence[dict[str, object]] = (),
    stream_cache_writes: int | None = 0,
    model_map: Mapping[str, str] | None = None,
) -> list[AgentSignal]:
    resolved_id = session_id
    if resolved_id is None:
        resolved_id = json.loads(_fixture_lines(name)[0])["conversation_id"]
    if prior_lines:
        _write_transcript(home, resolved_id, prior_lines)
    clock = FakeClock(_NOW)
    parser = AgyTurnParser(
        clock,
        initial_usage,
        session_id=session_id,
        home=home,
        prices=prices,
        pricer=priced_usage,
        model_map=model_map,
    )
    stream = _fixture_lines(name)
    if stream_cache_writes is not None:
        stream = _with_stream_cache_writes(stream, stream_cache_writes)
    signals: list[AgentSignal] = []
    for line in stream:
        signals.extend(parser.feed(line))
    if transcript_lines:
        _write_transcript(home, resolved_id, [*prior_lines, *transcript_lines])
    signals.extend(parser.finish(exit_code, _fixture_stderr(name)))
    return signals


def _reported(signals: list[AgentSignal]) -> Usage:
    reported = next(signal for signal in signals if isinstance(signal, UsageReported))
    assert isinstance(reported, UsageReported)
    return reported.usage


def _planner_line(
    input_tokens: int, cache_read_tokens: int, output_tokens: int
) -> dict[str, object]:
    return {
        "step_index": 1,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "model": _FIRST_MODEL,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "cache_write_tokens": 0,
    }


_FIRST_TURN_RECORDS = [
    _planner_line(9795, 0, 113),
    _planner_line(2194, 7756, 54),
]


def test_reconciled_transcript_calls_price_the_turn(tmp_path: Path) -> None:
    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices=_FIRST_PRICES,
            transcript_lines=_FIRST_TURN_RECORDS,
        )
    )

    assert usage.input_tokens == 11_989
    assert usage.output_tokens == 167
    assert usage.cache_read_tokens == 7_756
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3


def test_a_resumed_turn_prices_only_its_own_calls(tmp_path: Path) -> None:
    stored = Usage(11_989, 167, 7_756, 0, 11_989 + 167 * 2 + 7_756 * 3, "api_equivalent", None)

    usage = _reported(
        _parse_priced(
            "turn_resume",
            _EXIT_OK,
            home=tmp_path,
            prices=_FIRST_PRICES,
            session_id=_SESSION_FIRST,
            initial_usage=stored,
            transcript_lines=[_planner_line(2313, 7901, 76)],
            prior_lines=_FIRST_TURN_RECORDS,
        )
    )

    assert usage.input_tokens == 11_989 + 2_313
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3 + 2_313 + 76 * 2 + 7_901 * 3


def test_resumed_unknown_prior_does_not_erase_new_priceable_calls(tmp_path: Path) -> None:
    unknown_prior = Usage(11_989, 167, 7_756, 0, None, "unknown", None)
    usage = _reported(
        _parse_priced(
            "turn_resume",
            _EXIT_OK,
            home=tmp_path,
            prices=_FIRST_PRICES,
            session_id=_SESSION_FIRST,
            initial_usage=unknown_prior,
            transcript_lines=[_planner_line(2313, 7901, 76)],
            prior_lines=_FIRST_TURN_RECORDS,
        )
    )
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 2_313 + 76 * 2 + 7_901 * 3


def test_resumed_known_prior_preserved_when_new_calls_unpriced(tmp_path: Path) -> None:
    known_prior = Usage(11_989, 167, 7_756, 0, 11_989 + 167 * 2 + 7_756 * 3, "api_equivalent", None)
    usage = _reported(
        _parse_priced(
            "turn_resume",
            _EXIT_OK,
            home=tmp_path,
            prices={},
            session_id=_SESSION_FIRST,
            initial_usage=known_prior,
            transcript_lines=[_planner_line(2313, 7901, 76)],
            prior_lines=_FIRST_TURN_RECORDS,
        )
    )
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3


def test_a_missing_transcript_leaves_the_cost_unknown(tmp_path: Path) -> None:
    usage = _reported(_parse_priced("turn_first", _EXIT_OK, home=tmp_path, prices=_FIRST_PRICES))

    assert usage.cost_basis == COST_BASIS_UNKNOWN
    assert usage.cost_usd is None


def test_a_mismatched_transcript_prices_the_priceable_call(tmp_path: Path) -> None:
    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices=_FIRST_PRICES,
            transcript_lines=[_planner_line(1, 2, 3)],
        )
    )

    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 1 + 3 * 2 + 2 * 3


def test_a_compaction_record_prices_the_planner_calls_and_skips_the_checkpoint(
    tmp_path: Path,
) -> None:
    usage = _reported(
        _parse_priced(
            "turn_compacted",
            _EXIT_OK,
            home=tmp_path,
            prices=_FIRST_PRICES,
            transcript_lines=[
                _planner_line(1200, 300, 40),
                {
                    "step_index": 2,
                    "source": "SYSTEM",
                    "type": "CHECKPOINT",
                    "status": "DONE",
                    "input_tokens": 308_871,
                    "cache_read_tokens": 317_920,
                    "output_tokens": 2_648,
                },
                _planner_line(2500, 2000, 50),
            ],
        )
    )

    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == (1200 + 40 * 2 + 300 * 3) + (2500 + 50 * 2 + 2000 * 3)


def test_variant_model_falls_back_to_the_unified_base_price(tmp_path: Path) -> None:
    base_prices = {
        "google/gemini-4-hydrogen": {
            "pricing": {
                "prompt": "1",
                "completion": "2",
                "input_cache_read": "3",
                "input_cache_write": "4",
            }
        }
    }
    lines = [
        {**_planner_line(9795, 0, 113), "model": "gemini-4-hydrogen-low"},
        {**_planner_line(2194, 7756, 54), "model": "gemini-4-hydrogen-low"},
    ]
    model_map = {"gemini-4-hydrogen-low": "gemini-4-hydrogen"}
    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices=base_prices,
            transcript_lines=lines,
            model_map=model_map,
        )
    )
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3
    unmapped = _reported(
        _parse_priced(
            "turn_first", _EXIT_OK, home=tmp_path, prices=base_prices, transcript_lines=lines
        )
    )
    assert unmapped.cost_basis == "unknown"
    assert unmapped.cost_usd is None


_HOSTED_SONNET_PRICES = {
    "anthropic/claude-sonnet-5.5": {
        "pricing": {
            "prompt": "0.000002",
            "completion": "0.00001",
            "input_cache_read": "0.0000001",
            "input_cache_write": "0.0000025",
        }
    }
}


def test_a_captured_hosted_sonnet_turn_is_priced_from_its_upstream_identity(tmp_path: Path) -> None:
    captured = [{**_planner_line(6692, 8755, 4), "model": "claude-sonnet-5-5-low"}]
    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices=_HOSTED_SONNET_PRICES,
            transcript_lines=captured,
            model_map={"claude-sonnet-5-5-low": "claude-sonnet-5-5"},
        )
    )

    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == pytest.approx(6692 * 0.000002 + 4 * 0.00001 + 8755 * 0.0000001)


def test_a_hosted_sonnet_turn_without_a_catalog_mapping_stays_unknown(tmp_path: Path) -> None:
    captured = [{**_planner_line(6692, 8755, 4), "model": "claude-sonnet-5-5-low"}]
    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices=_HOSTED_SONNET_PRICES,
            transcript_lines=captured,
        )
    )

    assert usage.cost_basis == "unknown"
    assert usage.cost_usd is None


def test_missing_cache_write_price_prices_the_other_categories(tmp_path: Path) -> None:
    no_write_prices = {
        "google/gemini-4-hydrogen-medium": {
            "pricing": {"prompt": "1", "completion": "2", "input_cache_read": "3"}
        }
    }
    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices=no_write_prices,
            transcript_lines=_FIRST_TURN_RECORDS,
        )
    )
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3


def test_a_missing_price_leaves_the_cost_unknown(tmp_path: Path) -> None:
    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices={},
            transcript_lines=_FIRST_TURN_RECORDS,
        )
    )

    assert usage.cost_basis == COST_BASIS_UNKNOWN
    assert usage.cost_usd is None


def test_a_stream_without_cache_write_counts_prices_the_calls(tmp_path: Path) -> None:
    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices=_FIRST_PRICES,
            transcript_lines=_FIRST_TURN_RECORDS,
            stream_cache_writes=None,
        )
    )

    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3


def test_an_unlogged_cache_write_count_is_not_priced_from_an_incomplete_transcript(
    tmp_path: Path,
) -> None:
    record = {
        key: value
        for key, value in _planner_line(100, 20, 10).items()
        if key != "cache_write_tokens"
    }

    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices=_FIRST_PRICES,
            transcript_lines=[record],
            stream_cache_writes=7,
        )
    )

    assert usage.cache_write_tokens == 7
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 100 + 10 * 2 + 20 * 3


def test_an_unlogged_cache_write_count_is_priced_when_stream_and_transcript_cover_same_calls(
    tmp_path: Path,
) -> None:
    record = {
        key: value
        for key, value in _planner_line(100, 20, 10).items()
        if key != "cache_write_tokens"
    }

    usage = _reported(
        _parse_priced(
            "turn_resume",
            _EXIT_OK,
            home=tmp_path,
            prices=_FIRST_PRICES,
            transcript_lines=[record],
            stream_cache_writes=7,
        )
    )

    assert usage.cache_write_tokens == 7
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 100 + 10 * 2 + 20 * 3 + 7 * 4


def test_unlogged_cache_writes_of_several_calls_are_not_attributed_to_one_of_them(
    tmp_path: Path,
) -> None:
    records = [
        {key: value for key, value in record.items() if key != "cache_write_tokens"}
        for record in _FIRST_TURN_RECORDS
    ]

    usage = _reported(
        _parse_priced(
            "turn_first",
            _EXIT_OK,
            home=tmp_path,
            prices=_FIRST_PRICES,
            transcript_lines=records,
            stream_cache_writes=7,
        )
    )

    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3


_STORED_ESTIMATE = Usage(
    11_989, 167, 7_756, 0, 11_989 + 167 * 2 + 7_756 * 3, "api_equivalent", None
)


@pytest.mark.parametrize(
    ("corrupt_at", "initial_usage", "expected_cost"),
    [
        ("snapshot", None, None),
        ("finish", None, None),
        ("snapshot", _STORED_ESTIMATE, _STORED_ESTIMATE.cost_usd),
        ("finish", _STORED_ESTIMATE, _STORED_ESTIMATE.cost_usd),
    ],
    ids=(
        "fresh-unreadable-at-start",
        "fresh-unreadable-at-finish",
        "resumed-unreadable-at-start-keeps-prior-estimate",
        "resumed-unreadable-at-finish-keeps-prior-estimate",
    ),
)
def test_an_unreadable_transcript_keeps_the_result_and_any_prior_estimate(
    tmp_path: Path, corrupt_at: str, initial_usage: Usage | None, expected_cost: float | None
) -> None:
    path = transcript_path(tmp_path, _SESSION_FIRST)

    def corrupt() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xfe not utf-8\n")

    if corrupt_at == "snapshot":
        corrupt()
    parser = AgyTurnParser(
        FakeClock(_NOW),
        initial_usage,
        session_id=_SESSION_FIRST,
        home=tmp_path,
        prices=_FIRST_PRICES,
        pricer=priced_usage,
    )
    signals: list[AgentSignal] = []
    for line in _with_stream_cache_writes(_fixture_lines("turn_first")):
        signals.extend(parser.feed(line))
    if corrupt_at == "finish":
        corrupt()
    signals.extend(parser.finish(_EXIT_OK, _fixture_stderr("turn_first")))

    usage = _reported(signals)
    assert usage.cost_usd == expected_cost
    assert usage.cost_basis == (
        "api_equivalent" if expected_cost is not None else COST_BASIS_UNKNOWN
    )
    assert isinstance(signals[-1], TurnEnded)
