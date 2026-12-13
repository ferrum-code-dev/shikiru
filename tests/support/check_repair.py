"""Check-run payloads and the failed round they start, shared by the check-repair engine tests."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from shikiru.paths import task_root
from tests.support.fake_gh import URL_PREFIX
from tests.support.feedback_rounds import git
from tests.support.git_repo import COMMIT_IDENTITY_ARGS

if TYPE_CHECKING:
    from tests.support.engine import EngineEnv
    from tests.support.github import FakeGitHub


FAIL = {
    "__typename": "CheckRun",
    "name": "unit tests",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
    "detailsUrl": "https://checks.test/1",
}

UNIT_PASS = {
    "__typename": "CheckRun",
    "name": "unit tests",
    "status": "COMPLETED",
    "conclusion": "SUCCESS",
    "detailsUrl": "https://checks.test/1",
}


async def start_failed_round(
    pull: Any, fake_github: FakeGitHub, checks: list[dict[str, Any]]
) -> str:
    head = await pull.remote_branch()
    fake_github.set_fields(1, headRefOid=head, statusCheckRollup=checks)
    await pull.until(pull.flow.done)
    assert len(pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")) == 1
    return head


async def push_external_fix(engine_env: EngineEnv, pull: Any) -> str:
    worktree = task_root(engine_env.project_root, pull.task.id)
    (worktree / "external-fix.txt").write_text("fixed externally\n")
    await git(worktree, "add", "external-fix.txt")
    await git(worktree, *COMMIT_IDENTITY_ARGS, "commit", "-m", "external fix on new head")
    assert pull.task.repo is not None
    await git(worktree, "push", pull.settings.repo.remote, pull.task.repo.branch)
    return await pull.remote_branch()
