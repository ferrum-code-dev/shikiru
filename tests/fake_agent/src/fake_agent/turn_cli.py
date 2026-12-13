"""A one-process fake CLI for each headless agent turn, and the turn steps it runs.

The steps take a `TurnHost` for everything that leaves the fake process: its stream, its stderr and
its signal handling. The subprocess CLI passes a host over stdout and stderr; the in-process fake
passes one that collects the stream in memory.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import signal
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from fake_agent.script import (
    AcceptStep,
    CrashStep,
    FailedReportSubmissionStep,
    FailStep,
    NoReportStep,
    Script,
    StallStep,
    TurnStep,
)
from fake_agent.scripted import (
    ScriptContext,
    build_context,
    load_session_state,
    save_script_index,
    save_session_state,
    script_index,
    script_raw_for,
    submit_scripted_report,
)
from fake_agent.turns import (
    CACHE_READ_TOKENS_PER_TURN,
    CACHE_WRITE_TOKENS_PER_TURN,
    COMPACTED_CONTEXT_USAGE_PERCENT,
    COMPACTION_POST_TOKENS,
    COMPACTION_PRE_TOKENS,
    CONTINUE_PROMPT,
    CONTRACT_RESUME_RECALL_PROMPT,
    FAKE_COMPACT_AT_PCT_ENV_VAR,
    FAKE_MULTI_RUN_ENV_VAR,
    FAKE_PROCESS_CAPTURE_FILENAME,
    FAKE_PROCESS_CAPTURE_MARKER,
    FAKE_SESSION_ID_ENV_VAR,
    INPUT_TOKENS_PER_TURN,
    OUTPUT_TOKENS_PER_TURN,
    THRESHOLD_REACHED_EVENT,
    WORK_CONTEXT_USAGE_PERCENT,
)
from shikiru.agents.contracts import (
    RUN_DIR_ENV_VAR,
    FailureKind,
    ToolOutcome,
    role_dir,
    shikiru_command,
)
from shikiru.domain.reports import CURRENT_TURN_LINK_NAME, REPORT_FILENAME

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from types import FrameType

    from fake_agent.scripted import SessionState


_EVENT_SESSION_STARTED = "session_started"
_EVENT_MESSAGE = "message"
_EVENT_TOOL_STARTED = "tool_started"
_EVENT_TOOL_FINISHED = "tool_finished"
_EVENT_USAGE_REPORTED = "usage_reported"
_EVENT_QUOTA_REPORTED = "quota_reported"
_EVENT_COMPACTED = "compacted"
_EVENT_EVIDENCE_FAULT = "evidence_fault"
_EVENT_EVIDENCE_RECOVERED = "evidence_recovered"
_EVENT_TURN_ENDED = "turn_ended"
_EVENT_TURN_FAILED = "turn_failed"
_WORK_TOOL_NAME = "read"
_WORK_TOOL_DETAIL = "reading the workspace"
_REPORT_TOOL_NAME = "shikiru report"
_REPORT_TOOL_DETAIL = "submitting the turn report"
_CAPTURE_PROCESSES_ARGUMENT = "--capture-processes-to"
_SESSION_ID_ARGUMENT = "--session-id"
_PROMPT_ARGUMENT = "--prompt"
_MODEL_ARGUMENT = "--model"
_EFFORT_ARGUMENT = "--effort"
_MODULE_ARGUMENT_COUNT = 3
_WAIT_PROMPT = "wait for the next instruction"
_REPORT_COMMAND_TIMEOUT_SECONDS = 10.0
CRASH_STDERR = "fake agent crashed as scripted"
_INPUT_TOKENS_FIELD = "input_tokens"
_OUTPUT_TOKENS_FIELD = "output_tokens"
_CACHE_READ_TOKENS_FIELD = "cache_read_tokens"
_CACHE_WRITE_TOKENS_FIELD = "cache_write_tokens"
_COST_USD_FIELD = "cost_usd"
_COST_BASIS_FIELD = "cost_basis"
_CONTEXT_USED_PCT_FIELD = "context_used_pct"
_REPORT_DRAFT_FILENAME = "report.draft.json"
_INVALID_REPORT_JSON = "{"
_HOLDER_PROGRAM = "import time; time.sleep(600)"
_CHATTER_TEXT = "still working"
_CHATTER_INTERVAL_SECONDS = 0.01
_CHATTER_PAUSE = threading.Event()
_STOP_REQUESTED = threading.Event()


class TurnHost(Protocol):
    """Where a fake turn's steps send their stream and what they do beyond emitting it."""

    def emit(self, entry: Mapping[str, object]) -> None:
        """Send one stream entry, in the shape the turn parser reads."""
        ...

    def write_stderr(self, text: str) -> None:
        """Send text to the fake process's stderr."""
        ...

    def hold_stream_open(self, pid_file: Path) -> None:
        """Keep a helper process holding the stream open, recording its pid in `pid_file`."""
        ...

    def ignore_stop(self) -> None:
        """Ignore the stop request the engine sends after the report is submitted."""
        ...

    def hold_stop(self) -> None:
        """Record a stop request instead of acting on it, until `release_stop`."""
        ...

    def release_stop(self) -> None:
        """Stop acting on recorded requests as before, and honour one that arrived while held."""
        ...


