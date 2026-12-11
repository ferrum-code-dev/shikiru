from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from shikiru.agents.contracts import RUNTIME_DEFAULT_MODEL, AgentContext, CheckResult
from shikiru.agents.registry import AgentRegistry
from shikiru.operator.plugin_checks import PluginChecks
from shikiru.plugins.agents.agy.agent import AgyAgent, create
from shikiru.plugins.agents.agy.options import AGY_COMMAND
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import install_fake_agy, remove_agy_from_path
from tests.support.clock import LONG_AGO, FakeClock

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "agy"
_LOGGED_IN_VERSION = (_FIXTURES / "agy_version.txt").read_text(encoding="utf-8")
_OLDER_VERSION = "1.5.27\n"
_NEWER_VERSION = "1.6.0\n"
_UNPARSEABLE_VERSION = "not a version\n"
_LISTED_MODEL = "gemini-4-hydrogen"
_LEGACY_MODEL = "gemini-4-hydrogen-low"
_LEGACY_REPLACEMENT = "agy:gemini-4-hydrogen:low"
_UNLISTED_MODEL = "gemini-4-hydrogen-ultra"


def _agent(options: dict[str, Any] | None = None) -> AgyAgent:
    return create(
        AgentContext(options=options or {}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO))
    )


def _check(checks: list[CheckResult], name: str) -> CheckResult:
    return next(check for check in checks if check.name == name)


@pytest.mark.asyncio
async def test_doctor_reports_every_check_unavailable_when_the_binary_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remove_agy_from_path(monkeypatch)

    checks = await _agent().doctor(())

    assert [check.name for check in checks] == ["binary", "version", "login"]
    assert not _check(checks, "binary").ok
    assert not _check(checks, "version").ok
    assert not _check(checks, "login").ok


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version_output", "warns"),
    [
        (_LOGGED_IN_VERSION, False),
        (_NEWER_VERSION, True),
    ],
)
async def test_version_check_passes_and_warns_only_off_the_tested_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version_output: str, warns: bool
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGY_VERSION", version_output)

    version = _check(await _agent().doctor(()), "version")

    assert version.ok
    assert ("warning" in version.detail) is warns


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("version_output", "detail_fragment"),
    [
        (_OLDER_VERSION, "requires at least 1.5.28"),
        (_UNPARSEABLE_VERSION, "not a version"),
    ],
)
async def test_version_check_fails_below_the_minimum_or_when_unparseable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version_output: str, detail_fragment: str
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_AGY_VERSION", version_output)

    version = _check(await _agent().doctor(()), "version")

    assert not version.ok
    assert detail_fragment in version.detail


@pytest.mark.asyncio
async def test_login_check_passes_for_a_stored_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)

    login = _check(await _agent().doctor(()), "login")

    assert login.ok
    assert "authenticated" in login.detail


@pytest.mark.asyncio
async def test_login_check_fails_when_logged_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch, logged_in=False)

    login = _check(await _agent().doctor(()), "login")

    assert not login.ok
    assert "agy login" in login.detail


@pytest.mark.asyncio
async def test_doctor_passes_every_check_for_a_working_logged_in_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)

    checks = await _agent().doctor(())

    assert all(check.ok for check in checks)
    assert [check.name for check in checks] == ["binary", "version", "login"]


@pytest.mark.asyncio
async def test_listed_models_and_the_runtime_default_pass_the_model_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)

    checks = await _agent().doctor((_LISTED_MODEL, RUNTIME_DEFAULT_MODEL))

    assert _check(checks, "model").ok


@pytest.mark.asyncio
async def test_a_model_missing_from_the_catalog_fails_the_model_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)

    checks = await _agent().doctor((_UNLISTED_MODEL,))

    assert not _check(checks, "model").ok


@pytest.mark.asyncio
async def test_models_the_catalog_cannot_verify_are_not_reported_as_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)

    checks = await _agent({"args": ["--model", _LISTED_MODEL]}).doctor((_LISTED_MODEL,))

    model = _check(checks, "model")

    assert model.ok
    assert "model catalog unavailable" in model.detail


@pytest.mark.asyncio
async def test_a_legacy_effort_suffixed_model_fails_and_names_the_unified_rung(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)

    checks = await _agent().doctor((_LEGACY_MODEL,))

    model = _check(checks, "model")

    assert not model.ok
    assert _LEGACY_REPLACEMENT in model.detail


@pytest.mark.asyncio
async def test_a_native_model_id_whose_suffix_is_part_of_the_name_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch, models_text="gemini-x\tX\ngemini-x-max\tX (Max)\n")

    checks = await _agent().doctor(("gemini-x-max",))

    assert _check(checks, "model").ok


@pytest.mark.asyncio
async def test_the_engine_start_check_refuses_a_legacy_rung_and_names_its_replacement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    registry = AgentRegistry()
    registry.register(AGY_COMMAND, create)
    checks = PluginChecks(registry, SubprocessRunner(), FakeClock(LONG_AGO))

    result = await checks.check(AGY_COMMAND, {}, (_LEGACY_MODEL,))

    assert not result.ok
    assert _LEGACY_REPLACEMENT in result.detail
