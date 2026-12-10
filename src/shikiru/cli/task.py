"""`shikiru task`: lists tasks or shows one task's detail."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Annotated

import typer

from shikiru.bootstrap import build_operator
from shikiru.cli.context import project_root, state_from
from shikiru.cli.execution import emit_value, fail
from shikiru.cli.render import task_renderable
from shikiru.cli.task_render import task_list_renderable
from shikiru.config.loader import load_settings
from shikiru.domain.tasks import Status
from shikiru.errors import ShikiruError, UsageError
from shikiru.operator.queries import TaskNotFoundError
from shikiru.ui.console import human_console

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from shikiru.cli.context import CliState
    from shikiru.operator.services import OperatorServices

STATUS_WITH_TASK_ID_MESSAGE = "--status filters the task list and cannot be combined with a task ID"


def _list_tasks(services: OperatorServices, state: CliState, statuses: Sequence[Status]) -> None:
    tasks = services.queries.list_tasks(statuses=statuses or None)
    if state.json_output:
        typer.echo(json.dumps([task.model_dump(mode="json") for task in tasks]))
    else:
        human_console().print(task_list_renderable(tasks))


def _show_task(services: OperatorServices, state: CliState, task_id: str, root: Path) -> None:
    if state.json_output:
        detail = services.queries.get_task(task_id)
        if detail is None:
            raise TaskNotFoundError(task_id, root)
        emit_value(state, detail, "")
        return
    view = services.queries.human_status(task_id).status
    if view.task is None:
        raise TaskNotFoundError(task_id, root)
    console = human_console()
    console.print(task_renderable(view.task, view.escalations, width=console.width))


def task_command(
    context: typer.Context,
    task_id: Annotated[
        str | None,
        typer.Argument(metavar="TASK_ID", help="Task to show. [bold]Default:[/] list tasks."),
    ] = None,
    statuses: Annotated[
        list[Status] | None,
        typer.Option(
            "--status",
            help="List only tasks in this status; repeat. [bold]Default:[/] all statuses.",
        ),
    ] = None,
) -> None:
    """List tasks, or show one task's progress, reports, events and sessions."""
    try:
        state = state_from(context)
        if task_id is not None and statuses:
            raise UsageError(STATUS_WITH_TASK_ID_MESSAGE)
        root = project_root(state)
        services = build_operator(root, load_settings(root, state.overrides))
        try:
            if task_id is None:
                _list_tasks(services, state, statuses or ())
            else:
                _show_task(services, state, task_id, root)
        finally:
            services.close()
    except ShikiruError as error:
        fail(error)
