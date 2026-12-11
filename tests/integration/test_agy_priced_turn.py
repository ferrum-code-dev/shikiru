"""Antigravity CLI usage is priced through the agent pool and a real child process."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shikiru.agents.contracts import Rung, TurnSpec, UsageReported
from shikiru.agents.registry import AgentRegistry
from shikiru.config.settings import AgentConfig
from shikiru.engine.agents import AgentPool
from shikiru.plugins.agents.agy.agent import create
from shikiru.plugins.agents.agy.transcript import transcript_path
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import install_fake_agy, install_fake_stream
from tests.support.clock import FakeClock
from tests.support.factories import TASK_CREATED_AT, make_settings

pytestmark = pytest.mark.asyncio

_FIXTURE = Path(__file__).parents[1] / "fixtures/agents/agy/turn_first.jsonl"
_SESSION_ID = "00000000-0000-7000-9000-000000000001"
_MODEL = "gemini-4-hydrogen-medium"


def _planner_line(
    input_tokens: int, cache_read_tokens: int, output_tokens: int
) -> dict[str, object]:
    return {
        "step_index": 1,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "model": _MODEL,
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
        "output_tokens": output_tokens,
        "cache_write_tokens": 0,
    }


_FIRST_TURN_RECORDS = [
    _planner_line(9795, 0, 113),
    _planner_line(2194, 7756, 54),
]


def _write_transcript(home: Path, lines: list[dict[str, object]] | None) -> None:
    if lines is None:
        return
    path = transcript_path(home, _SESSION_ID)
    path.parent.mkdir(parents=True)
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")


def _write_prices(root: Path) -> None:
    prices = {
        "data": [
            {
                "id": f"google/{_MODEL}",
                "pricing": {
                    "prompt": "1",
                    "completion": "2",
                    "input_cache_read": "3",
                    "input_cache_write": "4",
                },
            }
        ]
    }
    (root / ".shikiru/openrouter-models.json").write_text(
        json.dumps({"saved_at": TASK_CREATED_AT.isoformat(), "response": json.dumps(prices)}),
        encoding="utf-8",
    )


def _stream_with_cache_writes(text: str) -> str:
    records: list[str] = []
    for line in text.splitlines():
        record = json.loads(line)
        usage = record.get("step_update", {}).get("usage")
        if usage is not None:
            usage["cache_write_tokens"] = 0
        records.append(json.dumps(record))
    return "\n".join(records) + "\n"


async def _run_turn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    lines: list[dict[str, object]] | None,
    *,
    stream_reports_cache_writes: bool = True,
):
    install_fake_agy(tmp_path, monkeypatch)
    stream = _FIXTURE.read_text(encoding="utf-8")
    if stream_reports_cache_writes:
        stream = _stream_with_cache_writes(stream)
    install_fake_stream(monkeypatch, stream=stream)
    home = tmp_path / "agy-home"
    monkeypatch.setenv("GEMINI_HOME", str(home))
    _write_transcript(home, lines)
    root = tmp_path / "project"
    run_dir = root / ".shikiru/runs/T-1"
    turn_dir = run_dir / "turns/01"
    turn_dir.mkdir(parents=True)
    _write_prices(root)
    registry = AgentRegistry()
    registry.register("agy", create)
    settings = make_settings(agents={"agy": AgentConfig(options={})})
    agent = AgentPool(
        registry.create, SubprocessRunner(), settings, FakeClock(TASK_CREATED_AT)
    ).get("agy")
    spec = TurnSpec(
        rung=Rung("agy", _MODEL),
        role="implementer",
        prompt="test",
        cwd=root,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={},
        session_id=None,
        usage=None,
    )
    turn = await agent.start_turn(spec)
    signals = [signal async for signal in turn.signals()]
    return next(signal.usage for signal in signals if isinstance(signal, UsageReported))


async def test_agy_turn_prices_saved_openrouter_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = await _run_turn(tmp_path, monkeypatch, _FIRST_TURN_RECORDS)

    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3


async def test_agy_turn_prices_records_even_when_they_overrun_the_stream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = [*_FIRST_TURN_RECORDS, _planner_line(99_999, 0, 99_999)]

    usage = await _run_turn(tmp_path, monkeypatch, lines)

    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3 + 99_999 + 99_999 * 2


async def test_agy_turn_leaves_cost_unknown_without_a_transcript(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = await _run_turn(tmp_path, monkeypatch, None)

    assert usage.cost_basis == "unknown"
    assert usage.cost_usd is None


async def test_agy_turn_prices_cost_when_the_stream_omits_cache_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    usage = await _run_turn(
        tmp_path, monkeypatch, _FIRST_TURN_RECORDS, stream_reports_cache_writes=False
    )

    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 11_989 + 167 * 2 + 7_756 * 3
