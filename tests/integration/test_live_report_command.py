"""The live report command hands its input path to the shell exactly as written."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from shikiru.agents.contracts import (
    TOOL_DETAIL_MAX_CHARS,
    AgentSignal,
    Rung,
    SessionStarted,
    ToolFinished,
    ToolKind,
    ToolOutcome,
    ToolStarted,
    TurnEnded,
    TurnSpec,
)
from shikiru.domain.reports import REPORT_FILENAME, REPORT_KIND_FILENAME
from shikiru.operator.probe import (
    LIVE_REPORT_DATA,
    REPORT_COMMAND,
    live_report_command,
    live_report_problem,
)
from shikiru.process import SubprocessRunner

_SHELL = "/bin/sh"
_PRINT_ARGUMENT = "printf '%s\\n' {argument}"
_SHELL_TIMEOUT_SECONDS = 10.0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "report_input",
    [
        "/work/tree/contract-report-input.json",
        "/work/a b/contract-report-input.json",
        "/work/$HOME/contract-report-input.json",
        "/work/`id`/contract-report-input.json",
        "/work/\"quoted\"/'single'/contract-report-input.json",
        "/work/x;y&z|w/$(id)/contract-report-input.json",
    ],
    ids=("plain", "space", "dollar", "backtick", "quotes", "operators-and-substitution"),
)
async def test_report_command_passes_the_input_path_to_the_shell_intact(
    report_input: str,
) -> None:
    path = Path(report_input)
    argument = live_report_command(path)[len(REPORT_COMMAND) + 1 :]

    result = await SubprocessRunner().run(
        [_SHELL, "-c", _PRINT_ARGUMENT.format(argument=argument)],
        timeout=_SHELL_TIMEOUT_SECONDS,
        check=True,
    )

    assert result.stdout == f"{path}\n"


_LONG_PROJECT = "/work/" + "a-long-project-directory/" * 8
_SESSION_ID = "00000000-0000-7000-9000-000000000001"


def _report_turn(tmp_path: Path, *, write_report: bool) -> TurnSpec:
    turn_dir = tmp_path / "turn"
    turn_dir.mkdir()
    (turn_dir / REPORT_KIND_FILENAME).write_text("implementation")
    if write_report:
        (turn_dir / REPORT_FILENAME).write_text(json.dumps(LIVE_REPORT_DATA))
    return TurnSpec(
        rung=Rung(agent="agy", model="gemini-4-hydrogen"),
        role="implementer",
        prompt="report",
        cwd=tmp_path,
        run_dir=tmp_path,
        turn_dir=turn_dir,
        add_dirs=(),
        env={},
        session_id=None,
        usage=None,
    )


def _report_signals(invocation: str) -> list[AgentSignal]:
    return [
        SessionStarted(_SESSION_ID),
        ToolStarted("run_command", invocation[:TOOL_DETAIL_MAX_CHARS], ToolKind.RAN, invocation),
        ToolFinished("run_command", ToolOutcome.SUCCESS, 0, "report accepted"),
        TurnEnded("done"),
    ]


@pytest.mark.parametrize(
    ("invocation", "write_report", "problem"),
    [
        (
            f"cd {_LONG_PROJECT} && {REPORT_COMMAND} report-input.json",
            True,
            None,
        ),
        (
            f"cd {_LONG_PROJECT} && {REPORT_COMMAND} report-input.json",
            False,
            "live turn wrote no report",
        ),
        (
            "git status",
            True,
            "live turn did not invoke shikiru report",
        ),
    ],
    ids=("long-invocation-with-valid-report", "long-invocation-without-report", "other-command"),
)
def test_a_long_report_invocation_is_recognised_before_its_display_detail_is_shortened(
    tmp_path: Path, invocation: str, write_report: bool, problem: str | None
) -> None:
    spec = _report_turn(tmp_path, write_report=write_report)

    assert live_report_problem(spec, _report_signals(invocation)) == problem
