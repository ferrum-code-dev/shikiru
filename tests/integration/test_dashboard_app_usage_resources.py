from __future__ import annotations

import os
from itertools import pairwise
from typing import TYPE_CHECKING, cast

import psutil
import pytest
from rich.cells import cell_len
from textual.containers import Horizontal, VerticalScroll
from textual.events import MouseScrollDown
from textual.widgets import (
    ListItem,
    ListView,
    Static,
)

from shikiru.agents.contracts import (
    BILLING_MODE_SUBSCRIPTION,
    BILLING_SOURCE_OPERATOR_CONFIG,
    BillingDeclaration,
    Rung,
)
from shikiru.clock import SystemClock
from shikiru.config.loader import load_settings
from shikiru.dashboard.contract import (
    DiagnosticSampleState,
    ResourceView,
)
from shikiru.dashboard.detail import TaskDetailPanel
from shikiru.domain.scheduling import WaitReason
from shikiru.domain.steps import Step, Transition
from shikiru.domain.tasks import Hold, Mode, Role, Status
from shikiru.plugins.widgets.escalations import EscalationsPanel
from shikiru.process import identify_pid
from shikiru.store.reader import StateReader
from shikiru.store.runs import RunStore
from shikiru.store.tasks import TaskStore
from shikiru.telemetry.resources import ResourceProcessRoots, ResourceSampler
from shikiru.ui.compact import format_cpu_pct
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import (
    StubServices,
    focus,
)
from tests.support.render import plain_text
from tests.support.resource_agent import resource_services, start_resource_agent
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
    from shikiru.dashboard.services import DashboardServices
    from shikiru.store.database import Database
    from tests.support.store import Connection
    from tests.support.tmux import TmuxServer
from tests.integration.dashboard_app_support import (
    COMMAND_HISTORY_TEST_LIMIT,
    COMPACT_HOME_SIZE,
    MEASURED_HOME_SIZE,
    STANDARD_HOME_SIZE,
    TEST_START,
    TINY_HOME_SIZE,
    WIDE_HOME_SIZE,
    WIDE_SHORT_HOME_SIZE,
    build_dashboard_app,
    exported_screen_text,
    record_mixed_billing,
    rendered_text,
    rendered_widget_lines,
)

_SHORT_WIDE_HOME_SIZE = (80, 24)


_MIN_WIDE_TASK_LIST_ROWS = 9


_MIN_SHORT_WIDE_TASK_LIST_ROWS = 5


def _seed_primary_usage(connection: Connection, clock: Clock) -> tuple[str, RunStore]:
    primary = seed_task(
        connection,
        clock,
        title="Visible attention and usage",
        mode=Mode.IMPLEMENT,
    )
    TaskStore(connection, clock).apply_transition(
        primary.id,
        Transition.stay(primary, step=Step.IMPLEMENT, status=Status.RUNNING),
    )
    runs = RunStore(connection, clock)
    record_mixed_billing(runs, primary.id)
    return primary.id, runs


@pytest.mark.parametrize("size", [WIDE_SHORT_HOME_SIZE, TINY_HOME_SIZE])
async def test_home_usage_remains_reachable_at_short_and_tiny_sizes(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    _seed_primary_usage(connection, clock)
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["header", "usage"],
            services=StubServices(),
            clock=clock,
        )
        async with app.run_test(size=size):
            root = app.query_one("#focus-root", VerticalScroll)
            header = app.query_one("#header", Static)
            usage = app.query_one("#usage", Static)
            assert header.region.overlaps(root.scrollable_content_region)

            scrollable = (
                root if size == TINY_HOME_SIZE else app.query_one("#focus-readouts", VerticalScroll)
            )
            assert scrollable.max_scroll_y > 0
            scrollable.scroll_to_widget(usage, top=True, animate=False, immediate=True)
            await wait_until(
                lambda: usage.region.overlaps(scrollable.scrollable_content_region),
                timeout=UI_WAIT_SECONDS,
            )
    finally:
        reader.close()


