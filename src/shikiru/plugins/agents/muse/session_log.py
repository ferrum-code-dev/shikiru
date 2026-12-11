"""Muse Code session log: locating it, and reading compactions and per-call model usage."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from shikiru.agents.contracts import Compacted
from shikiru.plugins.agents.muse.options import (
    BUDGET_AFTER_KEY,
    BUDGET_BEFORE_KEY,
    CACHE_READ_TOKENS_KEY,
    CACHE_WRITE_TOKENS_KEY,
    CACHED_TOKENS_KEY,
    COMPACTION_INSTALLED_EVENT,
    DEFAULT_DATA_HOME_PARTS,
    ESTIMATED_PROMPT_TOKENS_KEY,
    EVENT_KIND_KEY,
    FRAME_CHILD_RECORD_KEY,
    FRAME_CHILDREN_KEY,
    FRAME_MARKER_KEY,
    INPUT_TOKENS_KEY,
    MODEL_COMPLETED_EVENT,
    MODEL_KEY,
    MUSE_HOME_DIRECTORY,
    OUTPUT_TOKENS_KEY,
    PAYLOAD_EVENT_KEY,
    RECORD_PAYLOAD_KEY,
    RECORD_PAYLOAD_TYPE_KEY,
    SESSION_DAY_GLOB,
    SESSION_LOG_FILENAME,
    SESSION_PAYLOAD_TYPE,
    SESSIONS_DIRECTORY,
    USAGE_KEY,
    XDG_DATA_HOME_ENV_VAR,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Sequence

_MALFORMED_RECORD_MESSAGE = "Muse session log holds a malformed record"
_UNREADABLE_MESSAGE = "Muse session log could not be read"


class SessionLogError(Exception):
    """A session log record does not have the shape the reader expects."""


@dataclass(frozen=True)
class ModelCompletion:
    """Exact token usage of one model call, as the session log recorded it."""

    model: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cache_write_tokens: int | None
    estimated_prompt_tokens: int | None
    record_id: str | None = None
    run_id: str | None = None


@dataclass(frozen=True)
class SessionLogMark:
    """How many compactions a session log held when a process started."""

    compactions: int


NO_SESSION_LOG_MARK = SessionLogMark(compactions=0)


@dataclass(frozen=True)
class SessionLogProgress:
    """What a session log gained after a mark: its compactions and this process's model calls."""

    compactions: list[Compacted]
    latest_prompt_tokens: int | None
    completions: tuple[ModelCompletion, ...] = ()


def muse_home(environ: Mapping[str, str], user_home: Path) -> Path:
    """Return Muse's data home, which holds the `sessions` directory."""
    data_home = environ.get(XDG_DATA_HOME_ENV_VAR)
    base = Path(data_home) if data_home else user_home.joinpath(*DEFAULT_DATA_HOME_PARTS)
    return base / MUSE_HOME_DIRECTORY


def locate_session_log(home: Path, session_id: str) -> Path | None:
    """Return the session's log, found under whichever date directory it was created in."""
    for day in (home / SESSIONS_DIRECTORY).glob(SESSION_DAY_GLOB):
        log = day / session_id / SESSION_LOG_FILENAME
        if log.is_file():
            return log
    return None


def read_session_records(path: Path) -> list[Mapping[str, Any]]:
    """Read a session log's records, unwrapping permission-transaction frames."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise SessionLogError(_UNREADABLE_MESSAGE) from error
    return session_records(text.splitlines())


def read_session_log(home: Path, session_id: str) -> list[Mapping[str, Any]] | None:
    """Return the session's records, or `None` when the session has no log yet."""
    log = locate_session_log(home, session_id)
    return None if log is None else read_session_records(log)


def mark_of(records: Sequence[Mapping[str, Any]]) -> SessionLogMark:
    """Return how many compactions the records hold now."""
    return SessionLogMark(compactions=compaction_count(records))


def start_mark(home: Path, session_id: str | None) -> SessionLogMark | None:
    """Return the session's mark before a process runs, or `None` when its log is unavailable."""
    if session_id is None:
        return NO_SESSION_LOG_MARK
    try:
        records = read_session_log(home, session_id)
        return None if records is None else mark_of(records)
    except SessionLogError:
        return None


def progress_since(
    records: Sequence[Mapping[str, Any]], mark: SessionLogMark, commands: frozenset[str]
) -> SessionLogProgress:
    """Return the compactions after `mark` and the model calls made by `commands`."""
    completions = attributable_completions(records, commands)
    estimates = [
        completion.estimated_prompt_tokens
        for completion in completions
        if completion.estimated_prompt_tokens is not None
    ]
    return SessionLogProgress(
        compactions=compactions_after(records, mark.compactions),
        latest_prompt_tokens=estimates[-1] if estimates else None,
        completions=tuple(completions),
    )


def attributable_completions(
    records: Sequence[Mapping[str, Any]], commands: frozenset[str]
) -> list[ModelCompletion]:
    """Return the model calls whose run is one of `commands`, each record id counted once.

    A call without a record id cannot be deduplicated and is left out, as is a call of any other
    run: a prior turn, a takeover, or work another process wrote to the same session.
    """
    seen: set[str] = set()
    attributable: list[ModelCompletion] = []
    for completion in model_completions(records):
        record_id = completion.record_id
        if record_id is None or completion.run_id not in commands or record_id in seen:
            continue
        seen.add(record_id)
        attributable.append(completion)
    return attributable


