"""Rich renderables for the `shikiru task` list."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.table import Table
from rich.text import Text

from shikiru.cli.render import task_state
from shikiru.ui.section import BOLD_PRIMARY, BOLD_STEEL
from shikiru.ui.tokens import PRIMARY_TEXT_COLOR, SECONDARY_TEXT_COLOR

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from rich.console import RenderableType

    from shikiru.operator.queries import TaskSummary

NO_TASKS_MESSAGE = "No tasks found."
ID_COLUMN = "ID"
STATE_COLUMN = "State"
TITLE_COLUMN = "Title"


def task_list_renderable(
    tasks: Sequence[TaskSummary], *, now: datetime | None = None
) -> RenderableType:
    """Render tasks as a table of ID, state and title, or say that none were found."""
    if not tasks:
        return Text(NO_TASKS_MESSAGE, style=SECONDARY_TEXT_COLOR)
    table = Table(box=None, pad_edge=False, header_style=BOLD_STEEL)
    table.add_column(ID_COLUMN, no_wrap=True)
    table.add_column(STATE_COLUMN, no_wrap=True)
    table.add_column(TITLE_COLUMN, overflow="fold")
    for task in tasks:
        state, state_color = task_state(task, now=now)
        table.add_row(
            Text(task.id, style=BOLD_PRIMARY),
            Text(state, style=state_color),
            Text(task.title, style=PRIMARY_TEXT_COLOR),
        )
    return table
