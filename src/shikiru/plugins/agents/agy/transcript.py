"""Antigravity CLI session transcript reading and per-call extraction."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from shikiru.agents.contracts import TokenCounts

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
_USAGE_FIELDS = (_INPUT_TOKENS_FIELD, _OUTPUT_TOKENS_FIELD, _CACHE_READ_TOKENS_FIELD)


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


def transcript_records(home: Path, session_id: str | None) -> list[Mapping[str, Any]]:
    """Read the conversation transcript, skipping malformed lines like rollout reading does."""
    if session_id is None:
        return []
    path = transcript_path(home, session_id)
    if not path.is_file():
        return []
    records: list[Mapping[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(raw, Mapping):
            records.append(cast("Mapping[str, Any]", raw))
    return records


def usage_record_count(records: Sequence[Mapping[str, Any]]) -> int:
    """Count the records bearing usage, for snapshotting a turn's start."""
    return sum(1 for record in records if record.get(_INPUT_TOKENS_FIELD) is not None)


def priced_calls(
    records: Sequence[Mapping[str, Any]], initial_count: int
) -> list[tuple[str, TokenCounts]]:
    """Return the turn's per-call records, empty when any record's evidence is incomplete.

    Records without usage fields (tool calls, user input) are not model calls and are skipped.
    A usage-bearing record must name its model and carry non-negative input, output and cache
    read counts; a compaction record without a model makes the evidence incomplete. Cache-write
    counts are absent from observed transcripts and default to zero, which the reconciliation
    against the reported delta can still falsify if writes ever appear.
    """
    calls: list[tuple[str, TokenCounts]] = []
    seen = 0
    for record in records:
        if not _bears_usage(record):
            continue
        if seen < initial_count:
            seen += 1
            continue
        counts = _call(record)
        if counts is None:
            return []
        calls.append(counts)
        seen += 1
    return calls


def _bears_usage(record: Mapping[str, Any]) -> bool:
    return record.get(_INPUT_TOKENS_FIELD) is not None


def _call(record: Mapping[str, Any]) -> tuple[str, TokenCounts] | None:
    model = record.get(_MODEL_FIELD)
    if not isinstance(model, str) or not model.strip():
        return None
    counts = [_token_count(record, field) for field in _USAGE_FIELDS]
    if any(count is None for count in counts):
        return None
    cache_write = _token_count(record, _CACHE_WRITE_TOKENS_FIELD) or 0
    input_tokens, output_tokens, cache_read = (count or 0 for count in counts)
    return model, TokenCounts(input_tokens, output_tokens, cache_read, cache_write)


def _token_count(record: Mapping[str, Any], field: str) -> int | None:
    value = record.get(field)
    if type(value) is not int or value < 0:
        return None
    return value
