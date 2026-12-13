"""`shikiru restart` replaces a real engine and refuses to cut off a running task unless forced."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from shikiru.errors import EXIT_COMMAND_REJECTED
from shikiru.paths import state_db_path
from tests.support.engine_project import RUNNER, engine_project
from tests.support.schema import KNOWN_SCHEMA_VERSION, database_at_schema, user_version

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.process import ProcessIdentity
    from tests.support.engine_project import EngineProject
    from tests.support.tmux import TmuxServer

pytestmark = pytest.mark.asyncio

TASK_ID = "T-1"
OLDER_SCHEMA_VERSION = KNOWN_SCHEMA_VERSION - 1
SESSION_ID_FORMAT = "#{session_id}"


async def _session_id(tmux_server: TmuxServer, session: str) -> str:
    result = await tmux_server.run("display-message", "-p", "-t", f"{session}:", SESSION_ID_FORMAT)
    session_id = result.stdout.strip()
    assert session_id
    return session_id


async def _start_project(project: EngineProject) -> str:
    value = json.loads(await project.cli("--json", "start"))
    return str(value["session"])


async def _start_busy_project(project: EngineProject) -> tuple[str, ProcessIdentity]:
    session = await _start_project(project)
    await project.cli("submit", "Implement task A1 from tasks/plan.md")
    await project.eventually(lambda: project.turn_identity() is not None)
    identity = project.turn_identity()
    assert identity is not None
    return session, identity


async def test_restart_refuses_while_a_task_runs_and_leaves_engine_and_session_alone(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with engine_project(tmp_path, tmux_server) as project:
        session, identity = await _start_busy_project(project)
        session_id = await _session_id(tmux_server, session)
        engine_pid = project.engine_pid()

        code, _, stderr = await project.run("restart", "--kill-session")

        assert code == EXIT_COMMAND_REJECTED
        assert TASK_ID in stderr
        assert await _session_id(tmux_server, session) == session_id
        assert project.engine_pid() == engine_pid
        assert RUNNER.group_is_running(identity.pid)


async def test_forced_restart_with_kill_session_replaces_a_busy_engine_and_its_session(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with engine_project(tmp_path, tmux_server) as project:
        session, _ = await _start_busy_project(project)
        session_id = await _session_id(tmux_server, session)
        engine_pid = project.engine_pid()

        stdout = await project.cli("restart", "--force", "--kill-session")

        assert "Engine restarted" in stdout
        assert await _session_id(tmux_server, session) != session_id
        assert project.engine_pid() not in {None, engine_pid}


async def test_restart_replaces_an_idle_engine_and_starts_one_when_none_runs(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with engine_project(tmp_path, tmux_server) as project:
        session = await _start_project(project)
        engine_pid = project.engine_pid()

        value = json.loads(await project.cli("--json", "restart"))

        assert value["restarted"] is True
        assert value["engine"] == "up"
        assert project.engine_pid() not in {None, engine_pid}

        await project.cli("stop")
        stale_session_id = await _session_id(tmux_server, session)

        stdout = await project.cli("restart", "--kill-session")

        assert "Engine started" in stdout
        assert await _session_id(tmux_server, session) != stale_session_id
        assert project.engine_pid() is not None


async def test_restart_migrates_a_database_an_older_release_left(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    async with engine_project(tmp_path, tmux_server) as project:
        await _start_project(project)
        await project.cli("stop")
        database = state_db_path(project.root)
        for leftover in (
            database,
            database.with_name("state.db-wal"),
            database.with_name("state.db-shm"),
        ):
            leftover.unlink(missing_ok=True)
        database_at_schema(database, OLDER_SCHEMA_VERSION)

        code, _, stderr = await project.run("status")
        stdout = await project.cli("restart")

        assert code != 0
        assert "shikiru restart" in " ".join(stderr.split())
        assert "Engine started" in stdout
        assert user_version(database) == KNOWN_SCHEMA_VERSION
        assert (database.parent / "backups" / f"state-schema{OLDER_SCHEMA_VERSION}.db").is_file()
