"""Registers shared fixtures from `tests/support`."""

from __future__ import annotations

import asyncio
import functools
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from shikiru.process import SubprocessRunner
from shikiru.store.database import TEST_STATE_ROOTS_ENV_VAR
from tests.support import config as project_config
from tests.support.e2e_root import E2E_PROJECTS_PARENT
from tests.support.fake_cli_environment import is_fake_cli_variable
from tests.support.shards import SHARD_OPTION, Shard, parse_shard, recorded_weights
from tests.support.spawn_hook import spawn_hook
from tests.support.waiting import SHORT_WAIT_SECONDS, scaled
from tests.support.xdist_workers import CPUS_PER_WORKER_ENV, worker_count

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_TMUX_DIR_PARENT = "/tmp"  # noqa: S108
_TMUX_DEFAULT_SOCKET = "default"
_PYTEST_TIMEOUT_MARKER = "timeout"

pytest_plugins = [
    "tests.support.tmux",
    "tests.support.store",
    "tests.support.engine",
    "tests.support.github",
    "tests.support.process_tree",
    "tests.support.project_dir",
]


def pytest_xdist_auto_num_workers(config: pytest.Config) -> int:
    """Resolve `-n auto` to half the CPUs, or to the divisor in `SHIKIRU_TEST_CPUS_PER_WORKER`."""
    del config
    cpus = os.process_cpu_count()
    if cpus is None:
        message = "os.process_cpu_count() could not determine the CPU count for -n auto"
        raise RuntimeError(message)
    return worker_count(cpus, os.environ.get(CPUS_PER_WORKER_ENV))


def pytest_addoption(parser: pytest.Parser) -> None:
    """Register `--shard INDEX/COUNT`, which runs one of COUNT disjoint parts of the suite."""
    parser.addoption(SHARD_OPTION, type=parse_shard, help="run one part, as INDEX/COUNT")


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Skip each test file that another shard runs, so this run never imports it."""
    shard = config.getoption(SHARD_OPTION)
    if shard is None or not collection_path.is_relative_to(config.rootpath):
        return None
    name = collection_path.relative_to(config.rootpath).as_posix()
    if name in _suite_file_weights(config.rootpath) and name not in _own_files(
        config.rootpath, shard
    ):
        return True
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Scale each pytest-timeout limit by the test time scale."""
    configured = _configured_timeout(config)
    for item in items:
        marker = item.get_closest_marker(_PYTEST_TIMEOUT_MARKER)
        limit = configured if marker is None else float(marker.args[0])
        if limit is None:
            continue
        item.own_markers = [own for own in item.own_markers if own.name != _PYTEST_TIMEOUT_MARKER]
        item.add_marker(pytest.mark.timeout(scaled(limit)))


@functools.cache
def _own_files(root: Path, shard: Shard) -> frozenset[str]:
    return shard.select(_suite_file_weights(root))


@functools.cache
def _suite_file_weights(root: Path) -> dict[str, int]:
    return recorded_weights(root)


def _configured_timeout(config: pytest.Config) -> float | None:
    option = config.getoption(_PYTEST_TIMEOUT_MARKER)
    text = config.getini(_PYTEST_TIMEOUT_MARKER) if option is None else option
    seconds = float(text or 0)
    return seconds if seconds > 0 else None


@pytest.fixture(autouse=True)
def clear_fake_cli_environment(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    inherited = {name: value for name, value in os.environ.items() if is_fake_cli_variable(name)}
    for name in inherited:
        del os.environ[name]
    try:
        yield
    finally:
        monkeypatch.undo()
        for name in tuple(os.environ):
            if is_fake_cli_variable(name):
                del os.environ[name]
        os.environ.update(inherited)


_DEFAULT_LOCAL_ZONE = "UTC"


@pytest.fixture(autouse=True)
def local_timezone(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    """Pin the process's local zone to UTC; the yielded callable switches it for one test."""

    def use(zone: str) -> None:
        monkeypatch.setenv("TZ", zone)
        time.tzset()

    use(_DEFAULT_LOCAL_ZONE)
    yield use
    monkeypatch.undo()
    time.tzset()


@pytest.fixture
def colour_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep Textual from monochrome-filtering renders in tests that assert rendered colours."""
    monkeypatch.delenv("NO_COLOR", raising=False)


@pytest.fixture
def claude_only_project(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make `write_minimal_project` drop the Codex agent so no Codex limits are read."""
    config = project_config.MINIMAL_PROJECT_CONFIG.replace("\n[agents.codex]\n", "\n").replace(
        'agent = "codex", model = "sol"', 'agent = "claude", model = "opus"'
    )
    monkeypatch.setattr(project_config, "MINIMAL_PROJECT_CONFIG", config)


@pytest.fixture(autouse=True, scope="session")
def state_databases_confined(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Let state databases open only under the test run's temporary directory or e2e parent.

    The limit is an environment variable, so the processes the tests spawn keep it too.
    """
    roots = (tmp_path_factory.getbasetemp(), E2E_PROJECTS_PARENT)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(TEST_STATE_ROOTS_ENV_VAR, os.pathsep.join(str(root) for root in roots))
        yield


@pytest.fixture(autouse=True, scope="session")
def spawn_instrumentation() -> Iterator[None]:
    """Delay and count the test process's spawns when the `SHIKIRU_TEST_SPAWN_*` variables ask."""
    with spawn_hook(os.environ):
        yield


@pytest.fixture(autouse=True, scope="session")
def private_tmux_directory() -> Iterator[Path]:
    """Keep every tmux the tests reach off the user's default socket; fail if one starts there."""
    directory = Path(tempfile.mkdtemp(prefix="shk-tmux-", dir=_TMUX_DIR_PARENT))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TMUX_TMPDIR", str(directory))
        for name in ("TMUX", "TMUX_PANE"):
            patch.delenv(name, raising=False)
        yield directory
        leaked = list(directory.glob(f"tmux-*/{_TMUX_DEFAULT_SOCKET}"))
        if leaked:
            asyncio.run(
                SubprocessRunner().run(
                    ["tmux", "kill-server"], timeout=SHORT_WAIT_SECONDS, check=False
                )
            )
        shutil.rmtree(directory, ignore_errors=True)
    if leaked:
        message = "a test started a tmux server on the default socket"
        raise RuntimeError(message)
