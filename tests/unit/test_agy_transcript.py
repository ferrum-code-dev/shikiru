"""Antigravity CLI session transcript reading and per-call extraction."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from shikiru.plugins.agents.agy.transcript import (
    TranscriptCall,
    last_call_context_tokens,
    priced_calls,
    transcript_path,
    transcript_records,
    usage_record_count,
)

if TYPE_CHECKING:
    from pathlib import Path

_MODEL = "gemini-4-hydrogen-medium"


def _planner(
    input_tokens: int, cache_read_tokens: int, output_tokens: int, cache_write_tokens: int = 0
) -> dict[str, Any]:
    return {
        "step_index": 1,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "model": _MODEL,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "cache_write_tokens": cache_write_tokens,
    }


def _tool_call() -> dict[str, Any]:
    return {"step_index": 2, "source": "MODEL", "type": "GENERIC", "status": "DONE", "content": "…"}


def _checkpoint() -> dict[str, Any]:
    return {
        "step_index": 3,
        "source": "SYSTEM",
        "type": "CHECKPOINT",
        "status": "DONE",
        "input_tokens": 308_871,
        "cache_read_tokens": 317_920,
        "output_tokens": 2_648,
    }


def test_transcript_path_lives_under_the_conversation_brain_directory(tmp_path: Path) -> None:
    path = transcript_path(tmp_path, "conv-1")

    assert path == (
        tmp_path / "brain" / "conv-1" / ".system_generated" / "logs" / "transcript.jsonl"
    )


def test_records_ignore_blank_lines_and_an_absent_transcript(tmp_path: Path) -> None:
    path = transcript_path(tmp_path, "conv-1")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(_planner(3, 4, 5)) + "\n\n", encoding="utf-8")

    assert transcript_records(tmp_path, "conv-1") == [_planner(3, 4, 5)]
    assert transcript_records(tmp_path, "conv-missing") == []
    assert transcript_records(tmp_path, None) == []


@pytest.mark.parametrize(
    "content",
    [
        b"not json\n",
        b'{"type": "PLANNER_RESPONSE"}\n42\n',
        b"\xff\xfe not utf-8\n",
    ],
    ids=["malformed-json", "non-object", "undecodable-bytes"],
)
def test_unreadable_or_malformed_transcript_is_unknown_evidence(
    tmp_path: Path, content: bytes
) -> None:
    path = transcript_path(tmp_path, "conv-1")
    path.parent.mkdir(parents=True)
    path.write_bytes(content)

    assert transcript_records(tmp_path, "conv-1") is None


def test_usage_record_count_counts_only_usage_bearing_records() -> None:
    records = [_planner(1, 2, 3), _tool_call(), _checkpoint()]

    assert usage_record_count(records) == 2


def test_complete_records_become_priced_calls_and_non_usage_records_are_skipped() -> None:
    records = [_planner(9795, 0, 113), _tool_call(), _planner(2194, 7756, 54)]

    assert priced_calls(records, 0) == [
        TranscriptCall(_MODEL, 9795, 113, 0, 0),
        TranscriptCall(_MODEL, 2194, 54, 7756, 0),
    ]


def test_records_before_the_snapshot_are_not_repeated() -> None:
    first, second = _planner(1, 2, 3), _planner(4, 5, 6)

    assert priced_calls([first, second], 1) == [TranscriptCall(_MODEL, 4, 6, 5, 0)]
    assert priced_calls([first], 1) == []


def test_a_model_less_usage_record_is_unpriceable_but_does_not_wipe_out_priceable_calls() -> None:
    assert priced_calls([_planner(1, 2, 3), _checkpoint(), _planner(4, 5, 6)], 0) == [
        TranscriptCall(_MODEL, 1, 3, 2, 0),
        TranscriptCall(_MODEL, 4, 6, 5, 0),
    ]
    assert priced_calls([_checkpoint()], 0) == []


def test_bad_counts_make_the_evidence_incomplete() -> None:
    missing = _planner(1, 2, 3)
    del missing["output_tokens"]
    negative = _planner(1, 2, 3)
    negative["input_tokens"] = -1
    boolean = _planner(1, 2, 3)
    boolean["cache_read_tokens"] = True
    blank = _planner(1, 2, 3)
    blank["model"] = "  "
    negative_write = _planner(1, 2, 3, cache_write_tokens=-1)

    for record in (missing, negative, boolean, blank, negative_write):
        assert priced_calls([record], 0) == []


def test_a_missing_cache_write_count_is_kept_unknown_rather_than_erasing_the_call() -> None:
    missing_write = _planner(1, 2, 3)
    del missing_write["cache_write_tokens"]

    assert priced_calls([missing_write], 0) == [TranscriptCall(_MODEL, 1, 3, 2, None)]


def test_a_reported_cache_write_count_is_carried_into_the_call() -> None:
    record = _planner(1, 2, 3)
    record["cache_write_tokens"] = 7

    assert priced_calls([record], 0) == [TranscriptCall(_MODEL, 1, 3, 2, 7)]


def _planner_without_output() -> dict[str, Any]:
    record = _planner(1, 2, 3)
    del record["output_tokens"]
    return record


@pytest.mark.parametrize(
    ("records", "initial_count", "expected"),
    [
        pytest.param(
            [_planner(9795, 0, 113), _planner(2194, 7756, 54)],
            0,
            2194 + 7756 + 54,
            id="last-call-counts-input-cache-read-and-output",
        ),
        pytest.param(
            [_planner(1, 2, 3), _tool_call(), _planner(4, 5, 6)],
            1,
            4 + 5 + 6,
            id="calls-before-the-snapshot-are-not-the-turns-last-call",
        ),
        pytest.param([_planner(1, 2, 3)], 1, None, id="a-turn-without-a-call-has-no-context"),
        pytest.param(
            [_planner(1, 2, 3), _planner_without_output()],
            0,
            None,
            id="a-last-call-missing-a-count-is-unknown",
        ),
    ],
)
def test_context_tokens_come_from_the_turns_last_call(
    records: list[dict[str, Any]], initial_count: int, expected: int | None
) -> None:
    assert last_call_context_tokens(records, initial_count) == expected
