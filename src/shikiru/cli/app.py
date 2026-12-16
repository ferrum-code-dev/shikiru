"""The `shikiru` Typer application and its command adapters."""

from __future__ import annotations

import json
import os
import sys
from importlib.metadata import version
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
import typer.rich_utils as typer_rich_utils
from typer._click.exceptions import MissingParameter
from typer.core import TyperCommand

from shikiru.agents.contracts import parse_rung
from shikiru.bootstrap import (
    build_clock,
    build_doctor,
    build_engine_process,
    build_lifecycle,
    build_mcp_server,
    build_operator,
    build_project_detectors,
    build_session_tools,
    run_dashboard,
    run_init_wizard,
    run_palette,
)
from shikiru.cli.context import (
    CliState,
    enclosing_directories,
    project_root,
    selected_project_dir,
    state_from,
    state_with_json,
)
from shikiru.cli.escalation import escalation_command
from shikiru.cli.execution import JSON_OPTION, emit_ack, emit_value, fail, run_async
from shikiru.cli.json_error import (
    emit_json_error,
    has_json,
    parse_remote_diagnostics,
    remote_error_payloads,
    session_payload,
    setup_failed_payload,
)
from shikiru.cli.json_group import JsonTyperGroup
from shikiru.cli.remote import dispatch_to_host
from shikiru.cli.render import (
    doctor_renderable,
    init_renderable,
    init_wizard_result_renderable,
    missing_submit_request_renderable,
    remote_diagnostics_renderable,
    restart_renderable,
    session_diagnostics_renderable,
    session_rows_renderable,
    start_renderable,
    status_renderable,
)
from shikiru.cli.report import report_command
from shikiru.cli.task import task_command
from shikiru.cli.view import view_command
from shikiru.config.loader import load_settings
from shikiru.config.settings import ComplexityName
from shikiru.domain.levels import next_quota_reset
from shikiru.domain.tasks import Mode
from shikiru.errors import (
    EXIT_GENERIC_ERROR,
    EXIT_USAGE_ERROR,
    ShikiruError,
    UsageError,
)
from shikiru.operator.lifecycle import (
    CLI_DASH_COMMAND,
    CLI_ENGINE_COMMAND,
    CLI_PALETTE_ORIGIN_PANE_OPTION,
    DISTRIBUTION_NAME,
    PACKAGE_NAME,
)
from shikiru.operator.sessions import REMOTE_ORIGIN_HOST_ENV_VAR
from shikiru.paths import project_config_path
from shikiru.store.reader import DASHBOARD_CHANGE_POLL_SECONDS
from shikiru.tmux.session import PROJECT_DIR_ENV_VAR
from shikiru.ui.console import human_console
from shikiru.ui.tokens import (
    ALERT_COLOR,
    NEUTRAL_BORDER_COLOR,
    PRIMARY_TEXT_COLOR,
    SECONDARY_TEXT_COLOR,
    STEEL_BLUE,
    STYLE_BOLD,
    STYLE_DIM,
)
from shikiru.view_log import CLI_VIEW_COMMAND

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from typer._click.core import Context as ClickContext

    from shikiru.clock import Clock
    from shikiru.operator.services import OperatorServices
    from shikiru.operator.sessions import (
        SessionAttacher,
        SessionLister,
        SessionListing,
    )

PROJECT_OPTION = typer.Option(
    "--project",
    help=(
        "Select a project by path or by name. [bold]Default:[/] the nearest initialized project."
    ),
)
HOST_OPTION = typer.Option(
    "--host",
    help="Run the command on this SSH host instead. [bold]Default:[/] this host.",
)
OVERRIDES_OPTION = typer.Option(
    "--set",
    help=("Override config with key.path=value; repeat as needed. [bold]Default:[/] no overrides."),
)
ATTACH_OPTION = typer.Option(
    "--attach",
    help=(
        "Attach to the project session after starting or reusing the engine. "
        "[bold]Default:[/] stay detached."
    ),
)
FORCE_OPTION = typer.Option(
    "--force",
    help=(
        "Restart even while tasks run, which may interrupt their turns. "
        "[bold]Default:[/] refuse while a task is running."
    ),
)
KILL_SESSION_OPTION = typer.Option(
    "--kill-session",
    help=(
        "Close the project tmux session, disconnecting clients and ending processes in its panes. "
        "[bold]Default:[/] keep the session."
    ),
)
WATCH_OPTION = typer.Option(
    "--watch", help="Refresh the report when project state changes. [bold]Default:[/] one report."
)
PROBE_OPTION = typer.Option(
    "--probe",
    help=(
        "Run live contract and smoke checks for configured role rungs. "
        "[bold]Default:[/] skip live agent probes."
    ),
)
REQUIRED_LEGEND = f"[bold {ALERT_COLOR}]*[/] marks a required argument."
SUBMIT_REQUEST_ARGUMENT_NAME = "request"