class ProcessHost:
    """The subprocess CLI's host: stream entries on stdout and real signal handling."""

    def emit(self, entry: Mapping[str, object]) -> None:
        """Write one entry as a JSON line on stdout."""
        line = json.dumps(entry, separators=(",", ":"))
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    def write_stderr(self, text: str) -> None:
        """Write to the process's stderr."""
        sys.stderr.write(text)

    def hold_stream_open(self, pid_file: Path) -> None:
        """Start a detached sleeper in its own process group and record its pid."""
        holder_pid = os.posix_spawn(
            sys.executable, [sys.executable, "-c", _HOLDER_PROGRAM], os.environ, setpgroup=0
        )
        pid_file.write_text(str(holder_pid))

    def ignore_stop(self) -> None:
        """Make this process ignore SIGTERM."""
        signal.signal(signal.SIGTERM, signal.SIG_IGN)

    def hold_stop(self) -> None:
        """Record SIGTERM instead of letting it end this process."""
        signal.signal(signal.SIGTERM, _record_stop)

    def release_stop(self) -> None:
        """Restore the default SIGTERM action, ending this process at once if one was recorded."""
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        if _STOP_REQUESTED.is_set():
            os.kill(os.getpid(), signal.SIGTERM)


def _record_stop(signal_number: int, frame: FrameType | None) -> None:
    del signal_number, frame
    _STOP_REQUESTED.set()


def _session_started(host: TurnHost, session_id: str) -> None:
    host.emit({"event": _EVENT_SESSION_STARTED, "session_id": session_id})


def _emit_evidence_fault(host: TurnHost, message: str | None, scope: str | None) -> None:
    if message is not None:
        host.emit({"event": _EVENT_EVIDENCE_FAULT, "message": message, "scope": scope})


def _emit_evidence_recovered(host: TurnHost, recovered: bool, scope: str | None) -> None:
    if recovered:
        host.emit({"event": _EVENT_EVIDENCE_RECOVERED, "scope": scope})


def _failure_entry(kind: FailureKind, resets_at: str | None) -> dict[str, object]:
    return {
        "event": _EVENT_TURN_FAILED,
        "kind": kind.value,
        "message": f"scripted {kind.value} failure",
        "resets_at": resets_at,
    }


def _failure(host: TurnHost, step: FailStep) -> None:
    host.emit(_failure_entry(step.failure_kind, step.resets_at))


def _response(prompt: str, earlier_prompts: list[str]) -> str:
    if prompt == CONTINUE_PROMPT:
        tasks = [
            index for index, earlier in enumerate(earlier_prompts) if earlier != CONTINUE_PROMPT
        ]
        if not tasks:
            return ""
        return _response(earlier_prompts[tasks[-1]], earlier_prompts[: tasks[-1]])
    if prompt == CONTRACT_RESUME_RECALL_PROMPT:
        return next(iter(earlier_prompts), "")
    return f"accepted: {prompt}"


