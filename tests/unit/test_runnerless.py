"""Runnerless classification requires complete evidence of every failure."""

from __future__ import annotations

from typing import Any

import pytest

from shikiru.domain.runnerless import runnerless_jobs


@pytest.mark.parametrize(
    ("job", "expected"),
    [
        (
            {
                "id": 1,
                "conclusion": "cancelled",
                "runner_name": None,
                "runner_id": None,
                "steps": [],
            },
            True,
        ),
        (
            {"id": 1, "conclusion": "cancelled", "runner_name": "", "runner_id": 0, "steps": []},
            True,
        ),
        ({"id": 1, "conclusion": "cancelled", "runner_id": None, "steps": []}, False),
        ({"id": 1, "conclusion": "cancelled", "runner_name": None, "steps": []}, False),
        (
            {
                "id": 1,
                "conclusion": "cancelled",
                "runner_name": "",
                "runner_id": False,
                "steps": [],
            },
            False,
        ),
        (
            {"id": 1, "conclusion": "cancelled", "runner_name": "", "runner_id": 7, "steps": []},
            False,
        ),
        (
            {
                "id": 1,
                "conclusion": "cancelled",
                "runner_name": "runner",
                "runner_id": 7,
                "steps": [],
            },
            False,
        ),
        ({"id": 1, "conclusion": "cancelled", "runner_name": None, "runner_id": None}, False),
        (
            {
                "id": 1,
                "conclusion": "cancelled",
                "runner_name": None,
                "runner_id": None,
                "steps": [{"name": "job"}],
            },
            False,
        ),
    ],
)
def test_only_cancelled_jobs_without_runner_and_steps_qualify(
    job: dict[str, Any], *, expected: bool
) -> None:
    assert runnerless_jobs([job], {1: "CANCELLED"}, {}) is expected
