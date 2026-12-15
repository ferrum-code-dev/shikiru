"""The headless agent plugin contract."""

from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass, field
from difflib import get_close_matches
from enum import StrEnum, auto
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal, Protocol, cast

from pydantic import ConfigDict

from shikiru.errors import ConfigError
from shikiru.process import ignore_started

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
    from datetime import datetime, timedelta
    from pathlib import Path

    from shikiru.clock import Clock
    from shikiru.process import SubprocessRunner

_RUNG_SEPARATOR = ":"
_VALID_RUNG_PART_COUNTS = (2, 3)

RUN_DIR_ENV_VAR = "SHIKIRU_RUN_DIR"
ROLE_ENV_VAR = "SHIKIRU_ROLE"
PROJECT_ENV_VAR = "SHIKIRU_PROJECT"
TASK_ENV_VAR = "SHIKIRU_TASK"
SLOT_ENV_VAR = "SHIKIRU_SLOT"
SHIKIRU_MODULE = "shikiru"
DOCTOR_TIMEOUT_SECONDS = 60.0
PERCENT = 100
TOOL_DETAIL_MAX_CHARS = 160
MODEL_SUGGESTION_CUTOFF = 0.6
RUNTIME_DEFAULT_MODEL = "default"
COST_BASIS_UNKNOWN = "unknown"
COST_BASIS_BILLED = "billed"
COST_BASIS_API_EQUIVALENT = "api_equivalent"
_SAFE_PATH_FLAG = "-P"
_MODULE_FLAG = "-m"


def module_argv(module: str, *arguments: str) -> tuple[str, ...]:
    """Return the argv running `module` with this Shikiru installation's interpreter."""
    return (sys.executable, _SAFE_PATH_FLAG, _MODULE_FLAG, module, *arguments)


def module_command(module: str, *arguments: str) -> str:
    """Return a shell command running `module` with this installation's interpreter."""
    return shlex.join(module_argv(module, *arguments))


def shikiru_argv(*arguments: str) -> tuple[str, ...]:
    """Return the argv running this Shikiru installation, independent of PATH."""
    return module_argv(SHIKIRU_MODULE, *arguments)


def shikiru_command(*arguments: str) -> str:
    """Return a shell command running this Shikiru installation, independent of PATH."""
    return module_command(SHIKIRU_MODULE, *arguments)


def role_dir(run_dir: Path, role: str) -> Path:
    """Return `role`'s directory under `run_dir`, where its per-role files live."""
    return run_dir / role


CostBasis = Literal["billed", "api_equivalent", "unknown"]
BillingMode = Literal["api", "subscription", "unknown"]
BillingSource = Literal["provider_reported", "operator_config", "unknown"]

BILLING_MODE_API: Final = "api"
BILLING_MODE_SUBSCRIPTION: Final = "subscription"
BILLING_MODE_UNKNOWN: Final = "unknown"
BILLING_SOURCE_PROVIDER_REPORTED: Final = "provider_reported"
BILLING_SOURCE_OPERATOR_CONFIG: Final = "operator_config"
BILLING_SOURCE_UNKNOWN: Final = "unknown"
BILLING_MODES: Final = (BILLING_MODE_API, BILLING_MODE_SUBSCRIPTION, BILLING_MODE_UNKNOWN)
BILLING_SOURCES: Final = (
    BILLING_SOURCE_PROVIDER_REPORTED,
    BILLING_SOURCE_OPERATOR_CONFIG,
    BILLING_SOURCE_UNKNOWN,
)
_MISSING_BILLING_DECLARATION = object()


class FailureKind(StrEnum):
    """Why a turn failed; `AUTH` includes provider access refusals needing operator action."""

    QUOTA = auto()
    UNAVAILABLE = auto()
    AUTH = auto()
    OTHER = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class Rung:
    """One `{agent, model, effort}` entry of a role's ladder."""

    __pydantic_config__: ClassVar[ConfigDict] = ConfigDict(extra="forbid")

    agent: str
    model: str
    effort: str | None = None


