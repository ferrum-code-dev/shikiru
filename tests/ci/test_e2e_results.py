from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest

from shikiru.process import SubprocessRunner
from tests.support.clock import FakeClock
from tests.support.e2e_attempts import AttemptRecord
from tests.support.e2e_provenance import source_state
from tests.support.git_repo import commit_all, init_repo

if TYPE_CHECKING:
    from types import ModuleType

pytestmark = pytest.mark.ci_scripts

_START = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
_RUN_DURATION = timedelta(minutes=25)
_SCENARIO = "tests/e2e/test_real_agents.py::test_e1"


def _e2e_plugin() -> ModuleType:
    path = Path(__file__).parents[1] / "e2e" / "conftest.py"
    spec = importlib.util.spec_from_file_location("shikiru_e2e_conftest", path)
    if spec is None or spec.loader is None:
        message = f"could not load E2E pytest hooks from {path}"
        raise AssertionError(message)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _RealE2EItem:
    nodeid = _SCENARIO

    def get_closest_marker(self, name: str) -> object:
        return object() if name == "real_e2e" else None


def test_session_without_real_e2e_run_preserves_existing_results(tmp_path: Path) -> None:
    plugin = _e2e_plugin()
    plugin_state = cast("Any", plugin)
    plugin_state.RESULTS_DIRECTORY = tmp_path
    plugin_state.CLOCK = FakeClock(_START)
    result_path = tmp_path / f"{plugin.RESULTS_LATEST_NAME}{plugin.RESULTS_FILENAME_SUFFIX}"
    original = '{"scenarios":[{"scenario":"live run"}]}\n'
    result_path.write_text(original)

    session = SimpleNamespace(config=SimpleNamespace())
    plugin.pytest_sessionfinish(cast("Any", session), 0)

    assert result_path.read_text() == original


def _run_invocation(plugin: ModuleType, clock: FakeClock, attempts: list[AttemptRecord]) -> None:
    plugin.pytest_collection_modifyitems(SimpleNamespace(), [_RealE2EItem()])
    for attempt in attempts:
        plugin.record_attempt(_SCENARIO, attempt)
    status = attempts[-1].status == "passed"
    report = SimpleNamespace(
        nodeid=_SCENARIO,
        when="call",
        passed=status,
        failed=not status,
        skipped=False,
        duration=sum(attempt.duration_seconds for attempt in attempts),
    )
    plugin.pytest_runtest_logreport(report)
    clock.advance(_RUN_DURATION.total_seconds())
    plugin.pytest_sessionfinish(cast("Any", SimpleNamespace(config=SimpleNamespace())), 0)


def test_every_attempt_is_recorded_and_a_later_invocation_never_overwrites_an_earlier_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHIKIRU_E2E", "1")
    plugin = _e2e_plugin()
    clock = FakeClock(_START)
    plugin_state = cast("Any", plugin)
    plugin_state.RESULTS_DIRECTORY = tmp_path
    plugin_state.CLOCK = clock
    failed = AttemptRecord(
        0, "failed", "AssertionError", "agent-wrote-checkout", 0.25, 90.0, "d.txt"
    )
    passed = AttemptRecord(1, "passed", None, None, 0.5, 60.0, None)
    later = AttemptRecord(0, "failed", "AssertionError", None, None, 30.0, "diag.txt")

    _run_invocation(plugin, clock, [failed, passed])
    clock.advance(3600)
    _run_invocation(plugin, clock, [later])

    files = sorted(path.name for path in tmp_path.glob("*.json"))
    assert files == ["20300102T030405Z.json", "20300102T042905Z.json", "latest.json"]
    latest = json.loads((tmp_path / "latest.json").read_text())
    assert latest["schema_version"] == 5
    assert latest["real_agent_ladders"] == {
        role: list(ladder) for role, ladder in plugin.REAL_ROLE_LADDERS.items()
    }
    (first,) = json.loads((tmp_path / "20300102T030405Z.json").read_text())["scenarios"]
    assert [attempt["status"] for attempt in first["attempts"]] == ["failed", "passed"]
    assert first["attempts"][0]["failure_class"] == "AssertionError"
    assert first["cost"] == 0.75
    assert first["duration_seconds"] == 150.0
    assert json.loads((tmp_path / "latest.json").read_text())["scenarios"][0]["status"] == "failed"


def test_source_state_reports_uncommitted_changes(tmp_path: Path) -> None:
    async def scenario() -> tuple[dict[str, object], dict[str, object]]:
        runner = SubprocessRunner()
        await init_repo(runner, tmp_path)
        (tmp_path / "tracked.txt").write_text("one\n")
        await commit_all(runner, tmp_path, "initial")
        clean = await source_state(tmp_path)
        (tmp_path / "tracked.txt").write_text("two\n")
        return clean, await source_state(tmp_path)

    clean, dirty = asyncio.run(scenario())

    assert clean["source_dirty"] is False
    assert dirty["source_dirty"] is True
    assert clean["source_commit"] == dirty["source_commit"]
