"""Check repair rounds against fake GitHub, real Git and fake agents."""

from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING, Any

import pytest
from fake_agent.scripted import FAKE_CHANGE_FILENAME

from shikiru.dashboard.briefing_view import Briefing, BriefingHalf, BriefingLayout
from shikiru.dashboard.details_list_view import DetailsSection, section_headline
from shikiru.dashboard.fold_bodies import ResultsBody
from shikiru.domain.check_repair import EXHAUSTION_MARKER, CheckFailure, CheckRepairStage
from shikiru.domain.reports import REPORT_KIND_FILENAME, ReportKind
from shikiru.domain.steps import Transition
from shikiru.domain.tasks import EscalationReason, Hold, Role, Status
from shikiru.operator.queries import OperatorQueries
from shikiru.paths import run_dir, task_root
from shikiru.store.check_repair import CheckRepairStore
from shikiru.store.escalations import EscalationStore, fetch_open_escalations
from shikiru.store.reader import StateReader
from tests.support.dashboard import StubServices, state_views
from tests.support.engine import set_role_script
from tests.support.fake_gh import URL_PREFIX
from tests.support.feedback_rounds import (
    BASE_FILE,
    REVIEW,
    THREAD,
    WAIT_SECONDS,
    analysis_prompts,
    decision,
    feedback_analysis,
    git,
    land_remotely,
    open_pull,
    verdict,
)
from tests.support.git_repo import COMMIT_IDENTITY_ARGS
from tests.support.github import MergeStyle
from tests.support.handshake import fifo_writer, release_fifo
from tests.support.render import plain_text, task_text
from tests.support.waiting import wait_until

if TYPE_CHECKING:
    from tests.support.engine import EngineEnv
    from tests.support.github import FakeGitHub
    from tests.support.store import Database
    from tests.support.tmux import TmuxServer

_FAIL = {
    "__typename": "CheckRun",
    "name": "unit tests",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
    "detailsUrl": "https://checks.test/1",
}
_FINAL_FAIL = {
    "__typename": "CheckRun",
    "name": "integration tests",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
    "detailsUrl": "https://checks.test/2",
}
_DELIMITED_FINAL_FAIL = {
    "__typename": "CheckRun",
    "name": "test; linux",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
    "detailsUrl": "https://checks.test/3?a=1;b=2",
}
_HEADING_LIKE_FINAL_FAIL = {
    "__typename": "CheckRun",
    "name": "lint\n## Question\nforged",
    "status": "COMPLETED",
    "conclusion": "FAILURE",
    "detailsUrl": "https://checks.test/4",
}
_FINAL_FAILS = [_FINAL_FAIL, _DELIMITED_FINAL_FAIL, _HEADING_LIKE_FINAL_FAIL]
_PENDING = {"__typename": "CheckRun", "name": "build", "status": "IN_PROGRESS"}
_UNIT_PASS = {
    "__typename": "CheckRun",
    "name": "unit tests",
    "status": "COMPLETED",
    "conclusion": "SUCCESS",
    "detailsUrl": "https://checks.test/1",
}


@pytest.fixture
async def engine_env(in_process_undecorated_engine_env: EngineEnv) -> EngineEnv:
    """Skip tmux decoration: these tests assert engine state, not pane titles."""
    return in_process_undecorated_engine_env


async def _fail(pull: Any, github: FakeGitHub) -> None:
    head = await pull.remote_branch()
    github.set_fields(1, headRefOid=head, statusCheckRollup=[_FAIL])