def _seed_home_task_rows(
    connection: Connection,
    clock: Clock,
    primary_task_id: str,
    runs: RunStore,
) -> tuple[tuple[str, ...], str, str, str]:
    tasks = TaskStore(connection, clock)
    verifying = seed_task(connection, clock, title="Verify the implementation", mode=Mode.IMPLEMENT)
    tasks.apply_transition(
        verifying.id,
        Transition.stay(verifying, step=Step.VERIFY, status=Status.RUNNING),
    )
    waiting = seed_task(connection, clock, title="Wait for dependency", mode=Mode.IMPLEMENT)
    tasks.set_depends_on(waiting.id, (primary_task_id,))
    tasks.set_wait_reason(waiting.id, WaitReason.DEPENDENCY)
    paused = seed_task(connection, clock, title="Paused follow-up", mode=Mode.IMPLEMENT)
    tasks.set_holds(paused.id, frozenset({Hold.PAUSED}))
    owned = seed_task(connection, clock, title="Operator-owned follow-up", mode=Mode.IMPLEMENT)
    owned_run = runs.start(
        owned.id,
        Role.LEADER,
        Rung("claude", "sonnet", "medium"),
        billing_declaration=BillingDeclaration(
            BILLING_MODE_SUBSCRIPTION,
            BILLING_SOURCE_OPERATOR_CONFIG,
        ),
    )
    runs.mark_taken_over(owned_run.id)
    tasks.set_holds(owned.id, frozenset({Hold.INTERVENTION}))
    queued = seed_task(connection, clock, title="Queued follow-up")
    completed = seed_task(connection, clock, title="Completed follow-up")
    tasks.apply_transition(
        completed.id,
        Transition.stay(completed, step=None, status=Status.DONE),
    )
    active_task_ids = (primary_task_id, verifying.id, waiting.id, paused.id, owned.id, queued.id)
    return active_task_ids, completed.id, paused.id, owned.id


def _home_review_services(
    project_dir: Path,
    clock: Clock,
    *,
    engine_pid: int | None = None,
    engine_running: bool = True,
) -> StubServices:
    settings = load_settings(project_dir)
    root_identity = identify_pid(engine_pid) if engine_pid is not None else None
    sampler = ResourceSampler(clock, lambda: settings.orchestration.resources)
    roots = ResourceProcessRoots((root_identity,) if root_identity is not None else (), ())
    resource_snapshot = sampler.sample_process_roots(roots)
    services = StubServices(engine_running=engine_running)
    services.resource_observation = ResourceView(
        host_cpu_pct=resource_snapshot.host_cpu_pct,
        host_ram_used_pct=resource_snapshot.host_ram_used_pct,
        free_ram_gb=resource_snapshot.free_ram_gb,
        instance_cpu_pct=resource_snapshot.instance_cpu_pct,
        instance_rss_gb=resource_snapshot.instance_rss_gb,
        sampled_at=resource_snapshot.sampled_at,
        state=(
            DiagnosticSampleState.AVAILABLE
            if resource_snapshot.instance_cpu_pct is not None
            else DiagnosticSampleState.EMPTY
        ),
        host_ram_used_bytes=resource_snapshot.host_ram_used_bytes,
        host_ram_total_bytes=resource_snapshot.host_ram_total_bytes,
        shikiru_cpu_pct=resource_snapshot.shikiru_cpu_pct,
        shikiru_rss_gb=resource_snapshot.shikiru_rss_gb,
        agents_cpu_pct=resource_snapshot.agents_cpu_pct,
        agents_rss_gb=resource_snapshot.agents_rss_gb,
        shikiru_process_tree_empty=resource_snapshot.shikiru_process_tree_empty,
        agents_process_tree_empty=resource_snapshot.agents_process_tree_empty,
    )
    return services