@dataclass(frozen=True)
class Usage:
    """Cumulative usage with input, cache reads, cache writes and output counted separately.

    A turn's reported usage is `spec.usage` plus every model call made by the process, across all
    runs the process executes, including runs started by background tasks after the prompt run. A
    plugin must never report only the last run.
    """

    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float | None
    cost_basis: CostBasis
    context_used_pct: float | None


@dataclass(frozen=True)
class TokenCounts:
    """Token counts for one prompt and completion."""

    input: int
    output: int
    cache_read: int
    cache_write: int
    price_input: bool = True


"""Price each reliably attributable call once from its token counts.

Calls are priced individually at their prompt-length tier, and `vendor` is the OpenRouter
namespace used to look up the price. The estimate covers only the usage that can be priced;
missing counts or missing prices for one category do not erase the priceable categories. The
cost stays unknown only when no call is priceable, and historical usage is not re-priced.
"""

type PriceUsage = Callable[
    [Usage, Usage, Mapping[str, Any], str, Sequence[tuple[str, TokenCounts]]], Usage
]


@dataclass(frozen=True)
class BillingDeclaration:
    """A plugin's normalized billing mode and the source that established it."""

    mode: BillingMode
    source: BillingSource


UNKNOWN_BILLING_DECLARATION = BillingDeclaration(
    mode=BILLING_MODE_UNKNOWN,
    source=BILLING_SOURCE_UNKNOWN,
)


QUOTA_WINDOW_FIVE_HOUR = "5h"
QUOTA_WINDOW_SEVEN_DAY = "7d"


@dataclass(frozen=True)
class QuotaWindow:
    """One quota window an agent plugin reports, with `used_pct` in percent (0-100).

    `scope` is the quota scope the window belongs to, or `None` for the agent's own scope; see
    `QuotaScoping`.
    """

    name: str
    used_pct: float
    resets_at: datetime | None
    observed_at: datetime
    scope: str | None = None


QUOTA_EXHAUSTED_PCT = 100.0


def is_exhausted(window: QuotaWindow) -> bool:
    """Return whether `window` reports no remaining quota."""
    return window.used_pct >= QUOTA_EXHAUSTED_PCT


def exhausted_reset(windows: Sequence[QuotaWindow], now: datetime) -> datetime | None:
    """Return when every exhausted, not yet reset window is available again, or `None`.

    Windows that are not exhausted or whose reset is unknown or past say nothing about when
    quota returns, so a reading without such evidence leaves the reset unknown.
    """
    pending = [
        window.resets_at
        for window in windows
        if is_exhausted(window) and window.resets_at is not None and window.resets_at > now
    ]
    return max(pending) if pending else None


@dataclass(frozen=True)
class QuotaReading:
    """The latest usable quota sample for the account and bucket that gate an agent's dispatch.

    A plugin returns only readings it can attribute to its own provider, account and quota
    bucket; samples of other buckets, null windows or older evidence are never included.
    """

    windows: tuple[QuotaWindow, ...]
    observed_at: datetime


@dataclass(frozen=True)
class CheckResult:
    """One named check from `Agent.doctor()`, such as binary, version or login."""

    name: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class ModelChoice:
    """One model and its authoritative explicit effort choices."""

    model: str
    efforts: tuple[str, ...] | None
    offered: bool = True


@dataclass(frozen=True)
class ModelCatalog:
    """Authoritative agent model choices, or the reason discovery is unavailable.

    `replacements` maps each model name the agent no longer accepts to the rung text that replaces
    it, so an unsupported choice can name its replacement.
    """

    models: tuple[ModelChoice, ...] = ()
    error: str | None = None
    complete: bool = False
    supports_runtime_default: bool = False
    replacements: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ModelChoiceAssessment:
    """One configured choice; `supported` is `None` when catalog evidence is incomplete."""

    supported: bool | None
    detail: str


@dataclass(frozen=True)
class SessionStarted:
    """A new or resumed agent session started."""

    session_id: str


