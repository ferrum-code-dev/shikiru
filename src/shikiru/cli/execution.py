"""Failure and value output shared by the CLI command adapters."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, NoReturn

import typer
from pydantic import BaseModel

from shikiru.cli.render import error_renderable
from shikiru.ui.console import human_console

if TYPE_CHECKING:
    from rich.console import RenderableType

    from shikiru.cli.context import CliState
    from shikiru.errors import ShikiruError


def fail(error: ShikiruError) -> NoReturn:
    """Print `error` to stderr and exit with its code."""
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