async def _assert_mixed_home_readouts(app: DashboardApp) -> None:
    readouts = app.query_one("#focus-readouts", VerticalScroll)
    identity = app.query_one("#header", Static)
    usage = app.query_one("#usage", Static)
    resources = app.query_one("#resources", Static)
    attention = app.query_one("#escalations", EscalationsPanel)
    attention_rows = attention.query_one("#escalation-panels", VerticalScroll)
    await wait_until(
        lambda: (
            "2.7k tokens" in " ".join(rendered_widget_lines(usage))
            and attention.display
            and "Operator owns" in rendered_text(attention_rows.query_one(Static))
            and "paused" in rendered_text(attention_rows.query_one(Static))
        ),
        timeout=UI_WAIT_SECONDS,
    )
    primary = (identity, usage, resources)
    assert all(widget.region.y >= readouts.region.y for widget in primary)
    if app.size == _SHORT_WIDE_HOME_SIZE:
        for widget in primary:
            readouts.scroll_to_widget(widget, animate=False, immediate=True)
            await wait_until(
                lambda widget=widget: widget.region.bottom <= readouts.region.bottom,
                timeout=UI_WAIT_SECONDS,
            )
        readouts.scroll_to(y=0, animate=False, immediate=True)
    else:
        assert readouts.scroll_y == 0
        assert all(widget.is_on_screen for widget in primary)
        assert all(widget.region.bottom <= readouts.region.bottom for widget in primary), (
            f"readouts={readouts.region}, "
            f"widgets={[(widget.id, widget.region) for widget in primary]}, "
            f"header={rendered_widget_lines(identity)}"
        )
    assert attention.region.bottom <= app.query_one("#focus-main", Horizontal).region.y
    minimum_list_rows = (
        _MIN_SHORT_WIDE_TASK_LIST_ROWS
        if app.size == _SHORT_WIDE_HOME_SIZE
        else _MIN_WIDE_TASK_LIST_ROWS
    )
    assert app.query_one("#task-browser-list", ListView).region.height >= minimum_list_rows

    identity_text = " ".join(rendered_widget_lines(identity))
    usage_text = " ".join(rendered_widget_lines(usage))
    resource_text = " ".join(rendered_widget_lines(resources))
    attention_text = " ".join(rendered_widget_lines(attention_rows.query_one(Static)))
    assert "Engine running" in identity_text
    assert "2.7k tokens" in usage_text
    assert "$0.42 API" in usage_text
    assert "2 costs unreported" in usage_text
    assert "API-equiv. est. $0.11" not in usage_text
    assert "subscription agent" not in usage_text
    assert all(cell_len(line) <= usage.region.width for line in rendered_widget_lines(usage))
    assert "Host" in resource_text
    assert "Shikiru process tree is empty" in resource_text
    assert "Agents process tree is empty" in resource_text
    assert "Operator owns" in attention_text


async def _assert_mixed_home_task_rows(
    app: DashboardApp,
    row_ids: tuple[tuple[str, ...], str, str, str],
    size: tuple[int, int],
) -> None:
    active_task_ids, completed_task_id, paused_task_id, owned_task_id = row_ids
    task_list = app.query_one("#task-browser-list", ListView)
    recent_list = app.query_one("#task-browser-recent-list", ListView)
    await wait_until(
        lambda: all(
            app.query_one(f"#task-row-{task_id}", ListItem).region.height > 0
            for task_id in active_task_ids
        ),
        timeout=UI_WAIT_SECONDS,
    )
    active_rows = tuple(
        app.query_one(f"#task-row-{task_id}", ListItem) for task_id in active_task_ids
    )
    active_gaps = tuple(
        following.region.y - current.region.bottom for current, following in pairwise(active_rows)
    )
    assert all(gap == 1 for gap in active_gaps), active_gaps
    recent_heading = app.query_one("#task-browser-recent-heading", Horizontal)
    recent_task = app.query_one(f"#task-row-{completed_task_id}", ListItem)
    assert recent_heading.display
    assert recent_heading.region.y < recent_task.region.y
    assert recent_task.parent is recent_list
    item_ids = {item.id for item in task_list.children}
    assert all(f"task-row-{task_id}" in item_ids for task_id in active_task_ids)
    selected_item = app.query_one(f"#task-row-{active_task_ids[1]}", ListItem)
    assert task_list.highlighted_child is selected_item
    if size == _SHORT_WIDE_HOME_SIZE or any(
        not item.region.overlaps(task_list.scrollable_content_region) for item in active_rows
    ):
        assert app.query_one("#focus-main", Horizontal).has_class("wide")
        if size == _SHORT_WIDE_HOME_SIZE:
            assert app.query_one("#task-detail-panel", TaskDetailPanel).display

        def last_row_is_scrolled_into_view() -> bool:
            task_list.scroll_to_widget(active_rows[-1], animate=False, immediate=True)
            return active_rows[-1].region.overlaps(task_list.scrollable_content_region)

        await wait_until(last_row_is_scrolled_into_view, timeout=UI_WAIT_SECONDS)
        assert task_list.highlighted_child is selected_item
    else:
        assert all(
            item.region.overlaps(task_list.scrollable_content_region) for item in active_rows
        ), (
            size,
            task_list.region,
            task_list.scrollable_content_region,
            tuple((item.id, item.region) for item in active_rows),
        )
    assert recent_task.region.bottom <= recent_list.region.bottom
    attention = app.query_one("#escalations", EscalationsPanel)
    attention_row = attention.query_one("#escalation-panels", VerticalScroll).query_one(Static)
    attention_text = " ".join(rendered_widget_lines(attention_row))
    assert "Operator owns" in attention_text
    assert owned_task_id in attention_text
    assert paused_task_id in attention_text