@dataclass(frozen=True)
class Message:
    """Text emitted by the agent while it works."""

    text: str


class ToolKind(StrEnum):
    """What an agent tool does, classified by the plugin that owns its tool names."""

    RAN = auto()
    EDITED = auto()
    READ = auto()
    SEARCHED = auto()


@dataclass(frozen=True)
class ToolStarted:
    """A named agent tool started with a short description.

    `kind` classifies the tool for timeline verbs; `None` means the tool has no
    known verb and the timeline shows its raw name. `invocation` is the full command a shell
    tool ran, before `detail` was shortened for display; operators recognise commands in it.
    """

    name: str
    detail: str
    kind: ToolKind | None = None
    invocation: str = field(default="", compare=False)


@dataclass(frozen=True)
class ToolDetailReported:
    """A tool's readable detail arrived after it started, without changing its running state."""

    name: str | None
    detail: str


class ToolOutcome(StrEnum):
    """A tool result the agent can reliably classify as successful or failed."""

    SUCCESS = auto()
    FAILURE = auto()


@dataclass(frozen=True)
class ToolFinished:
    """A named agent tool finished, with the detail its result revealed, if any."""

    name: str
    outcome: ToolOutcome | None = None
    exit_code: int | None = None
    detail: str = ""


@dataclass(frozen=True)
class UsageReported:
    """The agent's cumulative usage for this session.

    Reported usage is `spec.usage` plus every model call made by the process, across all runs the
    process executes, including runs started by background tasks after the prompt run. Never
    report only the last run.
    """

    usage: Usage


@dataclass(frozen=True)
class QuotaReported:
    """The quota windows reported by the agent."""

    windows: tuple[QuotaWindow, ...]


@dataclass(frozen=True)
class Compacted:
    """The agent compacted its context, with token counts when reported."""

    pre_tokens: int | None = None
    post_tokens: int | None = None


@dataclass(frozen=True)
class ContextWindowReported:
    """The context window, in tokens, of the model this turn ran on, as the agent reported it."""

    tokens: int


@dataclass(frozen=True)
class EvidenceFault:
    """Evidence the agent keeps for the turn could not be read; the turn's result still stands.

    `scope` names the evidence that failed; `None` is the agent's session log.
    """

    message: str
    scope: str | None = None


@dataclass(frozen=True)
class EvidenceRecovered:
    """Evidence the agent keeps for the turn is readable again.

    `scope` names the evidence that is readable again; `None` is the agent's session log.
    """

    scope: str | None = None


@dataclass(frozen=True)
class TurnEnded:
    """A turn finished; `last_message` is the agent's final message for it.

    `stopped` is true when the engine stopped the turn after its report instead of the
    agent ending it itself.
    """

    last_message: str
    stopped: bool = False


@dataclass(frozen=True)
class TurnFailed:
    """A turn failed; `resets_at` is set only for a known quota reset."""

    kind: FailureKind
    message: str
    resets_at: datetime | None


type AgentSignal = (
    SessionStarted
    | Message
    | ToolStarted
    | ToolDetailReported
    | ToolFinished
    | UsageReported
    | QuotaReported
    | Compacted
    | ContextWindowReported
    | EvidenceFault
    | EvidenceRecovered
    | TurnEnded
    | TurnFailed
)


@dataclass(frozen=True)
class TurnSpec:
    """Everything an agent needs to run one headless turn.

    `usage` is the session's cumulative usage before this turn. A turn's reported usage is
    `usage` plus every model call made by the process, across all runs the process executes,
    including runs started by background tasks after the prompt run; never report only the last
    run.
    `on_process` receives the id of every process the turn spawns, a context retry included,
    before that process starts running (`SubprocessRunner.spawn(on_started=...)`).
    `billing_mode` is the declaration recorded for the run this turn belongs to.
    `context_window` is the window in tokens last reported for `rung`'s agent and model, or `None`
    when none has been reported; an agent must not assume one.
    """

    rung: Rung
    role: str
    prompt: str
    cwd: Path
    run_dir: Path
    turn_dir: Path
    add_dirs: tuple[Path, ...]
    env: Mapping[str, str]
    session_id: str | None
    usage: Usage | None
    on_process: Callable[[int], None] = ignore_started
    billing_mode: BillingMode = BILLING_MODE_UNKNOWN
    context_window: int | None = None


