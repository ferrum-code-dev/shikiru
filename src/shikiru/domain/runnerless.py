"""Conservative rules for identifying runnerless Actions failures."""

from __future__ import annotations

from typing import Any, cast

_CANCELLED = "cancelled"
_FAILURE = "failure"
_SUCCESS = "success"
_SKIPPED = "skipped"
_SHARD_STEP = "Require every test shard to pass"
_SHARD_ERRORS = frozenset(
    ("##[error]test shards ended with: cancelled", "##[error]test shards ended with: abandoned")
)
_RUNNER_NAME = "runner_name"
_RUNNER_ID = "runner_id"
_NO_RUNNER = (None, "")
_NO_RUNNER_ID = (None, 0)
_ERROR_MARKER = "##[error]"
_PROCESS_ERROR = "##[error]Process completed with exit code 1."


def runnerless_jobs(
    jobs: list[dict[str, Any]], failures: dict[int, str], logs: dict[int, str]
) -> bool:
    """Accept only matching runnerless cancellations and demonstrated shard-only failures."""
    failing = [job for job in jobs if job.get("conclusion") not in (_SUCCESS, _SKIPPED)]
    if not failing or {job.get("id") for job in failing} != set(failures):
        return False
    return all(_eligible(job, failures, logs) for job in failing)


def _eligible(job: dict[str, Any], failures: dict[int, str], logs: dict[int, str]) -> bool:
    job_id = job.get("id")
    conclusion = job.get("conclusion")
    if (
        not isinstance(job_id, int)
        or isinstance(job_id, bool)
        or failures.get(job_id, "").lower() != conclusion
    ):
        return False
    steps = job.get("steps")
    if conclusion == _CANCELLED:
        return (
            _RUNNER_NAME in job
            and job[_RUNNER_NAME] in _NO_RUNNER
            and _RUNNER_ID in job
            and not isinstance(job[_RUNNER_ID], bool)
            and job[_RUNNER_ID] in _NO_RUNNER_ID
            and steps == []
        )
    if conclusion != _FAILURE or not isinstance(steps, list) or not steps:
        return False
    return _failed_shard(cast("list[Any]", steps), logs.get(job_id, ""))


def _failed_shard(steps: list[Any], log: str) -> bool:
    raw_steps = cast("list[object]", steps)
    if any(not isinstance(step, dict) for step in raw_steps):
        return False
    checked_steps = cast("list[dict[str, Any]]", raw_steps)
    if any(step.get("conclusion") not in (_SUCCESS, _FAILURE, _SKIPPED) for step in checked_steps):
        return False
    failed_steps = [step for step in checked_steps if step.get("conclusion") == _FAILURE]
    errors = [line.split("Z ", 1)[-1] for line in log.splitlines() if _ERROR_MARKER in line]
    match errors:
        case [shard_error, process_error]:
            return (
                len(failed_steps) == 1
                and failed_steps[0].get("name") == _SHARD_STEP
                and shard_error in _SHARD_ERRORS
                and process_error == _PROCESS_ERROR
            )
        case _:
            return False