@pytest.mark.parametrize(
    "size",
    [MEASURED_HOME_SIZE, STANDARD_HOME_SIZE, WIDE_HOME_SIZE, _SHORT_WIDE_HOME_SIZE],
)
async def test_wide_home_keeps_usage_resources_and_attention_visible_above_the_task_list(
    database: Database,
    connection: Connection,
    tmp_path_factory: pytest.TempPathFactory,
    size: tuple[int, int],
) -> None:
    project_dir = write_minimal_project(tmp_path_factory.mktemp("p"))
    clock = FakeClock(TEST_START)
    primary_task_id, runs = _seed_primary_usage(connection, clock)
    active_task_ids, completed_task_id, paused_task_id, owned_task_id = _seed_home_task_rows(
        connection,
        clock,
        primary_task_id,
        runs,
    )
    services = _home_review_services(project_dir, clock)
    reader = StateReader(database, clock)
    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["header", "queue", "escalations", "usage", "resources"],
            services=services,
            clock=clock,
        )
        async with app.run_test(size=size) as pilot:
            await _assert_mixed_home_readouts(app)
            task_list = app.query_one("#task-browser-list", ListView)
            await focus(pilot, task_list)
            await pilot.press("down")
            await wait_until(
                lambda: (
                    task_list.index == 1
                    and task_list.highlighted_child is not None
                    and task_list.highlighted_child.id == f"task-row-{active_task_ids[1]}"
                ),
                timeout=UI_WAIT_SECONDS,
            )
            await _assert_mixed_home_task_rows(
                app,
                (active_task_ids, completed_task_id, paused_task_id, owned_task_id),
                size,
            )
    finally:
        reader.close()


