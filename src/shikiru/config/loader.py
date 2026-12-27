"""Merge packaged defaults, the project file and `--set` overrides into `Settings`."""

from __future__ import annotations

import re
import tomllib
from importlib import resources
from typing import TYPE_CHECKING, Any, cast

from pydantic import ValidationError

from shikiru.config.settings import (
    OrchestrationConfig,
    SessionSettings,
    Settings,
)
from shikiru.errors import ConfigError
from shikiru.paths import PROJECT_CONFIG_RELATIVE_PATH, project_config_path

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from pydantic_core import ErrorDetails

_PACKAGED_DEFAULTS_SOURCE = "defaults.toml"
_SET_OVERRIDE_SOURCE = "--set"
_IMPLEMENTER_LADDER_KEY = "roles.implementer.ladder"
_IMPLEMENTER_COMPLEXITY_KEY = "roles.implementer.complexity"
_BARE_WORD = re.compile(r"[A-Za-z0-9_-]+\Z")


def load_settings(project_dir: Path, overrides: Sequence[str] = ()) -> Settings:
    """Merge packaged defaults, `config.toml` and `--set` overrides into `Settings`."""
    merged, sources = _load_defaults()
    project_file = project_config_path(project_dir)
    if project_file.is_file():
        project_data = _parse_toml(project_file, PROJECT_CONFIG_RELATIVE_PATH)
        merged = _deep_merge(merged, project_data)
        _record_sources(sources, project_data, PROJECT_CONFIG_RELATIVE_PATH)
    set_keys: list[str] = []
    for override in overrides:
        key_path, value = _parse_set_override(override)
        fragment = _nest(key_path, value)
        merged = _deep_merge(merged, fragment)
        sources[key_path] = _SET_OVERRIDE_SOURCE
        set_keys.append(key_path)
    _reject_legacy_implementer_overrides(merged, set_keys)
    try:
        return Settings.model_validate(merged)
    except ValidationError as error:
        raise ConfigError(_format_validation_error(error, sources)) from error


def load_session_settings(overrides: Sequence[str] = ()) -> SessionSettings:
    """Load packaged session settings and applicable `--set` overrides outside a project."""
    merged, _sources = _load_defaults()
    try:
        for override in overrides:
            key_path, value = _parse_set_override(override)
            merged = _deep_merge(merged, _nest(key_path, value))
        return SessionSettings.model_validate(merged["sessions"])
    except (KeyError, ValidationError) as error:
        message = f"defaults.toml: invalid sessions settings: {error}"
        raise ConfigError(message) from error


def load_default_orchestration() -> OrchestrationConfig:
    """Return the packaged orchestration values used to seed the init wizard."""
    defaults, _ = _load_defaults()
    return OrchestrationConfig.model_validate(defaults["orchestration"])


def validate_project_config_text(text: str) -> Settings:
    """Validate rendered project config against packaged defaults before writing it."""
    merged, sources = _load_defaults()
    project_data = _parse_toml_text(text, PROJECT_CONFIG_RELATIVE_PATH)
    merged = _deep_merge(merged, project_data)
    _record_sources(sources, project_data, PROJECT_CONFIG_RELATIVE_PATH)
    try:
        return Settings.model_validate(merged)
    except ValidationError as error:
        raise ConfigError(_format_validation_error(error, sources)) from error


def _load_defaults() -> tuple[dict[str, Any], dict[str, str]]:
    defaults_text = (
        resources.files("shikiru.config").joinpath("defaults.toml").read_text(encoding="utf-8")
    )
    data = tomllib.loads(defaults_text)
    sources: dict[str, str] = {}
    _record_sources(sources, data, _PACKAGED_DEFAULTS_SOURCE)
    return data, sources


def _parse_toml(path: Path, source: str) -> dict[str, Any]:
    return _parse_toml_text(path.read_text(encoding="utf-8"), source)


def _parse_toml_text(text: str, source: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        message = f"{source}: {error}"
        raise ConfigError(message) from error


def _record_sources(
    sources: dict[str, str], data: dict[str, Any], source: str, prefix: str = ""
) -> None:
    for key, value in data.items():
        key_path = f"{prefix}.{key}" if prefix else key
        sources[key_path] = source
        if isinstance(value, dict):
            _record_sources(sources, cast("dict[str, Any]", value), source, key_path)


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in overlay.items():
        existing = merged.get(key)
        if isinstance(existing, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(
                cast("dict[str, Any]", existing), cast("dict[str, Any]", value)
            )
        else:
            merged[key] = value
    return merged


def _nest(key_path: str, value: Any) -> dict[str, Any]:
    parts = key_path.split(".")
    fragment: dict[str, Any] = value
    for part in reversed(parts):
        fragment = {part: fragment}
    return fragment


def _parse_set_override(text: str) -> tuple[str, Any]:
    key_path, separator, raw_value = text.partition("=")
    if not separator or not key_path:
        message = f"{_SET_OVERRIDE_SOURCE}: {text!r} is not key.path=value"
        raise ConfigError(message)
    try:
        value = _parse_set_value(raw_value)
    except ConfigError as error:
        raise _invalid_set_override(key_path, error) from error
    return key_path, value


def _invalid_set_override(key_path: str, error: ConfigError) -> ConfigError:
    message = f"{_SET_OVERRIDE_SOURCE}: {key_path}: {error}"
    return ConfigError(message)


def _reject_legacy_implementer_overrides(merged: dict[str, Any], set_keys: Sequence[str]) -> None:
    roles = merged.get("roles")
    if not isinstance(roles, dict):
        return
    implementer = cast("dict[str, Any]", roles).get("implementer")
    if (
        not isinstance(implementer, dict)
        or cast("dict[str, Any]", implementer).get("levels") is None
    ):
        return
    complexity_prefix = f"{_IMPLEMENTER_COMPLEXITY_KEY}."
    for key_path in set_keys:
        if key_path in (
            _IMPLEMENTER_LADDER_KEY,
            _IMPLEMENTER_COMPLEXITY_KEY,
        ) or key_path.startswith(complexity_prefix):
            message = (
                f"{_SET_OVERRIDE_SOURCE}: {key_path}: cannot override legacy implementer "
                "ladder or complexity when roles.implementer.levels is configured"
            )
            raise ConfigError(message)


def _parse_set_value(raw_value: str) -> Any:
    try:
        return tomllib.loads(f"v = {raw_value}")["v"]
    except tomllib.TOMLDecodeError as error:
        if _BARE_WORD.fullmatch(raw_value):
            return raw_value
        message = f"{raw_value!r} is neither a TOML value nor a bare word"
        raise ConfigError(message) from error


def _format_validation_error(error: ValidationError, sources: dict[str, str]) -> str:
    lines = [_format_single_error(err, sources) for err in error.errors()]
    return "\n".join(lines)


def _format_single_error(err: ErrorDetails, sources: dict[str, str]) -> str:
    dotted = ".".join(str(part) for part in err["loc"])
    source = _source_for(dotted, sources)
    return f"{source}: {dotted}: {err['msg']}"


def _source_for(dotted: str, sources: dict[str, str]) -> str:
    parts = dotted.split(".")
    for end in range(len(parts), 0, -1):
        candidate = ".".join(parts[:end])
        if candidate in sources:
            return sources[candidate]
    return PROJECT_CONFIG_RELATIVE_PATH