def _configure_typer_help_palette() -> None:
    typer_rich_utils.STYLE_OPTION = f"{STYLE_BOLD} {STEEL_BLUE}"
    typer_rich_utils.STYLE_SWITCH = f"{STYLE_BOLD} {STEEL_BLUE}"
    typer_rich_utils.STYLE_NEGATIVE_OPTION = f"{STYLE_BOLD} {ALERT_COLOR}"
    typer_rich_utils.STYLE_NEGATIVE_SWITCH = f"{STYLE_BOLD} {ALERT_COLOR}"
    typer_rich_utils.STYLE_TYPES = SECONDARY_TEXT_COLOR
    typer_rich_utils.STYLE_TYPES_SEPARATOR = f"{STYLE_DIM} {SECONDARY_TEXT_COLOR}"
    typer_rich_utils.STYLE_USAGE = STEEL_BLUE
    typer_rich_utils.STYLE_USAGE_COMMAND = f"{STYLE_BOLD} {PRIMARY_TEXT_COLOR}"
    typer_rich_utils.STYLE_DEPRECATED = ALERT_COLOR
    typer_rich_utils.STYLE_DEPRECATED_COMMAND = f"{STYLE_DIM} {SECONDARY_TEXT_COLOR}"
    typer_rich_utils.STYLE_HELPTEXT_FIRST_LINE = PRIMARY_TEXT_COLOR
    typer_rich_utils.STYLE_HELPTEXT = f"{STYLE_DIM} {SECONDARY_TEXT_COLOR}"
    typer_rich_utils.STYLE_OPTION_HELP = PRIMARY_TEXT_COLOR
    typer_rich_utils.STYLE_OPTION_DEFAULT = f"{STYLE_DIM} {SECONDARY_TEXT_COLOR}"
    typer_rich_utils.STYLE_OPTION_ENVVAR = f"{STYLE_DIM} {SECONDARY_TEXT_COLOR}"
    typer_rich_utils.STYLE_REQUIRED_SHORT = ALERT_COLOR
    typer_rich_utils.STYLE_REQUIRED_LONG = f"{STYLE_DIM} {ALERT_COLOR}"
    typer_rich_utils.STYLE_OPTIONS_PANEL_BORDER = f"{STYLE_DIM} {NEUTRAL_BORDER_COLOR}"
    typer_rich_utils.STYLE_COMMANDS_PANEL_BORDER = f"{STYLE_DIM} {NEUTRAL_BORDER_COLOR}"
    typer_rich_utils.ARGUMENTS_PANEL_TITLE = f"[bold not dim {PRIMARY_TEXT_COLOR}]Arguments[/]"
    typer_rich_utils.OPTIONS_PANEL_TITLE = f"[bold not dim {PRIMARY_TEXT_COLOR}]Options[/]"
    typer_rich_utils.COMMANDS_PANEL_TITLE = f"[bold not dim {PRIMARY_TEXT_COLOR}]Commands[/]"
    typer_rich_utils.REQUIRED_LONG_STRING = ""
    typer_rich_utils.STYLE_COMMANDS_TABLE_FIRST_COLUMN = f"{STYLE_BOLD} {STEEL_BLUE}"
    typer_rich_utils.STYLE_ERRORS_PANEL_BORDER = ALERT_COLOR
    typer_rich_utils.STYLE_ERRORS_SUGGESTION = f"{STYLE_DIM} {SECONDARY_TEXT_COLOR}"
    typer_rich_utils.STYLE_ABORTED = ALERT_COLOR


_configure_typer_help_palette()


