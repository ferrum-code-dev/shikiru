"""A headless turn the test fake agent runs in memory, without spawning its CLI subprocesses.

The turn runs the same process sequence and the same steps as the subprocess plugin: each process
is a `fake_agent.turn_cli` command line, parsed and run as a coroutine, and its stream goes through
the same `FakeTurnParser`. Only the operating system process is missing, so steps that need one
(holding a stream open, ignoring the stop request) are refused here and stay on the subprocess fake.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

from fake_agent.scripted import build_context
from fake_agent.turn_cli import parse_command, run_command
from shikiru.agents.contracts import FailureKind, SessionStarted, TurnEnded, TurnFailed
from shikiru.agents.sdk.turn import TurnProcessResult, stderr_log_path, stream_log_path
from shikiru.private import append_private_text, make_private_dir

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping
    from pathlib import Path

    from fake_agent.turns import FakeTurnSequence
    from shikiru.agents.contracts import AgentSignal, TurnSpec
    from shikiru.agents.sdk.turn import TurnParser, TurnProcess


class _EndOfTurn:
    """Marks the end of a turn's signal stream."""


_END = _EndOfTurn()
_NO_RESULT_MESSAGE = "agent process ended without a turn result"
_PROCESS_ONLY_MESSAGE = (
    "script step {step} needs an operating system process; use the subprocess fake"
)
_STREAM_NEWLINE = "\n"
_NO_PROCESS_MESSAGE = "an in-process turn has no operating system process"
_SIGNALS_CONSUMED_MESSAGE = "signals() can only be consumed once"


class ProcessOnlyStepError(RuntimeError):
    """A script step that needs a real process reached the in-process fake."""


class _InProcessHost:
    """One in-process process's stream and stderr, with process-only steps refused."""

    def __init__(self, on_entry: Callable[[Mapping[str, object]], None]) -> None:
        self._on_entry = on_entry
        self.stderr: list[str] = []

    def emit(self, entry: Mapping[str, object]) -> None:
        """Pass one stream entry to the turn."""
        self._on_entry(entry)

    def write_stderr(self, text: str) -> None:
        """Keep text written to stderr for the parser's exit handling."""
        self.stderr.append(text)

    def hold_stream_open(self, pid_file: Path) -> None:
        """Refuse: an in-process turn has no helper process to hold the stream."""
        del pid_file
        raise ProcessOnlyStepError(_PROCESS_ONLY_MESSAGE.format(step="hold_stream_pid_file"))

    def ignore_stop(self) -> None:
        """Refuse: an in-process turn has no process whose SIGTERM it could ignore."""
        raise ProcessOnlyStepError(_PROCESS_ONLY_MESSAGE.format(step="ignore_stop_after_report"))

    def hold_stop(self) -> None:
        """Do nothing: an in-process turn receives no SIGTERM to defer."""

    def release_stop(self) -> None:
        """Do nothing: an in-process turn receives no SIGTERM to release."""


class InProcessTurn:
    """One headless turn run as coroutines in this process, yielding the signals it streams."""

    def __init__(self, spec: TurnSpec, sequence: FakeTurnSequence) -> None:
        self._spec = spec
        self._sequence = sequence
        self._queue: asyncio.Queue[AgentSignal | BaseException | _EndOfTurn] = asyncio.Queue()
        self._driver: asyncio.Task[None] | None = None
        self._reader_started = False
        self._stopped = False
        self._terminal: TurnEnded | TurnFailed | None = None
        self._session_started = False

    @property
    def pid(self) -> int:
        """Raise: an in-process turn has no operating system process."""
        raise RuntimeError(_NO_PROCESS_MESSAGE)

    async def signals(self) -> AsyncIterator[AgentSignal]:
        """Yield this turn's signals once, as the subprocess turn would stream them."""
        if self._reader_started:
            raise RuntimeError(_SIGNALS_CONSUMED_MESSAGE)
        self._reader_started = True
        if self._stopped:
            return
        self._driver = asyncio.create_task(self._run_sequence())
        self._driver.add_done_callback(self._finish)
        try:
            while not isinstance(item := await self._queue.get(), _EndOfTurn):
                if isinstance(item, BaseException):
                    raise item
                yield item
        finally:
            self._driver.cancel()

    async def stop(self) -> None:
        """End the turn now, leaving its session resumable; the signals stream then ends."""
        self._stopped = True
        if self._driver is not None:
            self._driver.cancel()
            await asyncio.gather(self._driver, return_exceptions=True)

    async def _run_sequence(self) -> None:
        process = self._sequence.start(self._spec)
        while True:
            exit_code = await self._run_process(process)
            if self._stopped:
                return
            next_process = self._sequence.advance(
                self._spec, TurnProcessResult(signals=(), exit_code=exit_code, stderr="")
            )
            if next_process is None:
                return
            process = next_process

    async def _run_process(self, process: TurnProcess) -> int:
        self._terminal = None
        make_private_dir(self._spec.turn_dir)
        host = _InProcessHost(lambda entry: self._on_entry(process.parser, entry))
        context = build_context(process.env, process.cwd)
        exit_code = await run_command(parse_command(process.argv), context, host)
        stderr = "".join(host.stderr)
        append_private_text(stderr_log_path(self._spec.turn_dir, self._spec.role), stderr)
        for signal in process.parser.finish(exit_code, stderr, interrupted=self._stopped):
            self._deliver(signal)
        return exit_code

    def _on_entry(self, parser: TurnParser, entry: Mapping[str, object]) -> None:
        line = json.dumps(entry, separators=(",", ":"))
        append_private_text(
            stream_log_path(self._spec.turn_dir, self._spec.role), line + _STREAM_NEWLINE
        )
        for signal in parser.feed(line):
            self._deliver(signal)

    def _deliver(self, signal: AgentSignal) -> None:
        if isinstance(signal, TurnEnded | TurnFailed):
            self._terminal = signal
        elif isinstance(signal, SessionStarted):
            if not self._session_started:
                self._session_started = True
                self._queue.put_nowait(signal)
        else:
            self._queue.put_nowait(signal)

    def _finish(self, driver: asyncio.Task[None]) -> None:
        error = None if driver.cancelled() else driver.exception()
        if error is None:
            self._close()
        else:
            self._queue.put_nowait(error)
        self._queue.put_nowait(_END)

    def _close(self) -> None:
        if self._terminal is not None:
            self._queue.put_nowait(self._terminal)
        elif not self._stopped:
            self._queue.put_nowait(
                TurnFailed(kind=FailureKind.UNKNOWN, message=_NO_RESULT_MESSAGE, resets_at=None)
            )
