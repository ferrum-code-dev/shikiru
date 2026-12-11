"""Google Antigravity CLI plugin options and protocol constants."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from shikiru.agents.contracts import BillingMode
from shikiru.plugins.agents.shared_settings import (
    billing_declaration_setting,
    cli_args_setting,
)

if TYPE_CHECKING:
    from shikiru.agents.settings import AgentSetting

AGY_COMMAND = "agy"
PROMPT_FILENAME = "prompt.md"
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
TESTED_AGY_VERSION = "1.5.28"
MINIMUM_AGY_VERSION = "1.5.28"
AGY_VENDOR = "google"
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
    billing_mode: BillingMode | None = None


AGY_SETTINGS: tuple[AgentSetting, ...] = (
    billing_declaration_setting(),
    cli_args_setting(DEFAULT_ARGS),
)
