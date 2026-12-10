"""Polling until a project state is reached, for the `--wait` actions."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from shikiru.errors import WaitTimeoutError
from shikiru.store.reader import DASHBOARD_CHANGE_POLL_SECONDS

if TYPE_CHECKING:
    from collections.abc import Callable

    from shikiru.clock import Clock


async def wait_for[T](
    clock: Clock,
    probe: Callable[[], T | None],
    *,
    description: str,
    timeout_seconds: float,
) -> T:
    """Poll `probe` on `clock` until it returns a value, or raise `WaitTimeoutError`.

    The probe runs once before the deadline is checked, so an already reached state returns at
    once even with a zero timeout.
    """
    deadline = clock.now() + timedelta(seconds=timeout_seconds)
    while True:
        result = probe()
        if result is not None:
            return result
        remaining = (deadline - clock.now()).total_seconds()
        if remaining <= 0:
            raise WaitTimeoutError(description, timeout_seconds)
        await clock.sleep(min(DASHBOARD_CHANGE_POLL_SECONDS, remaining))