class SubmitCommand(TyperCommand):
    def parse_args(self, ctx: ClickContext, args: list[str]) -> list[str]:
        json_requested = has_json(args)
        try:
            return super().parse_args(ctx, args)
        except MissingParameter as error:
            if error.param is None or error.param.name != SUBMIT_REQUEST_ARGUMENT_NAME:
                raise
            state = ctx.find_root().obj
            if not isinstance(state, CliState) or state.json_output or json_requested:
                raise
            human_console(stderr=True).print(missing_submit_request_renderable())
            raise typer.Exit(code=EXIT_USAGE_ERROR) from None


app = typer.Typer(name=PACKAGE_NAME, no_args_is_help=True, cls=JsonTyperGroup)
app.command(name="report", hidden=True)(report_command)
app.command(name="task")(task_command)
app.command(name="escalation")(escalation_command)
app.command(name=CLI_VIEW_COMMAND, hidden=True)(view_command)


def _print_version(*, show: bool) -> None:
    if show:
        typer.echo(version(DISTRIBUTION_NAME))
        raise typer.Exit


@app.callback()
def main(
    context: typer.Context,
    *,
    _version_flag: Annotated[
        bool,
        typer.Option(
            "--version",
            callback=_print_version,
            is_eager=True,
            help="Show the installed version and exit.",
        ),
    ] = False,
    project: Annotated[str | None, PROJECT_OPTION] = None,
    host: Annotated[str | None, HOST_OPTION] = None,
    json_output: Annotated[bool, JSON_OPTION] = False,
    overrides: Annotated[list[str] | None, OVERRIDES_OPTION] = None,
) -> None:
    """Shikiru: run coding-agent tasks in tmux panes."""
    del _version_flag
    if host is not None:
        try:
            dispatch_to_host(host, sys.argv)
        except ShikiruError as error:
            fail(error, json_output=json_output or has_json(sys.argv))
    overrides_tuple = tuple(overrides or ())
    context.obj = CliState(project, json_output, overrides_tuple, host=host)


@app.command()
def init(
    context: typer.Context,
    *,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            help=(
                "Write detected defaults without opening the setup wizard. "
                "[bold]Default:[/] use the wizard."
            ),
        ),
    ] = False,
    json_output: Annotated[bool, JSON_OPTION] = False,
) -> None:
    """Initialize a project from detected repositories, plugins and trackers."""
    state = state_with_json(state_from(context), json_output)
    wizard_result = None
    try:
        selected = selected_project_dir(state)
        root = selected if selected is not None else Path.cwd().resolve()
        if yes:
            config_path = run_async(build_project_detectors(root).initialize())
        else:
            wizard_result = run_async(run_init_wizard(root))
            if wizard_result is None:
                return
            config_path = wizard_result.config_path
    except ShikiruError as error:
        fail(error, json_output=state.json_output)
    value = {"config": str(config_path)}
    wizard_failed = wizard_result is not None and (
        wizard_result.doctor_error is not None
        or wizard_result.doctor_report is None
        or not wizard_result.doctor_report.ok
    )
    if not state.json_output:
        console = human_console(stderr=wizard_failed)
        renderable = (
            init_renderable(
                config_path,
                console=console,
                include_placeholder_warning=yes,
            )
            if wizard_result is None
            else init_wizard_result_renderable(wizard_result, console=console)
        )
        console.print(renderable)
    if wizard_result is not None and wizard_failed:
        if state.json_output:
            emit_json_error(setup_failed_payload(wizard_result))
        raise typer.Exit(code=EXIT_GENERIC_ERROR)
    if state.json_output:
        emit_value(
            state,
            value,
            f"initialized {config_path}",
        )


@app.command()
def start(
    context: typer.Context,
    *,
    attach: Annotated[bool, ATTACH_OPTION] = False,
    json_output: Annotated[bool, JSON_OPTION] = False,
) -> None:
    """Validate config, start the detached engine and ensure its tmux session."""
    state = state_with_json(state_from(context), json_output)
    try:
        root = project_root(state)
        result = run_async(
            build_lifecycle().start(
                root,
                state.overrides,
                attach=attach,
                inside_tmux=bool(os.environ.get("TMUX")),
                current_pane=os.environ.get("TMUX_PANE"),
            )
        )
    except ShikiruError as error:
        fail(error, json_output=state.json_output)
    emit_value(state, result, start_renderable(result))


