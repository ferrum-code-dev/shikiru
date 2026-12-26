from __future__ import annotations

import logging
from typing import TYPE_CHECKING, cast

import pytest
from textual.containers import VerticalScroll
from textual.widgets import (
    Button,
    Collapsible,
    ListView,
    Static,
)

from shikiru.agents.contracts import Rung
from shikiru.clock import SystemClock
from shikiru.config.loader import load_settings
from shikiru.dashboard.palette import PaletteScreen
from shikiru.domain.commands import (
    DismissFault,
    ResolutionKind,
)
from shikiru.domain.escalation import options_for
from shikiru.domain.events import EventKind
from shikiru.domain.quota_scopes import agent_scope
from shikiru.domain.steps import Transition
from shikiru.domain.tasks import EscalationReason, Hold, Role, Status
from shikiru.engine.daemon import EngineLock, engine_is_running
from shikiru.engine.fault_reporter import FaultReporter
from shikiru.engine.handlers import DismissFaultHandler, HandlerRegistry
from shikiru.errors import CommandFailed
from shikiru.operator.commands import AckStatus, OperatorCommands
from shikiru.operator.queries import OperatorQueries
from shikiru.paths import engine_lock_path
from shikiru.plugins.widgets.escalations import EscalationsPanel
from shikiru.plugins.widgets.faults import FaultCard, FaultsPanel
from shikiru.store.commands import CommandQueue
from shikiru.store.escalations import EscalationStore
from shikiru.store.events import EventLog
from shikiru.store.reader import DASHBOARD_CHANGE_POLL_SECONDS, StateReader
from shikiru.store.runs import RunStore
from shikiru.store.tasks import TaskStore
from shikiru.ui.tokens import STEEL_BLUE
from tests.support.actions import (
    actions_screen,
    open_row,
    popup_screen,
    structure,
)
from tests.support.cells import foregrounds
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import (
    StubServices,
    open_project_diagnostics,
)
from tests.support.escalations import (
    operator_services,
    resolution_factory,
    resolution_title,
    wait_for_resolution,
)
from tests.support.store import seed_task
from tests.support.waiting import (
    UI_WAIT_SECONDS,
    leave_app,
    wait_until,
)

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.dashboard.app import (
        DashboardApp,
    )
    from shikiru.dashboard.contract import (
        PaletteRequest,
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
    rendered_text,
    rendered_widget_lines,
    unexpected_pane_selection,
    wait_for_actions,
)

_HOME_REVIEW_SIZES = (WIDE_HOME_SIZE, COMPACT_HOME_SIZE)


