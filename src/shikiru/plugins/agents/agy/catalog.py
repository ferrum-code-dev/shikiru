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
    from shikiru.process import SubprocessRunner

_FIELD_SEPARATOR = "\t"
_NO_DIAGNOSTIC_DETAIL = "no diagnostic output"
_UNREADABLE_OUTPUT_MESSAGE = f"{AGY_COMMAND} models printed an unreadable model catalog"
_EMPTY_CATALOG_MESSAGE = (
    f"{AGY_COMMAND} models returned no models; the catalog is not authoritative"
)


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
    """Return the choices in `agy models`' tab-separated output; per-model efforts are unknown."""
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
    return ModelCatalog(
        models=tuple(ModelChoice(model=model, efforts=None) for model in models),
        complete=True,
        supports_runtime_default=True,
    )
