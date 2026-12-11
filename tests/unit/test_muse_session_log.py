"""Muse Code session log parsing over the recorded session-log excerpt."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shikiru.agents.contracts import Compacted
from shikiru.plugins.agents.muse.options import (
    BUDGET_AFTER_KEY,
    BUDGET_BEFORE_KEY,
    COMPACTION_INSTALLED_EVENT,
    ESTIMATED_PROMPT_TOKENS_KEY,
    EVENT_KIND_KEY,
    PERMISSION_TRANSACTION_FRAME,
    XDG_DATA_HOME_ENV_VAR,
)
from shikiru.plugins.agents.muse.session_log import (
    NO_SESSION_LOG_MARK,
    ModelCompletion,
    SessionLogError,
    attributable_completions,
    compaction_count,
    compactions_after,
    mark_of,
    model_completions,
    muse_home,
    progress_since,
    session_records,
)

_FIXTURE = Path(__file__).parents[1] / "fixtures" / "agents" / "muse" / "session_compaction.jsonl"
_HOME = Path("/home/operator")
_MODEL_COMPLETED_LINE = json.dumps(
    {
        "payload": {
            "event": {
                "estimated_prompt_tokens": 31082,
                "finish_reason": "tool_calls",
                "kind": "model_completed",
                "model": "muse-ember-1.0",
                "usage": {
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 15,
                    "cached_tokens": 0,
                    "input_tokens": 30570,
                    "output_tokens": 273,
                    "reasoning_tokens": 138,
                },
            },
            "kind": "run",
        },
        "payload_type": "runtime.session",
        "record_type": "event",
    }
)


def _fixture_lines() -> list[str]:
    return _FIXTURE.read_text(encoding="utf-8").splitlines()


def test_muse_home_follows_xdg_data_home_or_defaults_under_the_user_home() -> None:
    assert muse_home({XDG_DATA_HOME_ENV_VAR: "/data"}, _HOME) == Path("/data/muse")
    assert muse_home({}, _HOME) == _HOME / ".local" / "share" / "muse"


@pytest.mark.parametrize(
    ("previous_count", "expected"),
    [
        (0, [Compacted(pre_tokens=44662, post_tokens=25159)]),
        (1, []),
    ],
)
def test_only_compactions_installed_after_turn_start_are_reported(
    previous_count: int, expected: list[Compacted]
) -> None:
    records = session_records(_fixture_lines())

    assert compaction_count(records) == 1
    assert compactions_after(records, previous_count) == expected


def test_frame_children_are_read_in_place_of_the_frame() -> None:
    lines = _fixture_lines()
    frame = {
        "retained_frame": PERMISSION_TRANSACTION_FRAME,
        "children": [{"child_index": 0, "record_json": lines[0]}],
    }

    records = session_records([json.dumps(frame), lines[1]])

    assert compaction_count(records) == 1
    assert compactions_after(records, 0) == [Compacted(pre_tokens=44662, post_tokens=25159)]


def test_model_completed_events_carry_exact_call_usage() -> None:
    records = session_records([_MODEL_COMPLETED_LINE])

    assert model_completions(records) == [
        ModelCompletion(
            model="muse-ember-1.0",
            input_tokens=30570,
            output_tokens=273,
            cached_tokens=0,
            cache_write_tokens=15,
            estimated_prompt_tokens=31082,
        )
    ]


def _model_line_without_id(run_id: str) -> str:
    return json.dumps(
        {
            "payload_type": "runtime.session",
            "payload": {
                "kind": "run",
                "run_id": run_id,
                "event": {
                    "kind": "model_completed",
                    "model": "muse-ember-1.0",
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 10,
                        "cached_tokens": 0,
                        "cache_write_tokens": 0,
                    },
                },
            },
        }
    )


def _model_line_with_id(
    record_id: str, run_id: str, input_tokens: int = 100, write: int = 5
) -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "id": record_id,
            "stream": {"kind": "session", "id": "sess-1"},
            "sequence": 1,
            "recorded_at": 123,
            "record_type": "event",
            "payload_type": "runtime.session",
            "payload": {
                "kind": "run",
                "run_id": run_id,
                "event": {
                    "kind": "model_completed",
                    "model": "muse-ember-1.0",
                    "usage": {
                        "input_tokens": input_tokens,
                        "output_tokens": 10,
                        "cached_tokens": 0,
                        "cache_write_tokens": write,
                    },
                    "estimated_prompt_tokens": input_tokens,
                },
            },
        }
    )


def test_attributable_completions_are_this_processes_calls_counted_once() -> None:
    records = session_records(
        [
            _model_line_with_id("rec-0", "run-0"),
            _model_line_with_id("rec-1", "run-1"),
            _model_line_with_id("rec-1", "run-1"),
            _model_line_with_id("rec-2", "run-1", input_tokens=200),
            _model_line_with_id("rec-3", "run-9"),
            _model_line_without_id("run-1"),
        ]
    )

    completions = attributable_completions(records, frozenset({"run-1"}))

    assert [(completion.record_id, completion.input_tokens) for completion in completions] == [
        ("rec-1", 100),
        ("rec-2", 200),
    ]


def test_progress_since_a_mark_reports_only_new_compactions_and_prompt_estimates() -> None:
    original_records = session_records(_fixture_lines())
    mark = mark_of(original_records)
    new_compaction = json.loads(_MODEL_COMPLETED_LINE)
    new_compaction["payload"]["event"][EVENT_KIND_KEY] = COMPACTION_INSTALLED_EVENT
    new_compaction["payload"]["event"][BUDGET_BEFORE_KEY] = {ESTIMATED_PROMPT_TOKENS_KEY: 40000}
    new_compaction["payload"]["event"][BUDGET_AFTER_KEY] = {ESTIMATED_PROMPT_TOKENS_KEY: 20000}
    new_completion = json.loads(_model_line_with_id("rec-new", "run-1", input_tokens=22000))
    new_completion["payload"]["event"][ESTIMATED_PROMPT_TOKENS_KEY] = 22000

    progress = progress_since(
        [*original_records, new_compaction, new_completion], mark, frozenset({"run-1"})
    )

    assert progress.compactions == [Compacted(pre_tokens=40000, post_tokens=20000)]
    assert progress.latest_prompt_tokens == 22000
    assert [completion.cache_write_tokens for completion in progress.completions] == [5]


def test_a_fresh_mark_reports_every_compaction_and_no_calls_without_commands() -> None:
    records = session_records(_fixture_lines())

    progress = progress_since(records, NO_SESSION_LOG_MARK, frozenset())

    assert progress.compactions == [Compacted(pre_tokens=44662, post_tokens=25159)]
    assert progress.completions == ()


@pytest.mark.parametrize("line", ["not json", "[1, 2]"])
def test_malformed_records_are_rejected_rather_than_skipped(line: str) -> None:
    with pytest.raises(SessionLogError):
        session_records([line])
