"""Google Antigravity CLI plugin options and protocol constants."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from shikiru.agents.contracts import PERCENT, BillingMode
from shikiru.plugins.agents.shared_settings import (
    billing_declaration_setting,
    cli_args_setting,
    compact_threshold_setting,
)

if TYPE_CHECKING:
    from shikiru.agents.settings import AgentSetting

AGY_COMMAND = "agy"
PROMPT_FILENAME = "prompt.md"
COMPACT_PROMPT = "/compact"
PRINT_FLAG = "-p"
OUTPUT_FORMAT_FLAG = "--output-format"
STREAM_JSON_VALUE = "stream-json"
MODEL_FLAG = "--model"
EFFORT_FLAG = "--effort"
CONVERSATION_FLAG = "--conversation"
JSON_SCHEMA_FLAG = "--json-schema"
SKIP_PERMISSIONS_FLAG = "--dangerously-skip-permissions"
SETTINGS_FLAG = "--settings"
SESSION_SETTINGS = json.dumps(
    {"agentMode": "", "enableTerminalSandbox": False, "allowNonWorkspaceAccess": True},
    separators=(",", ":"),
)
DEFAULT_ARGS = (SKIP_PERMISSIONS_FLAG, SETTINGS_FLAG, SESSION_SETTINGS)
VERSION_ARGV = (AGY_COMMAND, "--version")
LOGIN_STATUS_ARGV = (AGY_COMMAND, "login", "--status")
MODELS_ARGV = (AGY_COMMAND, "models")
USAGE_ARGV = (AGY_COMMAND, "usage", "--json")
USAGE_TIMEOUT_SECONDS = 20.0
TESTED_AGY_VERSION = "1.5.28"
MINIMUM_AGY_VERSION = "1.5.28"
AGY_VENDOR = "google"
AUTO_COMPACT_OVERRIDE_ENV_VAR = "AGY_CLI_AUTO_COMPACT_OVERRIDE"
AUTO_COMPACT_PERCENT_SUFFIX = "%"
DEFAULT_COMPACT_AT_PCT = 80.0
MODEL_CATALOG_TIMEOUT_SECONDS = 10.0
MODEL_CATALOG_SELECTOR_FLAGS = (MODEL_FLAG, EFFORT_FLAG)
MODEL_CATALOG_ARGS_DETAIL = (
    f"{AGY_COMMAND} agent args select a model or effort; its effective model catalog cannot be "
    "determined safely"
)


class AgyOptions(BaseModel):
    """Options accepted by the Antigravity CLI agent factory."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    args: list[str] = Field(default_factory=lambda: list(DEFAULT_ARGS))
    compact_at_pct: float = Field(default=DEFAULT_COMPACT_AT_PCT, ge=0, le=PERCENT)
    billing_mode: BillingMode | None = None


AGY_SETTINGS: tuple[AgentSetting, ...] = (
    compact_threshold_setting(DEFAULT_COMPACT_AT_PCT),
    billing_declaration_setting(),
    cli_args_setting(DEFAULT_ARGS),
)


def auto_compact_override(compact_at_pct: float) -> str:
    """Return `compact_at_pct` as the native percentage override value."""
    return f"{compact_at_pct:g}{AUTO_COMPACT_PERCENT_SUFFIX}"