async def test_fault_card_dismissal_queues_the_fault_event_and_updates_the_open_count(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    events = EventLog(connection, clock)
    reporter = FaultReporter(
        events=events,
        clock=clock,
        settings=load_settings(project_dir).orchestration.faults,
        logger=logging.getLogger("dashboard-fault-dismissal-test"),
    )
    reporter.report(
        CommandFailed(("tmux",), 1, "session disappeared"), scope="layout", task_id=None
    )
    (fault,) = events.since(0, kinds=[EventKind.ENGINE_FAULT])
    queue = CommandQueue(connection, clock)
    commands = OperatorCommands(queue, clock, engine_up=lambda: False)

    async def dismiss_fault(scope: str, task_id: str | None, fault_event_id: int) -> None:
        ack = await commands.dismiss_fault(scope, task_id, fault_event_id)
        assert ack.status is AckStatus.QUEUED

    app = build_dashboard_app(
        reader,
        project_dir,
        widget_names=["resources", "faults"],
        clock=clock,
        dismiss_fault=dismiss_fault,
    )
    try:
        async with app.run_test(size=STANDARD_HOME_SIZE) as pilot:
            await open_project_diagnostics(pilot)
            faults = app.screen.query_one("#faults", FaultsPanel)
            await wait_until(lambda: faults.display, timeout=UI_WAIT_SECONDS)
            card = faults.query_one(FaultCard)
            button = card.query_one(Button)
            details = card.query_one(Collapsible)
            children = list(card.children)
            assert rendered_text(button) == "Dismiss fault"
            assert "Dismiss fault" in button.render_line(0).text
            assert children.index(button) + 1 == children.index(details)

            await pilot.click(button)
            await wait_until(lambda: bool(queue.pending()), timeout=UI_WAIT_SECONDS)
            (queued,) = queue.pending()
            assert isinstance(queued.command, DismissFault)
            assert queued.command.fault_event_id == fault.id
            result = await HandlerRegistry([DismissFaultHandler(reporter)]).handle(queued.command)
            queue.mark_done(queued.id, result)

            await wait_until(lambda: not faults.display, timeout=UI_WAIT_SECONDS)
            assert "Faults · 0" in rendered_text(faults.query_one(Static))
    finally:
        reader.close()


@pytest.mark.parametrize("size", _HOME_REVIEW_SIZES)
async def test_home_status_keeps_stopped_engine_fault_context_without_escalations_plugin(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Fault remains visible")
    EventLog(connection, clock).append(
        EventKind.ENGINE_FAULT,
        task_id=task.id,
        message="resource sample failed: host sample failed",
        data={
            "scope": "resource sample",
            "error": "host sample failed",
            "recoverable": True,
            "repeat": 2,
        },
    )
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=["header"], clock=clock)
        async with app.run_test(size=size):
            header = app.query_one("#header", Static)
            status = app.query_one("#escalations", Static)
            await wait_until(
                lambda: (
                    "Engine stopped" in " ".join(rendered_widget_lines(header))
                    and "host sample failed" in rendered_text(status)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            assert "host sample failed" not in rendered_text(header)
            visible_status = " ".join(" ".join(rendered_widget_lines(status)).split())
            assert "host sample failed" in visible_status
            assert "Engine stopped" in visible_status
    finally:
        reader.close()


@pytest.mark.parametrize("size", _HOME_REVIEW_SIZES)
async def test_home_attention_tracks_owned_held_and_engine_state_changes(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock, reader_clock = FakeClock(TEST_START), FakeClock(TEST_START)
    services = StubServices(engine_running=True)
    paused = seed_task(connection, clock, title="Paused task")
    owned = seed_task(connection, clock, title="Owned task")
    runs = RunStore(connection, clock)
    run = runs.start(owned.id, Role.LEADER, Rung("codex", "gpt-6-luna", "high"))
    runs.mark_taken_over(run.id)
    tasks = TaskStore(connection, clock)
    tasks.set_holds(paused.id, frozenset({Hold.PAUSED}))
    tasks.set_holds(owned.id, frozenset({Hold.INTERVENTION}))
    reader = StateReader(database, reader_clock)
    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue", "escalations"],
            services=services,
            clock=clock,
        )
        async with app.run_test(size=size) as pilot:
            attention = app.query_one("#escalations", EscalationsPanel)
            await wait_until(
                lambda: (
                    "Operator owns" in rendered_text(_focus_attention_row(attention))
                    and "intervention" in rendered_text(_focus_attention_row(attention))
                    and "paused" in rendered_text(_focus_attention_row(attention))
                ),
                timeout=UI_WAIT_SECONDS,
            )
            visible_status = " ".join(rendered_widget_lines(_focus_attention_row(attention)))
            assert "Operator owns" in visible_status
            assert "intervention" in visible_status
            assert "paused" in visible_status
            assert all(task_id in visible_status for task_id in (owned.id, paused.id))
            assert "automation held" not in visible_status
            attention.activate_attention()
            app.query_one("#task-browser-list", ListView).focus()
            assert attention.display

            services.engine_running = False
            await wait_until(reader_clock.has_pending_sleep, timeout=UI_WAIT_SECONDS)
            EventLog(connection, clock).append(EventKind.ENGINE_STOPPED, message="stopped")
            reader_clock.advance(DASHBOARD_CHANGE_POLL_SECONDS)

            def stopped_state_visible() -> bool:
                visible = " ".join(rendered_widget_lines(_focus_attention_row(attention)))
                return all(
                    value in visible
                    for value in (
                        "No decision needed",
                        owned.id,
                        paused.id,
                        "intervention",
                        "paused",
                    )
                )

            await wait_until(stopped_state_visible, timeout=UI_WAIT_SECONDS)
            visible_status = " ".join(rendered_widget_lines(_focus_attention_row(attention)))
            assert "intervention" in visible_status
            assert "paused" in visible_status
            assert all(task_id in visible_status for task_id in (owned.id, paused.id))
            assert "automation held" not in visible_status
            assert "Engine stopped" not in visible_status
            assert "Automation continues" not in rendered_text(_focus_attention_row(attention))
            assert attention.display
            if size == COMPACT_HOME_SIZE:
                panels = attention.query_one("#escalation-panels", VerticalScroll)
                attention.focus()
                await wait_until(lambda: panels.max_scroll_y > 0, timeout=UI_WAIT_SECONDS)
                await pilot.press("down")
                await wait_until(lambda: panels.scroll_y > 0, timeout=UI_WAIT_SECONDS)
    finally:
        reader.close()


def _focus_attention_row(attention: EscalationsPanel) -> Static:
    return attention.query_one("#escalation-panels", VerticalScroll).query_one(Static)


@pytest.mark.parametrize("size", _HOME_REVIEW_SIZES)
async def test_home_quiet_status_reports_running_unblocked_engine(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    del connection
    project_dir = write_minimal_project(tmp_path)
    services = StubServices(engine_running=True)
    clock = FakeClock(TEST_START)
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue", "escalations"],
            services=services,
            clock=clock,
        )
        async with app.run_test(size=size):
            attention = app.query_one("#escalations", EscalationsPanel)
            status = _focus_attention_row(attention)
            await wait_until(
                lambda: "No decisions needed" in rendered_text(status),
                timeout=UI_WAIT_SECONDS,
            )
            visible_status = " ".join(rendered_widget_lines(status))
            assert "No decisions needed" in visible_status
            assert "Automation continues" not in visible_status
            assert "Engine running" not in visible_status
    finally:
        reader.close()


@pytest.mark.usefixtures("colour_terminal")
@pytest.mark.parametrize("size", _HOME_REVIEW_SIZES)
async def test_focus_attention_shows_the_decision_status_row(
    database: Database, connection: Connection, tmp_path: Path, size: tuple[int, int]
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Choose retry behavior")
    TaskStore(connection, clock).apply_transition(
        task.id,
        Transition.stay(task, step=task.step, status=Status.ESCALATED),
    )
    unrelated_held = seed_task(connection, clock, title="Unrelated paused task")
    TaskStore(connection, clock).set_holds(unrelated_held.id, frozenset({Hold.PAUSED}))
    escalation = EscalationStore(connection, clock).open(
        task.id,
        step=task.step,
        reason=EscalationReason.DECISION_REQUIRED,
        headline="Choose whether to retry",
        packet_path=".shikiru/escalations/missing-packet.md",
        options=options_for(EscalationReason.DECISION_REQUIRED),
    )
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=["escalations"], clock=clock)
        async with app.run_test(size=size):
            attention = app.query_one("#escalations", EscalationsPanel)
            await wait_until(lambda: attention.display, timeout=UI_WAIT_SECONDS)
            row = attention.query_one("#escalation-panels", VerticalScroll).query_one(Static)
            visible_status = " ".join(rendered_widget_lines(row))
            assert escalation.id in visible_status
            assert "Enter send instructions" in visible_status
            assert set(foregrounds(row, "Enter")) == {STEEL_BLUE}
            assert STEEL_BLUE not in foregrounds(row, "send instructions")
            assert "Engine stopped" in visible_status
            status_lines = rendered_widget_lines(row)
            assert "paused" not in status_lines[0]
            assert any(unrelated_held.id in line and "paused" in line for line in status_lines)
    finally:
        reader.close()


async def test_home_bar_shows_the_first_decision_of_a_task_and_the_next_once_it_is_resolved(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader_clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Choose between the two decisions")
    TaskStore(connection, clock).apply_transition(
        task.id,
        Transition.stay(task, step=task.step, status=Status.ESCALATED),
    )
    escalations = EscalationStore(connection, clock)
    decisions = tuple(
        escalations.open(
            task.id,
            step=task.step,
            reason=EscalationReason.DECISION_REQUIRED,
            headline=f"{task.id} · {headline}",
            packet_path=f".shikiru/escalations/{index}-missing.md",
            options=options_for(EscalationReason.DECISION_REQUIRED),
        )
        for index, headline in enumerate(("First decision", "Second decision"))
    )
    queue = CommandQueue(connection, clock)
    for command in queue.pending():
        queue.mark_done(command.id)
    reader = StateReader(database, reader_clock)
    commands, queries, _ = operator_services(connection, reader, clock, project_dir)

    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue", "escalations"],
            resolution_screen=resolution_factory(commands, queries, clock, reader),
            clock=clock,
        )
        async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
            home_screen = app.screen
            task_list = app.query_one("#task-browser-list", ListView)
            attention = app.query_one("#escalations", EscalationsPanel)
            row = attention.query_one("#escalation-panels", VerticalScroll).query_one(Static)
            await wait_until(
                lambda: app.focused is task_list and decisions[0].id in rendered_text(row),
                timeout=UI_WAIT_SECONDS,
            )
            assert decisions[1].id not in rendered_text(row)
            await pilot.press("enter")
            title = resolution_title(await wait_for_resolution(app))
            assert decisions[0].id in title
            assert queue.pending() == []

            await pilot.press("escape")
            await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)
            await pilot.click(row)
            assert decisions[0].id in resolution_title(await wait_for_resolution(app))
            assert queue.pending() == []

            await pilot.press("escape")
            await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)
            await wait_until(reader_clock.has_pending_sleep, timeout=UI_WAIT_SECONDS)
            escalations.resolve(decisions[0].id, ResolutionKind.CANCEL.value)
            reader_clock.advance(DASHBOARD_CHANGE_POLL_SECONDS)
            await wait_until(
                lambda: (
                    decisions[1].id in rendered_text(row)
                    and decisions[0].id not in rendered_text(row)
                ),
                timeout=UI_WAIT_SECONDS,
            )
    finally:
        reader.close()


async def test_dashboard_engine_action_tracks_lock_and_refuses_a_stale_stop(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = SystemClock()
    reader = StateReader(database, clock)
    settings = load_settings(project_dir)
    lock_path = engine_lock_path(project_dir)
    lock = EngineLock(lock_path)
    lock.acquire()

    def engine_up() -> bool:
        return engine_is_running(lock_path)

    queue = CommandQueue(connection, clock)
    commands = OperatorCommands(queue, clock, engine_up=engine_up)
    queries = OperatorQueries(
        reader,
        project=settings.project.name,
        project_root=project_dir,
        engine_up=engine_up,
        max_parallel=settings.orchestration.max_parallel,
        pr_check_max_attempts=settings.orchestration.pr_check_max_attempts,
        clock=clock,
        settings=settings,
        quota_scope_of=agent_scope,
    )
    active_apps: list[DashboardApp] = []

    async def open_palette_context(request: PaletteRequest) -> None:
        if request.action is None:
            screen = actions_screen(
                commands,
                queries,
                reader,
                unexpected_pane_selection,
                request,
                engine_state_refresh_hz=settings.dashboard.motion.refresh_hz,
            )
        else:
            screen = popup_screen(
                commands,
                queries,
                reader,
                unexpected_pane_selection,
                request,
            )
        await active_apps[0].push_screen(screen)

    try:
        first_app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=[],
            open_palette_context=open_palette_context,
            clock=clock,
        )
        active_apps[:] = [first_app]
        async with first_app.run_test(size=(120, 40)) as pilot:
            await pilot.press("ctrl+p")
            listing = await wait_for_actions(first_app)
            await wait_until(lambda: "Stop engine" in structure(listing), timeout=UI_WAIT_SECONDS)
            lock.release()
            await wait_until(lambda: "Start engine" in structure(listing), timeout=UI_WAIT_SECONDS)
            lock.acquire()
            await wait_until(lambda: "Stop engine" in structure(listing), timeout=UI_WAIT_SECONDS)
            await open_row(pilot, listing, "Stop engine")
            await wait_until(
                lambda: isinstance(first_app.screen, PaletteScreen), timeout=UI_WAIT_SECONDS
            )
            popup = cast("PaletteScreen", first_app.screen)
            stop_button = popup.query_one("#palette-submit", Button)
            await wait_until(lambda: not stop_button.disabled, timeout=UI_WAIT_SECONDS)
            lock.release()
            await pilot.press("enter")
            await pilot.press("enter")
            await wait_until(
                lambda: bool(rendered_text(popup.query_one("#palette-result", Static))),
                timeout=UI_WAIT_SECONDS,
            )
            assert queue.pending() == []
            await leave_app(first_app)
    finally:
        if engine_up():
            lock.release()
        reader.close()


@pytest.mark.parametrize("widget_names", [["header"], ["escalations"]])
async def test_project_fault_attention_without_faults_extension_opens_existing_history(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    widget_names: list[str],
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    EventLog(connection, clock).append(
        EventKind.ENGINE_FAULT,
        task_id=None,
        message="project engine stopped after a recorded fault",
        data={
            "scope": "engine",
            "error": "engine stopped with a recoverable fault",
            "recoverable": True,
            "repeat": 1,
        },
    )
    reader = StateReader(database, clock)
    queue = CommandQueue(connection, clock)
    try:
        app = build_dashboard_app(reader, project_dir, widget_names=widget_names, clock=clock)
        async with app.run_test(size=STANDARD_HOME_SIZE) as pilot:
            attention = app.query_one("#escalations")
            attention_text = (
                attention.query_one("#escalation-panels", VerticalScroll).query_one(Static)
                if isinstance(attention, EscalationsPanel)
                else attention
            )
            await wait_until(
                lambda: "engine fault" in rendered_text(cast("Static", attention_text)),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.click("#escalations")
            await wait_until(
                lambda: bool(app.screen.query("#command-history-page")),
                timeout=UI_WAIT_SECONDS,
            )
            history_screen = app.screen
            history_scroll = history_screen.query_one("#command-history-scroll", VerticalScroll)
            history_copy = history_screen.query_one("#command-history-copy", Static)
            assert history_scroll.region.height <= history_copy.region.height
            assert queue.pending() == []
            assert reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count == 0
            await pilot.press("escape")
            await wait_until(
                lambda: app.screen.query_one("#workspace-command-status", Button).display,
                timeout=UI_WAIT_SECONDS,
            )
    finally:
        reader.close()


async def test_stopped_project_attention_without_rows_opens_command_history(
    database: Database,
    connection: Connection,
    tmp_path: Path,
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    reader = StateReader(database, clock)
    queue = CommandQueue(connection, clock)
    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["header"],
            services=StubServices(engine_running=False),
            clock=clock,
        )
        async with app.run_test(size=STANDARD_HOME_SIZE) as pilot:
            attention = app.query_one("#escalations", Static)
            await wait_until(
                lambda: "No decisions needed" in rendered_text(attention),
                timeout=UI_WAIT_SECONDS,
            )
            assert "Engine stopped" not in rendered_text(attention)
            await pilot.click(attention)
            await wait_until(
                lambda: bool(app.screen.query("#command-history-page")),
                timeout=UI_WAIT_SECONDS,
            )
            history_screen = app.screen
            history_scroll = history_screen.query_one("#command-history-scroll", VerticalScroll)
            history_copy = history_screen.query_one("#command-history-copy", Static)
            assert history_scroll.region.height <= history_copy.region.height
            assert queue.pending() == []
    finally:
        reader.close()


async def test_project_engine_fault_bar_has_no_action_hint_and_opens_the_faults_popup(
    database: Database, connection: Connection, tmp_path: Path
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    EventLog(connection, clock).append(
        EventKind.ENGINE_FAULT,
        task_id=None,
        message="base push main failed",
        data={
            "scope": "base push main",
            "error": "CommandFailed",
            "recoverable": True,
            "repeat": 1276,
        },
    )
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(
            reader, project_dir, widget_names=["header", "faults"], clock=clock
        )
        async with app.run_test(size=STANDARD_HOME_SIZE) as pilot:
            status = app.query_one("#escalations", Static)
            await wait_until(
                lambda: "base push main" in rendered_text(status),
                timeout=UI_WAIT_SECONDS,
            )
            assert "Ctrl+P" not in rendered_text(status)
            assert await pilot.click("#escalations")
            await wait_until(
                lambda: bool(app.screen.query("#context-widget-title")),
                timeout=UI_WAIT_SECONDS,
            )
            title = app.screen.query_one("#context-widget-title", Static)
            assert rendered_text(title) == "Faults"
            assert bool(app.screen.query("#faults"))
    finally:
        reader.close()
