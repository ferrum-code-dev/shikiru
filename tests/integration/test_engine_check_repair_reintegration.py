"""Check repair rounds against fake GitHub, real Git and fake agents."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from shikiru.domain.tasks import EscalationReason, Mode, Role, Status
from shikiru.store.escalations import fetch_open_escalations
from tests.support.check_repair import FAIL, UNIT_PASS, push_external_fix, start_failed_round
from tests.support.clock import FakeClock
from tests.support.engine import set_role_script
from tests.support.fake_gh import URL_PREFIX
from tests.support.feedback_rounds import (
    BASE_FILE,
    WAIT_SECONDS,
    FeedbackPull,
    decision,
    feedback_analysis,
    git,
    open_pull,
    verdict,
)
from tests.support.flow import build_flow_task, flow_settings, init_project_repo
from tests.support.git_repo import COMMIT_IDENTITY_ARGS
from tests.support.github import add_bare_remote
from tests.support.waiting import wait_until

if TYPE_CHECKING:
    from tests.support.engine import EngineEnv
    from tests.support.github import FakeGitHub
    from tests.support.tmux import TmuxServer


@pytest.fixture
async def engine_env(in_process_undecorated_engine_env: EngineEnv) -> EngineEnv:
    """Skip tmux decoration: these tests assert engine state, not pane titles."""
    return in_process_undecorated_engine_env


async def _published_then_conflicting(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Any, str, str]:
    """Publish a check repair, then make its pull request conflict with its base."""
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}, {"kind": "accept"}])
    original = await start_failed_round(pull, fake_github, [FAIL])
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    published = await pull.remote_branch()
    assert published != original
    fake_github.set_fields(
        1, headRefOid=published, mergeable="CONFLICTING", statusCheckRollup=[UNIT_PASS]
    )
    await pull.until(pull.flow.done)
    assert engine_env.tasks.require(pull.task.id).status is Status.QUEUED
    return pull, original, published


async def _move_base(engine_env: EngineEnv, pull: Any, content: str) -> None:
    assert pull.task.repo is not None
    root = engine_env.project_root
    (root / BASE_FILE).write_text(content)
    await git(root, "add", BASE_FILE)
    await git(root, *COMMIT_IDENTITY_ARGS, "commit", "-m", "base moved")
    await git(root, "push", pull.settings.repo.remote, pull.task.repo.base)


async def _reintegrate(pull: Any, fake_github: FakeGitHub) -> str:
    """Re-integrate the task after its base moved, and return the head it pushed."""
    fake_github.set_fields(1, mergeable="MERGEABLE")
    await pull.dispatch()
    await pull.until(pull.waiting)
    return await pull.remote_branch()


async def _reintegrate_after_repair(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> tuple[Any, str, str, str]:
    pull, original, published = await _published_then_conflicting(
        engine_env, fake_github, tmux_server, tmp_path_factory
    )
    await _move_base(engine_env, pull, "base moved\n")
    reintegrated = await _reintegrate(pull, fake_github)
    assert reintegrated not in (original, published)
    return pull, original, published, reintegrated


async def test_reintegration_push_is_the_accepted_head_for_later_check_repair(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull, original, published, reintegrated = await _reintegrate_after_repair(
        engine_env, fake_github, tmux_server, tmp_path_factory
    )
    fake_github.set_fields(1, headRefOid=published, statusCheckRollup=[UNIT_PASS])
    await pull.poll_again()
    await pull.restart()
    await pull.poll_again()
    assert not pull.escalated()

    fake_github.set_fields(1, headRefOid=reintegrated, statusCheckRollup=[FAIL])
    await pull.until(pull.flow.done)
    assert not pull.escalated(), _latest_escalation_packet(engine_env)
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    rounds = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert [round_.snapshot.head_sha for round_ in rounds] == [original, reintegrated]
    await pull.stop()


async def test_second_reintegration_waits_while_github_still_reports_the_previous_push(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull, original, _ = await _published_then_conflicting(
        engine_env, fake_github, tmux_server, tmp_path_factory
    )
    await _move_base(engine_env, pull, "base moved\n")
    first = await _reintegrate(pull, fake_github)
    fake_github.set_fields(
        1, headRefOid=first, mergeable="CONFLICTING", statusCheckRollup=[UNIT_PASS]
    )
    await pull.until(pull.flow.done)
    assert engine_env.tasks.require(pull.task.id).status is Status.QUEUED

    await _move_base(engine_env, pull, "base moved twice\n")
    second = await _reintegrate(pull, fake_github)
    assert second not in (first, original)
    fake_github.set_fields(1, headRefOid=first, statusCheckRollup=[UNIT_PASS])
    await pull.poll_again()
    await pull.poll_again()
    assert not pull.escalated()

    fake_github.set_fields(1, headRefOid=second, statusCheckRollup=[FAIL])
    await pull.until(pull.flow.done)
    assert not pull.escalated(), _latest_escalation_packet(engine_env)
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    rounds = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert [round_.snapshot.head_sha for round_ in rounds] == [original, second]
    await pull.stop()


async def test_stop_between_push_and_pr_opened_recovers_on_the_pushed_head(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull, original, published = await _published_then_conflicting(
        engine_env, fake_github, tmux_server, tmp_path_factory
    )
    await _move_base(engine_env, pull, "base moved\n")
    engine_env.connection.execute(
        "CREATE TRIGGER stop_before_pr_opened BEFORE INSERT ON events "
        "WHEN NEW.kind = 'pr_opened' BEGIN SELECT RAISE(ABORT, 'engine stopped'); END"
    )
    fake_github.set_fields(1, mergeable="MERGEABLE")
    await pull.dispatch()
    await pull.until(pull.flow.done)
    engine_env.connection.execute("DROP TRIGGER stop_before_pr_opened")
    pushed = await pull.remote_branch()
    assert pushed not in (original, published)

    pull.retry(fetch_open_escalations(engine_env.connection)[-1].reason)
    await pull.until(pull.waiting)
    assert await pull.remote_branch() == pushed
    fake_github.set_fields(1, headRefOid=pushed, statusCheckRollup=[FAIL])
    await pull.until(pull.flow.done)
    assert not pull.escalated(), _latest_escalation_packet(engine_env)
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    rounds = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert [round_.snapshot.head_sha for round_ in rounds] == [original, pushed]
    await pull.stop()


async def test_task_stuck_before_the_fix_recovers_on_retry(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull, original, _, reintegrated = await _reintegrate_after_repair(
        engine_env, fake_github, tmux_server, tmp_path_factory
    )
    fake_github.set_fields(1, headRefOid=reintegrated, statusCheckRollup=None)
    await pull.until(pull.escalated)
    engine_env.connection.execute("DELETE FROM pull_request_heads WHERE sha = ?", (reintegrated,))
    fake_github.set_fields(1, headRefOid=reintegrated, statusCheckRollup=[FAIL])
    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await pull.until(pull.flow.done)
    assert not pull.escalated(), _latest_escalation_packet(engine_env)
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    rounds = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert [round_.snapshot.head_sha for round_ in rounds] == [original, reintegrated]
    await pull.stop()


async def test_head_not_pushed_by_shikiru_after_reintegration_is_queued_for_analysis(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull, _, _, reintegrated = await _reintegrate_after_repair(
        engine_env, fake_github, tmux_server, tmp_path_factory
    )
    foreign = await push_external_fix(engine_env, pull)
    assert foreign != reintegrated
    fake_github.set_fields(1, headRefOid=foreign, statusCheckRollup=[FAIL])
    await pull.until(pull.flow.done)
    pending = pull.store.foreign_head(pull.task.id)
    assert pending is not None
    assert pending.foreign_sha == foreign
    assert await pull.remote_branch() == foreign
    await pull.stop()


async def test_initial_push_crash_before_pr_opened_recovers_after_base_moves(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    settings = flow_settings()
    await init_project_repo(engine_env.project_root)
    remote_dir = tmp_path_factory.mktemp("remote") / "origin.git"
    await add_bare_remote(engine_env.project_root, remote_dir, settings.repo.remote)
    task = await build_flow_task(engine_env, mode=Mode.IMPLEMENT)
    engine_env.connection.execute(
        "CREATE TRIGGER stop_before_pr_opened BEFORE INSERT ON events "
        "WHEN NEW.kind = 'pr_opened' BEGIN SELECT RAISE(ABORT, 'engine stopped'); END"
    )
    pull = FeedbackPull(
        engine_env,
        settings,
        fake_github,
        remote_dir,
        task,
        clock=FakeClock(engine_env.clock.now()),
        auto_merge=None,
    )
    await pull.until(pull.flow.done)
    engine_env.connection.execute("DROP TRIGGER stop_before_pr_opened")
    first_pushed = await pull.remote_branch()
    assert first_pushed

    await _move_base(engine_env, pull, "base moved\n")
    pull.retry(fetch_open_escalations(engine_env.connection)[-1].reason)
    await pull.until(pull.waiting)
    rebased = await pull.remote_branch()
    assert rebased != first_pushed
    assert not pull.escalated()
    await pull.stop()


def _latest_escalation_packet(engine_env: EngineEnv) -> str:
    escalation = fetch_open_escalations(engine_env.connection)[-1]
    return (engine_env.project_root / escalation.packet_path).read_text()
