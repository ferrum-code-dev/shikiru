from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from textual.geometry import Region
from textual.widgets import (
    Button,
    Input,
    ListView,
    Select,
    Static,
    TextArea,
)

from shikiru.bootstrap import dashboard_tmux_binding
from shikiru.config.loader import load_settings
from shikiru.dashboard.actions_list import ActionsListScreen
from shikiru.dashboard.detail import (
    TASK_DETAIL_IDENTITY,
    TASK_VIEW_EVIDENCE,
    TASK_VIEW_USAGE,
    TaskDetailPanel,
)
from shikiru.domain.commands import Stop
from shikiru.domain.tasks import Mode, Role, Task
from shikiru.store.commands import CommandQueue
from shikiru.store.reader import StateReader
from shikiru.tmux.client import Tmux, exact_target, tmux_key_label
from shikiru.tmux.session import PROJECT_DIR_ENV_VAR
from tests.support.actions import (
    open_row,
    structure,
    title_text,
)
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import (
    choose_inspector_details_entry,
    enter_text,
    focus,
    focus_inspector_details,
)
from tests.support.render import plain_text
from tests.support.store import seed_task
from tests.support.tmux import (
    attach_tmux_client,
    attached_client_tty,
)
from tests.support.waiting import (
    UI_WAIT_SECONDS,
    leave_app,
    wait_until,
)

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot
    from textual.widget import Widget

    from shikiru.dashboard.app import (
        DashboardApp,
    )
    from shikiru.dashboard.contract import (
        PaletteRequest,
    )
    from shikiru.dashboard.palette import PaletteScreen
    from shikiru.process import (
        SpawnedTerminalProcess,
    )
    from shikiru.store.database import Database
    from tests.support.store import Connection
    from tests.support.tmux import TmuxServer
from tests.integration.dashboard_app_support import (
    COMMAND_HISTORY_TEST_LIMIT,
    COMPACT_HOME_SIZE,
    GLOBAL_TMUX_PREFIX,
    MEASURED_HOME_SIZE,
    NARROW_TASK_SIZE,
    PALETTE_APPROVED_SHORT_WIDE_SIZE,
    STANDARD_HOME_SIZE,
    TEST_START,
    TINY_HOME_SIZE,
    WIDE_HOME_SIZE,
    assert_popup_close_reachable,
    build_dashboard_app,
    open_home_task_action_menu,
    open_popup,
    palette_screen_for_app,
    rendered_text,
    select_home_task,
    wait_for_actions,
    widget_text,
)

_PROJECT_SESSION_NAME = "project"


_SESSION_TMUX_PREFIX = "C-a"


_TMUX_CLIENT_TTY_FORMAT = "#{client_tty}"


_PALETTE_NARROW_SAFE_SIZE = (17, 20)


_PALETTE_ZERO_WIDTH_SIZE = (16, 20)


_PALETTE_ZERO_WIDTH_REPRODUCTION_SIZES = (
    _PALETTE_NARROW_SAFE_SIZE,
    _PALETTE_ZERO_WIDTH_SIZE,
    _PALETTE_NARROW_SAFE_SIZE,
)


_PROJECT_ONLY_ROWS = [
    "# Project",
    "Submit task",
    "Start engine",
    "Switch task\N{HORIZONTAL ELLIPSIS}",
]


