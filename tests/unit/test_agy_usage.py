from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from shikiru.errors import ShikiruError
from shikiru.plugins.agents.agy.usage import parse_usage_windows

_OBSERVED = datetime(2026, 12, 12, tzinfo=UTC)
_FIXTURE = Path(__file__).parents[1] / "fixtures" / "agents" / "agy" / "usage_two_groups.json"


def _report(*, status: str = "SUCCESS", groups: list[dict[str, object]] | None = None) -> str:
    return json.dumps(
        {"status": status, "command": {"name": "usage", "data": {"groups": groups or []}}}
    )


def _group(name: str, *buckets: dict[str, object]) -> dict[str, object]:
    return {"name": name, "buckets": list(buckets)}


def _bucket(window: str, remaining: float, reset: str | None = None) -> dict[str, object]:
    bucket: dict[str, object] = {"id": f"{window}-{remaining}", "window": window}
    bucket["remaining_fraction"] = remaining
    if reset is not None:
        bucket["reset_time"] = reset
    return bucket


def test_fixture_reports_one_window_per_group_bucket_with_used_percent_and_optional_reset() -> None:
    windows = parse_usage_windows(_FIXTURE.read_text(encoding="utf-8"), _OBSERVED)

    assert [(window.name, round(window.used_pct, 6), window.resets_at) for window in windows] == [
        ("Gemini Models 5h", 50.0, datetime(2026, 12, 13, 1, 12, 47, tzinfo=UTC)),
        ("Gemini Models 7d", 25.0, datetime(2026, 12, 18, 15, 24, 55, tzinfo=UTC)),
        ("Claude and GPT models 5h", 10.0, datetime(2026, 12, 13, 1, 47, 19, tzinfo=UTC)),
        ("Claude and GPT models 7d", 0.0, None),
    ]
    assert {window.observed_at for window in windows} == {_OBSERVED}


def test_out_of_range_fraction_drops_its_group_and_keeps_the_healthy_group() -> None:
    windows = parse_usage_windows(
        _report(
            groups=[
                _group(
                    "Gemini Models",
                    _bucket("weekly", 1.0018465518951416),
                    _bucket("5h", 0.5),
                ),
                _group("Claude and GPT models", _bucket("weekly", 0.75)),
            ]
        ),
        _OBSERVED,
    )

    assert [(window.name, window.used_pct, window.scope) for window in windows] == [
        ("Claude and GPT models 7d", 25.0, "agy:claude-gpt")
    ]


@pytest.mark.parametrize(
    "output",
    [
        pytest.param("Not signed in.\n", id="not-json"),
        pytest.param(
            _report(status="ERROR", groups=[_group("G", _bucket("5h", 1.0))]), id="error-status"
        ),
        pytest.param(json.dumps({"status": "SUCCESS"}), id="no-command-report"),
        pytest.param(_report(groups=[]), id="no-groups"),
        pytest.param(_report(groups=[_group("G")]), id="group-without-buckets"),
        pytest.param(_report(groups=[_group("G", _bucket("5h", 1.5))]), id="fraction-above-one"),
        pytest.param(_report(groups=[_group("G", _bucket("5h", -0.1))]), id="fraction-below-zero"),
        pytest.param(
            _report(groups=[_group("G", _bucket("5h", 1.0), _bucket("5h", 0.5))]),
            id="same-group-same-window-twice",
        ),
    ],
)
def test_unusable_reports_raise_instead_of_inventing_a_reading(output: str) -> None:
    with pytest.raises(ShikiruError):
        parse_usage_windows(output, _OBSERVED)
