"""Run one PR feedback round: analyse, rework, verify, publish and reply, resumably."""

from __future__ import annotations

from typing import TYPE_CHECKING, NoReturn

from shikiru.domain.check_repair import CheckFailure
from shikiru.domain.commands import EVENT_TEXT_KEY, ResolutionKind
from shikiru.domain.events import EventKind
from shikiru.domain.feedback import (
    FeedbackInput,
    FeedbackSnapshot,
    FeedbackSourceKind,
    FeedbackStep,
    next_feedback_step,
    operator_questions,
    publishable_replies,
)
from shikiru.domain.feedback_rounds import (
    SHORT_SHA_LENGTH,
    Alignment,
    FeedbackReply,
    FeedbackRound,
    FeedbackStage,
    PublicationAction,
    ReplyState,
    align_with_remote,
    describe_checks,
    fixed_source_ids,
    plan_publication,
    reply_body,
    reply_marker,
)
from shikiru.domain.foreign_heads import ForeignHeadStage
from shikiru.domain.reports import (
    DECISION_ACCEPT,
    DECISION_CHANGES_REQUESTED,
    DECISION_ESCALATE,
    STATUS_COMPLETED,
    FeedbackAction,
    FeedbackAnalysis,
    FeedbackRework,
    FeedbackVerdict,
    ReportKind,
    Verdict,
    task_commit_subject,
)
from shikiru.domain.tasks import EscalationReason, Role
from shikiru.engine.integration import (
    PUBLISHED_BASE_KEY,
    PUBLISHED_TIP_KEY,
    FeedbackPending,
    IntegrationBlocked,
    IntegrationHeld,
    PullRequestClosed,
    describe_pr_stall,
    pushed_head,
)
from shikiru.errors import InvariantError, ShikiruError
from shikiru.paths import task_root
from shikiru.prompts.renderer import PromptName
from shikiru.workspace.github import PullRequestState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

    from shikiru.config.settings import OrchestrationConfig
    from shikiru.domain.foreign_heads import ForeignHeadRound
    from shikiru.domain.tasks import Task
    from shikiru.engine.integration import IntegrationMetadata
    from shikiru.engine.pull_request_auto_merge import PullRequestAutoMerge
    from shikiru.engine.step_runner import StepRunner
    from shikiru.store.events import EventLog
    from shikiru.store.feedback import FeedbackStore
    from shikiru.store.tasks import TaskStore
    from shikiru.workspace.git import Git
    from shikiru.workspace.github import GitHub, PullRequestComment, PullRequestStatus, ReviewThread

type PreparePublication = Callable[[Task], Awaitable[Task]]
type ReplayForeign = Callable[[Task, str, str, str], Awaitable[Task]]

_SOURCE_LINK = "{id}: {url}"
_SOURCE_LINK_SEPARATOR = "; "
_QUESTION_SEPARATOR = "\n"
_EXHAUSTED = "feedback on {url} is not resolved after {attempts} implementation attempts ({links})"
_REJECTED = "the feedback changes on {url} were rejected: {issues} ({links})"
_ISSUE_SEPARATOR = "; "
_IMPLEMENTER_STOPPED = "the feedback rework on {url} stopped: {question} ({links})"
_NEEDS_OPERATOR = "feedback on {url} needs the Operator: {questions} ({links})"
_QUESTION_ITEM = "{id}: {question}"
_ESCALATED_BY_LEADER = "the Leader escalated feedback on {url}: {question} ({links})"
_DIVERGED = (
    "the remote branch {branch} of {url} holds commits the task branch does not "
    "(remote {remote_sha}, task {local_sha}); both sides are kept"
)
_REMOTE_MOVED = (
    "the remote branch {branch} of {url} moved to {remote_sha} while the round expected "
    "{expected}; both sides are kept"
)
_PUSH_FAILED = "publishing {branch} for {url} failed: {error}"
_DESCRIPTION_FAILED = "updating the description of {url} failed: {error}"
_REPLY_FAILED = "replying to {source} on {url} failed: {error}"
_ALIGN_FAILED = "reading the remote branch {branch} of {url} failed: {error}"
_THREAD_MISSING = "the discussion {source} is no longer on {url}; its reply cannot be posted"
_NOTHING_VERIFIED = "{task} round {round} has no verified tip to publish"
_ROUND_VANISHED = "{task} lost its feedback round while it ran"
_NO_ANALYSIS = "{task} round {round} reached {stage} without an analysis"
_REMOTE_REF = "+refs/heads/{branch}:refs/remotes/{remote}/{branch}"
_KEEP_PREFIX = "keep:"
_REPLACE_DECISION = "replace"


class FeedbackBlocked(IntegrationBlocked):
    """A feedback round cannot go on without the Operator."""


class FeedbackQuestion(FeedbackBlocked):
    """A feedback analysis asks the Operator questions; an answer lets the round analyse again."""

    reason = EscalationReason.FEEDBACK_NEEDS_OPERATOR


class ForeignHeadQuestion(FeedbackBlocked):
    """The Operator must choose whether to keep or replace foreign commits."""

    reason = EscalationReason.FEEDBACK_NEEDS_OPERATOR


