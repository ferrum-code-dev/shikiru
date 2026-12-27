"""Connections, migrations and JSON/timestamp column helpers."""

from __future__ import annotations

import os
import re
import sqlite3  # noqa: TID251
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

from shikiru.errors import DatabaseError, InvariantError
from shikiru.paths import SCHEMA_BACKUPS_DIR_NAME
from shikiru.private import create_private_file, make_private_dir

if TYPE_CHECKING:
    from collections.abc import Generator

    from pydantic import TypeAdapter

BUSY_TIMEOUT_MS = 5000
SCHEMA_BACKUPS_KEPT = 3
OperationalDatabaseError = sqlite3.OperationalError
"""A database fault of the environment: locked, full or unreadable."""
_MIGRATIONS_PACKAGE = "shikiru.store.migrations"
_MIGRATION_SUFFIX = ".sql"
_MIGRATION_NUMBER_SEPARATOR = "_"
_BACKUP_PREFIX = "state-schema"
_BACKUP_SUFFIX = ".db"
_BEGIN = "BEGIN"
_BEGIN_IMMEDIATE = "BEGIN IMMEDIATE"
_READ_VERSION = "PRAGMA user_version"
_ADD_COLUMN_PATTERN = re.compile(
    r"^\s*ALTER\s+TABLE\s+(?P<table>\w+)\s+ADD\s+COLUMN\s+(?P<column>\w+)\b",
    re.IGNORECASE,
)
_TABLE_GROUP = "table"
_COLUMN_GROUP = "column"
TEST_STATE_ROOTS_ENV_VAR = "SHIKIRU_TEST_STATE_ROOTS"
_OUTSIDE_TEST_ROOTS_MESSAGE = (
    "a test may open only state databases under its temporary directories: {path}"
)


class Database:
    """Opens `.shikiru/state.db` at the packaged latest schema, migrating it only for the engine."""

    def __init__(self, path: Path, *, running_engine: bool = False) -> None:
        """Point at the SQLite file `path`; no connection is opened until asked for one.

        `running_engine` is set when the engine using `path` is still running on the schema the
        database has. Openers then accept an older schema, without migrating it, so `restart` can
        stop that engine before it migrates the database.
        """
        _refuse_outside_test_roots(path)
        self._path = path
        self._running_engine = running_engine

    @property
    def path(self) -> Path:
        """Return the database file path used in actionable read errors."""
        return self._path

    def connect(self) -> sqlite3.Connection:
        """Open a read-write connection for a client, never migrating an existing database.

        Clients (CLI, MCP server, dashboard) use this to append `commands` rows and, for `Submit`,
        to allocate the task id. A database that does not exist yet is created at the latest
        schema. One whose schema is older or newer than the code's is refused and left unchanged.
        """
        if not self._path.is_file():
            return self.connect_and_migrate()
        return _require_schema(
            self._connect(mode="rw"), self._path, accepts_older=self._running_engine
        )

    def connect_and_migrate(self) -> sqlite3.Connection:
        """Create the database if needed, migrate it to the latest schema and open it read-write.

        Only the engine's start and `restart` (through `ProjectLifecycle`, once the old engine has
        stopped) use this. Every other entry point refuses an older schema instead.
        """
        make_private_dir(self._path.parent)
        create_private_file(self._path)
        connection = _require_schema(self._connect(mode="rwc"), self._path, accepts_older=True)
        connection.execute("PRAGMA journal_mode = WAL")
        try:
            _migrate(connection, self._path)
        except BaseException:
            connection.close()
            raise
        return connection

    def connect_readonly(self) -> sqlite3.Connection:
        """Open a connection SQLite itself refuses to let write, at the latest schema only."""
        try:
            connection = self._connect(mode="ro")
        except sqlite3.Error as error:
            message = f"could not open read-only database {self._path}: {error}"
            raise DatabaseError(message) from error
        return _require_schema(connection, self._path, accepts_older=self._running_engine)

    def schema_version(self, connection: sqlite3.Connection) -> int:
        """Return the migrated schema version for an open database connection."""
        return _schema_version(connection)

    def health(self) -> int:
        """Open the database as a client, returning its schema version."""
        connection: sqlite3.Connection | None = None
        try:
            connection = self.connect()
            return self.schema_version(connection)
        except sqlite3.Error as error:
            raise DatabaseError(str(error)) from error
        finally:
            if connection is not None:
                connection.close()

    def _uri(self, mode: str) -> str:
        return f"{self._path.absolute().as_uri()}?mode={mode}"

    def _connect(self, *, mode: str) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._uri(mode),
            uri=True,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection


