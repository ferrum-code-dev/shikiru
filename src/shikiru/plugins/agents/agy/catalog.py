"""Antigravity CLI model catalog discovery."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shikiru.agents.contracts import ModelCatalog, ModelChoice
from shikiru.errors import ShikiruError
from shikiru.plugins.agents.agy.options import (
    AGY_COMMAND,
    MODEL_CATALOG_TIMEOUT_SECONDS,
    MODELS_ARGV,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

    from shikiru.process import SubprocessRunner

_FIELD_SEPARATOR = "\t"
_NO_DIAGNOSTIC_DETAIL = "no diagnostic output"
_UNREADABLE_OUTPUT_MESSAGE = f"{AGY_COMMAND} models printed an unreadable model catalog"
_EMPTY_CATALOG_MESSAGE = (
    f"{AGY_COMMAND} models returned no models; the catalog is not authoritative"
)
KNOWN_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")
_EFFORT_RANK = {effort: rank for rank, effort in enumerate(KNOWN_EFFORTS)}
_EFFORT_SUFFIX_SEPARATOR = "-"
_MIN_VARIANTS_TO_GROUP = 2


async def read_model_catalog(runner: SubprocessRunner) -> ModelCatalog:
    """Read the models `agy models` lists, returning a catalog error on any failure."""
    try:
        result = await runner.run(
            MODELS_ARGV,
            timeout=MODEL_CATALOG_TIMEOUT_SECONDS,
            check=False,
        )
    except (FileNotFoundError, ShikiruError) as error:
        return ModelCatalog(error=f"{AGY_COMMAND} model discovery failed: {error}")
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or _NO_DIAGNOSTIC_DETAIL
        message = f"{AGY_COMMAND} models failed with exit code {result.returncode}: {detail}"
        return ModelCatalog(error=message)
    try:
        return parse_model_catalog(result.stdout)
    except ShikiruError as error:
        return ModelCatalog(error=str(error))


def parse_model_catalog(output: str) -> ModelCatalog:
    """Return the base-model choices in `agy models`' output, grouping effort variants."""
    models: list[str] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        identifier, separator, _ = line.partition(_FIELD_SEPARATOR)
        if not separator or not identifier or identifier in models:
            raise ShikiruError(_UNREADABLE_OUTPUT_MESSAGE)
        models.append(identifier)
    if not models:
        raise ShikiruError(_EMPTY_CATALOG_MESSAGE)
    grouped = _grouped_bases(models)
    choices: dict[str, ModelChoice] = {}
    for identifier in models:
        key = _choice_key(identifier, grouped)
        choices.setdefault(key, ModelChoice(model=key, efforts=grouped.get(key)))
    return ModelCatalog(
        models=tuple(choices.values()),
        complete=True,
        supports_runtime_default=True,
        replacements=_legacy_replacements(grouped),
    )


def _legacy_replacements(grouped: Mapping[str, tuple[str, ...]]) -> tuple[tuple[str, str], ...]:
    return tuple(
        (
            f"{base}{_EFFORT_SUFFIX_SEPARATOR}{effort}",
            f"{AGY_COMMAND}:{base}:{effort}",
        )
        for base, efforts in grouped.items()
        for effort in efforts
    )


def _choice_key(identifier: str, grouped: Mapping[str, tuple[str, ...]]) -> str:
    if identifier in grouped:
        return identifier
    variant = _split_variant(identifier)
    if variant is not None and variant[0] in grouped:
        return variant[0]
    return identifier


def _grouped_bases(models: list[str]) -> dict[str, tuple[str, ...]]:
    variants: dict[str, list[str]] = {}
    for identifier in models:
        variant = _split_variant(identifier)
        if variant is None:
            continue
        base, effort = variant
        variants.setdefault(base, []).append(effort)
    return {
        base: tuple(sorted(efforts, key=lambda effort: _EFFORT_RANK[effort]))
        for base, efforts in variants.items()
        if len(efforts) >= _MIN_VARIANTS_TO_GROUP
    }


def _split_variant(identifier: str) -> tuple[str, str] | None:
    for effort in KNOWN_EFFORTS:
        suffix = f"{_EFFORT_SUFFIX_SEPARATOR}{effort}"
        if identifier.endswith(suffix):
            base = identifier[: -len(suffix)]
            if base:
                return base, effort
    return None


def variant_to_base_map(catalog: ModelCatalog) -> dict[str, str]:
    """Return the verified variant to base mapping for the catalog's grouped models."""
    mapping: dict[str, str] = {}
    if catalog.error is not None:
        return mapping
    for choice in catalog.models:
        if choice.efforts is None:
            continue
        for effort in choice.efforts:
            mapping[f"{choice.model}{_EFFORT_SUFFIX_SEPARATOR}{effort}"] = choice.model
    return mapping
