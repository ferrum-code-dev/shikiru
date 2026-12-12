"""Antigravity CLI schema-constrained one-shot calls."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from shikiru.agents.contracts import RUNTIME_DEFAULT_MODEL
from shikiru.agents.sdk.schema import strict_schema
from shikiru.errors import HeadlessOutputError
from shikiru.plugins.agents.agy.options import (
    AGY_COMMAND,
    DEFAULT_ARGS,
    EFFORT_FLAG,
    JSON_SCHEMA_FLAG,
    MODEL_FLAG,
    OUTPUT_FORMAT_FLAG,
    PRINT_FLAG,
    STREAM_JSON_VALUE,
)
from shikiru.plugins.agents.agy.sandbox import helper_roots, sandboxed_args

if TYPE_CHECKING:
    from datetime import timedelta
    from pathlib import Path

    from shikiru.process import SubprocessRunner

_EVENT_KEY = "event"
_RESULT_KEY = "result"
_RESULT_EVENT = "result"
_STATUS_KEY = "status"
_STATUS_SUCCESS = "SUCCESS"
_STRUCTURED_OUTPUT_KEY = "structured_output"
_ERROR_KEY = "error"
_MALFORMED_RECORD_MESSAGE = "Antigravity CLI headless output was not a JSON record per line"
_MISSING_RESULT_MESSAGE = "Antigravity CLI headless output had no result"
_MISSING_STRUCTURED_OUTPUT_MESSAGE = "Antigravity CLI headless output had no structured output"
_FAILED_RESULT_MESSAGE = "Antigravity CLI headless output failed: {error}"
_COMPACT_SEPARATORS = (",", ":")


class AgyHeadless:
    """Runs Antigravity CLI's `stream-json` mode with a structured output schema."""

    def __init__(
        self, runner: SubprocessRunner, environment: Mapping[str, str], *, sandboxed: bool = False
    ) -> None:
        """Use `runner` and the operator's inherited Antigravity CLI environment."""
        self._runner = runner
        self._environment = dict(environment)
        self._sandboxed = sandboxed

    async def ask(
        self,
        prompt: str,
        schema: Mapping[str, Any],
        model: str,
        effort: str | None,
        cwd: Path,
        timeout: timedelta,
    ) -> Mapping[str, Any]:
        """Return Antigravity CLI's schema-constrained structured output object."""
        session_args = (
            sandboxed_args(DEFAULT_ARGS, helper_roots(cwd)) if self._sandboxed else DEFAULT_ARGS
        )
        argv: list[str] = [
            AGY_COMMAND,
            OUTPUT_FORMAT_FLAG,
            STREAM_JSON_VALUE,
            JSON_SCHEMA_FLAG,
            json.dumps(strict_schema(schema), separators=_COMPACT_SEPARATORS),
            *session_args,
        ]
        if model != RUNTIME_DEFAULT_MODEL:
            argv.extend((MODEL_FLAG, model))
        if effort is not None:
            argv.extend((EFFORT_FLAG, effort))
        argv.extend((PRINT_FLAG, prompt))
        result = await self._runner.run(
            argv,
            timeout=timeout.total_seconds(),
            cwd=cwd,
            env=self._environment,
            check=True,
        )
        return _parse_structured_result(result.stdout)


def _parse_structured_result(stdout: str) -> Mapping[str, Any]:
    for line in reversed(stdout.splitlines()):
        if not line.strip():
            continue
        record = _record(line)
        if record.get(_EVENT_KEY) != _RESULT_EVENT:
            continue
        result = record.get(_RESULT_KEY)
        if not isinstance(result, Mapping):
            raise HeadlessOutputError(_MISSING_RESULT_MESSAGE)
        typed = cast("Mapping[str, Any]", result)
        if typed.get(_STATUS_KEY) != _STATUS_SUCCESS:
            raise HeadlessOutputError(
                _FAILED_RESULT_MESSAGE.format(error=typed.get(_ERROR_KEY) or "unknown error")
            )
        structured = typed.get(_STRUCTURED_OUTPUT_KEY)
        if not isinstance(structured, Mapping):
            raise HeadlessOutputError(_MISSING_STRUCTURED_OUTPUT_MESSAGE)
        return cast("Mapping[str, Any]", structured)
    raise HeadlessOutputError(_MISSING_RESULT_MESSAGE)


def _record(line: str) -> Mapping[str, Any]:
    try:
        decoded = json.loads(line)
    except json.JSONDecodeError as error:
        raise HeadlessOutputError(_MALFORMED_RECORD_MESSAGE) from error
    if not isinstance(decoded, Mapping):
        raise HeadlessOutputError(_MALFORMED_RECORD_MESSAGE)
    return cast("Mapping[str, Any]", decoded)
