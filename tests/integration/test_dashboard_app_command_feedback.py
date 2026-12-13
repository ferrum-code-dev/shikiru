from __future__ import annotations

from typing import TYPE_CHECKING, cast

import pytest
from textual.containers import Grid, Horizontal, VerticalScroll
from textual.geometry import Region
from textual.widgets import (
    Button,
    Label,
    Select,
    Static,
)

from shikiru.config.loader import load_settings
from shikiru.dashboard.contract import CommandFeedbackStatus
from shikiru.dashboard.detail import (
    TASK_DETAIL_IDENTITY,
    TASK_DETAIL_RELATED_LIST,
    TASK_DETAIL_RELATIONSHIPS,
    TASK_DETAIL_TIMELINE_LIST,
    TASK_VIEW_EVIDENCE,
    TASK_VIEW_RELATIONSHIPS,
    TaskDetailPanel,
)
from shikiru.domain.commands import (
    Prioritize,
    Say,
    Stop,
)
from shikiru.domain.events import EventKind
from shikiru.domain.tasks import Role, Task
from shikiru.store.commands import CommandQueue
from shikiru.store.events import EventLog
from shikiru.store.reader import DASHBOARD_CHANGE_POLL_SECONDS, StateReader
from shikiru.store.tasks import TaskStore
from tests.support.cells import rendered_select_label
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import (
    StubServices,
    choose_details_entry,
    focus,
    fold_headline,
    list_rows,
    open_command_history,
)
from tests.support.render import plain_text
from tests.support.store import seed_task
from tests.support.waiting import (
    UI_WAIT_SECONDS,
    wait_for,
    wait_until,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from textual.pilot import Pilot
    from textual.widget import Widget

    from shikiru.clock import Clock
    from shikiru.dashboard.app import (
        DashboardApp,
    )
    from shikiru.store.database import Database
    from tests.support.store import Connection
from tests.integration.dashboard_app_support import (
    COMPACT_HOME_SIZE,
    GLOBAL_TMUX_PREFIX,
    SHORT_HOME_SIZE,
    TEST_START,
    TINY_HOME_SIZE,
    WIDE_HOME_SIZE,
    assert_popup_close_reachable,
    build_dashboard_app,
    exported_screen_text,
    rendered_text,
    rendered_widget_lines,
    select_home_task,
)

_COMMAND_FEEDBACK_CLOCK_ADVANCE_SECONDS = 120


_COMMAND_HISTORY_INITIAL_SIZE = (100, 34)


TASK_PAGE_TEST_EVENT_COUNT = 2


TASK_PAGE_TEST_RELATIONSHIP_COUNT = 25


TASK_PAGE_TEST_TIMELINE_PAGE_SIZE = 1


_FOOTER_EDGE_WIDTHS = (54, 120)


def _assert_last_command_history_page(page: Static) -> None:
    page_text = rendered_text(page)
    assert "page 3" in page_text
    assert "rows 41-52 of 52" in page_text


async def test_pending_history_keeps_recorded_queue_time_and_status_when_clock_advances(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    queue = CommandQueue(connection, clock)
    queue.append(Stop())
    reader = StateReader(database, clock)
    summary_time = f"queued {TEST_START.month}/{TEST_START.day} {TEST_START:%H:%M}Z"
    data_version = reader.data_version()

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=[],
            services=StubServices(engine_running=False),
            clock=clock,
        )
        async with app.run_test(size=(120, 40)) as pilot:
            status = app.query_one("#workspace-command-status", Button)
            await wait_until(
                lambda: status.display and summary_time in rendered_text(status),
                timeout=UI_WAIT_SECONDS,
            )
            displayed = rendered_text(status)
            clock.advance(_COMMAND_FEEDBACK_CLOCK_ADVANCE_SECONDS)
            await pilot.pause()
            assert reader.data_version() == data_version
            assert rendered_text(status) == displayed
            assert "ago" not in displayed
            assert summary_time in displayed

            await pilot.click(status)
            await wait_until(
                lambda: bool(app.screen.query("#command-history-page")), timeout=UI_WAIT_SECONDS
            )
            history = app.screen.query_one("#command-history-copy", Static)
            await wait_until(
                lambda: summary_time in rendered_text(history), timeout=UI_WAIT_SECONDS
            )
            assert "Pending" in rendered_text(history)
            assert "ago" not in rendered_text(history)
            assert reader.data_version() == data_version
    finally:
        reader.close()


@pytest.mark.parametrize("removed_selector", ["#focus-footer", "#focus-main"])
async def test_home_command_feedback_callbacks_survive_partial_home_teardown(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    removed_selector: str,
) -> None:
    del connection
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader = StateReader(database, clock)

    async def refuse_detach() -> bool:
        return False

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=[],
            tmux_detach_hint=GLOBAL_TMUX_PREFIX,
            detach_tmux_client=refuse_detach,
            clock=clock,
        )
        async with app.run_test(size=(120, 40)) as pilot:
            status = app.query_one("#workspace-command-status", Button)
            await pilot.click("#focus-footer-detach")
            await wait_until(
                lambda: status.display and "No project tmux client" in rendered_text(status),
                timeout=UI_WAIT_SECONDS,
            )
            removed = app.query_one(removed_selector)
            removal = removed.remove()
            await removal
            await wait_until(lambda: not app.query(removed_selector), timeout=UI_WAIT_SECONDS)
            await pilot.pause()
            assert app.is_running
            if removed_selector == "#focus-footer":
                assert not app.query("#workspace-command-status")
            else:
                assert status.display
                assert "No project tmux client" in rendered_text(status)
    finally:
        reader.close()


