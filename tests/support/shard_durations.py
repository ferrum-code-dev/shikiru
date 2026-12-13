"""Records each suite file's total test time, the weight that packs the CI shards."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from tests.support.shards import SHARD_DURATIONS_FILE, suite_files

if TYPE_CHECKING:
    from collections.abc import Sequence

REPOSITORY = Path(__file__).parents[2]
_DURATION_LINE = re.compile(r"^\s*(\d+\.\d+)s (?:setup|call|teardown)\s+([^\s:]+)::")
_SECONDS_GROUP = 1
_FILE_GROUP = 2
_MILLISECONDS = 1000
_USAGE_EXIT = 2
_USAGE = "usage: python -m tests.support.shard_durations DURATIONS_REPORT\n"


def recorded_durations(report: str, files: frozenset[str]) -> dict[str, int]:
    """Sum the `--durations=0` phase times of each suite file, in milliseconds.

    Files that ran no test keep zero, so every suite file has a recorded entry.
    """
    seconds = dict.fromkeys(files, 0.0)
    for line in report.splitlines():
        match = _DURATION_LINE.match(line)
        if match is not None and match.group(_FILE_GROUP) in seconds:
            seconds[match.group(_FILE_GROUP)] += float(match.group(_SECONDS_GROUP))
    return {name: round(total * _MILLISECONDS) for name, total in seconds.items()}


def render(durations: dict[str, int]) -> str:
    """Render the durations as the TOML table that `shards.py` reads."""
    return "".join(
        f'"{name}" = {milliseconds}\n' for name, milliseconds in sorted(durations.items())
    )


def main(argv: Sequence[str]) -> int:
    """Rewrite the recorded durations from one `--durations=0` report file."""
    if len(argv) != 1:
        sys.stderr.write(_USAGE)
        return _USAGE_EXIT
    report = Path(argv[0]).read_text(encoding="utf-8")
    durations = recorded_durations(report, suite_files(REPOSITORY))
    (REPOSITORY / SHARD_DURATIONS_FILE).write_text(render(durations), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
