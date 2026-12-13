"""Muse doctor checks that only Muse has: API-key login, compaction threshold and catalog bypass."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import RUNTIME_DEFAULT_MODEL, AgentContext, CheckResult
from shikiru.plugins.agents.muse.agent import create
from shikiru.plugins.agents.muse.options import API_KEY_ENV_VAR
from shikiru.process import SubprocessRunner
from tests.integration.fake_muse import install_fake_muse
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.plugins.agents.muse.agent import MuseAgent

pytestmark = pytest.mark.asyncio

_SYNTHETIC_API_KEY = "synthetic-test-key"
_WONDER = "muse-wonder-1.0"
_SPARK = "muse-spark-1.2"


def _agent(options: dict[str, object] | None = None) -> MuseAgent:
    return create(
        AgentContext(options=options or {}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO))
    )


def _check(checks: list[CheckResult], name: str) -> CheckResult:
    return next(check for check in checks if check.name == name)


async def test_login_check_passes_unverified_when_an_api_key_is_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_muse(tmp_path, monkeypatch, logged_in=False)
    monkeypatch.setenv(API_KEY_ENV_VAR, _SYNTHETIC_API_KEY)

    login = _check(await _agent().doctor(()), "login")

    assert login.ok
    assert "not verified by doctor" in login.detail


async def test_listed_models_and_the_runtime_default_pass_the_compaction_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_muse(tmp_path, monkeypatch)

    checks = await _agent().doctor((_WONDER, RUNTIME_DEFAULT_MODEL))

    assert _check(checks, "compaction").ok


async def test_the_runtime_default_gets_no_compaction_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_muse(tmp_path, monkeypatch)

    checks = await _agent().doctor((RUNTIME_DEFAULT_MODEL,))

    assert _check(checks, "model").ok
    assert all(check.name != "compaction" for check in checks)


@pytest.mark.parametrize(
    ("compact_at_pct", "passes"),
    [
        (80.0, True),
        (2.0, True),
        (1.0, False),
    ],
)
async def test_compaction_check_fails_when_the_hard_threshold_is_under_the_startup_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compact_at_pct: float, passes: bool
) -> None:
    install_fake_muse(tmp_path, monkeypatch)

    checks = await _agent({"compact_at_pct": compact_at_pct}).doctor((_WONDER,))

    assert _check(checks, "compaction").ok is passes


async def test_models_the_catalog_cannot_verify_are_not_reported_as_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_muse(tmp_path, monkeypatch)

    checks = await _agent({"args": ["--model", _SPARK]}).doctor((_WONDER,))

    assert _check(checks, "model").ok
    assert _check(checks, "compaction").ok
