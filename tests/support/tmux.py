"""An isolated tmux server for tests, on a private socket."""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import pytest

from shikiru.process import ProcessResult, SpawnedTerminalProcess, SubprocessRunner
from tests.support.fake_cli_environment import is_fake_cli_variable
from tests.support.waiting import scaled, wait_until

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator
    from pathlib import Path

_SESSION_NAME = "test"
_SESSION_WIDTH = "200"
TMUX_COMMAND = "tmux"
SOCKET_FLAG = "-L"
CONFIG_FLAG = "-f"
_SESSION_HEIGHT = "50"
_DEFAULT_SHELL = "/bin/sh"
_TMUX_INHERITED_ENV_VARS = ("TMUX", "TMUX_PANE")
_TMUX_COMMAND_TIMEOUT_SECONDS = 5.0
_CLIENT_ATTACH_TIMEOUT_SECONDS = 20.0
_CLIENT_TTY_FORMAT = "#{client_tty}"
_CLIENT_IDENTITY_FORMAT = "#{client_tty}\t#{client_pid}"
_TERMINAL_TYPE = "xterm-256color"
_NULL_CONFIG_FILE = "/dev/null"
_ATTACH_SESSION_COMMAND = "attach-session"
_TARGET_FLAG = "-t"
_EXIT_EMPTY_OPTION = "exit-empty"
_EXIT_EMPTY_OFF = "off"
_SESSION_NAME_FORMAT = "#{session_name}"


@dataclass(frozen=True, slots=True)
class TmuxServer:
    """A private tmux server on its own socket, isolated from the operator's own tmux."""

    socket_name: str
    env: dict[str, str]
    runner: SubprocessRunner = field(default_factory=SubprocessRunner)
    session: str = _SESSION_NAME

    async def run(self, *args: str, check: bool = True) -> ProcessResult:
        """Run a tmux command scoped to this server's socket."""
        return await self.runner.run(
            [TMUX_COMMAND, SOCKET_FLAG, self.socket_name, *args],
            timeout=scaled(_TMUX_COMMAND_TIMEOUT_SECONDS),
            env=self.env,
            check=check,
        )


@dataclass(slots=True)
class AttachedTmuxClient:
    """A real attached client hosted by a private PTY."""

    process: SpawnedTerminalProcess

    async def close(self) -> None:
        """Stop the client process and close its private terminal."""
        await self.process.stop(grace=_TMUX_COMMAND_TIMEOUT_SECONDS)


async def attached_client_tty(server: TmuxServer, target: str, client: AttachedTmuxClient) -> str:
    """Return the tmux TTY owned by one attached test client."""
    result = await server.run(
        "list-clients",
        "-t",
        target,
        "-F",
        _CLIENT_IDENTITY_FORMAT,
    )
    client_pid = client.process.pid
    for row in result.stdout.splitlines():
        tty, separator, pid = row.partition("\t")
        if separator and pid == str(client_pid):
            return tty
    message = f"tmux has no client for process {client_pid} in {target}"
    raise AssertionError(message)


@asynccontextmanager
async def attach_tmux_client(server: TmuxServer, target: str) -> AsyncGenerator[AttachedTmuxClient]:
    """Attach one real tmux client to `target` using a private PTY."""
    process = await server.runner.spawn_terminal(
        [
            TMUX_COMMAND,
            SOCKET_FLAG,
            server.socket_name,
            CONFIG_FLAG,
            _NULL_CONFIG_FILE,
            _ATTACH_SESSION_COMMAND,
            _TARGET_FLAG,
            target,
        ],
        env={**server.env, "TERM": _TERMINAL_TYPE},
    )
    client = AttachedTmuxClient(process)
    try:

        async def attached() -> bool:
            result = await server.run(
                "list-clients", "-t", target, "-F", _CLIENT_TTY_FORMAT, check=False
            )
            return result.returncode == 0 and bool(result.stdout.strip())

        await wait_until(attached, timeout=_CLIENT_ATTACH_TIMEOUT_SECONDS)
        yield client
    finally:
        await client.close()


