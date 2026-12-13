"""Doctor checks that Muse and Antigravity CLI share: binary, version, login and model catalog."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from shikiru.agents.contracts import AgentContext
from shikiru.plugins.agents.agy.agent import create as create_agy
from shikiru.plugins.agents.muse.agent import create as create_muse
from shikiru.process import SubprocessRunner
from tests.integration import fake_agy, fake_muse
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from _pytest.monkeypatch import MonkeyPatch

    from shikiru.agents.contracts import Agent, CheckResult

pytestmark = pytest.mark.asyncio

_CHECK_NAMES = ["binary", "version", "login"]
_UNTESTED_MUSE_VERSION = "Muse Code 1.5.0 (1.5.0-R1)\n"
_UNTESTED_AGY_VERSION = "1.6.0\n"


@dataclass(frozen=True)
class _Doctored:
    name: str
    factory: Callable[[AgentContext], Agent]
    install: Callable[..., None]
    remove: Callable[[MonkeyPatch], None]
    version_env: str
    tested_version: str
    untested_version: str
    listed_model: str
    unlisted_model: str


_DOCTORED = [
    pytest.param(
        _Doctored(
            name="muse",
            factory=create_muse,
            install=fake_muse.install_fake_muse,
            remove=fake_muse.remove_muse_from_path,
            version_env="FAKE_MUSE_VERSION",
            tested_version=fake_muse.LOGGED_IN_VERSION,
            untested_version=_UNTESTED_MUSE_VERSION,
            listed_model="muse-wonder-1.0",
            unlisted_model="muse-unlisted-1.0",
        ),
        id="muse",
    ),
    pytest.param(
        _Doctored(
            name="agy",
            factory=create_agy,
            install=fake_agy.install_fake_agy,
            remove=fake_agy.remove_agy_from_path,
            version_env="FAKE_AGY_VERSION",
            tested_version=fake_agy.LOGGED_IN_VERSION,
            untested_version=_UNTESTED_AGY_VERSION,
            listed_model="gemini-4-hydrogen",
            unlisted_model="gemini-4-hydrogen-ultra",
        ),
        id="agy",
    ),
]


def _agent(doctored: _Doctored, options: Mapping[str, object] | None = None) -> Agent:
    return doctored.factory(
        AgentContext(
            options=dict(options or {}), runner=SubprocessRunner(), clock=FakeClock(LONG_AGO)
        )
    )


def _check(checks: list[CheckResult], name: str) -> CheckResult:
    return next(check for check in checks if check.name == name)


@pytest.mark.parametrize("doctored", _DOCTORED)
async def test_doctor_reports_every_check_unavailable_when_the_binary_is_missing(
    monkeypatch: MonkeyPatch, doctored: _Doctored
) -> None:
    doctored.remove(monkeypatch)

    checks = await _agent(doctored).doctor(())

    assert [check.name for check in checks] == _CHECK_NAMES
    assert all(not check.ok for check in checks)


@pytest.mark.parametrize("doctored", _DOCTORED)
@pytest.mark.parametrize("version_kind", ["tested", "untested"])
async def test_version_check_passes_and_warns_only_off_the_tested_version(
    tmp_path: Path, monkeypatch: MonkeyPatch, doctored: _Doctored, version_kind: str
) -> None:
    doctored.install(tmp_path, monkeypatch)
    version_output = (
        doctored.tested_version if version_kind == "tested" else doctored.untested_version
    )
    monkeypatch.setenv(doctored.version_env, version_output)

    version = _check(await _agent(doctored).doctor(()), "version")

    assert version.ok
    assert ("warning" in version.detail) is (version_kind == "untested")


@pytest.mark.parametrize("doctored", _DOCTORED)
async def test_login_check_passes_for_a_stored_login(
    tmp_path: Path, monkeypatch: MonkeyPatch, doctored: _Doctored
) -> None:
    doctored.install(tmp_path, monkeypatch)

    assert _check(await _agent(doctored).doctor(()), "login").ok


@pytest.mark.parametrize("doctored", _DOCTORED)
async def test_login_check_fails_and_names_the_login_command_when_logged_out(
    tmp_path: Path, monkeypatch: MonkeyPatch, doctored: _Doctored
) -> None:
    doctored.install(tmp_path, monkeypatch, logged_in=False)

    login = _check(await _agent(doctored).doctor(()), "login")

    assert not login.ok
    assert f"{doctored.name} login" in login.detail


@pytest.mark.parametrize("doctored", _DOCTORED)
async def test_doctor_passes_every_check_for_a_working_logged_in_install(
    tmp_path: Path, monkeypatch: MonkeyPatch, doctored: _Doctored
) -> None:
    doctored.install(tmp_path, monkeypatch)

    checks = await _agent(doctored).doctor(())

    assert all(check.ok for check in checks)
    assert [check.name for check in checks] == _CHECK_NAMES


@pytest.mark.parametrize("doctored", _DOCTORED)
async def test_a_listed_model_passes_the_model_check(
    tmp_path: Path, monkeypatch: MonkeyPatch, doctored: _Doctored
) -> None:
    doctored.install(tmp_path, monkeypatch)

    checks = await _agent(doctored).doctor((doctored.listed_model,))

    assert _check(checks, "model").ok


@pytest.mark.parametrize("doctored", _DOCTORED)
async def test_a_model_missing_from_the_catalog_fails_the_model_check(
    tmp_path: Path, monkeypatch: MonkeyPatch, doctored: _Doctored
) -> None:
    doctored.install(tmp_path, monkeypatch)

    checks = await _agent(doctored).doctor((doctored.unlisted_model,))

    assert not _check(checks, "model").ok