@app.command()
def stop(
    context: typer.Context,
    *,
    kill_session: Annotated[bool, KILL_SESSION_OPTION] = False,
    json_output: Annotated[bool, JSON_OPTION] = False,
) -> None:
    """Queue an orderly engine stop, optionally closing its tmux session."""
    state = state_with_json(state_from(context), json_output)
    try:
        root = project_root(state)
        result = run_async(build_lifecycle().stop(root, state.overrides, kill_session=kill_session))
    except ShikiruError as error:
        fail(error, json_output=state.json_output)
    emit_ack(state, result, stopping=True)


@app.command()
def restart(
    context: typer.Context,
    *,
    force: Annotated[bool, FORCE_OPTION] = False,
    kill_session: Annotated[bool, KILL_SESSION_OPTION] = False,
    json_output: Annotated[bool, JSON_OPTION] = False,
) -> None:
    """Stop the engine if one runs, then start it again. `--kill-session` also replaces tmux."""
    state = state_with_json(state_from(context), json_output)
    try:
        root = project_root(state)
        result = run_async(
            build_lifecycle().restart(root, state.overrides, force=force, kill_session=kill_session)
        )
    except ShikiruError as error:
        fail(error, json_output=state.json_output)
    emit_value(state, result, restart_renderable(result))


@app.command(name="ls")
def list_sessions(
    context: typer.Context,
    *,
    json_output: Annotated[bool, JSON_OPTION] = False,
) -> None:
    """List Shikiru project sessions visible on this host."""
    state = state_with_json(state_from(context), json_output)
    try:
        lister, _ = build_session_tools(state.overrides)
        listing = run_async(lister.list_sessions())
    except ShikiruError as error:
        fail(error, json_output=state.json_output)
    if state.json_output:
        typer.echo(json.dumps([row.model_dump(mode="json") for row in listing.rows]))
    else:
        console = human_console()
        console.print(
            session_rows_renderable(
                list(listing.rows),
                host=None,
                console=console,
                unavailable=bool(listing.diagnostics),
            )
        )
    _print_session_diagnostics(listing, None, json_output=state.json_output)
    if listing.diagnostics:
        raise typer.Exit(code=EXIT_GENERIC_ERROR)


@app.command()
def attach(
    context: typer.Context,
) -> None:
    """Attach to the selected project's session or choose one from a numbered terminal list."""
    state = state_from(context)
    try:
        lister, attacher = build_session_tools(state.overrides)
        root = _attach_project_root(state)
        run_async(_attach_from_cli(lister, attacher, root, state.json_output))
    except ShikiruError as error:
        fail(error, json_output=state.json_output)


def _attach_project_root(state: CliState) -> Path | None:
    if state.project is not None:
        return project_root(state)
    return next(
        (
            directory
            for directory in enclosing_directories(Path.cwd())
            if project_config_path(directory).is_file()
        ),
        None,
    )


async def _attach_from_cli(
    lister: SessionLister,
    attacher: SessionAttacher,
    root: Path | None,
    json_output: bool,
) -> None:
    listing = await lister.list_sessions(project_dir=root)
    _print_session_diagnostics(listing, None, json_output=json_output)
    if not listing.rows:
        if listing.diagnostics:
            raise typer.Exit(code=EXIT_USAGE_ERROR)
        if root is not None:
            message = (
                f"no Shikiru session exists for project {root}; "
                "run `shikiru --project PATH start --attach` to create and attach it"
            )
            raise UsageError(message)
    await attacher.attach(
        listing.rows,
        host=None,
        inside_tmux=bool(os.environ.get("TMUX")),
        current_pane=os.environ.get("TMUX_PANE"),
    )


