from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from rich.cells import cell_len
from textual.containers import Grid, Horizontal, VerticalScroll
from textual.widgets import (
    Button,
    Input,
    ListItem,
    ListView,
    Static,
)

from shikiru.dashboard.detail import (
    TASK_DETAIL_AGENT_LIST,
    TASK_DETAIL_SESSIONS,
    TASK_VIEW_AGENT,
    TASK_VIEW_USAGE,
    TaskDetailPanel,
    TaskDetailScreen,
)
from shikiru.dashboard.timeline_filter import TimelineFilterBar
from shikiru.domain.commands import Stop
from shikiru.domain.steps import Step, Transition
from shikiru.domain.tasks import Hold, Mode, Status, Task
from shikiru.store.commands import CommandQueue
from shikiru.store.reader import StateReader
from shikiru.store.tasks import TaskStore
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import (
    choose_details_entry,
    choose_inspector_details_entry,
    focus,
    focus_inspector_details,
)
from tests.support.render import plain_text
from tests.support.store import seed_task
from tests.support.waiting import (
    UI_WAIT_SECONDS,
    wait_until,
)

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot

    from shikiru.clock import Clock
    from shikiru.dashboard.app import (
        DashboardApp,
    )
    from shikiru.dashboard.contract import (
        PaletteRequest,
    )
    from shikiru.store.database import Database
    from tests.support.store import Connection
from tests.integration.dashboard_app_support import (
    COMPACT_HOME_SIZE,
    MEASURED_HOME_SIZE,
    NARROW_TASK_SIZE,
    SHORT_HOME_SIZE,
    TEST_START,
    TINY_HOME_SIZE,
    WIDE_HOME_SIZE,
    WIDE_SHORT_HOME_SIZE,
    build_dashboard_app,
    rendered_text,
    rendered_widget_lines,
)

_STACKED_INSPECTOR_HOME_SIZE = (64, 24)


_SPLIT_BOUNDARY_HOME_SIZE = (73, 24)


_STACKED_UPPER_BOUNDARY_HOME_SIZE = (72, 24)


_STACKED_LOWER_BOUNDARY_HOME_SIZE = (54, 24)


_LIST_ONLY_BOUNDARY_HOME_SIZE = (53, 24)


_COMPACT_SHORT_WIDE_HOME_SIZE = (48, 14)


def _seed_paused_escalated_task(connection: Connection, clock: Clock) -> str:
    task = seed_task(connection, clock, title="Paused dashboard task", mode=Mode.IMPLEMENT)
    tasks = TaskStore(connection, clock)
    tasks.apply_transition(
        task.id,
        Transition.stay(task, step=None, status=Status.ESCALATED),
    )
    tasks.set_holds(task.id, frozenset({Hold.PAUSED}))
    return task.id


@pytest.mark.parametrize("size", [COMPACT_HOME_SIZE, TINY_HOME_SIZE])
async def test_narrow_home_keeps_keyboard_routes_reachable(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    width, height = size
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader = StateReader(database, clock)
    task = seed_task(connection, clock, title="Task120 native Home task")
    queue = CommandQueue(connection, clock)
    for submitted in queue.pending():
        queue.mark_done(submitted.id, {"task_id": task.id})
    for _ in range(3):
        queue.append(Stop())

    try:
        app = build_dashboard_app(
            reader, project_dir, widget_names=["header", "queue"], clock=clock
        )
        async with app.run_test(size=size) as pilot:
            status = app.query_one("#workspace-command-status", Button)
            footer = app.query_one("#focus-footer", Grid)
            await wait_until(
                lambda: (
                    footer.display is (height >= 9)
                    and footer.region.right <= width
                    and (
                        not status.is_on_screen
                        if height < 9
                        else status.is_on_screen and status.region.bottom <= height
                    )
                ),
                timeout=UI_WAIT_SECONDS,
            )
            assert footer.display is (height >= 9)
            assert not status.is_on_screen if height < 9 else status.region.bottom <= height
            assert footer.region.right <= width
            home_screen = app.screen
            if height >= 9:
                assert status.display
                await pilot.click(status)
                await wait_until(lambda: app.screen is not home_screen, timeout=UI_WAIT_SECONDS)
                history_screen = app.screen
                history_copy = history_screen.query_one("#command-history-copy", Static)
                await wait_until(
                    lambda: "#4 · Pending" in rendered_text(history_copy), timeout=UI_WAIT_SECONDS
                )
                page = cast("Static", history_screen.query_one("#command-history-page"))
                frame = history_screen.query_one("#command-history-frame")
                if page.display:
                    await wait_until(
                        lambda: (
                            page.is_on_screen and frame.content_region.contains_region(page.region)
                        ),
                        timeout=UI_WAIT_SECONDS,
                    )
                await pilot.press("escape")
                await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)
            else:
                assert not status.is_on_screen
    finally:
        reader.close()


