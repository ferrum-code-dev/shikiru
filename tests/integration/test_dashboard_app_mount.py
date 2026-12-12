from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from textual.containers import VerticalScroll
from textual.widgets import Static

import shikiru.agents.registry as registry_module
from shikiru.agents.contracts import (
    BILLING_MODE_UNKNOWN,
    BILLING_SOURCE_OPERATOR_CONFIG,
    BILLING_SOURCE_PROVIDER_REPORTED,
    BillingDeclaration,
    Rung,
)
from shikiru.config.loader import load_settings
from shikiru.dashboard.app import WidgetPluginError
from shikiru.dashboard.contract import (
    WIDGET_ENTRY_POINT_GROUP,
    ResourceView,
)
from shikiru.domain.events import EventKind
from shikiru.domain.steps import first_step
from shikiru.domain.tasks import Mode, Role
from shikiru.plugins.widgets.escalations import EscalationsPanel
from shikiru.store.events import EventLog
from shikiru.store.reader import StateReader
from shikiru.store.runs import RunStore
from shikiru.store.tasks import TaskStore
from tests.support.clock import FakeClock
from tests.support.config import write_minimal_project
from tests.support.dashboard import (
    StubServices,
    focus,
    is_hit_at_center,
    open_project_diagnostics,
)
from tests.support.entry_points import FakeDistribution
from tests.support.render import plain_text
from tests.support.store import seed_task
from tests.support.waiting import (
    UI_WAIT_SECONDS,
    wait_until,
)

if TYPE_CHECKING:
    from pathlib import Path

    from textual.widget import Widget

    from shikiru.clock import Clock
    from shikiru.dashboard.contract import (
        WidgetContext,
    )
    from shikiru.store.database import Database
    from tests.support.store import Connection
from tests.integration.dashboard_app_support import (
    COMPACT_HOME_SIZE,
    TEST_START,
    WIDE_HOME_SIZE,
    build_dashboard_app,
    record_mixed_billing,
    rendered_text,
    rendered_widget_lines,
)

_NARROW_SYSTEM_PANE_SIZE = (30, 24)


class _InvalidPlacementWidget:
    name = "invalid-placement-widget"
    placement = "unmapped"

    def create(self, context: WidgetContext) -> Widget:
        del context
        return Static(id="invalid-placement-widget-panel")


class _InvalidPlacementEntryPoint:
    name = _InvalidPlacementWidget.name
    dist = FakeDistribution("invalid-placement-extension")

    def load(self) -> type[_InvalidPlacementWidget]:
        return _InvalidPlacementWidget


@pytest.mark.parametrize("widget_name", ["no-such-widget", _InvalidPlacementWidget.name])
async def test_dashboard_app_rejects_an_invalid_widget_config_naming_the_widget(
    connection: Connection,
    reader: StateReader,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    widget_name: str,
) -> None:
    del connection
    entry_points = registry_module.entry_points

    def entry_points_with_extension(*, group: str) -> list[object]:
        registered = entry_points(group=group)
        if group == WIDGET_ENTRY_POINT_GROUP:
            return [*registered, _InvalidPlacementEntryPoint()]
        return list(registered)

    monkeypatch.setattr(registry_module, "entry_points", entry_points_with_extension)
    app = build_dashboard_app(
        reader,
        write_minimal_project(tmp_path),
        widget_names=[widget_name],
        clock=FakeClock(TEST_START),
    )
    with pytest.raises(WidgetPluginError, match=widget_name):
        async with app.run_test():
            pass


@pytest.mark.parametrize("size", [WIDE_HOME_SIZE, _NARROW_SYSTEM_PANE_SIZE])
async def test_dashboard_mounts_the_default_widgets_and_fits_the_pane(
    database: Database, connection: Connection, tmp_path: Path, size: tuple[int, int]
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    task = seed_task(connection, clock, title="Visible task", mode=Mode.IMPLEMENT)
    TaskStore(connection, clock).set_slot(task.id, 0)
    TaskStore(connection, clock).apply_transition(task.id, first_step(task))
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
    settings = load_settings(project_dir)
    try:
        app = build_dashboard_app(
            reader, project_dir, widget_names=settings.dashboard.widgets, clock=clock
        )
        async with app.run_test(size=size) as pilot:
            queue_panel = app.query_one("#queue")
            await wait_until(lambda: queue_panel.region.height > 0, timeout=UI_WAIT_SECONDS)
            assert queue_panel.region.y >= app.query_one("#focus-main").region.y
            if size == WIDE_HOME_SIZE:
                assert queue_panel.region.right <= app.query_one("#task-detail-panel").region.x
            identity = app.query_one("#task-detail-identity", Static)
            await wait_until(lambda: task.id in rendered_text(identity), timeout=UI_WAIT_SECONDS)

            home_screen = app.screen
            attention = app.query_one("#escalations", EscalationsPanel)
            await wait_until(lambda: attention.display, timeout=UI_WAIT_SECONDS)
            await focus(pilot, attention)
            attention_row = attention.query_one("#escalation-panels", VerticalScroll).query_one(
                Static
            )
            await wait_until(
                lambda: (
                    app.focused is attention
                    and "engine fault" in rendered_text(attention_row)
                    and task.id in rendered_text(attention_row)
                ),
                timeout=UI_WAIT_SECONDS,
            )

            await open_project_diagnostics(pilot)
            faults = app.screen.query_one("#faults")

            def faults_text() -> str:
                shown = [w for w in faults.query(Static) if w.region.height > 0]
                return " ".join(" ".join(rendered_widget_lines(w)) for w in shown).replace(
                    "  ", " "
                )

            await wait_until(
                lambda: "host sample failed" in " ".join(faults_text().split()),
                timeout=UI_WAIT_SECONDS,
            )
            await pilot.press("escape")
            await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)
    finally:
        reader.close()


