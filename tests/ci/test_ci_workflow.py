"""The CI matrix is selected from the event in the platforms job."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from shikiru.process import SubprocessRunner
from tests.support.waiting import SHORT_WAIT_SECONDS

pytestmark = pytest.mark.ci_scripts

WORKFLOW = Path(__file__).parents[2] / ".github" / "workflows" / "ci.yml"

PR_OS = ["ubuntu-24.04", "macos-15"]
MAIN_OS = ["ubuntu-24.04"]


def _text() -> str:
    return WORKFLOW.read_text()


def test_no_job_if_references_matrix() -> None:
    for line in _text().splitlines():
        if line.strip().startswith("if:"):
            assert "matrix." not in line, line


def test_matrix_consumers_use_the_platforms_output() -> None:
    text = _text()

    assert text.count("fromJSON(needs.platforms.outputs.os)") == 2
    assert "os: ${{ steps.set.outputs.os }}" in text
    assert "needs: platforms" in text
    assert "needs: [tests]" in text
    assert "shard: [1, 2, 3]" in text
    assert "needs: [static, tests, coverage, release-readiness]" in text


def _set_script() -> str:
    lines = _text().splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "id: set")
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    indent = len(lines[run]) - len(lines[run].lstrip())
    script: list[str] = []
    for line in lines[run + 1 :]:
        if line.strip() == "":
            continue
        if len(line) - len(line.lstrip()) <= indent:
            break
        script.append(line.strip())
    return "\n".join(script)


@pytest.mark.parametrize(
    ("event", "expected"),
    [("pull_request", PR_OS), ("push", MAIN_OS)],
    ids=["pull_request", "push"],
)
async def test_platforms_step_selects_os_per_event(
    event: str, expected: list[str], tmp_path: Path
) -> None:
    script = _set_script().replace("${{ github.event_name }}", event)
    output = tmp_path / "output.txt"
    output.touch()
    env = {**os.environ, "GITHUB_OUTPUT": str(output)}

    result = await SubprocessRunner().run(
        ["bash", "-c", script],
        timeout=SHORT_WAIT_SECONDS,
        env=env,
    )
    lines = output.read_text().splitlines()

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(lines) == 1
    assert lines[0].startswith("os=")
    assert json.loads(lines[0][len("os=") :]) == expected
