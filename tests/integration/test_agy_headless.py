"""Antigravity CLI helper calls: the model, effort and compaction override it passes to the CLI."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from shikiru.agents.contracts import AgentContext
from shikiru.plugins.agents.agy.agent import create
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import (
    install_fake_agy,
    install_fake_stream,
    record_invocations,
)
from tests.support.clock import LONG_AGO, FakeClock

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "agy"
_HEADLESS_STREAM = (_FIXTURES / "turn_headless_result.jsonl").read_text(encoding="utf-8")
_PROMPT = "Return a short answer."
_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}
_MODEL = "gemini-4-hydrogen"
_EFFORT = "medium"
_COMPACT_OVERRIDE = "80%"


@pytest.mark.asyncio
async def test_helper_call_passes_the_model_effort_and_compaction_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=_HEADLESS_STREAM)
    log = tmp_path / "invocations.jsonl"
    record_invocations(monkeypatch, log)
    agent = create(AgentContext(options={}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO)))
    headless = agent.headless()
    assert headless is not None

    await headless.ask(_PROMPT, _SCHEMA, _MODEL, _EFFORT, tmp_path, timeout=timedelta(seconds=10))

    invocation = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    argv = invocation["argv"]
    model_flag = argv.index("--model")
    assert argv[model_flag : model_flag + 4] == ["--model", _MODEL, "--effort", _EFFORT]
    assert invocation["compact"] == _COMPACT_OVERRIDE
