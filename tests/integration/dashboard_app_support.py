from __future__ import annotations

import re
from datetime import UTC, datetime
from html import unescape
from typing import TYPE_CHECKING, Any, cast

from textual.containers import VerticalScroll
from textual.geometry import Region
from textual.widgets import (
    Button,
    ListItem,
    ListView,
    Static,
)

from shikiru.agents.contracts import (
    BILLING_MODE_API,
    BILLING_MODE_SUBSCRIPTION,
    BILLING_SOURCE_OPERATOR_CONFIG,
    COST_BASIS_API_EQUIVALENT,
    COST_BASIS_BILLED,
    COST_BASIS_UNKNOWN,
    BillingDeclaration,
    Rung,
    Usage,
)
from shikiru.config.loader import load_settings
from shikiru.dashboard.actions_list import ActionsListScreen
from shikiru.dashboard.app import DashboardApp
from shikiru.dashboard.contract import (
    ExtensionEntry,
    FaultDismissal,
    PaletteRequest,
)
from shikiru.dashboard.detail import TASK_DETAIL_IDENTITY
from shikiru.dashboard.palette import PaletteScreen
from shikiru.domain.quota_scopes import agent_scope
from shikiru.domain.tasks import Role, Task
from shikiru.operator.commands import OperatorCommands
from shikiru.operator.queries import OperatorQueries
from shikiru.store.commands import CommandQueue
from tests.support.actions import (
    actions_screen,
    is_composed,
    open_row,
    popup_screen,
)
from tests.support.dashboard import (
    StubServices,
    fixed_settings,
    focus,
    ignore_palette_action,
    state_views,
)
from tests.support.render import plain_text
from tests.support.waiting import (
    UI_WAIT_SECONDS,
    wait_until,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from textual.pilot import Pilot
    from textual.screen import ModalScreen
    from textual.widget import Widget

    from shikiru.clock import Clock
    from shikiru.config.settings import Settings
    from shikiru.dashboard.contract import (
        OpenPalette,
        OpenPaletteContext,
        ResolutionScreenFactory,
    )
    from shikiru.store.reader import StateReader
    from shikiru.store.runs import RunStore
    from tests.support.store import Connection


TEST_START = datetime(2026, 1, 1, tzinfo=UTC)


COMMAND_HISTORY_TEST_LIMIT = 10


WIDE_HOME_SIZE = (120, 40)


GLOBAL_TMUX_PREFIX = "C-b"


MEASURED_HOME_SIZE = (101, 35)


STANDARD_HOME_SIZE = (100, 35)


WIDE_SHORT_HOME_SIZE = (80, 14)


COMPACT_HOME_SIZE = (48, 20)


NARROW_TASK_SIZE = (36, 20)


SHORT_HOME_SIZE = (36, 14)


TINY_HOME_SIZE = (20, 8)


PALETTE_APPROVED_SHORT_WIDE_SIZE = (40, 14)


API_INPUT_TOKENS = 1_000


API_OUTPUT_TOKENS = 500


SUBSCRIPTION_INPUT_TOKENS = 400


SUBSCRIPTION_OUTPUT_TOKENS = 200


UNREPORTED_INPUT_TOKENS = 200


UNREPORTED_OUTPUT_TOKENS = 100


ESTIMATED_INPUT_TOKENS = 200


ESTIMATED_OUTPUT_TOKENS = 100


API_BILLED_COST_USD = 0.42


API_EQUIVALENT_ESTIMATE_USD = 0.11


def rendered_text(widget: Static | Button) -> str:
    content = widget.label if isinstance(widget, Button) else widget.content
    return plain_text(content)


def rendered_widget_lines(widget: Static) -> tuple[str, ...]:
    lines = widget.render_lines(Region(0, 0, widget.region.width, widget.region.height))
    return tuple(line.text.rstrip() for line in lines if line.text.strip())


def widget_text(widget: Static) -> str:
    return "\n".join(rendered_widget_lines(widget))


def exported_screen_text(app: DashboardApp) -> str:
    svg = app.export_screenshot()
    text_elements = re.findall(r"<text\b[^>]*>(.*?)</text>", svg, flags=re.DOTALL)
    text = " ".join(unescape(content).replace("\xa0", " ") for content in text_elements)
    return " ".join(text.split())


async def assert_popup_close_reachable(
    screen: Widget,
    *,
    close_selector: str,
    frame_selector: str,
    body_selector: str | None,
) -> None:
    close = screen.query_one(close_selector, Button)
    frame = screen.query_one(frame_selector)
    body = screen.query_one(body_selector, VerticalScroll) if body_selector is not None else None
    await wait_until(
        lambda: (
            close.region.width > 0
            and close.region.height > 0
            and frame.region.contains_region(close.region)
            and frame.content_region.contains_region(close.region)
            and screen.region.contains_region(close.region)
            and (body is None or not body.scrollable_content_region.contains_region(close.region))
        ),
        timeout=UI_WAIT_SECONDS,
    )


async def select_home_task(app: DashboardApp, task_id: str) -> None:
    def selected() -> bool:
        row = app.query_one(f"#task-row-{task_id}", ListItem)
        task_list = cast("ListView", row.parent)
        task_list.focus()
        task_list.index = tuple(task_list.children).index(row)
        return task_list.highlighted_child is row and task_id in widget_text(
            app.query_one(f"#{TASK_DETAIL_IDENTITY}", Static)
        )

    await wait_until(selected, timeout=UI_WAIT_SECONDS)


async def unexpected_pane_selection(pane_id: str) -> None:
    del pane_id
    raise AssertionError


def palette_screen_for_app(
    reader: StateReader,
    connection: Connection,
    project_dir: Path,
    clock: Clock,
    request: PaletteRequest | None = None,
    *,
    drafts_from: DashboardApp | None = None,
    task_routes_available: bool = False,
    project_diagnostics_available: bool = False,
    extensions: tuple[ExtensionEntry, ...] = (),
) -> ModalScreen[Any]:
    settings = load_settings(project_dir)
    services = StubServices()
    queue = CommandQueue(connection, clock)
    commands = OperatorCommands(queue, clock, engine_up=services.engine_up)
    queries = OperatorQueries(
        reader,
        project=settings.project.name,
        project_root=project_dir,
        engine_up=services.engine_up,
        max_parallel=settings.orchestration.max_parallel,
        pr_check_max_attempts=settings.orchestration.pr_check_max_attempts,
        clock=clock,
        settings=settings,
        quota_scope_of=agent_scope,
    )
    request = request or PaletteRequest()
    remember = None if drafts_from is None else drafts_from.remember_contextual_palette_draft
    attach = None if drafts_from is None else drafts_from.attach_palette_drafts
    if request.action:
        return popup_screen(
            commands,
            queries,
            reader,
            unexpected_pane_selection,
            request,
            remember_contextual_draft=remember,
            attach_drafts=attach,
        )
    return actions_screen(
        commands,
        queries,
        reader,
        unexpected_pane_selection,
        request,
        remember_contextual_draft=remember,
        attach_drafts=attach,
        task_routes_available=task_routes_available,
        project_diagnostics_available=project_diagnostics_available,
        extensions=extensions,
    )


async def wait_for_actions(app: DashboardApp) -> ActionsListScreen:
    await wait_until(
        lambda: isinstance(app.screen, ActionsListScreen) and is_composed(app.screen),
        timeout=UI_WAIT_SECONDS,
    )
    return cast("ActionsListScreen", app.screen)


async def open_popup(
    app: DashboardApp, pilot: Pilot[None], listing: ActionsListScreen, label: str
) -> PaletteScreen:
    await open_row(pilot, listing, label)
    await wait_until(
        lambda: (
            isinstance(app.screen, PaletteScreen)
            and is_composed(app.screen)
            and bool(app.screen.query("#palette-submit"))
        ),
        timeout=UI_WAIT_SECONDS,
    )
    return cast("PaletteScreen", app.screen)


def build_dashboard_app(
    reader: StateReader,
    project_dir: Path,
    *,
    widget_names: list[str],
    services: StubServices | None = None,
    open_palette: OpenPalette = ignore_palette_action,
    dismiss_fault: FaultDismissal | None = None,
    open_palette_context: OpenPaletteContext | None = None,
    resolution_screen: ResolutionScreenFactory | None = None,
    focus_task: str | None = None,
    clock: Clock,
    settings: Settings | None = None,
    tmux_detach_hint: str | None = None,
    detach_tmux_client: Callable[[], Awaitable[bool]] | None = None,
) -> DashboardApp:
    settings = settings or load_settings(project_dir)
    return DashboardApp(
        focus_task=focus_task,
        views=state_views(
            reader,
            project_dir,
            clock,
            services or StubServices(),
            focus_task=focus_task,
            settings=settings,
        ),
        on_change=reader.watch,
        clock=clock,
        motion_interval_seconds=(
            motion_interval(project_dir) if settings.dashboard.animations else None
        ),
        settings=fixed_settings(reader, settings),
        open_palette=open_palette,
        widget_names=widget_names,
        dismiss_fault=dismiss_fault,
        open_palette_context=open_palette_context,
        resolution_screen=resolution_screen,
        tmux_detach_hint=tmux_detach_hint,
        detach_tmux_client=detach_tmux_client,
    )


def motion_interval(project_dir: Path) -> float:
    dashboard = load_settings(project_dir).dashboard
    return 1 / dashboard.motion.refresh_hz


def record_mixed_billing(runs: RunStore, task_id: str) -> None:
    api_run = runs.start(
        task_id,
        Role.IMPLEMENTER,
        Rung("codex", "gpt-6", "high"),
        billing_declaration=BillingDeclaration(
            BILLING_MODE_API,
            BILLING_SOURCE_OPERATOR_CONFIG,
        ),
    )
    runs.record_usage(
        api_run.id,
        Usage(
            API_INPUT_TOKENS,
            API_OUTPUT_TOKENS,
            0,
            0,
            API_BILLED_COST_USD,
            COST_BASIS_BILLED,
            None,
        ),
    )
    subscription_run = runs.start(
        task_id,
        Role.LEADER,
        Rung("claude", "sonnet", "medium"),
        billing_declaration=BillingDeclaration(
            BILLING_MODE_SUBSCRIPTION,
            BILLING_SOURCE_OPERATOR_CONFIG,
        ),
    )
    runs.record_usage(
        subscription_run.id,
        Usage(
            SUBSCRIPTION_INPUT_TOKENS,
            SUBSCRIPTION_OUTPUT_TOKENS,
            0,
            0,
            None,
            COST_BASIS_UNKNOWN,
            None,
        ),
    )
    unreported_run = runs.start(
        task_id,
        Role.HELPER,
        Rung("codex", "gpt-6-luna", "medium"),
        billing_declaration=BillingDeclaration(
            BILLING_MODE_API,
            BILLING_SOURCE_OPERATOR_CONFIG,
        ),
    )
    runs.record_usage(
        unreported_run.id,
        Usage(
            UNREPORTED_INPUT_TOKENS,
            UNREPORTED_OUTPUT_TOKENS,
            0,
            0,
            None,
            COST_BASIS_UNKNOWN,
            None,
        ),
    )
    estimated_run = runs.start(
        task_id,
        Role.IMPLEMENTER,
        Rung("codex", "gpt-6-luna", "medium"),
        billing_declaration=BillingDeclaration(
            BILLING_MODE_API,
            BILLING_SOURCE_OPERATOR_CONFIG,
        ),
    )
    runs.record_usage(
        estimated_run.id,
        Usage(
            ESTIMATED_INPUT_TOKENS,
            ESTIMATED_OUTPUT_TOKENS,
            0,
            0,
            API_EQUIVALENT_ESTIMATE_USD,
            COST_BASIS_API_EQUIVALENT,
            None,
        ),
    )


async def open_home_task_action_menu(
    app: DashboardApp,
    pilot: Pilot[None],
    task: Task,
) -> ActionsListScreen:
    await select_home_task(app, task.id)
    await focus(pilot, app.query_one("#task-browser-list", ListView))
    await pilot.press("ctrl+p")
    return await wait_for_actions(app)