class Turn(Protocol):
    """One headless agent turn, with one consumer for its normalized signal stream."""

    @property
    def pid(self) -> int:
        """Return the operating system id for the process running now."""
        ...

    def signals(self) -> AsyncIterator[AgentSignal]:
        """Yield this turn's normalized signals to its single reader."""
        ...

    async def stop(self) -> None:
        """Terminate the process while leaving the session resumable."""
        ...


class HeadlessAgent(Protocol):
    """One-shot, schema-constrained calls without a session."""

    async def ask(
        self,
        prompt: str,
        schema: Mapping[str, Any],
        model: str,
        effort: str | None,
        cwd: Path,
        timeout: timedelta,
    ) -> Mapping[str, Any]:
        """Run one schema-constrained prompt and return its structured output."""
        ...


class Agent(Protocol):
    """A headless agent CLI plugin."""

    name: str

    async def start_turn(self, spec: TurnSpec) -> Turn:
        """Start one new or resumed agent turn."""
        ...

    def interactive_command(self, session_id: str, run_dir: Path, rung: Rung) -> Sequence[str]:
        """Return the command that resumes `session_id` on `rung` for an operator take-over.

        `rung.agent` owns `session_id`; `run_dir` is the task's run directory, and the command
        runs in the task root.
        """
        ...

    async def doctor(self, models: Sequence[str]) -> list[CheckResult]:
        """Run this agent's binary, version and login checks, plus checks for `models`.

        `models` are the models the configured ladders select for this agent; empty when
        the agent is only being detected.
        """
        ...

    def headless(self) -> HeadlessAgent | None:
        """Return this agent's one-shot, schema-constrained caller when available."""
        ...


class BillingDeclarationProvider(Protocol):
    """Optional agent capability that supplies an explicit billing declaration."""

    @property
    def billing_declaration(self) -> BillingDeclaration: ...


class QuotaProbe(Protocol):
    """Optional agent capability that reads fresh quota evidence without running a turn."""

    def read_quota(self, since: datetime) -> QuotaReading | None:
        """Return the latest applicable reading observed after `since`, or `None` if none exists.

        It may block: the engine calls it on a thread of its own, one at a time per agent, and
        never interrupts it. An unreadable source raises `ShikiruError`.
        """
        ...


def usage_limits_for(agent: Agent) -> Callable[[], Awaitable[tuple[QuotaWindow, ...]]] | None:
    """Return an agent's optional display-only usage limits reader, or `None` when it has none.

    The windows are for the dashboard alone: they are never stored as quota readings, so they
    cannot block dispatch, release a block or choose a ladder rung. The reader must be bounded.
    """
    reader: object = getattr(agent, "usage_limits", None)
    if not callable(reader):
        return None
    return cast("Callable[[], Awaitable[tuple[QuotaWindow, ...]]]", reader)


class ModelCatalogProvider(Protocol):
    """Optional agent capability for authoritative model and per-model effort choices."""

    async def model_catalog(self) -> ModelCatalog: ...


class _ModelCatalogMethod(Protocol):
    async def __call__(self) -> object: ...


def billing_declaration_for(agent: Agent) -> BillingDeclaration:
    """Return an agent's valid optional billing declaration, or unknown for old plugins."""
    declaration = getattr(agent, "billing_declaration", _MISSING_BILLING_DECLARATION)
    if declaration is _MISSING_BILLING_DECLARATION:
        return UNKNOWN_BILLING_DECLARATION
    if not isinstance(declaration, BillingDeclaration):
        message = f"agent {agent.name!r} returned an invalid billing declaration"
        raise ConfigError(message)
    if declaration.mode not in BILLING_MODES or declaration.source not in BILLING_SOURCES:
        message = f"agent {agent.name!r} returned an unsupported billing declaration"
        raise ConfigError(message)
    if declaration.mode != BILLING_MODE_UNKNOWN and declaration.source == BILLING_SOURCE_UNKNOWN:
        message = f"agent {agent.name!r} declared a billing mode without its source"
        raise ConfigError(message)
    return declaration