@contextmanager
def transaction(
    connection: sqlite3.Connection, *, immediate: bool = False
) -> Generator[sqlite3.Connection]:
    """Run a block as one transaction: commits on success, rolls back on any exception.

    With `immediate` the write lock is taken at once, so what the block reads first cannot
    change before it writes.

    Composes with an already-open transaction by joining it, so multiple store operations can
    participate in one atomic unit without attempting a nested `BEGIN`.
    """
    if connection.in_transaction:
        yield connection
        return
    connection.execute(_BEGIN_IMMEDIATE if immediate else _BEGIN)
    try:
        yield connection
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    else:
        connection.execute("COMMIT")


def next_sequence(connection: sqlite3.Connection, name: str) -> int:
    """Atomically increment and return `sequences.value` for `name`, inside a transaction."""
    row = connection.execute(
        "INSERT INTO sequences (name, value) VALUES (?, 1) "
        "ON CONFLICT (name) DO UPDATE SET value = value + 1 RETURNING value",
        (name,),
    ).fetchone()
    return row[0]


def dump_json[T](adapter: TypeAdapter[T], value: T) -> str:
    """Serialise `value` to JSON text via `adapter`, for a JSON-typed column."""
    return adapter.dump_json(value).decode()


def load_json[T](adapter: TypeAdapter[T], text: str) -> T:
    """Parse `text` into `adapter`'s type, for a JSON-typed column."""
    return adapter.validate_json(text)


def format_timestamp(value: datetime) -> str:
    """Format `value` as the fixed-width UTC ISO-8601 text every timestamp column stores.

    `timespec="microseconds"` always renders the fractional part, so every stored timestamp has
    the same width and plain string comparison (as `agent_blocks.until > ?` relies on) orders
    them the same way their instants do; without it, a whole-second value's missing ".ffffff"
    only sorts correctly by accident.
    """
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def parse_timestamp(text: str | None) -> datetime | None:
    """Parse a nullable timestamp column back into a UTC-aware `datetime`."""
    return datetime.fromisoformat(text) if text is not None else None


def parse_required_timestamp(text: str) -> datetime:
    """Parse a `NOT NULL` timestamp column back into a UTC-aware `datetime`."""
    return datetime.fromisoformat(text)


def require_after_insert[T](value: T | None, message: str) -> T:
    """Unwrap `value`, or raise `RuntimeError(message)` if it's `None`.

    Guards the two ways a same-transaction insert-then-read can't come back empty in practice:
    sqlite refusing a rowid, or an immediate re-fetch by that rowid finding no row.
    """
    if value is None:
        raise RuntimeError(message)
    return value


def _migration_files() -> list[tuple[int, str]]:
    package = resources.files(_MIGRATIONS_PACKAGE)
    migrations: list[tuple[int, str]] = []
    for entry in package.iterdir():
        if entry.name.endswith(_MIGRATION_SUFFIX):
            number = int(entry.name.split(_MIGRATION_NUMBER_SEPARATOR, 1)[0])
            migrations.append((number, entry.read_text(encoding="utf-8")))
    return sorted(migrations, key=lambda migration: migration[0])


def _statements(sql: str) -> list[str]:
    return [statement.strip() for statement in sql.split(";") if statement.strip()]


def _schema_version(connection: sqlite3.Connection) -> int:
    return connection.execute(_READ_VERSION).fetchone()[0]


