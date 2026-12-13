"""Google Antigravity CLI headless turn plugin."""

from __future__ import annotations

import asyncio
import os
import re
from typing import TYPE_CHECKING

from pydantic import ValidationError

from shikiru.agents.contracts import (
    BILLING_SOURCE_OPERATOR_CONFIG,
    DOCTOR_TIMEOUT_SECONDS,
    RUNTIME_DEFAULT_MODEL,
    UNKNOWN_BILLING_DECLARATION,
    BillingDeclaration,
    CheckResult,
    ModelCatalog,
    QuotaReading,
    assess_model_choice,
)
from shikiru.agents.sdk.model_prices import model_prices
from shikiru.agents.sdk.turn import StreamingTurn
from shikiru.errors import ShikiruError
from shikiru.plugins.agents.agy.catalog import read_model_catalog, variant_to_base_map
from shikiru.plugins.agents.agy.headless import AgyHeadless
from shikiru.plugins.agents.agy.home import agy_home
from shikiru.plugins.agents.agy.options import (
    AGY_COMMAND,
    AGY_SETTINGS,
    AUTO_COMPACT_OVERRIDE_ENV_VAR,
    CONVERSATION_FLAG,
    EFFORT_FLAG,
    LOGIN_STATUS_ARGV,
    MINIMUM_AGY_VERSION,
    MODEL_CATALOG_ARGS_DETAIL,
    MODEL_CATALOG_SELECTOR_FLAGS,
    MODEL_FLAG,
    SANDBOX_ON,
    TESTED_AGY_VERSION,
    USAGE_ARGV,
    USAGE_TIMEOUT_SECONDS,
    VERSION_ARGV,
    AgyOptions,
    auto_compact_override,
)
from shikiru.plugins.agents.agy.quota import GROUP_SCOPES, model_scope
from shikiru.plugins.agents.agy.sandbox import sandboxed_args, takeover_roots
from shikiru.plugins.agents.agy.turn import AgyTurnSequence
from shikiru.plugins.agents.agy.usage import parse_usage_windows
from shikiru.plugins.agents.agy.window import TurnWindow, WindowLookup, turn_window
from shikiru.plugins.agents.shared_settings import options_error

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import datetime
    from pathlib import Path

    from shikiru.agents.contracts import (
        AgentContext,
        HeadlessAgent,
        PriceUsage,
        QuotaWindow,
        Rung,
        Turn,
        TurnSpec,
    )
    from shikiru.agents.settings import AgentSetting
    from shikiru.clock import Clock
    from shikiru.process import SubprocessRunner

_VERSION_PATTERN = re.compile(r"(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)")
_FLAG_VALUE_SEPARATOR = "="
_UNAVAILABLE_DETAIL = "binary unavailable"
_AUTHENTICATED_DETAIL = "authenticated"
_NOT_AUTHENTICATED_DETAIL = "not authenticated"
_NO_DIAGNOSTIC_DETAIL = "no diagnostic output"
_UNTESTED_VERSION_DETAIL = "{version} (warning: verified with {tested})"
_OUTDATED_VERSION_DETAIL = "{version} (error: requires at least {minimum})"
_MODEL_CHECK = "model"
_LOGIN_MARKERS = ("signed in", "authenticated")
_ENV_COMMAND = "env"


