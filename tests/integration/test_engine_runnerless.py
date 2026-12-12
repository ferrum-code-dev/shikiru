"""Runnerless check recovery through fake GitHub and the integration flow."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from shikiru.domain.decisions import derive_decisions
from shikiru.domain.events import EventKind
from shikiru.domain.tasks import EscalationReason, Status
from tests.support.feedback_rounds import land_remotely, open_pull
from tests.support.github import MergeStyle

if TYPE_CHECKING:
    from tests.support.engine import EngineEnv
    from tests.support.github import FakeGitHub

_RUN = 42
_WORKFLOW = 9
_STAMP = "2026-01-01T00:00:00Z"


@pytest.fixture
async def engine_env(undecorated_engine_env: EngineEnv) -> EngineEnv:
    """Skip tmux decoration: these tests assert engine state, not pane titles."""
    return undecorated_engine_env


def _checks(job: int = 100) -> list[dict[str, str]]:
    return [
        {
            "__typename": "CheckRun",
            "name": name,
            "status": "COMPLETED",
            "conclusion": result,
            "detailsUrl": (
                f"https://github.invalid/shikiru/fake/actions/runs/{_RUN}/job/{job + offset}"
            ),
        }
        for offset, (name, result) in enumerate((("tests", "CANCELLED"), ("coverage", "FAILURE")))
    ]


def _record(
    github: FakeGitHub, head: str, *, attempt: int = 1, job: int = 100, newer: bool = False
) -> None:
    run = {
        "id": _RUN,
        "head_sha": head,
        "status": "completed",
        "run_attempt": attempt,
        "run_number": 1,
        "workflow_id": _WORKFLOW,
        "created_at": _STAMP,
        "pull_requests": [{"number": 1}],
    }
    runs = [run]
    if newer:
        runs.append(
            {
                **run,
                "id": _RUN + 1,
                "run_number": 2,
                "head_sha": "new-head",
                "status": "in_progress",
                "created_at": _STAMP,
            }
        )
    github.set_fields(
        1,
        headRefOid=head,
        statusCheckRollup=_checks(job),
        actions_run=run,
        actions_runs=runs,
        actions_jobs=[
            {
                "id": job,
                "name": "tests",
                "conclusion": "cancelled",
                "runner_name": None,
                "runner_id": None,
                "steps": list[Any](),
            },
            {
                "id": job + 1,
                "name": "coverage",
                "conclusion": "failure",
                "runner_name": "runner",
                "steps": [{"name": "Require every test shard to pass", "conclusion": "failure"}],
            },
        ],
        actions_logs={
            str(job + 1): (
                "2026-01-01T00:00:00Z ##[error]test shards ended with: abandoned\n"
                "2026-01-01T00:00:01Z ##[error]Process completed with exit code 1.\n"
            )
        },
    )


async def test_runnerless_rerun_once_then_passes_after_restart(
    engine_env: EngineEnv, fake_github: FakeGitHub, tmp_path_factory: pytest.TempPathFactory
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory, runnerless_rerun=True)
    head = await pull.remote_branch()
    _record(fake_github, head)
    await pull.poll_again()
    assert fake_github.pull_requests()[0]["actions_reruns"] == 1
    events = pull.events.since(0, kinds=[EventKind.PR_RUNNERLESS_RERUN])
    assert len(events) == 1
    assert "runnerless CI rerun requested" in derive_decisions(events).entries[0].headline
    engine_env.connection.execute(
        "DELETE FROM events WHERE kind = ?", (EventKind.PR_RUNNERLESS_RERUN.value,)
    )
    await pull.restart()
    await pull.poll_again()
    assert fake_github.pull_requests()[0]["actions_reruns"] == 1
    fake_github.set_fields(1, statusCheckRollup=[])
    await land_remotely(pull, MergeStyle.MERGE_COMMIT)
    await pull.until(pull.flow.done)
    assert engine_env.tasks.require(pull.task.id).status is Status.DONE


async def test_newer_run_is_waited_for_without_rerun(
    engine_env: EngineEnv, fake_github: FakeGitHub, tmp_path_factory: pytest.TempPathFactory
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory, runnerless_rerun=True)
    _record(fake_github, await pull.remote_branch(), newer=True)
    await pull.poll_again()
    assert pull.waiting()
    assert fake_github.pull_requests()[0].get("actions_reruns", 0) == 0
    await pull.stop()


async def test_second_runnerless_attempt_escalates(
    engine_env: EngineEnv, fake_github: FakeGitHub, tmp_path_factory: pytest.TempPathFactory
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory, runnerless_rerun=True)
    head = await pull.remote_branch()
    _record(fake_github, head)
    await pull.poll_again()
    _record(fake_github, head, attempt=2, job=200)
    await pull.until(pull.flow.done)
    assert pull.escalated()
    assert "already retried once" in pull.escalation_question()
    assert fake_github.pull_requests()[0]["actions_reruns"] == 1


async def test_mixed_real_failure_enters_repair_without_rerun(
    engine_env: EngineEnv, fake_github: FakeGitHub, tmp_path_factory: pytest.TempPathFactory
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory, runnerless_rerun=True)
    _record(fake_github, await pull.remote_branch())
    fake_github.set_fields(1, actions_logs={"101": "##[error]test failed"})
    await pull.until(pull.flow.done)
    assert (
        len(pull.store.check_rounds(pull.task.id, "https://github.invalid/shikiru/fake/pull/1"))
        == 1
    )
    assert fake_github.pull_requests()[0].get("actions_reruns", 0) == 0


async def test_default_permission_does_not_rerun(
    engine_env: EngineEnv, fake_github: FakeGitHub, tmp_path_factory: pytest.TempPathFactory
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    _record(fake_github, await pull.remote_branch())
    await pull.until(pull.flow.done)
    assert (
        len(pull.store.check_rounds(pull.task.id, "https://github.invalid/shikiru/fake/pull/1"))
        == 1
    )
    assert fake_github.pull_requests()[0].get("actions_reruns", 0) == 0


async def test_uncertain_rerun_does_not_repeat_after_operator_retry(
    engine_env: EngineEnv, fake_github: FakeGitHub, tmp_path_factory: pytest.TempPathFactory
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory, runnerless_rerun=True)
    _record(fake_github, await pull.remote_branch())
    fake_github.fail_next("rerun", 1)
    await pull.until(pull.flow.done)
    assert pull.escalated()
    assert "uncertain" in pull.escalation_question()
    assert len(pull.events.since(0, kinds=[EventKind.PR_RUNNERLESS_RERUN])) == 1

    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await pull.poll_again()
    assert pull.waiting()
    assert fake_github.pull_requests()[0].get("actions_reruns", 0) == 0
    await pull.stop()


async def test_multiple_workflow_runs_are_reserved_together(
    engine_env: EngineEnv, fake_github: FakeGitHub, tmp_path_factory: pytest.TempPathFactory
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory, runnerless_rerun=True)
    head = await pull.remote_branch()
    _record(fake_github, head)
    record = fake_github.pull_requests()[0]
    second_run = {**record["actions_run"], "id": 43, "workflow_id": 10}
    second_check = {
        **_checks()[0],
        "name": "smoke",
        "detailsUrl": "https://github.invalid/shikiru/fake/actions/runs/43/job/300",
    }
    fake_github.set_fields(
        1,
        statusCheckRollup=[*_checks(), second_check],
        actions_runs_by_id={"42": record["actions_run"], "43": second_run},
        actions_jobs_by_run={
            "42": record["actions_jobs"],
            "43": [
                {
                    "id": 300,
                    "name": "smoke",
                    "conclusion": "cancelled",
                    "runner_name": "",
                    "runner_id": 0,
                    "steps": list[Any](),
                }
            ],
        },
        actions_runs=[record["actions_run"], second_run],
    )
    await pull.poll_again()
    assert fake_github.pull_requests()[0]["actions_reruns"] == 2
    assert len(pull.events.since(0, kinds=[EventKind.PR_RUNNERLESS_RERUN])) == 1
    await pull.restart()
    await pull.poll_again()
    assert fake_github.pull_requests()[0]["actions_reruns"] == 2
    await pull.stop()


async def test_running_workflow_is_waited_for_without_starting_repair(
    engine_env: EngineEnv, fake_github: FakeGitHub, tmp_path_factory: pytest.TempPathFactory
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory, runnerless_rerun=True)
    _record(fake_github, await pull.remote_branch())
    run = fake_github.pull_requests()[0]["actions_run"]
    fake_github.set_fields(1, actions_run={**run, "status": "in_progress"})
    await pull.poll_again()
    assert pull.waiting()
    assert not pull.store.check_rounds(pull.task.id, "https://github.invalid/shikiru/fake/pull/1")
    assert fake_github.pull_requests()[0].get("actions_reruns", 0) == 0
    await pull.stop()


async def test_real_failure_after_rerun_with_unchanged_check_links_starts_repair(
    engine_env: EngineEnv, fake_github: FakeGitHub, tmp_path_factory: pytest.TempPathFactory
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory, runnerless_rerun=True)
    _record(fake_github, await pull.remote_branch())
    record = fake_github.pull_requests()[0]
    extra_check = {
        **_checks()[0],
        "name": "smoke",
        "detailsUrl": "https://github.invalid/shikiru/fake/actions/runs/42/job/102",
    }
    extra_job = {
        "id": 102,
        "name": "smoke",
        "conclusion": "cancelled",
        "runner_name": None,
        "runner_id": None,
        "steps": list[Any](),
    }
    fake_github.set_fields(
        1,
        statusCheckRollup=[*_checks(), extra_check],
        actions_jobs=[*record["actions_jobs"], extra_job],
    )
    await pull.poll_again()
    record = fake_github.pull_requests()[0]
    fake_github.set_fields(
        1,
        statusCheckRollup=[*_checks(), {**extra_check, "conclusion": "FAILURE"}],
        actions_jobs=[
            *record["actions_jobs"][:-1],
            {
                **extra_job,
                "conclusion": "failure",
                "runner_name": "runner",
                "runner_id": 9,
                "steps": [{"name": "Run tests", "conclusion": "failure"}],
            },
        ],
        actions_logs={**record["actions_logs"], "102": "##[error]real test failure"},
    )
    await pull.until(pull.flow.done)
    assert (
        len(pull.store.check_rounds(pull.task.id, "https://github.invalid/shikiru/fake/pull/1"))
        == 1
    )
    assert fake_github.pull_requests()[0]["actions_reruns"] == 1
