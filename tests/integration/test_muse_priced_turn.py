"""Muse's captured usage is priced through the agent pool and a real child process."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from shikiru.agents.contracts import Rung, TurnSpec, Usage, UsageReported
from shikiru.agents.registry import AgentRegistry
from shikiru.config.settings import AgentConfig
from shikiru.engine.agents import AgentPool
from shikiru.plugins.agents.muse.agent import create
from shikiru.plugins.agents.muse.options import (
    CACHE_WRITE_TOKENS_KEY,
    CACHED_TOKENS_KEY,
    CALLS_KEY,
    EVENT_KIND_KEY,
    INPUT_TOKENS_KEY,
    MODEL_COMPLETED_EVENT,
    MODEL_KEY,
    MUSE_HOME_DIRECTORY,
    OUTPUT_TOKENS_KEY,
    PAYLOAD_EVENT_KEY,
    RECORD_PAYLOAD_KEY,
    RECORD_PAYLOAD_TYPE_KEY,
    RECORD_STREAM_KEY,
    RUN_TERMINAL_COMPLETED_TYPE,
    RUN_USAGE_TYPE,
    SESSION_LOG_FILENAME,
    SESSION_PAYLOAD_TYPE,
    SESSIONS_DIRECTORY,
    STREAM_ID_KEY,
    STREAM_KIND_KEY,
    STREAM_KIND_SESSION,
    USAGE_KEY,
    XDG_DATA_HOME_ENV_VAR,
)
from shikiru.process import SubprocessRunner
from tests.integration.fake_muse import install_fake_exec, install_fake_muse
from tests.support.clock import FakeClock
from tests.support.factories import TASK_CREATED_AT, make_settings

pytestmark = pytest.mark.asyncio

_FIXTURE = Path(__file__).parents[1] / "fixtures" / "agents" / "muse" / "turn_first.jsonl"
_SESSION_ID = "00000000-0000-7000-9000-000000000002"
_COMMAND_ID = "00000000-0000-7000-9000-000000000003"
_SESSION_LOG_DATE = ("2026", "11", "12")
_MODEL = "muse-ember-1.0"
_MATCHING_INPUT_TOKENS = 32_358
_MATCHING_OUTPUT_TOKENS = 18
_TRAILING_INPUT_TOKENS = 99_999
_TRAILING_OUTPUT_TOKENS = 99_999


def _session_log_path(data_home: Path) -> Path:
    return data_home.joinpath(
        MUSE_HOME_DIRECTORY,
        SESSIONS_DIRECTORY,
        *_SESSION_LOG_DATE,
        _SESSION_ID,
        SESSION_LOG_FILENAME,
    )


def _usage_line(command_id: str, input_tokens: int, output_tokens: int, calls: int) -> str:
    return json.dumps(
        {
            RECORD_STREAM_KEY: {STREAM_KIND_KEY: "run", STREAM_ID_KEY: command_id},
            RECORD_PAYLOAD_TYPE_KEY: RUN_USAGE_TYPE,
            RECORD_PAYLOAD_KEY: {
                "command_id": command_id,
                "models": [
                    {
                        MODEL_KEY: _MODEL,
                        INPUT_TOKENS_KEY: input_tokens,
                        CACHED_TOKENS_KEY: 0,
                        CACHE_WRITE_TOKENS_KEY: 0,
                        OUTPUT_TOKENS_KEY: output_tokens,
                        CALLS_KEY: calls,
                    }
                ],
                "allowance": None,
            },
        }
    )


def _command_line(command_id: str) -> str:
    return json.dumps(
        {
            RECORD_STREAM_KEY: {STREAM_KIND_KEY: STREAM_KIND_SESSION, STREAM_ID_KEY: _SESSION_ID},
            RECORD_PAYLOAD_TYPE_KEY: "runtime.command.accepted",
            RECORD_PAYLOAD_KEY: {"command_id": command_id},
        }
    )


def _completed_line(text: str = "OK") -> str:
    return json.dumps(
        {
            RECORD_STREAM_KEY: {STREAM_KIND_KEY: "run", STREAM_ID_KEY: "cmd2"},
            RECORD_PAYLOAD_TYPE_KEY: RUN_TERMINAL_COMPLETED_TYPE,
            RECORD_PAYLOAD_KEY: {"text": text},
        }
    )


def _session_line() -> str:
    return json.dumps(
        {
            RECORD_STREAM_KEY: {
                STREAM_KIND_KEY: STREAM_KIND_SESSION,
                STREAM_ID_KEY: _SESSION_ID,
            },
            RECORD_PAYLOAD_TYPE_KEY: "runtime.command.accepted",
            RECORD_PAYLOAD_KEY: {},
        }
    )


def _model_line(record_id: str, command_id: str, input_tokens: int, output_tokens: int) -> str:
    return json.dumps(
        {
            "id": record_id,
            RECORD_PAYLOAD_TYPE_KEY: SESSION_PAYLOAD_TYPE,
            RECORD_PAYLOAD_KEY: {
                "run_id": command_id,
                PAYLOAD_EVENT_KEY: {
                    EVENT_KIND_KEY: MODEL_COMPLETED_EVENT,
                    MODEL_KEY: _MODEL,
                    USAGE_KEY: {
                        INPUT_TOKENS_KEY: input_tokens,
                        OUTPUT_TOKENS_KEY: output_tokens,
                        CACHED_TOKENS_KEY: 0,
                    },
                },
            },
        }
    )


async def test_muse_turn_uses_saved_prices_and_runtime_model(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = Path(__file__).parents[1] / "fixtures/agents/muse/turn_first.jsonl"
    lines = fixture.read_text(encoding="utf-8").splitlines()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "muse"
    executable.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"if 'exec' in sys.argv:\n    print('\\n'.join({lines!r}))\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    log_path = _session_log_path(tmp_path / "data")
    log_path.parent.mkdir(parents=True)
    log_path.write_text(_model_line("rec-1", _COMMAND_ID, 32358, 18) + "\n", encoding="utf-8")
    root = tmp_path / "project"
    run_dir = root / ".shikiru/runs/T-1"
    turn_dir = run_dir / "turns/01"
    turn_dir.mkdir(parents=True)
    prices = {
        "data": [
            {
                "id": "meta/muse-ember",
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
    clock = FakeClock(TASK_CREATED_AT)
    registry = AgentRegistry()
    registry.register("muse", create)
    settings = make_settings(agents={"muse": AgentConfig(options={})})
    agent = AgentPool(registry.create, SubprocessRunner(), settings, clock).get("muse")
    spec = TurnSpec(
        rung=Rung("muse", "default"),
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
    usage = next(signal.usage for signal in signals if isinstance(signal, UsageReported))
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 32358 + 18 * 2


async def test_muse_turn_prices_logged_calls_the_stream_does_not_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_muse(tmp_path, monkeypatch)
    data_home = tmp_path / "data"
    install_fake_exec(
        monkeypatch,
        session_log=_session_log_path(data_home),
        session_lines=[
            _model_line("rec-1", _COMMAND_ID, _MATCHING_INPUT_TOKENS, _MATCHING_OUTPUT_TOKENS),
            _model_line("rec-2", _COMMAND_ID, _TRAILING_INPUT_TOKENS, _TRAILING_OUTPUT_TOKENS),
        ],
        stream_lines=_FIXTURE.read_text(encoding="utf-8").splitlines(),
    )
    root = tmp_path / "project"
    run_dir = root / ".shikiru/runs/T-1"
    turn_dir = run_dir / "turns/01"
    turn_dir.mkdir(parents=True)
    prices = {
        "data": [
            {
                "id": "meta/muse-ember",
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
    clock = FakeClock(TASK_CREATED_AT)
    registry = AgentRegistry()
    registry.register("muse", create)
    settings = make_settings(agents={"muse": AgentConfig(options={})})
    agent = AgentPool(registry.create, SubprocessRunner(), settings, clock).get("muse")
    spec = TurnSpec(
        rung=Rung("muse", "default"),
        role="implementer",
        prompt="test",
        cwd=root,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={XDG_DATA_HOME_ENV_VAR: str(data_home)},
        session_id=None,
        usage=None,
    )
    turn = await agent.start_turn(spec)
    signals = [signal async for signal in turn.signals()]
    usage = next(signal.usage for signal in signals if isinstance(signal, UsageReported))
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == (32358 + 18 * 2) + (99999 + 99999 * 2)


async def test_muse_turn_sums_usage_across_runs_of_one_process_and_prices_all_calls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_muse(tmp_path, monkeypatch)
    data_home = tmp_path / "data"
    install_fake_exec(
        monkeypatch,
        session_log=_session_log_path(data_home),
        session_lines=[
            _model_line("rec-1", "cmd1", 100, 10),
            _model_line("rec-2", "cmd2", 400, 40),
        ],
        stream_lines=[
            _session_line(),
            _usage_line("cmd1", 100, 10, 1),
            _usage_line("cmd2", 400, 40, 1),
            _completed_line(),
        ],
    )
    root = tmp_path / "project"
    run_dir = root / ".shikiru/runs/T-1"
    turn_dir = run_dir / "turns/01"
    turn_dir.mkdir(parents=True)
    prices = {
        "data": [
            {
                "id": "meta/muse-ember",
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
    clock = FakeClock(TASK_CREATED_AT)
    registry = AgentRegistry()
    registry.register("muse", create)
    settings = make_settings(agents={"muse": AgentConfig(options={})})
    agent = AgentPool(registry.create, SubprocessRunner(), settings, clock).get("muse")
    spec = TurnSpec(
        rung=Rung("muse", "default"),
        role="implementer",
        prompt="test",
        cwd=root,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={XDG_DATA_HOME_ENV_VAR: str(data_home)},
        session_id=None,
        usage=None,
    )
    turn = await agent.start_turn(spec)
    signals = [signal async for signal in turn.signals()]
    usage = next(signal.usage for signal in signals if isinstance(signal, UsageReported))
    assert usage.input_tokens == 500
    assert usage.output_tokens == 50
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == 500 + 50 * 2


_REPLAY_COMMANDS = (
    ("cmd-a", 100, 110),
    ("cmd-b", 100, 100),
    ("cmd-c", 45, 53),
)
_REPLAY_LOGGED_CALLS = sum(logged for _, _, logged in _REPLAY_COMMANDS)
_PRIOR_TURN_COMMAND = "cmd-prior"
_TAKEOVER_COMMAND = "cmd-takeover"
_CALL_INPUT_TOKENS = 100
_CALL_OUTPUT_TOKENS = 10
_CALL_COST = _CALL_INPUT_TOKENS * 1 + _CALL_OUTPUT_TOKENS * 2
_RESUMED_INPUT_TOKENS = 1_000
_RESUMED_OUTPUT_TOKENS = 50
_RESUMED_CACHE_READ_TOKENS = 30
_RESUMED_COST = 1_000.0
_RESUMED_USAGE = Usage(
    _RESUMED_INPUT_TOKENS,
    _RESUMED_OUTPUT_TOKENS,
    _RESUMED_CACHE_READ_TOKENS,
    0,
    _RESUMED_COST,
    "api_equivalent",
    None,
)


def _prior_turn_lines() -> list[str]:
    return [
        _model_line(f"prior-{index}", _PRIOR_TURN_COMMAND, _CALL_INPUT_TOKENS, _CALL_OUTPUT_TOKENS)
        for index in range(3)
    ]


def _replay_session_lines() -> list[str]:
    lines = [
        _model_line(f"{command}-{index}", command, _CALL_INPUT_TOKENS, _CALL_OUTPUT_TOKENS)
        for command, _, logged in _REPLAY_COMMANDS
        for index in range(logged)
    ]
    duplicates = [
        _model_line("cmd-a-0", "cmd-a", _CALL_INPUT_TOKENS, _CALL_OUTPUT_TOKENS) for _ in range(3)
    ]
    takeover = [
        _model_line(f"takeover-{index}", _TAKEOVER_COMMAND, _CALL_INPUT_TOKENS, _CALL_OUTPUT_TOKENS)
        for index in range(5)
    ]
    return [*lines, *duplicates, *takeover]


def _replay_stream_lines() -> list[str]:
    lines: list[str] = []
    for command, calls, _ in _REPLAY_COMMANDS:
        lines.append(_command_line(command))
        lines.append(
            _usage_line(
                command,
                calls * _CALL_INPUT_TOKENS,
                calls * _CALL_OUTPUT_TOKENS,
                calls,
            )
        )
    lines.append(_completed_line())
    return lines


def _write_muse_prices(root: Path) -> None:
    prices = {
        "data": [
            {
                "id": "meta/muse-ember",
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


@pytest.mark.parametrize("resumed", [False, True], ids=["fresh-session", "resumed-session"])
async def test_muse_turn_prices_each_logged_call_of_its_commands_once_when_stdout_undercounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resumed: bool
) -> None:
    install_fake_muse(tmp_path, monkeypatch)
    data_home = tmp_path / "data"
    log_path = _session_log_path(data_home)
    log_path.parent.mkdir(parents=True)
    if resumed:
        log_path.write_text("\n".join(_prior_turn_lines()) + "\n", encoding="utf-8")
    install_fake_exec(
        monkeypatch,
        session_log=log_path,
        session_lines=_replay_session_lines(),
        stream_lines=_replay_stream_lines(),
    )
    root = tmp_path / "project"
    run_dir = root / ".shikiru/runs/T-1"
    turn_dir = run_dir / "turns/01"
    turn_dir.mkdir(parents=True)
    _write_muse_prices(root)
    clock = FakeClock(TASK_CREATED_AT)
    registry = AgentRegistry()
    registry.register("muse", create)
    settings = make_settings(agents={"muse": AgentConfig(options={})})
    agent = AgentPool(registry.create, SubprocessRunner(), settings, clock).get("muse")
    spec = TurnSpec(
        rung=Rung("muse", "default"),
        role="implementer",
        prompt="test",
        cwd=root,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={XDG_DATA_HOME_ENV_VAR: str(data_home)},
        session_id=_SESSION_ID if resumed else None,
        usage=_RESUMED_USAGE if resumed else None,
    )
    turn = await agent.start_turn(spec)
    signals = [signal async for signal in turn.signals()]
    usage = next(signal.usage for signal in signals if isinstance(signal, UsageReported))
    base = _RESUMED_USAGE if resumed else Usage(0, 0, 0, 0, None, "unknown", None)
    assert usage.input_tokens == base.input_tokens + _REPLAY_LOGGED_CALLS * _CALL_INPUT_TOKENS
    assert usage.output_tokens == base.output_tokens + _REPLAY_LOGGED_CALLS * _CALL_OUTPUT_TOKENS
    assert usage.cache_read_tokens == base.cache_read_tokens
    assert usage.cache_write_tokens == 0
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == (base.cost_usd or 0.0) + _REPLAY_LOGGED_CALLS * _CALL_COST


@pytest.mark.parametrize(
    ("stream_calls", "logged_calls", "expected_cost"),
    [(2, 2, 160), (2, 1, 80), (1, 2, 160)],
    ids=["complete", "incomplete-log", "incomplete-stream"],
)
async def test_muse_ambiguous_cache_writes_do_not_price_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stream_calls: int,
    logged_calls: int,
    expected_cost: int,
) -> None:
    install_fake_muse(tmp_path, monkeypatch)
    data_home = tmp_path / "data"
    stream = json.loads(_usage_line(_COMMAND_ID, 200, 20, stream_calls))
    model = stream[RECORD_PAYLOAD_KEY]["models"][0]
    model[CACHED_TOKENS_KEY] = 40
    model[CACHE_WRITE_TOKENS_KEY] = 7
    lines: list[str] = []
    for index in range(logged_calls):
        line = json.loads(_model_line(f"rec-{index}", _COMMAND_ID, 100, 10))
        line[RECORD_PAYLOAD_KEY][PAYLOAD_EVENT_KEY][USAGE_KEY][CACHED_TOKENS_KEY] = 20
        lines.append(json.dumps(line))
    install_fake_exec(
        monkeypatch,
        session_log=_session_log_path(data_home),
        session_lines=lines,
        stream_lines=[_session_line(), json.dumps(stream), _completed_line()],
    )
    root = tmp_path / "project"
    run_dir = root / ".shikiru/runs/T-1"
    turn_dir = run_dir / "turns/01"
    turn_dir.mkdir(parents=True)
    _write_muse_prices(root)
    clock = FakeClock(TASK_CREATED_AT)
    registry = AgentRegistry()
    registry.register("muse", create)
    agent = AgentPool(
        registry.create,
        SubprocessRunner(),
        make_settings(agents={"muse": AgentConfig(options={})}),
        clock,
    ).get("muse")
    spec = TurnSpec(
        rung=Rung("muse", "default"),
        role="implementer",
        prompt="test",
        cwd=root,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={XDG_DATA_HOME_ENV_VAR: str(data_home)},
        session_id=None,
        usage=None,
    )
    turn = await agent.start_turn(spec)
    signals = [signal async for signal in turn.signals()]
    usage = next(signal.usage for signal in signals if isinstance(signal, UsageReported))
    assert (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    ) == (153, 20, 40, 7)
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == expected_cost


def _reconciliation_case(case: str) -> tuple[str, list[str], tuple[int, int, int, int], int]:
    stream = json.loads(_usage_line(_COMMAND_ID, 100, 10, 1))
    models = stream[RECORD_PAYLOAD_KEY]["models"]
    models[0][CACHED_TOKENS_KEY] = 20
    models[0][CACHE_WRITE_TOKENS_KEY] = 7
    first = json.loads(_model_line("rec-1", _COMMAND_ID, 100, 10))
    first_usage = first[RECORD_PAYLOAD_KEY][PAYLOAD_EVENT_KEY][USAGE_KEY]
    first_usage[CACHED_TOKENS_KEY] = 20
    if case.startswith("anonymous"):
        del models[0][MODEL_KEY]
        first_usage[CACHE_WRITE_TOKENS_KEY] = 7
        lines = [json.dumps(first)]
        expected_usage = (73, 10, 20, 7)
        expected_cost = 181
        if case == "anonymous-ambiguous":
            models[0][INPUT_TOKENS_KEY] = 200
            models[0][OUTPUT_TOKENS_KEY] = 20
            models[0][CACHED_TOKENS_KEY] = 40
            models[0][CALLS_KEY] = 2
            second = json.loads(_model_line("rec-2", _COMMAND_ID, 100, 10))
            second[RECORD_PAYLOAD_KEY][PAYLOAD_EVENT_KEY][USAGE_KEY][CACHED_TOKENS_KEY] = 20
            lines.append(json.dumps(second))
            expected_usage = (153, 20, 40, 7)
            expected_cost = 261
    else:
        first_usage[CACHE_WRITE_TOKENS_KEY] = 2
        second = json.loads(_model_line("rec-2", _COMMAND_ID, 100, 10))
        second[RECORD_PAYLOAD_KEY][PAYLOAD_EVENT_KEY][USAGE_KEY][CACHED_TOKENS_KEY] = 20
        other_model = dict(models[0])
        other_model[MODEL_KEY] = "muse-other"
        other_model[CACHE_WRITE_TOKENS_KEY] = 0
        models.append(other_model)
        lines = [json.dumps(first), json.dumps(second)]
        expected_usage = (153, 20, 40, 7)
        expected_cost = 246
    return json.dumps(stream), lines, expected_usage, expected_cost


@pytest.mark.parametrize(
    "case", ["anonymous-model", "anonymous-ambiguous", "mismatched-model-calls"]
)
async def test_muse_reconciles_cache_writes_only_with_model_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    install_fake_muse(tmp_path, monkeypatch)
    data_home = tmp_path / "data"
    stream, lines, expected_usage, expected_cost = _reconciliation_case(case)
    install_fake_exec(
        monkeypatch,
        session_log=_session_log_path(data_home),
        session_lines=lines,
        stream_lines=[_session_line(), stream, _completed_line()],
    )
    root = tmp_path / "project"
    run_dir = root / ".shikiru/runs/T-1"
    turn_dir = run_dir / "turns/01"
    turn_dir.mkdir(parents=True)
    _write_muse_prices(root)
    clock = FakeClock(TASK_CREATED_AT)
    registry = AgentRegistry()
    registry.register("muse", create)
    agent = AgentPool(
        registry.create,
        SubprocessRunner(),
        make_settings(agents={"muse": AgentConfig(options={})}),
        clock,
    ).get("muse")
    spec = TurnSpec(
        rung=Rung("muse", "default"),
        role="implementer",
        prompt="test",
        cwd=root,
        run_dir=run_dir,
        turn_dir=turn_dir,
        add_dirs=(),
        env={XDG_DATA_HOME_ENV_VAR: str(data_home)},
        session_id=None,
        usage=None,
    )
    turn = await agent.start_turn(spec)
    signals = [signal async for signal in turn.signals()]
    usage = next(signal.usage for signal in signals if isinstance(signal, UsageReported))
    assert (
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
    ) == expected_usage
    assert usage.cost_basis == "api_equivalent"
    assert usage.cost_usd == expected_cost
