"""Unit tests for the role view stream rendering of a turn's end."""

from __future__ import annotations

from shikiru.domain.tasks import Role
from shikiru.ui.stream import StreamLine

_RUNG = {"agent": "fake", "model": "smoke", "effort": None}


def _render(*, stopped: bool | None) -> str:
    stream = StreamLine(Role.IMPLEMENTER)
    row: dict[str, object] = {
        "turn": "01-implement",
        "rung": _RUNG,
        "signal": "TurnEnded",
        "last_message": "done",
    }
    if stopped is not None:
        row["stopped"] = stopped
    return stream.render(row)[-1].plain


def test_self_ended_turn_renders_as_plain_turn_ended() -> None:
    assert _render(stopped=False) == "✔ turn ended"


def test_report_stopped_turn_renders_as_stopped_turn_ended() -> None:
    assert _render(stopped=True) == "✔ turn ended (stopped)"


def test_legacy_row_without_stopped_renders_as_plain_turn_ended() -> None:
    assert _render(stopped=None) == "✔ turn ended"