def _work(state: SessionState) -> None:
    state["context_used_pct"] = float(state["context_used_pct"]) + WORK_CONTEXT_USAGE_PERCENT


def _announce_work(host: TurnHost) -> None:
    host.emit({"event": _EVENT_TOOL_STARTED, "name": _WORK_TOOL_NAME, "detail": _WORK_TOOL_DETAIL})
    host.emit({"event": _EVENT_TOOL_FINISHED, "name": _WORK_TOOL_NAME})


def _apply_scripted_context(state: SessionState, step: TurnStep) -> None:
    if step.context_used_pct is not None:
        state["context_used_pct"] = step.context_used_pct


def _corrupt_report(current_turn: Path) -> None:
    (current_turn.resolve() / REPORT_FILENAME).write_text("{")


def _read_release(release_fifo: str) -> None:
    Path(release_fifo).read_text()


async def _await_release(step: TurnStep) -> None:
    if step.release_fifo:
        await asyncio.to_thread(_read_release, step.release_fifo)


async def _report(
    host: TurnHost, context: ScriptContext, step: TurnStep, prompt: str, current_turn: Path
) -> None:
    await _await_release(step)
    if step.fail_after_report is not None:
        host.hold_stop()
    host.emit(
        {"event": _EVENT_TOOL_STARTED, "name": _REPORT_TOOL_NAME, "detail": _REPORT_TOOL_DETAIL}
    )
    await submit_scripted_report(context, step, prompt)
    if isinstance(step, AcceptStep) and step.corrupt_report:
        await asyncio.to_thread(_corrupt_report, current_turn)
    if step.hold_stream_pid_file:
        host.hold_stream_open(Path(step.hold_stream_pid_file))
    finished: dict[str, object] = {"event": _EVENT_TOOL_FINISHED, "name": _REPORT_TOOL_NAME}
    if step.ignore_stop_after_report:
        host.ignore_stop()
    if step.fail_after_report is not None:
        host.emit(finished)
        host.emit(_failure_entry(step.fail_after_report, None))
        host.release_stop()
    else:
        host.emit(finished)
    while step.chatter_after_report:
        host.emit({"event": _EVENT_MESSAGE, "text": _CHATTER_TEXT})
        await asyncio.to_thread(_CHATTER_PAUSE.wait, _CHATTER_INTERVAL_SECONDS)
    if step.stall_after_report:
        await asyncio.Event().wait()


def _advance_tokens(state: SessionState) -> None:
    state[_INPUT_TOKENS_FIELD] = state[_INPUT_TOKENS_FIELD] + INPUT_TOKENS_PER_TURN
    state[_OUTPUT_TOKENS_FIELD] = state[_OUTPUT_TOKENS_FIELD] + OUTPUT_TOKENS_PER_TURN
    state[_CACHE_READ_TOKENS_FIELD] = state[_CACHE_READ_TOKENS_FIELD] + CACHE_READ_TOKENS_PER_TURN
    state[_CACHE_WRITE_TOKENS_FIELD] = (
        state[_CACHE_WRITE_TOKENS_FIELD] + CACHE_WRITE_TOKENS_PER_TURN
    )


def _emit_usage(host: TurnHost, values: Mapping[str, object], context_used_pct: object) -> None:
    host.emit(
        {
            "event": _EVENT_USAGE_REPORTED,
            "usage": {
                _INPUT_TOKENS_FIELD: values[_INPUT_TOKENS_FIELD],
                _OUTPUT_TOKENS_FIELD: values[_OUTPUT_TOKENS_FIELD],
                _CACHE_READ_TOKENS_FIELD: values[_CACHE_READ_TOKENS_FIELD],
                _CACHE_WRITE_TOKENS_FIELD: values[_CACHE_WRITE_TOKENS_FIELD],
                _COST_USD_FIELD: None,
                _COST_BASIS_FIELD: "unknown",
                _CONTEXT_USED_PCT_FIELD: context_used_pct,
            },
        }
    )


