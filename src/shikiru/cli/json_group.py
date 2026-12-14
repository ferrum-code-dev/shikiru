"""Typer group that reports parser and unexpected failures of `--json` runs as JSON."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from typer._click.exceptions import ClickException
from typer.core import TyperGroup

from shikiru.cli.json_error import (
    click_payload,
    emit_json_error,
    error_payload,
    has_json,
    unexpected_payload,
)
from shikiru.errors import EXIT_GENERIC_ERROR, ShikiruError

if TYPE_CHECKING:
    from collections.abc import Sequence


class JsonTyperGroup(TyperGroup):
    """Root group whose failures under `--json` are one JSON object on stderr."""

    def main(  # type: ignore[override]
        self,
        args: Sequence[str] | None = None,
        prog_name: str | None = None,
        complete_var: str | None = None,
        *,
        standalone_mode: bool = True,
        windows_expand_args: bool = True,
    ) -> object:
        """Run the CLI; without `--json` this is Typer's own handling."""
        arguments = list(sys.argv[1:] if args is None else args)
        if not has_json(arguments):
            return super().main(
                args=arguments,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=standalone_mode,
                windows_expand_args=windows_expand_args,
            )
        try:
            exit_code = super().main(
                args=arguments,
                prog_name=prog_name,
                complete_var=complete_var,
                standalone_mode=False,
                windows_expand_args=windows_expand_args,
            )
        except ClickException as error:
            emit_json_error(click_payload(error))
            raise SystemExit(error.exit_code) from None
        except ShikiruError as error:
            emit_json_error(error_payload(error))
            raise SystemExit(error.exit_code) from None
        except Exception as error:  # noqa: BLE001 # keep: any failure must reach stderr as JSON
            emit_json_error(unexpected_payload(error))
            raise SystemExit(EXIT_GENERIC_ERROR) from None
        if isinstance(exit_code, int) and exit_code != 0:
            raise SystemExit(exit_code)
        return None
