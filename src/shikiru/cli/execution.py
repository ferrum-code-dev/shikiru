"""Failure and value output shared by the CLI command adapters."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, NoReturn

import typer
from pydantic import BaseModel

from shikiru.cli.json_error import emit_json_error, error_payload
from shikiru.cli.render import ack_renderable, error_renderable
from shikiru.errors import EXIT_COMMAND_REJECTED
from shikiru.operator.commands import Ack, AckStatus
from shikiru.ui.console import human_console

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from rich.console import RenderableType

    from shikiru.cli.context import CliState
    from shikiru.errors import ShikiruError

JSON_OPTION = typer.Option(
    "--json", help="Print machine-readable JSON. [bold]Default:[/] human-readable output."
)


def fail(error: ShikiruError, *, json_output: bool) -> NoReturn:
    """Report `error` on stderr, as JSON under `--json`, and exit with its code."""
    if json_output:
        emit_json_error(error_payload(error))
    else:
        human_console(stderr=True).print(error_renderable(error))
    raise typer.Exit(code=error.exit_code)


def emit_value(state: CliState, value: object, human: str | RenderableType) -> None:
    """Print `value` as JSON under `--json`, otherwise print the `human` rendering if any."""
    if state.json_output:
        if isinstance(value, BaseModel):
            typer.echo(value.model_dump_json())
        else:
            typer.echo(json.dumps(value, default=str))
    elif human:
        human_console().print(human)


def emit_ack(
    state: CliState,
    ack: Ack,
    *,
    stopping: bool = False,
) -> None:
    """Render an acknowledgement and map rejected commands to their exit code."""
    if state.json_output:
        typer.echo(ack.model_dump_json())
    else:
        human_console().print(ack_renderable(ack, stopping=stopping))
    if ack.status is AckStatus.REJECTED:
        raise typer.Exit(code=EXIT_COMMAND_REJECTED)


def run_async[T](operation: Awaitable[T]) -> T:
    """Run `operation` to completion on a fresh event loop."""
    return asyncio.run(operation)
