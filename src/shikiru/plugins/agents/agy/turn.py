"""Antigravity CLI `stream-json` turn parser."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from shikiru.agents.contracts import (
    COST_BASIS_UNKNOWN,
    PERCENT,
    RUNTIME_DEFAULT_MODEL,
    TOOL_DETAIL_MAX_CHARS,
    AgentSignal,
    Compacted,
    FailureKind,
    Message,
    SessionStarted,
    TokenCounts,
    ToolFinished,
    ToolKind,
    ToolOutcome,
    ToolStarted,
    TurnEnded,
    TurnFailed,
    Usage,
    UsageReported,
)
from shikiru.agents.sdk.cache_writes import resolve_cache_writes
from shikiru.agents.sdk.turn import (
    EMPTY_OUTPUT,
    TurnProcess,
    TurnProcessResult,
    TurnProcessSequence,
    write_prompt_if_missing,
)
from shikiru.plugins.agents.agy.home import agy_home
from shikiru.plugins.agents.agy.options import (
    AGY_COMMAND,
    AGY_VENDOR,
    AUTO_COMPACT_OVERRIDE_ENV_VAR,
    COMPACT_PROMPT,
    CONVERSATION_FLAG,
    EFFORT_FLAG,
    MODEL_FLAG,
    OUTPUT_FORMAT_FLAG,
    PRINT_FLAG,
    PROMPT_FILENAME,
    STREAM_JSON_VALUE,
    auto_compact_override,
)
from shikiru.plugins.agents.agy.pricing import priced_name
from shikiru.plugins.agents.agy.sandbox import sandboxed_args, turn_roots
from shikiru.plugins.agents.agy.transcript import (
    last_call_context_tokens,
    priced_calls,
    transcript_records,
    usage_record_count,
)
from shikiru.plugins.agents.agy.window import TurnWindow

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime
    from pathlib import Path
    from typing import Any

    from shikiru.agents.contracts import PriceUsage, TurnSpec
    from shikiru.clock import Clock

_EVENT_KEY = "event"
_INIT_EVENT = "init"
_STEP_UPDATE_EVENT = "step_update"
_RESULT_EVENT = "result"
_CONVERSATION_ID_KEY = "conversation_id"
_STEP_UPDATE_KEY = "step_update"
_STEP_TYPE_KEY = "step_type"
_STEP_INDEX_KEY = "step_index"
_STATE_KEY = "state"
_TEXT_DELTA_KEY = "text_delta"
_TOOL_NAME_KEY = "tool_name"
_TOOL_INFO_KEY = "tool_info"
_TOOL_PARAMETERS_KEY = "parameters"
_TOOL_OUTPUT_KEY = "output"
_TOOL_ERROR_KEY = "error"
_TOOL_ERROR_MESSAGE_KEY = "message"
_RESULT_KEY = "result"
_RESULT_STATUS_KEY = "status"
_RESULT_RESPONSE_KEY = "response"
_RESULT_ERROR_KEY = "error"
_STATUS_SUCCESS = "SUCCESS"
_STATUS_ERROR = "ERROR"
_STEP_USER_INPUT = "user_input"
_STEP_AGENT_RESPONSE = "agent_response"
_STEP_TOOL = "tool"
_STEP_CHECKPOINT = "checkpoint"
_STATE_ACTIVE = "ACTIVE"
_STATE_DONE = "DONE"
_STATE_ERROR = "ERROR"
_USAGE_KEY = "usage"
_INPUT_TOKENS_KEY = "input_tokens"
_OUTPUT_TOKENS_KEY = "output_tokens"
_CACHE_READ_TOKENS_KEY = "cache_read_tokens"
_CACHE_WRITE_TOKENS_KEY = "cache_write_tokens"
_INTERRUPTED_TEXT = "interrupted"
_MALFORMED_MESSAGE = "Antigravity CLI emitted malformed JSONL"
_NO_TERMINAL_MESSAGE = "Antigravity CLI turn ended without a terminal record"
_AUTH_TEXTS = ("not logged in", "not authenticated", "unauthorized", "invalid credentials")
_QUOTA_TEXTS = ("quota", "rate limit", "resource exhausted", "resource_exhausted")
_CONTEXT_OVERFLOW_TEXTS = (
    "context length",
    "context window",
    "context_length_exceeded",
    "too many tokens",
)
_OTHER_TEXTS = (
    "not recognized",
    "conflicts with",
    "invalid model selection",
    *_CONTEXT_OVERFLOW_TEXTS,
)
_UNAVAILABLE_TEXTS = (
    "overloaded",
    "temporarily unavailable",
    "service unavailable",
    "internal error",
)
_RATE_LIMIT_STATUS_PATTERN = re.compile(r"\b429\b")
_RESETS_IN_PATTERN = re.compile(
    r"resets in\s+(?:(?P<hours>\d+)h)?(?:(?P<minutes>\d+)m)?(?P<seconds>\d+)s",
    re.IGNORECASE,
)
_EXIT_CODE_PATTERN = re.compile(r"Command exited with code (?P<code>-?\d+)\.")
_COMMAND_OUTPUT_HEADER = "Command output:"
_NOT_COMPACTED_DETAIL = "no compaction was recorded"
_COMPACTION_FAILED_PREFIX = "compaction did not complete: "
_COMMAND_LINE_KEY = "CommandLine"
_DETAIL_KEYS = (_COMMAND_LINE_KEY, "Path", "Query")


class _MalformedRecordError(Exception):
    pass


class _FailedRun(NamedTuple):
    reason: str


@dataclass(frozen=True)
class _PendingTool:
    """One started `step_update` tool step awaiting its completion."""

    name: str
    detail: str = ""


class AgyTurnParser:
    """Map Antigravity CLI `stream-json` records into signals, holding the terminal until finish."""

    def __init__(
        self,
        clock: Clock,
        initial_usage: Usage | None = None,
        *,
        session_id: str | None = None,
        home: Path | None = None,
        prices: Mapping[str, Any] | None = None,
        pricer: PriceUsage | None = None,
        model_map: Mapping[str, str] | None = None,
        compaction_of: TurnFailed | None = None,
        context_window: int | None = None,
        announcements: Sequence[AgentSignal] = (),
    ) -> None:
        self._clock = clock
        self._initial_usage = initial_usage or Usage(0, 0, 0, 0, None, COST_BASIS_UNKNOWN, None)
        self._pricer = pricer
        self._prices = prices or {}
        self._home = home or agy_home()
        self._session_id = session_id
        self._model_map = model_map or {}
        self._compaction_of = compaction_of
        self._context_window = context_window
        self._announcements = tuple(announcements)
        self._initial_record_count = self._snapshot_record_count()
        self._input_tokens = 0
        self._output_tokens = 0
        self._cache_read_tokens = 0
        self._cache_write_tokens = 0
        self._usage_steps = 0
        self._cache_write_steps = 0
        self._usage_seen = False
        self._pending_tools: dict[int, _PendingTool] = {}
        self._compacted_steps: set[int] = set()
        self._terminal: TurnEnded | _FailedRun | None = None
        self._malformed = False
        self._init_seen = False

    def feed(self, line: str) -> list[AgentSignal]:
        if not line.strip():
            return []
        record = self._record(line)
        if record is None:
            return []
        event = record.get(_EVENT_KEY)
        if event == _INIT_EVENT:
            return self._dispatch(record, self._init_signals)
        if event == _STEP_UPDATE_EVENT:
            return self._dispatch(record, self._step_signals)
        if event == _RESULT_EVENT:
            return self._dispatch(record, self._result_signals)
        return []

    def _record(self, line: str) -> Mapping[str, Any] | None:
        try:
            record = _mapping(json.loads(line))
        except json.JSONDecodeError, _MalformedRecordError:
            self._malformed = True
            return None
        if not isinstance(record.get(_EVENT_KEY), str):
            self._malformed = True
            return None
        return record

    def _dispatch(
        self,
        record: Mapping[str, Any],
        handler: Callable[[Mapping[str, Any]], Sequence[AgentSignal]],
    ) -> list[AgentSignal]:
        try:
            return list(handler(record))
        except _MalformedRecordError:
            self._malformed = True
            return []

    def finish(
        self, exit_code: int, stderr: str, *, interrupted: bool = False
    ) -> list[AgentSignal]:
        signals = self._finish_signals(exit_code, stderr, interrupted=interrupted)
        if self._compaction_of is None:
            return signals
        return _compaction_outcome(
            signals, self._compaction_of, compacted=bool(self._compacted_steps)
        )

    def _finish_signals(
        self, exit_code: int, stderr: str, *, interrupted: bool
    ) -> list[AgentSignal]:
        unfinished: list[AgentSignal] = [
            ToolFinished(tool.name, None, None) for tool in self._pending_tools.values()
        ]
        if self._malformed and not interrupted:
            return [*unfinished, _malformed_failure()]
        return [
            *unfinished,
            *self._usage_reports(),
            *self._terminal_signals(exit_code, stderr, interrupted=interrupted),
        ]

    def _init_signals(self, record: Mapping[str, Any]) -> list[AgentSignal]:
        if self._init_seen:
            return []
        session_id = _text(record, _CONVERSATION_ID_KEY)
        self._init_seen = True
        self._session_id = session_id
        return [SessionStarted(session_id), *self._announcements]

    def _snapshot_record_count(self) -> int | None:
        if self._session_id is None:
            return 0
        records = transcript_records(self._home, self._session_id)
        return None if records is None else usage_record_count(records)

    def _step_signals(self, record: Mapping[str, Any]) -> list[AgentSignal]:
        step = _mapping(record.get(_STEP_UPDATE_KEY))
        step_type = step.get(_STEP_TYPE_KEY)
        if not isinstance(step_type, str):
            raise _MalformedRecordError
        self._accumulate_usage(step)
        if step_type == _STEP_AGENT_RESPONSE:
            return self._agent_response_signals(step)
        if step_type == _STEP_TOOL:
            return self._tool_signals(step)
        if step_type == _STEP_CHECKPOINT and step.get(_STATE_KEY) == _STATE_DONE:
            return self._checkpoint_signals(step)
        return []

    def _agent_response_signals(self, step: Mapping[str, Any]) -> list[AgentSignal]:
        delta = step.get(_TEXT_DELTA_KEY)
        if delta is None:
            return []
        if not isinstance(delta, str):
            raise _MalformedRecordError
        return [Message(delta)]

    def _tool_signals(self, step: Mapping[str, Any]) -> list[AgentSignal]:
        step_index = _index(step, _STEP_INDEX_KEY)
        state = step.get(_STATE_KEY)
        name = step.get(_TOOL_NAME_KEY)
        if not isinstance(name, str) or not name:
            raise _MalformedRecordError
        if state == _STATE_ACTIVE:
            return self._tool_started(step_index, name, step)
        pending = self._pending_tools.pop(step_index, None)
        signals: list[AgentSignal] = []
        if pending is None:
            signals.append(self._started(name, step))
        if state == _STATE_ERROR:
            signals.append(ToolFinished(name, ToolOutcome.FAILURE, None, self._tool_error(step)))
        elif state == _STATE_DONE:
            signals.append(ToolFinished(name, *self._tool_result(step)))
        else:
            raise _MalformedRecordError
        return signals

    def _tool_started(
        self, step_index: int, name: str, step: Mapping[str, Any]
    ) -> list[AgentSignal]:
        if step_index in self._pending_tools:
            return []
        signal = self._started(name, step)
        self._pending_tools[step_index] = _PendingTool(name, signal.detail)
        return [signal]

    def _started(self, name: str, step: Mapping[str, Any]) -> ToolStarted:
        return ToolStarted(
            name,
            self._tool_detail_from_step(step),
            tool_kind(name),
            _tool_invocation(step),
        )

    def _tool_detail_from_step(self, step: Mapping[str, Any]) -> str:
        typed = _tool_parameters(step)
        for key in _DETAIL_KEYS:
            value = typed.get(key)
            if isinstance(value, str) and value:
                return _first_line(value)[:TOOL_DETAIL_MAX_CHARS]
        return ""

    def _tool_error(self, step: Mapping[str, Any]) -> str:
        info = _mapping(step.get(_TOOL_INFO_KEY, {}))
        error = info.get(_TOOL_ERROR_KEY)
        if not isinstance(error, Mapping):
            return ""
        typed = cast("Mapping[str, Any]", error)
        message = typed.get(_TOOL_ERROR_MESSAGE_KEY)
        return _first_line(message)[:TOOL_DETAIL_MAX_CHARS] if isinstance(message, str) else ""

    def _tool_result(self, step: Mapping[str, Any]) -> tuple[ToolOutcome | None, int | None, str]:
        info = _mapping(step.get(_TOOL_INFO_KEY, {}))
        output = info.get(_TOOL_OUTPUT_KEY)
        if not isinstance(output, str):
            return None, None, ""
        match = _EXIT_CODE_PATTERN.search(output)
        if match is None:
            return None, None, _first_line(output)[:TOOL_DETAIL_MAX_CHARS]
        exit_code = int(match.group("code"))
        body = output[match.end() :].strip()
        body = body.removeprefix(_COMMAND_OUTPUT_HEADER)
        detail = _first_line(body)[:TOOL_DETAIL_MAX_CHARS]
        outcome = ToolOutcome.SUCCESS if exit_code == 0 else ToolOutcome.FAILURE
        return outcome, exit_code, detail

    def _checkpoint_signals(self, step: Mapping[str, Any]) -> list[AgentSignal]:
        step_index = _index(step, _STEP_INDEX_KEY)
        if step_index in self._compacted_steps:
            return []
        self._compacted_steps.add(step_index)
        return [Compacted()]

    def _result_signals(self, record: Mapping[str, Any]) -> list[AgentSignal]:
        result = _mapping(record.get(_RESULT_KEY))
        status = result.get(_RESULT_STATUS_KEY)
        if status == _STATUS_SUCCESS:
            self._terminal = TurnEnded(_text(result, _RESULT_RESPONSE_KEY))
        elif status == _STATUS_ERROR:
            self._terminal = _FailedRun(_text(result, _RESULT_ERROR_KEY))
        else:
            raise _MalformedRecordError
        return []

    def _accumulate_usage(self, step: Mapping[str, Any]) -> None:
        usage = step.get(_USAGE_KEY)
        if usage is None:
            return
        values = _mapping(usage)
        self._input_tokens += _count(values, _INPUT_TOKENS_KEY)
        self._output_tokens += _count(values, _OUTPUT_TOKENS_KEY)
        self._cache_read_tokens += _count(values, _CACHE_READ_TOKENS_KEY)
        self._usage_steps += 1
        cache_write = values.get(_CACHE_WRITE_TOKENS_KEY)
        if type(cache_write) is int and cache_write >= 0:
            self._cache_write_tokens += cache_write
            self._cache_write_steps += 1
        self._usage_seen = True

    def _usage_reports(self) -> list[AgentSignal]:
        if not self._usage_seen:
            return []
        base = self._initial_usage
        usage = Usage(
            base.input_tokens + self._input_tokens,
            base.output_tokens + self._output_tokens,
            base.cache_read_tokens + self._cache_read_tokens,
            base.cache_write_tokens + self._cache_write_tokens,
            None,
            COST_BASIS_UNKNOWN,
            self._context_used_pct(),
        )
        return [UsageReported(self._price_usage(usage))]

    def _context_used_pct(self) -> float | None:
        if self._context_window is None or self._initial_record_count is None:
            return None
        records = transcript_records(self._home, self._session_id)
        if records is None:
            return None
        tokens = last_call_context_tokens(records, self._initial_record_count)
        if tokens is None:
            return None
        return tokens / self._context_window * PERCENT

    def _price_usage(self, usage: Usage) -> Usage:
        if self._pricer is None:
            return usage
        return self._pricer(
            self._initial_usage, usage, self._prices, AGY_VENDOR, self._attributable_calls()
        )

    def _attributable_calls(self) -> list[tuple[str, TokenCounts]]:
        if self._initial_record_count is None:
            return []
        records = transcript_records(self._home, self._session_id)
        if records is None:
            return []
        calls = priced_calls(records, self._initial_record_count)
        reported_cache_writes = self._reported_cache_writes()
        writes = resolve_cache_writes(
            reported_cache_writes if len(calls) == self._usage_steps else None,
            [call.cache_write_tokens for call in calls],
        )
        return [
            (
                priced_name(call.model, self._model_map, self._prices),
                TokenCounts(call.input_tokens, call.output_tokens, call.cache_read_tokens, written),
            )
            for call, written in zip(calls, writes, strict=True)
        ]

    def _reported_cache_writes(self) -> int | None:
        if not self._usage_seen or self._cache_write_steps != self._usage_steps:
            return None
        return self._cache_write_tokens

    def _terminal_signals(
        self, exit_code: int, stderr: str, *, interrupted: bool
    ) -> list[AgentSignal]:
        if isinstance(self._terminal, TurnEnded):
            return [self._terminal]
        if isinstance(self._terminal, _FailedRun):
            if self._terminal.reason.strip() == _INTERRUPTED_TEXT and interrupted:
                return []
            return [classify_failure(self._terminal.reason, self._clock.now())]
        if interrupted:
            return []
        tail = stderr or EMPTY_OUTPUT
        return [
            TurnFailed(
                FailureKind.UNKNOWN,
                f"{_NO_TERMINAL_MESSAGE}; process exited with status {exit_code}; "
                f"stderr tail: {tail}",
                None,
            )
        ]


class AgyTurnSequence(TurnProcessSequence):
    """Build Antigravity CLI's process-per-turn invocations, with one compaction-and-retry.

    A context overflow compacts the conversation with the native `/compact` prompt and retries
    the turn once. A compaction that does not record a completed checkpoint leaves the overflow
    as the turn's failure, and a retry that overflows again is not compacted a second time.
    """

    def __init__(
        self,
        *,
        args: Sequence[str],
        base_environment: Mapping[str, str],
        clock: Clock,
        compact_at_pct: float,
        home: Path | None = None,
        prices: Mapping[str, Any] | None = None,
        pricer: PriceUsage | None = None,
        model_map: Mapping[str, str] | None = None,
        sandboxed: bool = False,
        window: TurnWindow | None = None,
    ) -> None:
        self._args = tuple(args)
        self._sandboxed = sandboxed
        self._base_environment = base_environment
        self._clock = clock
        self._compact_at_pct = compact_at_pct
        self._home = home or agy_home()
        self._prices = prices or {}
        self._pricer = pricer
        self._model_map = model_map or {}
        self._window = window or TurnWindow(None)
        self._announcements = self._window.signals
        self._session_id: str | None = None
        self._usage: Usage | None = None
        self._recovered = False
        self._compacting: TurnFailed | None = None

    def start(self, spec: TurnSpec) -> TurnProcess:
        self._session_id = spec.session_id
        self._usage = spec.usage
        write_prompt_if_missing(spec.turn_dir / PROMPT_FILENAME, spec.prompt)
        return self._process(spec, anchored_prompt(spec.cwd, spec.prompt))

    def advance(self, spec: TurnSpec, previous: TurnProcessResult) -> TurnProcess | None:
        self._remember_state(previous.signals)
        if self._compacting is not None:
            self._compacting = None
            if _compacted(previous.signals):
                return self._process(spec, anchored_prompt(spec.cwd, spec.prompt))
            return None
        overflow = _context_overflow(previous.signals)
        if overflow is None or self._recovered or self._session_id is None:
            return None
        self._recovered = True
        self._compacting = overflow
        return self._process(spec, COMPACT_PROMPT, compaction_of=overflow)

    def _process(
        self, spec: TurnSpec, prompt: str, *, compaction_of: TurnFailed | None = None
    ) -> TurnProcess:
        environment = {
            **self._base_environment,
            **spec.env,
            AUTO_COMPACT_OVERRIDE_ENV_VAR: auto_compact_override(self._compact_at_pct),
        }
        announcements, self._announcements = self._announcements, ()
        parser = AgyTurnParser(
            self._clock,
            self._usage,
            session_id=self._session_id,
            home=self._home,
            prices=self._prices,
            pricer=self._pricer,
            model_map=self._model_map,
            compaction_of=compaction_of,
            context_window=self._window.tokens,
            announcements=announcements,
        )
        return TurnProcess(
            argv=self._argv(spec, prompt),
            cwd=spec.cwd,
            env=environment,
            parser=parser,
        )

    def _argv(self, spec: TurnSpec, prompt: str) -> tuple[str, ...]:
        argv: list[str] = [AGY_COMMAND, OUTPUT_FORMAT_FLAG, STREAM_JSON_VALUE]
        if spec.rung.model != RUNTIME_DEFAULT_MODEL:
            argv.extend((MODEL_FLAG, spec.rung.model))
        if spec.rung.effort is not None:
            argv.extend((EFFORT_FLAG, spec.rung.effort))
        if self._session_id is not None:
            argv.extend((CONVERSATION_FLAG, self._session_id))
        argv.extend(self._session_args(spec))
        argv.extend((PRINT_FLAG, prompt))
        return tuple(argv)

    def _session_args(self, spec: TurnSpec) -> tuple[str, ...]:
        if not self._sandboxed:
            return self._args
        return sandboxed_args(self._args, turn_roots(spec.cwd, spec.run_dir, spec.add_dirs))

    def _remember_state(self, signals: Sequence[AgentSignal]) -> None:
        for signal in signals:
            if isinstance(signal, SessionStarted):
                self._session_id = signal.session_id
            elif isinstance(signal, UsageReported):
                self._usage = signal.usage


def _context_overflow(signals: Sequence[AgentSignal]) -> TurnFailed | None:
    for signal in reversed(signals):
        if isinstance(signal, TurnFailed) and is_context_overflow(signal.message):
            return signal
    return None


def _compacted(signals: Sequence[AgentSignal]) -> bool:
    return any(isinstance(signal, Compacted) for signal in signals) and any(
        isinstance(signal, TurnEnded) for signal in signals
    )


def _compaction_outcome(
    signals: Sequence[AgentSignal], overflow: TurnFailed, *, compacted: bool
) -> list[AgentSignal]:
    """Report a compaction as its turn's success only when it recorded a checkpoint and ended."""
    rest = [signal for signal in signals if not isinstance(signal, TurnEnded | TurnFailed)]
    terminal = next(
        (signal for signal in reversed(signals) if isinstance(signal, TurnEnded | TurnFailed)),
        None,
    )
    if compacted and isinstance(terminal, TurnEnded):
        return [*rest, terminal]
    detail = terminal.message if isinstance(terminal, TurnFailed) else _NOT_COMPACTED_DETAIL
    failure = f"{overflow.message}; {_COMPACTION_FAILED_PREFIX}{detail}"
    return [*rest, TurnFailed(overflow.kind, failure, None)]