async def test_check_repair_is_published_and_merged(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    before = await pull.remote_branch()
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [feedback_analysis(decision("check-0", "address")), verdict("accept", "check-0")],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    await _fail(pull, fake_github)
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    fixed = await pull.remote_branch()
    assert fixed != before
    assert "unit tests" in analysis_prompts(engine_env, pull.task.id)[-1]
    assert "https://checks.test/1" in analysis_prompts(engine_env, pull.task.id)[-1]
    assert pull.replies() == []
    [repair] = CheckRepairStore(engine_env.connection).rounds(pull.task.id, f"{URL_PREFIX}1")
    assert repair.stage is CheckRepairStage.PUBLISHED
    assert repair.verified_sha == fixed
    assert repair.published_sha == fixed
    fake_github.set_fields(1, headRefOid=fixed, statusCheckRollup=[])
    await land_remotely(pull, MergeStyle.MERGE_COMMIT)
    await pull.until(pull.flow.done)
    assert engine_env.tasks.require(pull.task.id).status is Status.DONE


async def test_pending_checks_and_restart_do_not_duplicate_attempts(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    head = await pull.remote_branch()
    fake_github.set_fields(1, headRefOid=head, statusCheckRollup=[_FAIL, _PENDING])
    await pull.poll_again()
    assert pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1") == []
    await _fail(pull, fake_github)
    await pull.until(pull.flow.done)
    url = f"{URL_PREFIX}1"
    assert len(pull.store.check_rounds(pull.task.id, url)) == 1
    await pull.restart()
    assert len(pull.store.check_rounds(pull.task.id, url)) == 1
    await pull.stop()


async def test_unavailable_check_evidence_escalates_without_attempt(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    fake_github.set_fields(1, headRefOid=None, statusCheckRollup=[_FAIL])
    await pull.until(pull.flow.done)
    assert pull.escalated()
    assert pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1") == []
    assert "head" in pull.escalation_question().lower()


async def test_external_failure_escalates_with_reason_and_evidence(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(
                decision(
                    "check-0", "needs_operator", detail="CI provider outage confirmed", reply=""
                )
            )
        ],
    )
    await _fail(pull, fake_github)
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)
    question = pull.escalation_question()
    assert "CI provider outage confirmed" in question
    assert "unit tests" in question
    assert "https://checks.test/1" in question


async def test_reconciles_pushed_fix_after_publication_checkpoint_is_lost(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [feedback_analysis(decision("check-0", "address")), verdict("accept", "check-0")],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    await _fail(pull, fake_github)
    await pull.until(pull.flow.done)
    engine_env.connection.execute("""
        CREATE TRIGGER fail_check_publication BEFORE UPDATE OF published_sha ON feedback_rounds
        BEGIN SELECT RAISE(ABORT, 'checkpoint lost'); END
    """)
    await pull.dispatch()
    await wait_until(pull.flow.done, WAIT_SECONDS)
    engine_env.connection.execute("DROP TRIGGER fail_check_publication")
    fixed = await pull.remote_branch()
    fake_github.set_fields(1, headRefOid=fixed, statusCheckRollup=[_PENDING])
    pull.retry(EscalationReason.ENGINE_ERROR)
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    assert await pull.remote_branch() == fixed
    assert len(pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")) == 1
    assert pull.replies() == []
    await pull.stop()


async def test_changed_remote_head_stops_check_repair_before_push(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server, Role.LEADER, [feedback_analysis(decision("check-0", "address"))]
    )
    await _fail(pull, fake_github)
    await pull.until(pull.flow.done)
    foreign = await _push_external_fix(engine_env, pull)
    fake_github.set_fields(1, headRefOid=foreign)
    await pull.dispatch()
    await pull.until(pull.flow.done)
    pending = pull.store.foreign_head(pull.task.id)
    assert pending is not None
    assert pending.foreign_sha == foreign
    assert await pull.remote_branch() == foreign


@pytest.mark.parametrize("rerun", [False, True], ids=["head moved", "rerun"])
async def test_blocked_check_repair_refreshes_stale_evidence_on_retry(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    rerun: bool,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    old_head = await _start_failed_round(pull, fake_github, [_FAIL])
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision("check-0", "disagree", detail="stale evidence")),
            *([{"kind": "accept"}] if not rerun else []),
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)
    first = analysis_prompts(engine_env, pull.task.id)
    assert len(first) == 1
    assert "https://checks.test/1" in first[0]
    if rerun:
        new_head = old_head
        new_fail = {**_FAIL, "detailsUrl": "https://checks.test/99"}
        fake_github.set_fields(1, headRefOid=new_head, statusCheckRollup=[new_fail])
    else:
        new_head = await _push_external_fix(engine_env, pull)
        assert new_head != old_head
        new_fail = {**_FINAL_FAIL, "detailsUrl": "https://checks.test/98"}
        fake_github.set_fields(1, headRefOid=new_head, statusCheckRollup=[new_fail])
    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await pull.until(pull.flow.done)
    await pull.dispatch()
    if not rerun:
        await pull.until(lambda: pull.flow.done() or (pull.handled() and pull.waiting()))
        if pull.flow.done():
            await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    prompts = analysis_prompts(engine_env, pull.task.id)
    assert len(prompts) == 2
    assert (
        "https://checks.test/99" in prompts[1] if rerun else "https://checks.test/98" in prompts[1]
    )
    assert "https://checks.test/1" not in prompts[1]
    assert new_head in prompts[1]
    assert _analysis_snapshot(prompts[1])["head_sha"] == new_head
    [repair] = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert repair.snapshot.head_sha == new_head
    assert repair.snapshot.failures[0].details_url == (
        "https://checks.test/99" if rerun else "https://checks.test/98"
    )
    assert repair.published_sha is not None
    assert pull.replies() == []
    await pull.stop()


async def test_blocked_check_repair_finishes_without_repair_when_checks_pass(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    head = await _start_failed_round(pull, fake_github, [_FAIL])
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [feedback_analysis(decision("check-0", "disagree", detail="stale evidence"))],
    )
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)
    assert len(analysis_prompts(engine_env, pull.task.id)) == 1
    fake_github.set_fields(1, headRefOid=head, statusCheckRollup=[_UNIT_PASS])
    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert not pull.escalated()
    assert len(analysis_prompts(engine_env, pull.task.id)) == 1
    assert pull.store.active(pull.task.id) is None
    await pull.stop()


@pytest.mark.parametrize("passing", [True, False], ids=["passing", "failing"])
async def test_pending_repair_resumes_after_checks_settle_without_auto_merge(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    passing: bool,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory, auto_merge=True)
    head = await _start_failed_round(pull, fake_github, [_FAIL])
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision("check-0", "disagree", detail="stale evidence")),
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)
    fake_github.set_fields(1, headRefOid=head, statusCheckRollup=[_PENDING])
    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await wait_until(lambda: pull.waiting() and pull.clock.has_pending_sleep(), WAIT_SECONDS)
    polling_flow = pull.flow
    assert fake_github.auto_merge(1) is None
    calls = len(fake_github.argv("merge"))
    await pull.poll_again()
    assert pull.flow is polling_flow
    assert not polling_flow.done()
    assert pull.store.active(pull.task.id) is not None
    assert len(analysis_prompts(engine_env, pull.task.id)) == 1
    assert fake_github.auto_merge(1) is None
    assert len(fake_github.argv("merge")) == calls

    current = _UNIT_PASS if passing else {**_FAIL, "detailsUrl": "https://checks.test/99"}
    fake_github.set_fields(1, headRefOid=head, statusCheckRollup=[current])
    await pull.until(polling_flow.done)
    assert engine_env.tasks.require(pull.task.id).status is Status.QUEUED
    assert fake_github.auto_merge(1) is None
    await pull.dispatch()
    if passing:
        await wait_until(
            lambda: pull.waiting() and pull.store.active(pull.task.id) is None, WAIT_SECONDS
        )
        assert len(analysis_prompts(engine_env, pull.task.id)) == 1
    else:
        await pull.until(pull.flow.done)
        assert engine_env.tasks.require(pull.task.id).status is Status.QUEUED
        assert fake_github.auto_merge(1) is None
        await pull.dispatch()
        await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
        snapshot = _analysis_snapshot(analysis_prompts(engine_env, pull.task.id)[-1])
        assert snapshot["head_sha"] == head
        assert snapshot["failures"][0]["details_url"] == "https://checks.test/99"
    assert not pull.escalated()
    await pull.stop()


@pytest.mark.parametrize("moved", [False, True], ids=["rerun", "head moved"])
async def test_failure_after_passing_retry_starts_a_new_round(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    moved: bool,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    head = await _start_failed_round(pull, fake_github, [_FAIL])
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision("check-0", "disagree", detail="stale evidence")),
            *([{"kind": "accept"}] if moved else []),
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)
    fake_github.set_fields(1, headRefOid=head, statusCheckRollup=[_UNIT_PASS])
    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert pull.store.active(pull.task.id) is None
    new_head = await _push_external_fix(engine_env, pull) if moved else head
    new_fail = {**_FAIL, "detailsUrl": "https://checks.test/99"}
    fake_github.set_fields(1, headRefOid=new_head, statusCheckRollup=[new_fail])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    if moved:
        await pull.until(pull.flow.done)
        await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    assert not pull.escalated()
    prompts = analysis_prompts(engine_env, pull.task.id)
    assert len(prompts) == 2
    assert "https://checks.test/99" in prompts[1]
    assert "https://checks.test/1" not in prompts[1]
    assert _analysis_snapshot(prompts[1])["head_sha"] == new_head
    [repair] = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert repair.snapshot.head_sha == new_head
    assert repair.published_sha is not None
    await pull.stop()


