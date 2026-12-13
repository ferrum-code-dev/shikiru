from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from shikiru.ui.gauge import Gauge
from shikiru.ui.tokens import AMBER, DUSTY_ROSE, SAGE

if TYPE_CHECKING:
    from rich.text import Text

WARN_PCT = 50
ALERT_PCT = 90


def _percent_colour(text: Text, percent_text: str) -> set[str]:
    start = text.plain.index(percent_text)
    end = start + len(percent_text)
    return {str(span.style) for span in text.spans if span.start < end and span.end > start}


@pytest.mark.parametrize(
    ("used_pct", "colour"),
    [
        pytest.param(38.0, SAGE, id="ok"),
        pytest.param(50.0, AMBER, id="warn"),
        pytest.param(100.0, DUSTY_ROSE, id="alert"),
    ],
)
def test_gauge_colours_its_percentage_by_the_usage_level_it_reaches(
    used_pct: float, colour: str
) -> None:
    rendered = Gauge("weekly", used_pct, WARN_PCT, ALERT_PCT).render()

    assert _percent_colour(rendered, f"{used_pct:.0f}%") == {colour}
