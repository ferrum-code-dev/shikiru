"""PR feedback rounds end to end: fake `gh`, a bare remote and fake agents."""

from __future__ import annotations

import asyncio
import itertools
from typing import TYPE_CHECKING, Any

from shikiru.domain.commands import AnswerResolution, ResolutionKind, Resolve
from shikiru.domain.escalation import transition_for_resolution
from shikiru.domain.events import EventKind
from shikiru.domain.reports import REPORT_KIND_FILENAME, ReportKind
from shikiru.domain.scheduling import WaitReason
from shikiru.domain.steps import Transition
from shikiru.domain.tasks import EscalationReason, Mode, Role, Status, Step
from shikiru.engine.events import REPORT_KIND_FIELD
from shikiru.engine.feedback_intake import FeedbackIntake
from shikiru.engine.handlers.escalations import ResolveHandler
from shikiru.engine.history import ReportHistory
from shikiru.engine.integration import PullRequest
from shikiru.engine.pull_request_auto_merge import AutoMergeReconciler, PullRequestAutoMerge
from shikiru.paths import run_dir, task_root
from shikiru.process import SubprocessRunner
from shikiru.store.escalations import EscalationStore, fetch_open_escalations
from shikiru.store.events import EventLog
from shikiru.store.feedback import FeedbackStore
from shikiru.store.runnerless import RunnerlessStore
from shikiru.workspace.base_refs import FetchedBaseRefs, LocalBaseSync
from shikiru.workspace.git import Git
from shikiru.workspace.github import GitHub
from tests.support.clock import FakeClock
from tests.support.engine import build_fault_reporter, pr_poll_seconds, set_role_script
from tests.support.escalations import handler_context
from tests.support.flow import build_flow, build_flow_task, flow_settings, init_project_repo
from tests.support.git_repo import COMMIT_IDENTITY_ARGS, GIT_COMMAND_TIMEOUT
from tests.support.github import (
    MergeStyle,
    add_bare_remote,
    comment_node,
    merge_on_remote,
    review_node,
    thread_node,
)
from tests.support.waiting import stop_engine, wait_until, wait_until_advancing

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    import pytest

    from shikiru.clock import Clock
    from shikiru.config.settings import PullRequestFeedbackScope, Settings
    from shikiru.domain.tasks import Task
    from tests.support.engine import EngineEnv
    from tests.support.github import FakeGitHub
    from tests.support.tmux import TmuxServer

WAIT_SECONDS = 60
_SLOT = 1
RUNNER = SubprocessRunner()
REVIEW = "R1"
THREAD = "T1"
_WORK_ID = "w1"
_REMOTE_NAME = "origin"
OTHER_COMMIT = "someone else"
_TASK_FILE = "task.txt"
BASE_FILE = "base.txt"
_ADDRESS = "address"
_ACCEPT = "accept"
_CHANGES_REQUESTED = "changes_requested"
_REPLY_MARKER = "shikiru-feedback"
_COMMENT_ID = 11
_GIT = "git"
_GIT_TIMEOUT = 10
_REV_PARSE = "rev-parse"
_VERIFY = "--verify"
_QUIET = "--quiet"
_MERGE_BASE = "merge-base"
_IS_ANCESTOR = "--is-ancestor"
_MAIN = "main"


def decision(source_id: str, action: str, **overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "source_id": source_id,
        "action": action,
        "points": ["the point"],
        "detail": "the detail",
        "reply": f"reply to {source_id}",
    }
    if action == _ADDRESS:
        fields["work_id"] = _WORK_ID
    fields.update(overrides)
    return fields


def feedback_analysis(*decisions: dict[str, Any]) -> dict[str, Any]:
    has_work = any(decision["action"] == _ADDRESS for decision in decisions)
    return {
        "kind": "report",
        "report": {
            "summary": "analysed",
            "work": [{"id": _WORK_ID, "instruction": "make the change"}] if has_work else [],
            "decisions": list(decisions),
        },
    }


def verdict(decision: str, *reply_ids: str) -> dict[str, Any]:
    report: dict[str, Any] = {
        "decision": decision,
        "summary": "verified",
        "replies": [{"source_id": source_id, "reply": "final"} for source_id in reply_ids],
    }
    if decision == _ACCEPT:
        report["commit_subject"] = "feat: verify feedback"
        report["pr_description"] = (
            "Updated change.\n\n## What changed and why\nFeedback addressed.\n\n## Task\nSee task."
        )
    if decision == _CHANGES_REQUESTED:
        report["issues"] = [{"severity": "major", "description": "still wrong"}]
    return {"kind": "report", "report": report}


