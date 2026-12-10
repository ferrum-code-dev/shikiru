"""Rich renderables for the `shikiru escalation` list and detail."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rich.console import Group
from rich.table import Table
from rich.text import Text

from shikiru.cli.render import status_escalation_headline
from shikiru.domain.escalation import escalation_reason_label
from shikiru.ui.section import BOLD_PRIMARY, BOLD_STEEL, GROUP_SEPARATOR
from shikiru.ui.tokens import AMBER, PRIMARY_TEXT_COLOR, SECONDARY_TEXT_COLOR

if TYPE_CHECKING:
    from collections.abc import Sequence

    from rich.console import RenderableType

    from shikiru.operator.queries import EscalationResolutionView, EscalationView

NO_ESCALATIONS_MESSAGE = "No open escalations."
ID_COLUMN = "ID"
TASK_COLUMN = "Task"
REASON_COLUMN = "Reason"
HEADLINE_COLUMN = "Headline"
QUESTION_HEADING = "Question"
RESOLUTIONS_HEADING = "Resolutions"
PACKET_HEADING = "Packet"
PACKET_ERROR_HEADING = "Packet unavailable"
RECOMMENDED_MARK = " (recommended)"


def escalation_list_renderable(views: Sequence[EscalationView]) -> RenderableType:
    """Render open escalations as a table of ID, task, reason and headline, or say none are open."""
    if not views:
        return Text(NO_ESCALATIONS_MESSAGE, style=SECONDARY_TEXT_COLOR)
    table = Table(box=None, pad_edge=False, header_style=BOLD_STEEL)
    table.add_column(ID_COLUMN, no_wrap=True)
    table.add_column(TASK_COLUMN, no_wrap=True)
    table.add_column(REASON_COLUMN, no_wrap=True)
    table.add_column(HEADLINE_COLUMN, overflow="fold")
    for view in views:
        escalation = view.escalation
        table.add_row(
            Text(escalation.id, style=BOLD_PRIMARY),
            Text(escalation.task_id, style=BOLD_STEEL),
            Text(escalation_reason_label(escalation.reason), style=AMBER),
            Text(status_escalation_headline(escalation), style=PRIMARY_TEXT_COLOR),
        )
    return table


def escalation_renderable(view: EscalationView) -> RenderableType:
    """Render one escalation's identity, question, resolutions and packet."""
    escalation = view.escalation
    identity = Text.assemble(
        (escalation.id, BOLD_PRIMARY),
        (GROUP_SEPARATOR, SECONDARY_TEXT_COLOR),
        (escalation.task_id, BOLD_STEEL),
        (GROUP_SEPARATOR, SECONDARY_TEXT_COLOR),
        (escalation_reason_label(escalation.reason), AMBER),
        (GROUP_SEPARATOR, SECONDARY_TEXT_COLOR),
        (escalation.status.value, SECONDARY_TEXT_COLOR),
    )
    blocks: list[RenderableType] = [
        identity,
        Text(status_escalation_headline(escalation), style=PRIMARY_TEXT_COLOR),
    ]
    if view.question is not None:
        blocks.extend((Text(""), Text(QUESTION_HEADING, style=BOLD_STEEL), Text(view.question)))
    if view.resolutions:
        blocks.extend((Text(""), Text(RESOLUTIONS_HEADING, style=BOLD_STEEL)))
        blocks.extend(_resolution_line(resolution) for resolution in view.resolutions)
    if view.packet is not None:
        blocks.extend((Text(""), Text(PACKET_HEADING, style=BOLD_STEEL), Text(view.packet)))
    if view.packet_error is not None:
        blocks.extend(
            (Text(""), Text(PACKET_ERROR_HEADING, style=BOLD_STEEL), Text(view.packet_error))
        )
    return Group(*blocks)


def _resolution_line(resolution: EscalationResolutionView) -> Text:
    line = Text.assemble((resolution.kind.value, BOLD_PRIMARY))
    if resolution.recommended:
        line.append(RECOMMENDED_MARK, style=AMBER)
    line.append(f": {resolution.consequences}", style=PRIMARY_TEXT_COLOR)
    return line