async def test_task_usage_and_evidence_keys_open_nothing_and_send_nothing(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Inert task keys")
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(
            reader, project_dir, widget_names=[], focus_task=task.id, clock=clock
        )
        async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
            await wait_until(
                lambda: (
                    task.title in widget_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
                ),
                timeout=UI_WAIT_SECONDS,
            )
            task_screen = app.screen
            before_commands = reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count
            await pilot.press("u", "e")
            assert app.screen is task_screen
            assert (
                reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count
                == before_commands
            )
    finally:
        reader.close()


async def _exercise_contextual_draft_and_evidence_route(
    app: DashboardApp,
    pilot: Pilot[None],
    task: Task,
    queue: CommandQueue,
) -> None:
    home = app.screen
    search = app.query_one("#task-browser-search", Input)
    search.value = task.title
    list_view = app.query_one("#task-browser-list", ListView)
    await wait_until(
        lambda: bool(app.query(f"#task-row-{task.id}")),
        timeout=UI_WAIT_SECONDS,
    )
    await select_home_task(app, task.id)
    await focus(pilot, list_view)
    await pilot.click("#focus-footer-actions")
    listing = await wait_for_actions(app)
    await wait_until(lambda: task.id in title_text(listing), timeout=UI_WAIT_SECONDS)
    context = title_text(listing)
    assert "Leader" not in context
    await wait_until(
        lambda: {"Command history", "Diagnostics"} <= set(structure(listing)),
        timeout=UI_WAIT_SECONDS,
    )
    assert "Views" not in structure(listing)
    palette = await open_popup(app, pilot, listing, "Message")
    await _focus_message_editor(app, pilot, palette)
    guidance = "Retain this task scoped guidance after closing."
    await enter_text(pilot, guidance)
    await _resize_contextual_message_form(app, pilot, palette, guidance)
    await pilot.press("escape")
    await wait_until(lambda: app.screen is listing, timeout=UI_WAIT_SECONDS)
    await pilot.press("escape")
    await wait_until(lambda: app.screen is home, timeout=UI_WAIT_SECONDS)
    evidence_panel = app.query_one("#task-detail-panel", TaskDetailPanel)
    for view_id in (TASK_VIEW_EVIDENCE, TASK_VIEW_USAGE):
        await choose_inspector_details_entry(pilot, view_id)
        await wait_until(
            lambda view_id=view_id: view_id in evidence_panel.open_views,
            timeout=UI_WAIT_SECONDS,
        )
    assert task.id in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
    assert queue.pending() == []
    await focus(pilot, list_view)
    await pilot.press("ctrl+p")
    listing = await wait_for_actions(app)
    assert task.id in title_text(listing)
    palette = await open_popup(app, pilot, listing, "Message")
    await wait_until(
        lambda: (
            palette.query_one("#message", TextArea).text == guidance
            and app.focused is palette.query_one("#role", Select)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await pilot.click("#palette-close")
    await wait_until(lambda: app.screen is listing, timeout=UI_WAIT_SECONDS)
    await pilot.press("escape")
    await wait_until(lambda: app.screen is home, timeout=UI_WAIT_SECONDS)
    assert search.value == task.title
    assert queue.pending() == []


async def _resize_contextual_message_form(
    app: DashboardApp,
    pilot: Pilot[None],
    palette: PaletteScreen,
    guidance: str,
) -> None:
    message = palette.query_one("#message", TextArea)
    frame = palette.query_one("#palette-frame")
    cursor = message.cursor_location
    for width, height in (
        *_PALETTE_ZERO_WIDTH_REPRODUCTION_SIZES,
        PALETTE_APPROVED_SHORT_WIDE_SIZE,
        (48, 20),
        (36, 14),
        TINY_HOME_SIZE,
    ):
        await pilot.resize_terminal(width, height)
        if (width, height) == _PALETTE_ZERO_WIDTH_SIZE:
            await wait_until(
                lambda width=width, height=height: (
                    (app.size.width, app.size.height) == (width, height)
                    and message.text == guidance
                ),
                timeout=UI_WAIT_SECONDS,
            )
            continue
        await wait_until(
            lambda width=width, height=height: (
                (app.size.width, app.size.height) == (width, height)
                and app.focused is message
                and message.cursor_location == cursor
                and frame.content_region.contains_region(
                    palette.query_one("#palette-submit", Button).region
                )
            ),
            timeout=UI_WAIT_SECONDS,
        )
        button = palette.query_one("#palette-submit", Button)
        assert button.display
        assert button.region.right <= width
        assert button.region.bottom < height
        await wait_until(
            lambda button=button, frame=frame: (
                frame.content_region.contains_region(button.region)
                and " ".join(rendered_text(button).split())
                in " ".join(
                    row.text.strip()
                    for row in button.render_lines(
                        Region(0, 0, button.region.width, button.region.height)
                    )
                )
            ),
            timeout=UI_WAIT_SECONDS,
        )
    await pilot.resize_terminal(*STANDARD_HOME_SIZE)
    await wait_until(
        lambda: app.focused is message and message.cursor_location == cursor,
        timeout=UI_WAIT_SECONDS,
    )
    assert message.text == guidance


async def _focus_message_editor(
    app: DashboardApp,
    pilot: Pilot[None],
    palette: PaletteScreen,
) -> None:
    role = cast("Select[str]", palette.query_one("#role", Select))
    message = palette.query_one("#message", TextArea)
    await wait_until(lambda: app.focused is role, timeout=UI_WAIT_SECONDS)
    await pilot.press("tab")
    await wait_until(lambda: app.focused is message, timeout=UI_WAIT_SECONDS)


async def _resize_blank_palette_text_area(
    app: DashboardApp,
    pilot: Pilot[None],
    palette: PaletteScreen,
    text_area: TextArea,
    queue: CommandQueue,
) -> None:
    for size in (*_PALETTE_ZERO_WIDTH_REPRODUCTION_SIZES, TINY_HOME_SIZE, WIDE_HOME_SIZE):
        await pilot.resize_terminal(*size)
        await wait_until(lambda expected=size: app.size == expected, timeout=UI_WAIT_SECONDS)
        assert text_area.text == ""
        assert queue.pending() == []
        if size != _PALETTE_ZERO_WIDTH_SIZE:
            assert app.focused is text_area
        if size == TINY_HOME_SIZE:
            await assert_popup_close_reachable(
                palette,
                close_selector="#palette-close",
                frame_selector="#palette-frame",
                body_selector="#palette-form",
            )
            frame = palette.query_one("#palette-frame")
            button = palette.query_one("#palette-submit", Button)
            assert button.display
            assert frame.content_region.contains_region(button.region)
            assert button.region.right <= TINY_HOME_SIZE[0]
            assert button.region.bottom < TINY_HOME_SIZE[1]
            if text_area.id == "message":
                role = cast("Select[str]", palette.query_one("#role", Select))
                await focus(pilot, role)
                await pilot.press("enter")
                await wait_until(
                    lambda target=role: target.expanded,
                    timeout=UI_WAIT_SECONDS,
                )
                await pilot.press("escape")
                await wait_until(
                    lambda target=role: not target.expanded,
                    timeout=UI_WAIT_SECONDS,
                )
                assert app.screen is palette
                await focus(pilot, text_area)


async def _exercise_home_help_route(app: DashboardApp, pilot: Pilot[None], task: Task) -> None:
    home = app.screen
    search = app.query_one("#task-browser-search", Input)
    await pilot.click("#focus-footer-help")
    await wait_until(
        lambda: bool(app.screen.query("#workspace-help-copy")),
        timeout=UI_WAIT_SECONDS,
    )
    await pilot.press("escape")
    await wait_until(lambda: app.screen is home, timeout=UI_WAIT_SECONDS)
    assert app.focused is not None
    assert app.focused.id == "focus-footer-help"
    assert search.value == task.title


async def _exercise_inspector_mouse_and_native_escape(
    app: DashboardApp,
    pilot: Pilot[None],
    task: Task,
    queue: CommandQueue,
) -> None:
    home = app.screen
    search = app.query_one("#task-browser-search", Input)
    await select_home_task(app, task.id)
    assert task.id in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
    await focus_inspector_details(pilot)
    await pilot.press("ctrl+p")
    listing = await wait_for_actions(app)
    assert task.id in title_text(listing)
    palette = await open_popup(app, pilot, listing, "Message")
    role = cast("Select[str]", palette.query_one("#role", Select))
    await focus(pilot, role)
    await pilot.press("enter")
    await wait_until(lambda: role.expanded, timeout=UI_WAIT_SECONDS)
    await pilot.press("ctrl+p")
    assert app.screen is palette
    assert role.expanded
    await pilot.press("escape")
    await wait_until(lambda: not role.expanded, timeout=UI_WAIT_SECONDS)
    assert app.screen is palette
    await pilot.press("escape", "escape")
    await wait_until(
        lambda: app.screen is home,
        timeout=UI_WAIT_SECONDS,
    )
    assert task.id in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
    await pilot.press("escape")
    await wait_until(
        lambda: (
            app.screen is home
            and task.id not in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
        ),
        timeout=UI_WAIT_SECONDS,
    )
    assert search.value == task.title
    assert app.query_one("#task-browser-list", ListView).index is None
    assert queue.pending() == []


async def _open_task_context_menu(
    app: DashboardApp,
    pilot: Pilot[None],
    list_view: ListView,
) -> ActionsListScreen:
    await focus(pilot, list_view)
    await pilot.press("ctrl+p")
    listing = await wait_for_actions(app)
    await assert_popup_close_reachable(
        listing,
        close_selector="#actions-close",
        frame_selector="#actions-frame",
        body_selector="#actions-list",
    )
    return listing


async def _exercise_task_secondary_menu_routes(
    app: DashboardApp,
    pilot: Pilot[None],
    task: Task,
    queue: CommandQueue,
) -> None:
    home_screen = app.screen
    search = app.query_one("#task-browser-search", Input)
    list_view = app.query_one("#task-browser-list", ListView)
    await select_home_task(app, task.id)
    detail_panel = app.query_one("#task-detail-panel", TaskDetailPanel)
    for view_id in (TASK_VIEW_EVIDENCE, TASK_VIEW_USAGE):
        await choose_inspector_details_entry(pilot, view_id)
        await wait_until(
            lambda view_id=view_id: view_id in detail_panel.open_views,
            timeout=UI_WAIT_SECONDS,
        )
        assert search.value == task.title
        assert queue.pending() == []
        assert app.screen is home_screen

    listing = await _open_task_context_menu(app, pilot, list_view)
    await open_row(pilot, listing, "Command history")
    await wait_until(
        lambda: bool(app.screen.query("#command-history-page")),
        timeout=UI_WAIT_SECONDS,
    )
    assert queue.pending() == []
    await pilot.press("escape")
    await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)

    listing = await _open_task_context_menu(app, pilot, list_view)
    await open_row(pilot, listing, "Diagnostics")
    await wait_until(
        lambda: bool(app.screen.query("#context-widget-frame")),
        timeout=UI_WAIT_SECONDS,
    )
    widget_screen = app.screen
    await assert_popup_close_reachable(
        widget_screen,
        close_selector="#context-widget-close",
        frame_selector="#context-widget-frame",
        body_selector="#context-widget-content",
    )
    assert rendered_text(widget_screen.query_one("#context-widget-title", Static)) == (
        "Project diagnostics"
    )
    assert queue.pending() == []
    await pilot.click("#context-widget-close")
    await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)


async def test_task_context_menu_closes_and_opens_secondary_views_without_commands(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Context menu view target")
    queue = CommandQueue(connection, clock)
    for command in queue.pending():
        queue.mark_done(command.id)
    reader = StateReader(database, clock)
    app_instances: list[DashboardApp] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        app = app_instances[0]
        palette = palette_screen_for_app(
            reader,
            connection,
            project_dir,
            clock,
            request,
            drafts_from=app,
            task_routes_available=True,
            project_diagnostics_available=True,
        )

        await app.push_screen(palette, callback=app.palette_return_callback())

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue", "faults", "resources"],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        app_instances.append(app)
        async with app.run_test(size=MEASURED_HOME_SIZE) as pilot:
            await _exercise_contextual_draft_and_evidence_route(app, pilot, task, queue)
            await _exercise_home_help_route(app, pilot, task)
            await _exercise_inspector_mouse_and_native_escape(app, pilot, task, queue)
            await _exercise_task_secondary_menu_routes(app, pilot, task, queue)
            await leave_app(app)
    finally:
        reader.close()


async def _open_and_close_task_message_draft(
    app: DashboardApp,
    pilot: Pilot[None],
    task: Task,
) -> tuple[object, ListView, str]:
    home = app.screen
    search = app.query_one("#task-browser-search", Input)
    search.value = task.title
    list_view = app.query_one("#task-browser-list", ListView)
    await wait_until(
        lambda: bool(app.query(f"#task-row-{task.id}")),
        timeout=UI_WAIT_SECONDS,
    )
    await select_home_task(app, task.id)
    await focus(pilot, list_view)
    await pilot.press("ctrl+p")
    listing = await wait_for_actions(app)
    assert task.id in title_text(listing)
    palette = await open_popup(app, pilot, listing, "Message")
    guidance = "Keep this task's message after a different decision route."
    message = palette.query_one("#message", TextArea)
    await _focus_message_editor(app, pilot, palette)
    await enter_text(pilot, guidance)
    await wait_until(lambda: message.text == guidance, timeout=UI_WAIT_SECONDS)
    await pilot.press("escape")
    await wait_until(lambda: app.screen is listing, timeout=UI_WAIT_SECONDS)
    await pilot.press("escape")
    await wait_until(lambda: app.screen is home, timeout=UI_WAIT_SECONDS)
    return home, list_view, guidance


async def _close_palette_to_caller(
    app: DashboardApp,
    pilot: Pilot[None],
    caller: object,
    queue: CommandQueue,
) -> None:
    await pilot.press("escape")
    await wait_until(lambda: app.screen is caller, timeout=UI_WAIT_SECONDS)
    assert queue.pending() == []


async def test_contextual_message_draft_survives_back_and_action_change(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Message draft caller task")
    role_task = seed_task(connection, clock, title="Back menu message draft", mode=Mode.IMPLEMENT)
    queue = CommandQueue(connection, clock)
    for command in queue.pending():
        queue.mark_done(command.id)
    reader = StateReader(database, clock)
    app_instances: list[DashboardApp] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        app = app_instances[0]
        palette = palette_screen_for_app(
            reader,
            connection,
            project_dir,
            clock,
            request,
            drafts_from=app,
            task_routes_available=True,
        )
        await app.push_screen(palette, callback=app.palette_return_callback())

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue", "escalations"],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        app_instances.append(app)
        async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
            home, list_view, guidance = await _open_and_close_task_message_draft(
                app,
                pilot,
                task,
            )

            app.query_one("#task-browser-search", Input).value = task.title
            await wait_until(
                lambda: bool(app.query(f"#task-row-{task.id}")),
                timeout=UI_WAIT_SECONDS,
            )
            await select_home_task(app, task.id)
            await focus(pilot, list_view)
            await pilot.press("ctrl+p")
            listing = await wait_for_actions(app)
            message_palette = await open_popup(app, pilot, listing, "Message")
            await wait_until(
                lambda: (
                    message_palette.query_one("#message", TextArea).text == guidance
                    and app.focused is message_palette.query_one("#role", Select)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            assert cast("Select[str]", message_palette.query_one("#role", Select)).value == (
                Role.LEADER.value
            )
            assert queue.pending() == []
            await pilot.press("escape", "escape")
            await wait_until(lambda: app.screen is home, timeout=UI_WAIT_SECONDS)

            app.query_one("#task-browser-search", Input).value = role_task.title
            await wait_until(
                lambda: bool(app.query(f"#task-row-{role_task.id}")),
                timeout=UI_WAIT_SECONDS,
            )
            await _exercise_back_and_action_change_draft(app, pilot, home, role_task, queue)
            await leave_app(app)
    finally:
        reader.close()


async def _exercise_back_and_action_change_draft(
    app: DashboardApp,
    pilot: Pilot[None],
    home: object,
    task: Task,
    queue: CommandQueue,
) -> None:
    listing = await open_home_task_action_menu(app, pilot, task)
    palette = await open_popup(app, pilot, listing, "Message")
    role = cast("Select[str]", palette.query_one("#role", Select))
    await focus(pilot, role)
    role.value = Role.IMPLEMENTER.value
    await wait_until(
        lambda: role.value == Role.IMPLEMENTER.value,
        timeout=UI_WAIT_SECONDS,
    )
    message = palette.query_one("#message", TextArea)
    await focus(pilot, message)
    await _resize_blank_palette_text_area(app, pilot, palette, message, queue)
    assert role.value == Role.IMPLEMENTER.value
    guidance = "Keep the explicitly selected implementer message."
    await enter_text(pilot, guidance)
    await wait_until(lambda: message.text == guidance, timeout=UI_WAIT_SECONDS)
    assert queue.pending() == []

    await pilot.press("escape")
    await wait_until(lambda: app.screen is listing, timeout=UI_WAIT_SECONDS)
    await _exercise_submit_request_form_resize(app, pilot, listing, queue)
    await _close_palette_to_caller(app, pilot, listing, queue)
    await _close_palette_to_caller(app, pilot, home, queue)

    listing = await open_home_task_action_menu(app, pilot, task)
    palette = await open_popup(app, pilot, listing, "Message")
    message = palette.query_one("#message", TextArea)
    role = cast("Select[str]", palette.query_one("#role", Select))
    await wait_until(
        lambda: (
            message.text == guidance
            and role.value == Role.IMPLEMENTER.value
            and app.focused is role
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await _close_palette_to_caller(app, pilot, listing, queue)
    await _close_palette_to_caller(app, pilot, home, queue)


async def _exercise_submit_request_form_resize(
    app: DashboardApp,
    pilot: Pilot[None],
    listing: ActionsListScreen,
    queue: CommandQueue,
) -> None:
    palette = await open_popup(app, pilot, listing, "Submit task")
    request = palette.query_one("#request", TextArea)
    await wait_until(
        lambda: app.focused is request,
        timeout=UI_WAIT_SECONDS,
    )
    await _resize_blank_palette_text_area(app, pilot, palette, request, queue)


@pytest.mark.parametrize("size", [WIDE_HOME_SIZE, NARROW_TASK_SIZE])
async def test_empty_home_footer_actions_are_mouse_reachable_and_read_only(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader = StateReader(database, clock)
    queue = CommandQueue(connection, clock)
    for command in queue.pending():
        queue.mark_done(command.id)
    app_instances: list[DashboardApp] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        app = app_instances[0]
        palette = palette_screen_for_app(reader, connection, project_dir, clock, request)
        await app.push_screen(palette)

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue"],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        app_instances.append(app)
        async with app.run_test(size=size) as pilot:
            home = app.screen
            search = app.query_one("#task-browser-search", Input)
            search.value = "no matching task"
            await focus(pilot, search)
            detach = app.query_one("#focus-footer-detach", Button)
            await wait_until(lambda: detach.disabled, timeout=UI_WAIT_SECONDS)
            assert detach.disabled
            assert not app.query("#focus-footer-inspect")
            footer_buttons = [
                app.query_one(f"#{button_id}", Button)
                for button_id in ("focus-footer-actions", "focus-footer-help")
            ]
            await wait_until(
                lambda: all(
                    button.region.width > 0
                    and button.is_on_screen
                    and button.region.right <= size[0]
                    for button in footer_buttons
                ),
                timeout=UI_WAIT_SECONDS,
            )
            for button in footer_buttons:
                assert button.is_on_screen
                assert button.region.right <= size[0]
            await pilot.click("#focus-footer-actions")
            await wait_until(
                lambda: isinstance(app.screen, ActionsListScreen),
                timeout=UI_WAIT_SECONDS,
            )
            palette = cast("ActionsListScreen", app.screen)
            await wait_until(
                lambda: structure(palette) == _PROJECT_ONLY_ROWS, timeout=UI_WAIT_SECONDS
            )
            assert queue.pending() == []
            await pilot.press("escape")
            await wait_until(lambda: app.screen is home, timeout=UI_WAIT_SECONDS)
            assert search.value == "no matching task"
            assert app.focused is not None
            assert app.focused.id == "focus-footer-actions"

            assert queue.pending() == []
            await leave_app(app)
    finally:
        reader.close()


async def test_home_footer_detaches_the_input_selected_project_client_by_click_and_enter(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    tmux_server: TmuxServer,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    CommandQueue(connection, clock).append(Stop())
    tmux = Tmux(tmux_server.runner, socket=tmux_server.socket_name)
    project_session = exact_target(_PROJECT_SESSION_NAME)
    unrelated_session = exact_target(tmux_server.session)
    await tmux_server.run("new-session", "-d", "-s", _PROJECT_SESSION_NAME, "-x", "80", "-y", "24")
    await tmux_server.run(
        "set-environment",
        "-t",
        project_session,
        PROJECT_DIR_ENV_VAR,
        str(project_dir),
    )
    project_pane = (
        await tmux_server.run("list-panes", "-s", "-t", project_session, "-F", "#{pane_id}")
    ).stdout.strip()
    await tmux_server.run("set-option", "-g", "prefix", GLOBAL_TMUX_PREFIX)
    assert await tmux.current_prefix(project_session) == GLOBAL_TMUX_PREFIX
    await tmux.set_session_option(project_session, "prefix", _SESSION_TMUX_PREFIX)
    reader = StateReader(database, clock)

    try:
        prefix_hint, detach_project_client = await dashboard_tmux_binding(
            tmux, project_pane, project_dir, _PROJECT_SESSION_NAME
        )
        assert prefix_hint == tmux_key_label(_SESSION_TMUX_PREFIX)
        assert prefix_hint is not None
        assert detach_project_client is not None
        async with (
            attach_tmux_client(tmux_server, project_session) as first_project_client,
            attach_tmux_client(tmux_server, project_session) as second_project_client,
            attach_tmux_client(tmux_server, unrelated_session) as unrelated_process,
        ):
            first_project_tty = await attached_client_tty(
                tmux_server, project_session, first_project_client
            )
            second_project_tty = await attached_client_tty(
                tmux_server, project_session, second_project_client
            )
            unrelated_tty = await attached_client_tty(
                tmux_server, unrelated_session, unrelated_process
            )
            await _send_pane_input(
                tmux,
                session=project_session,
                pane=project_pane,
                client_process=first_project_client.process,
                expected_client_tty=first_project_tty,
                input_value=b"printf 'first-client-input\\n'\n",
                output_value=b"first-client-input",
            )
            await _send_pane_input(
                tmux,
                session=project_session,
                pane=project_pane,
                client_process=unrelated_process.process,
                expected_client_tty=first_project_tty,
                input_value=b"printf 'unrelated-input\\n'\n",
                output_value=b"unrelated-input",
            )
            app = build_dashboard_app(
                reader,
                project_dir,
                widget_names=["queue"],
                tmux_detach_hint=prefix_hint,
                detach_tmux_client=detach_project_client,
                clock=clock,
            )
            async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
                detach = app.query_one("#focus-footer-detach", Button)
                assert prefix_hint in plain_text(detach.label)
                assert not detach.disabled
                assert (
                    await tmux.client_for_pane(project_session, project_pane) == first_project_tty
                )

                await pilot.click(detach)

                await wait_until(
                    lambda: _tmux_clients_are(tmux, project_session, [second_project_tty]),
                    timeout=UI_WAIT_SECONDS,
                )
                await wait_until(lambda: not detach.has_class("-active"), timeout=UI_WAIT_SECONDS)
                assert await tmux.target_exists(project_session)
                assert (
                    await tmux.client_for_pane(project_session, project_pane) == second_project_tty
                )
                assert await _tmux_clients_are(tmux, unrelated_session, [unrelated_tty])

                await _send_pane_input(
                    tmux,
                    session=project_session,
                    pane=project_pane,
                    client_process=second_project_client.process,
                    expected_client_tty=second_project_tty,
                    input_value=b"printf 'second-client-input\\n'\n",
                    output_value=b"second-client-input",
                )
                detach.focus()
                assert app.focused is detach
                await pilot.press("enter")

                await wait_until(
                    lambda: _tmux_clients_are(tmux, project_session, []),
                    timeout=UI_WAIT_SECONDS,
                )
                assert await _tmux_clients_are(tmux, project_session, [])
                assert await tmux.target_exists(project_session)
                assert await _tmux_clients_are(tmux, unrelated_session, [unrelated_tty])
    finally:
        reader.close()


async def _tmux_clients_are(tmux: Tmux, target: str, expected: list[str]) -> bool:
    return await tmux.list_clients(target, _TMUX_CLIENT_TTY_FORMAT) == expected


async def _send_pane_input(
    tmux: Tmux,
    *,
    session: str,
    pane: str,
    client_process: SpawnedTerminalProcess,
    expected_client_tty: str,
    input_value: bytes,
    output_value: bytes,
) -> None:
    client_process.write_input(input_value)
    await wait_until(
        lambda: output_value in client_process.output,
        timeout=UI_WAIT_SECONDS,
    )
    assert await tmux.client_for_pane(session, pane) == expected_client_tty


async def test_compact_task_evidence_fold_opens_and_returns_to_home_selection(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    settings = load_settings(project_dir)
    task = seed_task(connection, clock, title="Compact contextual view")
    queue = CommandQueue(connection, clock)
    for command in queue.pending():
        queue.mark_done(command.id)
    reader = StateReader(database, clock)
    app_instances: list[DashboardApp] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        app = app_instances[0]
        palette = palette_screen_for_app(
            reader,
            connection,
            project_dir,
            clock,
            request,
            drafts_from=app,
            task_routes_available=True,
        )

        await app.push_screen(palette, callback=app.palette_return_callback())

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=list(settings.dashboard.widgets),
            open_palette_context=open_palette_context,
            clock=clock,
            settings=settings,
        )
        app_instances.append(app)
        async with app.run_test(size=COMPACT_HOME_SIZE) as pilot:
            home = cast("Widget", app.screen)
            list_view = app.query_one("#task-browser-list", ListView)
            await wait_until(
                lambda: bool(app.query(f"#task-row-{task.id}")),
                timeout=UI_WAIT_SECONDS,
            )
            await select_home_task(app, task.id)
            evidence_panel = app.query_one("#task-detail-panel", TaskDetailPanel)
            await choose_inspector_details_entry(pilot, TASK_VIEW_EVIDENCE)
            await wait_until(
                lambda: TASK_VIEW_EVIDENCE in evidence_panel.open_views,
                timeout=UI_WAIT_SECONDS,
            )
            assert task.id in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
            assert app.screen is home
            assert queue.pending() == []
            await pilot.press("escape", "escape")
            await wait_until(
                lambda: (
                    app.screen is home
                    and task.id
                    not in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
                ),
                timeout=UI_WAIT_SECONDS,
            )
            assert app.query_one("#task-browser-search", Input).value == ""
            assert list_view.index is None
            assert queue.pending() == []
            await leave_app(app)
    finally:
        reader.close()