async def _assert_home_resize_matrix(
    app: DashboardApp,
    pilot: Pilot[None],
    task: Task,
) -> None:
    identity = app.query_one("#task-detail-identity", Static)
    await wait_until(lambda: task.title in rendered_text(identity), timeout=UI_WAIT_SECONDS)
    home_layout = app.query_one("#focus-main", Horizontal)
    queue_panel = app.query_one("#queue")
    detail_panel = app.query_one("#task-detail-panel")
    assert queue_panel.region.right <= detail_panel.region.x
    assert detail_panel.region.width > 0

    search = app.query_one("#task-browser-search", Input)
    await pilot.press("/")
    search.value = task.id
    await focus(pilot, search)
    list_view = app.query_one("#task-browser-list", ListView)
    await wait_until(
        lambda: (
            task.title in rendered_text(identity)
            and f"task-row-{task.id}" in {item.id for item in list_view.children}
        ),
        timeout=UI_WAIT_SECONDS,
    )
    assert list_view.index == 0
    row_text = rendered_text(list_view.children[0].query_one(Static))
    assert task.id in row_text
    assert task.title in row_text

    for width, height in (
        MEASURED_HOME_SIZE,
        WIDE_SHORT_HOME_SIZE,
        _SPLIT_BOUNDARY_HOME_SIZE,
        _STACKED_UPPER_BOUNDARY_HOME_SIZE,
        _STACKED_INSPECTOR_HOME_SIZE,
        _STACKED_LOWER_BOUNDARY_HOME_SIZE,
        _LIST_ONLY_BOUNDARY_HOME_SIZE,
        COMPACT_HOME_SIZE,
        SHORT_HOME_SIZE,
        NARROW_TASK_SIZE,
        _COMPACT_SHORT_WIDE_HOME_SIZE,
        TINY_HOME_SIZE,
    ):
        await pilot.resize_terminal(width, height)
        await wait_until(
            lambda size=(width, height): app.size == size and home_layout.region.width <= size[0],
            timeout=UI_WAIT_SECONDS,
        )
        assert app.focused is search
        assert search.value == task.id
        assert task.title in rendered_text(identity)
        assert home_layout.region.width <= width
        should_show_inspector = True
        assert detail_panel.display is should_show_inspector
        if width >= 73:
            assert queue_panel.region.right <= detail_panel.region.x
        elif should_show_inspector:
            assert detail_panel.region.x == queue_panel.region.x
            assert detail_panel.region.y >= queue_panel.region.bottom, (
                width,
                home_layout.classes,
                home_layout.styles.layout,
                queue_panel.region,
                detail_panel.region,
            )
        _assert_home_navigation_fits(app, width, height)
        if (width, height) == COMPACT_HOME_SIZE:
            selected_item = app.query_one(f"#task-row-{task.id}", ListItem)
            assert selected_item.region.height <= list_view.scrollable_content_region.height
            assert selected_item.region.y >= home_layout.region.y
            assert selected_item.region.bottom <= home_layout.region.bottom


async def _assert_tiny_home_task_routes(
    app: DashboardApp,
    pilot: Pilot[None],
    task: Task,
    palette_requests: list[PaletteRequest],
) -> None:
    home_screen = app.screen
    root = app.query_one("#focus-root", VerticalScroll)
    list_view = app.query_one("#task-browser-list", ListView)
    selected_item = app.query_one(f"#task-row-{task.id}", ListItem)
    await focus(pilot, list_view)
    await wait_until(
        lambda: (
            task.id in rendered_text(selected_item.query_one(Static))
            and task.title in rendered_text(selected_item.query_one(Static))
            and "Implementing" in rendered_text(selected_item.query_one(Static))
        ),
        timeout=UI_WAIT_SECONDS,
    )
    assert root.max_scroll_y > 0
    root.scroll_to_widget(selected_item, animate=False, immediate=True)
    await wait_until(
        lambda: (
            selected_item.region.y >= root.scrollable_content_region.y
            and selected_item.region.bottom <= root.scrollable_content_region.bottom
        ),
        timeout=UI_WAIT_SECONDS,
    )
    assert root.scroll_y <= root.max_scroll_y
    assert selected_item.region.y >= root.scrollable_content_region.y
    assert selected_item.region.bottom <= root.scrollable_content_region.bottom, (
        selected_item.region,
        root.scrollable_content_region,
        rendered_widget_lines(selected_item.query_one(Static)),
    )
    assert selected_item.region.height <= root.scrollable_content_region.height
    assert "Implementing" in rendered_text(selected_item.query_one(Static))
    await pilot.press("ctrl+p")
    await wait_until(lambda: bool(palette_requests), timeout=UI_WAIT_SECONDS)
    assert palette_requests[0].task_id == task.id
    assert app.screen is home_screen
    await focus(pilot, list_view)
    await pilot.press("enter")
    await pilot.pause()
    assert app.screen is home_screen
    detail_identity = app.query_one("#task-detail-identity", Static)
    assert task.id in rendered_text(detail_identity)
    assert task.title in rendered_text(detail_identity)
    root.scroll_to_widget(detail_identity, animate=False, immediate=True)
    await wait_until(
        lambda: detail_identity.region.overlaps(root.scrollable_content_region),
        timeout=UI_WAIT_SECONDS,
    )
    assert task.id in rendered_text(detail_identity)
    assert task.title in rendered_text(detail_identity)
    await pilot.press("escape")
    await wait_until(
        lambda: app.screen is home_screen and list_view.index is None,
        timeout=UI_WAIT_SECONDS,
    )
    assert app.focused is list_view
    assert app.query_one("#task-browser-search", Input).value == task.id
    assert task.id not in rendered_text(detail_identity)