class FeedbackPull:
    """One task's flow on a fake pull request with a bare remote, restarted like the engine does."""

    def __init__(
        self,
        env: EngineEnv,
        settings: Settings,
        github: FakeGitHub,
        remote_dir: Path,
        task: Task,
        *,
        clock: FakeClock,
        auto_merge: PullRequestAutoMerge | None,
    ) -> None:
        self.env = env
        self.settings = settings
        self.github = github
        self.remote_dir = remote_dir
        self.task = task
        self.clock = clock
        self.cleanup: Callable[[Task], Awaitable[None]]
        self.store = FeedbackStore(env.connection)
        self.events = EventLog(env.connection, env.clock)
        self.auto_merge = auto_merge
        self.reconciler = (
            None
            if auto_merge is None
            else AutoMergeReconciler(
                auto_merge=auto_merge,
                tasks=env.tasks,
                faults=build_fault_reporter(self.events, env.clock, settings),
                clock=self.clock,
                settings=settings.orchestration,
            )
        )
        self._command_ids = itertools.count(1)
        self.flow = self._start(resumed=True)

    def _start(self, *, resumed: bool) -> asyncio.Task[None]:
        env = self.env
        fetched = FetchedBaseRefs(
            Git(RUNNER, command_timeout=GIT_COMMAND_TIMEOUT),
            env.project_root,
            self.settings.repo.remote,
            fetch_timeout=self.settings.orchestration.network.fetch_timeout_seconds,
        )
        github = GitHub(RUNNER)
        faults = build_fault_reporter(self.events, env.clock, self.settings)
        strategy = PullRequest(
            git=Git(RUNNER, command_timeout=GIT_COMMAND_TIMEOUT),
            github=github,
            clock=self.clock,
            tasks=env.tasks,
            events=self.events,
            project_root=env.project_root,
            remote=self.settings.repo.remote,
            base_refs=fetched,
            local_base=LocalBaseSync(
                Git(RUNNER, command_timeout=GIT_COMMAND_TIMEOUT), env.project_root
            ),
            faults=faults,
            settings=self.settings.orchestration,
            feedback=FeedbackIntake(
                github=github,
                store=self.store,
                events=self.events,
                faults=faults,
                project_root=env.project_root,
                scope=self.settings.orchestration.pr_feedback,
            ),
            auto_merge=self.auto_merge,
            reruns=RunnerlessStore(env.connection, self.events),
        )
        built = build_flow(
            env,
            self.settings,
            turn_clock=FakeClock(self.clock.now()),
            strategy=strategy,
            base_refs=fetched,
            feedback_store=self.store,
            auto_merge=self.auto_merge,
        )
        assert built.cleanup is not None
        self.cleanup = built.cleanup
        return asyncio.create_task(built.flow.run(self.task.id, resumed=resumed))

    async def stop(self) -> None:
        await stop_engine(self.flow, self.clock)

    async def restart(self) -> None:
        await self.stop()
        if self.auto_merge is not None:
            auto_merge = make_auto_merge(
                self.env, enabled=True, settings=self.settings, clock=self.clock
            )
            assert auto_merge is not None
            self.auto_merge = auto_merge
            self.reconciler = AutoMergeReconciler(
                auto_merge=auto_merge,
                tasks=self.env.tasks,
                faults=build_fault_reporter(self.events, self.env.clock, self.settings),
                clock=self.clock,
                settings=self.settings.orchestration,
            )
        self.flow = self._start(resumed=True)

    async def dispatch(self) -> None:
        """Admit the queued task the way the scheduler does, then run its flow again."""
        queued = self.env.tasks.require(self.task.id)
        assert queued.status is Status.QUEUED
        assert queued.slot is None
        self._admit()

    def _admit(self, *, resumed: bool = True) -> None:
        queued = self.env.tasks.require(self.task.id)
        self.env.tasks.apply_transition(
            queued.id, Transition.stay(queued, step=queued.step, status=Status.INTEGRATING)
        )
        self.env.tasks.set_slot(queued.id, _SLOT)
        self.flow = self._start(resumed=resumed)

    async def await_poll(self, views: int) -> None:
        await wait_until(
            lambda: self.github.views() >= views and self.clock.has_pending_sleep(), WAIT_SECONDS
        )

    async def poll_again(self) -> None:
        views = self.github.views() + 1

        def polled() -> bool:
            if self.github.views() < views and self.clock.has_pending_sleep():
                self.clock.advance(pr_poll_seconds())
            return self.github.views() >= views and self.clock.has_pending_sleep()

        await wait_until(polled, WAIT_SECONDS)

    async def until(self, condition: Any) -> None:
        await wait_until_advancing(
            self.clock, condition, WAIT_SECONDS, step_seconds=pr_poll_seconds()
        )

    async def sweep_auto_merge(self) -> None:
        assert self.reconciler is not None
        await self.reconciler.sweep()

    def waiting(self) -> bool:
        current = self.env.tasks.require(self.task.id)
        return (
            current.status is Status.INTEGRATING
            and current.slot is None
            and current.wait_reason == WaitReason.PR_OPEN.value
        )

    def handled(self) -> bool:
        return bool(self.events.since(0, kinds=[EventKind.FEEDBACK_HANDLED], task_id=self.task.id))

    def escalated(self) -> bool:
        return self.env.tasks.require(self.task.id).status is Status.ESCALATED

    def retry(self, reason: EscalationReason) -> None:
        escalation = fetch_open_escalations(self.env.connection)[-1]
        assert escalation.reason is reason
        EscalationStore(self.env.connection, self.env.clock).settle_open(
            self.task.id, ResolutionKind.RETRY.value
        )
        escalated = self.env.tasks.require(self.task.id)
        resolved = transition_for_resolution(
            escalated, reason, step=Step.INTEGRATE, resolution=ResolutionKind.RETRY
        )
        self.env.tasks.apply_transition(self.task.id, resolved)
        self._admit()

    async def answer(self, text: str) -> None:
        """Resolve the open feedback question with `text` and admit the task again."""
        [escalation] = fetch_open_escalations(self.env.connection)
        assert escalation.reason is EscalationReason.FEEDBACK_NEEDS_OPERATOR
        await ResolveHandler(
            handler_context(self.env.connection, self.env.clock, self.env.project_root)
        ).handle(
            Resolve(
                escalation_id=escalation.id,
                resolution=AnswerResolution(text=text),
                command_id=next(self._command_ids),
            )
        )
        self._admit(resumed=False)

    def turn_kinds(self) -> list[str]:
        started = self.events.since(0, kinds=[EventKind.TURN_STARTED], task_id=self.task.id)
        return [str(event.data[REPORT_KIND_FIELD]) for event in started]

    def escalation_question(self) -> str:
        [escalation] = fetch_open_escalations(self.env.connection)
        return escalation.headline + (self.env.project_root / escalation.packet_path).read_text()

    def comments(self) -> list[str]:
        record = self.github.pull_requests()[0]
        threads = [c["body"] for t in record["reviewThreads"] for c in t["comments"]]
        return [*threads, *(c["body"] for c in record["conversationComments"])]

    def replies(self) -> list[str]:
        return [body for body in self.comments() if _REPLY_MARKER in body]

    def thread_replies(self, thread_id: str) -> list[str]:
        record = self.github.pull_requests()[0]
        [thread] = [found for found in record["reviewThreads"] if found["id"] == thread_id]
        return [c["body"] for c in thread["comments"] if _REPLY_MARKER in c["body"]]

    async def remote_branch(self) -> str:
        assert self.task.repo is not None
        return await git(self.remote_dir, "rev-parse", self.task.repo.branch)

    async def request_changes(self, *, with_thread: bool = True) -> None:
        sha = await self.remote_branch()
        threads = (
            [thread_node(THREAD, [comment_node(1, _COMMENT_ID, "rename it", review_id=REVIEW)])]
            if with_thread
            else []
        )
        self.github.set_fields(
            1,
            headRefOid=sha,
            reviews=[review_node(1, REVIEW, "CHANGES_REQUESTED", body="please fix")],
            reviewThreads=threads,
        )


