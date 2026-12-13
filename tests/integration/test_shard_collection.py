"""The `--shard` option collects the whole suite across its shards, with no collection errors."""

from __future__ import annotations

import sys
from pathlib import Path

from shikiru.process import SubprocessRunner
from tests.support.waiting import PROCESS_WAIT_SECONDS

REPOSITORY = Path(__file__).parents[2]
SHARD_COUNT = 3
_COLLECT_ARGV = [
    sys.executable,
    "-m",
    "pytest",
    "--collect-only",
    "-q",
    "-n",
    "0",
    "--no-cov",
    "-p",
    "no:cacheprovider",
    "-o",
    "addopts=",
]
_NODE_ID_SEPARATOR = "::"


async def _collected(*options: str) -> list[str]:
    result = await SubprocessRunner().run(
        [*_COLLECT_ARGV, *options],
        timeout=PROCESS_WAIT_SECONDS,
        cwd=REPOSITORY,
        check=False,
    )
    assert result.returncode == 0, result.stdout
    return [line for line in result.stdout.splitlines() if _NODE_ID_SEPARATOR in line]


async def test_the_shards_collect_every_test_exactly_once() -> None:
    whole = await _collected()

    shards = [
        await _collected(f"--shard={index}/{SHARD_COUNT}") for index in range(1, SHARD_COUNT + 1)
    ]

    assert sorted(node_id for shard in shards for node_id in shard) == sorted(whole)