def anchored_prompt(cwd: Path, prompt: str) -> str:
    """Return `prompt` prefixed with the task-worktree anchor for shell and Git commands."""
    worktree = str(cwd)
    return (
        f"Your task worktree is `{worktree}`. Run every shell and Git command from that directory, "
        f"for example with `git -C {worktree}`, and never run them in any other directory.\n\n"
        f"{prompt}"
    )


def is_context_overflow(reason: str) -> bool:
    """Return whether an Antigravity CLI failure text reports a conversation past its context."""
    return _contains(reason.lower(), _CONTEXT_OVERFLOW_TEXTS)


def classify_failure(reason: str, now: datetime) -> TurnFailed:
    """Classify an Antigravity CLI failure text."""
    lowered = reason.lower()
    if _contains(lowered, _AUTH_TEXTS):
        return TurnFailed(FailureKind.AUTH, reason, None)
    if _is_quota_failure(reason, lowered):
        return TurnFailed(FailureKind.QUOTA, reason, _quota_reset(reason, now))
    if _contains(lowered, _OTHER_TEXTS):
        return TurnFailed(FailureKind.OTHER, reason, None)
    if _contains(lowered, _UNAVAILABLE_TEXTS):
        return TurnFailed(FailureKind.UNAVAILABLE, reason, None)
    return TurnFailed(FailureKind.UNKNOWN, reason, None)


