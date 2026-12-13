"""The recorded shard durations name exactly the suite's test files."""

from __future__ import annotations

import tomllib
from pathlib import Path

from tests.support.shards import SHARD_DURATIONS_FILE, suite_files

REPOSITORY = Path(__file__).parents[2]


def test_recorded_durations_name_exactly_the_suite_files() -> None:
    recorded = tomllib.loads((REPOSITORY / SHARD_DURATIONS_FILE).read_text(encoding="utf-8"))

    assert set(recorded) == suite_files(REPOSITORY)
