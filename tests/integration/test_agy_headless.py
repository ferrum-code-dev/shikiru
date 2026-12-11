"""Antigravity CLI headless calls through the real process runner and a fake executable."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from shikiru.agents.contracts import AgentContext
from shikiru.errors import CommandFailed, HeadlessOutputError
from shikiru.plugins.agents.agy.agent import create
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import install_fake_agy, install_fake_stream
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from collections.abc import Mapping

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "agy"
_HEADLESS_STREAM = (_FIXTURES / "turn_headless_result.jsonl").read_text(encoding="utf-8")
_PROMPT = "Return a short answer."
_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}
_MODEL = "gemini-4-hydrogen-medium"


async def _ask(tmp_path: Path) -> Mapping[str, Any]:
    agent = create(AgentContext(options={}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO)))
    headless = agent.headless()
    assert headless is not None
    return await headless.ask(
        _PROMPT,
        _SCHEMA,
        _MODEL,
        None,
        tmp_path,
        timeout=timedelta(seconds=10),
    )


@pytest.mark.asyncio
async def test_headless_returns_the_structured_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=_HEADLESS_STREAM)

    assert await _ask(tmp_path) == {"answer": "yes"}


@pytest.mark.asyncio
async def test_headless_rejects_missing_structured_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream='{"event":"result","result":{"status":"SUCCESS"}}\n')

    with pytest.raises(HeadlessOutputError, match="no structured output"):
        await _ask(tmp_path)


@pytest.mark.asyncio
async def test_headless_rejects_missing_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream="{}\n")

    with pytest.raises(HeadlessOutputError, match="no result"):
        await _ask(tmp_path)


@pytest.mark.asyncio
async def test_headless_raises_for_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream="", exit_code=2)

    with pytest.raises(CommandFailed):
        await _ask(tmp_path)
