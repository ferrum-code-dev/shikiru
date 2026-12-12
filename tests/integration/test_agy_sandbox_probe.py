"""`doctor --probe` runs its Antigravity CLI turn in the sandbox the operator configured."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from shikiru.agents.contracts import Rung
from shikiru.agents.registry import AgentRegistry
from shikiru.config.settings import DoctorConfig
from shikiru.operator.probe import AgentProbe
from shikiru.plugins.agents.agy.agent import create
from shikiru.plugins.agents.agy.options import DEFAULT_ARGS, SKIP_PERMISSIONS_FLAG
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import install_fake_agy, install_fake_stream, record_invocations
from tests.support.clock import LONG_AGO, FakeClock

_TURN_STREAM = (Path(__file__).parents[1] / "fixtures/agents/agy/turn_first.jsonl").read_text(
    encoding="utf-8"
)
_RUNG = Rung(agent="agy", model="claude-sonnet-5-5", effort="low")
_CONFIG = DoctorConfig(probe_timeout=60.0, probe_stream_tail_lines=20)


def _smoke_argv(log: Path) -> list[str]:
    records: list[dict[str, Any]] = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
    ]
    [turn] = [record for record in records if "--output-format" in record["argv"]]
    argv = turn["argv"]
    assert isinstance(argv, list)
    return [item for item in cast("list[object]", argv) if isinstance(item, str)]


@pytest.mark.asyncio
async def test_a_configured_sandbox_is_the_mode_the_doctor_probe_runs_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=_TURN_STREAM)
    log = tmp_path / "invocations.jsonl"
    record_invocations(monkeypatch, log)
    registry = AgentRegistry()
    registry.register("agy", create)
    probe = AgentProbe(registry, SubprocessRunner(), FakeClock(LONG_AGO))

    outcome = await probe.smoke(tmp_path / "project", _RUNG, {"sandbox": "on"}, _CONFIG)

    assert outcome.problem is None
    argv = _smoke_argv(log)
    assert "--sandbox" in argv
    assert SKIP_PERMISSIONS_FLAG not in argv


@pytest.mark.asyncio
async def test_the_default_doctor_probe_keeps_the_default_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=_TURN_STREAM)
    log = tmp_path / "invocations.jsonl"
    record_invocations(monkeypatch, log)
    registry = AgentRegistry()
    registry.register("agy", create)
    probe = AgentProbe(registry, SubprocessRunner(), FakeClock(LONG_AGO))

    outcome = await probe.smoke(tmp_path / "project", _RUNG, {}, _CONFIG)

    assert outcome.problem is None
    argv = _smoke_argv(log)
    assert "--sandbox" not in argv
    assert all(argument in argv for argument in DEFAULT_ARGS)