async def test_dashboard_restart_recovers_another_clients_rejected_command(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader = StateReader(database, clock)
    queue = CommandQueue(connection, clock)
    try:
        first_app = build_dashboard_app(reader, project_dir, widget_names=[], clock=clock)
        async with first_app.run_test(size=(100, 34)):
            pass

        task = seed_task(connection, clock, title="Message delivery feedback")
        for submitted in queue.pending():
            queue.mark_done(submitted.id, {"task_id": task.id})
        pending = queue.append(Stop())
        say = queue.append(
            Say(task_id=task.id, role=Role.IMPLEMENTER, text="Review this on your next turn.")
        )
        queue.mark_done(say.id, {"task_id": task.id, "role": Role.IMPLEMENTER.value})
        other_client = database.connect_and_migrate()
        try:
            other_queue = CommandQueue(other_client, clock)
            rejected = other_queue.append(Prioritize(task_id="T-404", priority=4))
            rejection = {"error": "fake engine rejected the target"}
            other_queue.mark_rejected(rejected.id, rejection)
        finally:
            other_client.close()

        restarted_app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=[],
            services=StubServices(engine_running=True),
            clock=clock,
        )
        async with restarted_app.run_test(size=(120, 40)) as pilot:
            status = restarted_app.query_one("#workspace-command-status", Button)
            await wait_until(
                lambda: status.display and "Rejected: Prioritize T-404" in rendered_text(status),
                timeout=UI_WAIT_SECONDS,
            )
            await open_command_history(pilot)
            await wait_until(
                lambda: bool(restarted_app.screen.query("#command-history-page")),
                timeout=UI_WAIT_SECONDS,
            )
            history_screen = restarted_app.screen
            history_copy = history_screen.query_one("#command-history-copy", Static)
            await wait_until(
                lambda: (
                    f"#{pending.id} · Pending" in rendered_text(history_copy)
                    and "original acknowledgement wait context unknown"
                    in rendered_text(history_copy)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            history_text = rendered_text(history_copy)
            assert f"#{rejected.id} · Rejected" in history_text
            assert f"#{say.id} · Applied" in history_text
            assert rejection["error"] in history_text
    finally:
        reader.close()


def _seed_command_feedback_task(
    connection: Connection,
    clock: Clock,
    status: CommandFeedbackStatus,
) -> tuple[Task, int]:
    task = seed_task(connection, clock, title="Footer feedback task")
    queue = CommandQueue(connection, clock)
    for submitted in queue.pending():
        queue.mark_done(submitted.id, {"task_id": task.id})
    prioritize = queue.append(Prioritize(task_id=task.id, priority=4))
    if status is CommandFeedbackStatus.APPLIED:
        TaskStore(connection, clock).set_priority(task.id, 4)
        queue.mark_done(prioritize.id, {"task_id": task.id, "priority": 4})
    elif status is CommandFeedbackStatus.REJECTED:
        queue.mark_rejected(prioritize.id, {"error": "task T-404 does not exist"})
    return task, prioritize.id


def _assert_rendered_command_summary(
    app: DashboardApp,
    status: Button,
    *,
    mono: bool,
) -> None:
    if mono:
        rendered = exported_screen_text(app)
        assert "Rejected" in rendered, (
            status.region,
            status.content_size,
            rendered_text(status),
            rendered,
        )
        assert "Prioritize T-404" in rendered, (
            status.region,
            status.content_size,
            rendered_text(status),
            rendered,
        )
        assert "…" in rendered, (
            f"status label {rendered_text(status)!r}, content {status.content_size}, "
            f"region {status.region}, exported {rendered!r}"
        )
    else:
        assert "priority 4" in rendered_text(status)


async def _assert_command_feedback_footer(
    app: DashboardApp,
    pilot: Pilot[None],
    task: Task,
    command_id: int,
    render_case: tuple[tuple[int, int], bool],
) -> None:
    size, mono = render_case
    identity = app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static)
    await wait_until(
        lambda: task.title in rendered_text(identity),
        timeout=UI_WAIT_SECONDS,
    )
    status = app.query_one("#workspace-command-status", Button)
    actions = app.query_one("#focus-footer-actions", Button)
    help_button = app.query_one("#focus-footer-help", Button)
    footer = app.query_one("#focus-footer", Grid)
    await wait_until(lambda: status.display and status.size.width > 0, timeout=UI_WAIT_SECONDS)
    if not mono:
        await wait_until(lambda: "priority 4" in rendered_text(status), timeout=UI_WAIT_SECONDS)
    else:
        await wait_until(lambda: "…" in rendered_text(status), timeout=UI_WAIT_SECONDS)
    await wait_until(lambda: footer.region.contains_region(status.region), timeout=UI_WAIT_SECONDS)
    status_text = rendered_text(status)
    assert status.region.bottom <= size[1]
    assert footer.region.right <= size[0]
    assert footer.region.contains_region(status.region)
    assert app.query_one("#focus-main", Horizontal).size.height > 0
    assert task.title in rendered_text(identity)
    if mono:
        assert "Rejected: Prioritize T-404" in status_text
        assert "does not exist" not in status_text
        assert status.region.y > help_button.region.y or status.region.x >= help_button.region.right
    else:
        assert "Applied: Prioritize T-1" in status_text
        assert task.id in status_text
        assert "priority 4" in status_text
        assert status.region.y == actions.region.y
        assert status.region.x > help_button.region.x
        assert status.region.x - help_button.region.right >= 1
        assert status.region.right <= footer.region.right
    resized_size = WIDE_HOME_SIZE if mono else COMPACT_HOME_SIZE
    await pilot.resize_terminal(*resized_size)
    await wait_until(
        lambda: (
            app.size.width == resized_size[0]
            and status.size.width > 0
            and app.query_one("#focus-footer", Grid).region.contains_region(status.region)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    assert task.title in rendered_text(identity)
    await pilot.resize_terminal(*size)
    await wait_until(
        lambda: app.size.width == size[0] and status.region.bottom <= size[1],
        timeout=UI_WAIT_SECONDS,
    )
    _assert_rendered_command_summary(app, status, mono=mono)
    home_screen = app.screen
    if mono:
        await pilot.click(status)
    else:
        await focus(pilot, status)
        await pilot.press("enter")
    await wait_until(lambda: app.screen is not home_screen, timeout=UI_WAIT_SECONDS)
    history_copy = app.screen.query_one("#command-history-copy", Static)
    expected_detail = "task T-404 does not exist" if mono else "priority 4"
    expected_status = "Rejected" if mono else "Applied"
    await wait_until(
        lambda: (
            f"#{command_id} · {expected_status}" in rendered_text(history_copy)
            and expected_detail in rendered_text(history_copy)
        ),
        timeout=UI_WAIT_SECONDS,
    )


@pytest.mark.parametrize(
    "render_case",
    [(WIDE_HOME_SIZE, False), (COMPACT_HOME_SIZE, True)],
)
async def test_durable_command_feedback_footer_matches_home_facts_and_resizes(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    render_case: tuple[tuple[int, int], bool],
) -> None:
    size, mono = render_case
    project_dir = write_minimal_project(tmp_path)
    if mono:
        monkeypatch.setenv("NO_COLOR", "1")
    else:
        monkeypatch.delenv("NO_COLOR", raising=False)
        monkeypatch.delenv("FORCE_COLOR", raising=False)
        monkeypatch.setenv("TERM", "xterm-256color")
    clock = FakeClock(TEST_START)
    task, command_id = _seed_command_feedback_task(connection, clock, CommandFeedbackStatus.APPLIED)
    if mono:
        queue = CommandQueue(connection, clock)
        rejected = queue.append(Prioritize(task_id="T-404", priority=4))
        queue.mark_rejected(rejected.id, {"error": "task T-404 does not exist"})
        command_id = rejected.id
    reader = StateReader(database, clock)

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["header", "queue", "usage", "resources", "escalations"],
            clock=clock,
        )
        async with app.run_test(size=size) as pilot:
            await select_home_task(app, task.id)
            await _assert_command_feedback_footer(app, pilot, task, command_id, render_case)
    finally:
        reader.close()


def _last_glyph_column(widget: Widget) -> int:
    line = widget.render_lines(Region(0, 0, widget.region.width, widget.region.height))[0]
    return widget.region.x + len(line.text.rstrip()) - 1


async def _assert_status_ends_on_footer_edge(
    app: DashboardApp,
    pilot: Pilot[None],
    status_line: Button,
    footer: Grid,
    width: int,
) -> None:
    await pilot.resize_terminal(width, WIDE_HOME_SIZE[1])
    await wait_until(
        lambda: (
            app.size.width == width
            and status_line.size.width > 0
            and footer.region.contains_region(status_line.region)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    glyph_column, edge, rendered = await wait_for(
        lambda: (
            _last_glyph_column(status_line),
            footer.region.right - 1,
            rendered_text(status_line),
        ),
        lambda sample: sample[0] == sample[1],
        timeout=UI_WAIT_SECONDS,
    )
    assert glyph_column == edge, (width, rendered)


@pytest.mark.parametrize("status", list(CommandFeedbackStatus))
async def test_latest_command_status_ends_on_footer_right_edge_across_widths(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    status: CommandFeedbackStatus,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    _seed_command_feedback_task(connection, clock, status)
    reader = StateReader(database, clock)

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["header", "queue", "usage", "resources", "escalations"],
            clock=clock,
            tmux_detach_hint=GLOBAL_TMUX_PREFIX,
        )
        async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
            status_line = app.query_one("#workspace-command-status", Button)
            footer = app.query_one("#focus-footer", Grid)
            for width in _FOOTER_EDGE_WIDTHS:
                await _assert_status_ends_on_footer_edge(app, pilot, status_line, footer, width)
            assert status.value in rendered_text(status_line)
    finally:
        reader.close()


async def _assert_command_history_initial_shortcuts(
    app: DashboardApp,
    pilot: Pilot[None],
    page: Static,
    history_copy: Static,
    pending_id: int,
    *,
    history_controls: Widget,
    controls_y: int,
    history_frame: Widget,
    preferred_region: Region,
) -> None:
    previous_button = app.screen.query_one("#command-history-previous", Button)
    assert previous_button.disabled
    await pilot.press("right")
    await wait_until(lambda: "page 2" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    await pilot.press("left")
    await wait_until(lambda: "page 1" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    next_button = app.screen.query_one("#command-history-next", Button)
    await pilot.click(next_button)
    await wait_until(lambda: "page 2" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    assert history_frame.region == preferred_region
    assert history_controls.region.y == controls_y
    await focus(pilot, next_button)
    await pilot.press("left")
    await wait_until(lambda: "page 1" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    assert history_frame.region == preferred_region
    assert history_controls.region.y == controls_y
    await pilot.press("right")
    await wait_until(lambda: "page 2" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    assert history_frame.region == preferred_region
    assert history_controls.region.y == controls_y
    assert f"#{pending_id} · Pending" not in rendered_text(history_copy)


async def _assert_command_history_filter_shortcuts(
    app: DashboardApp,
    pilot: Pilot[None],
    page: Static,
    history_copy: Static,
    applied_id: int,
    *,
    history_controls: Widget,
    controls_y: int,
    history_frame: Widget,
    preferred_region: Region,
) -> None:
    history_filter = cast("Select[str]", app.screen.query_one("#command-history-filter", Select))
    await wait_until(
        lambda: (
            history_filter.value == "all"
            and rendered_select_label(history_filter) == "All statuses"
        ),
        timeout=UI_WAIT_SECONDS,
    )
    previous_button = app.screen.query_one("#command-history-previous", Button)
    await focus(pilot, previous_button)
    await pilot.press("left")
    await wait_until(lambda: "page 1" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    await wait_until(
        lambda: f"#{applied_id} · Applied" in rendered_text(history_copy), timeout=UI_WAIT_SECONDS
    )
    await wait_until(
        lambda: (
            "all statuses" in rendered_text(page)
            and not app.screen.query_one("#command-history-next", Button).disabled
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await focus(pilot, history_filter)
    await pilot.press("enter")
    await wait_until(lambda: history_filter.expanded, timeout=UI_WAIT_SECONDS)
    assert history_frame.region == preferred_region
    assert history_controls.region.y == controls_y
    for key in ("left", "right"):
        await pilot.press(key)
        assert history_filter.expanded
        assert "page 1" in rendered_text(page)
    await pilot.press("down")
    await pilot.press("enter")
    await wait_until(
        lambda: history_filter.value == CommandFeedbackStatus.PENDING.value,
        timeout=UI_WAIT_SECONDS,
    )
    assert rendered_select_label(history_filter) == CommandFeedbackStatus.PENDING.value
    assert "page 1" in rendered_text(page)
    history_filter.value = CommandFeedbackStatus.REJECTED.value
    await wait_until(
        lambda: history_filter.value == CommandFeedbackStatus.REJECTED.value,
        timeout=UI_WAIT_SECONDS,
    )
    await wait_until(
        lambda: "No commands recorded." in rendered_text(history_copy), timeout=UI_WAIT_SECONDS
    )
    assert history_frame.region == preferred_region
    assert history_controls.region.y == controls_y
    history_filter.value = "all"
    await wait_until(lambda: history_filter.value == "all", timeout=UI_WAIT_SECONDS)
    await wait_until(
        lambda: f"#{applied_id} · Applied" in rendered_text(history_copy), timeout=UI_WAIT_SECONDS
    )
    await wait_until(lambda: not history_filter.expanded, timeout=UI_WAIT_SECONDS)
    assert "page 1" in rendered_text(page)
    assert history_frame.region == preferred_region
    assert history_controls.region.y == controls_y
    await wait_until(
        lambda: (
            "all statuses" in rendered_text(page)
            and not app.screen.query_one("#command-history-next", Button).disabled
        ),
        timeout=UI_WAIT_SECONDS,
    )
    app.screen.query_one("#command-history-next", Button).focus()


async def _assert_command_history_last_page_and_refresh(
    app: DashboardApp,
    pilot: Pilot[None],
    *,
    database: Database,
    clock: Clock,
    reader_clock: FakeClock,
    pending_id: int,
    home_screen: Widget,
    history_frame: Widget,
    history_controls: Widget,
    controls_y: int,
    history_scroll: VerticalScroll,
    preferred_region: Region,
) -> None:
    page = app.screen.query_one("#command-history-page", Static)
    history_copy = app.screen.query_one("#command-history-copy", Static)
    await focus(pilot, app.screen.query_one("#command-history-next", Button))
    await pilot.press("right")
    await wait_until(lambda: "page 2" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    assert history_frame.region == preferred_region
    assert history_controls.region.y == controls_y
    next_button = app.screen.query_one("#command-history-next", Button)
    assert not next_button.disabled, rendered_text(page)
    await focus(pilot, next_button)
    await pilot.press("left")
    await wait_until(lambda: "page 1" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    await pilot.press("right")
    await wait_until(lambda: "page 2" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    await pilot.press("right")
    await wait_until(lambda: "page 3" in rendered_text(page), timeout=UI_WAIT_SECONDS)
    assert history_frame.region == preferred_region
    assert history_controls.region.y == controls_y
    assert app.screen.query_one("#command-history-next", Button).disabled
    await pilot.press("right")
    assert "page 3" in rendered_text(page)
    assert f"#{pending_id} · Pending" in rendered_text(history_copy), (
        rendered_text(page),
        rendered_text(history_copy),
    )
    _assert_last_command_history_page(page)
    history_scroll.scroll_to(y=history_scroll.max_scroll_y, animate=False)
    await wait_until(
        lambda: history_scroll.scroll_y == history_scroll.max_scroll_y > 0, timeout=UI_WAIT_SECONDS
    )
    focus_before_refresh = app.focused
    await wait_until(reader_clock.has_pending_sleep, timeout=UI_WAIT_SECONDS)
    engine = database.connect_and_migrate()
    try:
        CommandQueue(engine, clock).mark_done(pending_id, {"effect": "applied once"})
    finally:
        engine.close()
    reader_clock.advance(DASHBOARD_CHANGE_POLL_SECONDS)
    await wait_until(
        lambda: (
            f"#{pending_id} · Applied" in rendered_text(history_copy)
            and "applied once" in rendered_text(history_copy)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await wait_until(
        lambda: history_scroll.scroll_y == history_scroll.max_scroll_y, timeout=UI_WAIT_SECONDS
    )
    assert app.focused is focus_before_refresh
    assert history_frame.region == preferred_region
    assert history_controls.region.y == controls_y
    await _resize_command_history_to_compact_and_close(
        app,
        pilot,
        home_screen=home_screen,
        frame=history_frame,
        controls=history_controls,
        scroll=history_scroll,
        controls_y=controls_y,
        preferred_region=preferred_region,
        reading_position=history_scroll.scroll_y,
        focused_widget=focus_before_refresh,
    )


async def test_command_history_pages_recover_and_refresh_an_older_pending_command(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader_clock = FakeClock(TEST_START)
    reader = StateReader(database, reader_clock)
    queue = CommandQueue(connection, clock)
    pending = queue.append(Stop())
    applied = queue.append(Stop())
    queue.mark_done(applied.id, {"effect": 0})
    for index in range(1, 51):
        applied = queue.append(Stop())
        queue.mark_done(applied.id, {"effect": index})

    try:
        app = build_dashboard_app(reader, project_dir, widget_names=[], clock=clock)
        async with app.run_test(size=_COMMAND_HISTORY_INITIAL_SIZE) as pilot:
            home_screen = app.screen
            await open_command_history(pilot)
            await wait_until(
                lambda: bool(app.screen.query("#command-history-page")), timeout=UI_WAIT_SECONDS
            )
            history_frame = app.screen.query_one("#command-history-frame")
            history_controls = app.screen.query_one("#command-history-controls")
            history_copy = app.screen.query_one("#command-history-copy", Static)
            history_scroll = app.screen.query_one("#command-history-scroll", VerticalScroll)
            await _assert_command_history_controls_reachable(
                app.screen,
                history_frame,
                history_controls,
            )
            await assert_popup_close_reachable(
                app.screen,
                close_selector="#command-history-close",
                frame_selector="#command-history-frame",
                body_selector="#command-history-scroll",
            )
            page = app.screen.query_one("#command-history-page", Static)
            await wait_until(lambda: "page 1" in rendered_text(page), timeout=UI_WAIT_SECONDS)
            preferred_region = history_frame.region
            controls_y = history_controls.region.y
            assert f"#{pending.id} · Pending" not in rendered_text(history_copy)
            await _assert_command_history_initial_shortcuts(
                app,
                pilot,
                page,
                history_copy,
                pending.id,
                history_controls=history_controls,
                controls_y=controls_y,
                history_frame=history_frame,
                preferred_region=preferred_region,
            )
            await _assert_command_history_filter_shortcuts(
                app,
                pilot,
                page,
                history_copy,
                applied.id,
                history_controls=history_controls,
                controls_y=controls_y,
                history_frame=history_frame,
                preferred_region=preferred_region,
            )
            assert history_frame.region == preferred_region
            await _assert_command_history_last_page_and_refresh(
                app,
                pilot,
                database=database,
                clock=clock,
                reader_clock=reader_clock,
                pending_id=pending.id,
                home_screen=home_screen,
                history_frame=history_frame,
                history_controls=history_controls,
                controls_y=controls_y,
                history_scroll=history_scroll,
                preferred_region=preferred_region,
            )
        for initial_size in (TINY_HOME_SIZE, SHORT_HOME_SIZE):
            await _assert_initial_command_history_size_restoration(
                reader,
                project_dir,
                connection,
                clock,
                initial_size,
                reader_clock=reader_clock,
            )
    finally:
        reader.close()


@pytest.mark.usefixtures("connection")
async def _assert_initial_command_history_size_restoration(
    reader: StateReader,
    project_dir: Path,
    connection: Connection,
    clock: Clock,
    initial_size: tuple[int, int],
    *,
    reader_clock: FakeClock,
) -> None:
    app = build_dashboard_app(reader, project_dir, widget_names=[], clock=clock)
    queue = CommandQueue(connection, clock)
    async with app.run_test(size=initial_size) as pilot:
        home_screen = app.screen
        await open_command_history(pilot)
        await wait_until(
            lambda: bool(app.screen.query("#command-history-page")), timeout=UI_WAIT_SECONDS
        )
        initial_geometry = await _assert_initial_history_pages(app, pilot)
        await _assert_initial_history_empty_size_restoration(
            app,
            pilot,
            initial_size,
            initial_geometry,
        )
        await _assert_initial_history_live_restoration(
            app,
            pilot,
            queue,
            initial_size,
            initial_geometry,
            reader_clock=reader_clock,
        )
        assert await pilot.click("#command-history-close")
        await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)


async def _assert_initial_history_pages(
    app: DashboardApp,
    pilot: Pilot[None],
) -> tuple[Region, int, int]:
    screen = app.screen
    frame = screen.query_one("#command-history-frame")
    controls = screen.query_one("#command-history-controls")
    body = screen.query_one("#command-history-scroll", VerticalScroll)
    copy = screen.query_one("#command-history-copy", Static)
    next_page = screen.query_one("#command-history-next", Button)
    await wait_until(lambda: body.virtual_size.height > 1, timeout=UI_WAIT_SECONDS)
    await _assert_command_history_controls_reachable(screen, frame, controls)
    _assert_command_history_title_visible(screen, frame)
    await assert_popup_close_reachable(
        screen,
        close_selector="#command-history-close",
        frame_selector="#command-history-frame",
        body_selector="#command-history-scroll",
    )
    initial_region = frame.region
    initial_controls_y = controls.region.y
    initial_content_height = body.virtual_size.height
    while not next_page.disabled:
        previous_content = rendered_text(copy)
        await focus(pilot, next_page)
        await pilot.press("right")
        await wait_until(
            lambda previous_content=previous_content: rendered_text(copy) != previous_content,
            timeout=UI_WAIT_SECONDS,
        )
        assert frame.region == initial_region
        assert controls.region.y == initial_controls_y
        await _assert_command_history_controls_reachable(screen, frame, controls)
        _assert_command_history_title_visible(screen, frame)
    assert body.virtual_size.height < initial_content_height
    return initial_region, initial_controls_y, initial_content_height


async def _assert_initial_history_empty_size_restoration(
    app: DashboardApp,
    pilot: Pilot[None],
    initial_size: tuple[int, int],
    initial_geometry: tuple[Region, int, int],
) -> None:
    screen = app.screen
    frame = screen.query_one("#command-history-frame")
    controls = screen.query_one("#command-history-controls")
    body = screen.query_one("#command-history-scroll", VerticalScroll)
    next_page = screen.query_one("#command-history-next", Button)
    initial_region, initial_controls_y, initial_content_height = initial_geometry
    await pilot.resize_terminal(*_COMMAND_HISTORY_INITIAL_SIZE)
    await wait_until(
        lambda: (
            app.size == _COMMAND_HISTORY_INITIAL_SIZE
            and frame.region.width > initial_region.width
            and frame.region.height > initial_region.height
            and frame.content_region.contains_region(controls.region)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    preferred_region = frame.region
    history_filter = cast("Select[str]", screen.query_one("#command-history-filter", Select))
    history_filter.value = CommandFeedbackStatus.REJECTED.value
    await wait_until(
        lambda: (
            history_filter.value == CommandFeedbackStatus.REJECTED.value
            and screen.query_one("#command-history-previous", Button).disabled
            and next_page.disabled
            and body.virtual_size.height < initial_content_height
        ),
        timeout=UI_WAIT_SECONDS,
    )
    assert frame.region == preferred_region
    await _assert_command_history_controls_reachable(screen, frame, controls)
    _assert_command_history_title_visible(screen, frame)
    await pilot.resize_terminal(*initial_size)
    await wait_until(
        lambda: (
            app.size == initial_size
            and frame.region.width < preferred_region.width
            and frame.region.height < preferred_region.height
            and frame.content_region.contains_region(controls.region)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    assert frame.region == initial_region
    assert controls.region.y == initial_controls_y
    _assert_command_history_title_visible(screen, frame)
    await pilot.resize_terminal(*_COMMAND_HISTORY_INITIAL_SIZE)
    await wait_until(lambda: frame.region == preferred_region, timeout=UI_WAIT_SECONDS)


async def _assert_initial_history_live_restoration(
    app: DashboardApp,
    pilot: Pilot[None],
    queue: CommandQueue,
    initial_size: tuple[int, int],
    initial_geometry: tuple[Region, int, int],
    *,
    reader_clock: FakeClock,
) -> None:
    screen = app.screen
    frame = screen.query_one("#command-history-frame")
    controls = screen.query_one("#command-history-controls")
    body = screen.query_one("#command-history-scroll", VerticalScroll)
    copy = screen.query_one("#command-history-copy", Static)
    initial_region, initial_controls_y, _ = initial_geometry
    preferred_region = frame.region
    history_filter = cast("Select[str]", screen.query_one("#command-history-filter", Select))
    next_page = screen.query_one("#command-history-next", Button)
    history_filter.value = "all"
    await wait_until(
        lambda: (
            history_filter.value == "all"
            and not next_page.disabled
            and body.virtual_size.height > 1
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await pilot.resize_terminal(*initial_size)
    await wait_until(
        lambda: (
            app.size == initial_size
            and frame.region == initial_region
            and frame.content_region.contains_region(controls.region)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await wait_until(reader_clock.has_pending_sleep, timeout=UI_WAIT_SECONDS)
    live_entry = queue.append(Stop())
    reader_clock.advance(DASHBOARD_CHANGE_POLL_SECONDS)
    await wait_until(
        lambda: f"#{live_entry.id} · Pending" in rendered_text(copy),
        timeout=UI_WAIT_SECONDS,
    )
    assert frame.region == initial_region
    assert controls.region.y == initial_controls_y
    _assert_command_history_title_visible(screen, frame)
    await pilot.resize_terminal(*_COMMAND_HISTORY_INITIAL_SIZE)
    await wait_until(
        lambda: (
            frame.region == preferred_region
            and f"#{live_entry.id} · Pending" in rendered_text(copy)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await _assert_command_history_controls_reachable(screen, frame, controls)
    _assert_command_history_title_visible(screen, frame)


async def _assert_list_paging(
    app: DashboardApp,
    pilot: Pilot[None],
    list_id: str,
    heading: Callable[[], str],
    *,
    first: str,
    paused: str,
    resumed: str,
) -> None:
    list_widget = app.screen.query_one(f"#{list_id}")
    await focus(pilot, list_widget)
    await wait_until(
        lambda: first in " ".join(list_rows(app.screen, list_id)), timeout=UI_WAIT_SECONDS
    )
    await pilot.press("pageup")
    assert resumed in heading()
    await pilot.press("pagedown")
    await wait_until(lambda: paused in heading(), timeout=UI_WAIT_SECONDS)
    assert first not in " ".join(list_rows(app.screen, list_id))
    await pilot.press("pagedown")
    assert paused in heading()
    await pilot.press("pageup")
    await wait_until(lambda: resumed in heading(), timeout=UI_WAIT_SECONDS)
    assert first in " ".join(list_rows(app.screen, list_id))


async def _assert_task_timeline_page_keys(app: DashboardApp, pilot: Pilot[None]) -> None:
    await _assert_list_paging(
        app,
        pilot,
        TASK_DETAIL_TIMELINE_LIST,
        lambda: fold_headline(app.screen, TASK_VIEW_EVIDENCE),
        first="Recorded page route evidence 1",
        paused="paused",
        resumed="following",
    )


async def _assert_task_relationship_page_keys(app: DashboardApp, pilot: Pilot[None]) -> None:
    heading = app.screen.query_one(f"#{TASK_DETAIL_RELATIONSHIPS}", Static)
    await _assert_list_paging(
        app,
        pilot,
        TASK_DETAIL_RELATED_LIST,
        lambda: plain_text(heading.content),
        first="Page route dependent 0",
        paused="page 2",
        resumed="page 1",
    )


async def test_task_detail_lists_page_with_page_keys_and_stop_at_boundaries(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Page route target")
    tasks = TaskStore(connection, clock)
    for index in range(TASK_PAGE_TEST_RELATIONSHIP_COUNT):
        dependent = seed_task(connection, clock, title=f"Page route dependent {index}")
        tasks.set_depends_on(dependent.id, (task.id,))
    events = EventLog(connection, clock)
    for index in range(TASK_PAGE_TEST_EVENT_COUNT):
        events.append(
            EventKind.TURN_FAILED,
            task_id=task.id,
            message=f"Recorded page route evidence {index}",
        )
    settings = load_settings(project_dir)
    dashboard = settings.dashboard.model_copy(
        update={"animations": False, "timeline_page_size": TASK_PAGE_TEST_TIMELINE_PAGE_SIZE}
    )
    settings = settings.model_copy(update={"dashboard": dashboard})
    reader = StateReader(database, clock)

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=[],
            focus_task=task.id,
            settings=settings,
            clock=clock,
        )
        async with app.run_test(size=(100, 34)) as pilot:
            await choose_details_entry(pilot, TASK_VIEW_EVIDENCE)
            panel = app.screen.query_one("#task-detail-panel", TaskDetailPanel)
            await wait_until(
                lambda: TASK_VIEW_EVIDENCE in panel.open_views, timeout=UI_WAIT_SECONDS
            )
            await _assert_task_timeline_page_keys(app, pilot)
            await choose_details_entry(pilot, TASK_VIEW_RELATIONSHIPS)
            await wait_until(
                lambda: TASK_VIEW_RELATIONSHIPS in panel.open_views, timeout=UI_WAIT_SECONDS
            )
            await _assert_task_relationship_page_keys(app, pilot)
    finally:
        reader.close()


async def _resize_command_history_to_compact_and_close(
    app: DashboardApp,
    pilot: Pilot[None],
    *,
    home_screen: Widget,
    frame: Widget,
    controls: Widget,
    scroll: VerticalScroll,
    controls_y: int,
    preferred_region: Region,
    reading_position: float,
    focused_widget: Widget | None,
) -> None:
    await pilot.resize_terminal(*COMPACT_HOME_SIZE)
    await wait_until(
        lambda: (
            app.size == COMPACT_HOME_SIZE
            and frame.content_region.contains_region(controls.region)
            and app.screen.region.contains_region(controls.region)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await assert_popup_close_reachable(
        app.screen,
        close_selector="#command-history-close",
        frame_selector="#command-history-frame",
        body_selector="#command-history-scroll",
    )
    assert frame.region.height < preferred_region.height
    assert scroll.max_scroll_y > 0
    await pilot.resize_terminal(*TINY_HOME_SIZE)
    await wait_until(
        lambda: (
            app.size == TINY_HOME_SIZE
            and frame.content_region.contains_region(controls.region)
            and app.screen.region.contains_region(controls.region)
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await assert_popup_close_reachable(
        app.screen,
        close_selector="#command-history-close",
        frame_selector="#command-history-frame",
        body_selector="#command-history-scroll",
    )
    previous = app.screen.query_one("#command-history-previous", Button)
    next_page = app.screen.query_one("#command-history-next", Button)
    close = app.screen.query_one("#command-history-close", Button)
    _assert_command_history_title_visible(app.screen, frame)
    assert frame.content_region.contains_region(close.region)
    assert previous.is_on_screen
    assert next_page.is_on_screen
    assert frame.region.height < preferred_region.height
    assert await pilot.click(previous)
    await wait_until(
        lambda: (
            "#32 · Applied" in rendered_text(app.screen.query_one("#command-history-copy", Static))
        ),
        timeout=UI_WAIT_SECONDS,
    )
    assert await pilot.click(next_page)
    await wait_until(
        lambda: (
            "#12 · Applied" in rendered_text(app.screen.query_one("#command-history-copy", Static))
        ),
        timeout=UI_WAIT_SECONDS,
    )
    await pilot.resize_terminal(*_COMMAND_HISTORY_INITIAL_SIZE)
    await wait_until(
        lambda: app.size == _COMMAND_HISTORY_INITIAL_SIZE and frame.region == preferred_region,
        timeout=UI_WAIT_SECONDS,
    )
    await wait_until(lambda: scroll.scroll_y == reading_position, timeout=UI_WAIT_SECONDS)
    await wait_until(lambda: app.focused is focused_widget, timeout=UI_WAIT_SECONDS)
    assert frame.region == preferred_region
    assert controls.region.y == controls_y
    assert await pilot.click("#command-history-close")
    await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)


async def _assert_command_history_controls_reachable(
    screen: Widget,
    frame: Widget,
    controls: Widget,
) -> None:
    await wait_until(
        lambda: (
            frame.has_class("stable")
            and frame.content_region.contains_region(controls.region)
            and screen.region.contains_region(controls.region)
        ),
        timeout=UI_WAIT_SECONDS,
    )


def _assert_command_history_title_visible(screen: Widget, frame: Widget) -> None:
    title = screen.query_one("#command-history-title", Label)
    header = screen.query_one("#command-history-header", Horizontal)
    assert title.is_on_screen
    assert rendered_widget_lines(title)
    assert header.region.contains_region(title.region)
    assert frame.content_region.contains_region(title.region)