QUOTA_SCOPE_SEPARATOR = ":"


class QuotaScoping(Protocol):
    """Optional agent capability that splits the agent's quota into model-group scopes.

    A scope is the agent's name, or `<agent>:<group>`. A block or window keyed by the agent name
    alone covers every group, and a rung whose group cannot be identified uses the agent name.
    An agent without this capability has only its own scope.
    """

    def quota_scope(self, model: str) -> str:
        """Return the scope of a rung using `model`, or the agent name when its group is unknown."""
        ...

    def quota_scopes(self) -> tuple[str, ...]:
        """Return the group scopes the agent reports, each `<agent>:<group>`."""
        ...


def quota_scoping_for(agent: Agent) -> QuotaScoping | None:
    """Return an agent's optional quota scoping capability, or `None` when it has none."""
    scope: object = getattr(agent, "quota_scope", None)
    scopes: object = getattr(agent, "quota_scopes", None)
    if not callable(scope) or not callable(scopes):
        return None
    return cast("QuotaScoping", agent)


def quota_probe_for(agent: Agent) -> QuotaProbe | None:
    """Return an agent's optional quota probe capability, or `None` when it has none."""
    probe: object = getattr(agent, "read_quota", None)
    return cast("QuotaProbe", agent) if callable(probe) else None


async def model_catalog_for(agent: Agent) -> ModelCatalog | None:
    """Return an optional agent catalog, rejecting malformed plugin capability results."""
    provider: object = getattr(agent, "model_catalog", None)
    if provider is None:
        return None
    if not callable(provider):
        message = f"agent {agent.name!r} returned an invalid model catalog capability"
        raise ConfigError(message)
    catalog_value: object = await cast("_ModelCatalogMethod", provider)()
    if not isinstance(catalog_value, ModelCatalog):
        message = f"agent {agent.name!r} returned an invalid model catalog"
        raise ConfigError(message)
    catalog = catalog_value
    if catalog.error is not None and (
        not catalog.error.strip() or catalog.models or catalog.complete
    ):
        message = f"agent {agent.name!r} returned an inconsistent model catalog"
        raise ConfigError(message)
    model_names: set[str] = set()
    for choice in catalog.models:
        if not choice.model:
            message = f"agent {agent.name!r} returned an invalid model choice"
            raise ConfigError(message)
        if choice.model in model_names:
            message = f"agent {agent.name!r} returned duplicate model choices"
            raise ConfigError(message)
        model_names.add(choice.model)
        if choice.efforts is not None and (
            any(not effort for effort in choice.efforts)
            or len(set(choice.efforts)) != len(choice.efforts)
        ):
            message = f"agent {agent.name!r} returned invalid effort choices"
            raise ConfigError(message)
    return catalog


def assess_model_choice(
    model: str, effort: str | None, catalog: ModelCatalog
) -> ModelChoiceAssessment:
    """Classify a configured choice using only its agent's catalog evidence."""
    if catalog.error is not None:
        supported = None
        detail = f"model catalog unavailable: {catalog.error}"
    elif model == RUNTIME_DEFAULT_MODEL:
        supported, detail = _runtime_default_assessment(effort, catalog.supports_runtime_default)
    else:
        model_choice = next((choice for choice in catalog.models if choice.model == model), None)
        if model_choice is None:
            supported, detail = _unlisted_model_assessment(model, catalog)
        elif effort is None:
            supported = True
            detail = f"model {model_choice.model!r} is listed; native effort default is selected"
        elif model_choice.efforts is None:
            supported = None
            detail = (
                f"effort {effort!r} for model {model_choice.model!r} could not be verified because "
                "the catalog does not report per-model effort choices; leave effort unset"
            )
        elif not model_choice.efforts:
            supported = False
            detail = (
                f"model {model_choice.model!r} has no explicit effort choices; leave effort unset"
            )
        else:
            issue = _unsupported_effort_issue(effort, model_choice.model, model_choice.efforts)
            supported = issue is None
            detail = issue or f"model {model_choice.model!r} supports effort {effort!r}"
    return ModelChoiceAssessment(supported, detail)


