"""Headless structured calls that Muse and Antigravity CLI share, through a real process runner."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from shikiru.agents.contracts import RUNTIME_DEFAULT_MODEL, AgentContext
from shikiru.errors import CommandFailed, HeadlessOutputError
from shikiru.plugins.agents.agy.agent import create as create_agy
from shikiru.plugins.agents.muse.agent import create as create_muse
from shikiru.plugins.agents.muse.options import MUSE_COMMAND, RUN_TERMINAL_COMPLETED_TYPE
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import install_fake_agy, install_fake_stream
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from collections.abc import Callable

    from shikiru.agents.contracts import AgentFactory

pytestmark = pytest.mark.asyncio

_AGY_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "agy"
_AGY_HEADLESS_STREAM = (_AGY_FIXTURES / "turn_headless_result.jsonl").read_text(encoding="utf-8")
_MUSE_STDOUT_ENV = "FAKE_MUSE_HEADLESS_STDOUT"
_MUSE_EXIT_ENV = "FAKE_MUSE_HEADLESS_EXIT"
_MUSE_SCRIPT = """#!{python}
import os
import sys
sys.stdout.write(os.environ["FAKE_MUSE_HEADLESS_STDOUT"])
sys.exit(int(os.environ["FAKE_MUSE_HEADLESS_EXIT"]))
"""
_MUSE_COMPLETED_RECORD = {
    "payload_type": RUN_TERMINAL_COMPLETED_TYPE,
    "payload": {"text": '{"answer":"done"}'},
}
_MUSE_INVALID_RESULT_RECORD = {
    "payload_type": RUN_TERMINAL_COMPLETED_TYPE,
    "payload": {"text": "not json"},
}
_AGY_RESULT_WITHOUT_STRUCTURED_OUTPUT = '{"event":"result","result":{"status":"SUCCESS"}}\n'
_PROMPT = "Return a short answer."
_SCHEMA = {"type": "object", "properties": {"answer": {"type": "string"}}}


def _install_muse_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stdout: str, exit_code: int = 0
) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    executable = fake_bin / MUSE_COMMAND
    executable.write_text(_MUSE_SCRIPT.format(python=sys.executable), encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv(_MUSE_STDOUT_ENV, stdout)
    monkeypatch.setenv(_MUSE_EXIT_ENV, str(exit_code))


def _install_agy_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, stdout: str, exit_code: int = 0
) -> None:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=stdout, exit_code=exit_code)


@dataclass(frozen=True)
class _Headless:
    name: str
    factory: AgentFactory
    install: Callable[..., None]
    model: str
    completed_stdout: str
    expected_answer: str
    malformed_stdout: str
    malformed_match: str
    missing_result_stdout: str
    missing_result_match: str


_HEADLESS = [
    pytest.param(
        _Headless(
            name="muse",
            factory=create_muse,
            install=_install_muse_stdout,
            model=RUNTIME_DEFAULT_MODEL,
            completed_stdout=json.dumps(_MUSE_COMPLETED_RECORD) + "\n",
            expected_answer="done",
            malformed_stdout=json.dumps(_MUSE_INVALID_RESULT_RECORD) + "\n",
            malformed_match="not valid JSON",
            missing_result_stdout="{}\n",
            missing_result_match="no completed result",
        ),
        id="muse",
    ),
    pytest.param(
        _Headless(
            name="agy",
            factory=create_agy,
            install=_install_agy_stream,
            model="gemini-4-hydrogen",
            completed_stdout=_AGY_HEADLESS_STREAM,
            expected_answer="yes",
            malformed_stdout=_AGY_RESULT_WITHOUT_STRUCTURED_OUTPUT,
            malformed_match="no structured output",
            missing_result_stdout="{}\n",
            missing_result_match="no result",
        ),
        id="agy",
    ),
]


async def _ask(headless: _Headless, tmp_path: Path) -> dict[str, Any]:
    agent = headless.factory(
        AgentContext(options={}, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO))
    )
    session = agent.headless()
    assert session is not None
    return dict(
        await session.ask(
            _PROMPT, _SCHEMA, headless.model, None, tmp_path, timeout=timedelta(seconds=10)
        )
    )


@pytest.mark.parametrize("headless", _HEADLESS)
async def test_a_completed_result_returns_its_structured_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headless: _Headless
) -> None:
    headless.install(tmp_path, monkeypatch, stdout=headless.completed_stdout)

    assert await _ask(headless, tmp_path) == {"answer": headless.expected_answer}


@pytest.mark.parametrize("headless", _HEADLESS)
async def test_malformed_structured_output_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headless: _Headless
) -> None:
    headless.install(tmp_path, monkeypatch, stdout=headless.malformed_stdout)

    with pytest.raises(HeadlessOutputError, match=headless.malformed_match):
        await _ask(headless, tmp_path)


@pytest.mark.parametrize("headless", _HEADLESS)
async def test_a_missing_result_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headless: _Headless
) -> None:
    headless.install(tmp_path, monkeypatch, stdout=headless.missing_result_stdout)

    with pytest.raises(HeadlessOutputError, match=headless.missing_result_match):
        await _ask(headless, tmp_path)


@pytest.mark.parametrize("headless", _HEADLESS)
async def test_a_nonzero_exit_raises_command_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, headless: _Headless
) -> None:
    headless.install(tmp_path, monkeypatch, stdout="", exit_code=2)

    with pytest.raises(CommandFailed):
        await _ask(headless, tmp_path)
