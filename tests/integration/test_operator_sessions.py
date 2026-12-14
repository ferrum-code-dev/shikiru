from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import sys
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from shikiru.agents.contracts import Rung
from shikiru.bootstrap import build_operator, migrate_state_database
from shikiru.cli.app import app
from shikiru.cli.session_prompt import SESSION_PROMPT_SUFFIX
from shikiru.config.loader import load_settings
from shikiru.domain.ladder import pick_rung
from shikiru.domain.scheduling import WaitReason
from shikiru.domain.steps import Transition, task_acting_role
from shikiru.domain.tasks import EscalationReason, Hold, Status, Step
from shikiru.engine.daemon import EngineLock, engine_is_running
from shikiru.errors import (
    EXIT_GENERIC_ERROR,
    EXIT_NOT_INITIALISED,
    EXIT_USAGE_ERROR,
    CommandFailed,
    ConfigError,
    UsageError,
)
from shikiru.operator.lifecycle import ProjectLifecycle, home_command
from shikiru.operator.sessions import SessionLister, SessionRow
from shikiru.paths import engine_lock_path, engine_output_path, project_config_path
from shikiru.process import SpawnedTerminalProcess, SubprocessRunner
from shikiru.store.database import Database
from shikiru.store.reader import StateReader
from shikiru.store.tasks import TaskStore
from shikiru.tmux.client import Tmux, exact_target
from shikiru.tmux.session import PROJECT_DIR_ENV_VAR, SESSION_PREFIX, SessionView, session_name
from tests.support.clock import FakeClock
from tests.support.config import MINIMAL_PROJECT_CONFIG
from tests.support.git_repo import commit_all, init_repo
from tests.support.quota_waits import record_quota_wait, record_turn_start
from tests.support.store import seed_task
from tests.support.tmux import attach_tmux_client
from tests.support.waiting import MEDIUM_WAIT_SECONDS, UI_WAIT_SECONDS, wait_until

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from shikiru.domain.tasks import Role, Task
    from tests.support.store import Connection
    from tests.support.tmux import TmuxServer

START = datetime(2026, 1, 1, tzinfo=UTC)
QUOTA_BLOCK_SECONDS = 3600
QUOTA_BLOCK_UNTIL = START + timedelta(seconds=QUOTA_BLOCK_SECONDS)
SSH_TIMEOUT_SECONDS = 30
JSON_ROWS_ENV = "SHIKIRU_TEST_SESSION_ROWS"
TMUX_SOCKET_ENV = "SHIKIRU_TEST_TMUX_SOCKET"
REAL_TMUX_ENV = "SHIKIRU_TEST_REAL_TMUX"
CAPTURE_ENV = "SHIKIRU_TEST_CAPTURE"
PTY_SIZES = ((129, 41), (71, 23))
PTY_GATE_COMMAND = (
    'stty cols "$1" rows "$2" || exit; shift 2; printf "ready\\n"; '
    'IFS= read -r _ || exit; exec "$@"'
)
CLIENT_STATE_FORMAT = (
    "#{client_pid}\t#{client_session}\t#{pane_id}\t"
    "#{window_id}\t#{client_width}\t#{client_height}\t#{client_tty}"
)
CLIENT_SESSION_FORMAT = "#{client_pid}\t#{client_session}"
WINDOW_PANE_GEOMETRY_FORMAT = "#{window_width}\t#{window_height}\t#{pane_width}\t#{pane_height}"


def _make_project(root: Path, statuses: tuple[Status, ...]) -> None:
    state_dir = root / ".shikiru"
    state_dir.mkdir(parents=True)
    connection = Database(state_dir / "state.db").connect_and_migrate()
    clock = FakeClock(START)
    try:
        tasks = TaskStore(connection, clock)
        for index, status in enumerate(statuses):
            task = seed_task(connection, clock, title=f"task {index}")
            if status is Status.ESCALATED:
                transition = Transition.escalate_current(task, EscalationReason.AGENT_ERROR)
            elif status is Status.QUEUED:
                continue
            else:
                transition = Transition.stay(task, step=Step.IMPLEMENT, status=status)
            tasks.apply_transition(task.id, transition)
    finally:
        connection.close()


def _write_project_config(root: Path) -> None:
    project_config_path(root).write_text(MINIMAL_PROJECT_CONFIG)


def _make_unavailable_project(root: Path, failure_mode: str) -> None:
    state_dir = root / ".shikiru"
    if failure_mode == "missing_database":
        state_dir.mkdir(parents=True)
    elif failure_mode == "corrupt_database":
        state_dir.mkdir(parents=True)
        (state_dir / "state.db").touch()
    elif failure_mode == "deleted_state":
        _make_project(root, ())
        shutil.rmtree(state_dir)
    elif failure_mode == "malformed_task_data":
        _make_project(root, (Status.QUEUED,))
        connection = Database(state_dir / "state.db").connect_and_migrate()
        try:
            task = connection.execute("SELECT id FROM tasks").fetchone()
            assert task is not None
            connection.execute(
                "UPDATE tasks SET created_at = ? WHERE id = ?",
                (b"invalid timestamp", task["id"]),
            )
        finally:
            connection.close()


def _park_task(
    root: Path,
    index: int,
    *,
    holds: frozenset[Hold] = frozenset(),
    wait_reason: WaitReason | None = None,
) -> None:
    connection = Database(root / ".shikiru" / "state.db").connect_and_migrate()
    try:
        task = connection.execute(
            "SELECT id FROM tasks ORDER BY seq LIMIT 1 OFFSET ?", (index,)
        ).fetchone()
        assert task is not None
        tasks = TaskStore(connection, FakeClock(START))
        tasks.set_holds(task["id"], holds)
        tasks.set_wait_reason(task["id"], wait_reason)
    finally:
        connection.close()


def _first_turn(connection: Connection, clock: FakeClock, root: Path) -> tuple[Task, Role, Rung]:
    row = connection.execute("SELECT id FROM tasks ORDER BY seq LIMIT 1").fetchone()
    assert row is not None
    task = TaskStore(connection, clock).require(row["id"])
    role = task_acting_role(task)
    return task, role, pick_rung(task, role, load_settings(root))


def _record_quota_wait(root: Path, clock: FakeClock) -> None:
    connection = Database(root / ".shikiru" / "state.db").connect_and_migrate()
    try:
        task, role, rung = _first_turn(connection, clock, root)
        record_quota_wait(connection, clock, task, role=role, rung=rung, until=QUOTA_BLOCK_UNTIL)
    finally:
        connection.close()


def _restart_turn(root: Path, clock: FakeClock) -> None:
    connection = Database(root / ".shikiru" / "state.db").connect_and_migrate()
    try:
        task, role, rung = _first_turn(connection, clock, root)
        record_turn_start(connection, clock, task, role, rung)
    finally:
        connection.close()


async def _turn_counts(lister: SessionLister) -> tuple[int, int]:
    [row] = (await lister.list_sessions()).rows
    return row.running, row.waiting


async def _add_session(server: TmuxServer, name: str, project_dir: Path) -> None:
    await server.run(
        "new-session",
        "-d",
        "-s",
        name.replace("#{", "##{"),
        "-e",
        f"{PROJECT_DIR_ENV_VAR}={project_dir}",
    )


def _lister(server: TmuxServer, clock: FakeClock | None = None) -> SessionLister:
    clock = FakeClock(START) if clock is None else clock

    def read_project(root: Path) -> StateReader:
        return StateReader(Database(root / ".shikiru" / "state.db"), clock)

    return SessionLister(
        tmux=Tmux(server.runner, socket=server.socket_name, env=server.env),
        runner=server.runner,
        engine_up=lambda root: engine_is_running(engine_lock_path(root)),
        reader_factory=read_project,
        clock=clock,
        remote_timeout_seconds=SSH_TIMEOUT_SECONDS,
    )