def _unlisted_model_assessment(model: str, catalog: ModelCatalog) -> tuple[bool | None, str]:
    if not catalog.complete:
        return None, f"model {model!r} could not be verified because the catalog is incomplete"
    replacement = dict(catalog.replacements).get(model)
    if replacement is not None:
        return False, f"unsupported model {model!r}; use {replacement!r}"
    names = tuple(choice.model for choice in catalog.models)
    suggestion = _choice_suggestion(model, names)
    if suggestion is not None:
        return False, f"unsupported model {model!r}; use {suggestion!r}"
    return False, (
        f"unsupported model {model!r}; available model identifiers: {', '.join(names) or 'none'}"
    )


def _runtime_default_assessment(effort: str | None, declared: bool) -> tuple[bool | None, str]:
    if not declared:
        return False, (
            f"unsupported model {RUNTIME_DEFAULT_MODEL!r}; this agent does not declare "
            "a runtime default model"
        )
    if effort is None:
        return True, "runtime default model is selected; native effort default is selected"
    return None, (
        f"effort {effort!r} for the runtime default model could not be verified because "
        "the catalog does not report its effort choices; leave effort unset"
    )


def _unsupported_effort_issue(
    effort: str, model: str, supported_efforts: Sequence[str]
) -> str | None:
    if effort in supported_efforts:
        return None
    suggestion = _choice_suggestion(effort, supported_efforts)
    detail = (
        f"unsupported effort {effort!r} for model {model!r}; "
        f"supported efforts: {', '.join(supported_efforts)}"
    )
    if suggestion is not None:
        detail = f"{detail}; use {suggestion!r}"
    return detail


def _choice_suggestion(value: str, choices: Sequence[str]) -> str | None:
    folded = {choice.casefold(): choice for choice in choices}
    exact_casefold = folded.get(value.casefold())
    if exact_casefold is not None:
        return exact_casefold
    matches = get_close_matches(
        value.casefold(),
        [choice.casefold() for choice in choices],
        n=1,
        cutoff=MODEL_SUGGESTION_CUTOFF,
    )
    if not matches:
        return None
    return folded[matches[0]]


@dataclass(frozen=True)
class AgentContext:
    """What an agent factory needs to validate options and build its plugin."""

    options: Mapping[str, Any]
    runner: SubprocessRunner
    clock: Clock
    price_usage: PriceUsage | None = None


type AgentFactory = Callable[[AgentContext], Agent]


def parse_rung(text: str) -> Rung:
    """Parse `agent:model` or `agent:model:effort`, raising `ConfigError` if malformed."""
    parts = text.split(_RUNG_SEPARATOR)
    if len(parts) not in _VALID_RUNG_PART_COUNTS or not all(parts):
        message = f"{text!r} is not a valid rung; expected agent:model or agent:model:effort"
        if len(parts) > max(_VALID_RUNG_PART_COUNTS):
            message = f"{message}; a model or effort containing ':' must use the table form"
        raise ConfigError(message)
    agent, model, *effort = parts
    return Rung(agent=agent, model=model, effort=effort[0] if effort else None)


def short_rung_text(rung: Rung) -> str | None:
    """Return `rung` as `agent:model[:effort]` when parsing that text gives back `rung`."""
    parts = [rung.agent, rung.model]
    if rung.effort is not None:
        parts.append(rung.effort)
    text = _RUNG_SEPARATOR.join(parts)
    try:
        parsed = parse_rung(text)
    except ConfigError:
        return None
    return text if parsed == rung else None
