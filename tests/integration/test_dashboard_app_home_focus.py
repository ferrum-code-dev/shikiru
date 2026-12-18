from __future__ import annotations

import errno
import os
from typing import TYPE_CHECKING

import pytest
from textual.containers import Horizontal
from textual.widgets import (
    Button,
    Input,
    ListItem,
    ListView,
    Static,
)

from shikiru.config.loader import load_settings
from shikiru.dashboard.contract import (
    PaletteRequest,
    TaskPaletteRoute,
)
from shikiru.dashboard.detail import (
    TASK_DETAIL_BRIEFING,
    TASK_DETAIL_DECISIONS,
    TASK_DETAIL_IDENTITY,
    TASK_DETAIL_OWNERSHIP,
    TASK_DETAIL_REQUEST,
    TASK_DETAIL_RESULTS,
    TASK_DETAIL_SESSIONS,
    TASK_DETAIL_WORKSPACE,
    TASK_VIEW_EVIDENCE,
    TASK_VIEW_USAGE,
    TaskDetailPanel,
    TaskDetailScreen,
)
from shikiru.domain.reports import (
    REPORT_FILENAME,
    REPORT_KIND_FILENAME,
    ReportKind,
)
from shikiru.domain.steps import Transition, first_step
from shikiru.domain.tasks import Hold, Mode, Status, Task
from shikiru.paths import turns_dir
from shikiru.plugins.widgets.queue import TASK_MARKER_CURRENT
from shikiru.store.commands import CommandQueue
from shikiru.store.reader import DASHBOARD_CHANGE_POLL_SECONDS, StateReader
from shikiru.store.tasks import TaskStore
from shikiru.ui.tokens import PRIMARY_TEXT_COLOR, STEEL_BLUE
from tests.support.cells import foregrounds
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import (
    choose_inspector_details_entry,
    focus,
)
from tests.support.render import plain_text
from tests.support.store import seed_task
from tests.support.waiting import (
    UI_WAIT_SECONDS,
    leave_app,
    wait_until,
)

if TYPE_CHECKING:
    from pathlib import Path

    from textual.pilot import Pilot

    from shikiru.dashboard.app import (
        DashboardApp,
    )
    from shikiru.store.database import Database
    from tests.support.store import Connection
from tests.integration.dashboard_app_support import (
    COMMAND_HISTORY_TEST_LIMIT,
    COMPACT_HOME_SIZE,
    STANDARD_HOME_SIZE,
    TEST_START,
    WIDE_HOME_SIZE,
    build_dashboard_app,
    palette_screen_for_app,
    rendered_text,
    select_home_task,
    wait_for_actions,
)

_TASK_DETAIL_SECTION_IDS = (
    TASK_DETAIL_OWNERSHIP,
    TASK_DETAIL_BRIEFING,
    TASK_DETAIL_REQUEST,
    TASK_DETAIL_RESULTS,
    TASK_DETAIL_DECISIONS,
    TASK_DETAIL_WORKSPACE,
    TASK_DETAIL_SESSIONS,
)


def _rendered_task_detail_sections(app: DashboardApp) -> tuple[str, ...]:
    return tuple(
        plain_text(app.query_one(f"#{section_id}", Static).render())
        for section_id in _TASK_DETAIL_SECTION_IDS
    )


