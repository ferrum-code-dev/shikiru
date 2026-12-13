"""The `--shard INDEX/COUNT` rule that splits the test files across CI runners."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

SHARD_OPTION = "--shard"
SHARD_DURATIONS_FILE = "tests/support/shard_durations.toml"
_SEPARATOR = "/"
_FIRST_SHARD = 1
_SUITE_DIRECTORY = "tests"
_TEST_FILE_PATTERN = "test_*.py"
_NOT_COLLECTED_DIRECTORY = "fixtures"


@dataclass(frozen=True)
class Shard:
    """One of `count` disjoint parts of the suite, numbered from one."""

    index: int
    count: int

    def select(self, file_weights: Mapping[str, int]) -> frozenset[str]:
        """Return the files this shard runs, when the files are packed by weight."""
        assignment = pack_files(file_weights, self.count)
        return frozenset(name for name, shard in assignment.items() if shard == self.index)


def pack_files(file_weights: Mapping[str, int], count: int) -> dict[str, int]:
    """Assign each file to a shard: heaviest first, each into the currently lightest shard.

    Equal loads go to the lower shard number and equal weights to the lower file name, so every
    process computes the same assignment whatever order it lists the files in.
    """
    loads = dict.fromkeys(range(_FIRST_SHARD, count + _FIRST_SHARD), 0)
    assignment: dict[str, int] = {}
    for name, weight in sorted(file_weights.items(), key=lambda item: (-item[1], item[0])):
        shard = min(loads, key=lambda number: (loads[number], number))
        loads[shard] += weight
        assignment[name] = shard
    return assignment


def parse_shard(text: str) -> Shard:
    """Parse `INDEX/COUNT`, rejecting an index outside `1..COUNT`."""
    index, _, count = text.partition(_SEPARATOR)
    if index.isdecimal() and count.isdecimal() and _FIRST_SHARD <= int(index) <= int(count):
        return Shard(int(index), int(count))
    message = f"{SHARD_OPTION} must be INDEX{_SEPARATOR}COUNT, got {text!r}"
    raise ValueError(message)


def suite_files(root: Path) -> frozenset[str]:
    """Return the collected test files of the suite, relative to `root` with forward slashes."""
    names = {
        path.relative_to(root).as_posix()
        for path in (root / _SUITE_DIRECTORY).rglob(_TEST_FILE_PATTERN)
        if _NOT_COLLECTED_DIRECTORY not in path.relative_to(root).parts
    }
    return frozenset(names)


def recorded_weights(root: Path) -> dict[str, int]:
    """Return each suite file's recorded test time in milliseconds, the weight that packs shards.

    Raises when a suite file has no recorded time, so a stale table cannot balance shards silently.
    """
    recorded = cast(
        "dict[str, int]",
        tomllib.loads((root / SHARD_DURATIONS_FILE).read_text(encoding="utf-8")),
    )
    files = suite_files(root)
    missing = sorted(files - recorded.keys())
    if missing:
        message = (
            f"no recorded duration in {SHARD_DURATIONS_FILE} for {', '.join(missing)}; "
            "re-record it as tests/support/README.md describes"
        )
        raise ValueError(message)
    return {name: recorded[name] for name in files}
