"""Helpers that build state databases at a chosen schema version, as an older release left them."""

from __future__ import annotations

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
