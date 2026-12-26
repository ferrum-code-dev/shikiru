from __future__ import annotations

import re
from functools import partial
from html import unescape
from typing import TYPE_CHECKING, cast

import pytest
from textual.containers import VerticalScroll
from textual.widgets import (
    Button,
    Input,
    Label,
    ListView,
    Select,
    Static,
    TextArea,
)

import shikiru.agents.registry as registry_module
from shikiru.agents.contracts import Rung
from shikiru.config.loader import load_settings
from shikiru.dashboard.actions_list import ActionsListScreen
from shikiru.dashboard.contract import (
    WIDGET_ENTRY_POINT_GROUP,
    PaletteRequest,
)
from shikiru.dashboard.help_keys import HelpAvailability, HelpTab, help_groups
from shikiru.dashboard.palette import PaletteScreen
from shikiru.domain.commands import Stop
from shikiru.domain.quota_scopes import agent_scope
from shikiru.domain.steps import first_step
from shikiru.domain.tasks import Hold, Mode, Role, Task
from shikiru.operator.commands import OperatorCommands
from shikiru.operator.queries import OperatorQueries
from shikiru.store.commands import CommandQueue
from shikiru.store.reader import StateReader
from shikiru.store.runs import RunStore
from shikiru.store.tasks import TaskStore
from tests.support.actions import (
    assert_role_focus_and_tab_order,
    open_row,
    structure,
    title_text,
)
from tests.support.cells import rendered_select_label
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import (
    StubServices,
    focus,
)
from tests.support.entry_points import FakeDistribution
from tests.support.store import seed_task
from tests.support.waiting import (
    ACTION_CONFIRMATION_SECONDS,
    UI_WAIT_SECONDS,
    leave_app,
    wait_until,
)

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot
    from textual.widget import Widget

    from shikiru.clock import Clock
    from shikiru.config.settings import Settings
    from shikiru.dashboard.app import (
        DashboardApp,
    )
    from shikiru.dashboard.contract import (
        WidgetContext,
    )
    from shikiru.store.database import Database
    from tests.support.store import Connection
from tests.integration.dashboard_app_support import (
    COMPACT_HOME_SIZE,
    GLOBAL_TMUX_PREFIX,
    PALETTE_APPROVED_SHORT_WIDE_SIZE,
    TEST_START,
    TINY_HOME_SIZE,
    WIDE_HOME_SIZE,
    assert_popup_close_reachable,
    build_dashboard_app,
    exported_screen_text,
    open_home_task_action_menu,
    open_popup,
    palette_screen_for_app,
    rendered_text,
    select_home_task,
    unexpected_pane_selection,
    wait_for_actions,
)

_EXTERNAL_WIDGET_NAME = "outside-widget"


_LATER_EXTERNAL_WIDGET_NAME = "later-widget"


_ROLE_DROPDOWN_DASHBOARD_SIZE = (135, 47)


_HEADER_AND_COUNT_ANCHORS = ("SHIKIRU", "Tasks")


_HEADER_ANCHORS = ("SHIKIRU",)


_HELP_HINT_AND_BLANK_ROWS = 2


_HELP_GESTURE_KEY = "key"


_HELP_GESTURE_FOOTER = "footer"


_TIMELINE_REFRESH_SECONDS = 1


class _ExternalWidget:
    name = _EXTERNAL_WIDGET_NAME

    def create(self, context: WidgetContext) -> Widget:
        result_rows = tuple(
            entry.result
            for entry in context.views.command_history().entries
            if entry.result is not None
        )
        return Static("\n".join(result_rows), id="external-widget-panel", markup=False)


class _ExternalEntryPoint:
    name = _EXTERNAL_WIDGET_NAME
    dist = FakeDistribution("test-extension")

    def load(self) -> type[_ExternalWidget]:
        return _ExternalWidget


class _LaterExternalWidget:
    name = _LATER_EXTERNAL_WIDGET_NAME

    def create(self, context: WidgetContext) -> Widget:
        del context
        return Static(id="later-external-widget-panel")


class _LaterExternalEntryPoint:
    name = _LATER_EXTERNAL_WIDGET_NAME
    dist = FakeDistribution("later-test-extension")

    def load(self) -> type[_LaterExternalWidget]:
        return _LaterExternalWidget