def _refuse_outside_test_roots(path: Path) -> None:
    """Refuse a database outside the test roots that `SHIKIRU_TEST_STATE_ROOTS` lists, if set.

    The test suite sets the variable, so every process a test spawns inherits the same limit.
    """
    listed = os.environ.get(TEST_STATE_ROOTS_ENV_VAR)
    if listed is None:
        return
    roots = [Path(root).resolve() for root in listed.split(os.pathsep) if root]
    if not any(path.resolve().is_relative_to(root) for root in roots):
        raise InvariantError(_OUTSIDE_TEST_ROOTS_MESSAGE.format(path=path))


def _require_schema(
    connection: sqlite3.Connection, path: Path, *, accepts_older: bool
) -> sqlite3.Connection:
    stored = _schema_version(connection)
    known = _migration_files()[-1][0]
    if stored == known or (accepts_older and stored < known):
        return connection
    connection.close()
    if stored > known:
        message = (
            f"state database {path} has schema version {stored}, newer than the version "
            f"{known} this Shikiru knows; use the Shikiru release that wrote it"
            f"{_restore_hint(path)}"
        )
    else:
        message = (
            f"state database {path} has schema version {stored}, but this Shikiru uses {known}; "
            "restart the engine with `shikiru restart` so it migrates the database"
        )
    raise DatabaseError(message)


def _restore_hint(path: Path) -> str:
    newest = _newest_backup(_backups_dir(path))
    if newest is None:
        return ""
    return f"; the newest backup is {newest}, copy it back over {path} to restore it"


def _migrate(connection: sqlite3.Connection, path: Path) -> None:
    migrations = _migration_files()
    latest = migrations[-1][0]
    if _schema_version(connection) >= latest:
        return
    with transaction(connection, immediate=True):
        stored = _schema_version(connection)
        if 0 < stored < latest:
            _back_up(path, stored)
    for number, sql in migrations:
        with transaction(connection, immediate=True):
            if number <= _schema_version(connection):
                continue
            for statement in _statements(sql):
                if _column_already_exists(connection, statement):
                    continue
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {number}")


def _column_already_exists(connection: sqlite3.Connection, statement: str) -> bool:
    match = _ADD_COLUMN_PATTERN.match(statement)
    if match is None:
        return False
    table = match.group(_TABLE_GROUP)
    column = match.group(_COLUMN_GROUP)
    existing = {row[1] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()}
    return column in existing


def _backups_dir(path: Path) -> Path:
    return path.parent / SCHEMA_BACKUPS_DIR_NAME


def _back_up(path: Path, schema: int) -> None:
    directory = _backups_dir(path)
    target = directory / f"{_BACKUP_PREFIX}{schema}{_BACKUP_SUFFIX}"
    try:
        make_private_dir(directory)
        target.unlink(missing_ok=True)
        create_private_file(target)
        _copy_database(path, target)
        _prune_backups(directory)
    except (OSError, sqlite3.Error) as error:
        with suppress(OSError):
            target.unlink(missing_ok=True)
        message = (
            f"could not back up state database {path} before migrating from schema {schema}: "
            f"{error}"
        )
        raise DatabaseError(message) from error


def _copy_database(source_path: Path, target: Path) -> None:
    source = sqlite3.connect(source_path)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()


def _prune_backups(directory: Path) -> None:
    for _schema, stale in _backups_by_schema(directory)[:-SCHEMA_BACKUPS_KEPT]:
        stale.unlink()


def _newest_backup(directory: Path) -> Path | None:
    backups = _backups_by_schema(directory)
    return backups[-1][1] if backups else None


def _backups_by_schema(directory: Path) -> list[tuple[int, Path]]:
    if not directory.is_dir():
        return []
    backups: list[tuple[int, Path]] = []
    for entry in directory.iterdir():
        schema = _backup_schema(entry.name)
        if schema is not None:
            backups.append((schema, entry))
    return sorted(backups, key=lambda backup: backup[0])


def _backup_schema(name: str) -> int | None:
    if not (name.startswith(_BACKUP_PREFIX) and name.endswith(_BACKUP_SUFFIX)):
        return None
    digits = name.removeprefix(_BACKUP_PREFIX).removesuffix(_BACKUP_SUFFIX)
    return int(digits) if digits.isdecimal() else None
