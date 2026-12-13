"""Which Git directory an Antigravity CLI sandbox must keep writable for a worktree."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from shikiru.plugins.agents.agy.sandbox import git_metadata_dir

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _plain_repository(root: Path) -> Path:
    (root / ".git").mkdir(parents=True)
    return root


def _linked_worktree(root: Path) -> Path:
    shared = root / "main" / ".git"
    (shared / "worktrees" / "T-1").mkdir(parents=True)
    worktree = root / "linked"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {shared / 'worktrees' / 'T-1'}\n", encoding="utf-8")
    return worktree


def _no_repository(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    return root


@pytest.mark.parametrize(
    ("build", "shared_suffix"),
    [
        (_plain_repository, ".git"),
        (_linked_worktree, "main/.git"),
        (_no_repository, None),
    ],
    ids=["plain-repository", "linked-worktree-shares-the-common-dir", "outside-any-repository"],
)
def test_git_metadata_dir_names_the_directory_commits_write_into(
    tmp_path: Path, build: Callable[[Path], Path], shared_suffix: str | None
) -> None:
    worktree = build(tmp_path / "case")

    found = git_metadata_dir(worktree)

    if shared_suffix is None:
        assert found is None
    else:
        assert found == (tmp_path / "case" / shared_suffix).resolve()
