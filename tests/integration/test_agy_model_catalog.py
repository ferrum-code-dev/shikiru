from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import AgentContext, ModelChoice
from shikiru.errors import ShikiruError
from shikiru.plugins.agents.agy.agent import create
from shikiru.plugins.agents.agy.catalog import parse_model_catalog
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import install_fake_agy
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from pathlib import Path

_MODELS_TEXT = """gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)
gemini-4-hydrogen-xhigh\tGemini 4 Hydrogen (XHigh)
gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)
gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)
"""


def test_model_catalog_groups_effort_variants_into_one_base_model() -> None:
    catalog = parse_model_catalog(_MODELS_TEXT)

    assert catalog.error is None
    assert catalog.complete
    assert catalog.supports_runtime_default
    assert catalog.models == (
        ModelChoice(model="gemini-4-hydrogen", efforts=("low", "medium", "high", "xhigh")),
    )


@pytest.mark.parametrize(
    ("listing", "expected"),
    [
        (
            "gemini-4-flash-low\tFlash (Low)\n",
            (ModelChoice(model="gemini-4-flash-low", efforts=None),),
        ),
        (
            "gemini-x\tX\ngemini-x-max\tX (Max)\n",
            (
                ModelChoice(model="gemini-x", efforts=None),
                ModelChoice(model="gemini-x-max", efforts=None),
            ),
        ),
        (
            "gemini-4-hydrogen-low\tLow\ngemini-4-hydrogen-high\tHigh\n",
            (ModelChoice(model="gemini-4-hydrogen", efforts=("low", "high")),),
        ),
    ],
    ids=(
        "lone-suffixed-name-stays-native",
        "suffix-on-a-listed-model-stays-native",
        "two-variants-group",
    ),
)
def test_model_catalog_keeps_native_model_ids_whose_suffix_is_part_of_the_name(
    listing: str, expected: tuple[ModelChoice, ...]
) -> None:
    assert parse_model_catalog(listing).models == expected


@pytest.mark.parametrize(
    ("output", "message"),
    [
        ("", "no models"),
        ("\n\n", "no models"),
        ("gemini-4-hydrogen-high Gemini 4 Hydrogen (High)\n", "unreadable"),
        ("gemini-4-hydrogen-high\tHigh\ngemini-4-hydrogen-high\tHigh again\n", "unreadable"),
    ],
)
def test_model_catalog_rejects_incomplete_or_malformed_listings(output: str, message: str) -> None:
    with pytest.raises(ShikiruError, match=message):
        parse_model_catalog(output)


@pytest.mark.asyncio
async def test_model_catalog_is_read_through_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    agent = create(AgentContext(options={}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO)))

    catalog = await agent.model_catalog()

    assert catalog.error is None
    assert catalog.models == (
        ModelChoice(model="gemini-4-hydrogen", efforts=("low", "medium", "high", "xhigh")),
    )


@pytest.mark.asyncio
async def test_model_catalog_reports_discovery_failure_when_models_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGY_MODELS_EXIT", "1")
    agent = create(AgentContext(options={}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO)))

    catalog = await agent.model_catalog()

    assert catalog.error is not None
    assert catalog.models == ()


def test_model_catalog_maps_each_legacy_variant_name_to_its_unified_rung() -> None:
    catalog = parse_model_catalog(_MODELS_TEXT)

    assert catalog.replacements == (
        ("gemini-4-hydrogen-low", "agy:gemini-4-hydrogen:low"),
        ("gemini-4-hydrogen-medium", "agy:gemini-4-hydrogen:medium"),
        ("gemini-4-hydrogen-high", "agy:gemini-4-hydrogen:high"),
        ("gemini-4-hydrogen-xhigh", "agy:gemini-4-hydrogen:xhigh"),
    )
