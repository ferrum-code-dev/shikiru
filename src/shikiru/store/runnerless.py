"""Durable, at-most-once reservations for Actions reruns."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

from shikiru.domain.events import EventKind
from shikiru.store.database import transaction

if TYPE_CHECKING:
    import sqlite3  # noqa: TID251

    from shikiru.store.events import EventLog


@dataclass(frozen=True, slots=True)
class RunnerlessAttempt:
    """The workflow and checks observed before reserving a rerun."""

    runs: dict[int, int]
    checks: list[str]


class RunnerlessStore:
    """Reserve one rerun per head, alongside its operator-visible event."""

    def __init__(self, connection: sqlite3.Connection, events: EventLog) -> None:
        """Use the engine connection and event log for atomic reservations."""
        self._connection = connection
        self._events = events

    def get(self, head: str) -> RunnerlessAttempt | None:
        """Return the reserved rerun for a head, including after event retention."""
        row = self._connection.execute(
            "SELECT runs, checks FROM runnerless_reruns WHERE head_sha = ?", (head,)
        ).fetchone()
        if row is None:
            return None
        runs = cast("dict[str, int]", json.loads(row["runs"]))
        return RunnerlessAttempt(
            {int(run_id): attempt for run_id, attempt in runs.items()},
            cast("list[str]", json.loads(row["checks"])),
        )

    def reserve(self, task_id: str, url: str, head: str, attempt: RunnerlessAttempt) -> bool:
        """Reserve the head and record an event before any external write."""
        with transaction(self._connection, immediate=True):
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO runnerless_reruns (head_sha, runs, checks) VALUES (?, ?, ?)",
                (head, json.dumps(attempt.runs), json.dumps(attempt.checks)),
            )
            if not cursor.rowcount:
                return False
            self._events.append(
                EventKind.PR_RUNNERLESS_RERUN,
                task_id=task_id,
                message=f"{task_id} requested one rerun of runnerless CI jobs on {url}",
                data={
                    "url": url,
                    "head": head,
                    "runs": attempt.runs,
                    "checks": attempt.checks,
                },
            )
        return True
