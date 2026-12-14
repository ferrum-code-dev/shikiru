"""`shikiru escalation`: lists open escalations, shows one or resolves it."""

from __future__ import annotations

import json
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated

import typer

from shikiru.agents.contracts import parse_rung
from shikiru.bootstrap import build_clock, build_operator
from shikiru.cli.actions import Modifier, chosen_action
from shikiru.cli.context import project_root, state_from, state_with_json
from shikiru.cli.escalation_render import escalation_list_renderable, escalation_renderable
from shikiru.cli.execution import JSON_OPTION, emit_ack, emit_value, fail, run_async
from shikiru.cli.wait import wait_for
from shikiru.config.loader import load_settings
from shikiru.domain.commands import (
    AcceptResolution,
    AnswerResolution,
    CancelResolution,
    Resolution,
    RetryResolution,
)
from shikiru.domain.escalation import EscalationStatus
from shikiru.errors import ConfigError, ShikiruError, UsageError
from shikiru.operator.queries import EscalationNotFoundError
from shikiru.ui.console import human_console

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from shikiru.cli.context import CliState
    from shikiru.clock import Clock
    from shikiru.operator.queries import EscalationView
    from shikiru.operator.services import OperatorServices


class EscalationAction(StrEnum):
    """The action options of `shikiru escalation`."""

    ANSWER = "--answer"
    RETRY = "--retry"
    ACCEPT = "--accept"
    CANCEL = "--cancel"
    WAIT = "--wait"


RUNG_OPTION = "--rung"
TIMEOUT_OPTION = "--timeout"


def resolution_for(action: EscalationAction, answer: str | None, rung: str | None) -> Resolution:
    """Build the resolution that `action` stands for, raising `UsageError` on a malformed rung."""
    if action is EscalationAction.ANSWER and answer is not None:
        return AnswerResolution(text=answer)
    if action is EscalationAction.RETRY:
        try:
            return RetryResolution(rung=parse_rung(rung) if rung is not None else None)
        except ConfigError as error:
            message = f"{RUNG_OPTION}: {error}"
            raise UsageError(message) from error
    if action is EscalationAction.ACCEPT:
        return AcceptResolution()
    return CancelResolution()


async def wait_until_open(
    services: OperatorServices, clock: Clock, timeout_seconds: float
) -> list[EscalationView]:
    """Poll until at least one escalation is open and return the open ones, or raise on timeout."""
    return await wait_for(
        clock,
        lambda: services.queries.list_escalations() or None,
        description="an escalation to open",
        timeout_seconds=timeout_seconds,
    )


async def wait_until_settled(
    services: OperatorServices,
    clock: Clock,
    escalation_id: str,
    timeout_seconds: float,
    root: Path,
) -> EscalationView:
    """Poll until the escalation is no longer open, or raise on an unknown ID or timeout."""

    def settled() -> EscalationView | None:
        view = services.queries.get_escalation(escalation_id)
        if view is None:
            raise EscalationNotFoundError(escalation_id, root)
        return view if view.escalation.status is not EscalationStatus.OPEN else None

    return await wait_for(
        clock,
        settled,
        description=f"escalation {escalation_id} to be resolved",
        timeout_seconds=timeout_seconds,
    )


def _emit_escalations(state: CliState, views: Sequence[EscalationView]) -> None:
    if state.json_output:
        typer.echo(json.dumps([view.model_dump(mode="json") for view in views]))
    else:
        human_console().print(escalation_list_renderable(views))


def _show_escalation(
    services: OperatorServices, state: CliState, escalation_id: str, root: Path
) -> None:
    view = services.queries.get_escalation(escalation_id)
    if view is None:
        raise EscalationNotFoundError(escalation_id, root)
    emit_value(state, view, escalation_renderable(view))


def escalation_command(
    context: typer.Context,
    escalation_id: Annotated[
        str | None,
        typer.Argument(
            metavar="ESCALATION_ID",
            help="Escalation to show or resolve. [bold]Default:[/] list open escalations.",
        ),
    ] = None,
    *,
    answer: Annotated[
        str | None,
        typer.Option(
            EscalationAction.ANSWER.value,
            metavar="TEXT",
            help="Resolve by answering the question with this text.",
        ),
    ] = None,
    retry: Annotated[
        bool,
        typer.Option(EscalationAction.RETRY.value, help="Resolve by re-running the failed step."),
    ] = False,
    rung: Annotated[
        str | None,
        typer.Option(
            RUNG_OPTION,
            metavar="AGENT:MODEL[:EFFORT]",
            help="With --retry, re-run on this rung. [bold]Default:[/] the current rung.",
        ),
    ] = None,
    accept: Annotated[
        bool,
        typer.Option(EscalationAction.ACCEPT.value, help="Resolve by integrating the task as is."),
    ] = False,
    cancel: Annotated[
        bool,
        typer.Option(
            EscalationAction.CANCEL.value,
            help="Resolve by cancelling the task, keeping its branch.",
        ),
    ] = False,
    wait: Annotated[
        bool,
        typer.Option(
            EscalationAction.WAIT.value,
            help=(
                "Without an ID, wait until an escalation is open, then list them. "
                "With an ID, wait until it is resolved, then show it."
            ),
        ),
    ] = False,
    timeout: Annotated[
        float | None,
        typer.Option(
            TIMEOUT_OPTION,
            min=0,
            help=(
                "With --wait, give up after this many seconds and exit 5. "
                "[bold]Default:[/] cli.wait_timeout_seconds."
            ),
        ),
    ] = None,
    json_output: Annotated[bool, JSON_OPTION] = False,
) -> None:
    """List open escalations, show one, or resolve it: --answer, --retry, --accept, --cancel."""
    state = state_with_json(state_from(context), json_output)
    try:
        action = chosen_action(
            subject=escalation_id,
            actions={
                EscalationAction.ANSWER: answer is not None,
                EscalationAction.RETRY: retry,
                EscalationAction.ACCEPT: accept,
                EscalationAction.CANCEL: cancel,
                EscalationAction.WAIT: wait,
            },
            modifiers=(
                Modifier(RUNG_OPTION, rung is not None, frozenset({EscalationAction.RETRY})),
                Modifier(TIMEOUT_OPTION, timeout is not None, frozenset({EscalationAction.WAIT})),
            ),
            subjectless_actions=(EscalationAction.WAIT,),
        )
        root = project_root(state)
        settings = load_settings(root, state.overrides)
        clock = build_clock()
        services = build_operator(root, settings, clock=clock)
        limit = timeout if timeout is not None else settings.cli.wait_timeout_seconds
        try:
            if escalation_id is None:
                views = (
                    run_async(wait_until_open(services, clock, limit))
                    if action is EscalationAction.WAIT
                    else services.queries.list_escalations()
                )
                _emit_escalations(state, views)
            elif action is EscalationAction.WAIT:
                run_async(wait_until_settled(services, clock, escalation_id, limit, root))
                _show_escalation(services, state, escalation_id, root)
            elif action is None:
                _show_escalation(services, state, escalation_id, root)
            else:
                resolution = resolution_for(action, answer, rung)
                ack = run_async(services.commands.resolve_escalation(escalation_id, resolution))
                emit_ack(state, ack)
        finally:
            services.close()
    except ShikiruError as error:
        fail(error, json_output=state.json_output)