def _emit_usage_and_save(host: TurnHost, context: ScriptContext, state: SessionState) -> None:
    multi_run = context.env.get(FAKE_MULTI_RUN_ENV_VAR) not in (None, "", "0", "1")
    if multi_run:
        for _ in range(int(context.env.get(FAKE_MULTI_RUN_ENV_VAR, "2"))):
            _advance_tokens(state)
            _emit_usage(
                host,
                {
                    _INPUT_TOKENS_FIELD: INPUT_TOKENS_PER_TURN,
                    _OUTPUT_TOKENS_FIELD: OUTPUT_TOKENS_PER_TURN,
                    _CACHE_READ_TOKENS_FIELD: CACHE_READ_TOKENS_PER_TURN,
                    _CACHE_WRITE_TOKENS_FIELD: CACHE_WRITE_TOKENS_PER_TURN,
                },
                state["context_used_pct"],
            )
        save_session_state(context.state_path, state)
    else:
        _advance_tokens(state)
        save_session_state(context.state_path, state)
        _emit_usage(host, state, state["context_used_pct"])


async def _failed_report_submission(
    host: TurnHost, context: ScriptContext, current_turn: Path
) -> None:
    draft_path = current_turn / _REPORT_DRAFT_FILENAME
    await asyncio.to_thread(draft_path.write_text, _INVALID_REPORT_JSON)
    host.emit(
        {"event": _EVENT_TOOL_STARTED, "name": _REPORT_TOOL_NAME, "detail": _REPORT_TOOL_DETAIL}
    )
    result = await context.runner.run(
        shlex.split(shikiru_command("report", "--file", str(draft_path))),
        timeout=_REPORT_COMMAND_TIMEOUT_SECONDS,
        cwd=context.cwd,
        env=context.env,
    )
    outcome = ToolOutcome.SUCCESS if result.returncode == 0 else ToolOutcome.FAILURE
    host.emit(
        {
            "event": _EVENT_TOOL_FINISHED,
            "name": _REPORT_TOOL_NAME,
            "outcome": outcome.value,
            "exit_code": result.returncode,
        }
    )
    await asyncio.Event().wait()


async def run_prompt(
    context: ScriptContext,
    session_id: str,
    prompt: str,
    compact_at_pct: float | None,
    host: TurnHost,
) -> int:
    """Run one prompt as one fake process, returning its exit code."""
    state = load_session_state(context.state_path)
    if prompt == _WAIT_PROMPT:
        _session_started(host, session_id)
        await asyncio.Event().wait()
    response = _response(prompt, state["prompts"])
    state["prompts"] = [*state["prompts"], prompt]
    _work(state)
    save_session_state(context.state_path, state)
    if compact_at_pct is not None and state["context_used_pct"] >= compact_at_pct:
        _session_started(host, session_id)
        _announce_work(host)
        host.emit({"event": THRESHOLD_REACHED_EVENT})
        return 0
    script = Script.from_env(
        script_raw_for(context.role, context.env), start_index=script_index(context.script_path)
    )
    step = script.next_step()
    save_script_index(context.script_path, script.index)
    _session_started(host, session_id)
    _announce_work(host)
    _apply_scripted_context(state, step)
    if step.quota_windows:
        host.emit(
            {
                "event": _EVENT_QUOTA_REPORTED,
                "windows": [window.model_dump() for window in step.quota_windows],
            }
        )
    _emit_evidence_fault(host, step.evidence_fault, step.evidence_scope)
    _emit_evidence_recovered(host, step.evidence_recovered, step.evidence_scope)
    if isinstance(step, CrashStep):
        host.write_stderr(CRASH_STDERR + "\n")
        return 1
    if isinstance(step, StallStep):
        await asyncio.Event().wait()
    if isinstance(step, FailStep):
        await _await_release(step)
        _failure(host, step)
        return 0
    if isinstance(step, NoReportStep):
        response = f"no report: {prompt}"
    host.emit({"event": _EVENT_MESSAGE, "text": response})
    current_turn = role_dir(context.run_dir, context.role) / CURRENT_TURN_LINK_NAME
    if current_turn.is_symlink() and not isinstance(step, NoReportStep):
        if isinstance(step, FailedReportSubmissionStep):
            await _failed_report_submission(host, context, current_turn)
        else:
            await _report(host, context, step, prompt, current_turn)
    _emit_usage_and_save(host, context, state)
    host.emit({"event": _EVENT_TURN_ENDED, "last_message": response})
    return 0


