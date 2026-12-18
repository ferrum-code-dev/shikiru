"""Integration tests for `TaskRootBuilder` against real git repos."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING

import pytest

from shikiru.config.settings import RepoConfig
from shikiru.errors import TaskBranchCollisionError
from shikiru.paths import EXCLUDE_LINE, task_root
from shikiru.process import SubprocessRunner
from shikiru.workspace.base_refs import LocalBaseRefs
from shikiru.workspace.caches import CACHE_COW_UNSUPPORTED_WARNING, CacheCloner, default_cow_args
from shikiru.workspace.git import Git
from shikiru.workspace.roots import TaskRootBuilder, branch_name
from tests.support.factories import make_task
from tests.support.git_repo import (
    CACHE_COPY_TIMEOUT,
    GIT_COMMAND_TIMEOUT,
    commit_all,
    init_repo,
)
from tests.support.waiting import MEDIUM_WAIT_SECONDS
from tests.support.workspace import task_root_builder

if TYPE_CHECKING:
    from pathlib import Path

_TASK_ID = "T-1"
_TASK_TITLE = "Add Retry to Parser!!"
_REFLOG_SUBJECT_FORMAT = "%gs"
_BRANCH_CREATED_REFLOG_PREFIX = "branch: Created from "


def _builder(project_root: Path, repo: RepoConfig | None = None) -> TaskRootBuilder:
    resolved_repo = repo if repo is not None else RepoConfig()
    return task_root_builder(SubprocessRunner(), project_root, resolved_repo)


async def _init_repo_with_commit(project_root: Path) -> None:
    runner = SubprocessRunner()
    await init_repo(runner, project_root)
    (project_root / "README.md").write_text("hello\n")
    await commit_all(runner, project_root, "initial commit")


async def _expire_reflogs(runner: SubprocessRunner, project_root: Path) -> None:
    await runner.run(
        ["git", "reflog", "expire", "--expire=now", "--all"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )


async def _expire_reflogs_with_configured_retention(
    runner: SubprocessRunner, project_root: Path
) -> None:
    for key in ("gc.reflogExpire", "gc.reflogExpireUnreachable"):
        await runner.run(
            ["git", "config", "--local", key, "now"],
            timeout=MEDIUM_WAIT_SECONDS,
            cwd=project_root,
            check=True,
        )
    await runner.run(
        ["git", "reflog", "expire", "--all"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )


async def _branch_reflog_subjects(
    runner: SubprocessRunner, project_root: Path, branch: str
) -> tuple[str, ...]:
    result = await runner.run(
        [
            "git",
            "reflog",
            "show",
            f"--format={_REFLOG_SUBJECT_FORMAT}",
            f"refs/heads/{branch}",
        ],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    return tuple(result.stdout.splitlines())


async def test_build_makes_the_worktree_the_task_root(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)

    state = await builder.build(_TASK_ID, _TASK_TITLE)

    root = task_root(project_root, _TASK_ID)
    assert (root / "README.md").exists()
    assert state.base == "main"
    assert state.branch == branch_name(_TASK_ID, _TASK_TITLE)
    runner = SubprocessRunner()
    expected_sha = await Git(runner, command_timeout=GIT_COMMAND_TIMEOUT).rev_parse(
        project_root, "main"
    )
    assert state.base_sha == expected_sha


async def test_build_uses_the_persisted_template_branch_and_records_its_owner(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    branch = "feature/ABC-123-update-parser"

    state = await builder.build(_TASK_ID, _TASK_TITLE, branch=branch)
    owner = await Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT).branch_owner(
        project_root, branch
    )

    assert state.branch == branch
    assert owner == _TASK_ID


async def test_build_recovers_its_owned_ref_created_before_worktree_registration(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    git = Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT)
    branch = "feature/ABC-123-update-parser"
    revision = await git.rev_parse(project_root, "main")
    await git.create_owned_branch(project_root, branch, revision, _TASK_ID)
    await _expire_reflogs_with_configured_retention(SubprocessRunner(), project_root)

    state = await _builder(project_root).build(_TASK_ID, _TASK_TITLE, branch=branch)

    assert state.branch == branch
    assert await git.branch_owner(project_root, branch) == _TASK_ID
    assert await git.worktree_exists(project_root, task_root(project_root, _TASK_ID))


@pytest.mark.parametrize(
    "force_expiration",
    [False, True],
    ids=["configured-retention", "forced-expiration"],
)
async def test_external_branch_recreation_does_not_inherit_the_old_owner_marker(
    tmp_path: Path, *, force_expiration: bool
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    runner = SubprocessRunner()
    git = Git(runner, command_timeout=GIT_COMMAND_TIMEOUT)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    await git.worktree_remove(project_root, root)
    await runner.run(
        ["git", "branch", "-D", state.branch],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    await runner.run(
        ["git", "branch", state.branch, "main"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    if force_expiration:
        await _expire_reflogs(runner, project_root)
        assert not await _branch_reflog_subjects(runner, project_root, state.branch)
    else:
        await _expire_reflogs_with_configured_retention(runner, project_root)
        subjects = await _branch_reflog_subjects(runner, project_root, state.branch)
        assert subjects[0].startswith(_BRANCH_CREATED_REFLOG_PREFIX)
    replacement_sha = await git.local_branch_sha(project_root, state.branch)

    with pytest.raises(TaskBranchCollisionError, match="ownership marker"):
        await git.branch_owner(project_root, state.branch)
    with pytest.raises(TaskBranchCollisionError, match="ownership marker"):
        await builder.build(
            _TASK_ID,
            _TASK_TITLE,
            branch=state.branch,
            branch_owned=True,
        )
    with pytest.raises(TaskBranchCollisionError, match="ownership marker"):
        await builder.cleanup(_TASK_ID, state, integrated=True, branch_owned=True)

    assert await git.local_branch_sha(project_root, state.branch) == replacement_sha


async def test_normal_reflog_expiration_preserves_owned_task_recovery_and_cleanup(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    runner = SubprocessRunner()
    git = Git(runner, command_timeout=GIT_COMMAND_TIMEOUT)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    await _expire_reflogs_with_configured_retention(runner, project_root)
    reflog = await _branch_reflog_subjects(runner, project_root, state.branch)
    task = make_task(
        id=_TASK_ID,
        title=_TASK_TITLE,
        repo=state,
        reserved_branch=state.branch,
        branch_owned=True,
    )

    assert reflog
    await builder.verify_existing_task(task)
    recovered = await builder.build(_TASK_ID, _TASK_TITLE, branch=state.branch, branch_owned=True)

    assert recovered.branch == state.branch
    assert await git.branch_owner(project_root, state.branch) == _TASK_ID
    assert await builder.cleanup(_TASK_ID, state, integrated=True, branch_owned=True) is None
    assert not await git.worktree_exists(project_root, task_root(project_root, _TASK_ID))
    assert not await git.branch_exists(project_root, state.branch)


async def test_forced_reflog_expiration_preserves_ambiguous_branch_and_worktree(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    runner = SubprocessRunner()
    git = Git(runner, command_timeout=GIT_COMMAND_TIMEOUT)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    await _expire_reflogs(runner, project_root)
    reflog = await _branch_reflog_subjects(runner, project_root, state.branch)
    branch_sha = await git.local_branch_sha(project_root, state.branch)
    task = make_task(
        id=_TASK_ID,
        title=_TASK_TITLE,
        repo=state,
        reserved_branch=state.branch,
        branch_owned=True,
    )

    assert not reflog
    assert branch_sha is not None
    with pytest.raises(TaskBranchCollisionError, match="ownership marker"):
        await git.branch_owner(project_root, state.branch)
    with pytest.raises(TaskBranchCollisionError, match="ownership marker"):
        await builder.verify_existing_task(task)
    with pytest.raises(TaskBranchCollisionError, match="ownership marker"):
        await builder.build(_TASK_ID, _TASK_TITLE, branch=state.branch, branch_owned=True)
    with pytest.raises(TaskBranchCollisionError, match="ownership marker"):
        await builder.cleanup(_TASK_ID, state, integrated=True, branch_owned=True)

    assert await git.local_branch_sha(project_root, state.branch) == branch_sha
    assert await git.branch_exists(project_root, state.branch)
    assert await git.worktree_exists(project_root, task_root(project_root, _TASK_ID))


async def test_build_recovers_its_worktree_before_repository_state_is_saved(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    git = Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT)
    branch = "feature/ABC-123-update-parser"
    revision = await git.rev_parse(project_root, "main")
    await git.create_owned_branch(project_root, branch, revision, _TASK_ID)
    root = task_root(project_root, _TASK_ID)
    root.parent.mkdir(parents=True)
    await git.worktree_add_existing_branch(project_root, root, branch)

    state = await _builder(project_root).build(_TASK_ID, _TASK_TITLE, branch=branch)

    assert state.branch == branch
    assert await git.branch_owner(project_root, branch) == _TASK_ID


async def test_saved_repo_state_rejects_a_worktree_on_another_branch(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    runner = SubprocessRunner()
    builder = _builder(project_root)
    repo = await builder.build(_TASK_ID, _TASK_TITLE, branch="feature/task-branch")
    await runner.run(
        ["git", "switch", "-c", "unexpected-branch"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=task_root(project_root, _TASK_ID),
        check=True,
    )

    task = make_task(
        id=_TASK_ID,
        title=_TASK_TITLE,
        repo=repo,
        reserved_branch=repo.branch,
        branch_owned=True,
    )

    with pytest.raises(TaskBranchCollisionError, match="cannot be matched safely"):
        await builder.verify_existing_task(task)


async def test_build_rejects_git_invalid_reserved_branch_before_creating_a_ref(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)

    with pytest.raises(TaskBranchCollisionError, match="Git rejects"):
        await builder.build(_TASK_ID, _TASK_TITLE, branch="feature/../invalid")

    assert not task_root(project_root, _TASK_ID).exists()


async def test_build_rejects_a_remote_namespace_conflict_in_pull_request_mode(
    tmp_path: Path,
) -> None:
    runner = SubprocessRunner()
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    remote = tmp_path / "origin.git"
    await runner.run(
        ["git", "init", "--bare", str(remote)],
        timeout=MEDIUM_WAIT_SECONDS,
        check=True,
    )
    await runner.run(
        ["git", "remote", "add", "origin", str(remote)],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    await runner.run(
        ["git", "switch", "-c", "feature/group/sub"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    await runner.run(
        ["git", "push", "origin", "feature/group/sub"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    await runner.run(
        ["git", "switch", "main"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    await runner.run(
        ["git", "branch", "-D", "feature/group/sub"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    builder = TaskRootBuilder(
        Git(runner, command_timeout=GIT_COMMAND_TIMEOUT),
        project_root,
        RepoConfig(remote="origin"),
        CacheCloner(runner, cow_args=default_cow_args(), copy_timeout=CACHE_COPY_TIMEOUT),
        LocalBaseRefs(),
        trackers=(),
        check_remote_branches=True,
    )

    with pytest.raises(TaskBranchCollisionError, match="remote ref"):
        await builder.build(_TASK_ID, _TASK_TITLE, branch="feature/group")

    assert not task_root(project_root, _TASK_ID).exists()
    assert "feature/group" not in await _local_branches(runner, project_root)


async def test_build_rejects_a_local_ref_namespace_conflict(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    runner = SubprocessRunner()
    await runner.run(
        ["git", "branch", "feature/group"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )

    with pytest.raises(TaskBranchCollisionError, match="local ref"):
        await _builder(project_root).build(_TASK_ID, _TASK_TITLE, branch="feature/group/task")


async def test_build_rejects_its_branch_checked_out_in_another_worktree(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    git = Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT)
    branch = "feature/owned-task"
    revision = await git.rev_parse(project_root, "main")
    await git.create_owned_branch(project_root, branch, revision, _TASK_ID)
    other_worktree = tmp_path / "other-worktree"
    await git.worktree_add_existing_branch(project_root, other_worktree, branch)

    with pytest.raises(TaskBranchCollisionError, match="checked out in another worktree"):
        await _builder(project_root).build(_TASK_ID, _TASK_TITLE, branch=branch)


async def test_task_root_includes_configured_ignored_cache(tmp_path: Path) -> None:
    runner = SubprocessRunner()
    project_root = tmp_path / "project"
    await init_repo(runner, project_root)
    (project_root / ".gitignore").write_text("node_modules/\n")
    (project_root / "README.md").write_text("tracked\n")
    await commit_all(runner, project_root, "initial commit")
    cache_file = project_root / "node_modules" / "package" / "cache.txt"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("warm cache\n")
    probe_dir = tmp_path / "cow-probe"
    probe_dir.mkdir()
    probe = await CacheCloner(
        runner, cow_args=default_cow_args(), copy_timeout=CACHE_COPY_TIMEOUT
    ).clone(probe_dir, probe_dir, (), ())
    if probe.warning == CACHE_COW_UNSUPPORTED_WARNING:
        pytest.skip(probe.warning)

    await _builder(project_root, RepoConfig(caches=["node_modules"])).build(_TASK_ID, _TASK_TITLE)

    copied_cache = project_root / ".shikiru" / "worktrees" / _TASK_ID / "node_modules"
    assert (copied_cache / "package" / "cache.txt").read_text() == "warm cache\n"


async def test_build_is_idempotent(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)

    first = await builder.build(_TASK_ID, _TASK_TITLE)
    second = await builder.build(_TASK_ID, _TASK_TITLE)

    assert first == second
    runner = SubprocessRunner()
    result = await runner.run(
        ["git", "worktree", "list", "--porcelain"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    assert result.stdout.count("worktree ") == 2


async def test_build_adds_shikiru_to_exclude_without_duplicating(tmp_path: Path) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)

    await builder.build(_TASK_ID, _TASK_TITLE)
    await builder.build(_TASK_ID, _TASK_TITLE)

    exclude_text = (project_root / ".git" / "info" / "exclude").read_text()
    assert exclude_text.count(EXCLUDE_LINE) == 1


@pytest.mark.parametrize(("extra_commit", "branch_kept"), [(False, False), (True, True)])
async def test_cleanup_removes_the_worktree_and_deletes_the_branch_only_when_merged(
    tmp_path: Path, *, extra_commit: bool, branch_kept: bool
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    runner = SubprocessRunner()
    if extra_commit:
        (root / "new.txt").write_text("change\n")
        await commit_all(runner, root, "extra commit")

    await builder.cleanup(_TASK_ID, state)

    assert not root.exists()
    branches = await _local_branches(runner, project_root)
    assert (branch_name(_TASK_ID, _TASK_TITLE) in branches) is branch_kept


_CLEANUP_DIRT_CASES = {
    "tracked_edit": ("README.md", False, True),
    "untracked_file": ("plan-output.md", False, True),
    "ignored_output_is_outside_the_guard": ("out.log", True, False),
}


@pytest.mark.parametrize(
    ("filename", "ignored", "kept"), _CLEANUP_DIRT_CASES.values(), ids=_CLEANUP_DIRT_CASES.keys()
)
async def test_cleanup_keeps_a_worktree_with_uncommitted_work_but_not_one_with_only_ignored_files(
    tmp_path: Path, *, filename: str, ignored: bool, kept: bool
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    if ignored:
        (project_root / ".gitignore").write_text("*.log\n")
        await commit_all(SubprocessRunner(), project_root, "ignore logs")
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    (root / filename).write_text("work\n")

    retained = await builder.cleanup(_TASK_ID, state)

    assert (retained == root) is kept
    assert root.exists() is kept
    assert (root / filename).exists() is kept
    branches = await _local_branches(SubprocessRunner(), project_root)
    assert (branch_name(_TASK_ID, _TASK_TITLE) in branches) is kept


_LEAVE_BRANCH = {
    "switched_branch": ["switch", "-c", "feature/other"],
    "detached_head": ["switch", "--detach"],
}


@pytest.mark.parametrize("leave", _LEAVE_BRANCH.values(), ids=_LEAVE_BRANCH.keys())
async def test_cleanup_keeps_a_worktree_whose_head_left_the_task_branch(
    tmp_path: Path, leave: list[str]
) -> None:
    runner = SubprocessRunner()
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    await runner.run(["git", *leave], cwd=root, timeout=MEDIUM_WAIT_SECONDS, check=True)
    (root / "work.txt").write_text("work\n")
    await commit_all(runner, root, "work")
    head = await Git(runner, command_timeout=GIT_COMMAND_TIMEOUT).rev_parse(root, "HEAD")

    retained = await builder.cleanup(_TASK_ID, state, integrated=True)

    assert retained == root
    assert await Git(runner, command_timeout=GIT_COMMAND_TIMEOUT).rev_parse(root, "HEAD") == head
    assert branch_name(_TASK_ID, _TASK_TITLE) in await _local_branches(runner, project_root)


@pytest.mark.parametrize("existing", ["*.log\n", "*.log"], ids=["trailing-newline", "no-newline"])
async def test_append_to_exclude_adds_exactly_one_line_on_its_own_row(
    tmp_path: Path, existing: str
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    git = Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT)
    exclude_path = project_root / ".git" / "info" / "exclude"
    exclude_path.write_text(existing)

    await git.append_to_exclude(project_root, EXCLUDE_LINE)

    assert exclude_path.read_text() == f"*.log\n{EXCLUDE_LINE}\n"


async def test_build_recreates_the_worktree_when_the_branch_exists_but_it_was_removed(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    runner = SubprocessRunner()
    await runner.run(
        ["git", "worktree", "remove", "--force", str(root)],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    assert not root.exists()

    state = await builder.build(_TASK_ID, _TASK_TITLE)

    assert (root / "README.md").exists()
    assert state.branch == branch_name(_TASK_ID, _TASK_TITLE)


async def test_cleanup_is_idempotent_and_tolerates_an_already_removed_worktree(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)

    await builder.cleanup(_TASK_ID, state)
    await builder.cleanup(_TASK_ID, state)

    assert not task_root(project_root, _TASK_ID).exists()
    assert state.branch not in await _local_branches(SubprocessRunner(), project_root)
    worktrees = await SubprocessRunner().run(
        ["git", "worktree", "list", "--porcelain"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    assert worktrees.stdout.splitlines().count(f"worktree {project_root}") == 1


async def _local_branches(runner: SubprocessRunner, repo_dir: Path) -> list[str]:
    result = await runner.run(
        ["git", "branch", "--format=%(refname:short)"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=repo_dir,
        check=True,
    )
    return result.stdout.splitlines()


async def test_build_recovers_its_owned_branch_without_discarding_committed_work(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    runner = SubprocessRunner()
    (root / "old.txt").write_text("unrelated work\n")
    await commit_all(runner, root, "old task work")
    await Git(runner, command_timeout=GIT_COMMAND_TIMEOUT).worktree_remove(project_root, root)

    state = await builder.build(_TASK_ID, _TASK_TITLE)

    assert state.branch == branch_name(_TASK_ID, _TASK_TITLE)
    assert (root / "old.txt").read_text() == "unrelated work\n"


async def test_build_finishes_tracker_seed_commit_after_an_interrupted_preparation(
    tmp_path: Path,
) -> None:
    runner = SubprocessRunner()
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    tracker = project_root / "tasks.md"
    tracker.write_text("- [ ] task\n")
    await commit_all(runner, project_root, "add tracker")
    await runner.run(
        ["git", "switch", "-c", "old-task"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    (project_root / "tasks.md").write_text("- [x] task\n")
    await commit_all(runner, project_root, "finish old task")
    await runner.run(
        ["git", "switch", "main"],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )

    root = task_root(project_root, _TASK_ID)
    root.parent.mkdir(parents=True)
    branch = branch_name(_TASK_ID, _TASK_TITLE)
    git = Git(runner, command_timeout=GIT_COMMAND_TIMEOUT)
    revision = await git.rev_parse(project_root, "main")
    await git.create_owned_branch(project_root, branch, revision, _TASK_ID)
    await git.worktree_add_existing_branch(project_root, root, branch)
    await git.record_branch_owner(project_root, branch, _TASK_ID, worktree_path=root)
    patch = await git.diff_patch(project_root, "main...old-task", ("tasks.md",))
    await git.apply_patch(root, patch)

    builder = task_root_builder(runner, project_root, RepoConfig(), trackers=("tasks.md",))
    await builder.build(_TASK_ID, _TASK_TITLE, seed_branch="old-task", branch=branch)

    commits = await git.log_oneline(project_root, f"main..{branch}")
    assert (root / "tasks.md").read_text() == "- [x] task\n"
    assert sum("Carry over the tracker changes" in commit for commit in commits) == 1
    assert await git.status_porcelain(root) == []


async def test_build_refuses_an_unowned_branch_even_when_it_is_at_the_base(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    branch = branch_name(_TASK_ID, _TASK_TITLE)
    await SubprocessRunner().run(
        ["git", "branch", branch],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )

    with pytest.raises(TaskBranchCollisionError, match="without ownership evidence"):
        await builder.build(_TASK_ID, _TASK_TITLE)

    assert branch in await _local_branches(SubprocessRunner(), project_root)


async def test_cleanup_keeps_a_root_with_work_when_its_worktree_metadata_is_missing(
    tmp_path: Path,
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    (root / "draft.md").write_text("unsaved\n")
    shutil.rmtree(project_root / ".git" / "worktrees")

    retained = await builder.cleanup(_TASK_ID, state)

    assert retained == root
    assert (root / "draft.md").read_text() == "unsaved\n"


@pytest.mark.parametrize("missing_link", [False, True], ids=["link present", "link missing"])
async def test_cleanup_finishes_a_worktree_removal_that_was_interrupted_midway(
    tmp_path: Path, *, missing_link: bool
) -> None:
    runner = SubprocessRunner()
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    (root / "another.txt").write_text("tracked\n")
    await commit_all(runner, root, "task work")
    await runner.run(
        ["git", "worktree", "lock", "--reason", "shikiru: removal in progress", str(root)],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    (root / "README.md").unlink()
    if missing_link:
        (root / ".git").unlink()
    git = Git(runner, command_timeout=GIT_COMMAND_TIMEOUT)
    assert await git.worktree_exists(project_root, root)

    retained = await builder.cleanup(_TASK_ID, state, integrated=True)

    assert retained is None
    assert not root.exists()
    assert not await git.worktree_exists(project_root, root)
    assert state.branch not in await _local_branches(runner, project_root)


@pytest.mark.parametrize("parent_on_task_branch", [False, True])
async def test_cleanup_keeps_unmarked_worktree_with_missing_git_link(
    tmp_path: Path, *, parent_on_task_branch: bool
) -> None:
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    (root / "draft.md").write_text("unsaved\n")
    (root / ".git").unlink()
    if parent_on_task_branch:
        await SubprocessRunner().run(
            ["git", "switch", "--ignore-other-worktrees", state.branch],
            cwd=project_root,
            timeout=MEDIUM_WAIT_SECONDS,
            check=True,
        )

    retained = await builder.cleanup(_TASK_ID, state, integrated=True)

    assert retained == root
    assert (root / "draft.md").read_text() == "unsaved\n"
    git = Git(SubprocessRunner(), command_timeout=GIT_COMMAND_TIMEOUT)
    assert await git.worktree_exists(project_root, root)
    assert state.branch in await _local_branches(SubprocessRunner(), project_root)


async def test_cleanup_keeps_marked_worktree_when_work_must_be_retained(tmp_path: Path) -> None:
    runner = SubprocessRunner()
    project_root = tmp_path / "project"
    await _init_repo_with_commit(project_root)
    builder = _builder(project_root)
    state = await builder.build(_TASK_ID, _TASK_TITLE)
    root = task_root(project_root, _TASK_ID)
    await runner.run(
        ["git", "worktree", "lock", "--reason", "shikiru: removal in progress", str(root)],
        timeout=MEDIUM_WAIT_SECONDS,
        cwd=project_root,
        check=True,
    )
    (root / ".git").unlink()

    retained = await builder.cleanup(_TASK_ID, state, keep_work=True)

    assert retained == root
    assert (root / "README.md").exists()
    assert state.branch in await _local_branches(runner, project_root)