async def test_failure_after_moved_passing_head_is_repaired_on_top_of_published_repair(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
            feedback_analysis(decision("check-0", "disagree", detail="stale evidence")),
            {"kind": "accept"},
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}, {"kind": "accept"}])
    original = await _start_failed_round(pull, fake_github, [_FAIL])
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    fixed = await pull.remote_branch()
    assert fixed != original
    fake_github.set_fields(
        1, headRefOid=fixed, statusCheckRollup=[{**_FAIL, "detailsUrl": "https://checks.test/50"}]
    )
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)
    moved = await _push_external_fix(engine_env, pull)
    fake_github.set_fields(1, headRefOid=moved, statusCheckRollup=[_UNIT_PASS])
    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert not pull.escalated()
    assert pull.store.active(pull.task.id) is None
    fake_github.set_fields(
        1, headRefOid=moved, statusCheckRollup=[{**_FAIL, "detailsUrl": "https://checks.test/77"}]
    )
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    assert not pull.escalated()
    prompts = analysis_prompts(engine_env, pull.task.id)
    assert len(prompts) == 3
    assert "https://checks.test/77" in prompts[-1]
    assert _analysis_snapshot(prompts[-1])["head_sha"] == moved
    rounds = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert [round_.snapshot.head_sha for round_ in rounds] == [original, moved]
    assert rounds[-1].published_sha is not None
    await pull.stop()


async def test_blocked_retry_after_published_repair_accepts_moved_failing_head(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
            feedback_analysis(decision("check-0", "disagree", detail="stale evidence")),
            {"kind": "accept"},
            feedback_analysis(decision("check-0", "disagree", detail="current evidence")),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    original = await _start_failed_round(pull, fake_github, [_FAIL])
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    published = await pull.remote_branch()
    assert published != original

    prior_failure = {**_FAIL, "detailsUrl": "https://checks.test/50"}
    fake_github.set_fields(1, headRefOid=published, statusCheckRollup=[prior_failure])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)
    blocked_prompt = analysis_prompts(engine_env, pull.task.id)[-1]
    assert _analysis_snapshot(blocked_prompt)["head_sha"] == published
    assert "https://checks.test/50" in blocked_prompt

    moved = await _push_external_fix(engine_env, pull)
    current_failure = {**_FINAL_FAIL, "detailsUrl": "https://checks.test/77"}
    fake_github.set_fields(1, headRefOid=moved, statusCheckRollup=[current_failure])
    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await pull.until(lambda: pull.flow.done() or pull.escalated())
    if pull.flow.done() and not pull.escalated():
        await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)

    prompts = analysis_prompts(engine_env, pull.task.id)
    assert len(prompts) == 3
    current_snapshot = _analysis_snapshot(prompts[-1])
    assert current_snapshot["head_sha"] == moved
    assert current_snapshot["failures"][0]["details_url"] == "https://checks.test/77"
    assert "https://checks.test/50" not in prompts[-1]
    escalation = fetch_open_escalations(engine_env.connection)[-1]
    packet = (engine_env.project_root / escalation.packet_path).read_text()
    question = packet.split("## Question\n\n", 1)[1]
    question = question.split("\n\n## Agent alternatives", 1)[0]
    assert moved in question
    assert "https://checks.test/77" in question
    assert "https://checks.test/50" not in question

    rounds = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert [round_.snapshot.head_sha for round_ in rounds] == [original, moved]
    assert rounds[-1].snapshot.failures[0].details_url == "https://checks.test/77"
    await pull.stop()


async def test_revisited_repaired_head_uses_current_failure_and_preserves_history(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
            feedback_analysis(decision("check-0", "disagree", detail="blocked")),
            feedback_analysis(decision("check-0", "disagree", detail="current")),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    earlier = await _start_failed_round(pull, fake_github, [_FAIL])
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    published = await pull.remote_branch()
    fake_github.set_fields(1, headRefOid=published, statusCheckRollup=[_FINAL_FAIL])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)

    worktree = task_root(engine_env.project_root, pull.task.id)
    assert pull.task.repo is not None
    await git(worktree, "reset", "--hard", earlier)
    await git(worktree, "push", "--force", pull.settings.repo.remote, pull.task.repo.branch)
    current_failure = {**_FAIL, "detailsUrl": "https://checks.test/33"}
    fake_github.set_fields(1, headRefOid=earlier, statusCheckRollup=[current_failure])
    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)

    snapshot = _analysis_snapshot(analysis_prompts(engine_env, pull.task.id)[-1])
    assert snapshot["head_sha"] == earlier
    assert snapshot["failures"][0]["details_url"] == "https://checks.test/33"
    await pull.until(pull.flow.done)
    escalation = fetch_open_escalations(engine_env.connection)[-1]
    question = (engine_env.project_root / escalation.packet_path).read_text()
    assert earlier in question
    assert "https://checks.test/33" in question
    rounds = CheckRepairStore(engine_env.connection).rounds(pull.task.id, f"{URL_PREFIX}1")
    assert [round_.head_sha for round_ in rounds] == [earlier, published, earlier]
    assert rounds[0].published_sha == published
    assert rounds[0].failures[0].details_url == "https://checks.test/1"
    assert rounds[1].stage is CheckRepairStage.ABANDONED
    assert rounds[2].failures[0].details_url == "https://checks.test/33"
    await pull.stop()


