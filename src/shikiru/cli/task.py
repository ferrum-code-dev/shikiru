"""`shikiru task`: lists tasks, shows one task's detail or controls it."""

from __future__ import annotations

import json
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated

import typer

from shikiru.bootstrap import build_clock, build_operator
from shikiru.cli.actions import Modifier, chosen_action
from shikiru.cli.context import project_root, state_from, state_with_json
from shikiru.cli.execution import JSON_OPTION, emit_ack, emit_value, fail, run_async
from shikiru.cli.render import task_renderable
from shikiru.cli.task_render import task_list_renderable
from shikiru.cli.wait import wait_for
from shikiru.config.loader import load_settings
from shikiru.domain.tasks import Status, Task
from shikiru.errors import ShikiruError
from shikiru.operator.queries import TaskNotFoundError
from shikiru.ui.console import human_console

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from pathlib import Path

    from shikiru.cli.context import CliState
    from shikiru.clock import Clock
    from shikiru.operator.commands import Ack, OperatorCommands
    from shikiru.operator.services import OperatorServices

SETTLED_STATUSES = frozenset({Status.DONE, Status.CANCELLED, Status.ESCALATED})
"""The statuses `--wait` returns on: the task needs nothing more from the engine until acted on."""


class TaskAction(StrEnum):
    """The action options of `shikiru task ID`."""

    PAUSE = "--pause"
    RESUME = "--resume"
    RETRY = "--retry"
    CANCEL = "--cancel"
    WAIT = "--wait"


NOW_OPTION = "--now"
TIMEOUT_OPTION = "--timeout"
STATUS_OPTION = "--status"


COMMANDS: Mapping[TaskAction, Callable[[OperatorCommands, str, bool], Awaitable[Ack]]] = {
    TaskAction.PAUSE: lambda commands, task_id, now: commands.pause_task(task_id, now=now),
    TaskAction.RESUME: lambda commands, task_id, _now: commands.resume_task(task_id),
    TaskAction.RETRY: lambda commands, task_id, _now: commands.retry_task(task_id),
    TaskAction.CANCEL: lambda commands, task_id, _now: commands.cancel_task(task_id),
}
"""The command each mutating task action sends: commands, task ID and `--now`."""


async def wait_until_settled(
    services: OperatorServices, clock: Clock, task_id: str, timeout_seconds: float, root: Path
) -> Task:
    """Poll until the task is done, cancelled or escalated, or raise on an unknown ID or timeout."""

    def settled() -> Task | None:
        task = services.queries.get_task_state(task_id)
        if task is None:
            raise TaskNotFoundError(task_id, root)
        return task if task.status in SETTLED_STATUSES else None

    return await wait_for(
        clock,
        settled,
        description=f"task {task_id} to finish, be cancelled or escalate",
        timeout_seconds=timeout_seconds,
    )


def _list_tasks(services: OperatorServices, state: CliState, statuses: Sequence[Status]) -> None:
    tasks = services.queries.list_tasks(statuses=statuses or None)
    if state.json_output:
        typer.echo(json.dumps([task.model_dump(mode="json") for task in tasks]))
    else:
        human_console().print(task_list_renderable(tasks, now=services.queries.now()))


def _show_task(services: OperatorServices, state: CliState, task_id: str, root: Path) -> None:
    if state.json_output:
        detail = services.queries.get_task(task_id)
        if detail is None:
            raise TaskNotFoundError(task_id, root)
        emit_value(state, detail, "")
        return
    human = services.queries.human_status(task_id)
    view = human.status
    if view.task is None:
        raise TaskNotFoundError(task_id, root)
    console = human_console()
    console.print(task_renderable(view.task, view.escalations, width=console.width, now=human.now))


def task_command(
    context: typer.Context,
    task_id: Annotated[
        str | None,
        typer.Argument(
            metavar="TASK_ID", help="Task to show or control. [bold]Default:[/] list tasks."
        ),
    ] = None,
    statuses: Annotated[
        list[Status] | None,
        typer.Option(
            STATUS_OPTION,
            help="List only tasks in this status; repeat. [bold]Default:[/] all statuses.",
        ),
    ] = None,
    *,
    pause: Annotated[
        bool, typer.Option(TaskAction.PAUSE.value, help="Hold the task so it starts no new work.")
    ] = False,
    now: Annotated[
        bool,
        typer.Option(NOW_OPTION, help="With --pause, also interrupt and cancel the current step."),
    ] = False,
    resume: Annotated[
        bool,
        typer.Option(
            TaskAction.RESUME.value,
            help="Clear the pause hold, or continue a task held for intervention.",
        ),
    ] = False,
    retry: Annotated[
        bool,
        typer.Option(TaskAction.RETRY.value, help="Cancel and re-run the task's current step."),
    ] = False,
    cancel: Annotated[
        bool, typer.Option(TaskAction.CANCEL.value, help="Cancel the task and keep its branch.")
    ] = False,
    wait: Annotated[
        bool,
        typer.Option(
            TaskAction.WAIT.value,
            help="Wait until the task is done, cancelled or escalated, then show it.",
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
    """List tasks, show one, or control it: --pause, --resume, --retry, --cancel, --wait."""
    state = state_with_json(state_from(context), json_output)
    try:
        action = chosen_action(
            subject=task_id,
            actions={
                TaskAction.PAUSE: pause,
                TaskAction.RESUME: resume,
                TaskAction.RETRY: retry,
                TaskAction.CANCEL: cancel,
                TaskAction.WAIT: wait,
            },
            modifiers=(
                Modifier(NOW_OPTION, now, frozenset({TaskAction.PAUSE})),
                Modifier(TIMEOUT_OPTION, timeout is not None, frozenset({TaskAction.WAIT})),
            ),
            list_options={STATUS_OPTION: bool(statuses)},
        )
        root = project_root(state)
        settings = load_settings(root, state.overrides)
        clock = build_clock()
        services = build_operator(root, settings, clock=clock)
        try:
            if task_id is None:
                _list_tasks(services, state, statuses or ())
            elif action is None:
                _show_task(services, state, task_id, root)
            elif action is TaskAction.WAIT:
                limit = timeout if timeout is not None else settings.cli.wait_timeout_seconds
                run_async(wait_until_settled(services, clock, task_id, limit, root))
                _show_task(services, state, task_id, root)
            else:
                emit_ack(state, run_async(COMMANDS[action](services.commands, task_id, now)))
        finally:
            services.close()
    except ShikiruError as error:
        fail(error, json_output=state.json_output)
