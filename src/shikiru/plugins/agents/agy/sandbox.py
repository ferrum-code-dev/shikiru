"""Native sandbox settings that confine an Antigravity CLI session to its task directories."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from shikiru.plugins.agents.agy.options import (
    SANDBOX_FLAG,
    SANDBOX_READ_RULE,
    SANDBOX_SETTING_AGENT_MODE,
    SANDBOX_SETTING_ALLOW,
    SANDBOX_SETTING_ENABLED,
    SANDBOX_SETTING_PERMISSIONS,
    SANDBOX_SETTING_TOOL_PERMISSION,
    SANDBOX_SETTING_WORKSPACE_ACCESS,
    SANDBOX_TOOL_PERMISSION,
    SANDBOX_WRITE_RULE,
    SETTINGS_FLAG,
    SKIP_PERMISSIONS_FLAG,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

_TASK_WORKTREES_DIRNAME = "worktrees"
_PLANS_DIRNAME = "plans"
_LINKED_WORKTREES_DIRNAME = "worktrees"
_GIT_MARKER = ".git"
_GITDIR_PREFIX = "gitdir:"
_AGENT_MODE_OFF = ""
_WORKSPACE_ACCESS_OFF = False
_COMPACT_SEPARATORS = (",", ":")


@dataclass(frozen=True)
class SandboxRoots:
    """The directories a sandboxed session may write, and the ones it may read."""

    writable: tuple[Path, ...]
    readable: tuple[Path, ...]


def turn_roots(cwd: Path, run_dir: Path, add_dirs: Sequence[Path]) -> SandboxRoots:
    """Return the roots of a headless turn that works in `cwd` and reports into `run_dir`."""
    return _roots(cwd, (run_dir, *add_dirs), (_state_dir(run_dir), *_interpreter_prefixes()))


def takeover_roots(run_dir: Path) -> SandboxRoots:
    """Return the roots of an interactive take-over of the task whose run directory is `run_dir`.

    The take-over runs in the task worktree, which lives beside the run directory's state
    directory's `worktrees/` entry for the same task (see `shikiru.paths.task_root`).
    """
    state = _state_dir(run_dir)
    worktree = state / _TASK_WORKTREES_DIRNAME / run_dir.name
    return _roots(
        worktree,
        (run_dir, state / _PLANS_DIRNAME),
        (state, *_interpreter_prefixes()),
    )


def helper_roots(cwd: Path) -> SandboxRoots:
    """Return the roots of a one-shot Helper call, which may write only inside `cwd`."""
    return _roots(cwd, (), _interpreter_prefixes())


def sandboxed_args(args: Sequence[str], roots: SandboxRoots) -> tuple[str, ...]:
    """Return `args` for a sandboxed session: no permission bypass, and the sandbox settings.

    The bypass would auto-approve commands outside the sandbox, and a second settings value
    would contradict the sandbox settings, so both are dropped from `args`; other arguments stay.
    """
    return (SANDBOX_FLAG, SETTINGS_FLAG, sandbox_settings(roots), *_without_session_settings(args))


def sandbox_settings(roots: SandboxRoots) -> str:
    """Return the `--settings` JSON that confines the session to `roots`."""
    rules = [
        *(SANDBOX_WRITE_RULE.format(path=path) for path in roots.writable),
        *(SANDBOX_READ_RULE.format(path=path) for path in roots.readable),
    ]
    settings = {
        SANDBOX_SETTING_AGENT_MODE: _AGENT_MODE_OFF,
        SANDBOX_SETTING_ENABLED: True,
        SANDBOX_SETTING_TOOL_PERMISSION: SANDBOX_TOOL_PERMISSION,
        SANDBOX_SETTING_WORKSPACE_ACCESS: _WORKSPACE_ACCESS_OFF,
        SANDBOX_SETTING_PERMISSIONS: {SANDBOX_SETTING_ALLOW: rules},
    }
    return json.dumps(settings, separators=_COMPACT_SEPARATORS)


def git_metadata_dir(worktree: Path) -> Path | None:
    """Return the repository's shared Git directory for `worktree`, or `None` outside a repository.

    A linked worktree's `.git` file names `<common>/worktrees/<name>`; its commits write into
    `<common>`, so that shared directory is what the sandbox keeps writable.
    """
    marker = worktree / _GIT_MARKER
    if marker.is_dir():
        return marker.resolve()
    if not marker.is_file():
        return None
    for line in marker.read_text(encoding="utf-8").splitlines():
        if line.startswith(_GITDIR_PREFIX):
            gitdir = (worktree / line.removeprefix(_GITDIR_PREFIX).strip()).resolve()
            if gitdir.parent.name == _LINKED_WORKTREES_DIRNAME:
                return gitdir.parent.parent
            return gitdir
    return None


def _roots(worktree: Path, writable: Sequence[Path], readable: Sequence[Path]) -> SandboxRoots:
    git_dir = git_metadata_dir(worktree)
    writes = [worktree, *writable] if git_dir is None else [worktree, *writable, git_dir]
    return SandboxRoots(writable=_unique(writes), readable=_unique(readable))


def _state_dir(run_dir: Path) -> Path:
    return run_dir.parent.parent


def _interpreter_prefixes() -> tuple[Path, ...]:
    return (Path(sys.prefix), Path(sys.base_prefix))


def _unique(paths: Sequence[Path]) -> tuple[Path, ...]:
    resolved = (path.resolve() for path in paths)
    return tuple(dict.fromkeys(resolved))


def _without_session_settings(args: Sequence[str]) -> list[str]:
    kept: list[str] = []
    settings_value_next = False
    for argument in args:
        if settings_value_next:
            settings_value_next = False
        elif argument == SKIP_PERMISSIONS_FLAG:
            continue
        elif argument == SETTINGS_FLAG:
            settings_value_next = True
        elif not argument.startswith(f"{SETTINGS_FLAG}="):
            kept.append(argument)
    return kept