async def test_home_resizes_through_the_terminal_matrix_without_losing_selection_or_focus(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Responsive selected task", mode=Mode.IMPLEMENT)
    stored_task = TaskStore(connection, clock).require(task.id)
    TaskStore(connection, clock).apply_transition(
        task.id,
        Transition.stay(stored_task, step=Step.IMPLEMENT, status=Status.RUNNING),
    )
    reader = StateReader(database, clock)

    try:
        palette_requests: list[PaletteRequest] = []

        async def open_palette_context(request: PaletteRequest) -> None:
            palette_requests.append(request)

        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue"],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
            await _assert_home_resize_matrix(app, pilot, task)
            await _assert_tiny_home_task_routes(app, pilot, task, palette_requests)
    finally:
        reader.close()


def _assert_home_navigation_fits(app: DashboardApp, width: int, height: int) -> None:
    footer = app.query_one("#focus-footer", Grid)
    root = app.query_one("#focus-root", VerticalScroll)
    assert footer.region.x >= 0
    assert footer.region.right <= width
    assert footer.region.y >= 0
    assert not footer.display or footer.region.bottom <= height or root.max_scroll_y > 0


async def _assert_palette_opens_from_the_filter_bar(
    app: DashboardApp,
    pilot: Pilot[None],
    task_id: str,
    palette_requests: list[PaletteRequest],
) -> None:
    await choose_inspector_details_entry(pilot, TASK_VIEW_AGENT)
    app.screen.query_one(f"#{TASK_DETAIL_AGENT_LIST}").focus()
    count = app.screen.query_one("#task-browser-count", Static)
    filter_before = plain_text(count.content)
    await pilot.press("f")
    await wait_until(lambda: isinstance(app.focused, TimelineFilterBar), timeout=UI_WAIT_SECONDS)
    assert plain_text(count.content) == filter_before
    await pilot.press("ctrl+p")
    assert palette_requests[-1].task_id == task_id


async def test_task_detail_contextual_controls_are_reachable_at_narrow_width(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Accessible task detail")
    reader = StateReader(database, clock)
    palette_requests: list[PaletteRequest] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        palette_requests.append(request)

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue"],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        async with app.run_test(size=(36, 20)) as pilot:
            home = app.screen
            search = app.query_one("#task-browser-search", Input)
            search.value = task.id
            await focus(pilot, search)
            await pilot.press("enter")
            count = home.query_one("#task-browser-count", Static)
            await wait_until(
                lambda: task.id in plain_text(count.content) and not search.display,
                timeout=UI_WAIT_SECONDS,
            )
            assert cell_len(plain_text(count.content)) <= count.size.width
            await pilot.press("enter")
            assert not isinstance(app.screen, TaskDetailScreen)
            identity = home.query_one("#task-detail-identity", Static)
            await wait_until(
                lambda: task.title in str(identity.content),
                timeout=UI_WAIT_SECONDS,
            )
            task_list = home.query_one("#task-browser-list", ListView)
            await focus_inspector_details(pilot)
            await choose_details_entry(pilot, TASK_VIEW_USAGE)
            usage_panel = home.query_one("#task-detail-panel", TaskDetailPanel)
            sessions = home.query_one(f"#{TASK_DETAIL_SESSIONS}", Static)
            await wait_until(
                lambda: (
                    TASK_VIEW_USAGE in usage_panel.open_views
                    and plain_text(sessions.content).strip() != ""
                ),
                timeout=UI_WAIT_SECONDS,
            )
            assert app.screen is home
            assert task_list.highlighted_child is not None
            assert task_list.highlighted_child.id == f"task-row-{task.id}"

            await _assert_palette_opens_from_the_filter_bar(
                app,
                pilot,
                task.id,
                palette_requests,
            )
    finally:
        reader.close()


@pytest.mark.parametrize("size", [(36, 20), (120, 40)])
async def test_dashboard_compact_footer_and_persisted_state_are_readable_without_color(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    size: tuple[int, int],
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    _seed_paused_escalated_task(connection, clock)
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=["header"], clock=clock)
        async with app.run_test(size=size):
            footer = app.query_one("#focus-footer")
            await wait_until(
                lambda: app.focused is not None and footer.region.height > 0,
                timeout=UI_WAIT_SECONDS,
            )
            assert app.focused is not None
            assert app.focused.parent is footer
            assert footer.region.height >= 2
            assert footer.region.bottom <= app.size.height
    finally:
        reader.close()
