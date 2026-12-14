"""Machine-readable failure payloads written to stderr under `--json`."""

from __future__ import annotations

import json
import re
import shlex
from typing import TYPE_CHECKING, cast

import typer
from typer._click.exceptions import ClickException
from typer._click.exceptions import UsageError as ClickUsageError

from shikiru.errors import (
    EXIT_GENERIC_ERROR,
    NotInitialisedError,
    ProjectNotRepositoryRootError,
    RepositoryHasNoCommitsError,
    ShikiruError,
)
from shikiru.operator.queries import TaskNotFoundError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from shikiru.operator.detectors import InitWizardResult
    from shikiru.operator.sessions import SessionDiagnostic

JSON_FLAG = "--json"
ARGUMENT_TERMINATOR = "--"
ERROR_FIELD = "error"
MESSAGE_FIELD = "message"
EXIT_CODE_FIELD = "exit_code"
HINTS_FIELD = "hints"
REMOTE_HOST_FIELD = "remote_host"
USAGE_ERROR_KIND = "usage_error"
UNEXPECTED_ERROR_KIND = "unexpected_error"
SESSION_UNAVAILABLE_KIND = "session_unavailable"
SETUP_FAILED_KIND = "setup_failed"
_CLASS_NAME_WORD_START = re.compile(r"(?<!^)(?=[A-Z])")


def has_json(arguments: Sequence[str]) -> bool:
    """Return whether `--json` appears in `arguments` before any `--` terminator."""
    for argument in arguments:
        if argument == ARGUMENT_TERMINATOR:
            return False
        if argument == JSON_FLAG:
            return True
    return False


def failure_payload(
    kind: str,
    message: str,
    *,
    exit_code: int = EXIT_GENERIC_ERROR,
    hints: Sequence[str] = (),
    **details: object,
) -> dict[str, object]:
    """Build one failure object: its kind, message, exit code, repair hints and extra details."""
    return {
        ERROR_FIELD: kind,
        MESSAGE_FIELD: message,
        EXIT_CODE_FIELD: exit_code,
        HINTS_FIELD: list(hints),
        **details,
    }


def kind_for_error(error: ShikiruError) -> str:
    """Return the error's kind: the snake_case name of its exception class."""
    return _CLASS_NAME_WORD_START.sub("_", type(error).__name__).lower()


def hints_for_error(error: ShikiruError) -> list[str]:
    """Return the repair commands the human output shows for `error`."""
    if isinstance(error, ProjectNotRepositoryRootError):
        project = shlex.quote(str(error.project_root))
        if error.repository_root is None:
            return [
                f"git -C {project} init",
                f"git -C {project} commit --allow-empty -m 'Initial commit'",
            ]
        repository = shlex.quote(str(error.repository_root))
        return [f"shikiru --project {repository} init --yes"]
    if isinstance(error, TaskNotFoundError):
        return [f"shikiru --project {shlex.quote(str(error.project_root))} task"]
    if isinstance(error, RepositoryHasNoCommitsError):
        project = shlex.quote(str(error.project_root))
        return [
            f"git -C {project} commit --allow-empty -m 'Initial commit'",
            f"shikiru --project {project} init --yes",
        ]
    if isinstance(error, NotInitialisedError):
        initialize = (
            "shikiru init"
            if error.project_root is None
            else f"shikiru --project {shlex.quote(str(error.project_root))} init"
        )
        return [initialize, "shikiru --project PATH COMMAND", "shikiru --help"]
    return []


def error_payload(error: ShikiruError) -> dict[str, object]:
    """Return the failure object for a domain error."""
    return failure_payload(
        kind_for_error(error),
        str(error),
        exit_code=error.exit_code,
        hints=hints_for_error(error),
    )


def click_payload(error: ClickException) -> dict[str, object]:
    """Return the failure object for a usage error raised by the argument parser."""
    context = getattr(error, "ctx", None)
    help_hints = (
        [f"{context.command_path} --help"]
        if isinstance(error, ClickUsageError) and context is not None
        else []
    )
    return failure_payload(
        USAGE_ERROR_KIND,
        error.format_message(),
        exit_code=error.exit_code,
        hints=help_hints,
    )


def unexpected_payload(error: BaseException) -> dict[str, object]:
    """Return the failure object for an exception no command handled."""
    return failure_payload(UNEXPECTED_ERROR_KIND, f"{type(error).__name__}: {error}")


def session_payload(
    diagnostic: SessionDiagnostic, *, remote_host: str | None = None
) -> dict[str, object]:
    """Return the failure object for a session whose project state is unavailable."""
    payload = failure_payload(
        SESSION_UNAVAILABLE_KIND,
        f"Project state is unavailable for {diagnostic.session}",
        hints=diagnostic.repair_commands,
        session=diagnostic.session,
        tmux_id=diagnostic.session_id,
        project_dir=diagnostic.project_dir,
        reason=diagnostic.reason,
        note=diagnostic.note,
    )
    if remote_host is not None:
        payload[REMOTE_HOST_FIELD] = remote_host
    return payload


def setup_failed_payload(result: InitWizardResult) -> dict[str, object]:
    """Return the failure object for a project that was initialized but failed its Doctor run."""
    if result.doctor_error is not None:
        message = "Project initialized; Doctor could not complete"
    elif result.doctor_report is None:
        message = "Project initialized; Doctor did not return a report"
    else:
        message = "Project initialized; Doctor found issues"
    project = shlex.quote(str(result.config_path.resolve().parent.parent))
    failed_checks = (
        []
        if result.doctor_report is None
        else [
            check.model_dump(mode="json") for check in result.doctor_report.checks if not check.ok
        ]
    )
    return failure_payload(
        SETUP_FAILED_KIND,
        message,
        hints=[f"shikiru --project {project} doctor"],
        config=str(result.config_path),
        doctor_error=result.doctor_error,
        failed_checks=failed_checks,
    )


def parse_remote_diagnostics(raw: str) -> list[dict[str, object]] | None:
    """Return the failure objects a remote `ls` wrote as JSON, or `None` for older hosts' text."""
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, dict):
        return [cast("dict[str, object]", parsed)]
    if isinstance(parsed, list) and all(
        isinstance(entry, dict) for entry in cast("list[object]", parsed)
    ):
        return cast("list[dict[str, object]]", parsed)
    return None


def remote_error_payloads(raw: str, host: str | None) -> list[dict[str, object]]:
    """Return the remote host's unavailable-session failures, tagged with the host.

    Hosts that predate JSON diagnostics wrote text; their whole text becomes one failure.
    """
    entries = parse_remote_diagnostics(raw)
    if entries is None:
        entries = [failure_payload(SESSION_UNAVAILABLE_KIND, raw.strip())]
    return [{**entry, REMOTE_HOST_FIELD: host} for entry in entries]


def emit_json_error(payload: object) -> None:
    """Write one JSON value to stderr."""
    typer.echo(json.dumps(payload), err=True)