def _clean_env() -> dict[str, str]:
    return {
        key: value
        for key, value in os.environ.items()
        if key not in _TMUX_INHERITED_ENV_VARS and not is_fake_cli_variable(key)
    }


@dataclass(slots=True)
class _WorkerServer:
    """The worker's server, and the server-wide state it had when it last started clean."""

    server: TmuxServer
    clean_state: str | None = None


@pytest.fixture(scope="session")
def tmux_worker_server(private_tmux_directory: Path) -> Iterator[_WorkerServer]:
    """The worker's private tmux server, started by its first test and killed at worker exit."""
    del private_tmux_directory
    worker = _WorkerServer(TmuxServer(f"shikiru-test-{uuid.uuid4().hex}", _clean_env()))
    try:
        yield worker
    finally:
        asyncio.run(worker.server.run("kill-server", check=False))


@pytest.fixture
async def tmux_server(tmux_worker_server: _WorkerServer) -> AsyncGenerator[TmuxServer]:
    """A fresh session on the worker's tmux server, killed after the test.

    A test that changes server-wide state (options, environment or key bindings) makes the server
    restart for the next test, so no test sees another's settings. The state the server has after
    it starts is the baseline, read in the same tmux call that starts it.
    """
    worker = tmux_worker_server
    server = worker.server
    started = await server.run(
        "-f",
        _NULL_CONFIG_FILE,
        "set-option",
        "-g",
        "default-shell",
        _DEFAULT_SHELL,
        ";",
        "set-option",
        "-g",
        _EXIT_EMPTY_OPTION,
        _EXIT_EMPTY_OFF,
        ";",
        "new-session",
        "-d",
        "-s",
        _SESSION_NAME,
        "-x",
        _SESSION_WIDTH,
        "-y",
        _SESSION_HEIGHT,
        *_state_query_args(),
    )
    if worker.clean_state is None:
        worker.clean_state = _split_inspection(started.stdout)[1]
    try:
        yield server
    finally:
        sessions, state = await _inspect(server)
        clean = state is not None and state == worker.clean_state
        if sessions:
            killed = await server.run(*_kill_session_args(sessions), check=False)
            clean = clean and killed.returncode == 0
        if not clean:
            await server.run("kill-server", check=False)
            worker.clean_state = None


_STATE_MARKER = "shikiru-state-section"
_STATE_MARKER_LINE = f"{_STATE_MARKER}\n"
_SERVER_STATE_QUERIES = (
    ("show-options", "-g"),
    ("show-options", "-s"),
    ("show-window-options", "-g"),
    ("show-environment", "-g"),
    ("list-keys",),
)


def _state_query_args() -> list[str]:
    """Tmux arguments that print each server-wide state query after a marker line."""
    args: list[str] = []
    for query in _SERVER_STATE_QUERIES:
        args += [";", "display-message", "-p", _STATE_MARKER, ";", *query]
    return args


def _split_inspection(stdout: str) -> tuple[list[str], str]:
    """Split output of `_state_query_args` into the lines before the first marker and the state."""
    before, _, state = stdout.partition(_STATE_MARKER_LINE)
    return before.splitlines(), state


async def _inspect(server: TmuxServer) -> tuple[list[str], str | None]:
    """Return the session names and the server-wide state, or no state when tmux cannot answer."""
    result = await server.run(
        "list-sessions", "-F", _SESSION_NAME_FORMAT, *_state_query_args(), check=False
    )
    if result.returncode != 0:
        return [], None
    names, state = _split_inspection(result.stdout)
    return names, state


def _kill_session_args(names: list[str]) -> list[str]:
    args = ["kill-session", "-t", f"={names[0]}"]
    for name in names[1:]:
        args += [";", "kill-session", "-t", f"={name}"]
    return args
