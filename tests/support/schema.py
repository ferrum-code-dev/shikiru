"""Helpers that build state databases at a chosen schema version, as an older release left them."""

from __future__ import annotations

import json
import sqlite3
from importlib import resources
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

_MIGRATIONS_PACKAGE = "shikiru.store.migrations"
_MIGRATION_SUFFIX = ".sql"


def migration_scripts() -> list[tuple[str, str]]:
    """Return the packaged migration scripts as `(file name, SQL)` pairs in order."""
    return sorted(
        (entry.name, entry.read_text(encoding="utf-8"))
        for entry in resources.files(_MIGRATIONS_PACKAGE).iterdir()
        if entry.name.endswith(_MIGRATION_SUFFIX)
    )


def migration_number(name: str) -> int:
    """Return the schema version a migration file name declares."""
    return int(name.split("_", 1)[0])


KNOWN_SCHEMA_VERSION = migration_number(migration_scripts()[-1][0])


def user_version(path: Path) -> int:
    """Return the schema version `path` records, without changing it."""
    connection = sqlite3.connect(path)
    try:
        return connection.execute("PRAGMA user_version").fetchone()[0]
    finally:
        connection.close()


def database_at_schema(path: Path, schema: int) -> None:
    """Create `path` as a database whose migrations stop at `schema`, as an older release did."""
    legacy = sqlite3.connect(path)
    try:
        legacy.execute("PRAGMA journal_mode = WAL")
        for name, sql in migration_scripts():
            if migration_number(name) <= schema:
                legacy.executescript(sql)
        legacy.execute(f"PRAGMA user_version = {schema}")
        legacy.commit()
    finally:
        legacy.close()


def set_user_version(path: Path, version: int) -> None:
    """Record `version` as the schema version of an existing database at `path`."""
    legacy = sqlite3.connect(path)
    try:
        legacy.execute(f"PRAGMA user_version = {version}")
        legacy.commit()
    finally:
        legacy.close()


def insert_legacy_task_with_repo(path: Path, *, branch: str) -> None:
    """Record one pre-reservation task whose saved repo branch must survive migration."""
    legacy = sqlite3.connect(path)
    try:
        legacy.execute(
            "INSERT INTO tasks (id, seq, origin, title, request, status, created_at, repo) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "T-1",
                1,
                "operator",
                "legacy",
                "legacy request",
                "queued",
                "2026-01-01T00:00:00.000000+00:00",
                json.dumps(
                    {
                        "base": "main",
                        "base_ref": "main",
                        "base_sha": "abc",
                        "branch": branch,
                    }
                ),
            ),
        )
        legacy.commit()
    finally:
        legacy.close()


def insert_legacy_task_without_repo(path: Path) -> None:
    """Record one pre-reservation task whose unrecorded Git state needs inspection."""
    legacy = sqlite3.connect(path)
    try:
        legacy.execute(
            "INSERT INTO tasks (id, seq, origin, title, request, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                "T-1",
                1,
                "operator",
                "Update parser",
                "legacy request",
                "queued",
                "2026-01-01T00:00:00.000000+00:00",
            ),
        )
        legacy.commit()
    finally:
        legacy.close()


def drop_task_branch_reservation_columns(connection: sqlite3.Connection) -> None:
    """Make a latest-schema test database match the task table before migration 27."""
    columns = {row[1] for row in connection.execute("PRAGMA table_info(tasks)")}
    for column in ("jira_id", "reserved_branch", "branch_template", "branch_owned"):
        if column in columns:
            connection.execute(f"ALTER TABLE tasks DROP COLUMN {column}")