class FeedbackSuperseded(Exception):
    """The pull request was merged, so its feedback needs no more work."""


class FeedbackRounds:
    """Run the persisted feedback round of a task's pull request.

    The Leader analyses and verifies, the Implementer makes the accepted changes, and this
    class publishes the verified commits and sends the verified replies itself.
    """

    def __init__(
        self,
        *,
        store: FeedbackStore,
        steps: StepRunner,
        github: GitHub,
        git: Git,
        tasks: TaskStore,
        events: EventLog,
        project_root: Path,
        remote: str,
        settings: OrchestrationConfig,
        presentation: Callable[[Task], IntegrationMetadata],
        auto_merge: PullRequestAutoMerge | None = None,
    ) -> None:
        """Run turns through `steps`, publish to `remote` of `project_root`, and reply via `github`.

        `settings.max_iterations` bounds the implementation attempts of one round. `presentation`
        gives the accepted subject that titles the pull request once the round's changes are sent.
        With `auto_merge`, a round first withdraws any auto-merge request, and cannot proceed if
        the withdrawal is not confirmed.
        """
        self._store = store
        self._steps = steps
        self._github = github
        self._git = git
        self._tasks = tasks
        self._events = events
        self._project_root = project_root
        self._remote = remote
        self._settings = settings
        self._presentation = presentation
        self._auto_merge = auto_merge

    def pending(self, task_id: str) -> bool:
        """Return whether `task_id` has an unfinished feedback round."""
        return self._store.active(task_id) is not None

    def foreign_pending(self, task_id: str) -> bool:
        """Return whether a foreign head is awaiting analysis or adoption."""
        return self._store.foreign_head(task_id) is not None

    async def run_foreign(
        self, task: Task, replay: ReplayForeign, publish: PreparePublication
    ) -> None:
        """Analyse and adopt an observed foreign head without discarding local work."""
        active = self._store.foreign_head(task.id)
        if active is None:
            return
        self._require_not_held(task.id)
        if not await self._foreign_is_open(active):
            return
        if active.stage is ForeignHeadStage.PUBLISH:
            await publish(task)
            self._store.discard_foreign_head(task.id)
            return
        branch = self._branch(task)
        replaying = active.stage in (ForeignHeadStage.REPLAY, ForeignHeadStage.REPLAY_VERIFY)
        if not replaying and not await self._check_foreign_remote(active, branch):
            return
        task_dir = task_root(self._project_root, task.id)
        local = await self._git.rev_parse(task_dir, branch)
        already_aligned = local == active.foreign_sha
        in_progress = await self._git.is_rebase_in_progress(task_dir)
        if not in_progress and await self._git.status_porcelain(task_dir):
            message = f"{task.id} has uncommitted work; preserving it"
            raise FeedbackBlocked(message)
        if replaying:
            await self._replay_foreign(task, active, replay, publish)
            return
        if local != active.previous_sha and not already_aligned:
            prior_in_local = await self._git.merge_base_is_ancestor(
                task_dir, active.previous_sha, local
            )
            replayed = bool(active.local_sha) and await self._git.merge_base_is_ancestor(
                task_dir, active.foreign_sha, local
            )
            if not prior_in_local and not replayed:
                message = f"{task.id} has unrelated local commits; preserving them"
                raise FeedbackBlocked(message)
        await self._analyse_foreign(task, active)
        active = self._store.foreign_head(task.id)
        if active is None:
            message = f"{task.id} lost its foreign-head round"
            raise InvariantError(message)
        await self._finish_analysed_foreign(
            task, active, replay, publish, local=local, already_aligned=already_aligned
        )

    async def _finish_analysed_foreign(
        self,
        task: Task,
        active: ForeignHeadRound,
        replay: ReplayForeign,
        publish: PreparePublication,
        *,
        local: str,
        already_aligned: bool,
    ) -> None:
        branch = self._branch(task)
        task_dir = task_root(self._project_root, task.id)
        self._require_not_held(task.id)
        if not await self._check_foreign_remote(active, branch):
            return
        if active.stage is ForeignHeadStage.REPLACE:
            await self._replace_foreign(task, active, branch, local)
            return
        if local != active.previous_sha and not already_aligned:
            if active.local_sha and await self._git.merge_base_is_ancestor(
                task_dir, active.foreign_sha, local
            ):
                await self._publish_foreign_replay(task, active, publish)
                return
            self._store.start_foreign_replay(task.id, local)
            replay_round = self._store.foreign_head(task.id)
            if replay_round is None:
                message = f"{task.id} lost its foreign-head round"
                raise InvariantError(message)
            await self._replay_foreign(task, replay_round, replay, publish)
            return
        await self._adopt_foreign(task, active, local, already_aligned)

    async def _adopt_foreign(
        self, task: Task, active: ForeignHeadRound, local: str, already_aligned: bool
    ) -> None:
        task_dir = task_root(self._project_root, task.id)
        if not already_aligned:
            if await self._git.merge_base_is_ancestor(task_dir, local, active.foreign_sha):
                await self._git.merge_ff_only(task_dir, active.foreign_sha)
            else:
                await self._git.reset_hard(task_dir, active.foreign_sha)
        self._finish_foreign_adoption(active)

    def _finish_foreign_adoption(self, active: ForeignHeadRound) -> None:
        self._store.update_feedback_after_foreign(
            active.task_id, active.previous_sha, active.foreign_sha
        )
        self._store.finish_foreign_head(active.task_id, active.pull_request_url, active.foreign_sha)

    async def _replay_foreign(
        self,
        task: Task,
        active: ForeignHeadRound,
        replay: ReplayForeign,
        publish: PreparePublication,
    ) -> None:
        if active.stage is ForeignHeadStage.REPLAY:
            task = await replay(task, active.previous_sha, active.foreign_sha, active.local_sha)
            self._store.set_foreign_head_stage(task.id, ForeignHeadStage.REPLAY_VERIFY)
        task_dir = task_root(self._project_root, task.id)
        local = await self._git.rev_parse(task_dir, self._branch(task))
        patch = await self._git.diff_patch(task_dir, f"{active.foreign_sha}..{local}", ())
        removed = await self._git.diff_patch(
            task_dir, f"{active.previous_sha}..{active.foreign_sha}", ()
        )
        context = (
            f"Previous accepted head: {active.previous_sha}\nForeign head: {active.foreign_sha}\n"
            f"Original local tip: {active.local_sha}\n"
            f"Replayed local tip: {local}\nReview the replay for restored work removed by "
            f"the foreign head and for compatibility with the task.\n"
            f"Foreign diff:\n{removed}\nReplay diff:\n{patch}"
        )
        _, outcome = await self._steps.run_report_turn(
            task,
            role=Role.LEADER,
            template=PromptName.FOREIGN_HEAD,
            kind=ReportKind.FOREIGN_HEAD,
            conflict_context=context,
        )
        if not isinstance(outcome, Verdict) or outcome.decision != DECISION_ACCEPT:
            self._ask_foreign_operator(task, active)
        latest = await self._git.fetch_remote_branch(
            self._project_root,
            self._remote,
            self._branch(task),
            timeout=self._settings.network.fetch_timeout_seconds,
        )
        if latest is None:
            message = f"remote branch {self._branch(task)} no longer exists"
            raise FeedbackBlocked(message)
        if latest != active.foreign_sha:
            self._finish_foreign_adoption(active)
            self._store.start_foreign_head(
                task.id, active.pull_request_url, latest, active.foreign_sha
            )
            raise FeedbackPending
        await self._publish_foreign_replay(task, active, publish)

    async def _publish_foreign_replay(
        self, task: Task, active: ForeignHeadRound, publish: PreparePublication
    ) -> None:
        if self.pending(task.id):
            self._finish_foreign_adoption(active)
        else:
            self._store.publish_foreign_replay(task.id, active.pull_request_url, active.foreign_sha)
            await publish(task)
            self._store.discard_foreign_head(task.id)

    async def _foreign_is_open(self, active: ForeignHeadRound) -> bool:
        status = await self._github.pull_request_status(self._project_root, active.pull_request_url)
        if status.state is PullRequestState.CLOSED:
            raise PullRequestClosed(active.pull_request_url)
        if status.state is PullRequestState.MERGED:
            self._store.discard_foreign_head(active.task_id)
            return False
        return True

    async def _check_foreign_remote(self, active: ForeignHeadRound, branch: str) -> bool:
        remote = await self._git.fetch_remote_branch(
            self._project_root,
            self._remote,
            branch,
            timeout=self._settings.network.fetch_timeout_seconds,
        )
        if remote is None:
            message = f"remote branch {branch} no longer exists"
            raise FeedbackBlocked(message)
        if active.stage is ForeignHeadStage.REPLACE and remote == active.decision:
            self._store.finish_foreign_head(active.task_id, active.pull_request_url, remote)
            return False
        if remote != active.foreign_sha:
            if remote in self._store.known_heads(active.task_id, active.pull_request_url):
                self._store.discard_foreign_head(active.task_id)
            else:
                self._store.start_foreign_head(
                    active.task_id, active.pull_request_url, remote, active.previous_sha
                )
            raise FeedbackPending
        return True

    async def _analyse_foreign(self, task: Task, active: ForeignHeadRound) -> None:
        task_dir = task_root(self._project_root, task.id)
        if active.stage is ForeignHeadStage.ANALYSIS:
            ancestor = await self._git.merge_base_is_ancestor(
                task_dir, active.previous_sha, active.foreign_sha
            )
            commits = await self._git.log_oneline(
                task_dir, f"{active.previous_sha}..{active.foreign_sha}"
            )
            dropped = await self._git.log_oneline(
                task_dir, f"{active.foreign_sha}..{active.previous_sha}"
            )
            patch = await self._git.diff_patch(
                task_dir, f"{active.previous_sha}..{active.foreign_sha}", ()
            )
            context = (
                f"Previous accepted head: {active.previous_sha}\n"
                f"Foreign head: {active.foreign_sha}\n"
                f"History rewritten: {not ancestor}\n"
                f"Foreign commits:\n"
                + "\n".join(commits)
                + "\nDropped commits:\n"
                + "\n".join(dropped)
                + f"\nDiff:\n{patch}"
            )
            _, outcome = await self._steps.run_report_turn(
                task,
                role=Role.LEADER,
                template=PromptName.FOREIGN_HEAD,
                kind=ReportKind.FOREIGN_HEAD,
                conflict_context=context,
            )
            if not isinstance(outcome, Verdict) or outcome.decision != DECISION_ACCEPT:
                self._ask_foreign_operator(task, active)
            self._store.set_foreign_head_stage(task.id, ForeignHeadStage.ADOPTION)
        elif active.stage is ForeignHeadStage.OPERATOR:
            self._decide_foreign(task, active)

    def _ask_foreign_operator(self, task: Task, active: ForeignHeadRound) -> NoReturn:
        events = self._events.since(0, task_id=task.id)
        marker = str(events[-1].id) if events else "0"
        self._store.set_foreign_head_stage(task.id, ForeignHeadStage.OPERATOR, marker)
        message = (
            f"Foreign commits on {active.pull_request_url} contradict the task or "
            "remove required work. Answer 'keep: <revised goal>' to keep them and "
            "change the goal, or 'replace' to replace them."
        )
        raise ForeignHeadQuestion(message)

    def _decide_foreign(self, task: Task, active: ForeignHeadRound) -> None:
        answers = self._events.since(
            int(active.decision), task_id=task.id, kinds=(EventKind.ESCALATION_RESOLVED,)
        )
        answer = next(
            (
                event.data.get(EVENT_TEXT_KEY, "")
                for event in reversed(answers)
                if event.data.get("resolution") == ResolutionKind.ANSWER.value
            ),
            "",
        )
        if (
            isinstance(answer, str)
            and answer.startswith(_KEEP_PREFIX)
            and answer[len(_KEEP_PREFIX) :].strip()
        ):
            self._store.keep_foreign_head(task.id, answer[len(_KEEP_PREFIX) :].strip())
            return
        if answer == _REPLACE_DECISION:
            self._store.set_foreign_head_stage(
                task.id, ForeignHeadStage.REPLACE, active.previous_sha
            )
            return
        message = "Answer 'keep: <revised goal>' or 'replace' to choose what happens to the commits"
        raise ForeignHeadQuestion(message)

    async def _replace_foreign(
        self, task: Task, active: ForeignHeadRound, branch: str, local: str
    ) -> None:
        target = active.local_sha or active.previous_sha
        if local != target:
            await self._git.reset_hard(task_root(self._project_root, task.id), target)
            local = target
        self._store.set_foreign_head_stage(task.id, ForeignHeadStage.REPLACE, local)
        try:
            await self._git.push(self._project_root, self._remote, branch, lease=active.foreign_sha)
        except ShikiruError:
            await self._check_foreign_remote(active, branch)
            raise
        base = await self._git.merge_base(
            task_root(self._project_root, task.id), self._base_ref(task), local
        )
        self._store.finish_foreign_head(task.id, active.pull_request_url, local)
        self._events.append(
            EventKind.FEEDBACK_PUBLISHED,
            task_id=task.id,
            message=f"{task.id} replaced the foreign pull request head",
            data={
                "url": active.pull_request_url,
                PUBLISHED_TIP_KEY: local,
                PUBLISHED_BASE_KEY: base,
            },
        )

    async def run(self, task: Task, prepare: PreparePublication) -> None:
        """Carry `task`'s unfinished round as far as it goes.

        A round that waited for the Operator resumes where it stopped with a fresh attempt
        budget. `prepare` rebases the branch before publication and returns the current task.
        Raises `FeedbackBlocked` when the Operator must decide, `PullRequestClosed` when the
        pull request closed unmerged, and `IntegrationHeld` when the task is held.
        """
        active = self._store.active(task.id)
        if active is None:
            return
        if self._auto_merge is not None:
            await self._auto_merge.withdraw(task.id, active.pull_request_url)
        if active.blocked:
            self._store.reset_after_retry(active.id, active.stage)
        try:
            await self._advance(task, prepare)
        except FeedbackSuperseded:
            return

    async def _advance(self, task: Task, prepare: PreparePublication) -> None:
        current = task
        while (active := self._store.active(task.id)) is not None:
            self._require_not_held(task.id)
            status = await self._require_open(active)
            await self._notice_foreign_head(active, status)
            if (
                active.snapshot.failures
                and active.stage is FeedbackStage.ANALYSIS
                and not self._may_analyse(active, status)
            ):
                return
            if active.stage is FeedbackStage.REPLIES and not active.pr_description:
                self._store.set_stage(active.id, FeedbackStage.VERIFICATION)
                continue
            match active.stage:
                case FeedbackStage.ANALYSIS:
                    current = await self._analyse(current, active)
                case FeedbackStage.IMPLEMENTATION:
                    current = await self._implement(current, active)
                case FeedbackStage.VERIFICATION:
                    current = await self._verify(current, active)
                case FeedbackStage.PUBLICATION:
                    current = await self._publish(current, active, prepare)
                case FeedbackStage.REPLIES:
                    await self._reply(active)
                case _:
                    message = f"{task.id} round {active.id} is unfinished at {active.stage}"
                    raise InvariantError(message)

    async def _analyse(self, task: Task, active: FeedbackRound) -> Task:
        current, outcome = await self._steps.run_report_turn(
            task,
            role=Role.LEADER,
            template=PromptName.FEEDBACK_ANALYSIS,
            kind=ReportKind.FEEDBACK_ANALYSIS,
            feedback=FeedbackInput(snapshot=active.snapshot),
        )
        if not isinstance(outcome, FeedbackAnalysis):
            message = f"{task.id} feedback analysis produced no analysis"
            raise InvariantError(message)
        await self._notice_foreign_head(active, await self._require_open(active))
        if active.snapshot.failures:
            nonrepair = [
                decision
                for decision in outcome.decisions
                if decision.action not in (FeedbackAction.ADDRESS, FeedbackAction.ALREADY_ADDRESSED)
            ]
            if nonrepair:
                self._store.save_analysis(active.id, outcome, FeedbackStage.ANALYSIS)
                reason = _ISSUE_SEPARATOR.join(decision.detail for decision in nonrepair)
                raise self._blocked(
                    active,
                    f"check repair on {active.pull_request_url} stopped: "
                    f"{reason}; {self._source_links(active)}",
                )
        match next_feedback_step(outcome):
            case FeedbackStep.ESCALATE:
                self._store.save_analysis(active.id, outcome, FeedbackStage.ANALYSIS)
                questions = _QUESTION_SEPARATOR.join(
                    _QUESTION_ITEM.format(id=source_id, question=question)
                    for source_id, question in operator_questions(outcome)
                )
                raise self._blocked(
                    active,
                    _NEEDS_OPERATOR.format(
                        url=active.pull_request_url,
                        questions=questions,
                        links=self._source_links(active),
                    ),
                    error=FeedbackQuestion,
                )
            case FeedbackStep.IMPLEMENT:
                if active.snapshot.failures:
                    remote = await self._observed_head(active)
                    if remote != active.expected_remote_sha:
                        raise self._blocked(
                            active,
                            _REMOTE_MOVED.format(
                                branch=self._branch(current),
                                url=active.pull_request_url,
                                remote_sha=remote,
                                expected=active.expected_remote_sha,
                            ),
                        )
                self._require_not_held(active.task_id)
                await self._align_with_remote(current, active)
                self._store.save_analysis(active.id, outcome, FeedbackStage.IMPLEMENTATION)
            case FeedbackStep.VERIFY:
                self._store.save_analysis(active.id, outcome, FeedbackStage.VERIFICATION)
        return current

    async def _implement(self, task: Task, active: FeedbackRound) -> Task:
        analysis = self._analysis_of(active)
        limit = self._settings.max_iterations
        if active.attempts >= limit:
            raise self._blocked(
                active,
                _EXHAUSTED.format(
                    url=active.pull_request_url,
                    attempts=active.attempts,
                    links=self._source_links(active),
                ),
            )
        current, outcome = await self._steps.run_report_turn(
            task,
            role=Role.IMPLEMENTER,
            template=PromptName.FEEDBACK_REWORK,
            kind=ReportKind.FEEDBACK_REWORK,
            feedback=FeedbackInput(snapshot=active.snapshot, analysis=analysis),
        )
        if not isinstance(outcome, FeedbackRework):
            message = f"{task.id} feedback rework produced no rework report"
            raise InvariantError(message)
        if outcome.status != STATUS_COMPLETED:
            raise self._blocked(
                active,
                _IMPLEMENTER_STOPPED.format(
                    url=active.pull_request_url,
                    question=outcome.question,
                    links=self._source_links(active),
                ),
            )
        self._store.complete_implementation(
            active.id, active.attempts + 1, describe_checks(outcome.tests)
        )
        return current

    async def _verify(self, task: Task, active: FeedbackRound) -> Task:
        analysis = self._analysis_of(active)
        final_round = active.attempts >= self._settings.max_iterations
        tip = await self._git.rev_parse(task_root(self._project_root, task.id), self._branch(task))
        current, outcome = await self._steps.run_report_turn(
            task,
            role=Role.LEADER,
            template=PromptName.FEEDBACK_VERIFY,
            kind=ReportKind.FEEDBACK_VERDICT,
            feedback=FeedbackInput(
                snapshot=active.snapshot, analysis=analysis, final_round=final_round, tip=tip
            ),
        )
        if not isinstance(outcome, FeedbackVerdict):
            message = f"{task.id} feedback verification produced no verdict"
            raise InvariantError(message)
        links = self._source_links(active)
        if outcome.decision == DECISION_ACCEPT:
            if not outcome.pr_description.strip():
                raise self._blocked(
                    active, f"{task.id} feedback verification has no pull request description"
                )
            replies = publishable_replies(active.snapshot, analysis, outcome)
            if analysis.work:
                self._store.save_verified(
                    active.id,
                    sha=tip,
                    replies=replies,
                    stage=FeedbackStage.PUBLICATION,
                    pr_description=outcome.pr_description,
                )
            else:
                self._store.save_verified(
                    active.id,
                    sha=tip,
                    replies=replies,
                    stage=FeedbackStage.REPLIES,
                    planned=self._planned_replies(active, replies, None),
                    pr_description=outcome.pr_description,
                )
        elif outcome.decision == DECISION_CHANGES_REQUESTED and analysis.work:
            self._store.set_stage(active.id, FeedbackStage.IMPLEMENTATION)
        elif outcome.decision == DECISION_ESCALATE and outcome.escalation is not None:
            raise self._blocked(
                active,
                _ESCALATED_BY_LEADER.format(
                    url=active.pull_request_url, question=outcome.escalation.question, links=links
                ),
            )
        else:
            issues = _ISSUE_SEPARATOR.join(issue.description for issue in outcome.issues)
            raise self._blocked(
                active,
                _REJECTED.format(
                    url=active.pull_request_url, issues=issues or outcome.summary, links=links
                ),
            )
        return current

    async def _publish(
        self, task: Task, active: FeedbackRound, prepare: PreparePublication
    ) -> Task:
        await self._require_accepted_head(active)
        await self._notice_foreign_head(active, await self._require_open(active))
        verified = active.verified_sha
        if verified is None:
            message = _NOTHING_VERIFIED.format(task=task.id, round=active.id)
            raise InvariantError(message)
        if active.snapshot.failures and verified == active.expected_remote_sha:
            raise self._blocked(
                active, f"check repair produced no new commit: {self._source_links(active)}"
            )
        task_dir = task_root(self._project_root, task.id)
        branch = self._branch(task)
        remote_head = await self._observed_head(active)
        local_tip = await self._git.rev_parse(task_dir, branch)
        if remote_head == verified and local_tip == verified:
            await self._published(task, active, verified)
            return task
        self._require_not_held(active.task_id)
        current = await prepare(task)
        tip = await self._git.rev_parse(task_dir, branch)
        if tip != verified:
            self._store.set_stage(active.id, FeedbackStage.VERIFICATION)
            return current
        self._require_not_held(task.id)
        remote_head = await self._observed_head(active)
        match plan_publication(
            expected=active.expected_remote_sha, remote_head=remote_head, local_tip=tip
        ):
            case PublicationAction.REMOTE_MOVED:
                await self._queue_moved_head(active, remote_head)
            case PublicationAction.PUSH:
                await self._prepared(task, active, tip)
                await self._push(active, branch, active.expected_remote_sha)
            case PublicationAction.ALREADY_PUBLISHED:
                pass
        await self._published(task, active, tip)
        return current

    async def _push(self, active: FeedbackRound, branch: str, lease: str) -> None:
        remote = await self._git.fetch_remote_branch(
            self._project_root,
            self._remote,
            branch,
            timeout=self._settings.network.fetch_timeout_seconds,
        )
        if remote != lease:
            await self._queue_moved_head(active, remote)
        try:
            await self._git.push(self._project_root, self._remote, branch, lease=lease)
        except ShikiruError as error:
            remote = await self._git.fetch_remote_branch(
                self._project_root,
                self._remote,
                branch,
                timeout=self._settings.network.fetch_timeout_seconds,
            )
            if remote != lease:
                await self._queue_moved_head(active, remote)
            raise self._blocked(
                active,
                _PUSH_FAILED.format(branch=branch, url=active.pull_request_url, error=error),
            ) from error

    async def _queue_moved_head(self, active: FeedbackRound, head: str | None) -> None:
        if head is None:
            raise self._blocked(active, f"remote branch of {active.pull_request_url} is missing")
        previous = self._store.latest_accepted_sha(active.task_id, active.pull_request_url)
        if previous is None:
            previous = pushed_head(self._events, active.task_id, active.pull_request_url)
        if previous is None:
            raise self._blocked(active, f"{active.task_id} has no accepted pull request head")
        if self._auto_merge is not None:
            await self._auto_merge.withdraw(active.task_id, active.pull_request_url)
        self._store.start_foreign_head(active.task_id, active.pull_request_url, head, previous)
        raise FeedbackPending

    async def _prepared(self, task: Task, active: FeedbackRound, sha: str) -> None:
        base_sha = await self._git.merge_base(
            task_root(self._project_root, task.id), self._base_ref(task), sha
        )
        self._events.append(
            EventKind.FEEDBACK_PREPARED,
            task_id=active.task_id,
            message=f"{active.task_id} prepared {sha[:SHORT_SHA_LENGTH]} for the feedback",
            data={
                "url": active.pull_request_url,
                "round": active.id,
                PUBLISHED_TIP_KEY: sha,
                PUBLISHED_BASE_KEY: base_sha,
            },
        )

    async def _published(self, task: Task, active: FeedbackRound, sha: str) -> None:
        base_sha = await self._git.merge_base(
            task_root(self._project_root, task.id), self._base_ref(task), sha
        )
        self._store.save_published(active.id, sha)
        self._events.append(
            EventKind.FEEDBACK_PUBLISHED,
            task_id=active.task_id,
            message=f"{active.task_id} published {sha[:SHORT_SHA_LENGTH]} for the feedback",
            data={
                "url": active.pull_request_url,
                "round": active.id,
                PUBLISHED_TIP_KEY: sha,
                PUBLISHED_BASE_KEY: base_sha,
            },
        )
        self._store.plan_replies(
            active.id, self._planned_replies(active, active.verified_replies, sha)
        )

    def _planned_replies(
        self, active: FeedbackRound, replies: dict[str, str], fixed_sha: str | None
    ) -> list[FeedbackReply]:
        analysis = self._analysis_of(active)
        fixed: set[str] = fixed_source_ids(analysis) if fixed_sha is not None else set()
        planned: list[FeedbackReply] = []
        for source in active.snapshot.sources:
            reply = replies.get(source.id)
            if reply is None:
                continue
            marker = reply_marker(active.task_id, active.id, source.id)
            body = reply_body(
                reply=reply,
                marker=marker,
                review_url=source.url if source.kind is FeedbackSourceKind.REVIEW_BODY else None,
                fixed_sha=fixed_sha if source.id in fixed else None,
                checks=active.checks,
            )
            planned.append(
                FeedbackReply(
                    round_id=active.id,
                    source_id=source.id,
                    kind=source.kind,
                    marker=marker,
                    body=body,
                )
            )
        return planned

    async def _reply(self, active: FeedbackRound) -> None:
        self._require_not_held(active.task_id)
        subject = self._presentation(self._tasks.require(active.task_id)).subject
        title = task_commit_subject(subject, active.task_id)
        try:
            await self._github.edit_pull_request(
                self._project_root, active.pull_request_url, title=title, body=active.pr_description
            )
        except ShikiruError as error:
            raise self._blocked(
                active, _DESCRIPTION_FAILED.format(url=active.pull_request_url, error=error)
            ) from error
        for reply in self._store.replies(active.id):
            if reply.state is ReplyState.SENT:
                continue
            self._require_not_held(active.task_id)
            await self._require_open(active)
            await self._send(active, reply)
        self._store.set_stage(active.id, FeedbackStage.HANDLED)
        self._events.append(
            EventKind.FEEDBACK_HANDLED,
            task_id=active.task_id,
            message=f"{active.task_id} answered the feedback on {active.pull_request_url}",
            data={"url": active.pull_request_url, "round": active.id},
        )

    async def _send(self, active: FeedbackRound, reply: FeedbackReply) -> None:
        url = active.pull_request_url
        try:
            thread = await self._thread_of(active, reply)
            if reply.state is ReplyState.SENDING:
                found = await self._find(url, reply, thread)
                if found is not None:
                    self._store.set_reply_state(
                        active.id, reply.source_id, ReplyState.SENT, found.url
                    )
                    return
            self._require_not_held(active.task_id)
            await self._require_open(active)
            self._store.set_reply_state(active.id, reply.source_id, ReplyState.SENDING)
            posted = await self._post(url, reply, thread)
        except PullRequestClosed, FeedbackBlocked:
            raise
        except ShikiruError as error:
            raise self._blocked(
                active,
                _REPLY_FAILED.format(source=reply.source_id, url=url, error=error),
            ) from error
        self._store.set_reply_state(active.id, reply.source_id, ReplyState.SENT, posted.url)

    async def _thread_of(self, active: FeedbackRound, reply: FeedbackReply) -> ReviewThread | None:
        if reply.kind is not FeedbackSourceKind.DISCUSSION:
            return None
        feedback = await self._github.pull_request_feedback(
            self._project_root, active.pull_request_url
        )
        self._end_unless_open(active, feedback.state)
        for thread in feedback.threads:
            if thread.id == reply.source_id:
                return thread
        raise self._blocked(
            active,
            _THREAD_MISSING.format(source=reply.source_id, url=active.pull_request_url),
        )

    async def _find(
        self, url: str, reply: FeedbackReply, thread: ReviewThread | None
    ) -> PullRequestComment | None:
        if thread is not None:
            return await self._github.find_thread_reply(
                self._project_root, url, thread=thread, marker=reply.marker
            )
        return await self._github.find_conversation_comment(
            self._project_root, url, marker=reply.marker
        )

    async def _post(
        self, url: str, reply: FeedbackReply, thread: ReviewThread | None
    ) -> PullRequestComment:
        if thread is not None:
            return await self._github.reply_to_thread(
                self._project_root, url, thread=thread, body=reply.body
            )
        return await self._github.post_conversation_comment(
            self._project_root, url, body=reply.body
        )

    async def _align_with_remote(self, task: Task, active: FeedbackRound) -> None:
        await self._require_accepted_head(active)
        task_dir = task_root(self._project_root, task.id)
        branch = self._branch(task)
        expected = active.expected_remote_sha
        try:
            await self._git.fetch(
                self._project_root,
                self._remote,
                _REMOTE_REF.format(branch=branch, remote=self._remote),
                timeout=self._settings.network.fetch_timeout_seconds,
            )
            alignment = align_with_remote(
                remote_in_local=await self._git.merge_base_is_ancestor(task_dir, expected, branch),
                local_in_remote=await self._git.merge_base_is_ancestor(task_dir, branch, expected),
            )
            if alignment is Alignment.FAST_FORWARD:
                self._require_not_held(active.task_id)
                await self._git.merge_ff_only(task_dir, expected)
        except ShikiruError as error:
            raise self._blocked(
                active,
                _ALIGN_FAILED.format(branch=branch, url=active.pull_request_url, error=error),
            ) from error
        if alignment is Alignment.DIVERGED:
            raise self._blocked(
                active,
                _DIVERGED.format(
                    branch=branch,
                    url=active.pull_request_url,
                    remote_sha=expected,
                    local_sha=await self._git.rev_parse(task_dir, branch),
                ),
            )

    async def _require_accepted_head(self, active: FeedbackRound) -> None:
        known = self._store.known_heads(active.task_id, active.pull_request_url)
        legacy = pushed_head(self._events, active.task_id, active.pull_request_url)
        if active.expected_remote_sha not in known and active.expected_remote_sha != legacy:
            await self._queue_moved_head(active, active.expected_remote_sha)

    async def _observed_head(self, active: FeedbackRound) -> str:
        feedback = await self._github.pull_request_feedback(
            self._project_root, active.pull_request_url
        )
        self._end_unless_open(active, feedback.state)
        return feedback.head_sha

    async def _require_open(self, active: FeedbackRound) -> PullRequestStatus:
        status = await self._github.pull_request_status(self._project_root, active.pull_request_url)
        self._end_unless_open(active, status.state)
        return status

    async def _notice_foreign_head(self, active: FeedbackRound, status: PullRequestStatus) -> None:
        head = status.head_sha
        if head is None:
            return
        if active.stage is FeedbackStage.PUBLICATION and head == active.verified_sha:
            prepared = self._events.since(
                0, task_id=active.task_id, kinds=(EventKind.FEEDBACK_PREPARED,)
            )
            if any(
                event.data.get("round") == active.id and event.data.get(PUBLISHED_TIP_KEY) == head
                for event in prepared
            ):
                return
        known = self._store.known_heads(active.task_id, active.pull_request_url)
        legacy = pushed_head(self._events, active.task_id, active.pull_request_url)
        if head in known or head == legacy:
            return
        await self._queue_moved_head(active, head)

    def _may_analyse(self, active: FeedbackRound, status: PullRequestStatus) -> bool:
        if status.checks_pending:
            return False
        if not status.checks_failing:
            self._store.end_without_repair(active.id, status.head_sha)
            return False
        if status.evidence_error or not status.head_sha or not status.failing_checks:
            evidence = describe_pr_stall(status, expired=False)
            if evidence is None:
                evidence = f"check evidence unavailable on {active.pull_request_url}"
            message = f"check repair on {active.pull_request_url} stopped: {evidence}"
            self._store.set_blocked(active.id, blocked=True)
            raise FeedbackBlocked(message)
        current = FeedbackSnapshot(
            pull_request_url=active.pull_request_url,
            head_sha=status.head_sha,
            failures=[
                CheckFailure(
                    name=check.name,
                    result=check.result,
                    kind=check.kind,
                    details_url=check.details_url,
                )
                for check in status.failing_checks
            ],
        )
        if current == active.snapshot:
            return True
        self._store.end_without_repair(active.id, status.head_sha)
        return False

    def _end_unless_open(self, active: FeedbackRound, state: PullRequestState) -> None:
        if state is PullRequestState.OPEN:
            return
        self._store.set_stage(active.id, FeedbackStage.ABANDONED)
        if state is PullRequestState.CLOSED:
            raise PullRequestClosed(active.pull_request_url)
        raise FeedbackSuperseded

    def _require_not_held(self, task_id: str) -> None:
        current = self._tasks.get(task_id)
        if current is None:
            message = _ROUND_VANISHED.format(task=task_id)
            raise InvariantError(message)
        if current.held:
            raise IntegrationHeld

    def _blocked(
        self,
        active: FeedbackRound,
        question: str,
        *,
        error: type[FeedbackBlocked] = FeedbackBlocked,
    ) -> FeedbackBlocked:
        if active.snapshot.failures:
            evidence = self._source_links(active)
            if evidence not in question:
                question = f"{question}; {evidence}"
        self._store.set_blocked(active.id, blocked=True)
        return error(question)

    def _analysis_of(self, active: FeedbackRound) -> FeedbackAnalysis:
        if active.analysis is None:
            message = _NO_ANALYSIS.format(task=active.task_id, round=active.id, stage=active.stage)
            raise InvariantError(message)
        return active.analysis

    def _source_links(self, active: FeedbackRound) -> str:
        if active.snapshot.failures:
            failures = _SOURCE_LINK_SEPARATOR.join(
                f"{failure.name} ({failure.result}, {failure.kind}) "
                f"{failure.details_url or '(no detail link)'}"
                for failure in active.snapshot.failures
            )
            return f"head {active.snapshot.head_sha}; {failures}"
        return _SOURCE_LINK_SEPARATOR.join(
            _SOURCE_LINK.format(id=source.id, url=source.url) for source in active.snapshot.sources
        )

    def _base_ref(self, task: Task) -> str:
        if task.repo is None:
            message = f"{task.id} has no task branch"
            raise InvariantError(message)
        return task.repo.base_ref

    def _branch(self, task: Task) -> str:
        if task.repo is None:
            message = f"{task.id} has no task branch"
            raise InvariantError(message)
        return task.repo.branch
