"""Attribution of cache write tokens that a stream reported in total but not for each call."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence


def resolve_cache_writes(reported_total: int | None, per_call: Sequence[int | None]) -> list[int]:
    """Return each call's cache write tokens, filling the calls that lack a count.

    A logged count is kept as it is. A call without one takes what the reported total leaves over
    when that total covers these calls and exactly one lacks a count. Otherwise the call is priced
    with zero cache writes, so the rest of its usage still counts.
    """
    resolved = [0 if count is None else count for count in per_call]
    unlogged = [index for index, count in enumerate(per_call) if count is None]
    if reported_total is None or len(unlogged) != 1:
        return resolved
    leftover = reported_total - sum(count for count in per_call if count is not None)
    if leftover >= 0:
        resolved[unlogged[0]] = leftover
    return resolved