def _print_session_diagnostics(
    listing: SessionListing, host: str | None, *, json_output: bool
) -> None:
    origin = os.environ.get(REMOTE_ORIGIN_HOST_ENV_VAR)
    if json_output:
        payloads = [
            session_payload(diagnostic, remote_host=origin) for diagnostic in listing.diagnostics
        ]
        if listing.remote_diagnostics:
            payloads.extend(remote_error_payloads(listing.remote_diagnostics, host))
        if payloads:
            emit_json_error(payloads)
        return
    if listing.diagnostics:
        human_console(stderr=True).print(
            session_diagnostics_renderable(listing.diagnostics, remote_host=origin)
        )
    if listing.remote_diagnostics:
        typer.echo(
            f"Session diagnostics from remote host {host!r}; "
            "run any listed repair commands on that host:",
            err=True,
        )
        entries = parse_remote_diagnostics(listing.remote_diagnostics)
        if entries is None:
            typer.echo(listing.remote_diagnostics, err=True, nl=False)
            if not listing.remote_diagnostics.endswith("\n"):
                typer.echo(err=True)
        else:
            human_console(stderr=True).print(remote_diagnostics_renderable(entries))


@app.command(cls=SubmitCommand, epilog=REQUIRED_LEGEND)
def submit(
    context: typer.Context,
    *,
    request: Annotated[str, typer.Argument(help="Task for triage and implementation.")],
    branch: Annotated[
        str | None,
        typer.Option(
            "--branch",
            metavar="BRANCH",
            help=(
                "Use this Git branch for the task. [bold]Default:[/] generated from task ID "
                "and title."
            ),
        ),
    ] = None,
    mode: Annotated[
        Mode | None,
        typer.Option(
            "--mode",
            help="Choose a task mode. [bold]Default:[/] the Leader decides during triage.",
        ),
    ] = None,
    complexity: Annotated[
        ComplexityName | None,
        typer.Option(
            "--complexity",
            help="Set task complexity. [bold]Default:[/] triage decides.",
        ),
    ] = None,
    priority: Annotated[
        int,
        typer.Option(
            "--priority",
            help="Higher values dispatch sooner. [bold]Default:[/] no priority (0).",
            show_default=False,
        ),
    ] = 0,
    depends_on: Annotated[
        list[str] | None,
        typer.Option(
            "--after",
            metavar="TASK_ID",
            help="Require earlier tasks first; repeat. [bold]Default:[/] no dependencies.",
        ),
    ] = None,
    leader: Annotated[
        str | None,
        typer.Option(
            "--leader",
            metavar="RUNG",
            help="Pin a rung using agent:model\\[:effort]. [bold]Default:[/] the project ladder.",
        ),
    ] = None,
    implementer: Annotated[
        str | None,
        typer.Option(
            "--implementer",
            metavar="RUNG",
            help="Pin a rung using agent:model\\[:effort]. [bold]Default:[/] the project ladder.",
        ),
    ] = None,
    json_output: Annotated[bool, JSON_OPTION] = False,
) -> None:
    """Queue one task and print its allocated `T-n` id."""
    state = state_with_json(state_from(context), json_output)
    try:
        root = project_root(state)
        settings = load_settings(root, state.overrides)
        services = build_operator(root, settings)
        try:
            ack = run_async(
                services.commands.submit_task(
                    request,
                    branch=branch,
                    mode=mode,
                    complexity=complexity,
                    priority=priority,
                    depends_on=depends_on or (),
                    leader=parse_rung(leader) if leader is not None else None,
                    implementer=parse_rung(implementer) if implementer is not None else None,
                )
            )
        finally:
            services.close()
    except ShikiruError as error:
        fail(error, json_output=state.json_output)
    task_id = ack.result.get("task_id") if ack.result else None
    if not state.json_output:
        emit_ack(state, ack)
    elif task_id is not None:
        emit_value(state, {"task_id": task_id, "command_id": ack.id, "status": ack.status}, "")
    else:
        emit_ack(state, ack)


@app.command()
def status(
    context: typer.Context,
    *,
    watch: Annotated[bool, WATCH_OPTION] = False,
    json_output: Annotated[bool, JSON_OPTION] = False,
) -> None:
    """Show engine, queue, task, escalation, usage and quota status."""
    state = state_with_json(state_from(context), json_output)
    try:
        root = project_root(state)
        settings = load_settings(root, state.overrides)
        clock = build_clock()
        services = build_operator(root, settings, clock=clock)
        try:
            run_async(
                status_loop(
                    services,
                    state,
                    watch,
                    quota_warn_pct=settings.dashboard.gauges.quota_warn_pct,
                    quota_alert_pct=settings.dashboard.gauges.quota_alert_pct,
                    clock=clock,
                )
            )
        finally:
            services.close()
    except ShikiruError as error:
        fail(error, json_output=state.json_output)