def _write_executable(directory: Path, name: str, source: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    executable = directory / name
    executable.write_text(f"#!{sys.executable}\n{source}")
    executable.chmod(0o755)
    return executable


def _fake_tmux(directory: Path) -> None:
    _write_executable(
        directory,
        "tmux",
        """
import json
import os
import sys
from pathlib import Path

arguments = sys.argv[1:]
if arguments[0] == "if-shell":
    Path(os.environ["SHIKIRU_TEST_CAPTURE"]).write_text(json.dumps(arguments))
    raise SystemExit(0)
real_tmux = os.environ["SHIKIRU_TEST_REAL_TMUX"]
os.execv(real_tmux, [real_tmux, "-L", os.environ["SHIKIRU_TEST_TMUX_SOCKET"], *arguments])
""",
    )


def _private_tmux_proxy(directory: Path) -> None:
    _write_executable(
        directory,
        "tmux",
        """
import os
import sys

real_tmux = os.environ["SHIKIRU_TEST_REAL_TMUX"]
arguments = sys.argv[1:]
os.execv(real_tmux, [real_tmux, "-L", os.environ["SHIKIRU_TEST_TMUX_SOCKET"], *arguments])
""",
    )


def _test_env(directory: Path, capture: Path, server: TmuxServer) -> dict[str, str]:
    real_tmux = shutil.which("tmux")
    if real_tmux is None:
        message = "tmux is required for this integration test"
        raise RuntimeError(message)
    path = os.environ.get("PATH", "")
    return {
        **os.environ,
        "PATH": f"{directory}{os.pathsep}{path}",
        REAL_TMUX_ENV: real_tmux,
        TMUX_SOCKET_ENV: server.socket_name,
        CAPTURE_ENV: str(capture),
        "COLUMNS": "180",
        "NO_COLOR": "1",
    }


async def _client_state(server: TmuxServer, session: str, pid: int) -> tuple[str, ...]:
    result = await server.run(
        "list-clients", "-t", exact_target(session), "-F", CLIENT_STATE_FORMAT
    )
    for row in result.stdout.splitlines():
        fields = tuple(row.split("\t"))
        if fields[0] == str(pid):
            return fields[1:]
    message = f"tmux has no client for process {pid} in {session}"
    raise AssertionError(message)


async def _client_session(server: TmuxServer, pid: int) -> str | None:
    result = await server.run("list-clients", "-F", CLIENT_SESSION_FORMAT, check=False)
    for row in result.stdout.splitlines():
        client_pid, session = row.split("\t")
        if client_pid == str(pid):
            return session
    return None


async def _window_pane_geometry(server: TmuxServer, session: str) -> tuple[int, ...]:
    result = await server.run(
        "display-message",
        "-p",
        "-t",
        f"{exact_target(session)}:",
        WINDOW_PANE_GEOMETRY_FORMAT,
    )
    return tuple(int(value) for value in result.stdout.split("\t"))


async def _session_client_panes(server: TmuxServer, session: str) -> list[str]:
    return await Tmux(
        server.runner, socket=server.socket_name, env=server.env
    ).session_client_panes(session)


async def _no_session_clients(server: TmuxServer, session: str) -> bool:
    return not await _session_client_panes(server, session)


async def _session_has_clients(server: TmuxServer, session: str) -> bool:
    return bool(await _session_client_panes(server, session))


async def _spawn_gated_terminal(
    runner: SubprocessRunner,
    command: Sequence[str],
    *,
    size: tuple[int, int],
    env: dict[str, str],
) -> SpawnedTerminalProcess:
    columns, rows = size
    return await runner.spawn_terminal(
        [
            "/bin/sh",
            "-c",
            PTY_GATE_COMMAND,
            "sh",
            str(columns),
            str(rows),
            *command,
        ],
        env=env,
    )


async def _run_cli(
    arguments: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    input_text: str | None = None,
) -> tuple[str, int]:
    result = await SubprocessRunner().run(
        [sys.executable, "-m", "shikiru", *arguments],
        timeout=UI_WAIT_SECONDS,
        cwd=cwd,
        env=env,
        input_text=input_text,
    )
    return result.stdout + result.stderr, result.returncode


async def _ambiguous_attach_env(
    tmp_path: Path, tmux_server: TmuxServer
) -> tuple[dict[str, str], Path]:
    first_project = tmp_path / "first project"
    second_project = tmp_path / "second project"
    _make_project(first_project, ())
    _make_project(second_project, ())
    await _add_session(tmux_server, f"{SESSION_PREFIX}first", first_project)
    await _add_session(tmux_server, f"{SESSION_PREFIX}second", second_project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)
    return env, capture


async def _run_cli_in_terminal(
    arguments: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    interrupt: bool = False,
) -> tuple[str, int]:
    process = await SubprocessRunner().spawn_terminal(
        [sys.executable, "-m", "shikiru", *arguments],
        cwd=cwd,
        env=env,
    )
    try:
        if interrupt:
            await wait_until(
                lambda: SESSION_PROMPT_SUFFIX.encode() in process.output,
                timeout=UI_WAIT_SECONDS,
            )
            process.send_interrupt()
        await wait_until(lambda: process.returncode is not None, timeout=UI_WAIT_SECONDS)
        assert process.returncode is not None
        return process.output.decode(errors="replace"), process.returncode
    finally:
        await process.stop()


def _assert_session_data(
    output: str, session: str, project_dir: str, counts: tuple[int, ...]
) -> None:
    compact_output = "".join(output.split())
    assert "".join(session.split()) in compact_output
    assert "".join(project_dir.split()) in compact_output
    assert "up" in output
    assert all(str(count) in compact_output for count in counts)


@pytest.mark.asyncio
async def test_lister_reads_two_projects_progress_and_liveness_without_mutations(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    first = tmp_path / "first project"
    second = tmp_path / "second project"
    _make_project(
        first,
        (Status.RUNNING, Status.INTEGRATING, Status.QUEUED, Status.ESCALATED),
    )
    _write_project_config(first)
    _make_project(second, (Status.QUEUED,))
    first_session = f"{SESSION_PREFIX}first project"
    second_session = f"{SESSION_PREFIX}second project"
    await _add_session(tmux_server, first_session, first)
    await _add_session(tmux_server, second_session, second)

    first_state = first / ".shikiru"
    second_state = second / ".shikiru"
    first_lock = EngineLock(first_state / "engine.lock")
    first_lock.acquire()
    active_writer = Database(first_state / "state.db").connect_and_migrate()
    committed_task = seed_task(active_writer, FakeClock(START), title="committed WAL task")
    assert committed_task.status is Status.QUEUED
    wal_path = first_state / "state.db-wal"
    assert wal_path.is_file()
    assert wal_path.stat().st_size > 0

    def snapshot() -> dict[Path, dict[str, tuple[int, str, int]]]:
        return {
            state: {
                path.name: (
                    path.stat().st_size,
                    hashlib.sha256(path.read_bytes()).hexdigest(),
                    path.stat().st_mtime_ns,
                )
                for path in state.iterdir()
                if path.is_file() and path.name != "state.db-shm"
            }
            for state in (first_state, second_state)
        }

    snapshots = snapshot()
    try:
        listing = await _lister(tmux_server).list_sessions()
        rows = listing.rows
        after_listing = snapshot()
    finally:
        active_writer.close()
        first_lock.release()

    by_session = {row.session: row for row in rows}
    assert set(by_session) == {first_session, second_session}
    assert listing.diagnostics == ()
    assert by_session[first_session].project_dir == str(first)
    assert by_session[first_session].engine_state == "up"
    assert (
        by_session[first_session].running,
        by_session[first_session].queued,
        by_session[first_session].escalated,
    ) == (2, 2, 1)
    assert by_session[second_session].engine_state == "down"
    assert (by_session[second_session].running, by_session[second_session].queued) == (0, 1)
    changes: dict[str, dict[str, object]] = {}
    for state, before_files in snapshots.items():
        after_files = after_listing[state]
        for name in before_files.keys() | after_files.keys():
            before = before_files.get(name)
            after = after_files.get(name)
            if before == after or name == "state.db-shm":
                continue
            if (
                name == "state.db-wal"
                and before is None
                and after is not None
                and after[0] == 0
                and after[1] == hashlib.sha256(b"").hexdigest()
            ):
                continue
            changes.setdefault(state.parent.name, {})[name] = (before, after)
    assert not changes, changes


@pytest.mark.asyncio
async def test_cli_lists_an_absent_tmux_server_as_empty(tmp_path: Path) -> None:
    socket = f"shikiru-missing-{tmp_path.name}"
    tmux = Tmux(SubprocessRunner(), socket=socket)

    assert await tmux.list_sessions() == []

    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    real_tmux = shutil.which("tmux")
    assert real_tmux is not None
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        REAL_TMUX_ENV: real_tmux,
        TMUX_SOCKET_ENV: socket,
        "COLUMNS": "80",
        "NO_COLOR": "1",
    }
    runner = SubprocessRunner()
    human = await runner.run(
        [sys.executable, "-m", "shikiru", "ls"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=tmp_path,
        env=env,
        check=False,
    )
    structured = await runner.run(
        [sys.executable, "-m", "shikiru", "--json", "ls"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=tmp_path,
        env=env,
        check=False,
    )

    assert human.returncode == 0
    assert human.stderr == ""
    assert "No Shikiru sessions found" in human.stdout
    assert structured.returncode == 0
    assert structured.stderr == ""
    assert json.loads(structured.stdout) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "message",
    [
        "no server running on /tmp/tmux-test/default\n",
        "error connecting to /tmp/tmux-test/default (No such file or directory)\n",
    ],
)
async def test_tmux_session_listing_treats_both_missing_socket_errors_as_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
) -> None:
    bin_dir = tmp_path / "bin"
    escaped_message = repr(message)
    _write_executable(
        bin_dir,
        "tmux",
        f"import sys\nprint({escaped_message}, end='', file=sys.stderr)\nraise SystemExit(1)\n",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    assert await Tmux(SubprocessRunner()).list_sessions() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_mode",
    ["missing_database", "corrupt_database", "deleted_state", "malformed_task_data"],
)
async def test_lister_surfaces_unavailable_project_database(
    tmp_path: Path, tmux_server: TmuxServer, failure_mode: str
) -> None:
    project = tmp_path / "O'Brien ; unavailable [project]"
    healthy = tmp_path / "healthy"
    state_dir = project / ".shikiru"
    _make_unavailable_project(project, failure_mode)
    _make_project(healthy, (Status.QUEUED,))
    stale_session = f"{SESSION_PREFIX}O'Brien ; unavailable [project]"
    healthy_session = f"{SESSION_PREFIX}healthy"
    await _add_session(tmux_server, stale_session, project)
    await _add_session(tmux_server, healthy_session, healthy)

    listing = await _lister(tmux_server).list_sessions()

    assert [row.session for row in listing.rows] == [healthy_session]
    assert len(listing.diagnostics) == 1
    diagnostic = listing.diagnostics[0]
    assert diagnostic.session == stale_session
    assert diagnostic.project_dir == str(project)
    assert diagnostic.reason
    assert diagnostic.session_id is not None
    kill_command = diagnostic.repair_commands[0]
    assert kill_command.endswith(f"'{diagnostic.session_id}'")
    assert exact_target(stale_session) not in kill_command
    assert shlex.split(diagnostic.repair_commands[0]) == [
        "tmux",
        "kill-session",
        "-t",
        diagnostic.session_id,
    ]
    assert shlex.split(diagnostic.repair_commands[1]) == [
        "shikiru",
        "--project",
        str(project),
        "init",
    ]
    if failure_mode == "deleted_state":
        assert not state_dir.exists()
    elif failure_mode == "missing_database":
        assert not (state_dir / "state.db").exists()
    elif failure_mode == "corrupt_database":
        assert (state_dir / "state.db").stat().st_size == 0
    else:
        connection = Database(state_dir / "state.db").connect_and_migrate()
        try:
            stored_task = connection.execute("SELECT created_at FROM tasks").fetchone()
            assert stored_task is not None
            assert stored_task[0] == b"invalid timestamp"
        finally:
            connection.close()


@pytest.mark.asyncio
async def test_missing_project_directory_only_offers_removing_the_retained_session(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "vanished project"
    _make_project(project, ())
    session = f"{SESSION_PREFIX}vanished project"
    await _add_session(tmux_server, session, project)
    shutil.rmtree(project)

    listing = await _lister(tmux_server).list_sessions()

    assert not listing.rows
    assert len(listing.diagnostics) == 1
    diagnostic = listing.diagnostics[0]
    assert diagnostic.project_dir == str(project)
    assert diagnostic.session_id is not None
    assert len(diagnostic.repair_commands) == 1
    assert shlex.split(diagnostic.repair_commands[0]) == [
        "tmux",
        "kill-session",
        "-t",
        diagnostic.session_id,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("project_dir", [None, "relative/project"])
async def test_lister_isolates_missing_or_relative_session_project_metadata(
    tmp_path: Path,
    tmux_server: TmuxServer,
    project_dir: str | None,
) -> None:
    healthy = tmp_path / "healthy project"
    _make_project(healthy, (Status.QUEUED,))
    healthy_session = f"{SESSION_PREFIX}healthy"
    stale_session = f"{SESSION_PREFIX}unavailable"
    await _add_session(tmux_server, healthy_session, healthy)
    await tmux_server.run("new-session", "-d", "-s", stale_session)
    if project_dir is not None:
        await tmux_server.run(
            "set-environment", "-t", exact_target(stale_session), PROJECT_DIR_ENV_VAR, project_dir
        )

    listing = await _lister(tmux_server).list_sessions()

    assert [row.session for row in listing.rows] == [healthy_session]
    assert len(listing.diagnostics) == 1
    diagnostic = listing.diagnostics[0]
    assert diagnostic.session == stale_session
    assert diagnostic.project_dir == project_dir
    assert diagnostic.reason
    assert diagnostic.session_id is not None
    assert len(diagnostic.repair_commands) == 1
    assert shlex.split(diagnostic.repair_commands[0]) == [
        "tmux",
        "kill-session",
        "-t",
        diagnostic.session_id,
    ]


@pytest.mark.asyncio
async def test_lister_omits_session_removal_when_tmux_cannot_supply_a_native_id(
    tmp_path: Path,
    tmux_server: TmuxServer,
) -> None:
    project = tmp_path / "unavailable project"
    _make_project(project, ())
    (project / ".shikiru" / "state.db").unlink()
    session = f"{SESSION_PREFIX}unavailable"
    await _add_session(tmux_server, session, project)
    real_tmux = shutil.which("tmux")
    assert real_tmux is not None
    bin_dir = tmp_path / "tmux-bin"
    _write_executable(
        bin_dir,
        "tmux",
        "import os, sys\n"
        "arguments = sys.argv[1:]\n"
        "if '#{session_id}' in arguments[-1]:\n"
        "    print('session id lookup failed', file=sys.stderr)\n"
        "    raise SystemExit(1)\n"
        f"os.execv({real_tmux!r}, [{real_tmux!r}, *arguments])\n",
    )
    environment = {
        **tmux_server.env,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
    }
    runner = tmux_server.runner
    lister = SessionLister(
        tmux=Tmux(runner, socket=tmux_server.socket_name, env=environment),
        runner=runner,
        engine_up=lambda _root: False,
        reader_factory=lambda root: StateReader(
            Database(root / ".shikiru" / "state.db"), FakeClock(START)
        ),
        clock=FakeClock(START),
        remote_timeout_seconds=SSH_TIMEOUT_SECONDS,
    )

    listing = await lister.list_sessions()

    diagnostic = listing.diagnostics[0]
    assert diagnostic.session_id is None
    assert all("kill-session" not in command for command in diagnostic.repair_commands)
    assert "session id lookup failed" in diagnostic.note


@pytest.mark.asyncio
async def test_tmux_session_listing_does_not_hide_non_socket_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_dir = tmp_path / "bin"
    _write_executable(
        bin_dir,
        "tmux",
        "import sys\nprint('permission denied', file=sys.stderr)\nraise SystemExit(1)\n",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    with pytest.raises(CommandFailed):
        await Tmux(SubprocessRunner()).list_sessions()


@pytest.mark.asyncio
async def test_session_metadata_transport_failure_remains_global(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bin_dir = tmp_path / "bin"
    _write_executable(
        bin_dir,
        "tmux",
        "import sys\n"
        "if sys.argv[1] == 'list-sessions':\n"
        "    print('[shikiru] retained')\n"
        "    raise SystemExit(0)\n"
        "print('error connecting to private tmux socket (Permission denied)', file=sys.stderr)\n"
        "raise SystemExit(1)\n",
    )
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    runner = SubprocessRunner()

    def unexpected_reader(_root: Path) -> StateReader:
        raise AssertionError

    lister = SessionLister(
        tmux=Tmux(runner),
        runner=runner,
        engine_up=lambda _root: False,
        reader_factory=unexpected_reader,
        clock=FakeClock(START),
        remote_timeout_seconds=SSH_TIMEOUT_SECONDS,
    )

    with pytest.raises(CommandFailed):
        await lister.list_sessions()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "holds", "wait_reason", "expected"),
    [
        pytest.param(Status.RUNNING, frozenset[Hold](), None, (1, 0), id="running turn"),
        pytest.param(Status.RUNNING, frozenset({Hold.PAUSED}), None, (0, 1), id="paused turn"),
        pytest.param(
            Status.RUNNING,
            frozenset({Hold.INTERVENTION}),
            None,
            (0, 1),
            id="operator-owned turn",
        ),
        pytest.param(
            Status.INTEGRATING,
            frozenset[Hold](),
            WaitReason.PR_OPEN,
            (0, 1),
            id="turn waiting on a pull request",
        ),
        pytest.param(Status.INTEGRATING, frozenset[Hold](), None, (1, 0), id="integrating turn"),
    ],
)
async def test_lister_counts_held_or_waiting_turns_as_waiting_not_running(
    tmp_path: Path,
    tmux_server: TmuxServer,
    *,
    status: Status,
    holds: frozenset[Hold],
    wait_reason: WaitReason | None,
    expected: tuple[int, int],
) -> None:
    project = tmp_path / "project"
    _make_project(project, (status,))
    _write_project_config(project)
    _park_task(project, 0, holds=holds, wait_reason=wait_reason)
    session = f"{SESSION_PREFIX}project"
    await _add_session(tmux_server, session, project)

    [row] = (await _lister(tmux_server).list_sessions()).rows

    assert (row.running, row.waiting) == expected
    assert (row.queued, row.escalated) == (0, 0)


@pytest.mark.asyncio
async def test_turn_in_a_quota_wait_is_waiting_only_while_its_block_holds(
    tmp_path: Path,
    tmux_server: TmuxServer,
) -> None:
    project = tmp_path / "project"
    _make_project(project, (Status.RUNNING,))
    _write_project_config(project)
    await _add_session(tmux_server, f"{SESSION_PREFIX}project", project)
    clock = FakeClock(START)
    lister = _lister(tmux_server, clock)

    assert await _turn_counts(lister) == (1, 0)
    _record_quota_wait(project, clock)
    assert await _turn_counts(lister) == (0, 1)
    clock.advance(QUOTA_BLOCK_SECONDS)
    assert await _turn_counts(lister) == (1, 0)


@pytest.mark.asyncio
async def test_turn_quota_wait_uses_started_agent_when_rung_index_is_out_of_range(
    tmp_path: Path,
    tmux_server: TmuxServer,
) -> None:
    project = tmp_path / "project"
    _make_project(project, (Status.RUNNING,))
    _write_project_config(project)
    session = f"{SESSION_PREFIX}project"
    await _add_session(tmux_server, session, project)
    clock = FakeClock(START)
    connection = Database(project / ".shikiru" / "state.db").connect_and_migrate()
    try:
        task, role, _ = _first_turn(connection, clock, project)
        started_rung = Rung(agent="start-override", model="model")
        assert load_settings(project).roles.implementer.ladder[0].agent != started_rung.agent
        record_quota_wait(
            connection,
            clock,
            task,
            role=role,
            rung=started_rung,
            until=QUOTA_BLOCK_UNTIL,
        )
        connection.execute(
            "UPDATE tasks SET rung_index = ? WHERE id = ?",
            (json.dumps({role.value: 99}), task.id),
        )
    finally:
        connection.close()

    listing = await _lister(tmux_server, clock).list_sessions()
    assert not listing.diagnostics, listing.diagnostics
    [row] = listing.rows

    assert (row.running, row.waiting) == (0, 1)


@pytest.mark.asyncio
async def test_turn_is_running_again_once_it_restarts_after_its_quota_failure(
    tmp_path: Path,
    tmux_server: TmuxServer,
) -> None:
    project = tmp_path / "project"
    _make_project(project, (Status.RUNNING,))
    _write_project_config(project)
    await _add_session(tmux_server, f"{SESSION_PREFIX}project", project)
    clock = FakeClock(START)
    lister = _lister(tmux_server, clock)
    _record_quota_wait(project, clock)
    assert await _turn_counts(lister) == (0, 1)

    _restart_turn(project, clock)

    assert await _turn_counts(lister) == (1, 0)


@pytest.mark.asyncio
async def test_cli_local_and_remote_ls_work_without_an_initialized_current_project(  # noqa: PLR0915
    tmp_path: Path,
    tmux_server: TmuxServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project with spaces"
    _make_project(project, (Status.RUNNING, Status.RUNNING, Status.QUEUED))
    _write_project_config(project)
    _park_task(project, 1, holds=frozenset({Hold.PAUSED}))
    engine_lock = EngineLock(engine_lock_path(project))
    engine_lock.acquire()
    session = f"{SESSION_PREFIX}project with spaces"
    await _add_session(tmux_server, session, project)
    uninitialized = tmp_path / "outside project"
    uninitialized.mkdir()
    monkeypatch.chdir(uninitialized)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "ssh-list-argv.json"
    remote_row = SessionRow(
        session=f"{SESSION_PREFIX}remote [literal] " + "session-segment-" * 5,
        project_dir="/remote project/[literal]/" + "path-segment-" * 7,
        engine_state="up",
        running=3,
        waiting=2,
        queued=2,
        escalated=1,
    )
    _write_executable(
        bin_dir,
        "ssh",
        """
import json
import os
import sys
from pathlib import Path

Path(os.environ["SHIKIRU_TEST_CAPTURE"]).write_text(json.dumps(sys.argv[1:]))
print(os.environ["SHIKIRU_TEST_SESSION_ROWS"])
""",
    )
    env = _test_env(bin_dir, capture, tmux_server)
    env[JSON_ROWS_ENV] = json.dumps([remote_row.model_dump(mode="json")])
    runner = CliRunner()

    try:
        local_result = await asyncio.to_thread(runner.invoke, app, ["ls", "--json"], env=env)
        remote_result = await SubprocessRunner().run(
            [sys.executable, "-m", "shikiru", "--host", "remote.example", "ls", "--json"],
            timeout=MEDIUM_WAIT_SECONDS,
            env=env,
        )
        remote_argv = capture.read_text()
        listing_cases = (
            (None, session, str(project), (1, 1, 1, 0)),
            (
                "remote.example",
                remote_row.session,
                remote_row.project_dir,
                (
                    remote_row.running,
                    remote_row.waiting,
                    remote_row.queued,
                    remote_row.escalated,
                ),
            ),
        )
        for width in (80, 60, 40):
            for host, identity, project_dir, counts in listing_cases:
                if host is None:
                    result = await asyncio.to_thread(
                        runner.invoke,
                        app,
                        ["ls"],
                        env={**env, "COLUMNS": str(width)},
                    )
                    out = result.stdout
                    code = result.exit_code
                else:
                    remote_run = await SubprocessRunner().run(
                        [sys.executable, "-m", "shikiru", "--host", host, "ls"],
                        timeout=MEDIUM_WAIT_SECONDS,
                        env={**env, "COLUMNS": str(width)},
                    )
                    out = remote_run.stdout
                    code = remote_run.returncode
                assert code == 0
                _assert_session_data(out, identity, project_dir, counts)
    finally:
        engine_lock.release()

    local_rows = json.loads(local_result.stdout)

    assert local_result.exit_code == 0
    assert all(
        local_rows[0][field] == value
        for field, value in (
            ("session", session),
            ("project_dir", str(project)),
            ("engine_state", "up"),
            ("running", 1),
            ("waiting", 1),
            ("queued", 1),
        )
    )
    assert remote_result.returncode == 0
    assert json.loads(remote_result.stdout) == [remote_row.model_dump(mode="json")]
    assert json.loads(remote_argv) == ["--", "remote.example", "shikiru ls --json"]
    capture_before_invalid_host = capture.read_text()
    invalid_host_via_runner = await SubprocessRunner().run(
        [
            sys.executable,
            "-m",
            "shikiru",
            "--host",
            "-oProxyCommand=touch /tmp/not-run",
            "ls",
            "--json",
        ],
        timeout=MEDIUM_WAIT_SECONDS,
        env=env,
        check=False,
    )
    assert invalid_host_via_runner.returncode == 2
    assert "invalid SSH host" in invalid_host_via_runner.stderr
    assert capture.read_text() == capture_before_invalid_host
    invalid_host_result = await asyncio.to_thread(
        runner.invoke,
        app,
        ["--host=-oProxyCommand=touch /tmp/not-run", "ls", "--json"],
        env=env,
    )
    assert invalid_host_result.exit_code == 2
    assert "invalid SSH host" in invalid_host_result.stderr
    assert capture.read_text() == capture_before_invalid_host


@pytest.mark.asyncio
async def test_cli_ls_keeps_healthy_json_rows_and_reports_unavailable_projects(
    tmp_path: Path,
    tmux_server: TmuxServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    healthy = tmp_path / "healthy project"
    unavailable = tmp_path / "O'Brien ; unavailable [project]"
    _make_project(healthy, (Status.QUEUED,))
    _make_project(unavailable, ())
    healthy_session = f"{SESSION_PREFIX}healthy project"
    unavailable_session = f"{SESSION_PREFIX}O'Brien ; unavailable [project]"
    await _add_session(tmux_server, healthy_session, healthy)
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    runner = CliRunner()

    await _add_session(tmux_server, unavailable_session, unavailable)
    shutil.rmtree(unavailable / ".shikiru")
    structured = await asyncio.to_thread(
        runner.invoke,
        app,
        ["--json", "ls"],
        env=env,
    )
    human = await asyncio.to_thread(runner.invoke, app, ["ls"], env=env)

    assert structured.exit_code == EXIT_GENERIC_ERROR
    assert json.loads(structured.stdout) == [
        {
            "session": healthy_session,
            "project_dir": str(healthy),
            "engine_state": "down",
            "running": 0,
            "waiting": 0,
            "queued": 1,
            "escalated": 0,
        }
    ]
    diagnostic_id = await Tmux(
        tmux_server.runner, socket=tmux_server.socket_name, env=tmux_server.env
    ).session_id(unavailable_session)
    [failure] = json.loads(structured.stderr)
    assert failure["error"] == "session_unavailable"
    assert failure["session"] == unavailable_session
    assert failure["tmux_id"] == diagnostic_id
    assert failure["project_dir"] == str(unavailable)
    assert failure["reason"]
    assert failure["note"]
    assert failure["hints"] == [
        shlex.join(("tmux", "kill-session", "-t", diagnostic_id)),
        shlex.join(("shikiru", "--project", str(unavailable), "init")),
    ]
    assert human.exit_code == EXIT_GENERIC_ERROR
    assert healthy_session in human.stdout
    assert str(healthy) in human.stdout
    assert unavailable_session in human.stderr

    (healthy / ".shikiru" / "state.db").unlink()
    all_unavailable = await asyncio.to_thread(
        runner.invoke,
        app,
        ["--json", "ls"],
        env=env,
    )

    assert all_unavailable.exit_code == EXIT_GENERIC_ERROR
    assert json.loads(all_unavailable.stdout) == []
    failures = json.loads(all_unavailable.stderr)
    assert sorted(failure["session"] for failure in failures) == sorted(
        [healthy_session, unavailable_session]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("remote_exit_code", [0, 1, 2, 255])
async def test_remote_ls_preserves_valid_partial_rows_and_scopes_raw_diagnostics(
    tmp_path: Path,
    tmux_server: TmuxServer,
    remote_exit_code: int,
) -> None:
    bin_dir = tmp_path / "bin"
    capture = tmp_path / "ssh-argv.json"
    row = SessionRow(
        session=f"{SESSION_PREFIX}remote healthy",
        project_dir="/remote/healthy",
        engine_state="up",
        running=1,
        waiting=0,
        queued=2,
        escalated=0,
    )
    _write_executable(
        bin_dir,
        "ssh",
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path(os.environ['SHIKIRU_TEST_CAPTURE']).write_text(json.dumps(sys.argv[1:]))\n"
        "if int(os.environ['SHIKIRU_TEST_REMOTE_EXIT_CODE']) != 255:\n"
        "    print(os.environ['SHIKIRU_TEST_SESSION_ROWS'])\n"
        "print('remote diagnostic with raw detail', file=sys.stderr)\n"
        f"raise SystemExit({remote_exit_code})\n",
    )
    env = _test_env(bin_dir, capture, tmux_server)
    env[JSON_ROWS_ENV] = json.dumps([row.model_dump(mode="json")])
    env["SHIKIRU_TEST_REMOTE_EXIT_CODE"] = str(remote_exit_code)
    result = await SubprocessRunner().run(
        [sys.executable, "-m", "shikiru", "--host", "remote.example", "ls", "--json"],
        timeout=MEDIUM_WAIT_SECONDS,
        env=env,
        check=False,
    )

    assert json.loads(capture.read_text()) == ["--", "remote.example", "shikiru ls --json"]
    if remote_exit_code in {0, 1}:
        expected_exit = EXIT_GENERIC_ERROR if remote_exit_code else 0
        assert result.returncode == expected_exit
        assert json.loads(result.stdout) == [row.model_dump(mode="json")]
        assert "remote diagnostic with raw detail" in result.stderr
    else:
        assert result.returncode == remote_exit_code
        if remote_exit_code == 255:
            assert result.stdout == ""
        else:
            assert json.loads(result.stdout) == [row.model_dump(mode="json")]
        assert "remote diagnostic with raw detail" in result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("inside_tmux", "expected_operation"),
    [(False, "attach-session"), (True, "switch-client")],
)
async def test_cli_attach_uses_a_listed_exact_target_and_tmux_context(
    tmp_path: Path,
    tmux_server: TmuxServer,
    inside_tmux: bool,
    expected_operation: str,
) -> None:
    project = tmp_path / "project dir"
    _make_project(project, ())
    _write_project_config(project)
    session = f"{SESSION_PREFIX}quoted ' project"
    await _add_session(tmux_server, session, project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    if inside_tmux:
        env["TMUX"] = "private-session"
    else:
        env.pop("TMUX", None)
    result = await SubprocessRunner().run(
        [sys.executable, "-m", "shikiru", "--project", str(project), "attach"],
        timeout=MEDIUM_WAIT_SECONDS,
        env=env,
        cwd=tmp_path,
    )

    assert result.returncode == 0
    guarded_command = json.loads(capture.read_text())
    assert guarded_command[:4] == ["if-shell", "-F", "-t", f"={session}:"]
    assert shlex.split(guarded_command[-1]) == [
        expected_operation,
        "-t",
        exact_target(session),
    ]


@pytest.mark.asyncio
async def test_managed_attach_preserves_the_live_client_and_allows_reattach_after_detach(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "literal project"
    other_project = tmp_path / "other project"
    _make_project(project, ())
    _make_project(other_project, ())
    _write_project_config(project)
    _write_project_config(other_project)
    session = f"{SESSION_PREFIX}literal ' ; $ #{{client_pid}}"
    other_session = f"{SESSION_PREFIX}other project"
    await _add_session(tmux_server, session, project)
    await _add_session(tmux_server, other_session, other_project)
    bin_dir = tmp_path / "bin"
    _private_tmux_proxy(bin_dir)
    env = _test_env(bin_dir, tmp_path / "unused-capture.json", tmux_server)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    runner = SubprocessRunner()

    async with attach_tmux_client(tmux_server, exact_target(session)) as first_client:
        original_state = await _client_state(tmux_server, session, first_client.process.pid)
        _, returncode = await _run_cli_in_terminal(
            ["--project", str(project), "attach"], cwd=tmp_path, env=env
        )

        assert returncode == EXIT_USAGE_ERROR
        assert await _session_client_panes(tmux_server, session) == [original_state[1]]
        assert await _client_state(tmux_server, session, first_client.process.pid) == original_state

        other_client = await runner.spawn_terminal(
            [sys.executable, "-m", "shikiru", "--project", str(other_project), "attach"],
            cwd=tmp_path,
            env=env,
        )
        try:
            await wait_until(
                lambda: _session_has_clients(tmux_server, other_session),
                timeout=UI_WAIT_SECONDS,
            )
            assert await _session_client_panes(tmux_server, other_session)
            assert (
                await _client_state(tmux_server, session, first_client.process.pid)
                == original_state
            )
        finally:
            await other_client.stop()

        await tmux_server.run("detach-client", "-t", original_state[-1])
        await wait_until(lambda: _no_session_clients(tmux_server, session), timeout=UI_WAIT_SECONDS)
        assert await _session_client_panes(tmux_server, session) == []

        reattached = await runner.spawn_terminal(
            [sys.executable, "-m", "shikiru", "--project", str(project), "attach"],
            cwd=tmp_path,
            env=env,
        )
        try:
            await wait_until(
                lambda: _session_has_clients(tmux_server, session),
                timeout=UI_WAIT_SECONDS,
            )
            attached_state = await _client_state(tmux_server, session, reattached.pid)
            assert attached_state[0:5] == original_state[0:5]
        finally:
            await reattached.stop()
            await wait_until(
                lambda: _no_session_clients(tmux_server, session),
                timeout=UI_WAIT_SECONDS,
            )
            assert await _session_client_panes(tmux_server, session) == []


@pytest.mark.asyncio
async def test_attach_from_the_only_client_already_showing_target_is_a_noop(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "same client project"
    _make_project(project, ())
    _write_project_config(project)
    session = f"{SESSION_PREFIX}same client project"
    await _add_session(tmux_server, session, project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env["TMUX"] = "private-session"

    async with attach_tmux_client(tmux_server, exact_target(session)) as client:
        state = await _client_state(tmux_server, session, client.process.pid)
        env["TMUX_PANE"] = state[1]
        result = await SubprocessRunner().run(
            [sys.executable, "-m", "shikiru", "--project", str(project), "attach"],
            timeout=MEDIUM_WAIT_SECONDS,
            cwd=tmp_path,
            env=env,
        )

        assert result.returncode == 0
        assert not capture.exists()
        assert await _client_state(tmux_server, session, client.process.pid) == state


@pytest.mark.asyncio
async def test_start_attach_refuses_before_engine_or_session_mutation_when_busy(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "lifecycle project"
    _make_project(project, ())
    (project / ".shikiru" / "config.toml").write_text(
        """
[project]
name = "lifecycle"

[agents.fake]

[roles.leader]
ladder = [{agent = "fake", model = "default"}]

[roles.implementer]
escalate_after = 2
ladder = [{agent = "fake", model = "default"}]

[roles.helper]
ladder = [{agent = "fake", model = "default"}]
"""
    )
    settings = load_settings(project)
    tmux = Tmux(tmux_server.runner, socket=tmux_server.socket_name, env=tmux_server.env)
    session = session_name(settings.project.name)
    target = exact_target(session)
    session_view = SessionView(tmux)
    await session_view.ensure(
        settings.project.name,
        project,
        home_command=home_command(project),
    )
    clock = FakeClock(START)

    async def validate_settings(_settings: object) -> None:
        return None

    lifecycle = ProjectLifecycle(
        runner=SubprocessRunner(),
        tmux=tmux,
        session=session_view,
        clock=clock,
        operator_factory=lambda root, project_settings: build_operator(
            root, project_settings, clock=clock
        ),
        restart_operator_factory=lambda root, project_settings: build_operator(
            root, project_settings, clock=clock
        ),
        plugin_validator=validate_settings,
        engine_up=lambda _root: False,
        state_migrator=migrate_state_database,
    )

    original_windows = await tmux.list_session_windows(target)
    original_project_dir = await tmux.show_session_environment(target, PROJECT_DIR_ENV_VAR)
    output_path = engine_output_path(project)
    assert not output_path.exists()

    async with attach_tmux_client(tmux_server, target) as client:
        original_state = await _client_state(tmux_server, session, client.process.pid)
        with pytest.raises(UsageError):
            await lifecycle.start(project, (), attach=True)

        assert await _client_state(tmux_server, session, client.process.pid) == original_state
        assert await tmux.list_session_windows(target) == original_windows
        assert await tmux.show_session_environment(target, PROJECT_DIR_ENV_VAR) == (
            original_project_dir
        )
        assert not output_path.exists()


@pytest.mark.asyncio
async def test_concurrent_managed_attach_requests_admit_at_most_one_client(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "concurrent project"
    _make_project(project, ())
    session = f"{SESSION_PREFIX}race ' ; $ #{{client_pid}}"
    await _add_session(tmux_server, session, project)
    runner = SubprocessRunner()
    tmux = Tmux(runner, socket=tmux_server.socket_name, env=tmux_server.env)
    command = tmux.guarded_client_argv(session, switch=False)
    env = {**tmux_server.env, "TERM": "xterm-256color"}
    processes = await asyncio.gather(
        *(
            _spawn_gated_terminal(
                runner,
                command,
                size=size,
                env=env,
            )
            for size in PTY_SIZES
        )
    )

    try:
        await wait_until(
            lambda: all(b"ready" in process.output for process in processes),
            timeout=UI_WAIT_SECONDS,
        )
        for process in processes:
            process.write_input(b"go\n")

        async def one_attached_and_one_refused() -> bool:
            return (
                len(await _session_client_panes(tmux_server, session)) == 1
                and sum(process.returncode is None for process in processes) == 1
            )

        await wait_until(one_attached_and_one_refused, timeout=UI_WAIT_SECONDS)
        assert len(await _session_client_panes(tmux_server, session)) == 1
        winner_index = next(
            index for index, process in enumerate(processes) if process.returncode is None
        )
        loser = next(process for process in processes if process.returncode is not None)
        winner = processes[winner_index]
        assert loser.returncode != 0
        assert session in loser.output.decode(errors="replace")

        winner_state = await _client_state(tmux_server, session, winner.pid)
        assert tuple(map(int, winner_state[3:5])) == PTY_SIZES[winner_index]
        geometry = await _window_pane_geometry(tmux_server, session)
        columns, rows = PTY_SIZES[winner_index]
        assert geometry == (columns, rows - 1, columns, rows - 1)
        assert await _client_state(tmux_server, session, winner.pid) == winner_state
        assert await _window_pane_geometry(tmux_server, session) == geometry
    finally:
        await asyncio.gather(*(process.stop() for process in processes))


@pytest.mark.asyncio
async def test_guarded_switch_moves_the_current_tmux_client_to_target_session(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    source_session = f"{SESSION_PREFIX}switch source"
    target_session = f"{SESSION_PREFIX}switch target"
    await _add_session(tmux_server, source_session, tmp_path)
    await _add_session(tmux_server, target_session, tmp_path)
    tmux = Tmux(SubprocessRunner(), socket=tmux_server.socket_name, env=tmux_server.env)

    async with attach_tmux_client(tmux_server, exact_target(source_session)) as client:
        source_state = await _client_state(tmux_server, source_session, client.process.pid)
        guarded_command = shlex.join(tmux.guarded_client_argv(target_session, switch=True))
        await tmux_server.run("send-keys", "-t", source_state[1], guarded_command, "Enter")

        async def switched() -> bool:
            return await _client_session(tmux_server, client.process.pid) == target_session

        await wait_until(switched, timeout=UI_WAIT_SECONDS)
        assert await _client_session(tmux_server, client.process.pid) == target_session


@pytest.mark.asyncio
async def test_remote_attach_runs_the_remote_live_admission_policy(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "remote project"
    _make_project(project, ())
    (project / ".shikiru" / "config.toml").write_text('[project]\nname = "remote project"\n')
    session = f"{SESSION_PREFIX}remote project"
    await _add_session(tmux_server, session, project)
    bin_dir = tmp_path / "bin"
    _private_tmux_proxy(bin_dir)
    _write_executable(
        bin_dir,
        "ssh",
        """
import os
import sys

arguments = sys.argv[1:]
if "ls" in arguments:
    print(os.environ["SHIKIRU_TEST_SESSION_ROWS"])
    raise SystemExit(0)
os.execv("/bin/sh", ["/bin/sh", "-c", arguments[-1]])
""",
    )
    _write_executable(
        bin_dir,
        "shikiru",
        "import os, sys\n"
        "os.execv(sys.executable, [sys.executable, '-m', 'shikiru', *sys.argv[1:]])\n",
    )
    env = _test_env(bin_dir, tmp_path / "unused-capture.json", tmux_server)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    env[JSON_ROWS_ENV] = json.dumps(
        [
            {
                "session": session,
                "project_dir": str(project),
                "engine_state": "down",
                "running": 0,
                "waiting": 0,
                "queued": 0,
                "escalated": 0,
            }
        ]
    )
    runner = SubprocessRunner()
    outside = tmp_path / "outside"
    outside.mkdir()

    async with attach_tmux_client(tmux_server, exact_target(session)) as first_client:
        original_state = await _client_state(tmux_server, session, first_client.process.pid)
        _, returncode = await _run_cli_in_terminal(
            ["--host", "remote.example", "--project", "remote project", "attach"],
            cwd=outside,
            env=env,
        )

        assert returncode == EXIT_USAGE_ERROR
        assert await _client_state(tmux_server, session, first_client.process.pid) == original_state

        await tmux_server.run("detach-client", "-t", original_state[-1])
        await wait_until(lambda: _no_session_clients(tmux_server, session), timeout=UI_WAIT_SECONDS)
        assert await _session_client_panes(tmux_server, session) == []

        remote_client = await runner.spawn_terminal(
            [
                sys.executable,
                "-m",
                "shikiru",
                "--host",
                "remote.example",
                "--project",
                "remote project",
                "attach",
            ],
            cwd=outside,
            env=env,
        )
        try:

            async def attached_or_finished() -> bool:
                return bool(await _session_client_panes(tmux_server, session)) or (
                    remote_client.returncode is not None
                )

            await wait_until(attached_or_finished, timeout=UI_WAIT_SECONDS)
            assert remote_client.returncode is None, remote_client.output.decode(errors="replace")
            remote_clients = await tmux_server.run(
                "list-clients", "-t", exact_target(session), "-F", CLIENT_STATE_FORMAT
            )
            remote_states = [tuple(row.split("\t")) for row in remote_clients.stdout.splitlines()]
            assert len(remote_states) == 1
            assert remote_states[0][1] == session
        finally:
            await remote_client.stop()
            await wait_until(
                lambda: _no_session_clients(tmux_server, session),
                timeout=UI_WAIT_SECONDS,
            )
            assert await _session_client_panes(tmux_server, session) == []


@pytest.mark.asyncio
async def test_unnamed_attach_uses_nearest_or_explicit_project_before_reading_other_databases(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "current project"
    project_config = project / ".shikiru" / "config.toml"
    _make_project(project, ())
    project_config.write_text('[project]\nname = "current"\n')
    (project / "packages" / ".shikiru").mkdir(parents=True)
    nested_directory = project / "packages" / "nested"
    nested_directory.mkdir(parents=True)
    broken_project = tmp_path / "broken foreign project"
    broken_state = broken_project / ".shikiru"
    broken_state.mkdir(parents=True)
    (broken_state / "state.db").write_text("not a SQLite database")
    session = f"{SESSION_PREFIX}current project"
    await _add_session(tmux_server, session, project)
    await _add_session(tmux_server, f"{SESSION_PREFIX}foreign", broken_project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)

    for arguments, cwd in (
        (["attach"], nested_directory),
        (["--project", str(project), "attach"], tmp_path),
    ):
        _, returncode = await _run_cli(arguments, cwd=cwd, env=env)

        assert returncode == 0
        assert shlex.split(json.loads(capture.read_text())[6]) == [
            "attach-session",
            "-t",
            exact_target(session),
        ]


@pytest.mark.asyncio
async def test_current_project_without_a_session_does_not_attach_an_unrelated_singleton(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "current project"
    _make_project(project, ())
    (project / ".shikiru" / "config.toml").write_text('[project]\nname = "current"\n')
    unrelated = tmp_path / "unrelated project"
    _make_project(unrelated, ())
    await _add_session(tmux_server, f"{SESSION_PREFIX}unrelated", unrelated)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)

    output, returncode = await _run_cli(["attach"], cwd=project, env=env)

    assert returncode == EXIT_USAGE_ERROR
    assert "start --attach" in output
    assert not capture.exists()


@pytest.mark.asyncio
async def test_explicit_project_without_config_rejects_attach_without_selecting_a_session(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    incomplete_project = tmp_path / "incomplete project"
    unrelated_project = tmp_path / "unrelated project"
    _make_project(incomplete_project, ())
    _make_project(unrelated_project, ())
    await _add_session(tmux_server, f"{SESSION_PREFIX}unrelated", unrelated_project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)

    _, returncode = await _run_cli(
        ["--project", str(incomplete_project), "attach"], cwd=tmp_path, env=env
    )

    assert returncode == EXIT_NOT_INITIALISED
    assert not capture.exists()


@pytest.mark.asyncio
async def test_attach_gives_focused_repair_for_unavailable_current_and_selected_projects(
    tmp_path: Path,
    tmux_server: TmuxServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "O'Brien ; unavailable project"
    _make_project(project, ())
    config_path = project / ".shikiru" / "config.toml"
    config_path.write_text("invalid config remains unparsed")
    (project / ".shikiru" / "state.db").unlink()
    session = f"{SESSION_PREFIX}O'Brien ; unavailable project"
    await _add_session(tmux_server, session, project)
    monkeypatch.chdir(project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    runner = CliRunner()

    current = await asyncio.to_thread(runner.invoke, app, ["attach"], env=env)
    named = await asyncio.to_thread(
        runner.invoke, app, ["--project", str(project), "attach"], env=env
    )

    for result in (current, named):
        assert result.exit_code == EXIT_USAGE_ERROR
        assert session in result.stderr
        assert str(project) in result.stderr
        assert result.stderr.count("tmux kill-session") == 1
        assert "shikiru --project" not in result.stderr
    assert not capture.exists()


@pytest.mark.asyncio
async def test_attach_reports_all_unavailable_sessions_once(
    tmp_path: Path,
    tmux_server: TmuxServer,
) -> None:
    projects = [tmp_path / "first unavailable", tmp_path / "second unavailable"]
    sessions = [f"{SESSION_PREFIX}{project.name}" for project in projects]
    for project, session in zip(projects, sessions, strict=True):
        _make_project(project, ())
        (project / ".shikiru" / "state.db").unlink()
        await _add_session(tmux_server, session, project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    env = _test_env(bin_dir, tmp_path / "unused-capture.json", tmux_server)
    outside = tmp_path / "outside"
    outside.mkdir()

    output, returncode = await _run_cli(["attach"], cwd=outside, env=env)

    assert returncode == EXIT_USAGE_ERROR
    for session in sessions:
        assert session in output
    assert output.count("tmux kill-session") == len(sessions)


@pytest.mark.asyncio
async def test_project_name_selects_a_different_project(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    current_project = tmp_path / "current project"
    target_project = tmp_path / "named project"
    _make_project(current_project, ())
    _make_project(target_project, ())
    _write_project_config(target_project)
    (current_project / ".shikiru" / "config.toml").write_text('[project]\nname = "current"\n')
    named_session = f"{SESSION_PREFIX}demo"
    await _add_session(tmux_server, f"{SESSION_PREFIX}current", current_project)
    await _add_session(tmux_server, named_session, target_project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)
    outside = tmp_path / "outside"
    outside.mkdir()

    _, returncode = await _run_cli(
        ["--project", "demo", "attach"],
        cwd=outside,
        env=env,
    )

    assert returncode == 0
    assert shlex.split(json.loads(capture.read_text())[6]) == [
        "attach-session",
        "-t",
        exact_target(named_session),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_trust_file", [False, True])
async def test_ambiguous_attach_retries_invalid_numbers_and_uses_the_selected_exact_row(
    tmp_path: Path, tmux_server: TmuxServer, legacy_trust_file: bool
) -> None:
    first_project = tmp_path / "first project"
    second_project = tmp_path / "O'Brien [literal] project"
    unavailable_project = tmp_path / "unavailable project"
    outside_directory = tmp_path / "outside" / "nested"
    _make_project(first_project, ())
    _make_project(second_project, ())
    _make_project(unavailable_project, ())
    outside_directory.mkdir(parents=True)
    first_session = f"{SESSION_PREFIX}first project"
    second_session = f"{SESSION_PREFIX}O'Brien [literal] project"
    unavailable_session = f"{SESSION_PREFIX}unavailable project"
    await _add_session(tmux_server, first_session, first_project)
    await _add_session(tmux_server, second_session, second_project)
    await _add_session(tmux_server, unavailable_session, unavailable_project)
    shutil.rmtree(unavailable_project / ".shikiru")
    if legacy_trust_file:
        legacy_state = tmp_path / ".shikiru"
        legacy_state.mkdir()
        (legacy_state / "trusted.json").write_text("{}")
    expected_row = (await _lister(tmux_server).list_sessions()).rows[1]
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)

    output, returncode = await _run_cli(
        ["attach"], cwd=outside_directory, env=env, input_text="invalid\n0\n3\n2\n"
    )

    assert returncode == 0, output
    assert shlex.split(json.loads(capture.read_text())[-1]) == [
        "attach-session",
        "-t",
        exact_target(expected_row.session),
    ]
    assert second_session in output
    assert str(second_project) in output


@pytest.mark.asyncio
@pytest.mark.parametrize("input_text", ["q\n", ""], ids=["quit", "end_of_input"])
async def test_ambiguous_attach_can_be_cancelled_by_quit_or_end_of_input(
    tmp_path: Path, tmux_server: TmuxServer, input_text: str
) -> None:
    env, capture = await _ambiguous_attach_env(tmp_path, tmux_server)

    output, returncode = await _run_cli(["attach"], cwd=tmp_path, env=env, input_text=input_text)

    assert returncode == EXIT_USAGE_ERROR, output
    assert not capture.exists()


@pytest.mark.asyncio
async def test_ambiguous_attach_can_be_interrupted_at_the_prompt(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    env, capture = await _ambiguous_attach_env(tmp_path, tmux_server)

    output, returncode = await _run_cli_in_terminal(
        ["attach"], cwd=tmp_path, env=env, interrupt=True
    )

    assert returncode == EXIT_USAGE_ERROR, output
    assert not capture.exists()


@pytest.mark.asyncio
async def test_remote_attach_selection_and_ssh_quoting_use_process_boundary(
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "bin"
    capture = tmp_path / "remote-argv.json"
    _write_executable(
        bin_dir,
        "ssh",
        """
import json
import os
import sys
from pathlib import Path

Path(os.environ["SHIKIRU_TEST_CAPTURE"]).write_text(json.dumps(sys.argv[1:]))
""",
    )
    selected = SessionRow(
        session=f"{SESSION_PREFIX}O'Brien / spaced project",
        project_dir="/projects/O'Brien / spaced project",
        engine_state="up",
        running=1,
        waiting=0,
        queued=2,
        escalated=0,
    )
    first_session = f"{SESSION_PREFIX}first"
    child = """
import asyncio
import json
import os
from shikiru.operator.sessions import SessionAttacher, SessionRow
from shikiru.process import SubprocessRunner
from shikiru.tmux.client import Tmux

rows = [
    SessionRow.model_validate(row)
    for row in json.loads(os.environ["SHIKIRU_TEST_SESSION_ROWS"])
]

def pick(options, host):
    assert host == "remote.example"
    return options[1]

runner = SubprocessRunner()
attacher = SessionAttacher(runner, Tmux(runner), pick)

async def attach():
    await attacher.attach(
        rows,
        host="remote.example",
        inside_tmux=True,
    )

asyncio.run(attach())
"""
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        CAPTURE_ENV: str(capture),
        JSON_ROWS_ENV: json.dumps(
            [
                {
                    "session": first_session,
                    "project_dir": "/projects/first",
                    "engine_state": "down",
                    "running": 0,
                    "waiting": 0,
                    "queued": 0,
                    "escalated": 0,
                },
                selected.model_dump(mode="json"),
            ]
        ),
    }
    result = await SubprocessRunner().run(
        [sys.executable, "-c", child],
        timeout=MEDIUM_WAIT_SECONDS,
        env=env,
    )

    assert result.returncode == 0
    argv = json.loads(capture.read_text())
    assert argv[:3] == ["-t", "--", "remote.example"]
    assert len(argv) == 4
    assert shlex.split(argv[3]) == [
        "env",
        "SHIKIRU_REMOTE_ORIGIN_HOST=remote.example",
        "TMUX=",
        "TMUX_PANE=",
        "shikiru",
        "--project",
        selected.project_dir,
        "attach",
    ]


@pytest.mark.asyncio
async def test_remote_unavailable_attach_scopes_repairs_to_ssh_host(
    tmp_path: Path,
    tmux_server: TmuxServer,
) -> None:
    project = tmp_path / "O'Brien ; unavailable project"
    _make_project(project, ())
    (project / ".shikiru" / "state.db").unlink()
    session = f"{SESSION_PREFIX}O'Brien ; unavailable project"
    await _add_session(tmux_server, session, project)
    marker = tmp_path / "shell-injection-marker"
    host = "remote';touch${IFS}shell-injection-marker;#"
    bin_dir = tmp_path / "bin"
    _private_tmux_proxy(bin_dir)
    _write_executable(
        bin_dir,
        "ssh",
        """
import os
import sys

os.execv("/bin/sh", ["/bin/sh", "-c", sys.argv[-1]])
""",
    )
    _write_executable(
        bin_dir,
        "shikiru",
        "import os, sys\n"
        "os.execv(sys.executable, [sys.executable, '-m', 'shikiru', *sys.argv[1:]])\n",
    )
    env = _test_env(bin_dir, tmp_path / "unused-capture.json", tmux_server)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)

    output, returncode = await _run_cli(
        ["--host", host, "attach"],
        cwd=tmp_path,
        env=env,
    )

    assert returncode == EXIT_USAGE_ERROR
    assert session in output
    assert str(project) in output
    assert "tmux kill-session" in output
    assert "shikiru --project" in output
    assert not marker.exists()


@pytest.mark.asyncio
async def test_option_like_project_name_never_reaches_tmux(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "valid project"
    _make_project(project, ())
    await _add_session(tmux_server, f"{SESSION_PREFIX}valid project", project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)

    output, returncode = await _run_cli(["--project=-t", "status"], cwd=tmp_path, env=env)

    assert returncode == EXIT_USAGE_ERROR
    assert "no Shikiru project named" in output
    assert not capture.exists()


@pytest.mark.asyncio
async def test_resolve_project_requires_the_exact_configured_name(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    dotted = tmp_path / "dotted project"
    _make_project(dotted, ())
    (dotted / ".shikiru" / "config.toml").write_text('[project]\nname = "foo.bar"\n')
    await _add_session(tmux_server, f"{SESSION_PREFIX}foo_bar", dotted)
    deleted = tmp_path / "deleted project"
    await _add_session(tmux_server, f"{SESSION_PREFIX}deleted", deleted)
    lister = _lister(tmux_server)

    assert await lister.resolve_project("foo.bar") == dotted
    assert await lister.resolve_project("foo_bar") is None
    assert await lister.resolve_project("foo:bar") is None


@pytest.mark.asyncio
async def test_resolve_project_returns_none_when_missing_and_rejects_ambiguity(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    first_project = tmp_path / "first project"
    second_project = tmp_path / "second project"
    _make_project(first_project, ())
    _make_project(second_project, ())
    (first_project / ".shikiru" / "config.toml").write_text('[project]\nname = "shared"\n')
    (second_project / ".shikiru" / "config.toml").write_text('[project]\nname = "shared"\n')
    await _add_session(tmux_server, f"{SESSION_PREFIX}shared", first_project)
    await _add_session(tmux_server, f"{SESSION_PREFIX}[shikiru] shared", second_project)
    lister = _lister(tmux_server)

    with pytest.raises(UsageError, match="multiple"):
        await lister.resolve_project("shared")
    assert await lister.resolve_project("absent") is None


@pytest.mark.asyncio
async def test_resolve_project_deduplicates_sessions_of_one_project(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "renamed project"
    _make_project(project, ())
    (project / ".shikiru" / "config.toml").write_text('[project]\nname = "shared"\n')
    await _add_session(tmux_server, f"{SESSION_PREFIX}shared", project)
    await _add_session(tmux_server, f"{SESSION_PREFIX}renamed", project)

    assert await _lister(tmux_server).resolve_project("shared") == project


@pytest.mark.asyncio
async def test_slashed_project_name_selects_status_without_a_relative_directory(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "first project"
    _make_project(project, ())
    (project / ".shikiru" / "config.toml").write_text(
        MINIMAL_PROJECT_CONFIG.replace('name = "demo"', 'name = "group/demo"')
    )
    await _add_session(tmux_server, f"{SESSION_PREFIX}group/demo", project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)
    outside = tmp_path / "outside"
    outside.mkdir()

    output, returncode = await _run_cli(["--project", "group/demo", "status"], cwd=outside, env=env)

    assert returncode == 0
    assert "group/demo" in output


@pytest.mark.asyncio
async def test_project_name_ignores_an_unrelated_same_named_directory(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    project = tmp_path / "remote project"
    _make_project(project, ())
    (project / ".shikiru" / "config.toml").write_text('[project]\nname = "alpha"\n')
    await _add_session(tmux_server, f"{SESSION_PREFIX}alpha", project)
    unrelated = tmp_path / "alpha"
    unrelated.mkdir()
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)

    _, returncode = await _run_cli(["--project", "alpha", "attach"], cwd=tmp_path, env=env)

    assert returncode == 0
    assert shlex.split(json.loads(capture.read_text())[6]) == [
        "attach-session",
        "-t",
        exact_target(f"{SESSION_PREFIX}alpha"),
    ]


@pytest.mark.asyncio
async def test_project_name_colliding_with_a_relative_project_path_fails(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    path_project = tmp_path / "alpha"
    _make_project(path_project, ())
    named_project = tmp_path / "remote project"
    _make_project(named_project, ())
    (named_project / ".shikiru" / "config.toml").write_text('[project]\nname = "alpha"\n')
    await _add_session(tmux_server, f"{SESSION_PREFIX}alpha", named_project)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    capture = tmp_path / "tmux-argv.json"
    env = _test_env(bin_dir, capture, tmux_server)
    env.pop("TMUX", None)

    output, returncode = await _run_cli(["--project", "alpha", "status"], cwd=tmp_path, env=env)

    assert returncode == EXIT_USAGE_ERROR
    assert "matches both" in output
    assert not capture.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "broken_config",
    [b'[project]\nname = "\xff"\n', b"invalid config remains unparsed"],
    ids=["non_utf8", "malformed"],
)
async def test_name_lookup_fails_when_a_live_config_cannot_be_verified(
    tmp_path: Path, tmux_server: TmuxServer, broken_config: bytes
) -> None:
    healthy = tmp_path / "healthy project"
    _make_project(healthy, ())
    (healthy / ".shikiru" / "config.toml").write_text('[project]\nname = "alpha"\n')
    await _add_session(tmux_server, f"{SESSION_PREFIX}alpha", healthy)
    broken = tmp_path / "broken project"
    _make_project(broken, ())
    project_config_path(broken).write_bytes(broken_config)
    await _add_session(tmux_server, f"{SESSION_PREFIX}broken", broken)
    lister = _lister(tmux_server)

    with pytest.raises(ConfigError, match="broken"):
        await lister.resolve_project("alpha")
    with pytest.raises(ConfigError, match="broken"):
        await lister.resolve_project("absent")


@pytest.mark.asyncio
async def test_cli_reports_an_unverifiable_session_while_explicit_paths_still_work(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    healthy = tmp_path / "healthy project"
    _make_project(healthy, ())
    project_config_path(healthy).write_text(
        MINIMAL_PROJECT_CONFIG.replace('name = "demo"', 'name = "alpha"')
    )
    await _add_session(tmux_server, f"{SESSION_PREFIX}alpha", healthy)
    broken = tmp_path / "broken project"
    _make_project(broken, ())
    project_config_path(broken).write_bytes(b'[project]\nname = "\xff"\n')
    await _add_session(tmux_server, f"{SESSION_PREFIX}broken", broken)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    env = _test_env(bin_dir, tmp_path / "tmux-argv.json", tmux_server)
    env.pop("TMUX", None)

    output, returncode = await _run_cli(["--project", "alpha", "status"], cwd=tmp_path, env=env)

    assert returncode == EXIT_GENERIC_ERROR
    assert "broken" in output
    assert "no Shikiru project named" not in output
    _, returncode = await _run_cli(["--project", str(healthy), "status"], cwd=tmp_path, env=env)
    assert returncode == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["./new project", "new project"], ids=["explicit", "bare"])
async def test_init_selects_an_uninitialized_directory_by_path(
    tmp_path: Path, tmux_server: TmuxServer, selection: str
) -> None:
    repo = tmp_path / "new project"
    await init_repo(SubprocessRunner(), repo)
    await commit_all(SubprocessRunner(), repo, "initial commit", allow_empty=True)
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    env = _test_env(bin_dir, tmp_path / "tmux-argv.json", tmux_server)
    env.pop("TMUX", None)

    _, returncode = await _run_cli(["--project", selection, "init", "--yes"], cwd=tmp_path, env=env)

    assert returncode == 0
    assert project_config_path(repo).is_file()


@pytest.mark.asyncio
async def test_help_does_not_resolve_the_project_selection(
    tmp_path: Path, tmux_server: TmuxServer
) -> None:
    bin_dir = tmp_path / "bin"
    _fake_tmux(bin_dir)
    env = _test_env(bin_dir, tmp_path / "tmux-argv.json", tmux_server)
    env.pop("TMUX", None)

    output, returncode = await _run_cli(
        ["--project", "absent project", "init", "--help"], cwd=tmp_path, env=env
    )

    assert returncode == 0
    assert "Usage" in output
