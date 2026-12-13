"""Antigravity CLI context window lookup through `agy acp`, and the window each turn runs with."""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

from shikiru.agents.contracts import (
    RUNTIME_DEFAULT_MODEL,
    ContextWindowReported,
    EvidenceFault,
    EvidenceRecovered,
)
from shikiru.errors import ShikiruError
from shikiru.plugins.agents.agy.acp import (
    ACP_ARGV,
    INITIALIZE_ID,
    NEW_SESSION_ID,
    SET_MODEL_ID,
    AcpError,
    answers,
    encode,
    initialize_request,
    new_session_request,
    parse_message,
    reply_result,
    session_id_of,
    set_model_request,
    usage_size,
)
from shikiru.plugins.agents.agy.home import agy_home
from shikiru.plugins.agents.agy.options import CONTEXT_WINDOW_TIMEOUT_SECONDS

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from shikiru.agents.contracts import AgentSignal, Rung, TurnSpec
    from shikiru.process import LineChannel, SubprocessRunner

CONTEXT_WINDOW_SCOPE = "context window"
_MODEL_EFFORT_SEPARATOR = "-"
_CONVERSATIONS_SUBDIRECTORY = "conversations"
_BRAIN_SUBDIRECTORY = "brain"
_DATABASE_GLOB = "{session_id}.db*"
_LOOKUP_FAILED_PREFIX = "context window lookup failed: "
_ENDED_MESSAGE = "Antigravity CLI ended the protocol exchange before its reply"
_EXIT_MESSAGE = "Antigravity CLI acp exited with code {code}: {detail}"
_NO_DIAGNOSTIC_DETAIL = "no diagnostic output"


@dataclass(frozen=True)
class TurnWindow:
    """The window a turn's usage is divided by, and the signals that report how it was learned.

    `tokens` is `None` when the window is unknown; `signals` are emitted once, after the turn's
    session starts.
    """

    tokens: int | None
    signals: tuple[AgentSignal, ...] = ()


@dataclass
class _Exchange:
    """What one `agy acp` exchange learned, kept so its session can be removed afterwards."""

    session_id: str | None = None
    size: int | None = None


def lookup_model_id(rung: Rung) -> str | None:
    """Return the `agy acp` model ID of `rung`, or `None` when its window cannot be attributed."""
    if rung.model == RUNTIME_DEFAULT_MODEL:
        return None
    if rung.effort is None:
        return rung.model
    return f"{rung.model}{_MODEL_EFFORT_SEPARATOR}{rung.effort}"


class WindowLookup:
    """Reads a model's context window from `agy acp`, then removes the session it created."""

    def __init__(self, runner: SubprocessRunner, home: Path | None = None) -> None:
        """Use `runner`, and Antigravity CLI's data directory `home` for the session's files."""
        self._runner = runner
        self._home = home or agy_home()
        self._timeout = CONTEXT_WINDOW_TIMEOUT_SECONDS

    async def read(self, model_id: str, cwd: Path) -> int:
        """Return the window, in tokens, that `agy acp` reports for `model_id`.

        The model switch must be accepted before the window it reports is trusted. The session
        is removed on success and failure alike; a failure raises `ShikiruError` or `OSError`.
        """
        exchange = _Exchange()
        try:
            result = await self._runner.exchange(
                ACP_ARGV,
                timeout=self._timeout,
                talk=partial(_converse, exchange=exchange, model_id=model_id, cwd=cwd),
                cwd=cwd,
                env=dict(os.environ),
            )
        finally:
            if exchange.session_id is not None:
                _remove_session(self._home, exchange.session_id)
        if result.returncode != 0:
            detail = result.stderr.strip() or _NO_DIAGNOSTIC_DETAIL
            raise AcpError(_EXIT_MESSAGE.format(code=result.returncode, detail=detail))
        if exchange.size is None:
            raise AcpError(_ENDED_MESSAGE)
        return exchange.size


async def turn_window(spec: TurnSpec, lookup: WindowLookup) -> TurnWindow:
    """Return the window of `spec`'s turn: the stored one, else one looked up for its model.

    A failed lookup does not fail the turn; it is reported as an `EvidenceFault`.
    """
    if spec.context_window is not None:
        return TurnWindow(spec.context_window, (EvidenceRecovered(scope=CONTEXT_WINDOW_SCOPE),))
    model_id = lookup_model_id(spec.rung)
    if model_id is None:
        return TurnWindow(None)
    try:
        tokens = await lookup.read(model_id, spec.cwd)
    except (OSError, ShikiruError, UnicodeDecodeError) as error:
        fault = EvidenceFault(f"{_LOOKUP_FAILED_PREFIX}{error}", scope=CONTEXT_WINDOW_SCOPE)
        return TurnWindow(None, (fault,))
    recovered = EvidenceRecovered(scope=CONTEXT_WINDOW_SCOPE)
    return TurnWindow(tokens, (ContextWindowReported(tokens), recovered))


async def _converse(channel: LineChannel, *, exchange: _Exchange, model_id: str, cwd: Path) -> None:
    await channel.send(encode(initialize_request()))
    await _reply(channel, INITIALIZE_ID)
    await channel.send(encode(new_session_request(cwd)))
    exchange.session_id = session_id_of(await _reply(channel, NEW_SESSION_ID))
    await channel.send(encode(set_model_request(exchange.session_id, model_id)))
    await _reply(channel, SET_MODEL_ID)
    exchange.size = await _next_usage_size(channel)


async def _reply(channel: LineChannel, request_id: int) -> Mapping[str, Any]:
    while True:
        message = parse_message(await _line(channel))
        if answers(message, request_id):
            return reply_result(message)


async def _next_usage_size(channel: LineChannel) -> int:
    while True:
        size = usage_size(parse_message(await _line(channel)))
        if size is not None:
            return size


async def _line(channel: LineChannel) -> str:
    line = await channel.receive()
    if line is None:
        raise AcpError(_ENDED_MESSAGE)
    return line


def _remove_session(home: Path, session_id: str) -> None:
    conversations = home / _CONVERSATIONS_SUBDIRECTORY
    if conversations.is_dir():
        for database in conversations.glob(_DATABASE_GLOB.format(session_id=session_id)):
            database.unlink()
    brain = home / _BRAIN_SUBDIRECTORY / session_id
    if brain.is_dir():
        shutil.rmtree(brain)