def _open_report_writer(writer_descriptors: dict[Path, int], report_path: Path) -> bool:
    if report_path in writer_descriptors:
        return True
    try:
        writer_descriptors[report_path] = os.open(report_path, os.O_WRONLY | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == errno.ENXIO:
            return False
        raise
    return True


def _finish_report_read(
    report_path: Path,
    writer_descriptors: dict[Path, int],
    report_text: str,
) -> None:
    descriptor = writer_descriptors.pop(report_path, None)
    if descriptor is None:
        try:
            descriptor = os.open(report_path, os.O_WRONLY | os.O_NONBLOCK)
        except OSError as error:
            if error.errno == errno.ENXIO:
                return
            raise
    os.write(descriptor, report_text.encode())
    os.close(descriptor)


async def test_focus_keeps_selected_task_and_reading_position_after_reorder(
    database: Database, connection: Connection, tmp_path: Path
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    tasks = [
        seed_task(connection, clock, title=f"Queued task {index}", priority=0)
        for index in range(21)
    ]
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(
            reader, project_dir, widget_names=["queue"], clock=FakeClock(TEST_START)
        )
        async with app.run_test(size=(120, 40)):
            list_view = app.query_one("#task-browser-list", ListView)
            await wait_until(lambda: len(list_view.children) == len(tasks), timeout=UI_WAIT_SECONDS)
            list_view.scroll_to(y=8, animate=False)
            list_view.index = 7
            selected = tasks[7]
            identity = app.query_one("#task-detail-identity", Static)
            await wait_until(
                lambda: selected.title in rendered_text(identity), timeout=UI_WAIT_SECONDS
            )
            await wait_until(
                lambda: (
                    list_view.index == 7 and list_view.scroll_y == 8 and list_view.region.height > 0
                ),
                timeout=UI_WAIT_SECONDS,
            )

            def visible_anchor() -> tuple[str, int]:
                visible = [
                    item
                    for item in list_view.children
                    if item.region.overlaps(list_view.scrollable_content_region)
                ]
                anchor = min(visible, key=lambda item: item.region.y)
                return (
                    anchor.id or "",
                    anchor.region.y - list_view.scrollable_content_region.y,
                )

            await wait_until(
                lambda: visible_anchor() == (f"task-row-{tasks[3].id}", 1),
                timeout=UI_WAIT_SECONDS,
            )
            anchor_before = visible_anchor()
            moved = tasks[5]
            await wait_until(clock.has_pending_sleep, timeout=UI_WAIT_SECONDS)
            writer = database.connect_and_migrate()
            try:
                TaskStore(writer, clock).set_priority(moved.id, 9)
            finally:
                writer.close()
            clock.advance(DASHBOARD_CHANGE_POLL_SECONDS)
            await wait_until(
                lambda: (
                    list_view.children[0].id == f"task-row-{moved.id}"
                    and list_view.index == 7
                    and selected.title in rendered_text(identity)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            await wait_until(lambda: visible_anchor() == anchor_before, timeout=UI_WAIT_SECONDS)
            anchor_after = visible_anchor()
            assert anchor_after == anchor_before, (
                anchor_before,
                anchor_after,
                list_view.scroll_y,
                list_view.scroll_target_y,
                [
                    (
                        item.id,
                        item.region.y - list_view.scrollable_content_region.y,
                        item.region.height,
                    )
                    for item in list_view.children[:8]
                ],
            )
    finally:
        reader.close()


async def test_home_task_list_keeps_a_recent_completed_history_row(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    active = seed_task(connection, clock, title="Active request")
    completed = seed_task(connection, clock, title="Completed request")
    TaskStore(connection, clock).apply_transition(
        completed.id,
        Transition.stay(completed, step=None, status=Status.DONE),
    )
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=["queue"], clock=clock)
        async with app.run_test(size=WIDE_HOME_SIZE):
            task_list = app.query_one("#task-browser-list", ListView)
            recent_list = app.query_one("#task-browser-recent-list", ListView)
            recent_heading = app.query_one("#task-browser-recent-heading", Horizontal)
            active_row = app.query_one(f"#task-row-{active.id}", ListItem)
            await wait_until(
                lambda: any(item.id == f"task-row-{completed.id}" for item in recent_list.children),
                timeout=UI_WAIT_SECONDS,
            )
            active_rows = tuple(
                rendered_text(item.query_one(Static))
                for item in task_list.children
                if isinstance(item, ListItem)
            )
            recent_row = rendered_text(app.query_one(f"#task-row-{completed.id} > Static", Static))
            assert any(active.id in row for row in active_rows)
            assert (
                recent_heading.region.y
                < app.query_one(f"#task-row-{completed.id}", ListItem).region.y
            )
            assert recent_heading.region.y >= active_row.region.bottom
            assert recent_list.region.bottom == app.query_one("#queue").region.bottom
            assert task_list.max_scroll_y == 0
            assert not task_list.show_vertical_scrollbar
            assert recent_row.startswith("✓ ")
            assert "Done" in recent_row
    finally:
        reader.close()


async def test_home_recent_only_keeps_list_focus_and_cross_row_navigation(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    completed = seed_task(connection, clock, title="Recent completed request")
    cancelled = seed_task(connection, clock, title="Recent cancelled request")
    task_store = TaskStore(connection, clock)
    task_store.apply_transition(
        completed.id,
        Transition.stay(completed, step=None, status=Status.DONE),
    )
    task_store.apply_transition(
        cancelled.id,
        Transition.stay(cancelled, step=None, status=Status.CANCELLED),
    )
    expected_recent_ids = (cancelled.id, completed.id)
    reader = StateReader(database, clock)

    try:
        command_count = reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count
        app = build_dashboard_app(reader, project_dir, widget_names=["queue"], clock=clock)
        async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
            active_list = app.query_one("#task-browser-list", ListView)
            recent_heading = app.query_one("#task-browser-recent-heading", Horizontal)
            recent_list = app.query_one("#task-browser-recent-list", ListView)
            detail_identity = app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static)
            await wait_until(
                lambda: (
                    tuple(
                        item.id.removeprefix("task-row-")
                        for item in recent_list.children
                        if item.id is not None
                    )
                    == expected_recent_ids
                ),
                timeout=UI_WAIT_SECONDS,
            )
            assert not active_list.display
            assert active_list.region.height == 0
            assert recent_heading.display
            await wait_until(
                lambda: (
                    app.focused is recent_list
                    and expected_recent_ids[0] in rendered_text(detail_identity)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.press("down")
            await wait_until(
                lambda: expected_recent_ids[1] in rendered_text(detail_identity),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.press("up")
            await wait_until(
                lambda: expected_recent_ids[0] in rendered_text(detail_identity),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.press("escape")
            await wait_until(
                lambda: (
                    recent_list.index is None
                    and expected_recent_ids[0] not in rendered_text(detail_identity)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            assert reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count == (
                command_count
            )
    finally:
        reader.close()


async def test_home_escape_clears_selection_after_search_and_keeps_compact_detail_access(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    first = seed_task(connection, clock, title="First selected task")
    second = seed_task(connection, clock, title="Second selectable task")
    reader = StateReader(database, clock)
    commands = CommandQueue(connection, clock)
    for command in commands.pending():
        commands.mark_done(command.id)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=["queue"], clock=clock)
        async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
            await _assert_home_search_clear_precedence(app, pilot, first, second, commands)
            await _assert_compact_home_selection_and_clear(app, pilot, first, second, commands)
    finally:
        reader.close()


async def _assert_home_search_clear_precedence(
    app: DashboardApp,
    pilot: Pilot[None],
    first: Task,
    second: Task,
    commands: CommandQueue,
) -> None:
    home = app.screen
    search = app.query_one("#task-browser-search", Input)
    list_view = app.query_one("#task-browser-list", ListView)
    identity = app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static)
    await wait_until(lambda: first.title in rendered_text(identity), timeout=UI_WAIT_SECONDS)
    await pilot.press("/")
    await wait_until(lambda: search.has_focus and search.display, timeout=UI_WAIT_SECONDS)
    search.value = first.title
    await wait_until(lambda: first.title in rendered_text(identity), timeout=UI_WAIT_SECONDS)
    await pilot.press("escape")
    await wait_until(lambda: search.value == "", timeout=UI_WAIT_SECONDS)
    assert first.title in rendered_text(identity)
    await pilot.press("escape")
    await wait_until(lambda: not search.display and list_view.has_focus, timeout=UI_WAIT_SECONDS)
    await pilot.press("escape")
    await wait_until(
        lambda: (
            list_view.index is None
            and first.id not in rendered_text(identity)
            and second.id not in rendered_text(identity)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    assert app.screen is home
    assert commands.pending() == []
    assert app.focused is list_view
    await pilot.press("/")
    await wait_until(lambda: search.has_focus and search.display, timeout=UI_WAIT_SECONDS)
    search.value = second.title
    await wait_until(
        lambda: f"task-row-{second.id}" in {item.id for item in list_view.children},
        timeout=UI_WAIT_SECONDS,
    )
    assert list_view.index is None
    assert first.id not in rendered_text(identity)
    assert second.id not in rendered_text(identity)
    await pilot.press("escape")
    await wait_until(lambda: search.value == "", timeout=UI_WAIT_SECONDS)
    await pilot.press("escape")
    await wait_until(lambda: not search.display, timeout=UI_WAIT_SECONDS)
    assert list_view.index is None


async def _assert_compact_home_selection_and_clear(
    app: DashboardApp,
    pilot: Pilot[None],
    first: Task,
    second: Task,
    commands: CommandQueue,
) -> None:
    home = app.screen
    list_view = app.query_one("#task-browser-list", ListView)
    identity = app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static)
    panel = app.query_one("#task-detail-panel", TaskDetailPanel)
    await pilot.resize_terminal(*COMPACT_HOME_SIZE)
    await wait_until(lambda: panel.display and panel.region.width > 0, timeout=UI_WAIT_SECONDS)
    main = app.query_one("#focus-main", Horizontal)
    main.scroll_to_widget(panel, animate=False, immediate=True)
    await wait_until(
        lambda: panel.region.overlaps(main.scrollable_content_region), timeout=UI_WAIT_SECONDS
    )
    assert list_view.index is None
    assert first.id not in rendered_text(identity)
    assert second.id not in rendered_text(identity)
    task_ids = tuple(
        item.id.removeprefix("task-row-")
        for item in list_view.children
        if item.id is not None and item.id.startswith("task-row-")
    )
    assert second.id in task_ids
    await focus(pilot, list_view)
    await pilot.press("down")
    await wait_until(lambda: task_ids[0] in rendered_text(identity), timeout=UI_WAIT_SECONDS)
    await pilot.press("enter")
    await pilot.pause()
    assert app.screen is home
    assert task_ids[0] in rendered_text(identity)
    assert commands.pending() == []
    await pilot.press("escape")
    await wait_until(lambda: list_view.index is None, timeout=UI_WAIT_SECONDS)
    await pilot.press("up")
    await wait_until(lambda: task_ids[-1] in rendered_text(identity), timeout=UI_WAIT_SECONDS)
    assert app.screen is home
    assert commands.pending() == []
    await pilot.resize_terminal(*WIDE_HOME_SIZE)
    clear = app.query_one("#focus-footer-clear", Button)
    await wait_until(lambda: clear.is_on_screen, timeout=UI_WAIT_SECONDS)
    await pilot.click(clear)
    await wait_until(
        lambda: list_view.index is None and first.id not in rendered_text(identity),
        timeout=UI_WAIT_SECONDS,
    )
    assert app.focused is list_view


@pytest.mark.usefixtures("colour_terminal")
async def test_focus_operational_counts_and_contextual_task_filters(
    database: Database, connection: Connection, tmp_path: Path
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    active = seed_task(connection, clock, title="Active focus task", mode=Mode.IMPLEMENT)
    TaskStore(connection, clock).set_slot(active.id, 0)
    TaskStore(connection, clock).apply_transition(active.id, first_step(active))
    waiting = seed_task(connection, clock, title="Waiting focus task")
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=load_settings(project_dir).dashboard.widgets,
            clock=clock,
        )
        async with app.run_test(size=(120, 40)) as pilot:
            home_screen = app.screen
            await pilot.press("z")
            await pilot.pause()
            assert app.screen is home_screen
            assert app.query_one("#focus-main")
            assert not app.query("#dashboard-panels")

            header = app.query_one("#header", Static)
            await wait_until(
                lambda: "Running 1 · Waiting 1" in plain_text(header.content),
                timeout=UI_WAIT_SECONDS,
            )
            assert app.query_one("#escalations").display is True
            count = app.query_one("#task-browser-count", Static)
            search = app.query_one("#task-browser-search", Input)
            task_list = app.query_one("#task-browser-list", ListView)

            def listed() -> str:
                return " ".join(
                    plain_text(item.query_one(Static).content) for item in task_list.children
                )

            await pilot.press("f")
            await wait_until(
                lambda: f"f filter: {TASK_MARKER_CURRENT} running" in plain_text(count.content),
                timeout=UI_WAIT_SECONDS,
            )
            await wait_until(
                lambda: active.title in listed() and waiting.title not in listed(),
                timeout=UI_WAIT_SECONDS,
            )
            for _ in range(3):
                await pilot.press("f")
            await wait_until(
                lambda: "f filter: · queued" in plain_text(count.content),
                timeout=UI_WAIT_SECONDS,
            )
            await wait_until(
                lambda: waiting.title in listed() and active.title not in listed(),
                timeout=UI_WAIT_SECONDS,
            )
            assert set(foregrounds(count, "queued")) == {PRIMARY_TEXT_COLOR}
            assert set(foregrounds(count, "f")) == {STEEL_BLUE}

            await pilot.press("/")
            assert app.focused is search
            assert count.region.y < search.region.y < task_list.region.y
            await pilot.press("f", "o", "c", "u", "s")
            assert search.value == "focus"
            assert "f filter: · queued" in plain_text(count.content)
            await pilot.press("enter")
            await wait_until(
                lambda: (
                    not search.display
                    and "/ search: focus" in plain_text(count.content)
                    and waiting.title in listed()
                ),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.press("f")
            await wait_until(
                lambda: (
                    "f filter: ✓ done" in plain_text(count.content)
                    and "/ search: focus" in plain_text(count.content)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            assert not task_list.children or waiting.title not in listed()
            await pilot.press("/")
            await pilot.press("escape")
            await wait_until(
                lambda: (
                    not search.display
                    and search.value == ""
                    and plain_text(count.content).endswith("/ search")
                ),
                timeout=UI_WAIT_SECONDS,
            )
    finally:
        reader.close()


async def test_home_row_click_and_enter_keep_the_shared_inspector_on_home(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    tasks = (
        seed_task(connection, clock, title="Focused route first"),
        seed_task(connection, clock, title="Focused route second"),
    )
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=["queue"], clock=clock)
        async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
            home = app.screen
            list_view = app.query_one("#task-browser-list", ListView)
            await wait_until(
                lambda: all(app.query(f"#task-row-{task.id}") for task in tasks),
                timeout=UI_WAIT_SECONDS,
            )
            before_commands = reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count
            search = app.query_one("#task-browser-search", Input)
            await pilot.press("/")
            search.value = "Focused route"
            await wait_until(
                lambda: all(app.query(f"#task-row-{task.id}") for task in tasks),
                timeout=UI_WAIT_SECONDS,
            )
            row_ids = tuple(
                item.id.removeprefix("task-row-")
                for item in list_view.children
                if item.id is not None and item.id.startswith("task-row-")
            )
            first_id, last_id = row_ids[0], row_ids[-1]
            await pilot.click(f"#task-row-{last_id}")
            await wait_until(
                lambda: last_id in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static)),
                timeout=UI_WAIT_SECONDS,
            )
            assert app.screen is home
            assert search.value == "Focused route"
            assert (
                reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count
                == before_commands
            )

            await focus(pilot, list_view)
            await pilot.press("down")
            await wait_until(
                lambda: (
                    first_id in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
                ),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.press("enter")
            await pilot.pause()
            assert app.screen is home
            assert first_id in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
            assert (
                reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count
                == before_commands
            )

            await pilot.press("escape")
            await wait_until(
                lambda: app.screen is home and list_view.index is None,
                timeout=UI_WAIT_SECONDS,
            )
            assert app.focused is list_view
            assert search.value == "Focused route"
            assert first_id not in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
            assert (
                reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count
                == before_commands
            )
            await select_home_task(app, first_id)
            await _assert_home_inline_secondary_routes(
                app,
                pilot,
                first_id,
                reader,
                before_commands,
            )
    finally:
        reader.close()


async def test_task_view_opens_in_the_popup_when_home_shows_no_inspector(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Popup route target")
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=["header"], clock=clock)
        async with app.run_test(size=STANDARD_HOME_SIZE):
            await app.open_task_detail_view(task.id, TASK_VIEW_USAGE)
            await wait_until(
                lambda: (
                    isinstance(app.screen, TaskDetailScreen)
                    and TASK_VIEW_USAGE
                    in app.screen.query_one("#task-detail-panel", TaskDetailPanel).open_views
                ),
                timeout=UI_WAIT_SECONDS,
            )
    finally:
        reader.close()


async def _assert_home_inline_secondary_routes(
    app: DashboardApp,
    pilot: Pilot[None],
    task_id: str,
    reader: StateReader,
    before_commands: int,
) -> None:
    home_screen = app.screen
    panel = app.query_one("#task-detail-panel", TaskDetailPanel)
    for view_id in (TASK_VIEW_EVIDENCE, TASK_VIEW_USAGE):
        await choose_inspector_details_entry(pilot, view_id)
        await wait_until(
            lambda view_id=view_id: view_id in panel.open_views, timeout=UI_WAIT_SECONDS
        )
        assert app.screen is home_screen
        assert task_id in rendered_text(app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
        assert (
            reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count == before_commands
        )


async def test_home_shared_detail_is_current_after_a_task_detail_popup_closes(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader_clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Home detail resumes fresh")
    reader = StateReader(database, reader_clock)
    active_apps: list[DashboardApp] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        app = active_apps[0]
        await app.push_screen(
            palette_screen_for_app(reader, connection, project_dir, clock, request),
            callback=lambda _: app.refresh_task_detail_after_resume(),
        )

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue"],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        active_apps.append(app)
        async with app.run_test(size=(120, 40)) as pilot:
            home_screen = app.screen
            search = home_screen.query_one("#task-browser-search", Input)
            identity = home_screen.query_one("#task-detail-identity", Static)
            ownership = home_screen.query_one(f"#{TASK_DETAIL_OWNERSHIP}", Static)
            search.value = task.id
            await wait_until(
                lambda: bool(home_screen.query(f"#task-row-{task.id}")),
                timeout=UI_WAIT_SECONDS,
            )
            app.route_task_palette(task.id, TaskPaletteRoute.INSPECT)
            await wait_until(
                lambda: isinstance(app.screen, TaskDetailScreen), timeout=UI_WAIT_SECONDS
            )
            task_screen = app.screen
            await wait_until(
                lambda: (
                    task.title
                    in rendered_text(task_screen.query_one(f"#{TASK_DETAIL_IDENTITY}", Static))
                ),
                timeout=UI_WAIT_SECONDS,
            )
            task_ownership = task_screen.query_one(f"#{TASK_DETAIL_OWNERSHIP}", Static)
            await pilot.press("ctrl+p")
            await wait_for_actions(app)
            await wait_until(reader_clock.has_pending_sleep, timeout=UI_WAIT_SECONDS)
            TaskStore(connection, clock).set_holds(task.id, frozenset({Hold.PAUSED}))
            reader_clock.advance(DASHBOARD_CHANGE_POLL_SECONDS)
            await pilot.press("escape")
            await wait_until(lambda: app.screen is task_screen, timeout=UI_WAIT_SECONDS)
            await wait_until(
                lambda: Hold.PAUSED.value in rendered_text(task_ownership),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.press("escape")
            await wait_until(
                lambda: "Home detail resumes fresh" in rendered_text(identity),
                timeout=UI_WAIT_SECONDS,
            )
            await wait_until(
                lambda: Hold.PAUSED.value in rendered_text(ownership),
                timeout=UI_WAIT_SECONDS,
            )
            assert search.value == task.id
            task_row = home_screen.query_one(f"#task-row-{task.id} > Static", Static)
            await wait_until(
                lambda: Hold.PAUSED.value in rendered_text(task_row),
                timeout=UI_WAIT_SECONDS,
            )
            await leave_app(app)
    finally:
        reader.close()


async def test_home_selection_discards_detail_result_from_an_in_flight_report_read(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    first = seed_task(connection, clock, title="First delayed report")
    second = seed_task(connection, clock, title="Second delayed report")
    report_text = (
        '{"title":"Loaded report","mode":"implement","complexity":"normal",'
        '"acceptance_criteria":[],"references":[]}'
    )
    report_paths = {
        task.id: turns_dir(project_dir, task.id) / "01-triage-i0" / REPORT_FILENAME
        for task in (first, second)
    }
    for report_path in report_paths.values():
        report_path.parent.mkdir(parents=True)
        (report_path.parent / REPORT_KIND_FILENAME).write_text(ReportKind.TRIAGE.value)
        os.mkfifo(report_path)
    writer_descriptors: dict[Path, int] = {}
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=["queue"], clock=clock)
        async with app.run_test(size=(120, 40)) as pilot:
            identity = app.query_one("#task-detail-identity", Static)
            await wait_until(
                lambda: _open_report_writer(writer_descriptors, report_paths[first.id]),
                timeout=UI_WAIT_SECONDS,
            )
            assert first.id in rendered_text(identity)

            search = app.query_one("#task-browser-search", Input)
            search.value = second.id
            list_view = app.query_one("#task-browser-list", ListView)
            await wait_until(
                lambda: f"task-row-{second.id}" in {item.id for item in list_view.children},
                timeout=UI_WAIT_SECONDS,
            )
            await focus(pilot, list_view)
            await pilot.press("down")
            await wait_until(
                lambda: rendered_text(identity) == f"{second.id} · loading selected task",
                timeout=UI_WAIT_SECONDS,
            )
            _finish_report_read(report_paths[first.id], writer_descriptors, report_text)
            await wait_until(
                lambda: _open_report_writer(writer_descriptors, report_paths[second.id]),
                timeout=UI_WAIT_SECONDS,
            )
            _finish_report_read(report_paths[second.id], writer_descriptors, report_text)
            await wait_until(
                lambda: second.title in rendered_text(identity), timeout=UI_WAIT_SECONDS
            )
            assert first.title not in rendered_text(identity)
    finally:
        for report_path in report_paths.values():
            _finish_report_read(report_path, writer_descriptors, report_text)
        reader.close()


async def test_home_selection_clears_rendered_task_sections_while_next_report_loads(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    first_request = "First task request evidence"
    second_request = "Second task request evidence"
    first = seed_task(connection, clock, title="First loaded task", request=first_request)
    second = seed_task(connection, clock, title="Second loading task", request=second_request)
    first_report = (
        '{"title":"First task report evidence","mode":"implement",'
        '"complexity":"normal","acceptance_criteria":[],"references":[]}'
    )
    second_report = (
        '{"title":"Second task report evidence","mode":"implement",'
        '"complexity":"normal","acceptance_criteria":[],"references":[]}'
    )
    report_paths = {
        task.id: turns_dir(project_dir, task.id) / "01-triage-i0" / REPORT_FILENAME
        for task in (first, second)
    }
    for report_path in report_paths.values():
        report_path.parent.mkdir(parents=True)
        (report_path.parent / REPORT_KIND_FILENAME).write_text(ReportKind.TRIAGE.value)
    report_paths[first.id].write_text(first_report)
    os.mkfifo(report_paths[second.id])
    writer_descriptors: dict[Path, int] = {}
    TaskStore(connection, clock).set_holds(first.id, frozenset({Hold.PAUSED}))
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=["queue"], clock=clock)
        async with app.run_test(size=(120, 40)) as pilot:
            identity = app.query_one("#task-detail-identity", Static)
            await wait_until(
                lambda: first.title in rendered_text(identity), timeout=UI_WAIT_SECONDS
            )
            await wait_until(
                lambda: first_request in "\n".join(_rendered_task_detail_sections(app)),
                timeout=UI_WAIT_SECONDS,
            )
            assert first_request in "\n".join(_rendered_task_detail_sections(app))
            assert Hold.PAUSED.value in "\n".join(_rendered_task_detail_sections(app))

            search = app.query_one("#task-browser-search", Input)
            search.value = second.id
            list_view = app.query_one("#task-browser-list", ListView)
            await wait_until(
                lambda: f"task-row-{second.id}" in {item.id for item in list_view.children},
                timeout=UI_WAIT_SECONDS,
            )
            await focus(pilot, list_view)
            await pilot.press("down")
            await wait_until(
                lambda: rendered_text(identity) == f"{second.id} · loading selected task",
                timeout=UI_WAIT_SECONDS,
            )
            await wait_until(
                lambda: _open_report_writer(writer_descriptors, report_paths[second.id]),
                timeout=UI_WAIT_SECONDS,
            )
            task_sections = "\n".join(_rendered_task_detail_sections(app))
            assert first_request not in task_sections
            assert Hold.PAUSED.value not in task_sections

            _finish_report_read(report_paths[second.id], writer_descriptors, second_report)
            await wait_until(
                lambda: second.title in rendered_text(identity), timeout=UI_WAIT_SECONDS
            )
            task_sections = "\n".join(_rendered_task_detail_sections(app))
            assert second_request in task_sections

            app.query_one("#task-detail-panel", TaskDetailPanel).select_task(None)
            await wait_until(
                lambda: second.id not in rendered_text(identity),
                timeout=UI_WAIT_SECONDS,
            )
            assert not any(_rendered_task_detail_sections(app))
    finally:
        _finish_report_read(report_paths[second.id], writer_descriptors, second_report)
        reader.close()