def session_records(lines: Iterable[str]) -> list[Mapping[str, Any]]:
    """Decode session log lines; a frame contributes its child records in place of itself."""
    records: list[Mapping[str, Any]] = []
    for line in lines:
        records.extend(_unwrap(_decode(line)))
    return records


def compaction_count(records: Sequence[Mapping[str, Any]]) -> int:
    """Count the compactions the session has installed so far."""
    return sum(1 for _ in _events(records, COMPACTION_INSTALLED_EVENT))


def compactions_after(records: Sequence[Mapping[str, Any]], previous_count: int) -> list[Compacted]:
    """Return the compactions installed after the first `previous_count` of them."""
    installed = list(_events(records, COMPACTION_INSTALLED_EVENT))
    return [_compaction(event) for event in installed[previous_count:]]


def model_completions(records: Sequence[Mapping[str, Any]]) -> list[ModelCompletion]:
    """Return the usage of every model call the session log recorded, in order."""
    return [
        _completion(record, event) for record, event in _event_pairs(records, MODEL_COMPLETED_EVENT)
    ]


def _events(records: Iterable[Mapping[str, Any]], kind: str) -> Iterator[Mapping[str, Any]]:
    for _record, event in _event_pairs(records, kind):
        yield event


def _event_pairs(
    records: Iterable[Mapping[str, Any]], kind: str
) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    for record in records:
        if record.get(RECORD_PAYLOAD_TYPE_KEY) != SESSION_PAYLOAD_TYPE:
            continue
        payload = _optional_mapping(record.get(RECORD_PAYLOAD_KEY))
        event = None if payload is None else _optional_mapping(payload.get(PAYLOAD_EVENT_KEY))
        if event is not None and event.get(EVENT_KIND_KEY) == kind:
            yield record, event


def _compaction(event: Mapping[str, Any]) -> Compacted:
    return Compacted(
        pre_tokens=_reported_count(
            _optional_mapping(event.get(BUDGET_BEFORE_KEY)), ESTIMATED_PROMPT_TOKENS_KEY
        ),
        post_tokens=_reported_count(
            _optional_mapping(event.get(BUDGET_AFTER_KEY)), ESTIMATED_PROMPT_TOKENS_KEY
        ),
    )


def _completion(record: Mapping[str, Any], event: Mapping[str, Any]) -> ModelCompletion:
    usage = _mapping(event.get(USAGE_KEY))
    payload = _optional_mapping(record.get(RECORD_PAYLOAD_KEY))
    record_id = record.get("id")
    run_id = None if payload is None else payload.get("run_id")
    return ModelCompletion(
        model=_text(event, MODEL_KEY),
        input_tokens=_count(usage, INPUT_TOKENS_KEY),
        output_tokens=_count(usage, OUTPUT_TOKENS_KEY),
        cached_tokens=(
            _count(usage, CACHED_TOKENS_KEY)
            if CACHED_TOKENS_KEY in usage
            else _count(usage, CACHE_READ_TOKENS_KEY)
        ),
        cache_write_tokens=_optional_count(usage, CACHE_WRITE_TOKENS_KEY),
        estimated_prompt_tokens=_reported_count(event, ESTIMATED_PROMPT_TOKENS_KEY),
        record_id=record_id if isinstance(record_id, str) else None,
        run_id=run_id if isinstance(run_id, str) else None,
    )


def _unwrap(record: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    if FRAME_MARKER_KEY not in record:
        return [record]
    children = record.get(FRAME_CHILDREN_KEY)
    if not isinstance(children, list):
        raise SessionLogError(_MALFORMED_RECORD_MESSAGE)
    return [
        _decode(_text(_mapping(child), FRAME_CHILD_RECORD_KEY))
        for child in cast("list[object]", children)
    ]


def _decode(line: str) -> Mapping[str, Any]:
    try:
        value: object = json.loads(line)
    except json.JSONDecodeError as error:
        raise SessionLogError(_MALFORMED_RECORD_MESSAGE) from error
    return _mapping(value)


def _optional_mapping(value: object) -> Mapping[str, Any] | None:
    return cast("Mapping[str, Any]", value) if isinstance(value, Mapping) else None


def _mapping(value: object) -> Mapping[str, Any]:
    mapping = _optional_mapping(value)
    if mapping is None:
        raise SessionLogError(_MALFORMED_RECORD_MESSAGE)
    return mapping


def _text(record: Mapping[str, Any], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str):
        raise SessionLogError(_MALFORMED_RECORD_MESSAGE)
    return value


def _count(record: Mapping[str, Any], key: str) -> int:
    value = record.get(key)
    if type(value) is not int:
        raise SessionLogError(_MALFORMED_RECORD_MESSAGE)
    return value


def _optional_count(record: Mapping[str, Any], key: str) -> int | None:
    value = record.get(key)
    if value is None:
        return None
    if type(value) is not int:
        raise SessionLogError(_MALFORMED_RECORD_MESSAGE)
    return value


def _reported_count(record: Mapping[str, Any] | None, key: str) -> int | None:
    if record is None:
        return None
    value = record.get(key)
    return value if type(value) is int else None
