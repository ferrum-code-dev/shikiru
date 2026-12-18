"""Quota snapshots and blocks, each keyed by quota scope (see `domain.quota_scopes`).

The `agent` columns hold the scope: the agent name, or `<agent>:<group>` for a split quota.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from shikiru.agents.contracts import QUOTA_SCOPE_SEPARATOR, QuotaWindow
from shikiru.domain.quota_scopes import agent_of
from shikiru.store.database import (
    format_timestamp,
    parse_required_timestamp,
    parse_timestamp,
    transaction,
)

if TYPE_CHECKING:
    import sqlite3  # noqa: TID251
    from datetime import datetime


_SELECT_BLOCK = (
    "SELECT agent_blocks.agent AS agent, agent_blocks.until AS until, "
    "agent_blocks.reason AS reason, agent_block_times.blocked_at AS blocked_at "
    "FROM agent_blocks JOIN agent_block_times ON agent_block_times.agent = agent_blocks.agent"
)


@dataclass(frozen=True, slots=True)
class AgentBlock:
    """A quota scope blocked from dispatch until `until`."""

    scope: str
    until: datetime
    reason: str
    blocked_at: datetime


def _row_to_quota_window(row: sqlite3.Row, *, scope: str | None = None) -> QuotaWindow:
    return QuotaWindow(
        name=row["window"],
        used_pct=row["used_pct"],
        resets_at=parse_timestamp(row["resets_at"]),
        observed_at=parse_required_timestamp(row["observed_at"]),
        scope=scope,
    )


def _row_to_agent_block(row: sqlite3.Row) -> AgentBlock:
    return AgentBlock(
        scope=row["agent"],
        until=parse_required_timestamp(row["until"]),
        reason=row["reason"],
        blocked_at=parse_required_timestamp(row["blocked_at"]),
    )


def fetch_quotas(connection: sqlite3.Connection, scope: str) -> list[QuotaWindow]:
    """Read every quota window recorded for `scope`."""
    rows = connection.execute(
        "SELECT agent, window, used_pct, resets_at, observed_at FROM quotas WHERE agent = ?",
        (scope,),
    ).fetchall()
    return [_row_to_quota_window(row) for row in rows]


def fetch_quotas_for_agent(connection: sqlite3.Connection, agent: str) -> list[QuotaWindow]:
    """Read every quota window for `agent`, preserving group scopes on its windows.

    The windows come from the agent-wide scope and every model-group scope of the agent, so
    a status report lists them under the agent's name.
    """
    prefix = f"{agent}{QUOTA_SCOPE_SEPARATOR}"
    rows = connection.execute(
        "SELECT agent, window, used_pct, resets_at, observed_at "
        "FROM quotas WHERE agent = ? OR substr(agent, 1, ?) = ? ORDER BY agent, window",
        (agent, len(prefix), prefix),
    ).fetchall()
    agent_name = agent_of(agent)
    return [
        _row_to_quota_window(row, scope=row["agent"] if row["agent"] != agent_name else None)
        for row in rows
    ]


def fetch_quota_scopes(connection: sqlite3.Connection) -> list[str]:
    """Read every quota scope with at least one recorded quota window."""
    rows = connection.execute("SELECT DISTINCT agent FROM quotas ORDER BY agent").fetchall()
    return [row[0] for row in rows]


def fetch_active_agent_blocks(connection: sqlite3.Connection, now: datetime) -> list[AgentBlock]:
    """Read every block still in effect at `now`."""
    rows = connection.execute(
        _SELECT_BLOCK + " WHERE agent_blocks.until > ?",
        (format_timestamp(now),),
    ).fetchall()
    return [_row_to_agent_block(row) for row in rows]


def fetch_agent_block(connection: sqlite3.Connection, scope: str) -> AgentBlock | None:
    """Read the block on `scope`, including one whose deadline has passed."""
    row = connection.execute(_SELECT_BLOCK + " WHERE agent_blocks.agent = ?", (scope,)).fetchone()
    return _row_to_agent_block(row) if row is not None else None


class QuotaStore:
    """Persists quota snapshots and blocks, keyed by quota scope."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """Use `connection` for every write below."""
        self._connection = connection

    def record(self, scope: str, window: QuotaWindow) -> None:
        """Upsert `scope`'s quota window unless the stored sample was observed later."""
        self._connection.execute(
            """
            INSERT INTO quotas (agent, window, used_pct, resets_at, observed_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (agent, window) DO UPDATE SET
              used_pct = excluded.used_pct,
              resets_at = excluded.resets_at,
              observed_at = excluded.observed_at
            WHERE excluded.observed_at >= quotas.observed_at
            """,
            (
                scope,
                window.name,
                window.used_pct,
                format_timestamp(window.resets_at) if window.resets_at is not None else None,
                format_timestamp(window.observed_at),
            ),
        )

    def block(self, scope: str, until: datetime, reason: str, blocked_at: datetime) -> None:
        """Block `scope` until the later of the current and requested deadlines.

        `blocked_at` is when quota was last found exhausted; it only moves forward. The deadline
        and the time land in one transaction, so a block is never half persisted.
        """
        with transaction(self._connection):
            self._connection.execute(
                "INSERT INTO agent_blocks (agent, until, reason) VALUES (?, ?, ?) "
                "ON CONFLICT (agent) DO UPDATE SET "
                "until = CASE WHEN agent_blocks.until >= excluded.until "
                "THEN agent_blocks.until ELSE excluded.until END, "
                "reason = CASE WHEN agent_blocks.until >= excluded.until "
                "THEN agent_blocks.reason ELSE excluded.reason END",
                (scope, format_timestamp(until), reason),
            )
            self._connection.execute(
                "INSERT INTO agent_block_times (agent, blocked_at) VALUES (?, ?) "
                "ON CONFLICT (agent) DO UPDATE SET blocked_at = excluded.blocked_at "
                "WHERE excluded.blocked_at > agent_block_times.blocked_at",
                (scope, format_timestamp(blocked_at)),
            )

    def clear_block(self, scope: str) -> None:
        """Remove the block on `scope`, if any."""
        with transaction(self._connection):
            self._connection.execute("DELETE FROM agent_blocks WHERE agent = ?", (scope,))
            self._connection.execute("DELETE FROM agent_block_times WHERE agent = ?", (scope,))

    def active_blocks(self, now: datetime) -> list[AgentBlock]:
        """Read every block still in effect at `now`."""
        return fetch_active_agent_blocks(self._connection, now)

    def block_for(self, scope: str) -> AgentBlock | None:
        """Read the block on `scope`, whether or not it is still active."""
        return fetch_agent_block(self._connection, scope)

    def windows_for(self, scope: str) -> list[QuotaWindow]:
        """Read every quota window recorded for `scope`."""
        return fetch_quotas(self._connection, scope)
