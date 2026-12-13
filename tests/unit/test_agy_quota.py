"""Antigravity CLI model families and usage groups map to the quota scopes Shikiru blocks on."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from shikiru.plugins.agents.agy.quota import model_scope
from shikiru.plugins.agents.agy.usage import parse_usage_windows

_OBSERVED = datetime(2026, 12, 13, tzinfo=UTC)


@pytest.mark.parametrize(
    ("model", "scope"),
    [
        pytest.param("gemini-4-hydrogen-low", "agy:gemini", id="gemini-4"),
        pytest.param("gemini-pro-orchestrator-argon", "agy:gemini", id="orchestrator"),
        pytest.param("claude-opus-5-5-high", "agy:claude-gpt", id="claude-opus"),
        pytest.param("claude-sonnet-5-5-low", "agy:claude-gpt", id="claude-sonnet"),
        pytest.param("gpt-5-mini", "agy:claude-gpt", id="gpt"),
        pytest.param("default", "agy", id="runtime-default-has-no_identified_group"),
    ],
)
def test_a_model_belongs_to_the_group_of_its_family(model: str, scope: str) -> None:
    assert model_scope(model) == scope


def _report(*groups: dict[str, object]) -> str:
    return json.dumps({"status": "SUCCESS", "command": {"data": {"groups": list(groups)}}})


def _group(name: str, remaining: float) -> dict[str, object]:
    bucket = {"window": "weekly", "remaining_fraction": remaining, "reset_time": None}
    return {"name": name, "buckets": [bucket]}


@pytest.mark.parametrize(
    ("report", "scopes"),
    [
        pytest.param(
            _report(_group("Gemini Models", 0.5), _group("Claude and GPT models", 1.0)),
            ("agy:gemini", "agy:claude-gpt"),
            id="known-groups-are-scoped",
        ),
        pytest.param(
            _report(_group("Gemini Models", 0.5), _group("Some future group", 1.0)),
            ("agy:gemini", None),
            id="unknown-group-keeps-no-scope",
        ),
    ],
)
def test_each_usage_window_carries_the_scope_of_its_group(
    report: str, scopes: tuple[str | None, ...]
) -> None:
    windows = parse_usage_windows(report, _OBSERVED)

    assert tuple(window.scope for window in windows) == scopes
