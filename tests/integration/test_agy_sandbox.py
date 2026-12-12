"""The opt-in Antigravity CLI sandbox: session argv, settings roots and the commands it drives."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from shikiru.agents.contracts import AgentContext, Rung, TurnSpec
from shikiru.agents.settings import AgentOptionsError
from shikiru.paths import task_root
from shikiru.plugins.agents.agy.agent import create
from shikiru.plugins.agents.agy.options import DEFAULT_ARGS, SKIP_PERMISSIONS_FLAG
from shikiru.process import SubprocessRunner
from tests.integration.fake_agy import install_fake_agy, install_fake_stream, record_invocations
from tests.support.clock import LONG_AGO, FakeClock

if TYPE_CHECKING:
    from collections.abc import Mapping

    from shikiru.plugins.agents.agy.agent import AgyAgent

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "agy"
_TURN_STREAM = (_FIXTURES / "turn_first.jsonl").read_text(encoding="utf-8")
_HEADLESS_STREAM = (_FIXTURES / "turn_headless_result.jsonl").read_text(encoding="utf-8")
_TASK = "T-1"
_SANDBOX = {"sandbox": "on"}


class _Layout:
    """A project with a task run directory, a linked worktree and a shared Git directory."""

    def __init__(self, root: Path) -> None:
        self.state = root / "project" / ".shikiru"
        self.run_dir = self.state / "runs" / _TASK
        self.plans = self.state / "plans"
        self.worktree = self.state / "worktrees" / _TASK
        self.git_dir = root / "project" / "main-repo" / ".git"
        linked = self.git_dir / "worktrees" / _TASK
        linked.mkdir(parents=True)
        self.worktree.mkdir(parents=True)
        self.run_dir.mkdir(parents=True)
        self.turn_dir = self.run_dir / "implementer" / "turns" / "01"
        self.turn_dir.mkdir(parents=True)
        (self.worktree / ".git").write_text(f"gitdir: {linked}\n", encoding="utf-8")

    def spec(self) -> TurnSpec:
        return TurnSpec(
            rung=Rung(agent="agy", model="claude-sonnet-5-5", effort="low"),
            role="implementer",
            prompt="implement the task",
            cwd=self.worktree,
            run_dir=self.run_dir,
            turn_dir=self.turn_dir,
            add_dirs=(self.plans,),
            env={},
            session_id=None,
            usage=None,
        )


def _agent(options: Mapping[str, Any]) -> AgyAgent:
    return create(
        AgentContext(options=options, runner=SubprocessRunner(), clock=FakeClock(LONG_AGO))
    )


def _invocations(log: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()
    ]
    return [record for record in records if "--output-format" in record["argv"]]


def _settings(argv: list[str]) -> dict[str, Any]:
    settings: object = json.loads(argv[argv.index("--settings") + 1])
    assert isinstance(settings, dict)
    return cast("dict[str, Any]", settings)


def _rules(argv: list[str]) -> list[str]:
    permissions = _settings(argv)["permissions"]
    return permissions["allow"]


def _resolved(path: Path) -> str:
    return str(path.resolve())


@pytest.fixture
def layout(tmp_path: Path) -> _Layout:
    return _Layout(tmp_path)


@pytest.fixture
def log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    install_fake_agy(tmp_path, monkeypatch)
    install_fake_stream(monkeypatch, stream=_TURN_STREAM)
    path = tmp_path / "invocations.jsonl"
    record_invocations(monkeypatch, path)
    return path


@pytest.mark.asyncio
async def test_the_default_turn_keeps_the_permission_bypass_and_no_sandbox(
    layout: _Layout, log: Path
) -> None:
    turn = await _agent({}).start_turn(layout.spec())
    [_ async for _ in turn.signals()]

    [invocation] = _invocations(log)
    argv = invocation["argv"]
    assert SKIP_PERMISSIONS_FLAG in argv
    assert "--sandbox" not in argv
    assert all(argument in argv for argument in DEFAULT_ARGS)


@pytest.mark.asyncio
async def test_a_sandboxed_turn_confines_writes_to_its_task_and_reads_the_runtime(
    layout: _Layout, log: Path
) -> None:
    turn = await _agent(_SANDBOX).start_turn(layout.spec())
    [_ async for _ in turn.signals()]

    [invocation] = _invocations(log)
    argv = invocation["argv"]
    assert "--sandbox" in argv
    assert SKIP_PERMISSIONS_FLAG not in argv
    assert argv.count("--settings") == 1
    settings = _settings(argv)
    assert settings["enableTerminalSandbox"] is True
    assert settings["toolPermission"] == "proceed-in-sandbox"
    assert settings["allowNonWorkspaceAccess"] is False
    rules = _rules(argv)
    for writable in (layout.worktree, layout.run_dir, layout.plans, layout.git_dir):
        assert f"write_file({_resolved(writable)})" in rules
    assert f"read_file({_resolved(layout.state)})" in rules
    assert argv[-2] == "-p"
    assert "implement the task" in argv[-1]


@pytest.mark.asyncio
async def test_a_sandboxed_take_over_runs_in_the_task_worktree_with_the_same_roots(
    layout: _Layout,
) -> None:
    command = _agent(_SANDBOX).interactive_command("session-1", layout.run_dir, _rung())

    settings = _settings(list(command))
    rules = settings["permissions"]["allow"]
    assert "--sandbox" in command
    assert SKIP_PERMISSIONS_FLAG not in command
    assert f"write_file({_resolved(layout.worktree)})" in rules
    assert f"write_file({_resolved(layout.git_dir)})" in rules
    assert f"write_file({_resolved(layout.run_dir)})" in rules
    assert f"write_file({_resolved(layout.plans)})" in rules


def test_the_take_over_worktree_is_the_task_root_the_engine_uses(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    project_root = tmp_path / "project"
    expected = task_root(project_root, _TASK)

    assert layout.worktree == expected


@pytest.mark.asyncio
async def test_a_sandboxed_helper_call_writes_only_inside_its_working_directory(
    layout: _Layout, log: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_stream(monkeypatch, stream=_HEADLESS_STREAM)
    headless = _agent(_SANDBOX).headless()
    assert headless is not None

    await headless.ask(
        "answer",
        {"type": "object", "properties": {}},
        "claude-sonnet-5-5",
        "low",
        layout.worktree,
        _timeout(),
    )

    [invocation] = _invocations(log)
    argv = invocation["argv"]
    assert "--sandbox" in argv
    assert SKIP_PERMISSIONS_FLAG not in argv
    rules = _rules(argv)
    assert f"write_file({_resolved(layout.worktree)})" in rules
    assert f"write_file({_resolved(layout.run_dir)})" not in rules


def test_the_sandbox_option_accepts_only_off_and_on() -> None:
    with pytest.raises(AgentOptionsError):
        _agent({"sandbox": "maybe"})


def _rung() -> Rung:
    return Rung(agent="agy", model="claude-sonnet-5-5", effort="low")


def _timeout() -> timedelta:
    return timedelta(seconds=30)
