"""Attribution of cache write tokens that a stream reported in total."""

from __future__ import annotations

import pytest

from shikiru.agents.sdk.cache_writes import resolve_cache_writes


@pytest.mark.parametrize(
    ("reported_total", "per_call", "expected"),
    [
        (None, [None, 4], [0, 4]),
        (7, [None], [7]),
        (7, [3, None], [3, 4]),
        (7, [None, None], [0, 0]),
        (7, [3, 4], [3, 4]),
        (2, [3, None], [3, 0]),
        (7, [], []),
    ],
    ids=[
        "unknown-total-leaves-unlogged-zero",
        "single-unlogged-call-takes-the-total",
        "unlogged-call-takes-what-logged-calls-leave",
        "several-unlogged-calls-cannot-be-attributed",
        "fully-logged-calls-are-kept",
        "logged-counts-above-the-total-leave-nothing-over",
        "no-calls",
    ],
)
def test_unlogged_cache_writes_take_only_the_total_left_over(
    reported_total: int | None, per_call: list[int | None], expected: list[int]
) -> None:
    assert resolve_cache_writes(reported_total, per_call) == expected
