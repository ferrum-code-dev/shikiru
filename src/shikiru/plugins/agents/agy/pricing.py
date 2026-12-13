"""Maps Antigravity CLI model names to the identifiers of the public price list."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from shikiru.plugins.agents.agy.options import AGY_VENDOR

if TYPE_CHECKING:
    from collections.abc import Mapping

HOSTED_PRICE_IDS: Mapping[str, str] = {
    "claude-sonnet-5-5": "anthropic/claude-sonnet-5.5",
    "claude-opus-5-5": "anthropic/claude-opus-5.5",
}


def priced_name(model: str, model_map: Mapping[str, str], prices: Mapping[str, Any]) -> str:
    """Return the name to price one transcript call under, qualified when it is hosted elsewhere.

    A call of a verified third-party model is priced under its exact upstream identifier. Other
    calls keep Google's name, falling back to the unified base for an effort variant the price
    list lacks. A call without price evidence keeps its own name, which the list cannot match.
    """
    base = model_map.get(model, model)
    hosted = HOSTED_PRICE_IDS.get(base)
    if hosted is not None and hosted in prices:
        return hosted
    if f"{AGY_VENDOR}/{model}" in prices:
        return model
    if f"{AGY_VENDOR}/{base}" in prices:
        return base
    return model