def _seed_project_usage(connection: Connection, clock: Clock) -> None:
    task = seed_task(connection, clock, title="Project totals with mixed billing")
    runs = RunStore(connection, clock)
    record_mixed_billing(runs, task.id)
    runs.start(
        task.id,
        Role.LEADER,
        Rung("codex", "gpt-6", "high"),
        billing_declaration=BillingDeclaration(
            BILLING_MODE_UNKNOWN,
            BILLING_SOURCE_OPERATOR_CONFIG,
        ),
    )
    runs.start(task.id, Role.IMPLEMENTER, Rung("legacy-agent", "model", "low"))
    runs.start(
        task.id,
        Role.HELPER,
        Rung("provider-agent", "model", "low"),
        billing_declaration=BillingDeclaration(
            BILLING_MODE_UNKNOWN,
            BILLING_SOURCE_PROVIDER_REPORTED,
        ),
    )


@pytest.mark.parametrize("size", [WIDE_HOME_SIZE, COMPACT_HOME_SIZE])
async def test_configured_usage_and_resources_widgets_open_their_panels(
    database: Database,
    connection: Connection,
    tmp_path: Path,
    size: tuple[int, int],
) -> None:
    project_dir = write_minimal_project(tmp_path)
    clock = FakeClock(TEST_START)
    _seed_project_usage(connection, clock)
    reader = StateReader(database, clock)

    class CachedResources(StubServices):
        def __init__(self) -> None:
            super().__init__()
            self.resource_observation = ResourceView(37.0, 50.0, 2.0, 1.0, 0.25)

        async def resources(self) -> ResourceView:
            assert self.resource_observation is not None
            return self.resource_observation

    services = CachedResources()
    try:
        app = build_dashboard_app(
            reader,
            project_dir,
            widget_names=["usage", "resources", "docker"],
            services=services,
            clock=clock,
        )
        async with app.run_test(size=size) as pilot:
            home_screen = app.screen
            await wait_until(
                lambda: "CPU 37%" in rendered_text(app.query_one("#resources", Static)),
                timeout=UI_WAIT_SECONDS,
            )

            assert await pilot.click("#usage")
            await wait_until(lambda: app.screen is not home_screen, timeout=UI_WAIT_SECONDS)
            assert home_screen.is_mounted
            usage = app.screen.query_one("#usage", Static)
            usage_text = plain_text(usage.content)
            assert usage_text.startswith("Totals")
            assert all(
                fact in usage_text
                for fact in ("API billed", "subscription", "API unreported", "API-equivalent")
            )
            assert "3 unknown" in usage_text
            assert not any(
                raw in usage_text
                for raw in ("operator_config", "provider_reported", "billing_mode")
            )
            await pilot.click("#context-widget-close")
            await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)

            resources = app.query_one("#resources", Static)
            resources.scroll_visible(animate=False, force=True, immediate=True)
            await wait_until(lambda: is_hit_at_center(app, resources), timeout=UI_WAIT_SECONDS)
            assert await pilot.click("#resources")
            await wait_until(lambda: app.screen is not home_screen, timeout=UI_WAIT_SECONDS)
            assert home_screen.is_mounted
            await wait_until(
                lambda: (
                    "CPU 37%"
                    in " ".join(
                        rendered_widget_lines(
                            app.screen.query_one("#project-diagnostics-resources", Static)
                        )
                    )
                ),
                timeout=UI_WAIT_SECONDS,
            )
            docker = app.screen.query_one("#docker", Static)
            assert docker.region.width > 0
            assert rendered_text(docker)
            await pilot.click("#context-widget-close")
            await wait_until(lambda: app.screen is home_screen, timeout=UI_WAIT_SECONDS)
    finally:
        reader.close()
