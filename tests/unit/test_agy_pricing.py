"""Antigravity CLI model names resolve to the price identifiers the public list uses."""

from __future__ import annotations

import pytest

from shikiru.plugins.agents.agy.pricing import priced_name

_PRICES = {
    "google/gemini-4-hydrogen": {"pricing": {"prompt": "1"}},
    "anthropic/claude-sonnet-5.5": {"pricing": {"prompt": "2"}},
    "anthropic/claude-opus-5.5": {"pricing": {"prompt": "3"}},
}
_MODEL_MAP = {
    "gemini-4-hydrogen-low": "gemini-4-hydrogen",
    "claude-sonnet-5-5-low": "claude-sonnet-5-5",
    "claude-opus-5-5-high": "claude-opus-5-5",
}


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gemini-4-hydrogen-low", "gemini-4-hydrogen"),
        ("gemini-4-hydrogen", "gemini-4-hydrogen"),
        ("claude-sonnet-5-5-low", "anthropic/claude-sonnet-5.5"),
        ("claude-sonnet-5-5", "anthropic/claude-sonnet-5.5"),
        ("claude-opus-5-5-high", "anthropic/claude-opus-5.5"),
        ("gemini-pro-orchestrator", "gemini-pro-orchestrator"),
        ("claude-sonnet-5-5-ultra", "claude-sonnet-5-5-ultra"),
    ],
)
def test_transcript_model_names_resolve_to_their_price_identifiers(
    model: str, expected: str
) -> None:
    assert priced_name(model, _MODEL_MAP, _PRICES) == expected


def test_a_hosted_model_missing_from_the_price_list_keeps_its_native_name() -> None:
    assert priced_name("claude-opus-5-5-high", _MODEL_MAP, {}) == "claude-opus-5-5-high"
