"""Antigravity CLI model IDs whose context window a lookup can attribute."""

from __future__ import annotations

import pytest

from shikiru.agents.contracts import Rung
from shikiru.plugins.agents.agy.window import lookup_model_id


@pytest.mark.parametrize(
    ("model", "effort", "expected"),
    [
        pytest.param("claude-sonnet-5-5", "low", "claude-sonnet-5-5-low", id="effort-suffix"),
        pytest.param(
            "claude-sonnet-5-5", None, "claude-sonnet-5-5", id="bare-model-without-effort"
        ),
        pytest.param("default", None, None, id="runtime-default-has-no-model"),
        pytest.param("default", "low", None, id="runtime-default-ignores-effort"),
    ],
)
def test_a_rung_maps_to_the_model_id_its_window_is_read_for(
    model: str, effort: str | None, expected: str | None
) -> None:
    assert lookup_model_id(Rung(agent="agy", model=model, effort=effort)) == expected
