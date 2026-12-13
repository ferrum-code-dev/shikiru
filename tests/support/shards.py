"""The `--shard INDEX/COUNT` rule that splits the test files across CI runners."""

from __future__ import annotations

import statistics
import tomllib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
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
    """Return each suite file's weight in milliseconds, the value that packs shards."""
    recorded = cast(
        "dict[str, int]",
        tomllib.loads((root / SHARD_DURATIONS_FILE).read_text(encoding="utf-8")),
    )
    return resolve_weights(suite_files(root), recorded)


def resolve_weights(files: frozenset[str], recorded: Mapping[str, int]) -> dict[str, int]:
    """Weigh each suite file by its recorded time, or by the median of its test category.

    Entries for files that no longer exist are ignored. An unlisted file takes the median of the
    recorded files in its directory under `tests/`, else of all recorded files, else zero.
    """
    current = {name: milliseconds for name, milliseconds in recorded.items() if name in files}
    by_category: dict[str, list[int]] = {}
    for name, milliseconds in current.items():
        by_category.setdefault(_category(name), []).append(milliseconds)
    overall = _median(current.values())
    weights = dict(current)
    for name in files.difference(current):
        in_category = by_category.get(_category(name))
        weights[name] = _median(in_category) if in_category else overall
    return weights


def _category(name: str) -> str:
    return PurePosixPath(name).parent.name


def _median(values: Iterable[int]) -> int:
    ordered = list(values)
    return round(statistics.median(ordered)) if ordered else 0
