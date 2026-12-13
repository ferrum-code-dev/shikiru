"""Google Antigravity CLI plugin options and protocol constants."""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from shikiru.agents.contracts import PERCENT, BillingMode
from shikiru.agents.settings import AgentSetting, SettingKind
from shikiru.plugins.agents.shared_settings import (
    billing_declaration_setting,
    cli_args_setting,
    compact_threshold_setting,
)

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
SANDBOX_FLAG = "--sandbox"
SANDBOX_OFF = "off"
SANDBOX_ON = "on"
SANDBOX_TOOL_PERMISSION = "proceed-in-sandbox"
SANDBOX_SETTING_AGENT_MODE = "agentMode"
SANDBOX_SETTING_ENABLED = "enableTerminalSandbox"
SANDBOX_SETTING_TOOL_PERMISSION = "toolPermission"
SANDBOX_SETTING_WORKSPACE_ACCESS = "allowNonWorkspaceAccess"
SANDBOX_SETTING_PERMISSIONS = "permissions"
SANDBOX_SETTING_ALLOW = "allow"
SANDBOX_WRITE_RULE = "write_file({path})"
SANDBOX_READ_RULE = "read_file({path})"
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
CONTEXT_WINDOW_TIMEOUT_SECONDS = 30.0
TESTED_AGY_VERSION = "1.5.28"
MINIMUM_AGY_VERSION = "1.5.28"
AGY_VENDOR = "google"
AUTO_COMPACT_OVERRIDE_ENV_VAR = "AGY_CLI_AUTO_COMPACT_OVERRIDE"
AUTO_COMPACT_PERCENT_SUFFIX = "%"
SANDBOX_KEY = "sandbox"
DEFAULT_COMPACT_AT_PCT = 80.0
MODEL_CATALOG_TIMEOUT_SECONDS = 10.0
MODEL_CATALOG_SELECTOR_FLAGS = (MODEL_FLAG, EFFORT_FLAG)
MODEL_CATALOG_ARGS_DETAIL = (
    f"{AGY_COMMAND} agent args select a model or effort; its effective model catalog cannot be "
    "determined safely"
)


SandboxMode = Literal["off", "on"]


class AgyOptions(BaseModel):
    """Options accepted by the Antigravity CLI agent factory."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    args: list[str] = Field(default_factory=lambda: list(DEFAULT_ARGS))
    compact_at_pct: float = Field(default=DEFAULT_COMPACT_AT_PCT, ge=0, le=PERCENT)
    billing_mode: BillingMode | None = None
    sandbox: SandboxMode = SANDBOX_OFF


AGY_SETTINGS: tuple[AgentSetting, ...] = (
    compact_threshold_setting(DEFAULT_COMPACT_AT_PCT),
    billing_declaration_setting(),
    cli_args_setting(DEFAULT_ARGS),
    AgentSetting(
        key=SANDBOX_KEY,
        label="Sandbox",
        help=(
            "on confines each agent to its task worktree, plans and run directory, and runs it "
            "without the permission bypass; off keeps the default unsandboxed session."
        ),
        kind=SettingKind.CHOICE,
        default=SANDBOX_OFF,
        choices=(SANDBOX_OFF, SANDBOX_ON),
    ),
)


def auto_compact_override(compact_at_pct: float) -> str:
    """Return `compact_at_pct` as the native percentage override value."""
    return f"{compact_at_pct:g}{AUTO_COMPACT_PERCENT_SUFFIX}"
