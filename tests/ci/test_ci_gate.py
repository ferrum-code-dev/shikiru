"""The CI gate fails a run unless every failure is a macOS job that never got
a runner or was not scheduled on main."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from shikiru.process import ProcessResult, SubprocessRunner
from tests.support.waiting import SHORT_WAIT_SECONDS

pytestmark = pytest.mark.ci_scripts

GATE_SCRIPT = Path(__file__).parents[2] / ".github" / "scripts" / "ci-gate.sh"
GATE_JOB = "gate"
MACOS = "macos-15"
UBUNTU = "ubuntu-24.04"
SHARDS = (1, 2, 3)

Job = dict[str, str | int | list[dict[str, str]] | None]


def _job(
    name: str, conclusion: str, *, runner: str | None = "GitHub Actions 1", steps: int = 3
) -> Job:
    return {
        "name": name,
        "conclusion": conclusion,
        "runner_id": 7 if runner else 0,
        "runner_name": runner,
        "steps": [{"name": "step"}] * steps,
    }


def _no_runner(name: str) -> Job:
    return _job(name, "cancelled", runner=None, steps=0)


def _platform_jobs(os_name: str, **conclusions: str) -> list[Job]:
    shard_jobs = [
        _job(f"tests ({os_name}, shard {shard})", conclusions.get("tests", "success"))
        for shard in SHARDS
    ]
    return [
        *shard_jobs,
        _job(os_name, conclusions.get("check", "success")),
        _job(f"release-readiness ({os_name})", conclusions.get("smoke", "success")),
    ]


async def _run(jobs: list[Job]) -> ProcessResult:
    return await SubprocessRunner().run(
        ["bash", str(GATE_SCRIPT)],
        timeout=SHORT_WAIT_SECONDS,
        env={**os.environ, "GATE_JOB": GATE_JOB, "UNVERIFIED_PLATFORM": MACOS},
        input_text="\n".join(json.dumps(job) for job in jobs),
    )


def _run_of(*jobs: Job) -> list[Job]:
    return [_job("static", "success"), _job(GATE_JOB, "in_progress"), *jobs]


def _macos_shard(shard: int, conclusion: str | None) -> Job:
    name = f"tests ({MACOS}, shard {shard})"
    return _no_runner(name) if conclusion is None else _job(name, conclusion)


def _macos(*shards: str | None, check: str, smoke: str | None = None) -> list[Job]:
    return [
        *(_macos_shard(number, conclusion) for number, conclusion in enumerate(shards, 1)),
        _job(MACOS, check),
        _no_runner(f"release-readiness ({MACOS})")
        if smoke is None
        else _job(f"release-readiness ({MACOS})", smoke),
    ]


def _macos_without_runners() -> list[Job]:
    return _macos(None, None, None, check="failure")


def _macos_skipped() -> list[Job]:
    return [
        *(_job(f"tests ({MACOS}, shard {shard})", "skipped") for shard in SHARDS),
        _job(MACOS, "skipped"),
        _job(f"release-readiness ({MACOS})", "skipped"),
    ]


SCENARIOS = {
    "everything passed": ([*_platform_jobs(UBUNTU), *_platform_jobs(MACOS)], True),
    "macOS jobs never got a runner": (
        [*_platform_jobs(UBUNTU), *_macos_without_runners()],
        True,
    ),
    "one macOS shard never got a runner, the others passed": (
        [
            *_platform_jobs(UBUNTU),
            *_macos(None, "success", "success", check="failure", smoke="success"),
        ],
        True,
    ),
    "a macOS shard failed while another had no runner": (
        [*_platform_jobs(UBUNTU), *_macos("failure", None, None, check="failure")],
        False,
    ),
    "macOS tests passed but its coverage check failed": (
        [*_platform_jobs(UBUNTU), *_platform_jobs(MACOS, check="failure")],
        False,
    ),
    "macOS smoke failed on a runner": (
        [*_platform_jobs(UBUNTU), *_platform_jobs(MACOS, smoke="failure")],
        False,
    ),
    "a macOS job was cancelled after it started": (
        [*_platform_jobs(UBUNTU), *_platform_jobs(MACOS, smoke="cancelled")],
        False,
    ),
    "an Ubuntu job never got a runner": (
        [
            _no_runner(f"tests ({UBUNTU}, shard 1)"),
            *_platform_jobs(UBUNTU)[1:],
            *_platform_jobs(MACOS),
        ],
        False,
    ),
    "an Ubuntu shard failed": (
        [*_platform_jobs(UBUNTU, tests="failure"), *_platform_jobs(MACOS)],
        False,
    ),
    "macOS jobs skipped on main": (
        [*_platform_jobs(UBUNTU), *_macos_skipped()],
        True,
    ),
    "macOS jobs absent on main": (
        [*_platform_jobs(UBUNTU)],
        True,
    ),
    "macOS skipped on main but Ubuntu failed": (
        [*_platform_jobs(UBUNTU, tests="failure"), *_macos_skipped()],
        False,
    ),
    "a macOS shard failed on main": (
        [
            *_platform_jobs(UBUNTU),
            _job(f"tests ({MACOS}, shard 1)", "failure"),
            *_macos_skipped()[1:],
        ],
        False,
    ),
}


@pytest.mark.parametrize(("jobs", "passes"), SCENARIOS.values(), ids=SCENARIOS.keys())
async def test_gate_verdict(jobs: list[Job], passes: bool) -> None:
    result = await _run(_run_of(*jobs))

    assert (result.returncode == 0) is passes, result.stdout


async def test_gate_names_the_macos_jobs_it_excused() -> None:
    result = await _run(_run_of(*_platform_jobs(UBUNTU), *_macos_without_runners()))

    warnings = [line for line in result.stdout.splitlines() if line.startswith("::warning")]
    assert any(f"title=release-readiness ({MACOS})::" in line for line in warnings)
    assert any(f"title={MACOS}::" in line for line in warnings)


async def test_gate_fails_when_the_run_lists_no_jobs() -> None:
    assert (await _run([_job(GATE_JOB, "in_progress")])).returncode != 0