def _rendered_visible_home_origins(
    app: DashboardApp, anchors: tuple[str, ...]
) -> dict[str, tuple[float, float]]:
    elements: list[tuple[str, float, float]] = []
    for attributes, content in re.findall(
        r"<text\b([^>]*)>(.*?)</text>", app.export_screenshot(), re.DOTALL
    ):
        label = unescape(content).replace("\xa0", " ").strip()
        x = re.search(r'\bx="([^"]+)"', attributes)
        y = re.search(r'\by="([^"]+)"', attributes)
        if label and x is not None and y is not None:
            elements.append((label, float(x.group(1)), float(y.group(1))))

    origins: dict[str, tuple[float, float]] = {}
    for anchor in anchors:
        origin = next(((x, y) for text, x, y in elements if text == anchor), None)
        assert origin is not None, f"{anchor} is not rendered"
        origins[anchor] = origin
    return origins


def _settings_without_animations(project_dir: Path) -> Settings:
    settings = load_settings(project_dir)
    dashboard = settings.dashboard.model_copy(
        update={
            "animations": False,
            "timeline_refresh_seconds": _TIMELINE_REFRESH_SECONDS,
        }
    )
    return settings.model_copy(update={"dashboard": dashboard})


async def test_palette_resume_is_safe_when_home_has_no_task_detail(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader = StateReader(database, clock)
    active_apps: list[DashboardApp] = []

    async def open_palette(action: str) -> None:
        app = active_apps[0]
        await app.push_screen(
            palette_screen_for_app(
                reader,
                connection,
                project_dir,
                clock,
                PaletteRequest(action=action),
            ),
            callback=lambda _: app.refresh_task_detail_after_resume(),
        )

    try:
        app = build_dashboard_app(
            reader, project_dir, widget_names=["usage"], open_palette=open_palette, clock=clock
        )
        active_apps.append(app)
        async with app.run_test(size=(100, 34)) as pilot:
            home_screen = app.screen
            app.refresh_task_detail_after_resume()
            await pilot.press("ctrl+p")
            await wait_until(
                lambda: isinstance(app.screen, ActionsListScreen), timeout=UI_WAIT_SECONDS
            )
            await pilot.press("escape")
            await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)
            app.refresh_task_detail_after_resume()
            await leave_app(app)
    finally:
        reader.close()


def _active_help_tabs_are(screen: Widget, expected: list[str]) -> bool:
    labels = screen.query(".help-tab.-active").results(Static)
    return [str(label.content) for label in labels] == expected


def _frame_is_laid_out(frame: Widget) -> bool:
    width = frame.styles.width
    height = frame.styles.height
    return (
        frame.has_class("stable")
        and width is not None
        and height is not None
        and frame.region.size == (width.cells, height.cells)
    )


async def _assert_help_frame_keeps_its_size_across_sections(
    app: DashboardApp, pilot: Pilot[None], size: tuple[int, int]
) -> None:
    screen = app.screen
    frame = screen.query_one("#workspace-help-frame")
    body = screen.query_one("#workspace-help-scroll", VerticalScroll)
    hint = screen.query_one("#workspace-help-hint")
    await wait_until(lambda: _frame_is_laid_out(frame), timeout=UI_WAIT_SECONDS)
    region = frame.region
    scrolls = body.max_scroll_y > 0
    assert body.region.y - hint.region.y == _HELP_HINT_AND_BLANK_ROWS
    assert region.height <= size[1]

    for key, tab in (
        ("right", HelpTab.TASK),
        ("right", HelpTab.ESCALATIONS),
        ("left", HelpTab.TASK),
    ):
        await pilot.press(key)
        await wait_until(
            partial(_active_help_tabs_are, screen, [tab.value]), timeout=UI_WAIT_SECONDS
        )
        await pilot.wait_for_scheduled_animations()
        await wait_until(
            lambda: frame.has_class("stable") and frame.region == region, timeout=UI_WAIT_SECONDS
        )
        assert (body.max_scroll_y > 0) is scrolls


async def _open_home_help(app: DashboardApp, pilot: Pilot[None], gesture: str) -> None:
    if gesture == _HELP_GESTURE_KEY:
        await pilot.press("?")
    elif gesture == _HELP_GESTURE_FOOTER:
        await pilot.click("#focus-footer-help")
    await wait_until(
        lambda: bool(app.screen.query("#workspace-help-close")),
        timeout=UI_WAIT_SECONDS,
    )


