"""Muse Code `exec --json` turn parser behaviour over the recorded fixtures."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from shikiru.agents.contracts import (
    COST_BASIS_UNKNOWN,
    QUOTA_WINDOW_FIVE_HOUR,
    QUOTA_WINDOW_SEVEN_DAY,
    TOOL_DETAIL_MAX_CHARS,
    FailureKind,
    Message,
    QuotaReported,
    QuotaWindow,
    SessionStarted,
    ToolDetailReported,
    ToolFinished,
    ToolKind,
    ToolOutcome,
    ToolStarted,
    TurnEnded,
    TurnFailed,
    Usage,
    UsageReported,
)
from shikiru.agents.sdk.reset_time import ResetTimeParser
from shikiru.config.settings import TimeoutsConfig
from shikiru.domain.activity import is_stalled
from shikiru.domain.model_pricing import priced_usage
from shikiru.domain.tasks import Role
from shikiru.plugins.agents.muse.options import (
    RECORD_PAYLOAD_KEY,
    RECORD_PAYLOAD_TYPE_KEY,
    RECORD_STREAM_KEY,
    RUN_OUTPUT_DELTA_TYPE,
    RUN_TERMINAL_COMPLETED_TYPE,
    RUN_TERMINAL_FAILED_TYPE,
    RUN_USAGE_TYPE,
    STREAM_ID_KEY,
    STREAM_KIND_KEY,
    STREAM_KIND_SESSION,
    TASK_PROPOSED_TYPE,
    TOOL_RESULT_TYPE,
)
from shikiru.plugins.agents.muse.session_log import NO_SESSION_LOG_MARK, SessionLogMark
from shikiru.plugins.agents.muse.turn import (
    ContextWindow,
    MuseTurnParser,
    SessionWatch,
    context_pct,
)
from shikiru.ui.stream import StreamLine
from shikiru.view_log import VIEW_RUNG_KEY, VIEW_SIGNAL_KEY, VIEW_TURN_KEY
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from shikiru.agents.contracts import AgentSignal

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "muse"
_NOW = datetime(2026, 11, 12, 12, tzinfo=UTC)
_MILLISECONDS = 1000
_EXIT_OK = 0
_EXIT_FAILED = 1
_EXIT_SIGTERM = 143
_BASH = "bash"
_FIRST_SESSION_ID = "00000000-0000-7000-9000-000000000002"
_FIRST_COMMAND_ID = "00000000-0000-7000-9000-000000000003"
_TOOL_SESSION_ID = "00000000-0000-7000-9000-00000000005e"
_TURN_NAME = "03-implement-i1"
_RUNG = {"agent": "muse", "model": "default", "effort": None}
_AS_OF_MS = 1794502385942
_NO_LOG_HOME = Path("muse-home-without-sessions")
_CONTEXT_WINDOW = 1000
_FIVE_HOUR_RESET_MS = 1794514840000
_SEVEN_DAY_RESET_MS = 1794787200000
_PRIOR_USAGE = Usage(1_000, 5, 7, 3, None, COST_BASIS_UNKNOWN, 40.0)


def _completion_record(index: int, command_id: str, event: Mapping[str, object]) -> str:
    return json.dumps(
        {
            "id": f"rec-{index}",
            "payload_type": "runtime.session",
            "payload": {
                "kind": "run",
                "run_id": command_id,
                "event": {"kind": "model_completed", **event},
            },
        }
    )


def _fixture_lines(name: str) -> list[str]:
    return (_FIXTURES / f"{name}.jsonl").read_text(encoding="utf-8").splitlines()


def _fixture_stderr(name: str) -> str:
    return (_FIXTURES / f"{name}.stderr.log").read_text(encoding="utf-8")


def _first_record(lines: Sequence[str], payload_type: str) -> dict[str, Any]:
    return next(
        record
        for record in map(json.loads, lines)
        if record.get(RECORD_PAYLOAD_TYPE_KEY) == payload_type
    )


def _with_fields(line: str, **fields: object) -> str:
    record = json.loads(line)
    return json.dumps({**record, RECORD_PAYLOAD_KEY: {**record[RECORD_PAYLOAD_KEY], **fields}})


def _rewrite(lines: Sequence[str], payload_type: str, **fields: object) -> list[str]:
    return [
        _with_fields(line, **fields)
        if json.loads(line).get(RECORD_PAYLOAD_TYPE_KEY) == payload_type
        else line
        for line in lines
    ]


def _tool_result_line(text: str, outcome: str) -> str:
    record = _first_record(_fixture_lines("turn_tool"), TOOL_RESULT_TYPE)
    return _with_fields(
        json.dumps(record),
        text=text,
        correlation_facts={"tool_name": _BASH, "outcome": outcome},
    )


def _unknown_tool_line() -> str:
    return _fixture_lines("tool_result_unknown_tool")[0]


def _unknown_tool_detail() -> str:
    record = json.loads(_unknown_tool_line())
    text = record[RECORD_PAYLOAD_KEY]["text"]
    assert isinstance(text, str)
    return text.splitlines()[0][:TOOL_DETAIL_MAX_CHARS]


def _terminal_completed_line() -> str:
    return next(
        line
        for line in _fixture_lines("turn_first")
        if json.loads(line).get(RECORD_PAYLOAD_TYPE_KEY) == RUN_TERMINAL_COMPLETED_TYPE
    )


def _bash_proposal_line() -> str:
    return next(
        line
        for line in _fixture_lines("turn_tool")
        if json.loads(line).get(RECORD_PAYLOAD_TYPE_KEY) == TASK_PROPOSED_TYPE
        and json.loads(line)[RECORD_PAYLOAD_KEY]["event"].get("task_kind") == "tool.bash"
    )


def _bash_command() -> str:
    result = _first_record(_fixture_lines("tool_bash_detail"), TOOL_RESULT_TYPE)
    return json.loads(result[RECORD_PAYLOAD_KEY]["text"])["command"]


def _instant(milliseconds: int) -> datetime:
    return datetime.fromtimestamp(milliseconds / _MILLISECONDS, tz=UTC)


def _no_log_watch() -> SessionWatch:
    return SessionWatch(
        home=_NO_LOG_HOME,
        session_id=None,
        context_window=ContextWindow(tokens=_CONTEXT_WINDOW),
        mark=NO_SESSION_LOG_MARK,
    )


def _signals(
    lines: Sequence[str],
    exit_code: int = _EXIT_OK,
    stderr: str = "",
    *,
    initial_usage: Usage | None = None,
    interrupted: bool = False,
) -> list[AgentSignal]:
    parser = _parser(initial_usage)
    fed = [signal for line in lines for signal in parser.feed(line)]
    return [*fed, *parser.finish(exit_code, stderr, interrupted=interrupted)]


def _parser(initial_usage: Usage | None = None) -> MuseTurnParser:
    clock = FakeClock(_NOW)
    return MuseTurnParser(clock, ResetTimeParser(clock), _no_log_watch(), initial_usage)


def _of_type(signals: Sequence[AgentSignal], *types: type) -> list[AgentSignal]:
    return [signal for signal in signals if isinstance(signal, types)]


def _finished(signals: Sequence[AgentSignal]) -> list[ToolFinished]:
    return [signal for signal in signals if isinstance(signal, ToolFinished)]


def _failures(signals: Sequence[AgentSignal]) -> list[TurnFailed]:
    return [signal for signal in signals if isinstance(signal, TurnFailed)]


@pytest.mark.parametrize(
    ("fixture", "session_id"),
    [
        ("turn_first", _FIRST_SESSION_ID),
        ("turn_resume", _FIRST_SESSION_ID),
        ("turn_tool", _TOOL_SESSION_ID),
    ],
    ids=("first-turn", "resumed-turn-keeps-id", "tool-turn"),
)
def test_session_is_reported_once_with_its_stream_id(fixture: str, session_id: str) -> None:
    starts = _of_type(_signals(_fixture_lines(fixture)), SessionStarted)

    assert starts == [SessionStarted(session_id)]


@pytest.mark.parametrize(
    ("fixture", "texts"),
    [("turn_first", ("OK",)), ("turn_tool", ("01fa8a", "2"))],
    ids=("single-delta", "split-deltas"),
)
def test_output_deltas_are_forwarded_in_order(fixture: str, texts: tuple[str, ...]) -> None:
    messages = _of_type(_signals(_fixture_lines(fixture)), Message)

    assert messages == [Message(text) for text in texts]


@pytest.mark.parametrize(
    ("fixture", "text"),
    [
        ("turn_first", "OK"),
        ("turn_resume", "OK"),
        ("turn_tool", "01fa8a2"),
        ("turn_headless_result", '{"answer":"OK"}'),
    ],
    ids=("first-turn", "resumed-turn", "tool-turn", "headless-result"),
)
def test_completed_terminal_ends_the_turn_with_its_text(fixture: str, text: str) -> None:
    ends = _of_type(_signals(_fixture_lines(fixture)), TurnEnded)

    assert ends == [TurnEnded(text)]


def test_tool_proposal_starts_the_tool_and_result_finishes_it() -> None:
    tool_signals = _of_type(_signals(_fixture_lines("turn_tool")), ToolStarted, ToolFinished)

    assert tool_signals == [
        ToolStarted(_BASH, "", ToolKind.RAN),
        ToolFinished(_BASH, ToolOutcome.SUCCESS, 0),
    ]
    assert _of_type(_signals(_fixture_lines("turn_tool")), ToolDetailReported) == [
        ToolDetailReported(_BASH, "git rev-parse --short HEAD")
    ]


def test_bash_call_reports_its_command_when_output_arrives_without_repeating_it_on_result() -> None:
    lines = _fixture_lines("tool_bash_detail")
    parser = _parser()
    live_signals = [signal for line in lines[:6] for signal in parser.feed(line)]

    assert _of_type(live_signals, ToolStarted, ToolDetailReported) == [
        ToolStarted(_BASH, "", ToolKind.RAN),
        ToolDetailReported(_BASH, _bash_command()[:TOOL_DETAIL_MAX_CHARS]),
    ]

    later_signals = [signal for line in lines[6:] for signal in parser.feed(line)]
    later_signals.extend(parser.finish(_EXIT_OK, ""))

    assert _of_type(later_signals, ToolStarted, ToolDetailReported, ToolFinished) == [
        ToolFinished(_BASH, ToolOutcome.SUCCESS, 0),
    ]


@pytest.mark.parametrize(
    ("records_fed", "has_detail"),
    [(5, False), (6, True)],
    ids=("before-the-output-record", "from-the-output-record-onwards"),
)
def test_bash_command_is_known_from_its_output_record_and_survives_an_unfinished_tool(
    records_fed: int, has_detail: bool
) -> None:
    lines = _fixture_lines("tool_bash_detail")
    parser = _parser()
    signals = [signal for line in lines[:records_fed] for signal in parser.feed(line)]
    finished = parser.finish(_EXIT_OK, "")

    expected = (
        [ToolDetailReported(_BASH, _bash_command()[:TOOL_DETAIL_MAX_CHARS])] if has_detail else []
    )
    assert _of_type(signals, ToolStarted, ToolDetailReported) == [
        ToolStarted(_BASH, "", ToolKind.RAN),
        *expected,
    ]
    assert _of_type(finished, ToolFinished) == [ToolFinished(_BASH, None, None)]


def test_uncorrelated_result_closes_the_tool_with_its_command_once() -> None:
    lines = _fixture_lines("tool_bash_detail")[:6]

    signals = _signals([*lines, _unknown_tool_line(), _terminal_completed_line()])

    assert _of_type(signals, ToolStarted, ToolFinished) == [
        ToolStarted(_BASH, "", ToolKind.RAN),
        ToolFinished(_BASH, None, None),
    ]
    assert _of_type(signals, ToolDetailReported) == [
        ToolDetailReported(_BASH, _bash_command()[:TOOL_DETAIL_MAX_CHARS]),
        ToolDetailReported(None, _unknown_tool_detail()),
    ]
    assert _of_type(signals, TurnEnded) == [TurnEnded("OK")]


def test_uncorrelated_result_for_the_same_call_does_not_repeat_its_detail() -> None:
    records = [json.loads(line) for line in _fixture_lines("tool_bash_detail")]
    result = next(
        record for record in records if record[RECORD_PAYLOAD_TYPE_KEY] == TOOL_RESULT_TYPE
    )
    del result[RECORD_PAYLOAD_KEY]["correlation_facts"]
    lines = [json.dumps(record) for record in records]

    signals = _signals(lines)

    assert _of_type(signals, ToolStarted, ToolFinished) == [
        ToolStarted(_BASH, "", ToolKind.RAN),
        ToolFinished(_BASH, None, None),
    ]
    assert _of_type(signals, ToolDetailReported) == [
        ToolDetailReported(_BASH, _bash_command()[:TOOL_DETAIL_MAX_CHARS]),
    ]


def test_uncorrelated_file_result_does_not_repeat_scheduled_call_detail() -> None:
    records = [json.loads(line) for line in _fixture_lines("tool_file_detail")]
    result = next(
        record for record in records if record[RECORD_PAYLOAD_TYPE_KEY] == TOOL_RESULT_TYPE
    )
    del result[RECORD_PAYLOAD_KEY]["correlation_facts"]
    lines = [json.dumps(record) for record in records]

    signals = _signals(lines)

    assert _of_type(signals, ToolStarted, ToolFinished) == [
        ToolStarted("read_file", "", ToolKind.READ),
        ToolFinished("read_file", None, None),
    ]
    assert _of_type(signals, ToolDetailReported) == [
        ToolDetailReported("read_file", "Read text file `tests/unit/test_cli.py`."),
    ]


def test_bash_call_renders_one_start_and_shows_the_command_before_the_result() -> None:
    lines = _fixture_lines("tool_bash_detail")
    parser = _parser()
    signals = [signal for line in lines[:6] for signal in parser.feed(line)]
    live_tool_signals = _of_type(signals, ToolStarted, ToolDetailReported)
    rows = [
        {
            VIEW_TURN_KEY: _TURN_NAME,
            VIEW_RUNG_KEY: _RUNG,
            VIEW_SIGNAL_KEY: type(signal).__name__,
            **asdict(signal),
        }
        for signal in live_tool_signals
    ]
    renderer = StreamLine(Role.IMPLEMENTER)

    rendered = [line.plain for row in rows for line in renderer.render(row)]

    assert rendered[-2:] == [f"▸ {_BASH}", f"  {_BASH}: {_bash_command()[:TOOL_DETAIL_MAX_CHARS]}"]
    assert [line for line in rendered if line == f"▸ {_BASH}"] == [f"▸ {_BASH}"]

    later_signals = [signal for line in lines[6:] for signal in parser.feed(line)]
    later_signals.extend(parser.finish(_EXIT_OK, ""))
    result_rows = [
        {
            VIEW_TURN_KEY: _TURN_NAME,
            VIEW_RUNG_KEY: _RUNG,
            VIEW_SIGNAL_KEY: type(signal).__name__,
            **asdict(signal),
        }
        for signal in _of_type(later_signals, ToolStarted, ToolDetailReported, ToolFinished)
    ]
    result_lines = [line.plain for row in result_rows for line in renderer.render(row)]

    assert result_lines == [f"▸ {_BASH} · success · exit 0"]


def test_file_tool_call_reports_its_result_summary_line() -> None:
    tool_signals = _of_type(_signals(_fixture_lines("tool_file_detail")), ToolStarted, ToolFinished)

    assert tool_signals == [
        ToolStarted("read_file", "", ToolKind.READ),
        ToolFinished("read_file", ToolOutcome.SUCCESS),
    ]
    assert _of_type(_signals(_fixture_lines("tool_file_detail")), ToolDetailReported) == [
        ToolDetailReported("read_file", "Read text file `tests/unit/test_cli.py`."),
    ]


@pytest.mark.parametrize(
    ("text", "outcome", "expected_outcome", "expected_exit_code"),
    [
        (json.dumps({"exit_code": 0}), "success", ToolOutcome.SUCCESS, 0),
        (json.dumps({"exit_code": 1}), "success", ToolOutcome.FAILURE, 1),
        (json.dumps({"exit_code": 0}), "error", None, 0),
        ("not json", "success", ToolOutcome.SUCCESS, None),
        (json.dumps({"output": "x"}), "error", None, None),
    ],
    ids=(
        "zero-exit-success",
        "nonzero-exit-beats-success",
        "zero-exit-other-outcome-unknown",
        "non-json-text-success",
        "missing-exit-unknown-outcome",
    ),
)
def test_tool_result_outcome_prefers_a_nonzero_exit_code(
    text: str,
    outcome: str,
    expected_outcome: ToolOutcome | None,
    expected_exit_code: int | None,
) -> None:
    signals = _signals([_tool_result_line(text, outcome)])

    assert _of_type(signals, ToolStarted) == [ToolStarted(_BASH, "", ToolKind.RAN)]
    finished = _finished(signals)
    assert [(signal.outcome, signal.exit_code) for signal in finished] == [
        (expected_outcome, expected_exit_code)
    ]


@pytest.mark.parametrize(
    ("text", "expected_detail"),
    [
        (json.dumps({"command": "ls", "description": "List"}), "ls"),
        (json.dumps({"description": "List"}), "List"),
        (json.dumps({"command": 7, "description": "List"}), "List"),
        (json.dumps({"exit_code": 0}), ""),
        ("first line\nsecond line", "first line"),
        ("", ""),
        ("x" * (TOOL_DETAIL_MAX_CHARS + 1), "x" * TOOL_DETAIL_MAX_CHARS),
    ],
    ids=(
        "command-preferred-over-description",
        "description-when-no-command",
        "non-string-command-falls-back",
        "no-command-or-description",
        "plain-text-first-line",
        "empty-text",
        "long-text-truncated",
    ),
)
def test_tool_result_detail_is_the_command_or_summary_line(text: str, expected_detail: str) -> None:
    finished = _finished(_signals([_tool_result_line(text, "success")]))

    assert [signal.detail for signal in finished] == [expected_detail]


def test_tool_result_without_correlation_facts_ends_turn_with_terminal() -> None:
    signals = _signals([_unknown_tool_line(), _terminal_completed_line()])

    assert _of_type(signals, TurnEnded) == [TurnEnded("OK")]
    assert _failures(signals) == []
    assert _of_type(signals, ToolStarted, ToolFinished) == []
    assert _of_type(signals, ToolDetailReported) == [
        ToolDetailReported(None, _unknown_tool_detail())
    ]


def test_tool_result_without_correlation_facts_leaves_pending_tool_to_finish() -> None:
    lines = _fixture_lines("tool_bash_detail")[:5]
    signals = _signals([*lines, _unknown_tool_line(), _terminal_completed_line()])

    assert _of_type(signals, ToolStarted, ToolFinished) == [
        ToolStarted(_BASH, "", ToolKind.RAN),
        ToolFinished(_BASH, None, None),
    ]
    assert _of_type(signals, ToolDetailReported) == [
        ToolDetailReported(None, _unknown_tool_detail())
    ]
    assert _of_type(signals, TurnEnded) == [TurnEnded("OK")]
    assert _failures(signals) == []


def test_stream_ending_after_proposed_tool_reports_no_running_tool_for_stall() -> None:
    signals = _signals([_bash_proposal_line()])

    assert _of_type(signals, ToolStarted, ToolFinished) == []
    tool_running = False
    for signal in signals:
        if isinstance(signal, ToolStarted):
            tool_running = True
        elif isinstance(signal, ToolFinished):
            tool_running = False
    assert tool_running is False
    timeouts = TimeoutsConfig(
        stall=1200,
        tool=7200,
        max_quota_wait=28800,
        integration_wait=1800,
        pr_wait=604800,
        helper=300,
        cache_copy=600,
        git_command=120,
    )
    assert (
        is_stalled(_NOW - timedelta(seconds=timeouts.stall), tool_running, _NOW, timeouts) is True
    )
    assert is_stalled(_NOW - timedelta(seconds=timeouts.stall), True, _NOW, timeouts) is False


def test_tool_result_without_prior_start_supplies_the_missing_start() -> None:
    signals = _signals([_bash_proposal_line(), _tool_result_line('{"command": "ls"}', "success")])

    assert _of_type(signals, ToolStarted, ToolFinished) == [
        ToolStarted(_BASH, "", ToolKind.RAN),
        ToolFinished(_BASH, ToolOutcome.SUCCESS, None, "ls"),
    ]


def test_tool_result_with_null_correlation_facts_ends_turn_with_terminal() -> None:
    signals = _signals(
        [_with_fields(_unknown_tool_line(), correlation_facts=None), _terminal_completed_line()],
    )

    assert _of_type(signals, TurnEnded) == [TurnEnded("OK")]
    assert _failures(signals) == []
    assert _of_type(signals, ToolStarted, ToolFinished) == []
    assert _of_type(signals, ToolDetailReported) == [
        ToolDetailReported(None, _unknown_tool_detail())
    ]


@pytest.mark.parametrize(
    "correlation_facts",
    [
        "bash",
        [],
        {},
        {"outcome": "success"},
        {"tool_name": 42, "outcome": "success"},
    ],
    ids=(
        "non-mapping-string",
        "non-mapping-list",
        "empty-mapping",
        "missing-tool-name",
        "non-string-tool-name",
    ),
)
def test_broken_correlation_facts_is_still_malformed(correlation_facts: object) -> None:
    signals = _signals([_with_fields(_unknown_tool_line(), correlation_facts=correlation_facts)])

    assert [failure.kind for failure in _failures(signals)] == [FailureKind.UNKNOWN]
    assert _of_type(signals, TurnEnded) == []


def test_tool_result_without_text_is_still_malformed() -> None:
    record = json.loads(_unknown_tool_line())
    del record[RECORD_PAYLOAD_KEY]["text"]

    signals = _signals([json.dumps(record), _terminal_completed_line()])

    assert [failure.kind for failure in _failures(signals)] == [FailureKind.UNKNOWN]
    assert _of_type(signals, TurnEnded) == []


def test_tool_result_without_correlation_or_text_is_still_malformed() -> None:
    line = _with_fields(_unknown_tool_line(), text=123)

    signals = _signals([line])

    assert [failure.kind for failure in _failures(signals)] == [FailureKind.UNKNOWN]
    assert _of_type(signals, TurnEnded) == []


def test_running_tool_is_closed_without_outcome_when_the_turn_ends() -> None:
    lines = _fixture_lines("turn_tool")
    result_index = next(
        index
        for index, line in enumerate(lines)
        if json.loads(line).get(RECORD_PAYLOAD_TYPE_KEY) == TOOL_RESULT_TYPE
    )

    signals = _signals(lines[:result_index], _EXIT_FAILED)

    assert _of_type(signals, ToolStarted, ToolFinished) == [
        ToolStarted(_BASH, "", ToolKind.RAN),
        ToolFinished(_BASH, None, None),
    ]
    assert _of_type(signals, ToolDetailReported) == [
        ToolDetailReported(_BASH, "git rev-parse --short HEAD")
    ]
    assert [failure.kind for failure in _failures(signals)] == [FailureKind.UNKNOWN]


@pytest.mark.parametrize(
    ("fixture", "initial", "expected"),
    [
        ("turn_first", None, Usage(32_358, 18, 0, 0, None, COST_BASIS_UNKNOWN, None)),
        ("turn_resume", None, Usage(16_171, 12, 16_244, 0, None, COST_BASIS_UNKNOWN, None)),
        (
            "turn_resume",
            _PRIOR_USAGE,
            Usage(17_171, 17, 16_251, 3, None, COST_BASIS_UNKNOWN, 40.0),
        ),
        ("turn_auth_rejected", None, Usage(0, 0, 0, 0, None, COST_BASIS_UNKNOWN, None)),
    ],
    ids=("first-turn", "resumed-turn", "resumed-turn-adds-prior-usage", "no-models"),
)
def test_turn_usage_is_summed_over_models_and_added_to_prior_usage(
    fixture: str, initial: Usage | None, expected: Usage
) -> None:
    usage = _of_type(_signals(_fixture_lines(fixture), initial_usage=initial), UsageReported)

    assert usage == [UsageReported(expected)]


def test_turn_usage_reports_cache_writes_without_including_them_in_input() -> None:
    lines = _rewrite(
        _fixture_lines("turn_first"),
        RUN_USAGE_TYPE,
        models=[
            {
                "model": "muse-ember-1.0",
                "input_tokens": 100,
                "cached_tokens": 20,
                "cache_write_tokens": 7,
                "output_tokens": 10,
            }
        ],
    )

    assert _of_type(_signals(lines), UsageReported) == [
        UsageReported(Usage(73, 10, 20, 7, None, COST_BASIS_UNKNOWN, None))
    ]


@pytest.mark.parametrize(
    ("models", "expected"),
    [
        (
            [
                {
                    "model": "muse-ember-1.0",
                    "input_tokens": 100,
                    "cached_tokens": 20,
                    "output_tokens": 10,
                    "calls": 1,
                }
            ],
            Usage(73, 10, 20, 7, None, COST_BASIS_UNKNOWN, None),
        ),
        (
            [
                {
                    "model": "muse-ember-1.0",
                    "input_tokens": 100,
                    "cached_tokens": 20,
                    "cache_write_tokens": 7,
                    "output_tokens": 10,
                },
                {
                    "model": "muse-spark-1.2",
                    "input_tokens": 200,
                    "cached_tokens": 0,
                    "output_tokens": 20,
                },
            ],
            Usage(273, 30, 20, 7, None, COST_BASIS_UNKNOWN, None),
        ),
    ],
    ids=("stream-omits-cache-writes", "mixed-stream-fields-prefer-reported-writes"),
)
def test_turn_usage_uses_stream_or_session_cache_writes_without_double_counting(
    tmp_path: Path, models: list[dict[str, object]], expected: Usage
) -> None:
    session_id = _FIRST_SESSION_ID
    session_log = tmp_path / "sessions" / "2026" / "11" / "12" / session_id / "session.jsonl"
    session_log.parent.mkdir(parents=True)
    session_log.write_text(
        _completion_record(
            0,
            _FIRST_COMMAND_ID,
            {
                "model": "muse-ember-1.0",
                "usage": {
                    "input_tokens": 100,
                    "cache_read_tokens": 20,
                    "cache_write_tokens": 7,
                    "output_tokens": 10,
                },
            },
        ),
        encoding="utf-8",
    )
    clock = FakeClock(_NOW)
    parser = MuseTurnParser(
        clock,
        ResetTimeParser(clock),
        SessionWatch(
            tmp_path,
            session_id,
            ContextWindow(tokens=_CONTEXT_WINDOW),
            SessionLogMark(compactions=0),
        ),
    )
    lines = _rewrite(
        _fixture_lines("turn_first"),
        RUN_USAGE_TYPE,
        models=models,
    )
    signals = [signal for line in lines for signal in parser.feed(line)]
    signals.extend(parser.finish(_EXIT_OK, ""))

    assert _of_type(signals, UsageReported) == [UsageReported(expected)]


def test_mixed_stream_cache_writes_survive_without_session_log_evidence() -> None:
    lines = _rewrite(
        _fixture_lines("turn_first"),
        RUN_USAGE_TYPE,
        models=[
            {
                "model": "muse-ember-1.0",
                "input_tokens": 100,
                "cached_tokens": 20,
                "cache_write_tokens": 7,
                "output_tokens": 10,
            },
            {
                "model": "muse-spark-1.2",
                "input_tokens": 200,
                "cached_tokens": 0,
                "output_tokens": 20,
            },
        ],
    )

    assert _of_type(_signals(lines), UsageReported) == [
        UsageReported(Usage(273, 30, 20, 7, None, COST_BASIS_UNKNOWN, None))
    ]


def test_session_log_fills_cache_writes_only_for_models_the_stream_omits(tmp_path: Path) -> None:
    session_id = _FIRST_SESSION_ID
    session_log = tmp_path / "sessions" / "2026" / "11" / "12" / session_id / "session.jsonl"
    session_log.parent.mkdir(parents=True)
    completions = [
        {
            "model": "muse-ember-1.0",
            "usage": {
                "input_tokens": 100,
                "cache_read_tokens": 20,
                "cache_write_tokens": 7,
                "output_tokens": 10,
            },
        },
        {
            "model": "muse-spark-1.2",
            "usage": {
                "input_tokens": 200,
                "cache_read_tokens": 0,
                "cache_write_tokens": 5,
                "output_tokens": 20,
            },
        },
    ]
    session_log.write_text(
        "\n".join(
            _completion_record(index, _FIRST_COMMAND_ID, completion)
            for index, completion in enumerate(completions)
        ),
        encoding="utf-8",
    )
    clock = FakeClock(_NOW)
    parser = MuseTurnParser(
        clock,
        ResetTimeParser(clock),
        SessionWatch(
            tmp_path,
            session_id,
            ContextWindow(tokens=_CONTEXT_WINDOW),
            SessionLogMark(compactions=0),
        ),
        Usage(1_000, 50, 30, 11, None, COST_BASIS_UNKNOWN, 40.0),
    )
    lines = _rewrite(
        _fixture_lines("turn_first"),
        RUN_USAGE_TYPE,
        models=[
            {
                "model": "muse-ember-1.0",
                "input_tokens": 100,
                "cached_tokens": 20,
                "cache_write_tokens": 7,
                "output_tokens": 10,
                "calls": 1,
            },
            {
                "model": "muse-spark-1.2",
                "input_tokens": 200,
                "cached_tokens": 0,
                "output_tokens": 20,
                "calls": 1,
            },
        ],
    )
    signals = [signal for line in lines for signal in parser.feed(line)]
    signals.extend(parser.finish(_EXIT_OK, ""))

    assert _of_type(signals, UsageReported) == [
        UsageReported(Usage(1_268, 80, 50, 23, None, COST_BASIS_UNKNOWN, 40.0))
    ]


def _run_usage_line(command_id: str, cache_write_tokens: int | None, calls: int = 1) -> str:
    model: dict[str, object] = {
        "model": "muse-ember-1.0",
        "input_tokens": 100,
        "cached_tokens": 20,
        "output_tokens": 10,
        "calls": calls,
    }
    if cache_write_tokens is not None:
        model["cache_write_tokens"] = cache_write_tokens
    return json.dumps(
        {
            RECORD_STREAM_KEY: {STREAM_KIND_KEY: "exec.usage", STREAM_ID_KEY: _FIRST_SESSION_ID},
            RECORD_PAYLOAD_TYPE_KEY: RUN_USAGE_TYPE,
            RECORD_PAYLOAD_KEY: {
                "command_id": command_id,
                "models": [model],
                "allowance": None,
            },
        }
    )


def _logged_usage(cache_writes: int | None) -> dict[str, int]:
    usage = {"input_tokens": 100, "cache_read_tokens": 20, "output_tokens": 10}
    if cache_writes is not None:
        usage["cache_write_tokens"] = cache_writes
    return usage


def _parser_over_session_log(
    tmp_path: Path, completions: Sequence[tuple[str, int | None]]
) -> MuseTurnParser:
    session_log = tmp_path / "sessions" / "2026" / "11" / "12" / _FIRST_SESSION_ID / "session.jsonl"
    session_log.parent.mkdir(parents=True)
    session_log.write_text(
        "\n".join(
            _completion_record(
                index,
                command_id,
                {
                    "model": "muse-ember-1.0",
                    "usage": _logged_usage(cache_writes),
                },
            )
            for index, (command_id, cache_writes) in enumerate(completions)
        ),
        encoding="utf-8",
    )
    clock = FakeClock(_NOW)
    return MuseTurnParser(
        clock,
        ResetTimeParser(clock),
        SessionWatch(
            tmp_path,
            _FIRST_SESSION_ID,
            ContextWindow(tokens=_CONTEXT_WINDOW),
            SessionLogMark(compactions=0),
        ),
        prices={
            "meta/muse-ember": {
                "pricing": {
                    "prompt": "1",
                    "completion": "2",
                    "input_cache_read": "3",
                    "input_cache_write": "4",
                }
            }
        },
        pricer=priced_usage,
    )


def _signals_with_runs(
    parser: MuseTurnParser, runs: Sequence[tuple[str, int | None, int]]
) -> list[AgentSignal]:
    lines: list[str] = []
    for line in _fixture_lines("turn_first"):
        if json.loads(line).get(RECORD_PAYLOAD_TYPE_KEY) == RUN_USAGE_TYPE:
            lines.extend(
                _run_usage_line(command_id, writes, calls) for command_id, writes, calls in runs
            )
        else:
            lines.append(line)
    signals = [signal for line in lines for signal in parser.feed(line)]
    signals.extend(parser.finish(_EXIT_OK, ""))
    return signals


def test_cache_writes_of_one_model_are_counted_once_across_runs_of_one_process(
    tmp_path: Path,
) -> None:
    parser = _parser_over_session_log(tmp_path, [("run-1", 7), ("run-2", 5)])

    signals = _signals_with_runs(parser, [("run-1", 7, 1), ("run-2", None, 1)])

    assert _of_type(signals, UsageReported) == [
        UsageReported(Usage(148, 20, 40, 12, 356.0, "api_equivalent", None))
    ]


@pytest.mark.parametrize(
    ("runs", "completions", "expected"),
    [
        (
            [("run-1", None, 1)],
            [("run-1", 5), ("run-1", 9)],
            Usage(146, 20, 40, 14, 362.0, "api_equivalent", None),
        ),
        (
            [("run-1", None, 1), ("run-2", 7, 1)],
            [("run-2", 7)],
            Usage(153, 20, 40, 7, 181.0, "api_equivalent", None),
        ),
        (
            [("run-1", 7, 1)],
            [("run-1", 7), ("run-9", 9)],
            Usage(73, 10, 20, 7, 181.0, "api_equivalent", None),
        ),
        (
            [("run-1", 7, 1)],
            [("run-1", None)],
            Usage(73, 10, 20, 7, 181.0, "api_equivalent", None),
        ),
        (
            [("run-1", 7, 2)],
            [("run-1", None), ("run-1", None)],
            Usage(153, 20, 40, 7, 160.0, "api_equivalent", None),
        ),
        (
            [("run-1", None, 2)],
            [("run-1", 5)],
            Usage(75, 10, 20, 5, 175.0, "api_equivalent", None),
        ),
        (
            [("run-1", 7, 2)],
            [("run-1", None)],
            Usage(73, 10, 20, 7, 80.0, "api_equivalent", None),
        ),
    ],
    ids=(
        "extra-completions-of-a-run-are-counted",
        "run-without-logged-calls-keeps-stream-tokens",
        "completion-of-another-run-is-not-counted",
        "stream-with-more-calls-than-logged-keeps-stream-tokens",
        "unlogged-cache-writes-take-the-stream-total-left-over",
        "aggregate-cache-writes-survive-ambiguous-per-call-attribution",
        "incomplete-session-log-does-not-take-stream-cache-write-residual",
    ),
)
def test_turn_tokens_come_from_the_more_complete_source_of_each_run_once(
    tmp_path: Path,
    runs: list[tuple[str, int | None, int]],
    completions: list[tuple[str, int | None]],
    expected: Usage,
) -> None:
    parser = _parser_over_session_log(tmp_path, completions)

    signals = _signals_with_runs(parser, runs)

    assert _of_type(signals, UsageReported) == [UsageReported(expected)]


def test_completions_of_a_run_known_only_from_its_records_are_priced(tmp_path: Path) -> None:
    parser = _parser_over_session_log(tmp_path, [(_FIRST_COMMAND_ID, 7)])
    lines = [
        line
        for line in _fixture_lines("turn_first")
        if json.loads(line).get(RECORD_PAYLOAD_TYPE_KEY) != RUN_USAGE_TYPE
    ]

    signals = [signal for line in lines for signal in parser.feed(line)]
    signals.extend(parser.finish(_EXIT_OK, ""))

    assert _of_type(signals, UsageReported) == [
        UsageReported(Usage(73, 10, 20, 7, 181.0, "api_equivalent", None))
    ]


def test_resumed_turn_adds_cache_writes_to_prior_usage_and_excludes_them_from_input() -> None:
    initial_usage = Usage(1_000, 50, 30, 11, None, COST_BASIS_UNKNOWN, 40.0)
    lines = _rewrite(
        _fixture_lines("turn_first"),
        RUN_USAGE_TYPE,
        models=[
            {
                "model": "muse-ember-1.0",
                "input_tokens": 100,
                "cached_tokens": 20,
                "cache_write_tokens": 7,
                "output_tokens": 10,
            }
        ],
    )

    assert _of_type(_signals(lines, initial_usage=initial_usage), UsageReported) == [
        UsageReported(Usage(1_073, 60, 50, 18, None, COST_BASIS_UNKNOWN, 40.0))
    ]


_FIXTURE_ALLOWANCE = _first_record(_fixture_lines("turn_first"), RUN_USAGE_TYPE)[
    RECORD_PAYLOAD_KEY
]["allowance"]
_CAPPED_ALLOWANCE = {
    **_FIXTURE_ALLOWANCE,
    "window": {**_FIXTURE_ALLOWANCE["window"], "used_percent": 150},
}
_OBSERVED_AT = _instant(_AS_OF_MS)
_FIVE_HOUR = QuotaWindow(QUOTA_WINDOW_FIVE_HOUR, 8.0, _instant(_FIVE_HOUR_RESET_MS), _OBSERVED_AT)
_SEVEN_DAY = QuotaWindow(QUOTA_WINDOW_SEVEN_DAY, 2.0, _instant(_SEVEN_DAY_RESET_MS), _OBSERVED_AT)


@pytest.mark.parametrize(
    ("allowance", "windows"),
    [
        (_FIXTURE_ALLOWANCE, (_FIVE_HOUR, _SEVEN_DAY)),
        (_CAPPED_ALLOWANCE, (replace(_FIVE_HOUR, used_pct=100.0), _SEVEN_DAY)),
        (None, None),
    ],
    ids=("reported-windows", "percentage-capped-at-100", "no-allowance"),
)
def test_allowance_windows_are_reported_as_five_hour_and_seven_day(
    allowance: object, windows: tuple[QuotaWindow, ...] | None
) -> None:
    lines = _rewrite(_fixture_lines("turn_first"), RUN_USAGE_TYPE, allowance=allowance)

    reports = _of_type(_signals(lines), QuotaReported)

    assert reports == ([QuotaReported(windows)] if windows is not None else [])


@pytest.mark.parametrize(
    ("fixture", "reason", "kind"),
    [
        ("turn_auth_rejected", None, FailureKind.AUTH),
        ("turn_unknown_model", None, FailureKind.OTHER),
        ("turn_step_cap", None, FailureKind.OTHER),
        ("turn_auth_rejected", "stream reset by peer", FailureKind.UNKNOWN),
    ],
    ids=("rejected-key", "unknown-model", "step-cap", "unrecognised-text"),
)
def test_failed_terminal_is_classified_from_its_reason(
    fixture: str, reason: str | None, kind: FailureKind
) -> None:
    lines = _fixture_lines(fixture)
    if reason is not None:
        lines = _rewrite(lines, RUN_TERMINAL_FAILED_TYPE, reason=reason)

    [failure] = _failures(_signals(lines, _EXIT_FAILED, _fixture_stderr(fixture)))

    assert failure.kind is kind


_QUOTA_OBSERVED_AT = datetime(2026, 10, 13, 12, tzinfo=UTC)
_RECONSTRUCTED_QUOTA_RESET = datetime(2026, 10, 13, 22, 31, 16, tzinfo=UTC)


def test_reconstructed_exec_quota_failure_carries_the_reset_it_names() -> None:
    lines = _fixture_lines("turn_quota_failure_reconstructed")
    reason = _first_record(lines, RUN_TERMINAL_FAILED_TYPE)[RECORD_PAYLOAD_KEY]["reason"]
    clock = FakeClock(_QUOTA_OBSERVED_AT)
    parser = MuseTurnParser(clock, ResetTimeParser(clock), _no_log_watch())
    signals = [signal for line in lines for signal in parser.feed(line)]
    signals.extend(parser.finish(_EXIT_FAILED, ""))

    assert _failures(signals) == [TurnFailed(FailureKind.QUOTA, reason, _RECONSTRUCTED_QUOTA_RESET)]


_MISSING_CREDENTIALS_STDERR = _fixture_stderr("turn_missing_credentials")
_SIGTERM_STDERR = _fixture_stderr("turn_stopped")


@pytest.mark.parametrize(
    ("fixture", "exit_code", "stderr", "interrupted", "kind"),
    [
        (
            "turn_missing_credentials",
            _EXIT_FAILED,
            _MISSING_CREDENTIALS_STDERR,
            False,
            FailureKind.UNKNOWN,
        ),
        ("turn_stopped", _EXIT_SIGTERM, _SIGTERM_STDERR, True, None),
        ("turn_stopped", _EXIT_SIGTERM, _SIGTERM_STDERR, False, FailureKind.UNKNOWN),
        ("turn_stopped", _EXIT_FAILED, "some unrecognised crash", False, FailureKind.UNKNOWN),
    ],
    ids=(
        "missing-credentials-no-record",
        "sigterm-interrupted",
        "sigterm-not-interrupted",
        "unrecognised-stderr",
    ),
)
def test_turn_without_terminal_record_fails_only_when_not_interrupted(
    fixture: str,
    exit_code: int,
    stderr: str,
    interrupted: bool,
    kind: FailureKind | None,
) -> None:
    signals = _signals(_fixture_lines(fixture), exit_code, stderr, interrupted=interrupted)
    failures = _failures(signals)

    assert [failure.kind for failure in failures] == ([kind] if kind is not None else [])
    assert all(stderr in failure.message for failure in failures)
    assert _of_type(signals, TurnEnded) == []


_TURN_FIRST = _fixture_lines("turn_first")
_TRUNCATED_LINE = _TURN_FIRST[-1][: len(_TURN_FIRST[-1]) // 2]


@pytest.mark.parametrize(
    ("lines", "interrupted", "kind"),
    [
        ([*_TURN_FIRST, ""], False, None),
        ([*_TURN_FIRST, _TRUNCATED_LINE], False, FailureKind.UNKNOWN),
        ([*_TURN_FIRST, "[]"], False, FailureKind.UNKNOWN),
        (
            _rewrite(_TURN_FIRST, RUN_USAGE_TYPE, models="muse-ember-1.0"),
            False,
            FailureKind.UNKNOWN,
        ),
        ([*_TURN_FIRST, _TRUNCATED_LINE], True, None),
    ],
    ids=(
        "blank-line-ignored",
        "truncated-record",
        "non-object-record",
        "non-list-models",
        "truncated-record-after-sigterm",
    ),
)
def test_malformed_records_fail_the_turn_unless_interrupted(
    lines: list[str], interrupted: bool, kind: FailureKind | None
) -> None:
    failures = _failures(_signals(lines, interrupted=interrupted))

    assert [failure.kind for failure in failures] == ([kind] if kind is not None else [])


@pytest.mark.parametrize(
    ("prompt_tokens", "window_tokens", "previous", "expected"),
    [
        (None, _CONTEXT_WINDOW, 40.0, 40.0),
        (250, _CONTEXT_WINDOW, None, 25.0),
        (1500, _CONTEXT_WINDOW, 40.0, 100.0),
        (250, None, 40.0, None),
        (None, None, 40.0, None),
    ],
    ids=(
        "no-estimate-keeps-previous",
        "estimate-is-share-of-window",
        "over-window-is-capped",
        "unknown-window-drops-previous",
        "unknown-window-without-estimate-drops-previous",
    ),
)
def test_context_usage_is_the_latest_estimate_over_the_window(
    prompt_tokens: int | None,
    window_tokens: int | None,
    previous: float | None,
    expected: float | None,
) -> None:
    assert context_pct(prompt_tokens, window_tokens, previous) == expected


def test_records_outside_the_mapping_produce_no_signal() -> None:
    clock = FakeClock(_NOW)
    parser = MuseTurnParser(clock, ResetTimeParser(clock), _no_log_watch())
    output = _first_record(_fixture_lines("turn_first"), RUN_OUTPUT_DELTA_TYPE)
    parser.feed(_fixture_lines("turn_first")[0])

    signals = parser.feed(json.dumps({**output, RECORD_PAYLOAD_TYPE_KEY: "run.future.kind"}))

    assert signals == []


_INVALID_PERCENTAGES = (10**400, float("inf"), float("-inf"), float("nan"))
_INVALID_PERCENTAGE_IDS = ("integer-overflow", "positive-infinity", "negative-infinity", "nan")


@pytest.mark.parametrize("used_percent", _INVALID_PERCENTAGES, ids=_INVALID_PERCENTAGE_IDS)
def test_invalid_allowance_percentage_fails_turn_as_malformed(used_percent: Any) -> None:
    clock = FakeClock(LONG_AGO)
    parser = MuseTurnParser(clock, ResetTimeParser(clock), _no_log_watch())
    line = json.dumps(
        {
            RECORD_STREAM_KEY: {
                STREAM_KIND_KEY: STREAM_KIND_SESSION,
                STREAM_ID_KEY: _FIRST_SESSION_ID,
            },
            RECORD_PAYLOAD_TYPE_KEY: RUN_USAGE_TYPE,
            RECORD_PAYLOAD_KEY: {
                "models": [],
                "allowance": {
                    "as_of_ms": 0,
                    "window": {"used_percent": used_percent},
                },
            },
        }
    )

    assert parser.feed(line) == [SessionStarted(_FIRST_SESSION_ID)]
    assert [failure.kind for failure in _failures(parser.finish(_EXIT_OK, ""))] == [
        FailureKind.UNKNOWN
    ]


def test_prices_runtime_model_from_recorded_usage(tmp_path: Path) -> None:
    clock = FakeClock(_NOW)
    session_id = _FIRST_SESSION_ID
    log_path = tmp_path / "sessions" / "2026" / "11" / "12" / session_id / "session.jsonl"
    log_path.parent.mkdir(parents=True)
    log_path.write_text(
        _completion_record(
            0,
            _FIRST_COMMAND_ID,
            {
                "model": "muse-ember-1.0",
                "usage": {
                    "input_tokens": 32358,
                    "cached_tokens": 0,
                    "output_tokens": 18,
                },
            },
        )
        + "\n",
        encoding="utf-8",
    )
    watch = SessionWatch(tmp_path, None, ContextWindow(None), NO_SESSION_LOG_MARK)
    parser = MuseTurnParser(
        clock,
        ResetTimeParser(clock),
        watch,
        prices={
            "meta/muse-ember": {
                "pricing": {
                    "prompt": "1",
                    "completion": "2",
                    "input_cache_read": "3",
                    "input_cache_write": "4",
                }
            }
        },
        pricer=priced_usage,
    )
    for line in _fixture_lines("turn_first"):
        parser.feed(line)
    usages = [signal.usage for signal in parser.finish(0, "") if isinstance(signal, UsageReported)]
    assert usages[0].cost_usd == 32358 + 18 * 2
    assert usages[0].cost_basis == "api_equivalent"


@pytest.mark.parametrize(
    ("models", "session_lines", "expected"),
    [
        (
            [
                {
                    "model": "muse-ember-1.0",
                    "input_tokens": 100,
                    "cached_tokens": 0,
                    "output_tokens": 10,
                    "calls": 1,
                }
            ],
            [],
            None,
        ),
        (
            [
                {
                    "model": "muse-ember-1.0",
                    "input_tokens": 100,
                    "cached_tokens": 0,
                    "output_tokens": 10,
                }
            ],
            [
                {
                    "kind": "model_completed",
                    "model": "muse-ember-1.0",
                    "usage": {
                        "input_tokens": 100,
                        "cached_tokens": 0,
                        "output_tokens": 10,
                    },
                }
            ],
            120.0,
        ),
    ],
    ids=("zero-completions-vs-one-call", "unknown-stream-call-count"),
)
def test_prices_leave_cost_unknown_only_without_logged_calls(
    tmp_path: Path,
    models: list[dict[str, object]],
    session_lines: list[dict[str, object]],
    expected: float | None,
) -> None:
    clock = FakeClock(_NOW)
    session_id = _FIRST_SESSION_ID
    log_path = tmp_path / "sessions" / "2026" / "11" / "12" / session_id / "session.jsonl"
    log_path.parent.mkdir(parents=True)
    lines = "\n".join(
        _completion_record(index, _FIRST_COMMAND_ID, event)
        for index, event in enumerate(session_lines)
    )
    log_path.write_text(lines + ("\n" if lines else ""), encoding="utf-8")
    watch = SessionWatch(tmp_path, None, ContextWindow(None), NO_SESSION_LOG_MARK)
    parser = MuseTurnParser(
        clock,
        ResetTimeParser(clock),
        watch,
        prices={
            "meta/muse-ember": {
                "pricing": {
                    "prompt": "1",
                    "completion": "2",
                    "input_cache_read": "3",
                    "input_cache_write": "4",
                }
            }
        },
        pricer=priced_usage,
    )
    for line in _fixture_lines("turn_first"):
        feed_line = line
        if json.loads(line).get(RECORD_PAYLOAD_TYPE_KEY) == RUN_USAGE_TYPE:
            feed_line = _with_fields(line, models=models, allowance=None)
        parser.feed(feed_line)
    usages = [signal.usage for signal in parser.finish(0, "") if isinstance(signal, UsageReported)]
    if expected is None:
        assert usages[0].cost_usd is None
        assert usages[0].cost_basis == COST_BASIS_UNKNOWN
    else:
        assert usages[0].cost_usd == expected
        assert usages[0].cost_basis == "api_equivalent"