class AgyAgent:
    """Build Antigravity CLI turn processes and take-over commands."""

    name = "agy"

    def __init__(
        self,
        runner: SubprocessRunner,
        clock: Clock,
        options: AgyOptions,
        pricer: PriceUsage | None = None,
    ) -> None:
        self._pricer = pricer
        self._runner = runner
        self._clock = clock
        self._options = options
        self._home = agy_home()
        self._billing_declaration = (
            BillingDeclaration(options.billing_mode, BILLING_SOURCE_OPERATOR_CONFIG)
            if options.billing_mode is not None
            else UNKNOWN_BILLING_DECLARATION
        )
        self._cached_model_catalog: ModelCatalog | None = None
        self._sandboxed = options.sandbox == SANDBOX_ON
        self._window_lookup = WindowLookup(runner, self._home)

    @property
    def billing_declaration(self) -> BillingDeclaration:
        """Return the explicit plugin option or the unknown declaration."""
        return self._billing_declaration

    async def model_catalog(self) -> ModelCatalog:
        """Return the models from `agy models`, read once and then cached."""
        if self._cached_model_catalog is None:
            self._cached_model_catalog = await self._read_model_catalog()
        return self._cached_model_catalog

    async def usage_limits(self) -> tuple[QuotaWindow, ...]:
        """Return the model-group windows `agy usage --json` reports, for display only."""
        try:
            result = await self._runner.run(
                USAGE_ARGV,
                timeout=USAGE_TIMEOUT_SECONDS,
                env=self._subprocess_environment(),
                check=True,
            )
        except FileNotFoundError as error:
            raise ShikiruError(str(error)) from error
        return parse_usage_windows(result.stdout, self._clock.now())

    def quota_scope(self, model: str) -> str:
        """Return the quota scope of a rung using `model`: its group, or the agent-wide scope."""
        return model_scope(model)

    def quota_scopes(self) -> tuple[str, ...]:
        """Return the model-group scopes `agy usage --json` reports."""
        return tuple(GROUP_SCOPES.values())

    def read_quota(self, since: datetime) -> QuotaReading | None:
        """Return the model-group windows `agy usage --json` reports, observed after `since`.

        The engine calls it on a thread of its own, so the process is awaited there. A report
        that is not usable raises `ShikiruError`, so it never releases a block.
        """
        try:
            result = asyncio.run(
                self._runner.run(
                    USAGE_ARGV,
                    timeout=USAGE_TIMEOUT_SECONDS,
                    env=self._subprocess_environment(),
                    check=True,
                )
            )
        except FileNotFoundError as error:
            raise ShikiruError(str(error)) from error
        observed_at = self._clock.now()
        if observed_at <= since:
            return None
        return QuotaReading(
            windows=parse_usage_windows(result.stdout, observed_at),
            observed_at=observed_at,
        )

    async def start_turn(self, spec: TurnSpec) -> Turn:
        """Start one fresh Antigravity CLI process-per-turn exchange."""
        prices = (
            await model_prices(spec.run_dir.parent.parent, self._clock.now())
            if self._pricer is not None
            else {}
        )
        catalog = await self.model_catalog()
        model_map = variant_to_base_map(catalog)
        window = await turn_window(spec, self._window_lookup)
        sequence = self.process_sequence(spec, prices=prices, model_map=model_map, window=window)
        return await StreamingTurn.start(spec, self._runner, sequence)

    def process_sequence(
        self,
        spec: TurnSpec,
        *,
        prices: Mapping[str, object] | None = None,
        model_map: Mapping[str, str] | None = None,
        window: TurnWindow | None = None,
    ) -> AgyTurnSequence:
        """Build the process sequence that runs one Antigravity CLI turn for `spec`."""
        del spec
        return AgyTurnSequence(
            args=self._options.args,
            base_environment=dict(os.environ),
            clock=self._clock,
            compact_at_pct=self._options.compact_at_pct,
            home=self._home,
            prices=prices,
            pricer=self._pricer,
            model_map=model_map,
            sandboxed=self._sandboxed,
            window=window,
        )

    def interactive_command(self, session_id: str, run_dir: Path, rung: Rung) -> Sequence[str]:
        """Return Antigravity CLI's interactive resume command for a session and rung."""
        argv: list[str] = [
            _ENV_COMMAND,
            f"{AUTO_COMPACT_OVERRIDE_ENV_VAR}={self._compact_override()}",
            AGY_COMMAND,
            CONVERSATION_FLAG,
            session_id,
        ]
        if rung.model != RUNTIME_DEFAULT_MODEL:
            argv.extend((MODEL_FLAG, rung.model))
        if rung.effort is not None:
            argv.extend((EFFORT_FLAG, rung.effort))
        if self._sandboxed:
            argv.extend(sandboxed_args(self._options.args, takeover_roots(run_dir)))
        else:
            argv.extend(self._options.args)
        return tuple(argv)

    async def doctor(self, models: Sequence[str]) -> list[CheckResult]:
        """Check Antigravity CLI's binary, version and login, then each model in `models`."""
        binary = await self._check_binary()
        if not binary.ok:
            return [
                binary,
                CheckResult("version", False, _UNAVAILABLE_DETAIL),
                CheckResult("login", False, _UNAVAILABLE_DETAIL),
            ]
        checks = [binary, await self._check_version(), await self._check_login()]
        if models:
            checks.append(await self._check_models(models))
        return checks

    def settings(self) -> tuple[AgentSetting, ...]:
        """Return the options worth writing to the project config."""
        return AGY_SETTINGS

    def headless(self) -> HeadlessAgent | None:
        """Return Antigravity CLI's schema-constrained headless client."""
        environment = {**self._subprocess_environment(), **self._compact_environment()}
        return AgyHeadless(self._runner, environment, sandboxed=self._sandboxed)

    def _subprocess_environment(self) -> dict[str, str]:
        return dict(os.environ)

    def _compact_environment(self) -> dict[str, str]:
        return {AUTO_COMPACT_OVERRIDE_ENV_VAR: self._compact_override()}

    def _compact_override(self) -> str:
        return auto_compact_override(self._options.compact_at_pct)

    async def _read_model_catalog(self) -> ModelCatalog:
        if _model_catalog_args_are_ambiguous(self._options.args):
            return ModelCatalog(error=MODEL_CATALOG_ARGS_DETAIL)
        return await read_model_catalog(self._runner)

    async def _check_models(self, models: Sequence[str]) -> CheckResult:
        catalog = await self.model_catalog()
        assessments = tuple(assess_model_choice(model, None, catalog) for model in models)
        ok = all(assessment.supported is not False for assessment in assessments)
        detail = "; ".join(assessment.detail for assessment in assessments)
        return CheckResult(_MODEL_CHECK, ok, detail)

    async def _check_binary(self) -> CheckResult:
        try:
            result = await self._runner.run(
                VERSION_ARGV,
                timeout=DOCTOR_TIMEOUT_SECONDS,
                env=self._subprocess_environment(),
                check=False,
            )
        except (FileNotFoundError, ShikiruError) as error:
            return CheckResult("binary", False, str(error))
        if result.returncode != 0:
            return CheckResult("binary", False, result.stderr.strip())
        return CheckResult("binary", True, AGY_COMMAND)

    async def _check_version(self) -> CheckResult:
        try:
            result = await self._runner.run(
                VERSION_ARGV,
                timeout=DOCTOR_TIMEOUT_SECONDS,
                env=self._subprocess_environment(),
                check=False,
            )
        except (FileNotFoundError, ShikiruError) as error:
            return CheckResult("version", False, str(error))
        detail = result.stdout.strip() or result.stderr.strip() or _NO_DIAGNOSTIC_DETAIL
        version = _parsed_version(detail)
        minimum = _parsed_version(MINIMUM_AGY_VERSION)
        tested = _parsed_version(TESTED_AGY_VERSION)
        if result.returncode != 0 or version is None or minimum is None or tested is None:
            return CheckResult("version", False, detail)
        if version < minimum:
            return CheckResult(
                "version",
                False,
                _OUTDATED_VERSION_DETAIL.format(version=detail, minimum=MINIMUM_AGY_VERSION),
            )
        if version != tested:
            detail = _UNTESTED_VERSION_DETAIL.format(version=detail, tested=TESTED_AGY_VERSION)
        return CheckResult("version", True, detail)

    async def _check_login(self) -> CheckResult:
        try:
            result = await self._runner.run(
                LOGIN_STATUS_ARGV,
                timeout=DOCTOR_TIMEOUT_SECONDS,
                env=self._subprocess_environment(),
                check=False,
            )
        except (FileNotFoundError, ShikiruError) as error:
            return CheckResult("login", False, str(error))
        lowered = f"{result.stdout}\n{result.stderr}".lower()
        logged_in = result.returncode == 0 and any(marker in lowered for marker in _LOGIN_MARKERS)
        if logged_in:
            return CheckResult("login", True, _AUTHENTICATED_DETAIL)
        detail = result.stderr.strip() or result.stdout.strip() or _NO_DIAGNOSTIC_DETAIL
        return CheckResult("login", False, detail or _NOT_AUTHENTICATED_DETAIL)


def _parsed_version(output: str) -> tuple[int, int, int] | None:
    match = _VERSION_PATTERN.search(output)
    if match is None:
        return None
    return int(match.group("major")), int(match.group("minor")), int(match.group("patch"))


def _model_catalog_args_are_ambiguous(args: Sequence[str]) -> bool:
    return any(_flag_name(argument) in MODEL_CATALOG_SELECTOR_FLAGS for argument in args)


def _flag_name(argument: str) -> str:
    return argument.partition(_FLAG_VALUE_SEPARATOR)[0]


def create(context: AgentContext) -> AgyAgent:
    """Build the Antigravity CLI plugin from validated `AgentContext.options`."""
    try:
        options = AgyOptions.model_validate(context.options)
    except ValidationError as error:
        raise options_error(AGY_COMMAND, error) from error
    return AgyAgent(context.runner, context.clock, options, context.price_usage)