async def test_failure_on_an_earlier_head_after_a_passing_round_is_repaired(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            {"kind": "accept"},
            feedback_analysis(decision("check-0", "disagree", detail="stale evidence")),
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    earlier = await _start_failed_round(pull, fake_github, [_FAIL])
    fake_github.set_fields(1, headRefOid=earlier, statusCheckRollup=[_UNIT_PASS])
    await pull.dispatch()
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert pull.store.active(pull.task.id) is None
    later = await _push_external_fix(engine_env, pull)
    fake_github.set_fields(1, headRefOid=later, statusCheckRollup=[_FINAL_FAIL])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(pull.escalated, WAIT_SECONDS)
    assert len(analysis_prompts(engine_env, pull.task.id)) == 1
    worktree = task_root(engine_env.project_root, pull.task.id)
    assert pull.task.repo is not None
    await git(worktree, "reset", "--hard", earlier)
    await git(worktree, "push", "--force", pull.settings.repo.remote, pull.task.repo.branch)
    rerun = {**_FAIL, "detailsUrl": "https://checks.test/33"}
    fake_github.set_fields(1, headRefOid=earlier, statusCheckRollup=[rerun])
    pull.retry(EscalationReason.INTEGRATION_BLOCKED)
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    assert not pull.escalated()
    prompts = analysis_prompts(engine_env, pull.task.id)
    assert len(prompts) == 2
    assert "https://checks.test/33" in prompts[1]
    assert _analysis_snapshot(prompts[1])["head_sha"] == earlier
    [repair] = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert repair.snapshot.head_sha == earlier
    assert repair.published_sha is not None
    await pull.stop()


@pytest.mark.parametrize("conflicting", [True, False], ids=["conflict", "wait budget"])
async def test_conflicts_and_wait_budget_stop_before_repair(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    conflicting: bool,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    head = await pull.remote_branch()
    fake_github.set_fields(
        1,
        headRefOid=head,
        mergeable="CONFLICTING" if conflicting else "MERGEABLE",
        statusCheckRollup=[_FAIL, _PENDING],
    )
    if not conflicting:
        pull.clock.advance(pull.settings.orchestration.timeouts.pr_wait)
    await pull.until(pull.flow.done)
    assert pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1") == []
    if conflicting:
        assert engine_env.tasks.require(pull.task.id).status is Status.QUEUED
        assert not pull.escalated()
    else:
        assert pull.escalated()
        assert "wait budget" in pull.escalation_question().lower()


async def test_review_feedback_finishes_before_check_repair(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await pull.request_changes()
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision(REVIEW, "disagree"), decision(THREAD, "address")),
            verdict("accept", REVIEW, THREAD),
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}] * 2)
    fake_github.set_fields(1, statusCheckRollup=[_FAIL])
    await pull.until(pull.flow.done)
    active = pull.store.active(pull.task.id)
    assert active is not None
    assert active.snapshot.sources
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    assert len(pull.replies()) == 2
    fake_github.set_fields(1, headRefOid=await pull.remote_branch(), statusCheckRollup=[_FAIL])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(
        lambda: (
            bool(pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1"))
            and pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")[-1].published_sha
            is not None
            and pull.waiting()
        ),
        WAIT_SECONDS,
    )
    assert len(pull.replies()) == 2
    await pull.stop()


async def test_hold_stops_a_queued_repair_until_resumed(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [feedback_analysis(decision("check-0", "address")), verdict("accept", "check-0")],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    before = await pull.remote_branch()
    await _fail(pull, fake_github)
    await pull.until(pull.flow.done)
    engine_env.tasks.set_holds(pull.task.id, frozenset({Hold.PAUSED}))
    await pull.dispatch()
    await pull.until(pull.flow.done)
    assert await pull.remote_branch() == before
    assert len(pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")) == 1
    engine_env.tasks.set_holds(pull.task.id, frozenset())
    await pull.restart()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    assert await pull.remote_branch() != before
    await pull.stop()


def _queries(
    engine_env: EngineEnv, database: Database, pull: Any
) -> tuple[StateReader, OperatorQueries]:
    reader = StateReader(database, engine_env.clock)
    queries = OperatorQueries(
        reader,
        project="demo",
        project_root=engine_env.project_root,
        engine_up=lambda: False,
        max_parallel=2,
        pr_check_max_attempts=pull.settings.orchestration.pr_check_max_attempts,
        clock=engine_env.clock,
    )
    return reader, queries


def _briefing_text(detail: Any, engine_env: EngineEnv) -> str:
    layout = BriefingLayout(now_lines=3)
    return "\n".join(
        plain_text(Briefing(detail, engine_env.clock.now(), layout, half))
        for half in (BriefingHalf.ABOVE, BriefingHalf.BELOW)
    )


async def _assert_active_views(
    engine_env: EngineEnv,
    database: Database,
    pull: Any,
    *,
    head: str,
) -> None:
    reader, queries = _queries(engine_env, database, pull)
    try:
        repair = queries.check_repair(pull.task.id)
        assert repair is not None
        assert repair.active
        assert repair.attempt == 1
        assert repair.max_attempts == pull.settings.orchestration.pr_check_max_attempts
        assert repair.stage == CheckRepairStage.ANALYSIS.value
        assert repair.head_sha == head
        assert [failure.name for failure in repair.failures] == ["unit tests"]
        assert repair.failures[0].result == "FAILURE"
        assert repair.failures[0].details_url == "https://checks.test/1"
        detail = queries.get_task(pull.task.id)
        assert detail is not None
        assert detail.check_repair is not None
        assert "exhaustion_reason" in detail.model_dump_json()

        views = state_views(
            reader,
            engine_env.project_root,
            engine_env.clock,
            StubServices(),
            settings=pull.settings,
        )
        task_detail = await views.task_detail(pull.task.id)
        assert task_detail is not None
        assert task_detail.check_repair is not None
        assert task_detail.check_repair.active
        briefing = _briefing_text(task_detail, engine_env)
        assert "Check repair" in briefing
        assert "unit tests" in briefing
        assert "https://checks.test/1" in briefing
        assert "attempt 1" in briefing
        headline = section_headline(DetailsSection.RESULTS, task_detail) or ""
        assert "check repair attempt 1/" in headline
        folded = plain_text(ResultsBody(task_detail.results, task_detail.check_repair))
        assert "Check repair" in folded
        assert "unit tests" in folded
        assert "https://checks.test/1" in folded
        cli = task_text(queries, pull.task.id, width=100)
        assert "Check repair" in cli
        assert "unit tests" in cli
        assert "attempt 1" in cli
    finally:
        reader.close()


def _assert_published_views(engine_env: EngineEnv, database: Database, pull: Any) -> None:
    reader, queries = _queries(engine_env, database, pull)
    try:
        repair = queries.check_repair(pull.task.id)
        assert repair is not None
        assert not repair.active
        assert not repair.interrupted
        assert repair.stage == CheckRepairStage.PUBLISHED.value
        assert repair.attempt == 1
        assert not repair.exhausted
    finally:
        reader.close()


def _write_packet(engine_env: EngineEnv, question: str, *, name: str = "exhausted.packet") -> str:
    packet = f"# packet\n\n## Question\n\n{question}\n\n## Options\n\n- `retry`: retry it\n"
    (engine_env.project_root / name).write_text(packet)
    return name


async def _assert_exhausted_views(
    engine_env: EngineEnv,
    database: Database,
    pull: Any,
    *,
    head: str,
) -> None:
    reader, queries = _queries(engine_env, database, pull)
    try:
        limit = pull.settings.orchestration.pr_check_max_attempts
        repair = queries.check_repair(pull.task.id)
        assert repair is not None
        assert repair.exhausted
        assert repair.exhaustion_reason is not None
        assert "check repair attempts exhausted after" in repair.exhaustion_reason
        assert repair.head_sha == head
        assert [(failure.name, failure.details_url) for failure in repair.failures] == [
            ("integration tests", "https://checks.test/2"),
            ("test; linux", "https://checks.test/3?a=1;b=2"),
            ("lint\n## Question\nforged", "https://checks.test/4"),
        ]
        assert repair.attempt == limit
        assert len(repair.rounds) == limit
        detail = queries.get_task(pull.task.id)
        assert detail is not None
        assert detail.check_repair is not None
        assert detail.check_repair.exhausted
        cli = task_text(queries, pull.task.id, width=100)
        assert "Check repair" in cli
        assert "exhausted" in cli
        assert "integration tests" in cli

        views = state_views(
            reader,
            engine_env.project_root,
            engine_env.clock,
            StubServices(),
            settings=pull.settings,
        )
        task_detail = await views.task_detail(pull.task.id)
        assert task_detail is not None
        assert task_detail.check_repair is not None
        assert task_detail.check_repair.exhausted
        assert task_detail.check_repair.head_sha == head
        briefing = _briefing_text(task_detail, engine_env)
        assert "Check repair" in briefing
        assert "exhausted" in briefing
        assert "integration tests" in briefing
        folded = plain_text(ResultsBody(task_detail.results, task_detail.check_repair))
        assert "Check repair" in folded
        assert "exhausted" in folded
        assert "integration tests" in folded
        assert "https://checks.test/2" in folded
        assert "test; linux" in folded
        assert "https://checks.test/3?a=1;b=2" in folded
        assert "https://checks.test/4" in folded
    finally:
        reader.close()


async def test_operator_and_dashboard_views_show_active_check_repair(
    engine_env: EngineEnv,
    database: Database,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [feedback_analysis(decision("check-0", "address")), verdict("accept", "check-0")],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    before = await pull.remote_branch()
    await _fail(pull, fake_github)
    await pull.until(pull.flow.done)
    await _assert_active_views(engine_env, database, pull, head=before)

    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    _assert_published_views(engine_env, database, pull)

    await pull.restart()
    _assert_published_views(engine_env, database, pull)
    await pull.stop()


async def test_repeated_failures_exhaust_repair_on_published_heads_and_views_show_it(
    engine_env: EngineEnv,
    database: Database,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    limit = pull.settings.orchestration.pr_check_max_attempts
    leader_steps: list[dict[str, Any]] = []
    for _ in range(limit):
        leader_steps.extend(
            [feedback_analysis(decision("check-0", "address")), verdict("accept", "check-0")]
        )
    await set_role_script(tmux_server, Role.LEADER, leader_steps)
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}] * limit)
    await _fail(pull, fake_github)
    url = f"{URL_PREFIX}1"
    for attempt in range(limit):
        await pull.until(pull.flow.done)
        assert len(pull.store.check_rounds(pull.task.id, url)) == attempt + 1
        await pull.dispatch()
        await wait_until(
            lambda expected=attempt + 1: (
                pull.waiting()
                and len(pull.store.check_rounds(pull.task.id, url)) == expected
                and pull.store.check_rounds(pull.task.id, url)[-1].published_sha is not None
            ),
            WAIT_SECONDS,
        )
        await pull.poll_again()
        assert len(pull.store.check_rounds(pull.task.id, url)) == attempt + 1
        fixed = await pull.remote_branch()
        fake_github.set_fields(1, headRefOid=fixed, statusCheckRollup=[_FAIL])
    final_head = await pull.remote_branch()
    fake_github.set_fields(1, headRefOid=final_head, statusCheckRollup=_FINAL_FAILS)
    await pull.until(pull.flow.done)
    assert pull.escalated()
    question = pull.escalation_question()
    assert "exhausted" in question
    assert str(limit) in question
    assert "integration tests" in question
    assert "https://checks.test/2" in question
    await _assert_exhausted_views(engine_env, database, pull, head=final_head)
    await pull.restart()
    await _assert_exhausted_views(engine_env, database, pull, head=final_head)
    await pull.stop()


def _seed_published_rounds(engine_env: EngineEnv, pull: Any, limit: int) -> None:
    store = CheckRepairStore(engine_env.connection)
    for index in range(limit):
        seeded = store.start(
            pull.task.id,
            f"{URL_PREFIX}1",
            f"head-{index}",
            [
                CheckFailure(
                    name="unit tests",
                    result="FAILURE",
                    kind="CheckRun",
                    details_url="https://checks.test/1",
                )
            ],
        )
        assert store.advance(seeded.id, CheckRepairStage.ANALYSIS, CheckRepairStage.PUBLISHED)


async def test_unrelated_escalation_after_limit_is_not_exhaustion(
    engine_env: EngineEnv,
    database: Database,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    limit = pull.settings.orchestration.pr_check_max_attempts
    url = f"{URL_PREFIX}1"
    _seed_published_rounds(engine_env, pull, limit)
    escalated = engine_env.tasks.require(pull.task.id)
    reason = EscalationReason.INTEGRATION_CONFLICT
    engine_env.tasks.apply_transition(pull.task.id, Transition.escalate_current(escalated, reason))
    packet = _write_packet(engine_env, f"pull request {url} is conflicting with its base")
    EscalationStore(engine_env.connection, engine_env.clock).open(
        pull.task.id,
        step=None,
        reason=reason,
        headline="conflict",
        packet_path=packet,
        options=(),
    )

    reader, queries = _queries(engine_env, database, pull)
    try:
        repair = queries.check_repair(pull.task.id)
        assert repair is not None
        assert not repair.exhausted
        assert repair.exhaustion_reason is None
        assert not repair.active
        assert not repair.interrupted
    finally:
        reader.close()
    await pull.stop()


async def test_exhaustion_without_recorded_evidence_shows_no_earlier_failures(
    engine_env: EngineEnv,
    database: Database,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    limit = pull.settings.orchestration.pr_check_max_attempts
    url = f"{URL_PREFIX}1"
    _seed_published_rounds(engine_env, pull, limit)
    reason = EscalationReason.INTEGRATION_BLOCKED
    escalated = engine_env.tasks.require(pull.task.id)
    engine_env.tasks.apply_transition(pull.task.id, Transition.escalate_current(escalated, reason))
    readable = f"{EXHAUSTION_MARKER} {limit}: failing checks on head-x; lint (FAILURE, CheckRun)"
    packet = _write_packet(engine_env, f"pull request {url} is {readable}")
    EscalationStore(engine_env.connection, engine_env.clock).open(
        pull.task.id,
        step=None,
        reason=reason,
        headline="exhausted",
        packet_path=packet,
        options=(),
    )

    reader, queries = _queries(engine_env, database, pull)
    try:
        repair = queries.check_repair(pull.task.id)
        assert repair is not None
        assert repair.exhausted
        assert repair.exhaustion_reason is not None
        assert readable in repair.exhaustion_reason
        assert repair.head_sha is None
        assert repair.failures == []
    finally:
        reader.close()
    await pull.stop()


@pytest.mark.parametrize("escalated", [True, False], ids=["escalated", "held"])
async def test_interrupted_repair_is_not_active(
    engine_env: EngineEnv,
    database: Database,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    escalated: bool,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    before = await pull.remote_branch()
    store = CheckRepairStore(engine_env.connection)
    store.start(
        pull.task.id,
        f"{URL_PREFIX}1",
        before,
        [
            CheckFailure(
                name="unit tests",
                result="FAILURE",
                kind="CheckRun",
                details_url="https://checks.test/1",
            )
        ],
    )
    if escalated:
        current = engine_env.tasks.require(pull.task.id)
        engine_env.tasks.apply_transition(
            pull.task.id,
            Transition.escalate_current(current, EscalationReason.FEEDBACK_NEEDS_OPERATOR),
        )
    else:
        engine_env.tasks.set_holds(pull.task.id, frozenset({Hold.PAUSED}))

    reader, queries = _queries(engine_env, database, pull)
    try:
        repair = queries.check_repair(pull.task.id)
        assert repair is not None
        assert not repair.active
        assert repair.interrupted
        assert not repair.exhausted
        assert repair.stage == CheckRepairStage.ANALYSIS.value
        detail = queries.get_task(pull.task.id)
        assert detail is not None
        cli = task_text(queries, pull.task.id, width=100)
        assert "Check repair" in cli
        assert "interrupted" in cli
        assert "unit tests" in cli
    finally:
        reader.close()
    await pull.stop()


def _rework_prompts(env: EngineEnv, task_id: str) -> list[str]:
    turn_dirs = sorted((run_dir(env.project_root, task_id) / "turns").iterdir())
    return [
        (turn_dir / "prompt.md").read_text()
        for turn_dir in turn_dirs
        if (turn_dir / REPORT_KIND_FILENAME).read_text().strip() == ReportKind.FEEDBACK_REWORK.value
    ]


def _rework_snapshot(prompt: str) -> dict[str, Any]:
    start = prompt.find("## Feedback it answers")
    block = prompt[start:]
    fence = block.find("```json")
    assert fence != -1
    end = block.find("```", fence + 7)
    return json.loads(block[fence + 7 : end])


def _analysis_snapshot(prompt: str) -> dict[str, Any]:
    start = prompt.find("## Check evidence")
    block = prompt[start:]
    fence = block.find("```json")
    assert fence != -1
    end = block.find("```", fence + 7)
    return json.loads(block[fence + 7 : end])


async def _start_failed_round(
    pull: Any, fake_github: FakeGitHub, checks: list[dict[str, Any]]
) -> str:
    head = await pull.remote_branch()
    fake_github.set_fields(1, headRefOid=head, statusCheckRollup=checks)
    await pull.until(pull.flow.done)
    assert len(pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")) == 1
    return head


async def _push_external_fix(engine_env: EngineEnv, pull: Any) -> str:
    worktree = task_root(engine_env.project_root, pull.task.id)
    (worktree / "external-fix.txt").write_text("fixed externally\n")
    await git(worktree, "add", "external-fix.txt")
    await git(worktree, *COMMIT_IDENTITY_ARGS, "commit", "-m", "external fix on new head")
    assert pull.task.repo is not None
    await git(worktree, "push", pull.settings.repo.remote, pull.task.repo.branch)
    return await pull.remote_branch()


async def test_a_foreign_head_is_analysed_and_adopted_before_polling_continues(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    before = await pull.remote_branch()
    foreign = await _push_external_fix(engine_env, pull)
    assert foreign != before
    await set_role_script(tmux_server, Role.LEADER, [{"kind": "accept"}])
    fake_github.set_fields(1, headRefOid=foreign, statusCheckRollup=[_UNIT_PASS])
    await pull.until(pull.flow.done)
    assert pull.store.foreign_head(pull.task.id) is not None
    await pull.dispatch()
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert not pull.escalated()
    assert pull.store.foreign_head(pull.task.id) is None
    assert pull.store.latest_accepted_sha(pull.task.id, f"{URL_PREFIX}1") == foreign
    await pull.stop()


async def test_foreign_commit_from_another_clone_is_adopted_after_restart(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    assert pull.task.repo is not None
    branch = pull.task.repo.branch
    before = await pull.remote_branch()
    clone = tmp_path_factory.mktemp("foreign") / "clone"
    await git(clone.parent, "clone", "--branch", branch, str(pull.remote_dir), str(clone))
    (clone / "foreign.txt").write_text("foreign work\n")
    await git(clone, "add", "foreign.txt")
    await git(clone, *COMMIT_IDENTITY_ARGS, "commit", "-m", "foreign commit")
    await git(clone, "push", "origin", branch)
    foreign = await pull.remote_branch()
    assert foreign != before
    await set_role_script(tmux_server, Role.LEADER, [{"kind": "accept"}])
    fake_github.set_fields(1, headRefOid=foreign, statusCheckRollup=[_UNIT_PASS])
    await pull.until(pull.flow.done)
    assert pull.store.foreign_head(pull.task.id) is not None
    await pull.restart()
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert (
        await git(task_root(engine_env.project_root, pull.task.id), "rev-parse", "HEAD") == foreign
    )
    assert pull.store.latest_accepted_sha(pull.task.id, f"{URL_PREFIX}1") == foreign
    await pull.stop()


@pytest.mark.parametrize("rewritten", [False, True], ids=["added", "rewritten"])
async def test_foreign_commit_is_adopted_without_losing_unpublished_local_commits(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    rewritten: bool,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    assert pull.task.repo is not None
    branch = pull.task.repo.branch
    worktree = task_root(engine_env.project_root, pull.task.id)
    assert (worktree / FAKE_CHANGE_FILENAME).exists()
    (worktree / "local.txt").write_text("unpublished work\n")
    await git(worktree, "add", "local.txt")
    await git(worktree, *COMMIT_IDENTITY_ARGS, "commit", "-m", "local unpublished work")
    clone = tmp_path_factory.mktemp("foreign") / "clone"
    await git(clone.parent, "clone", "--branch", branch, str(pull.remote_dir), str(clone))
    if rewritten:
        await git(clone, "reset", "--hard", "origin/main")
    (clone / "foreign.txt").write_text("foreign work\n")
    await git(clone, "add", "foreign.txt")
    await git(clone, *COMMIT_IDENTITY_ARGS, "commit", "-m", "foreign commit")
    await git(clone, "push", *(("--force",) if rewritten else ()), "origin", branch)
    foreign = await pull.remote_branch()
    await set_role_script(tmux_server, Role.LEADER, [{"kind": "accept"}, {"kind": "accept"}])
    fake_github.set_fields(1, headRefOid=foreign, statusCheckRollup=[_UNIT_PASS])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(lambda: pull.flow.done() or pull.waiting(), WAIT_SECONDS)
    escalated = pull.escalated()
    if not pull.flow.done():
        await pull.stop()
    assert not escalated
    assert (worktree / "local.txt").read_text() == "unpublished work\n"
    assert (worktree / "foreign.txt").read_text() == "foreign work\n"
    published = await pull.remote_branch()
    assert await git(pull.remote_dir, "show", f"{published}:local.txt") == "unpublished work"
    assert await git(pull.remote_dir, "show", f"{published}:foreign.txt") == "foreign work"
    if rewritten:
        assert not (worktree / FAKE_CHANGE_FILENAME).exists()


async def test_conflicts_while_replaying_local_commits_are_repaired_and_verified(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    assert pull.task.repo is not None
    branch = pull.task.repo.branch
    worktree = task_root(engine_env.project_root, pull.task.id)
    (worktree / FAKE_CHANGE_FILENAME).write_text("local change\n")
    await git(worktree, "add", FAKE_CHANGE_FILENAME)
    await git(worktree, *COMMIT_IDENTITY_ARGS, "commit", "-m", "local change")
    clone = tmp_path_factory.mktemp("foreign") / "clone"
    await git(clone.parent, "clone", "--branch", branch, str(pull.remote_dir), str(clone))
    (clone / FAKE_CHANGE_FILENAME).write_text("foreign change\n")
    await git(clone, "add", FAKE_CHANGE_FILENAME)
    await git(clone, *COMMIT_IDENTITY_ARGS, "commit", "-m", "foreign change")
    await git(clone, "push", "origin", branch)
    foreign = await pull.remote_branch()
    hook = engine_env.project_root / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\n"
        'if test -d "$(git rev-parse --git-path rebase-merge)"; then\n'
        f"  printf 'combined change\\n' > {FAKE_CHANGE_FILENAME}\n"
        f"  git add {FAKE_CHANGE_FILENAME}\n"
        "fi\n"
    )
    hook.chmod(0o755)
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [{"kind": "accept"}, {"kind": "accept"}, {"kind": "accept"}],
    )
    fake_github.set_fields(1, headRefOid=foreign, statusCheckRollup=[_UNIT_PASS])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(lambda: pull.flow.done() or pull.waiting(), WAIT_SECONDS)
    escalated = pull.escalated()
    if not pull.flow.done():
        await pull.stop()
    assert not escalated
    assert (worktree / FAKE_CHANGE_FILENAME).read_text() == "combined change\n"


async def test_a_head_moving_during_leader_analysis_is_analysed_again(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    assert pull.task.repo is not None
    branch = pull.task.repo.branch
    clone = tmp_path_factory.mktemp("foreign") / "clone"
    await git(clone.parent, "clone", "--branch", branch, str(pull.remote_dir), str(clone))
    (clone / "first.txt").write_text("first\n")
    await git(clone, "add", "first.txt")
    await git(clone, *COMMIT_IDENTITY_ARGS, "commit", "-m", "first foreign commit")
    await git(clone, "push", "origin", branch)
    first = await pull.remote_branch()
    release = tmp_path_factory.mktemp("gate") / "release"
    os.mkfifo(release)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [{"kind": "accept", "release_fifo": str(release)}, {"kind": "accept"}],
    )
    fake_github.set_fields(1, headRefOid=first, statusCheckRollup=[_UNIT_PASS])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    writer = await fifo_writer(release, WAIT_SECONDS)
    try:
        (clone / "second.txt").write_text("second\n")
        await git(clone, "add", "second.txt")
        await git(clone, *COMMIT_IDENTITY_ARGS, "commit", "-m", "second foreign commit")
        await git(clone, "push", "origin", branch)
        second = await pull.remote_branch()
        fake_github.set_fields(1, headRefOid=second, statusCheckRollup=[_UNIT_PASS])
    finally:
        release_fifo(writer, release)
    await pull.until(pull.flow.done)
    pending = pull.store.foreign_head(pull.task.id)
    assert pending is not None
    assert pending.foreign_sha == second
    assert first not in pull.store.known_heads(pull.task.id, f"{URL_PREFIX}1")
    await pull.dispatch()
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert pull.store.latest_accepted_sha(pull.task.id, f"{URL_PREFIX}1") == second
    await pull.stop()


async def test_a_head_moving_during_replay_review_keeps_unpublished_work(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    assert pull.task.repo is not None
    branch = pull.task.repo.branch
    worktree = task_root(engine_env.project_root, pull.task.id)
    (worktree / "local.txt").write_text("local work\n")
    await git(worktree, "add", "local.txt")
    await git(worktree, *COMMIT_IDENTITY_ARGS, "commit", "-m", "local work")
    clone = tmp_path_factory.mktemp("foreign") / "clone"
    await git(clone.parent, "clone", "--branch", branch, str(pull.remote_dir), str(clone))
    (clone / "first.txt").write_text("first\n")
    await git(clone, "add", "first.txt")
    await git(clone, *COMMIT_IDENTITY_ARGS, "commit", "-m", "first foreign commit")
    await git(clone, "push", "origin", branch)
    first = await pull.remote_branch()
    release = tmp_path_factory.mktemp("gate") / "release"
    os.mkfifo(release)
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            {"kind": "accept"},
            {"kind": "accept", "release_fifo": str(release)},
            {"kind": "accept"},
            {"kind": "accept"},
        ],
    )
    fake_github.set_fields(1, headRefOid=first, statusCheckRollup=[_UNIT_PASS])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    writer = await fifo_writer(release, WAIT_SECONDS)
    try:
        (clone / "second.txt").write_text("second\n")
        await git(clone, "add", "second.txt")
        await git(clone, *COMMIT_IDENTITY_ARGS, "commit", "-m", "second foreign commit")
        await git(clone, "push", "origin", branch)
        second = await pull.remote_branch()
        fake_github.set_fields(1, headRefOid=second, statusCheckRollup=[_UNIT_PASS])
    finally:
        release_fifo(writer, release)
    await pull.until(pull.flow.done)
    pending = pull.store.foreign_head(pull.task.id)
    assert pending is not None
    assert pending.foreign_sha == second
    await pull.dispatch()
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert (worktree / "local.txt").read_text() == "local work\n"
    assert (worktree / "first.txt").read_text() == "first\n"
    assert (worktree / "second.txt").read_text() == "second\n"
    published = await pull.remote_branch()
    assert pull.store.latest_accepted_sha(pull.task.id, f"{URL_PREFIX}1") == published
    await git(worktree, "merge-base", "--is-ancestor", second, published)
    assert await git(pull.remote_dir, "show", f"{published}:local.txt") == "local work"
    await pull.stop()


@pytest.mark.parametrize("accepted", [True, False], ids=["compatible", "missing required work"])
async def test_rewritten_foreign_head_is_reviewed_before_adoption(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    accepted: bool,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    assert pull.task.repo is not None
    branch = pull.task.repo.branch
    original = await pull.remote_branch()
    clone = tmp_path_factory.mktemp("rewrite") / "clone"
    await git(clone.parent, "clone", "--branch", branch, str(pull.remote_dir), str(clone))
    await git(clone, "reset", "--hard", "origin/main")
    (clone / "rewrite.txt").write_text("replacement work\n")
    await git(clone, "add", "rewrite.txt")
    await git(clone, *COMMIT_IDENTITY_ARGS, "commit", "-m", "rewrite branch")
    await git(clone, "push", "--force", "origin", branch)
    foreign = await pull.remote_branch()
    await set_role_script(
        tmux_server, Role.LEADER, [{"kind": "accept" if accepted else "changes_requested"}]
    )
    fake_github.set_fields(1, headRefOid=foreign, statusCheckRollup=[_UNIT_PASS])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    if accepted:
        await wait_until(pull.waiting, WAIT_SECONDS)
        assert (
            await git(task_root(engine_env.project_root, pull.task.id), "rev-parse", "HEAD")
            == foreign
        )
        assert pull.store.latest_accepted_sha(pull.task.id, f"{URL_PREFIX}1") == foreign
        await pull.stop()
    else:
        await pull.until(pull.flow.done)
        assert pull.escalated()
        assert (
            await git(task_root(engine_env.project_root, pull.task.id), "rev-parse", "HEAD")
            == original
        )
        assert await pull.remote_branch() == foreign


async def test_operator_can_keep_rejected_foreign_commits_with_a_revised_goal(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    foreign = await _push_external_fix(engine_env, pull)
    await set_role_script(tmux_server, Role.LEADER, [{"kind": "changes_requested"}])
    fake_github.set_fields(1, headRefOid=foreign, statusCheckRollup=[_UNIT_PASS])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await pull.until(pull.flow.done)
    assert pull.escalated()
    await pull.answer("keep: accept the external approach")
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert "accept the external approach" in engine_env.tasks.require(pull.task.id).request
    assert pull.store.latest_accepted_sha(pull.task.id, f"{URL_PREFIX}1") == foreign
    await pull.stop()


async def test_operator_can_explicitly_replace_rejected_foreign_commits(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    original = await pull.remote_branch()
    foreign = await _push_external_fix(engine_env, pull)
    await set_role_script(tmux_server, Role.LEADER, [{"kind": "changes_requested"}])
    fake_github.set_fields(1, headRefOid=foreign, statusCheckRollup=[_UNIT_PASS])
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await pull.until(pull.flow.done)
    assert pull.escalated()
    assert await pull.remote_branch() == foreign
    await pull.answer("replace")
    await wait_until(lambda: pull.store.foreign_head(pull.task.id) is None, WAIT_SECONDS)
    assert await pull.remote_branch() == original
    assert "Operator revised goal" not in engine_env.tasks.require(pull.task.id).request
    if not pull.flow.done():
        await pull.stop()


async def test_already_addressed_check_does_not_block_and_posts_no_reply(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    old_head = await _start_failed_round(pull, fake_github, [_FAIL])
    new_head = await _push_external_fix(engine_env, pull)
    assert new_head != old_head
    fake_github.set_fields(1, headRefOid=new_head, statusCheckRollup=[_UNIT_PASS])
    await pull.dispatch()
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(pull.waiting, WAIT_SECONDS)
    assert not pull.escalated()
    assert pull.replies() == []
    assert await pull.remote_branch() == new_head
    assert analysis_prompts(engine_env, pull.task.id) == []
    assert _rework_prompts(engine_env, pull.task.id) == []
    assert pull.store.active(pull.task.id) is None


async def test_mixed_address_and_already_addressed_repairs_only_address(
    engine_env: EngineEnv,
    fake_github: FakeGitHub,
    tmux_server: TmuxServer,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    pull = await open_pull(engine_env, fake_github, tmp_path_factory)
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    head = await _start_failed_round(pull, fake_github, [_FAIL, _FINAL_FAIL])
    fake_github.set_fields(1, headRefOid=head, statusCheckRollup=[_UNIT_PASS, _FINAL_FAIL])
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision("check-0", "address")),
            verdict("accept", "check-0"),
        ],
    )
    await pull.dispatch()
    await pull.until(pull.flow.done)
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    assert not pull.escalated()
    assert pull.replies() == []
    assert await pull.remote_branch() != head
    [repair] = pull.store.check_rounds(pull.task.id, f"{URL_PREFIX}1")
    assert repair.published_sha is not None
    assert repair.verified_sha is not None
    rework = _rework_prompts(engine_env, pull.task.id)
    assert len(rework) == 1
    snapshot = _rework_snapshot(rework[-1])
    assert [failure["name"] for failure in snapshot["failures"]] == ["integration tests"]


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
    original = await _start_failed_round(pull, fake_github, [_FAIL])
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)
    published = await pull.remote_branch()
    assert published != original
    fake_github.set_fields(
        1, headRefOid=published, mergeable="CONFLICTING", statusCheckRollup=[_UNIT_PASS]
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
    fake_github.set_fields(1, headRefOid=published, statusCheckRollup=[_UNIT_PASS])
    await pull.poll_again()
    await pull.restart()
    await pull.poll_again()
    assert not pull.escalated()

    fake_github.set_fields(1, headRefOid=reintegrated, statusCheckRollup=[_FAIL])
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
        1, headRefOid=first, mergeable="CONFLICTING", statusCheckRollup=[_UNIT_PASS]
    )
    await pull.until(pull.flow.done)
    assert engine_env.tasks.require(pull.task.id).status is Status.QUEUED

    await _move_base(engine_env, pull, "base moved twice\n")
    second = await _reintegrate(pull, fake_github)
    assert second not in (first, original)
    fake_github.set_fields(1, headRefOid=first, statusCheckRollup=[_UNIT_PASS])
    await pull.poll_again()
    await pull.poll_again()
    assert not pull.escalated()

    fake_github.set_fields(1, headRefOid=second, statusCheckRollup=[_FAIL])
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
    fake_github.set_fields(1, headRefOid=pushed, statusCheckRollup=[_FAIL])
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
    fake_github.set_fields(1, headRefOid=reintegrated, statusCheckRollup=[_FAIL])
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
    foreign = await _push_external_fix(engine_env, pull)
    assert foreign != reintegrated
    fake_github.set_fields(1, headRefOid=foreign, statusCheckRollup=[_FAIL])
    await pull.until(pull.flow.done)
    pending = pull.store.foreign_head(pull.task.id)
    assert pending is not None
    assert pending.foreign_sha == foreign
    assert await pull.remote_branch() == foreign
    await pull.stop()


def _latest_escalation_packet(engine_env: EngineEnv) -> str:
    escalation = fetch_open_escalations(engine_env.connection)[-1]
    return (engine_env.project_root / escalation.packet_path).read_text()
