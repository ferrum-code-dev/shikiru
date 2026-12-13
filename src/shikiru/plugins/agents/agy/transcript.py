"""Antigravity CLI session transcript reading and per-call extraction."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, NamedTuple, cast

if TYPE_CHECKING:
    from pathlib import Path

_BRAIN_SUBDIRECTORY = "brain"
_SYSTEM_GENERATED_SUBDIRECTORY = ".system_generated"
_LOGS_SUBDIRECTORY = "logs"
_TRANSCRIPT_FILENAME = "transcript.jsonl"

_MODEL_FIELD = "model"
_INPUT_TOKENS_FIELD = "input_tokens"
_OUTPUT_TOKENS_FIELD = "output_tokens"
_CACHE_READ_TOKENS_FIELD = "cache_read_tokens"
_CACHE_WRITE_TOKENS_FIELD = "cache_write_tokens"


class TranscriptCall(NamedTuple):
    """One priceable model call, with a cache write count only when the transcript recorded one."""

    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int | None


def transcript_path(home: Path, session_id: str) -> Path:
    """Return the conversation's session transcript path under `home`."""
    return (
        home
        / _BRAIN_SUBDIRECTORY
        / session_id
        / _SYSTEM_GENERATED_SUBDIRECTORY
        / _LOGS_SUBDIRECTORY
        / _TRANSCRIPT_FILENAME
    )


def transcript_records(home: Path, session_id: str | None) -> list[Mapping[str, Any]] | None:
    """Return the conversation's records, empty when absent and None when unreadable or malformed.

    A partly unreadable transcript is incomplete evidence, so it cannot support any per-call
    reconciliation. Blank lines are ignored.
    """
    if session_id is None:
        return []
    path = transcript_path(home, session_id)
    try:
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError, UnicodeDecodeError:
        return None
    records: list[Mapping[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(raw, Mapping):
            return None
        records.append(cast("Mapping[str, Any]", raw))
    return records


def usage_record_count(records: Sequence[Mapping[str, Any]]) -> int:
    """Count the records bearing usage, for snapshotting a turn's start."""
    return sum(1 for record in records if record.get(_INPUT_TOKENS_FIELD) is not None)


def priced_calls(records: Sequence[Mapping[str, Any]], initial_count: int) -> list[TranscriptCall]:
    """Return the turn's priceable per-call records, each with its cache write count if logged.

    Records without usage fields are not model calls and are skipped. A usage-bearing record
    must name its model and carry non-negative input, output and cache read counts; a missing
    cache write count is kept as unknown rather than erasing the call, and a compaction record
    without a model can not be priced but does not wipe out the other calls.
    """
    calls: list[TranscriptCall] = []
    for record in _turn_records(records, initial_count):
        counts = _call(record)
        if counts is not None:
            calls.append(counts)
    return calls


def last_call_context_tokens(
    records: Sequence[Mapping[str, Any]], initial_count: int
) -> int | None:
    """Return the context a turn's last model call filled: input, cache read and output tokens.

    Input tokens exclude cached ones, so the three together are the whole prompt the call sent
    plus what it wrote. None when the turn made no call or its last call lacks a count.
    """
    turn_records = _turn_records(records, initial_count)
    if not turn_records:
        return None
    last = turn_records[-1]
    input_tokens = _token_count(last, _INPUT_TOKENS_FIELD)
    cache_read_tokens = _token_count(last, _CACHE_READ_TOKENS_FIELD)
    output_tokens = _token_count(last, _OUTPUT_TOKENS_FIELD)
    if input_tokens is None or cache_read_tokens is None or output_tokens is None:
        return None
    return input_tokens + cache_read_tokens + output_tokens


def _turn_records(
    records: Sequence[Mapping[str, Any]], initial_count: int
) -> list[Mapping[str, Any]]:
    """Return the usage-bearing records after the first `initial_count` of them: the turn's own."""
    usage_records = [record for record in records if _bears_usage(record)]
    return usage_records[initial_count:]


def _bears_usage(record: Mapping[str, Any]) -> bool:
    return record.get(_INPUT_TOKENS_FIELD) is not None


def _call(record: Mapping[str, Any]) -> TranscriptCall | None:
    model = record.get(_MODEL_FIELD)
    if not isinstance(model, str) or not model.strip():
        return None
    input_tokens = _token_count(record, _INPUT_TOKENS_FIELD)
    output_tokens = _token_count(record, _OUTPUT_TOKENS_FIELD)
    cache_read = _token_count(record, _CACHE_READ_TOKENS_FIELD)
    if input_tokens is None or output_tokens is None or cache_read is None:
        return None
    cache_write = _token_count(record, _CACHE_WRITE_TOKENS_FIELD)
    if cache_write is None and record.get(_CACHE_WRITE_TOKENS_FIELD) is not None:
        return None
    return TranscriptCall(model, input_tokens, output_tokens, cache_read, cache_write)


def _token_count(record: Mapping[str, Any], field: str) -> int | None:
    value = record.get(field)
    if type(value) is not int or value < 0:
        return None
    return value