def _malformed_failure() -> TurnFailed:
    return TurnFailed(FailureKind.UNKNOWN, _MALFORMED_MESSAGE, None)


def _is_quota_failure(reason: str, lowered: str) -> bool:
    return bool(_RATE_LIMIT_STATUS_PATTERN.search(reason)) or _contains(lowered, _QUOTA_TEXTS)


def _quota_reset(reason: str, now: datetime) -> datetime | None:
    match = _RESETS_IN_PATTERN.search(reason)
    if match is None:
        return None
    hours = int(match.group("hours") or 0)
    minutes = int(match.group("minutes") or 0)
    seconds = int(match.group("seconds"))
    return now + timedelta(hours=hours, minutes=minutes, seconds=seconds)


def _contains(value: str, fragments: Sequence[str]) -> bool:
    return any(fragment in value for fragment in fragments)


def _tool_parameters(step: Mapping[str, Any]) -> Mapping[str, Any]:
    info = _mapping(step.get(_TOOL_INFO_KEY, {}))
    parameters = info.get(_TOOL_PARAMETERS_KEY)
    if not isinstance(parameters, Mapping):
        return {}
    return cast("Mapping[str, Any]", parameters)


def _tool_invocation(step: Mapping[str, Any]) -> str:
    command = _tool_parameters(step).get(_COMMAND_LINE_KEY)
    return command if isinstance(command, str) else ""