@pytest.mark.parametrize(
    "case",
    [
        (WIDE_HOME_SIZE, _HELP_GESTURE_KEY, _HEADER_AND_COUNT_ANCHORS),
        (COMPACT_HOME_SIZE, _HELP_GESTURE_FOOTER, _HEADER_ANCHORS),
        (TINY_HOME_SIZE, _HELP_GESTURE_KEY, _HEADER_ANCHORS),
    ],
)
async def test_home_help_opens_by_key_or_mouse_and_closing_leaves_home_unchanged(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[tuple[int, int], str, tuple[str, ...]],
) -> None:
    size, gesture, anchors = case
    monkeypatch.setenv("NO_COLOR", "1")
    for prefix, listed in ((GLOBAL_TMUX_PREFIX, True), (None, False)):
        groups = help_groups(HelpTab.HOME, HelpAvailability(True, True, prefix))
        keys = {row.keys for group in groups for row in group.rows}
        assert (f"{GLOBAL_TMUX_PREFIX} Space" in keys) is listed
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Popup underlay task")
    app = build_dashboard_app(
        reader,
        project_dir,
        widget_names=["header", "queue", "usage", "resources"],
        services=StubServices(engine_running=False),
        clock=clock,
        settings=_settings_without_animations(project_dir),
    )
    popup = {
        "close_selector": "#workspace-help-close",
        "frame_selector": "#workspace-help-frame",
        "body_selector": "#workspace-help-scroll",
    }
    async with app.run_test(size=size) as pilot:
        home = app.screen
        await wait_until(
            lambda: bool(app.query(f"#task-row-{task.id}")),
            timeout=UI_WAIT_SECONDS,
        )
        await select_home_task(app, task.id)
        root = app.query_one("#focus-root", VerticalScroll)
        task_list = app.query_one("#task-browser-list", ListView)
        if gesture == _HELP_GESTURE_FOOTER:
            await focus(pilot, app.query_one("#focus-footer-help", Button))
        before = (root.scroll_y, task_list.index, _rendered_visible_home_origins(app, anchors))

        await _open_home_help(app, pilot, gesture)
        help_screen = app.screen
        focus_on_home = home.focused
        await assert_popup_close_reachable(help_screen, **popup)
        await _assert_help_frame_keeps_its_size_across_sections(app, pilot, size)
        if size == TINY_HOME_SIZE:
            frame = help_screen.query_one("#workspace-help-frame")
            await pilot.resize_terminal(*WIDE_HOME_SIZE)
            await wait_until(
                lambda: app.size == WIDE_HOME_SIZE and frame.region.height > TINY_HOME_SIZE[1],
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.resize_terminal(*TINY_HOME_SIZE)
            await wait_until(lambda: app.size == TINY_HOME_SIZE, timeout=UI_WAIT_SECONDS)
            await assert_popup_close_reachable(help_screen, **popup)

        if gesture == _HELP_GESTURE_KEY:
            await pilot.press("escape")
        else:
            assert await pilot.click("#workspace-help-close")
        await wait_until(lambda: app.screen is home, timeout=UI_WAIT_SECONDS)
        await wait_until(
            lambda: _rendered_visible_home_origins(app, anchors) == before[2],
            timeout=UI_WAIT_SECONDS,
        )
        assert (root.scroll_y, task_list.index) == before[:2]
        assert home.focused is focus_on_home

        await pilot.press("?")
        await wait_until(
            lambda: bool(app.screen.query("#workspace-help-close")),
            timeout=UI_WAIT_SECONDS,
        )
        await pilot.press("escape")
        await wait_until(lambda: app.screen is home, timeout=UI_WAIT_SECONDS)


@pytest.mark.parametrize("size", [WIDE_HOME_SIZE, COMPACT_HOME_SIZE])
async def test_dashboard_terminal_palette_event_keeps_home_mounted_under_actions(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Mounted palette route")
    queued_before = CommandQueue(connection, clock).pending()
    reader = StateReader(database, clock)
    app_instances: list[DashboardApp] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        app = app_instances[0]
        await app.push_screen(
            palette_screen_for_app(
                reader,
                connection,
                project_dir,
                clock,
                request,
                drafts_from=app,
                task_routes_available=True,
            )
        )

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
            await wait_until(
                lambda: bool(home.query(f"#task-row-{task.id}")),
                timeout=UI_WAIT_SECONDS,
            )
            await select_home_task(app, task.id)
            search = home.query_one("#task-browser-search", Input)
            await focus(pilot, search)

            await pilot.press("f12")
            palette = await wait_for_actions(app)
            home_row = home.query_one(f"#task-row-{task.id}")
            assert home.is_mounted
            assert home_row.visible
            assert home_row.region.width > 0
            assert task.id in title_text(palette)
            screenshot_text = exported_screen_text(app)
            if size == WIDE_HOME_SIZE:
                assert task.title in screenshot_text
            else:
                detach = home.query_one("#focus-footer-detach", Button)
                assert detach.disabled
                assert detach.region.width > 0
                assert detach.region.right <= size[0]
                assert detach.region.bottom <= size[1]
            assert "Actions" in screenshot_text
            await pilot.press("escape")
            await wait_until(
                lambda: app.screen is home and home.is_mounted,
                timeout=UI_WAIT_SECONDS,
            )
            assert app.focused is search
            assert task.id in rendered_text(home.query_one("#task-detail-identity", Static))
            assert CommandQueue(connection, clock).pending() == queued_before
            await leave_app(app)
    finally:
        reader.close()


async def _open_extensions_palette(app: DashboardApp, pilot: Pilot[None]) -> ActionsListScreen:
    await pilot.press("ctrl+p")
    return await wait_for_actions(app)


async def _assert_task_palette_lists_extensions(
    app: DashboardApp,
    pilot: Pilot[None],
    *,
    owner: DashboardApp,
    reader: StateReader,
    connection: Connection,
    project_dir: Path,
    clock: Clock,
) -> None:
    task = seed_task(connection, clock, title="Extension task")
    await app.push_screen(
        palette_screen_for_app(
            reader,
            connection,
            project_dir,
            clock,
            PaletteRequest(task_id=task.id),
            extensions=owner.extension_entries(),
        )
    )
    palette = await wait_for_actions(app)
    await wait_until(lambda: "# Extensions" in structure(palette), timeout=UI_WAIT_SECONDS)
    assert "# Task" in structure(palette)
    await pilot.press("escape")


async def test_dashboard_palette_lists_and_opens_external_widgets_under_extensions(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = FakeClock(TEST_START)
    queue = CommandQueue(connection, clock)
    command = queue.append(Stop())
    queue.mark_done(command.id, {"stopping": True})
    entry_points = registry_module.entry_points

    def entry_points_with_extension(*, group: str) -> list[object]:
        registered = entry_points(group=group)
        if group == WIDGET_ENTRY_POINT_GROUP:
            return [*registered, _ExternalEntryPoint(), _LaterExternalEntryPoint()]
        return list(registered)

    monkeypatch.setattr(registry_module, "entry_points", entry_points_with_extension)
    project_dir = write_minimal_project(tmp_path)
    reader = StateReader(database, clock)
    apps: list[DashboardApp] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        palette = palette_screen_for_app(
            reader,
            connection,
            project_dir,
            clock,
            request,
            extensions=apps[0].extension_entries(),
        )
        await apps[0].push_screen(palette, callback=apps[0].palette_return_callback())

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["usage", _LATER_EXTERNAL_WIDGET_NAME, _EXTERNAL_WIDGET_NAME],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        apps.append(app)
        async with app.run_test(size=(72, 30)) as pilot:
            workspace_screen = app.screen
            palette = await _open_extensions_palette(app, pilot)
            rows = structure(palette)
            assert rows[rows.index("# Extensions") + 1 : -4] == ["Later-widget", "Outside-widget"]
            await open_row(pilot, palette, "Later-widget")
            await wait_until(
                lambda: bool(app.screen.query("#later-external-widget-panel")),
                timeout=UI_WAIT_SECONDS,
            )
            later_panel = app.screen.query_one("#later-external-widget-panel", Static)
            assert later_panel.region.width > 0
            await pilot.press("escape")
            await wait_until(lambda: app.screen is workspace_screen, timeout=UI_WAIT_SECONDS)

            palette = await _open_extensions_palette(app, pilot)
            await open_row(pilot, palette, "Outside-widget")
            await wait_until(
                lambda: bool(app.screen.query("#external-widget-panel")),
                timeout=UI_WAIT_SECONDS,
            )
            extension_panel = app.screen.query_one("#external-widget-panel", Static)
            await wait_until(lambda: extension_panel.region.width > 0, timeout=UI_WAIT_SECONDS)
            assert rendered_text(extension_panel) == '{"stopping": true}'
            await pilot.press("escape")
            await wait_until(lambda: app.screen is workspace_screen, timeout=UI_WAIT_SECONDS)

            await _assert_task_palette_lists_extensions(
                app,
                pilot,
                owner=apps[0],
                reader=reader,
                connection=connection,
                project_dir=project_dir,
                clock=clock,
            )
            await wait_until(lambda: app.screen is workspace_screen, timeout=UI_WAIT_SECONDS)

            await pilot.press("?")
            await wait_until(
                lambda: (
                    app.screen is not workspace_screen
                    and app.screen.query_one("#workspace-help-copy", Static).region.height > 0
                ),
                timeout=UI_WAIT_SECONDS,
            )
            assert await pilot.click("#workspace-help-close")
            await wait_until(lambda: app.screen is workspace_screen, timeout=UI_WAIT_SECONDS)
            await leave_app(app)
    finally:
        reader.close()


def _seed_mounted_role_focus_tasks(connection: Connection, clock: Clock) -> tuple[Task, Task]:
    task = seed_task(connection, clock, title="Home contextual action", mode=Mode.IMPLEMENT)
    tasks = TaskStore(connection, clock)
    tasks.set_slot(task.id, 0)
    tasks.apply_transition(task.id, first_step(task))
    runs = RunStore(connection, clock)
    panes = {Role.LEADER: "%7", Role.IMPLEMENTER: "%8"}
    for role, pane_id in panes.items():
        run = runs.start(task.id, role, Rung("codex", "gpt-6-luna", "high"))
        runs.set_session(run.id, pane_id, "codex --resume")
    tasks.set_panes(task.id, panes)
    owned_task = seed_task(connection, clock, title="Owned contextual action")
    owned_run = runs.start(owned_task.id, Role.LEADER, Rung("codex", "gpt-6-luna", "high"))
    runs.set_session(owned_run.id, "%9", "codex --resume")
    runs.mark_taken_over(owned_run.id)
    owned_implementer_run = runs.start(
        owned_task.id, Role.IMPLEMENTER, Rung("codex", "gpt-6-luna", "high")
    )
    runs.set_session(owned_implementer_run.id, "%10", "codex --resume")
    runs.mark_taken_over(owned_implementer_run.id)
    tasks.set_panes(owned_task.id, {Role.LEADER: "%9", Role.IMPLEMENTER: "%10"})
    tasks.set_holds(owned_task.id, frozenset({Hold.PAUSED}))
    return task, owned_task


async def test_mounted_role_action_popups_focus_role_and_keep_tab_order(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task, owned_task = _seed_mounted_role_focus_tasks(connection, clock)
    reader = StateReader(database, clock)
    queue = CommandQueue(connection, clock)
    pending_before = queue.pending()
    apps: list[DashboardApp] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        palette = palette_screen_for_app(reader, connection, project_dir, clock, request)
        await apps[0].push_screen(palette)

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue"],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        apps.append(app)
        async with app.run_test(size=_ROLE_DROPDOWN_DASHBOARD_SIZE) as pilot:
            home_screen = app.screen
            listing = await open_home_task_action_menu(app, pilot, task)
            message = await open_popup(app, pilot, listing, "Message")
            await assert_role_focus_and_tab_order(
                app,
                pilot,
                message,
                message.query_one("#message", TextArea),
            )
            await pilot.press("escape")
            await wait_until(lambda: app.screen is listing, timeout=UI_WAIT_SECONDS)

            palette = await open_popup(app, pilot, listing, "Take over")
            role = cast("Select[str]", palette.query_one("#role", Select))
            role_label = palette.query_one("#field-role Label", Label)
            await wait_until(
                lambda: rendered_select_label(role) == "Implementer",
                timeout=UI_WAIT_SECONDS,
            )
            assert role.region.y == role_label.region.y
            await assert_role_focus_and_tab_order(
                app,
                pilot,
                palette,
                palette.query_one("#palette-submit", Button),
            )
            await wait_until(
                lambda: role.value == Role.LEADER.value and rendered_select_label(role) == "Leader",
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.resize_terminal(*PALETTE_APPROVED_SHORT_WIDE_SIZE)
            await wait_until(
                lambda: (
                    palette.size.width == PALETTE_APPROVED_SHORT_WIDE_SIZE[0]
                    and palette.size.height == PALETTE_APPROVED_SHORT_WIDE_SIZE[1]
                    and rendered_select_label(role) == "Leader"
                    and role.region.y == role_label.region.y
                ),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.press("escape")
            await wait_until(lambda: app.screen is listing, timeout=UI_WAIT_SECONDS)
            await pilot.press("escape")
            await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)

            listing = await open_home_task_action_menu(app, pilot, owned_task)
            hand_back = await open_popup(app, pilot, listing, "Hand back")
            await assert_role_focus_and_tab_order(
                app,
                pilot,
                hand_back,
                hand_back.query_one("#palette-submit", Button),
            )
            assert queue.pending() == pending_before
            await leave_app(app)
    finally:
        reader.close()


async def test_ctrl_p_pushes_the_shared_operator_palette(
    connection: Connection, database: Database, tmp_path: Path
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader = StateReader(database, FakeClock(TEST_START))
    settings = load_settings(project_dir)
    queue = CommandQueue(connection, clock)
    commands = OperatorCommands(queue, clock, engine_up=lambda: True)
    queries = OperatorQueries(
        reader,
        project=settings.project.name,
        project_root=project_dir,
        engine_up=lambda: False,
        max_parallel=settings.orchestration.max_parallel,
        pr_check_max_attempts=settings.orchestration.pr_check_max_attempts,
        clock=clock,
        settings=settings,
        quota_scope_of=agent_scope,
    )
    opened: list[str] = []
    app_instance: DashboardApp | None = None

    async def open_palette(action: str) -> None:
        opened.append(action)
        if app_instance is None:
            message = "dashboard app has not been initialized"
            raise RuntimeError(message)
        await app_instance.push_screen(
            PaletteScreen(
                commands,
                queries,
                unexpected_pane_selection,
                action_confirmation_seconds=ACTION_CONFIRMATION_SECONDS,
                on_change=reader.watch,
                initial_context=PaletteRequest(action="submit"),
            )
        )

    try:
        app_instance = build_dashboard_app(
            reader,
            project_dir,
            widget_names=[],
            open_palette=open_palette,
            clock=FakeClock(TEST_START),
        )
        async with app_instance.run_test(size=(72, 32)) as pilot:
            await pilot.press("ctrl+p")
            await wait_until(
                lambda: isinstance(app_instance.screen, PaletteScreen) and opened == [""],
                timeout=UI_WAIT_SECONDS,
            )
            palette = cast("PaletteScreen", app_instance.screen)
            palette.query_one("#request", TextArea).text = "keep the dashboard available"
            await pilot.click("#palette-submit")
            await wait_until(clock.has_pending_sleep, timeout=UI_WAIT_SECONDS)
            queued = queue.pending()
            assert len(queued) == 1

            await pilot.press("escape")
            await wait_until(
                lambda: not isinstance(app_instance.screen, PaletteScreen), timeout=UI_WAIT_SECONDS
            )
            await pilot.press("ctrl+p")
            await wait_until(
                lambda: isinstance(app_instance.screen, PaletteScreen) and opened == ["", ""],
                timeout=UI_WAIT_SECONDS,
            )
            queue.mark_done(queued[0].id, {"task_id": "T-2"})
            clock.advance(0.25)
            await leave_app(app_instance)
    finally:
        reader.close()


async def test_ctrl_p_carries_the_selected_browser_task(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Selected browser task")
    reader = StateReader(database, clock)
    opened: list[PaletteRequest] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        opened.append(request)

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue"],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        async with app.run_test(size=(72, 32)) as pilot:
            identity = app.query_one("#task-detail-identity", Static)
            await wait_until(lambda: task.id in rendered_text(identity), timeout=UI_WAIT_SECONDS)
            await pilot.press("ctrl+p")
            await wait_until(lambda: len(opened) == 1, timeout=UI_WAIT_SECONDS)
            assert opened[0].task_id == task.id
    finally:
        reader.close()