OPERATOR_DECISION_HEADING = "## Decision from the Operator on the previous questions"


def analysis_prompts(env: EngineEnv, task_id: str) -> list[str]:
    """Return the prompts of every feedback analysis turn of `task_id`, oldest first."""
    turn_dirs = sorted((run_dir(env.project_root, task_id) / "turns").iterdir())
    return [
        (turn_dir / "prompt.md").read_text()
        for turn_dir in turn_dirs
        if (turn_dir / REPORT_KIND_FILENAME).read_text().strip()
        == ReportKind.FEEDBACK_ANALYSIS.value
    ]


def operator_decision_section(prompt: str) -> str:
    """Return the text of the prompt's Operator decision section, or an empty string."""
    start = prompt.find(OPERATOR_DECISION_HEADING)
    if start == -1:
        return ""
    body = prompt[start + len(OPERATOR_DECISION_HEADING) :]
    end = body.find("\n## ")
    return body if end == -1 else body[:end]


async def git(repo_dir: Path, *args: str) -> str:
    result = await RUNNER.run([_GIT, *args], timeout=_GIT_TIMEOUT, cwd=repo_dir, check=True)
    return result.stdout.strip()


async def open_pull(
    env: EngineEnv,
    github: FakeGitHub,
    tmp_path_factory: pytest.TempPathFactory,
    *,
    max_iterations: int | None = None,
    task_commit: bool = False,
    pr_feedback: PullRequestFeedbackScope | None = None,
    auto_merge: bool = False,
    auto_merge_attempts: int | None = None,
    runnerless_rerun: bool = False,
) -> FeedbackPull:
    settings = (
        flow_settings(pr_feedback=pr_feedback)
        if max_iterations is None
        else flow_settings(max_iterations=max_iterations, pr_feedback=pr_feedback)
    )
    if runnerless_rerun:
        orchestration = settings.orchestration.model_copy(update={"pr_rerun_runnerless": True})
        settings = settings.model_copy(update={"orchestration": orchestration})
    if auto_merge_attempts is not None:
        network = settings.orchestration.network.model_copy(
            update={"poll_attempts": auto_merge_attempts}
        )
        orchestration = settings.orchestration.model_copy(update={"network": network})
        settings = settings.model_copy(update={"orchestration": orchestration})
    await init_project_repo(env.project_root)
    remote_dir = tmp_path_factory.mktemp("remote") / "origin.git"
    await add_bare_remote(env.project_root, remote_dir, settings.repo.remote)
    task = await build_flow_task(env, mode=Mode.IMPLEMENT)
    if task_commit:
        worktree = task_root(env.project_root, task.id)
        (worktree / _TASK_FILE).write_text("task\n")
        await git(worktree, "add", _TASK_FILE)
        await git(worktree, *COMMIT_IDENTITY_ARGS, "commit", "-m", "task work")
    clock = FakeClock(env.clock.now())
    pull = FeedbackPull(
        env,
        settings,
        github,
        remote_dir,
        task,
        clock=clock,
        auto_merge=make_auto_merge(env, enabled=auto_merge, settings=settings, clock=clock),
    )
    await pull.await_poll(1)
    assert pull.waiting()
    return pull