def _mapping(value: object) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _MalformedRecordError
    return cast("Mapping[str, Any]", value)


def _text(record: Mapping[str, Any], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise _MalformedRecordError
    return value


def _index(record: Mapping[str, Any], key: str) -> int:
    value = record.get(key)
    if type(value) is not int:
        raise _MalformedRecordError
    return value


def _count(record: Mapping[str, Any], key: str) -> int:
    value = record.get(key)
    if type(value) is not int:
        raise _MalformedRecordError
    return value


def _first_line(text: str) -> str:
    lines = text.strip().splitlines()
    lines = [line for line in lines if line.strip()]
    return lines[0] if lines else ""


_TOOL_KINDS = {
    "run_command": ToolKind.RAN,
    "view_file": ToolKind.READ,
    "read_file": ToolKind.READ,
    "list_dir": ToolKind.READ,
    "write_to_file": ToolKind.EDITED,
    "replace_file_content": ToolKind.EDITED,
    "multi_replace_file_content": ToolKind.EDITED,
    "sed_file": ToolKind.EDITED,
    "grep_search": ToolKind.SEARCHED,
    "search_web": ToolKind.SEARCHED,
    "search_marketplace": ToolKind.SEARCHED,
}


def tool_kind(name: str) -> ToolKind | None:
    """Return the timeline kind of one of this plugin's tool names, or `None` if unknown."""
    return _TOOL_KINDS.get(name)
