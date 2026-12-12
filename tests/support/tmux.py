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


@pytest.fixture(scope="session")
def tmux_worker_server(private_tmux_directory: Path) -> Iterator[TmuxServer]:
    """The worker's private tmux server, started by its first test and killed at worker exit."""
    del private_tmux_directory
    server = TmuxServer(f"shikiru-test-{uuid.uuid4().hex}", _clean_env())
    try:
        yield server
    finally:
        asyncio.run(server.run("kill-server", check=False))


@pytest.fixture
async def tmux_server(tmux_worker_server: TmuxServer) -> AsyncGenerator[TmuxServer]:
    """A fresh session on the worker's tmux server, killed after the test.

    A test that changes server-wide state (options, environment or key bindings) makes the server
    restart for the next test, so no test sees another's settings.
    """
    server = tmux_worker_server
    await server.run(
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
    )
    before: tuple[str, ...] = ()
    try:
        before = await _server_wide_state(server)
        yield server
    finally:
        await _kill_sessions(server)
        if await _server_wide_state(server) != before:
            await server.run("kill-server", check=False)


async def _kill_sessions(server: TmuxServer) -> None:
    result = await server.run("list-sessions", "-F", _SESSION_NAME_FORMAT, check=False)
    for name in result.stdout.splitlines():
        await server.run("kill-session", "-t", f"={name}", check=False)


async def _server_wide_state(server: TmuxServer) -> tuple[str, ...]:
    """Return the server-wide options, environment and key bindings, which outlive a session."""
    return (
        (await server.run("show-options", "-g", check=False)).stdout,
        (await server.run("show-window-options", "-g", check=False)).stdout,
        (await server.run("show-environment", "-g", check=False)).stdout,
        (await server.run("list-keys", check=False)).stdout,
    )