async def run_compaction(context: ScriptContext, session_id: str, host: TurnHost) -> int:
    """Run one compaction as one fake process, returning its exit code."""
    state = load_session_state(context.state_path)
    state["context_used_pct"] = COMPACTED_CONTEXT_USAGE_PERCENT
    save_session_state(context.state_path, state)
    _session_started(host, session_id)
    host.emit(
        {
            "event": _EVENT_COMPACTED,
            "pre_tokens": COMPACTION_PRE_TOKENS,
            "post_tokens": COMPACTION_POST_TOKENS,
        }
    )
    return 0


async def run_command(args: argparse.Namespace, context: ScriptContext, host: TurnHost) -> int:
    """Run one parsed `turn` or `compact` command, returning its exit code."""
    if args.command == "compact":
        return await run_compaction(context, args.session_id, host)
    compact_at_pct = float(context.env[FAKE_COMPACT_AT_PCT_ENV_VAR])
    return await run_prompt(context, args.session_id, args.prompt, compact_at_pct, host)


async def _run_interactive(session_id: str) -> None:
    host = ProcessHost()
    while line := sys.stdin.readline():
        prompt = line.rstrip("\n")
        if prompt == "/exit":
            return
        await run_prompt(build_context(os.environ, Path.cwd()), session_id, prompt, None, host)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("turn", "compact", "interactive"):
        command_parser = subparsers.add_parser(name)
        command_parser.add_argument(_SESSION_ID_ARGUMENT, required=True)
        if name == "turn":
            command_parser.add_argument(_PROMPT_ARGUMENT, required=True)
            command_parser.add_argument(_MODEL_ARGUMENT, required=True)
            command_parser.add_argument(_EFFORT_ARGUMENT)
        if name == "interactive":
            command_parser.add_argument(_MODEL_ARGUMENT, required=True)
            command_parser.add_argument(_EFFORT_ARGUMENT)
            command_parser.add_argument(_CAPTURE_PROCESSES_ARGUMENT)
    return parser


def parse_command(argv: Sequence[str]) -> argparse.Namespace:
    """Parse the arguments of a command line built for `python -m fake_agent.turn_cli`."""
    return _parser().parse_args(list(argv[_MODULE_ARGUMENT_COUNT:]))


def _capture_path(args: argparse.Namespace) -> Path | None:
    if args.command == "interactive":
        return Path(args.capture_processes_to) if args.capture_processes_to is not None else None
    run_directory = os.environ.get(RUN_DIR_ENV_VAR)
    if args.command == "turn" and run_directory is not None:
        run_path = Path(run_directory)
        if (run_path / FAKE_PROCESS_CAPTURE_MARKER).is_file():
            return run_path / FAKE_PROCESS_CAPTURE_FILENAME
    return None


def _record_process(capture_path: Path, args: argparse.Namespace) -> None:
    with capture_path.open("a", encoding="utf-8") as capture_file:
        capture_file.write(
            json.dumps(
                {
                    "command": args.command,
                    "session_id": args.session_id,
                    "model": args.model,
                    "effort": args.effort,
                }
            )
            + "\n"
        )


def main() -> None:
    """Run one headless turn, one compaction, or the interactive take-over REPL."""
    args = _parser().parse_args()
    os.environ[FAKE_SESSION_ID_ENV_VAR] = args.session_id
    capture_path = _capture_path(args)
    if capture_path is not None:
        _record_process(capture_path, args)
    if args.command == "interactive":
        asyncio.run(_run_interactive(args.session_id))
        return
    context = build_context(os.environ, Path.cwd())
    sys.exit(asyncio.run(run_command(args, context, ProcessHost())))


if __name__ == "__main__":
    main()
