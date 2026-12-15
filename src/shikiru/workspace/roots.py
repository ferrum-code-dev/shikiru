"""Task roots: one worktree of the project repository per task, and cleanup."""

from __future__ import annotations

import logging
import re
import shutil
from typing import TYPE_CHECKING

from shikiru.domain.tasks import RepoState
from shikiru.errors import TaskBranchCollisionError
from shikiru.paths import EXCLUDE_LINE, run_dir, task_root
from shikiru.private import make_private_dir

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from shikiru.config.settings import RepoConfig
    from shikiru.domain.tasks import Task
    from shikiru.workspace.base_refs import BaseRefs
    from shikiru.workspace.caches import CacheCloner
    from shikiru.workspace.git import Git

BRANCH_PREFIX = "shikiru/"
SEED_COMMIT_MESSAGE = "Carry over the tracker changes of the superseded task"
__all__ = ["EXCLUDE_LINE", "TaskRootBuilder", "branch_name", "run_dir", "slugify", "task_root"]

_SLUG_MAX_LENGTH = 40
_NON_ALPHANUMERIC = re.compile(r"[^a-z0-9]+")
GIT_LINK_NAME = ".git"
PROJECT_LINK_NAME = "project"
_STATUS_SEPARATOR = " "
_LOG_SUMMARY_FIELD_INDEX = 2
_LOGGER = logging.getLogger(__name__)


def slugify(title: str) -> str:
    """Turn `title` into a stable, filesystem-safe branch slug.

    Lowercases, replaces every run of non-alphanumeric characters with a single `-`, trims
    leading and trailing `-`, and caps the result at `_SLUG_MAX_LENGTH` characters.
    """
    collapsed = _NON_ALPHANUMERIC.sub("-", title.lower()).strip("-")
    return collapsed[:_SLUG_MAX_LENGTH].strip("-")


def branch_name(task_id: str, title: str) -> str:
    """Build the deterministic task branch name `shikiru/T-n-<slug>`."""
    return f"{BRANCH_PREFIX}{task_id}-{slugify(title)}"