def make_auto_merge(
    env: EngineEnv,
    *,
    enabled: bool,
    settings: Settings,
    clock: Clock,
) -> PullRequestAutoMerge | None:
    if not enabled:
        return None
    return PullRequestAutoMerge(
        github=GitHub(RUNNER),
        events=EventLog(env.connection, env.clock),
        feedback=FeedbackStore(env.connection),
        tasks=env.tasks,
        project_root=env.project_root,
        metadata_of=ReportHistory(env.project_root).pull_request_metadata,
        clock=clock,
        faults=build_fault_reporter(EventLog(env.connection, env.clock), clock, settings),
        settings=settings.orchestration,
    )


LOCAL_FILE = "local.txt"


async def script_round(pull: FeedbackPull, tmux_server: TmuxServer) -> None:
    await pull.request_changes()
    await set_role_script(
        tmux_server,
        Role.LEADER,
        [
            feedback_analysis(decision(REVIEW, "disagree"), decision(THREAD, "address")),
            verdict("accept", REVIEW, THREAD),
            verdict("accept", REVIEW, THREAD),
        ],
    )
    await set_role_script(tmux_server, Role.IMPLEMENTER, [{"kind": "accept"}])
    await pull.until(pull.flow.done)


async def publish_round(pull: FeedbackPull, tmux_server: TmuxServer) -> None:
    await script_round(pull, tmux_server)
    await pull.dispatch()
    await wait_until(lambda: pull.handled() and pull.waiting(), WAIT_SECONDS)


async def lose_checkpoint_of(pull: FeedbackPull, column: str) -> None:
    pull.env.connection.execute(f"""
        CREATE TRIGGER lose_checkpoint BEFORE UPDATE OF {column} ON feedback_rounds
        BEGIN SELECT RAISE(ABORT, 'checkpoint lost'); END
    """)
    await pull.dispatch()
    await wait_until(pull.flow.done, WAIT_SECONDS)
    pull.env.connection.execute("DROP TRIGGER lose_checkpoint")


async def land_remotely(pull: FeedbackPull, style: MergeStyle) -> None:
    assert pull.task.repo is not None
    merged = await merge_on_remote(pull.remote_dir, "main", pull.task.repo.branch, style)
    pull.github.merge(1, merged)


async def task_state(pull: FeedbackPull) -> tuple[bool, str | None]:
    assert pull.task.repo is not None
    root = pull.env.project_root
    branch = pull.task.repo.branch
    present = task_root(root, pull.task.id).exists()
    exists = await RUNNER.run(
        [_GIT, _REV_PARSE, _VERIFY, _QUIET, f"refs/heads/{branch}"],
        timeout=_GIT_TIMEOUT,
        cwd=root,
    )
    return present, exists.stdout.strip() or None


async def on_remote_base(pull: FeedbackPull, commit: str) -> bool:
    result = await RUNNER.run(
        [_GIT, _MERGE_BASE, _IS_ANCESTOR, commit, _MAIN],
        timeout=_GIT_TIMEOUT,
        cwd=pull.remote_dir,
    )
    return result.returncode == 0
