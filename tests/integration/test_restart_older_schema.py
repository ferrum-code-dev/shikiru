"""`restart` of an engine still running on an older schema stops it before the database migrates."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest

from shikiru.bootstrap import build_operator, migrate_state_database
from shikiru.domain.tasks import Status
from shikiru.engine.daemon import EngineLock, engine_is_running
from shikiru.errors import ConfigError
from shikiru.operator.lifecycle import ProjectLifecycle, RestartRefusedError
from shikiru.paths import engine_lock_path, state_db_path
from shikiru.process import SubprocessRunner
from shikiru.store.commands import CommandQueue
from shikiru.store.database import Database
from shikiru.tmux.client import Tmux
from shikiru.tmux.session import SessionView
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.factories import TASK_CREATED_AT
from tests.support.schema import (
    KNOWN_SCHEMA_VERSION,
    database_at_schema,
    drop_task_branch_reservation_columns,
    user_version,
)
from tests.support.store import seed_task
from tests.support.waiting import MEDIUM_WAIT_SECONDS, wait_until, wait_until_advancing

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from shikiru.config.settings import Settings

pytestmark = pytest.mark.asyncio

OLDER_SCHEMA_VERSION = KNOWN_SCHEMA_VERSION - 1
ADVANCE_SECONDS = 0.25
RUNNING_TASK_UPDATE = "UPDATE tasks SET status = ? WHERE id = ?"


class OlderEngine:
    """The engine a release on an older schema leaves running: it holds the lock and acks stop."""

    def __init__(self, root: Path, clock: FakeClock) -> None:
        self._connection = Database(state_db_path(root), running_engine=True).connect()
        self._queue = CommandQueue(self._connection, clock)
        self._lock = EngineLock(engine_lock_path(root))
        self._lock.acquire()
        self._holds_lock = True

    def stop_queued(self) -> bool:
        return bool(self._queue.pending())

    def acknowledge_stop(self) -> None:
        for queued in self._queue.pending():
            self._queue.mark_done(queued.id, None)
        self._release_lock()

    def exit(self) -> None:
        self._release_lock()
        self._connection.close()

    def _release_lock(self) -> None:
        if self._holds_lock:
            self._lock.release()
            self._holds_lock = False


def _older_project(root: Path, clock: FakeClock, *, with_running_task: bool) -> OlderEngine:
    write_minimal_project(root)
    if with_running_task:
        connection = Database(state_db_path(root)).connect_and_migrate()
        try:
            task = seed_task(connection, clock)
            connection.execute(RUNNING_TASK_UPDATE, (Status.RUNNING, task.id))
            drop_task_branch_reservation_columns(connection)
            connection.execute(f"PRAGMA user_version = {OLDER_SCHEMA_VERSION}")
        finally:
            connection.close()
    else:
        database_at_schema(state_db_path(root), OLDER_SCHEMA_VERSION)
    return OlderEngine(root, clock)


def _lifecycle(
    clock: FakeClock,
    *,
    migrator: Callable[[Path], None],
    plugin_validator: Callable[[Settings], Awaitable[None]],
) -> ProjectLifecycle:
    runner = SubprocessRunner()
    tmux = Tmux(runner)
    return ProjectLifecycle(
        runner=runner,
        tmux=tmux,
        session=SessionView(tmux),
        clock=clock,
        operator_factory=lambda root, settings: build_operator(root, settings, clock=clock),
        restart_operator_factory=lambda root, settings: build_operator(
            root, settings, clock=clock, running_engine=True
        ),
        plugin_validator=plugin_validator,
        engine_up=lambda root: engine_is_running(engine_lock_path(root)),
        state_migrator=migrator,
    )


async def _refuse_plugins(_settings: Settings) -> None:
    message = "plugin validation ends the restart after the database has been migrated"
    raise ConfigError(message)


async def _advance_until_done(clock: FakeClock, work: asyncio.Task[object]) -> None:
    async def finished() -> bool:
        return work.done()

    await wait_until_advancing(clock, finished, MEDIUM_WAIT_SECONDS, step_seconds=ADVANCE_SECONDS)


async def test_a_refused_restart_leaves_an_older_database_unmigrated(tmp_path: Path) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    engine = _older_project(tmp_path, clock, with_running_task=True)
    lifecycle = _lifecycle(clock, migrator=migrate_state_database, plugin_validator=_refuse_plugins)

    try:
        with pytest.raises(RestartRefusedError):
            await lifecycle.restart(tmp_path, (), force=False, kill_session=False)
    finally:
        engine.exit()

    assert user_version(state_db_path(tmp_path)) == OLDER_SCHEMA_VERSION


async def test_restart_migrates_an_older_database_only_after_its_engine_released_the_lock(
    tmp_path: Path,
) -> None:
    clock = FakeClock(TASK_CREATED_AT)
    engine = _older_project(tmp_path, clock, with_running_task=False)
    lock_held_at_migration: list[bool] = []

    def migrate_recording_the_lock(root: Path) -> None:
        lock_held_at_migration.append(engine_is_running(engine_lock_path(root)))
        migrate_state_database(root)

    lifecycle = _lifecycle(
        clock, migrator=migrate_recording_the_lock, plugin_validator=_refuse_plugins
    )
    restarting = asyncio.create_task(
        lifecycle.restart(tmp_path, (), force=False, kill_session=False)
    )

    await wait_until(engine.stop_queued, timeout=MEDIUM_WAIT_SECONDS)
    engine.acknowledge_stop()
    await _advance_until_done(clock, restarting)

    with pytest.raises(ConfigError):
        await restarting
    engine.exit()
    assert lock_held_at_migration == [False]
    assert user_version(state_db_path(tmp_path)) == KNOWN_SCHEMA_VERSION