class TaskRootBuilder:
    """Builds and tears down `.shikiru/worktrees/T-n/` for a task."""

    def __init__(
        self,
        git: Git,
        project_root: Path,
        repo: RepoConfig,
        cache_cloner: CacheCloner,
        base_refs: BaseRefs,
        *,
        trackers: Sequence[str],
        check_remote_branches: bool = False,
    ) -> None:
        """Build task roots starting from the ref `base_refs` picks, cloning configured caches."""
        self._git = git
        self._project_root = project_root
        self._repo = repo
        self._trackers = trackers
        self._cache_cloner = cache_cloner
        self._base_refs = base_refs
        self._check_remote_branches = check_remote_branches
        self._warned_cow_unsupported = False

    async def build(
        self,
        task_id: str,
        title: str,
        *,
        seed_branch: str | None = None,
        branch: str | None = None,
        branch_owned: bool = False,
    ) -> RepoState:
        """Build (or reuse) `task_id`'s task root: one worktree of the project repository.

        A new root of a replacement task gets, as its first commit, the tracker changes of
        `seed_branch` (the superseded task's branch) and nothing else of it.

        Idempotent: calling this again with the same arguments creates nothing twice, whether
        the branch, the worktree or both already exist.
        """
        root = task_root(self._project_root, task_id)
        make_private_dir(root.parent)
        selected_branch = branch if branch is not None else branch_name(task_id, title)
        project = self._project_root
        repo = self._repo
        await self._git.validate_branch_name(project, selected_branch)
        base = repo.base if repo.base is not None else await self._git.current_branch(project)
        base_ref = await self._base_refs.resolve(base)
        await self._git.append_to_exclude(project, EXCLUDE_LINE)
        await self._prepare_worktree(
            task_id,
            root,
            selected_branch,
            base_ref,
            branch_owned=branch_owned,
            seed_branch=seed_branch,
        )
        base_sha = await self._git.merge_base(project, selected_branch, base_ref)
        if repo.caches:
            clone_result = await self._cache_cloner.clone(
                project, root, repo.caches, await self._git.ignored_paths(project)
            )
            if clone_result.warning is not None and not self._warned_cow_unsupported:
                _LOGGER.warning("%s", clone_result.warning)
                self._warned_cow_unsupported = True
        return RepoState(base=base, base_ref=base_ref, base_sha=base_sha, branch=selected_branch)

    async def _prepare_worktree(
        self,
        task_id: str,
        root: Path,
        branch: str,
        base_ref: str,
        *,
        branch_owned: bool,
        seed_branch: str | None,
    ) -> None:
        project = self._project_root
        owner = await self._git.branch_owner(project, branch)
        if owner is not None and owner != task_id:
            message = f"branch {branch} is owned by task {owner}; inspect it before retrying"
            raise TaskBranchCollisionError(message)
        worktree_exists = await self._git.worktree_exists(project, root)
        if worktree_exists:
            await self._verify_existing_worktree(
                task_id, root, branch, owner=owner, branch_owned=branch_owned
            )
            await self._git.record_branch_owner(project, branch, task_id, worktree_path=root)
            if seed_branch is not None:
                await self._seed_trackers(root, branch, base_ref, seed_branch)
            return
        if root.exists() and (root.is_symlink() or not root.is_dir() or any(root.iterdir())):
            message = f"task root {root} exists without a registered worktree; inspect it first"
            raise TaskBranchCollisionError(message)
        if await self._git.branch_exists(project, branch):
            await self._attach_owned_branch(
                task_id,
                root,
                branch,
                owner=owner,
                base_ref=base_ref,
                seed_branch=seed_branch,
            )
            return
        if owner is not None:
            message = f"branch {branch} has an ownership marker but no ref; inspect the Git state"
            raise TaskBranchCollisionError(message)
        if branch_owned:
            message = f"task {task_id} owns branch {branch}, but its ref is missing"
            raise TaskBranchCollisionError(message)
        await self._create_branch(task_id, root, branch, base_ref, seed_branch)

    async def _verify_existing_worktree(
        self,
        task_id: str,
        root: Path,
        branch: str,
        *,
        owner: str | None,
        branch_owned: bool,
    ) -> None:
        actual_branch = await self._git.head_branch(root)
        if (
            actual_branch != branch
            or (owner is not None and owner != task_id)
            or (owner is None and not branch_owned)
        ):
            message = (
                f"worktree {root} cannot be matched safely to reserved branch {branch}; "
                "inspect its Git state before retrying"
            )
            raise TaskBranchCollisionError(message)

    async def _attach_owned_branch(
        self,
        task_id: str,
        root: Path,
        branch: str,
        *,
        owner: str | None,
        base_ref: str,
        seed_branch: str | None,
    ) -> None:
        if owner != task_id:
            message = (
                f"branch {branch} already exists without ownership evidence for {task_id}; "
                "inspect it before retrying"
            )
            raise TaskBranchCollisionError(message)
        if self._check_remote_branches:
            await self._require_remote_branch_free(branch)
        checkouts = await self._git.branch_checkouts(self._project_root, branch)
        registered_root = root.resolve()
        if any(checkout != registered_root for checkout in checkouts):
            message = f"branch {branch} is checked out in another worktree; inspect it first"
            raise TaskBranchCollisionError(message)
        await self._git.worktree_add_existing_branch(self._project_root, root, branch)
        await self._git.record_branch_owner(self._project_root, branch, task_id, worktree_path=root)
        if seed_branch is not None:
            await self._seed_trackers(root, branch, base_ref, seed_branch)

    async def _create_branch(
        self,
        task_id: str,
        root: Path,
        branch: str,
        base_ref: str,
        seed_branch: str | None,
    ) -> None:
        conflicts = await self._git.local_branch_conflicts(self._project_root, branch)
        if conflicts:
            message = (
                f"branch {branch} conflicts with local ref(s) {', '.join(conflicts)}; "
                "choose another template or inspect the refs"
            )
            raise TaskBranchCollisionError(message)
        if self._check_remote_branches:
            await self._require_remote_branch_free(branch)
        revision = await self._git.rev_parse(self._project_root, base_ref)
        await self._git.create_owned_branch(self._project_root, branch, revision, task_id)
        await self._git.worktree_add_existing_branch(self._project_root, root, branch)
        await self._git.record_branch_owner(self._project_root, branch, task_id, worktree_path=root)
        if seed_branch is not None:
            await self._seed_trackers(root, branch, base_ref, seed_branch)

    async def _require_remote_branch_free(self, branch: str) -> None:
        conflicts = await self._git.remote_branch_conflicts(
            self._project_root, self._repo.remote, branch
        )
        if conflicts:
            message = (
                f"branch {branch} conflicts with remote ref(s) {', '.join(conflicts)}; "
                "choose another template or inspect the remote refs"
            )
            raise TaskBranchCollisionError(message)

    async def verify_existing_task(self, task: Task) -> None:
        """Verify a persisted task checkout against its recorded branch and ownership."""
        if task.repo is None:
            return
        if task.reserved_branch is not None and task.reserved_branch != task.repo.branch:
            message = (
                f"task {task.id} records branch {task.repo.branch} but reserved "
                f"{task.reserved_branch}; inspect its saved state"
            )
            raise TaskBranchCollisionError(message)
        root = task_root(self._project_root, task.id)
        if not await self._git.worktree_exists(self._project_root, root):
            message = (
                f"task {task.id} records branch {task.repo.branch} but its worktree is not "
                "registered; inspect its Git state before resuming"
            )
            raise TaskBranchCollisionError(message)
        owner = await self._git.branch_owner(self._project_root, task.repo.branch)
        await self._verify_existing_worktree(
            task.id,
            root,
            task.repo.branch,
            owner=owner,
            branch_owned=task.branch_owned,
        )
        await self._git.record_branch_owner(
            self._project_root, task.repo.branch, task.id, worktree_path=root
        )

    async def _seed_trackers(
        self, root: Path, branch: str, base_ref: str, seed_branch: str
    ) -> None:
        project = self._project_root
        if not self._trackers or not await self._git.branch_exists(project, seed_branch):
            return
        tracker_base = await self._git.merge_base(project, branch, base_ref)
        commits = await self._git.log_oneline(project, f"{tracker_base}..{branch}")
        if any(
            line.partition(_STATUS_SEPARATOR)[_LOG_SUMMARY_FIELD_INDEX] == SEED_COMMIT_MESSAGE
            for line in commits
        ):
            return
        patch = await self._git.diff_patch(
            project, f"{tracker_base}...{seed_branch}", self._trackers
        )
        status = await self._git.status_porcelain(root)
        if status:
            staged_only = all(
                line[0] != _STATUS_SEPARATOR and line[1] == _STATUS_SEPARATOR for line in status
            )
            if patch and staged_only:
                await self._git.commit(root, SEED_COMMIT_MESSAGE)
                return
            message = (
                f"task branch {branch} has work while tracker changes are incomplete; "
                "inspect it before retrying"
            )
            raise TaskBranchCollisionError(message)
        if not patch:
            return
        await self._git.apply_patch(root, patch)
        await self._git.commit(root, SEED_COMMIT_MESSAGE)

    async def _holds_unintegrated_work(self, root: Path, repo: RepoState) -> bool:
        if await self._git.worktree_removal_pending(self._project_root, root):
            return False
        if not (root / GIT_LINK_NAME).is_file():
            return True
        if await self._git.head_branch(root) != repo.branch:
            return True
        return bool(await self._git.status_porcelain(root))

    async def _cleanup_branch(self, task_id: str, repo: RepoState, integrated: bool) -> None:
        project = self._project_root
        if not await self._git.branch_exists(project, repo.branch):
            await self._git.remove_branch_owner(project, repo.branch, task_id)
            return
        owner = await self._git.branch_owner(project, repo.branch)
        if owner != task_id:
            message = (
                f"task {task_id} cannot clean branch {repo.branch}; current ownership is ambiguous"
            )
            raise TaskBranchCollisionError(message)
        if not integrated and not await self._git.merge_base_is_ancestor(
            project, repo.branch, repo.base
        ):
            return
        await self._git.delete_branch(project, repo.branch)
        await self._git.remove_branch_owner(project, repo.branch, task_id)

    async def cleanup(
        self,
        task_id: str,
        repo: RepoState | None,
        *,
        integrated: bool = False,
        keep_work: bool = False,
        branch_owned: bool = False,
    ) -> Path | None:
        """Remove the task's worktree, its merged branch, and last its task root.

        The branch is merged when it is an ancestor of the local base or when the caller says
        the task is `integrated` (a pull request merged on the remote leaves the local base
        behind, and a squash leaves the branch out of its history). Idempotent and tolerant of
        a worktree already removed. Never deletes an unmerged branch, never follows a symlink
        out of the task root, and never erases unintegrated work: a worktree whose `HEAD` is off
        the task branch, one with tracked or untracked changes (git-ignored files excepted) and
        its branch stay, and so does a root that holds anything but the git link once its
        worktree metadata is gone (git cannot tell what is uncommitted there); the kept task
        root is returned. With `keep_work` the caller knows the branch holds commits that are
        nowhere else: its worktree and branch stay. A removal that began (it passed those checks)
        and was interrupted by a failure or timeout leaves a half-deleted worktree that the next
        cleanup removes without taking the deletions for uncommitted work.
        """
        project = self._project_root
        root = task_root(project, task_id)
        if repo is None and await self._git.worktree_exists(project, root):
            return root
        if repo is not None:
            if await self._git.worktree_exists(project, root):
                if keep_work or await self._holds_unintegrated_work(root, repo):
                    return root
                owner = await self._git.branch_owner(project, repo.branch)
                removal_pending = await self._git.worktree_removal_pending(project, root)
                if not (removal_pending and owner == task_id):
                    await self._verify_existing_worktree(
                        task_id,
                        root,
                        repo.branch,
                        owner=owner,
                        branch_owned=branch_owned,
                    )
                await self._git.record_branch_owner(
                    project, repo.branch, task_id, worktree_path=root
                )
                await self._git.worktree_remove(project, root)
            await self._cleanup_branch(task_id, repo, integrated)
        if root.exists():
            if repo is None and any(
                entry.name != PROJECT_LINK_NAME
                or not entry.is_symlink()
                or entry.resolve() != project.resolve()
                for entry in root.iterdir()
            ):
                return root
            if repo is not None and any(entry.name != GIT_LINK_NAME for entry in root.iterdir()):
                return root
            shutil.rmtree(root)
        return None