@app.command()
def doctor(
    context: typer.Context,
    *,
    probe: Annotated[bool, PROBE_OPTION] = False,
    json_output: Annotated[bool, JSON_OPTION] = False,
) -> None:
    """Check the environment, project configuration and configured agent plugins."""
    state = state_with_json(state_from(context), json_output)
    try:
        root = project_root(state)
        report = run_async(build_doctor(root).run(state.overrides, probe=probe))
    except ShikiruError as error:
        fail(error, json_output=state.json_output)
    if state.json_output:
        typer.echo(report.model_dump_json())
    else:
        console = human_console()
        console.print(doctor_renderable(report, width=console.size.width))
    if not report.ok:
        raise typer.Exit(code=EXIT_GENERIC_ERROR)


@app.command(name=CLI_ENGINE_COMMAND, hidden=True)
def engine(context: typer.Context) -> None:
    """Run the engine daemon in the current process."""
    state = state_from(context)
    try:
        root = project_root(state)
        process = build_engine_process(root, load_settings(root, state.overrides))
        run_async(process.run())
    except ShikiruError as error:
        fail(error, json_output=state.json_output)


@app.command(name=CLI_DASH_COMMAND, hidden=True)
def dash(
    context: typer.Context,
    *,
    home: Annotated[bool, typer.Option("--home")] = False,
    task: Annotated[str | None, typer.Option("--task")] = None,
) -> None:
    """Run the Textual dashboard process in a tmux pane."""
    state = state_from(context)
    try:
        root = project_root(state)
        if home == (task is not None):
            message = "dash requires exactly one of --home or --task"
            raise UsageError(message)
        run_async(run_dashboard(root, state.overrides, None if home else task))
    except ShikiruError as error:
        fail(error, json_output=state.json_output)


@app.command(hidden=True)
def palette(
    context: typer.Context,
    *,
    origin_pane: Annotated[
        str | None,
        typer.Option(CLI_PALETTE_ORIGIN_PANE_OPTION, hidden=True),
    ] = None,
) -> None:
    """Run the operator palette for the invoking Shikiru tmux session."""
    state = state_from(context)
    try:
        project = state.project
        if project is None:
            project = os.environ.get(PROJECT_DIR_ENV_VAR)
        root = project_root(CliState(project, state.json_output, state.overrides))
        run_async(run_palette(root, state.overrides, origin_pane))
    except ShikiruError as error:
        fail(error, json_output=state.json_output)


@app.command(name="mcp")
def mcp(context: typer.Context) -> None:
    """Run the FastMCP stdio server for this project."""
    state = state_from(context)
    try:
        root = project_root(state)
        server, services = build_mcp_server(root, state.overrides)
        try:
            server.run(transport="stdio")
        finally:
            services.close()
    except ShikiruError as error:
        fail(error, json_output=state.json_output)


async def status_loop(
    services: OperatorServices,
    state: CliState,
    watch: bool,
    *,
    quota_warn_pct: int,
    quota_alert_pct: int,
    clock: Clock,
) -> None:
    def render() -> datetime | None:
        if state.json_output:
            typer.echo(services.queries.status().model_dump_json())
            return None
        view = services.queries.human_status()
        console = human_console()
        console.print(
            status_renderable(
                view,
                width=console.width,
                uptime_seconds=services.queries.current_engine_uptime_seconds(),
                quota_warn_pct=quota_warn_pct,
                quota_alert_pct=quota_alert_pct,
            )
        )
        return next_quota_reset(chain.from_iterable(view.status.quotas.values()), view.now)

    next_reset = render()
    if watch:
        await _watch_status(services, render, next_reset, clock=clock)


async def _watch_status(
    services: OperatorServices,
    render: Callable[[], datetime | None],
    next_reset: datetime | None,
    *,
    clock: Clock,
) -> None:
    last_version = services.reader.data_version()
    while True:
        await clock.sleep(DASHBOARD_CHANGE_POLL_SECONDS)
        version = services.reader.data_version()
        reset_passed = next_reset is not None and clock.now() >= next_reset
        if version == last_version and not reset_passed:
            continue
        last_version = version
        next_reset = render()
