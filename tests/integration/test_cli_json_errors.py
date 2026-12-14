"""Under `--json`, every failure of a public command is one JSON object on stderr."""

from __future__ import annotations

import json
import shlex
import sys
from typing import TYPE_CHECKING

import pytest
from typer.testing import CliRunner

from shikiru.cli.app import app
from shikiru.errors import EXIT_NOT_INITIALISED, EXIT_USAGE_ERROR
from shikiru.operator.detectors import InitWizardResult
from shikiru.operator.doctor import DoctorCheck, DoctorReport
from shikiru.process import SubprocessRunner
from tests.support.waiting import MEDIUM_WAIT_SECONDS

if TYPE_CHECKING:
    from pathlib import Path

PLACEMENTS = ("before", "after")
UNINITIALISED_COMMANDS = (
    ("start",),
    ("stop",),
    ("restart",),
    ("submit", "a request"),
    ("status",),
    ("doctor",),
    ("task",),
    ("task", "T-1"),
    ("escalation",),
    ("escalation", "E-1"),
)
USAGE_ERROR_COMMANDS = (
    ("--bogus",),
    ("status", "--bogus"),
    ("submit",),
    ("task", "T-1", "--pause", "--resume"),
    ("escalation", "E-1", "--answer", "text", "--accept"),
)


def _with_json(command: tuple[str, ...], placement: str) -> list[str]:
    if placement == "before":
        return ["--json", *command]
    return [*command, "--json"]


@pytest.mark.parametrize("placement", PLACEMENTS)
@pytest.mark.parametrize("command", UNINITIALISED_COMMANDS)
def test_command_failure_is_a_json_object_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: tuple[str, ...],
    placement: str,
) -> None:
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, _with_json(command, placement))

    assert result.exit_code == EXIT_NOT_INITIALISED
    assert result.stdout == ""
    failure = json.loads(result.stderr)
    assert failure["error"] == "not_initialised_error"
    assert failure["exit_code"] == EXIT_NOT_INITIALISED
    assert failure["message"]
    assert failure["hints"]


@pytest.mark.parametrize("placement", PLACEMENTS)
@pytest.mark.parametrize("command", USAGE_ERROR_COMMANDS)
def test_usage_error_is_a_json_object_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: tuple[str, ...],
    placement: str,
) -> None:
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, _with_json(command, placement))

    assert result.exit_code == EXIT_USAGE_ERROR
    assert result.stdout == ""
    failure = json.loads(result.stderr)
    assert failure["error"] == "usage_error"
    assert failure["exit_code"] == EXIT_USAGE_ERROR
    assert failure["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        ["--json", "--host", "-oProxyCommand=x", "ls"],
        ["--host", "-oProxyCommand=x", "ls", "--json"],
    ],
)
async def test_invalid_host_is_a_json_usage_error_before_ssh_starts(
    tmp_path: Path, arguments: list[str]
) -> None:
    result = await SubprocessRunner().run(
        [sys.executable, "-m", "shikiru", *arguments],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=tmp_path,
        check=False,
    )

    assert result.returncode == EXIT_USAGE_ERROR
    assert result.stdout == ""
    failure = json.loads(result.stderr)
    assert failure["error"] == "usage_error"
    assert "invalid SSH host" in failure["message"]


@pytest.mark.parametrize("placement", PLACEMENTS)
def test_unexpected_failure_is_a_json_object_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    placement: str,
) -> None:
    def broken_session_tools(*_arguments: object, **_keywords: object) -> None:
        message = "boom"
        raise RuntimeError(message)

    monkeypatch.setattr("shikiru.cli.app.build_session_tools", broken_session_tools)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, _with_json(("ls",), placement))

    assert result.exit_code == 1
    assert result.stdout == ""
    assert json.loads(result.stderr) == {
        "error": "unexpected_error",
        "message": "RuntimeError: boom",
        "exit_code": 1,
        "hints": [],
    }


@pytest.mark.parametrize("arguments", [["--json", "init"], ["init", "--json"]])
@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (
            (DoctorReport.from_checks([DoctorCheck(name="config", ok=False, detail="bad")]), None),
            (
                "Project initialized; Doctor found issues",
                ({"name": "config", "ok": False, "detail": "bad"},),
            ),
        ),
        (
            (None, None),
            ("Project initialized; Doctor did not return a report", ()),
        ),
        (
            (None, "no report"),
            ("Project initialized; Doctor could not complete", ()),
        ),
    ],
)
def test_init_with_failed_setup_checks_reports_them_on_stderr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
    outcome: tuple[DoctorReport | None, str | None],
    expected: tuple[str, tuple[dict[str, object], ...]],
) -> None:
    config_path = tmp_path / ".shikiru" / "config.toml"
    report, doctor_error = outcome
    expected_message, expected_checks = expected

    async def wizard_with_failed_checks(_root: Path) -> InitWizardResult:
        return InitWizardResult(
            config_path=config_path, doctor_report=report, doctor_error=doctor_error
        )

    monkeypatch.setattr("shikiru.cli.app.run_init_wizard", wizard_with_failed_checks)
    monkeypatch.chdir(tmp_path)

    result = CliRunner().invoke(app, arguments)

    project = shlex.quote(str(tmp_path.resolve()))
    assert result.exit_code == 1
    assert result.stdout == ""
    failure = json.loads(result.stderr)
    assert failure["error"] == "setup_failed"
    assert failure["message"] == expected_message
    assert failure["hints"] == [f"shikiru --project {project} doctor"]
    assert failure["failed_checks"] == list(expected_checks)
    assert failure["config"] == str(config_path)