@pytest.mark.parametrize("populated", [False, True])
async def test_resource_groups_stay_aligned_after_resize_for_observed_process_trees(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    populated: bool,
) -> None:
    del connection
    project_dir = write_minimal_project(tmp_path)
    clock = SystemClock()
    reader = StateReader(database, clock)
    services = _home_review_services(
        project_dir,
        clock,
        engine_pid=os.getpid() if populated else None,
    )
    try:
        app = build_dashboard_app(
            reader, project_dir, widget_names=["resources"], services=services, clock=clock
        )
        async with app.run_test(size=WIDE_HOME_SIZE) as pilot:
            resources = app.query_one("#resources", Static)
            expected_group = "Shikiru CPU" if populated else "Shikiru process tree is empty"
            await wait_until(
                lambda: (
                    expected_group in rendered_text(resources)
                    and "Host" in rendered_text(resources)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            initial_width = resources.region.width
            await pilot.resize_terminal(*STANDARD_HOME_SIZE)
            await wait_until(
                lambda: (
                    resources.region.width != initial_width
                    and expected_group in rendered_text(resources)
                    and "Host" in rendered_text(resources)
                    and "Agents" in rendered_text(resources)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.resize_terminal(*COMPACT_HOME_SIZE)
            await wait_until(
                lambda: (
                    resources.region.width <= COMPACT_HOME_SIZE[0]
                    and expected_group in rendered_text(resources)
                    and "Host" in rendered_text(resources)
                    and "Agents" in rendered_text(resources)
                ),
                timeout=UI_WAIT_SECONDS,
            )
            compact_lines = rendered_widget_lines(resources)
            assert compact_lines[0].startswith("Host ")
            compact_shikiru = "Shikiru CPU" if populated else "Shikiru process tree is empty"
            assert compact_shikiru in compact_lines[1]
            assert "Agents process tree is empty" in compact_lines[2]
            assert all(cell_len(line) <= resources.region.width for line in compact_lines)
    finally:
        reader.close()


@pytest.mark.parametrize("size", [WIDE_HOME_SIZE, COMPACT_HOME_SIZE])
async def test_headless_agent_resources_are_disjoint_and_diagnostics_reuses_the_sample(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
    tmux_server: TmuxServer,
    size: tuple[int, int],
) -> None:
    project_dir = write_minimal_project(tmp_path)
    settings = load_settings(project_dir)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Read the recorded agent tree")
    runner, process, turn_processes, task_run_dir, _recorded_identity = await start_resource_agent(
        connection,
        clock,
        project_dir,
        task,
    )
    sampler = ResourceSampler(clock, lambda: settings.orchestration.resources)
    services = resource_services(
        reader,
        project_dir,
        clock,
        settings=settings,
        tmux_server=tmux_server,
        sampler=sampler,
        runner=runner,
    )
    try:
        try:
            sample = await services.resources()
        except psutil.AccessDenied, PermissionError:
            pytest.skip("host process enumeration is restricted")

        assert sample.state is DiagnosticSampleState.AVAILABLE
        assert sample.sampled_at == TEST_START
        assert sample.shikiru_cpu_pct is not None
        assert sample.shikiru_rss_gb is not None
        assert sample.agents_cpu_pct is not None
        assert sample.agents_rss_gb is not None
        assert sample.agents_rss_gb > 0
        assert sample.shikiru_process_tree_empty is False
        assert sample.agents_process_tree_empty is False
        assert sample.instance_cpu_pct == pytest.approx(
            sample.shikiru_cpu_pct + sample.agents_cpu_pct
        )
        assert sample.instance_rss_gb == pytest.approx(sample.shikiru_rss_gb + sample.agents_rss_gb)
        assert sample.host_ram_total_bytes is not None
        assert sample.host_ram_used_bytes is not None
        assert sampler.latest().sampled_at == sample.sampled_at

        expected_groups = (
            f"Host CPU {format_cpu_pct(sample.host_cpu_pct)}",
            f"Shikiru CPU {format_cpu_pct(sample.shikiru_cpu_pct)}",
            f"Agents CPU {format_cpu_pct(sample.agents_cpu_pct)}",
        )
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["queue", "resources"],
            services=cast("StubServices", services),
            clock=clock,
            settings=settings,
        )
        async with app.run_test(size=size) as pilot:
            await _assert_cached_resource_views(
                app,
                pilot,
                expected_groups=expected_groups,
                sample=sample,
                sampler=sampler,
                services=services,
                size=size,
                task_id=task.id,
                reader=reader,
            )
    finally:
        if process.returncode is None:
            await process.stop()
        turn_processes.clear(task_run_dir, Role.IMPLEMENTER)


async def _assert_cached_resource_views(
    app: DashboardApp,
    pilot: Pilot[None],
    *,
    expected_groups: tuple[str, ...],
    sample: ResourceView,
    sampler: ResourceSampler,
    services: DashboardServices,
    size: tuple[int, int],
    task_id: str,
    reader: StateReader,
) -> None:
    home_resources = app.query_one("#resources", Static)
    expected_resource_rows = len(expected_groups) if size == COMPACT_HOME_SIZE else 1
    await wait_until(
        lambda: (
            home_resources.region.height >= expected_resource_rows
            and all(
                group in "\n".join(rendered_widget_lines(home_resources))
                for group in expected_groups
            )
        ),
        timeout=UI_WAIT_SECONDS,
    )
    if size == COMPACT_HOME_SIZE:
        readouts = app.query_one("#focus-readouts", VerticalScroll)
        assert not readouts.allow_focus()
        await focus(pilot, home_resources)
        await pilot.press("pagedown")
        await wait_until(
            lambda: (
                readouts.scroll_y > 0
                and all(group in exported_screen_text(app) for group in expected_groups[1:])
            ),
            timeout=UI_WAIT_SECONDS,
        )
        await pilot.press("home")
        await wait_until(lambda: readouts.scroll_y == 0, timeout=UI_WAIT_SECONDS)
        readouts.post_message(
            MouseScrollDown(
                readouts,
                0,
                0,
                0,
                1,
                0,
                False,
                False,
                False,
                readouts.region.x,
                readouts.region.y,
            )
        )
        await wait_until(
            lambda: (
                readouts.scroll_y > 0
                and all(group in exported_screen_text(app) for group in expected_groups[1:])
            ),
            timeout=UI_WAIT_SECONDS,
        )
        readouts.scroll_to(y=0, animate=False, immediate=True)
        await wait_until(lambda: readouts.scroll_y == 0, timeout=UI_WAIT_SECONDS)
    if size == WIDE_HOME_SIZE:
        task_list = app.query_one("#task-browser-list", ListView)
        selected_row = app.query_one(f"#task-row-{task_id}", ListItem)
        await wait_until(
            lambda: task_list.highlighted_child is selected_row,
            timeout=UI_WAIT_SECONDS,
        )
        home_screen = app.screen
        command_count_before = reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count
        assert pilot.app.focused is task_list
        await pilot.press("shift+tab")
        await wait_until(
            lambda: pilot.app.focused is home_resources,
            timeout=UI_WAIT_SECONDS,
        )
        await pilot.press("enter")
        await _assert_project_diagnostics_view(app, expected_groups=expected_groups, size=size)
        await pilot.press("escape")
        await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)
        assert pilot.app.focused is home_resources
        assert task_list.highlighted_child is selected_row
        assert reader.command_history(limit=COMMAND_HISTORY_TEST_LIMIT).total_count == (
            command_count_before
        )
    else:
        assert await pilot.click("#resources")
        await _assert_project_diagnostics_view(app, expected_groups=expected_groups, size=size)
    assert sampler.latest().sampled_at == sample.sampled_at
    cached = services.resource_sample()
    assert cached is not None
    assert cached.sampled_at == sample.sampled_at
    assert cached.shikiru_cpu_pct == sample.shikiru_cpu_pct
    assert cached.agents_cpu_pct == sample.agents_cpu_pct


async def _assert_project_diagnostics_view(
    app: DashboardApp,
    *,
    expected_groups: tuple[str, ...],
    size: tuple[int, int],
) -> None:
    home_resources = app.query_one("#resources", Static)
    await wait_until(
        lambda: bool(app.screen.query("#context-widget-frame")), timeout=UI_WAIT_SECONDS
    )
    diagnostic_resources = app.screen.query_one("#project-diagnostics-resources", Static)
    diagnostic_engine = app.screen.query_one("#project-diagnostics-engine", Static)
    assert plain_text(app.screen.query_one("#context-widget-title", Static).render()) == (
        "Project diagnostics"
    )

    def collapsed(widget: Static) -> str:
        return " ".join(" ".join(rendered_widget_lines(widget)).split())

    await wait_until(
        lambda: all(group in collapsed(diagnostic_resources) for group in expected_groups),
        timeout=UI_WAIT_SECONDS,
    )
    await wait_until(
        lambda: "Status Not running Faults None open" in collapsed(diagnostic_engine),
        timeout=UI_WAIT_SECONDS,
    )
    if size == WIDE_HOME_SIZE:
        await wait_until(
            lambda: (
                " · Shikiru CPU " in plain_text(home_resources.content)
                and " · Agents CPU " in plain_text(home_resources.content)
            ),
            timeout=UI_WAIT_SECONDS,
        )
    await wait_until(
        lambda: all(group in exported_screen_text(app) for group in expected_groups),
        timeout=UI_WAIT_SECONDS,
    )
    assert "Scope" not in exported_screen_text(app)
