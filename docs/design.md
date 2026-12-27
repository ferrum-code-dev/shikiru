# Design

Shikiru is a local coordinator for coding agents. It turns Operator requests into tasks, runs a
fixed development/review workflow and integrates accepted changes. Agents propose results through
structured reports; engine code validates them and decides what can happen next. The
[README](../README.md) describes the complete user-facing capability set and operating commands.

## Participants and terms

| Term | Meaning |
| --- | --- |
| Operator | The person submitting work, configuring policy, resolving decisions and intervening in sessions. |
| Leader | The agent role for triage, planning, implementation consultation and review. |
| Implementer | The agent role that changes code, verifies its changes, updates selected trackers and repairs integration conflicts. |
| Helper | A headless support role that reconstructs a missing report or classifies an unrecognized failure; it cannot approve work or choose workflow transitions. |
| Engine | One asynchronous orchestration process per project, protected by a project lock. |
| Task / escalation | A persisted request (`T-n`) and a decision requiring Operator input (`E-n`). |
| Agent / rung / ladder | A provider CLI plugin; one agent/model/effort choice; an ordered sequence of those choices. Roles are responsibilities, so they may use the same agent or different agents. |
| Turn / session / slot | One prompted agent execution; its resumable provider conversation; capacity for one running task. A session can span multiple turns. |

Built-in agent plugins are Claude Code (`claude`), OpenAI Codex (`codex`), Meta Muse Code
(`muse`) and Google Antigravity CLI (`agy`). They provide the shared agent capabilities through
provider-specific command-line tools.

The project is one committed Git repository. Each task receives its own branch and worktree under
`.shikiru/worktrees/`, keeping concurrent task files separate. Project discovery never climbs out of
that directory, so a command run inside a task worktree names its owning project with `--project`. Tracker files are optional project
plans/checklists included in agent context and updated as work proceeds. When a project configures no
trackers, every prompt shows the untracked `<project root>/.shikiru/plans/` folder instead of a
`Trackers:` line and passes that folder to every agent turn as an extra writable directory. A plan
turn then writes the full plan to `<plans>/<task id>.md` and makes no commit, and retention never
removes the folder or its files. Optional ignored caches
are cloned into worktrees using copy-on-write; unsupported filesystems produce a warning and no
cache clone. Neither worktrees nor cache cloning are a sandbox.

## Components and authority

```mermaid
flowchart LR
    O[Operator: CLI, dashboard or MCP] --> C[Durable command queue]
    C --> E[Project engine]
    E --> A[Agent plugins: Leader, Implementer, Helper]
    A --> R[Reports and observed signals]
    R --> E
    E --> G[Git worktrees and integration]
    E --> S[SQLite state and events]
    S --> O
```

Operator services are shared by CLI, Textual/tmux dashboard and stdio MCP. Readers expose stored
state and collected evidence; mutations enter a typed durable command queue. An acknowledgement
records whether a command is pending, applied or rejected, not whether its task is complete. Submit
allocates the task ID at enqueue time. The engine owns task-state transitions; UI clients and
agents do not directly choose state changes.

SQLite records tasks, holds, dependencies, commands, events, agent runs/sessions, escalations,
quota and recovery facts. Turn directories under `.shikiru/runs/` contain prompts, facts, reports,
streams and diagnostics. Git is the authority for branches, commits, cleanliness and integration;
agent statements about Git are not accepted as a substitute for observed repository facts.

## Workflow

1. **Triage:** Leader selects an implementation or planning route and task complexity. Explicit
   submission mode skips triage; supplied complexity or role overrides take precedence.
   When the request names no concrete symptom, scope or evidence source, or points to state
   the agents cannot read, the Leader escalates with a question instead; the engine resolves
   it as an Operator decision before any Implementer runs. Answering it re-runs triage
   with the decision in context.
2. **Plan route:** Leader commits planning/tracker changes. A request to execute the plan can emit
   follow-up tasks with dependencies; a planning-only request need not emit work. The plan task
   integrates its changes. Follow-up tasks are scheduled when their dependencies are satisfied.
3. **Implement route:** Implementer changes the task worktree and reports its changes/checks.
   Questions can go to Leader consultation; unresolved judgment becomes an escalation.
4. **Review:** Leader accepts, requests rework, escalates, or supersedes the task with replacement
   tasks. Rework consumes a bounded iteration budget and may promote the Implementer level or
   advance its legacy ladder.
   Supersession repoints dependents to replacement work rather than silently dropping it.
5. **Integration:** Engine rebases accepted work onto the selected base and applies the configured
   strategy. Conflicts invoke bounded Implementer repair and Leader verification. Completion is
   recorded only after integration settles; an open PR is still unfinished work.

Each turn receives the request, relevant earlier reports, Operator messages and workspace facts.
A report must match the expected schema and allowed outcomes. Accepting or superseding a task with
uncommitted work or the wrong checked-out task branch is rejected by engine checks. This validates
the workflow contract; it does not establish the correctness of the implementation or its tests.

Submitting the report is the turn's completion handoff, for every agent plugin. Prompts tell the
agent to finish all work, checks and background tasks first and submit last. When the engine sees
a new valid report for the current attempt (the atomically written `report.json`, replaced since
the attempt began and passing its schema and feedback contract), the agent gets
`[orchestration] report_grace_seconds` to end its own turn, so an ordinary agent keeps its final
usage and message. After the grace period the engine stops the turn through `Turn.stop()`, drains
the stream within `shutdown_seconds`, and only then validates the report and runs the workflow and
Git checks as for any completed turn. An agent that lingers on background tasks after submitting
therefore costs at most the grace period instead of stalling the turn. The report check runs after
every non-terminal signal and every poll tick, so a chatty agent cannot postpone it.

The agent's own terminal signal wins over the handoff, whether it was already waiting or arrives
while the stream drains: a genuine failure, such as quota or authentication, is handled as a
failed turn even when a valid report exists, and a normal end is taken as is. A stop that merely
interrupts the process produces no terminal, so the turn then ends as completed. If the stream
does not end within `shutdown_seconds` of the stop, shutdown is unconfirmed: the turn is treated as
stalled and the report is not consumed, so the existing recovery path continues the work. An
invalid, partial or stale report never triggers the stop: the turn continues, stalls, nudges or
fails as before. An error from stopping propagates as the turn's error. The session stays
resumable. When shutdown is confirmed and the agent sent no terminal signal, the engine records
the synthetic end in the role view log as a stopped turn, rendered as `turn ended (stopped)` to
tell it apart from a turn the agent ended itself as `turn ended`; a turn whose shutdown is not
confirmed stays stalled and is not marked ended.

Stopping is graceful for 10 seconds and then forcible. It ends the agent's process group, but a
detached subprocess that left the group is not guaranteed to be cleaned up, and a detached
subprocess that keeps the output pipe open leaves the stream unended, which is the stalled case
above. The engine offers no stronger process isolation.

## Scheduling, agent selection and recovery

The scheduler respects dependency completion, task priority, available parallel slots, task holds,
CPU/free-RAM dispatch gates and provider quota blocks. A cancelled prerequisite cancels dependent
queued work. Limits on dispatch do not cap resources already-running agent processes can consume.
`[orchestration.timeouts] max_quota_wait` is the time in seconds to wait for the current quota
scope before switching; its default is 300 seconds (5 minutes). A running turn whose block deadline
is within that limit waits in its slot and keeps its session. For a longer block, it selects an eligible rung
in a different quota scope. If none is available, it returns to `queued` with wait reason `quota`,
keeps its step and worktree, and releases its slot. A manual rung pin is retained on quota: the task
waits for its pinned scope instead of moving automatically. A queued task also waits when no eligible
rung is free. It resumes when a candidate becomes available, and waits again if the provider refuses
it again. Existing quota escalations remain open until the Operator resolves them.

The engine probes blocked scopes for early release. Without a usable probe, it retries at the block
deadline; an unknown reset uses the standard probe delay. For candidates in first-free selection,
the earliest candidate deadline provides the wake time for each blocked role; when both roles are
blocked, the later role deadline gates dispatch. A requeue-requested probe holds a queued
reroute until it completes, so a reading that releases the block keeps the task on its rung. Routine
refreshes do not delay a reroute. Each transition into a queued quota wait emits one notification
through tmux and the configured notification command.

A quota scope is the key a block and its windows are stored under: the agent's name, or
`<agent>:<group>` for a plugin that splits its quota by model group. Antigravity CLI reports two
groups, so its scopes are `agy:gemini` (Gemini and Orchestrator models) and `agy:claude-gpt` (Claude
and GPT models). A rung whose model is in no known family, such as the `default` rung, takes the
agent-wide scope `agy`. A block on a group leaves the other group's rungs eligible; a block on `agy`,
which a persisted block from before groups also is, holds every group; and a rung on `agy` is held
by any group block, so it is never a fallback while a group of that agent is blocked. Each
reading's windows are stored under their group's scope. A block on a group is released early only
by a reading observed after it that shows lower usage on the causing window than the refusal
reading and no exhausted window in that group; a block on `agy` requires every group to report
fresh, non-exhausted windows and lower usage on every causing window. One probe reads an agent's blocked
scopes together, so several blocks cost one `agy usage --json` read. The Antigravity CLI plugin
reports its usage windows after each successful or quota-failed turn, as other agents do. A failed
or timed-out usage read is recorded as an evidence fault and never fails the turn. The status
report shows all scopes of an agent under its name, so a normal turn leaves the Gemini and Claude/GPT windows visible and an exhausted turn leaves its used-up window and reset
time; per-scope reads for block logic stay scoped. A persisted quota block is a
prediction, not a lock. While a task waits on a block, in a turn's
quota wait or queued, including after an engine restart, the engine revalidates it every
`[orchestration.quota_refresh] interval_seconds` by asking the agent plugin's optional
`read_quota(since)` capability for a fresh reading. The capability is a blocking call: the engine
runs it on a daemon thread of its own, at most one per agent, and a read that never returns cannot
be interrupted, so it is neither replaced nor waited for. While it is outstanding, the agent's next
probe is refused as an `engine_fault` instead of starting another thread, and shutdown leaves it
behind without delaying process exit. Probes are supervised background work, never
part of the scheduling tick: a tick starts at most one probe per blocked agent, bounded by
`timeout_seconds` on the injected clock, and neither independent dispatch nor Operator command
acknowledgement waits for it. The probe's reading is consumed when it completes, and the next tick
sees the outcome. A probe whose block has since been replaced is cancelled and its reading dropped;
shutdown cancels every probe in flight. An Operator retry forces one revalidation. A block records
when it was set; before its deadline it is released early only when a reading observed after the
block, and newer than the refusal reading, shows strictly lower usage for the window(s) that caused
the block than the reading taken at the refusal, with no exhausted window in the fresh reading
(`domain.quota_blocks`). Causing windows are identified by matching the refusal reset time
(`until - QUOTA_MARGIN`, within tolerance) and being observed at or before the block (within
tolerance); older stored readings and post-block probes are never used as refusal baselines.
Without a refusal reading, or when the causing window cannot be identified, the block stays until
its deadline. A drop in another window never releases the block. While a block stays active, a
later non-releasing reading avoids overwriting an existing stored refusal reading of the causing
window (which therefore survives an engine restart), and is recorded otherwise (including when no
refusal reading is stored, so stale rows update and missing rows appear for the 100% display). A
repeated refusal during an active block replaces the refusal baseline with the new refusal's
reading. While a block is active, `shikiru
status` and the dashboard display the causing window as 100% used without persisting that 100%
value. Older samples, other quota buckets, null or missing
windows and the mere passing of an interval never release a block. A block's deadline and set time
are written in one transaction, and migrating a database repairs rows left half-written by earlier
versions: a deadline without a set time gets the upgrade time, so only a newer reading releases it,
and a set time without a deadline is dropped. A plugin without the capability, or a probe that
finds nothing newer, keeps the block until its deadline; a probe that fails or times out is an
`engine_fault` (and `engine_recovered` later), never silently ignored. The
Codex plugin answers from the `limit_id: codex` bucket of its rollouts: a trailing event of another
bucket with null windows does not replace the latest usable Codex reading.

Muse reports quota from `run.usage.allowance`: its `window` and `weekly` windows map to the `5h` and
`7d` quota windows, and `muse usage --json` supplies fresh readings. A failed turn is classified as
quota exhaustion when its message identifies a `429` quota or usage limit, or its reported allowance
has an exhausted window. The reset is the latest future instant supported by the exhausted allowance
windows, structured reset data or an ISO reset time in the message; without evidence it stays unknown.

With `[roles.implementer.levels]`, the Implementer has required, non-empty `low`, `normal` and
`high` pools in that order. A task starts at its complexity level. At step start, the engine selects
the first eligible rung in that pool, then in higher pools; it never borrows from a lower level.
A rung with a reset within `max_quota_wait` is eligible. Borrowing does not change the stored level,
and the chosen rung stays in use for the step until recovery moves it. The Leader uses first-free
selection from its ordered ladder in this mode. A low task can therefore use a high-level agent's
quota. After `escalate_after` rejections, rework promotes the Implementer one level and skips the
current agent/model/effort; at `high`, it advances to a distinct later rung in that pool. Promotion
stores rejected rungs on the task in `implementer_excluded_rungs`. A move to a higher level keeps
only the rung rejected at that move; a move within `high` appends the rejected rung to the stored
list. Later step starts, fallbacks and wakes skip those rungs, so promotion holds across steps, quota
requeues and engine restarts. If no
candidate is available because of quota, including quota mixed with authentication or outage
failures, the task waits. Authentication or outage alone follows its escalation policy.

Without levels, the Implementer uses its legacy complexity override or base ladder and the Leader
uses its legacy ladder selection. Legacy quota fallback prefers a later eligible different scope,
then an earlier one. A task-specific rung override selects its agent/model/effort from the next turn.
Same-provider sessions can resume; a provider change starts
a fresh session with handoff context from recorded work. Plugins own the actual resume and context
compaction behavior. Muse performs compaction internally using its context thresholds; its session
log records installed compactions, which the plugin maps to the shared `Compacted` signal after a
turn. The JSON stream itself has no compaction record. Antigravity CLI also compacts internally;
its `stream-json` carries `checkpoint` steps, which the plugin maps to `Compacted` and whose usage
counts toward the turn. A context-overflow failure is compacted with the native `/compact` prompt on the same conversation (`agy --conversation <id> -p /compact`, which records a `checkpoint` step) and the turn's prompt is retried once. A compaction that records no checkpoint, or fails, leaves the overflow as the turn's failure; a second overflow is not compacted again. The configured `compact_at_pct` is passed to every Antigravity CLI process
as the native `AGY_CLI_AUTO_COMPACT_OVERRIDE` percentage (`80%`), including resumed turns, Helper
calls and interactive take-over. Antigravity CLI models are base models with efforts: a rung's
`model` is the base ID and its `effort` is passed separately as `--effort`; a legacy
effort-suffixed name is rejected with its unified replacement. Its usage delta is priced as
API-equivalent for each reliably attributable transcript call, pricing the available categories. A
call without a logged cache-write count takes the stream's cache-write total left over by the logged
counts only when the stream reports cache writes on every usage step, the stream and transcript
cover the same calls, and exactly one call lacks a count; otherwise the call is priced with zero
cache writes, while the aggregate remains in reported usage. The unified base is used for the
OpenRouter lookup when the per-call variant has no exact price. A missing, unreadable or malformed
transcript adds no calls: the turn keeps any prior estimate and otherwise leaves the cost unknown. Antigravity CLI context occupancy is looked up, never estimated or configured. The first turn on a model with no stored window reads the window from `agy acp` over JSON-RPC on stdio: `initialize`, `session/new` and `session/set_model` with `<model>-<effort>` (the bare model for a rung without an effort). Only an accepted switch counts; the `size` of the next `usage_update` is the window, reported as `ContextWindowReported` and used by that same turn. Windows are per model, not per effort. The turn's `context_used_pct` is the input, cache-read and output tokens of its last model call in the session transcript, divided by the raw window (not the compaction ceiling), never cumulative usage. The lookup's session files are removed and its process stopped, on success and failure alike. A refused switch, a missing reply or a timeout is an `EvidenceFault`: the turn still runs and the window and share stay unknown. A runtime-default rung is not looked up, because its window cannot be attributed to a model.
Claude's context window is identified from
the model, never guessed from a model name or a default: each turn's result reports the window of
the model it ran on as `ContextWindowReported`, the engine stores it per agent and model, and the
next turn of that model receives it as `TurnSpec.context_window`. Claude compacts before a request
once that request reaches `compact_at_pct` of the window. Until a window has been reported, Claude
neither compacts before a request nor installs its in-turn hook; a context-overflow failure still
triggers one compaction and retry.

Recovery is explicit and bounded by failure type: unavailable providers receive backoff and
retries, quota follows the wait and fallback rules above, and stalls receive limited continuation
attempts. A quota failure's reset comes from, in order, the provider's
explicit reset value, its date text (`try again at Nov 4th, 2026 7:52 AM`, read in the host's local
zone because the provider prints local time; with no zone to establish it stays unknown), then the
reset of the windows reported exhausted. No evidence leaves the reset unknown and the wait bounded
by `QUOTA_PROBE`. A Codex failure message containing `at capacity` counts as
unavailability: retry using `[orchestration.retries]`'s initial delay, multiplier and maximum delay,
then advance to the next rung when its retry count is exhausted. The packaged policy uses 30 seconds,
a multiplier of 4, a 300-second cap and three retries, which gives delays of 30, 120 and 300 seconds.
The retry count can be set to zero for immediate ladder fallback and is capped at 20. These settings
are loaded when the engine starts; stop and restart it to apply changes. A later rung may use another
model on the same agent. Engine tick retries remain configured separately under
`[orchestration.faults]`.
An authentication error moves to an eligible different agent, preferring later rungs and then
earlier ones in the effective role ladder. Quota-blocked agents and agents whose authentication
or availability failed in the current recovery chain are skipped; failed authentication agents
cannot be revisited in that chain. If no eligible alternative remains, the engine escalates with
the authentication reason unless first-free selection also found a quota-blocked candidate; then it
waits for quota. After an authentication failure, later quota fallbacks in the same chain also skip agents whose availability retries were exhausted, so mixed failures cannot cycle.
Recovery-chain memory resets after the turn or an engine restart.
Unsupported/unclassified failures, missing
reports and exhausted limits produce visible decisions.
Helper can rebuild a missing report or classify an otherwise unknown failure, trying its own
ladder after call failures or unusable answers within one shared timeout. Its output is validated
before recovery uses it.

An escalation retains the question, evidence, what was tried and applicable resolutions. Every
escalation offers Send instructions: free text resumes the task and reaches the Leader's next turn.
Instructions return to Leader consultation, or to triage when it was interrupted; instructions on
a pull request feedback question return to that round's analysis. The Leader's response resumes
the interrupted workflow, including planning and integration. Agent-proposed options appear
first; Retry remains recommended for problems that need no guidance, including authentication and
quota problems. Accept-as-is and cancellation are offered only where applicable. An escalated or held task does not prevent independent eligible tasks from
progressing. Engine infrastructure faults are recorded and retried with backoff; repeated
unexpected faults can stop the engine instead of looping silently.

## Git integration and lifecycle

Local **merge** rebases the task branch, then fast-forwards a checked-out base or updates its ref
with an expected-old-value check. Dirty paths overlapping the incoming changes block integration;
blocked prerequisites are retried within a limit and then escalated. Task worktrees are checked
before integration so off-branch or uncommitted work is not silently discarded.

Task commits follow the target project's documented commit-message convention, using Conventional
Commits when none is documented, summarize each commit and carry a `Task: T-n` trailer. The merge
strategy preserves those commits and their fast-forward history. Squash uses the accepted Leader
report's whole-change subject and summary, adds the task ID to the subject and keeps the
`Shikiru-Task` and `Shikiru-Squashed-Tip` recovery trailers.

Local **squash** shares those preconditions, the serialized integration boundary and conflict
consultation. After the rebase it creates one commit of the task branch's complete tree on the
current base tip, titled with the accepted change's subject following the target project's
documented convention (or Conventional Commits when none is documented) and task ID, with its
whole-change summary in the body and carrying `Shikiru-Task` and `Shikiru-Squashed-Tip` trailers,
then fast-forwards a checked-out base or updates its ref with the same expected-old-value check; a
task whose tree equals the base's lands nothing. The original
branch is no longer an ancestor of the base, so the engine records the proposed landing before its
ref update and confirms it is on the base after restart. The checkpoint also records the task
branch tip used to build that landing; recovery verifies the branch still has that tip before it
can complete the task and remove its worktree. The branch-tip trailer identifies already landed
commits from earlier runs.

Every integration mode (merge, squash, pull request) persists in `TASK_DONE`, before cleanup, the
landed commit list, the integration label and the integrated file, insertion and deletion totals. A
pull request records opening evidence as progress, then derives its completion evidence from the
verified merge commit on the fetched destination. Result and Results derive from that evidence, so
an empty integration shows zero commits rather than falling back to earlier reports or facts. Only
records without these fields keep the previous derivation.

**Pull-request** mode pushes the rebased task branch and creates or adopts a GitHub PR through
`gh`. The Leader supplies a whole-change commit subject and description. The PR title is that
accepted subject followed by the task ID (`<subject> (T-n)`, the subject a local squash writes),
and title and description are refreshed together when adopting a PR and after each accepted
feedback or check repair round. Refreshing can overwrite a manually edited description. The engine polls
its state, requires the merge to land, fetches the base from `repo.remote`
and verifies the merge commit is on it. Before the task is marked done, the local base is synced to
that verified tip and `refs/remotes/<remote>/<base>` is advanced to the same tip. The sync only
fast-forwards: a checked-out base advances with `merge --ff-only --no-autostash` in its own
worktree, ignoring the branch's inherited merge options, and the advance is verified to reach the
tip; a base checked out nowhere moves by a compare-and-swap ref update. Local commits the remote base lacks, or
uncommitted changes in files the merge changes, block the sync, so nothing is reset or overwritten;
the task escalates as integration blocked, and an Operator retry completes the sync before done.
Dependent tasks start from the synced remote base. Conflicts, failed checks, closure and timeout are
handled explicitly. An open PR that conflicts with its base withdraws auto-merge and queues for
a slot to rebase, repair and verify; repeated conflicting polls are bounded. The recovery state
survives a restart, and a PR that closes or merges while queued is settled before publication.
The GitHub status adapter (`workspace.github`) retains failing check evidence
alongside the `checks_failing`/`checks_pending` booleans: the head the evidence describes, and for
each settled failure its name, result, available detail link and GitHub kind (`CheckRun` with
`name`/`conclusion`/`detailsUrl`, `StatusContext` with `context`/`state`/`targetUrl`; an absent
link stays absent). A check that has not completed keeps the PR waiting, so a failure is final only
while nothing is pending, and a conflict stays a conflict. A null result on a genuinely running check
stays pending; a null, empty or unrecognized result on a settled check is unavailable evidence, never
a pass. Missing or malformed retrieval (an
absent rollup, a malformed entry, an unavailable head, an unnamed failure or a settled check without
a recognized result) is visible as
`evidence_error` and forces `checks_failing`, so it is never read as a passing check. Missing
evidence escalates with the retrieval error. Once all checks settle, the engine records the head
and failures and starts a repair round, after any review feedback already waiting. The Leader
analyses the check evidence, the Implementer repairs actionable failures, and the Leader verifies
the result. A demonstrated external failure escalates with its reason and evidence. The verified
tip is rebased and verified again if needed, then published with the same expected-head lease and
restart reconciliation as feedback; no check repair posts review replies. A hold stops the round,
and closure or merge ends it. A remote head change blocks publication instead of overwriting it.
Before every check-repair analysis the round compares its frozen head and failures with the
current PR status. When the head moved or a rerun changed the failing runs, the round ends
without a repair and records the current head as observed. Normal check intake can then accept a
moved failing head even when an earlier repair was published, and starts a round on current
evidence; the Leader never analyses the stale snapshot. When the current checks are pending the
round waits in pull request polling without a slot or an auto-merge request; once they settle, the
polling flow queues the round to resume. When they pass the round ends without a repair and records
the head it passed on; later intake accepts that head, so a later failure is repaired.
Shikiru keeps an append-only record of every head it left each pull request on: each published round
commit, each head a round observed without repairing it, and each head an integration pushed on a
re-integration (after a conflict or an Operator retry), recorded before its `pr_opened` event. The
newest record is the accepted head, and checks run on it. While GitHub reports a head Shikiru
previously recorded, intake waits instead of escalating. A pushed head with no record, such as one
pushed before this rule, is accepted on the next poll when Shikiru's own `pr_opened` or published
event names it. An unknown head withdraws auto-merge and starts a persisted foreign-head round.
The Leader compares its commits and diff, including commits dropped by a rewrite, with the task
goal and acceptance criteria. An accepted head is adopted, by fast-forward or a clean reset for a
rewrite, and recorded before polling continues. If it contradicts the goal or drops required work,
the Operator can answer `keep: <revised goal>` to adopt it and change the goal, or `replace` to
authorize replacing it with a lease on the observed head. A head that moves during analysis starts a
new round. Unpublished task commits are replayed onto an accepted foreign head, with bounded
conflict repair and a further Leader review of the replay before publication. The replay starts
after the previous accepted head, so a rewritten branch does not silently regain older work.
When evidence is unavailable the round blocks with the current head and runs. A round that ends
without a repair is not an attempt and does not count toward the limit. A later failure starts a new round even on a previously repaired head, preserving earlier evidence
and publication history; a head that moved after the engine published is stopped as normal intake
stops it.

For settled GitHub Actions failures, runnerless recovery first matches each check to a job in its
workflow run and requires a cancelled job with both runner identity fields present but empty or null
(the runner ID can also be zero), and no steps. Other failures qualify only when their sole failed step and log establish that they report
cancelled or abandoned test shards, with no other errors. Every failing job of each selected run
must match the check evidence. Unknown or mixed evidence uses normal check handling. A newer run of
the same workflow for the PR or head is awaited. If none exists,
`orchestration.pr_rerun_runnerless` permits one rerun of failed jobs per head; it defaults to false
and requires GitHub Actions write permission. Actions read permission is needed for evidence.
The engine records the per-head reservation and `pr_runnerless_rerun` event atomically before any
GitHub write. The reservation survives restarts and event retention; an uncertain write is never
resent automatically. A repeated runnerless cancellation escalates with its evidence and states
that the retry was already requested. Ordinary test failures continue through check repair. A
schema migration adds the durable reservation table.

Each observed failing head consumes at most one round, recorded together with the resumable
workflow. Repeated polls or a restart do not start another for that head. After publication the
engine waits for the published head's checks to settle before another attempt; review feedback
published in the meantime moves that boundary to its newer tip. Exhaustion of
`orchestration.pr_check_max_attempts` (default 3, per project, 1–20) escalates with the latest
failure evidence and attempt count. Conflicts and the PR wait budget retain their existing
handling. Repository review and merge policy remain in force.

Operator views expose the repair: the task's `check_repair` (operator `TaskDetail` and dashboard
`TaskDetailView`, same data) records the active attempt, its stage, the failing head and every
attempt's failure evidence, plus the configured limit. Exhaustion is shown only from the recorded
exhaustion escalation: its question carries the readable account plus the exact triggering head and
checks as JSON, so check names and links are read back unchanged. An exhaustion escalation without
that evidence shows its reason with no head or failures, never an earlier round's checks. An
unrelated escalation is never reported as exhaustion. An unfinished round whose task is escalated or
held is interrupted, not active. The dashboard briefing shows an active or interrupted repair in its
Progress section (attempt, stage, failing head, failing checks with detail links) and an exhausted
repair in its Problems section (exhaustion reason with the triggering failures); the Results fold
repeats the repair rows and its headline carries the attempt, interruption or exhaustion. The CLI
`task ID` detail renders a `Check repair` Progress row and the MCP `get_task`/`status` JSON carries the
same fields, so human and scripted operators see the same repair state.

**PR feedback rounds.** While the PR waits (status `integrating`, wait reason `PR open`, no slot),
`orchestration.pr_feedback` decides which feedback starts a round. Under `changes_requested`
(default) a newly submitted `CHANGES_REQUESTED` review ID starts a round, and so does a new comment in
an inline discussion that holds a comment of a `CHANGES_REQUESTED` review, whether or not the
discussion is resolved; a discussion whose `CHANGES_REQUESTED` review is dismissed is no longer
followed. Under `any_comment` a newly submitted `COMMENTED`, `APPROVED` or `CHANGES_REQUESTED` review
with a non-blank body starts a round, and so does a new comment in any inline discussion, except
comments of pending or dismissed reviews. Under both scopes conversation comments, our own replies
(recognised by their marker), edits to handled reviews and comments, and re-polls of the same review
or comment never start a round. All new reviews and comments present at round start form one batch; later ones
wait for the next round. A discussion enters the batch whole, with its new comments marked, so the
Leader sees its own earlier answers. Handled review and comment IDs are persisted with the round.
The Leader analyses the batch, the Implementer edits, the Leader verifies the result and
the replies, and the Engine alone publishes and replies. A `clarify` decision asks the reviewer for
information only they can supply: its question is verified and posted like any reply, never
escalates or blocks the round's other decisions, and does not start a round; the reviewer's answer
starts the next one through the usual trigger. A `needs_operator` decision escalates the round as
a feedback question with its questions and source links, offering an answer (recommended) or
cancellation, never a retry. An answer re-runs the analysis of the same frozen batch, shown only to
that analysis; the Leader may ask again, which opens a new answerable question. A round needs a scheduler-owned slot: the
task becomes `queued` and is dispatched like any other, then returns to the PR wait. The Engine
never dismisses reviews, resolves threads or approves, and asks GitHub to merge only through the
optional auto-merge below. Before edits it records the remote
head and pushes with `--force-with-lease` on that value; preparing publication reruns the
cleanliness and rebase/conflict controls, and a changed tip sends the round back to verification.
PR state is checked before a round and immediately before each external publication. Reply
intentions persist before sending and carry a marker; a retry looks the marker up first, and a
read failure is a visible fault. A batch is handled only when every item is accounted for. Replies
to fixed items name the remote commit and the verified checks. `orchestration.max_iterations`
bounds implementation attempts per batch with its own persisted count; exhaustion escalates with
source links. A PR closed without merge raises the existing `pr_closed` escalation and keeps the
branch and worktree; it is never reopened or replaced automatically, and an explicit Operator
retry may open a new PR. A merged PR follows the normal remote merge verification. Feedback pushes and replies stop once the merge is
observed. Completion still derives from the verified merge, but terminal cleanup keeps the task
branch and worktree of a task with a persisted feedback round when its current branch tip is neither a tip
recorded as pushed (PR opening or published round) nor the PR's final head; unreadable or missing
evidence keeps it too. The decision is recomputed from events and Git, so restarts and repeated
cleanup keep the work, which is never reported as landed. Planning PRs
neither enqueue follow-ups nor implement product code.

**Auto-merge** is off unless `orchestration.pr_auto_merge` is `true`; the setting is read when the
engine starts and has effect only with `pr`. When it is on, each poll of an open pull request that
the task may merge (waiting on it, not held, no feedback or check round unfinished) reads GitHub's
`autoMergeRequest` and, unless GitHub already holds exactly the wanted squash subject and description,
requests auto-merge: `gh pr merge <url> --auto --squash --subject <subject> (T-n) (#number) --body <description>
--match-head-commit <head>`, where `number` comes from the PR URL and the head is the one Shikiru
published. The PR title remains `<subject> (T-n)`. A stale request GitHub holds
is withdrawn first. Each request is recorded in `events` as `pr_auto_merge_requested` before it is
sent, so a request GitHub accepts is never lost to an engine stop before its reply; after a restart
the next withdrawal reads GitHub and withdraws it. When GitHub's reply to a request is lost, Shikiru
confirms on GitHub whether the request is held and reads the pull request state before treating it as
refused. If the pull request merged while the reply was lost, its status goes through the normal
landing path. Before a retry after backoff, Shikiru checks both the pull request and auto-merge state
again. A refusal is recorded as `pr_auto_merge_cancelled` and escalates. The initial auto-merge state
read checks task state during retries; when the task becomes non-final, Shikiru withdraws any remote
request before returning. The PR wait checks for a hold again after the auto-merge operation and
exits through `IntegrationHeld` before its next poll sleep, so resuming does not wait for the poll
interval. Because the subject and description are the latest accepted ones, a round that republishes
makes the next request carry the new head, subject and description.

Withdrawal (`gh pr merge <url> --disable-auto`, recorded as `pr_auto_merge_cancelled`) is confirmed:
after the disable call Shikiru reads GitHub again and fails if the request is still held. It happens
synchronously before the flow hands a pull request over to a feedback or check repair round and before
a held task stops, so no round step runs while GitHub may still merge. Request and withdrawal calls
are serialized per task; after an enable call, Shikiru rereads the task and withdraws if it has become
non-final. Withdrawal checks GitHub even when no local request event exists, covering an adopted pull
request that already has auto-merge enabled. A failed or unconfirmed
withdrawal escalates the task as integration blocked, and the round does not start. A separate
reconciler withdraws requests of tasks that are held, cancelled or otherwise not waiting, including
after an engine restart; its failures are engine faults retried with backoff. Closing a cancelled
task's pull request withdraws the request first. A withdrawal is skipped when the pull request is no
longer open, so a merge that landed first is handled as a merged pull request. The request is sent again
once the round has published or the task resumes. GitHub decides when the requirements are met; Shikiru
keeps polling and completes the task from the merged commit. A refused request (auto-merge not allowed,
squash merging disabled, missing permission, a head that no longer matches) escalates the task as
integration blocked with GitHub's reason. Shikiru never uses `--admin`, a direct merge or any other
bypass of repository rules. The repository must allow auto-merge and squash merging, and required
status checks must be configured on the base branch before the setting is enabled: without them GitHub
considers a new pull request mergeable at once. Accepted limitation: feedback that arrives shortly
before the last requirement is met may not be processed, because GitHub can merge first. A foreign
commit pushed between polls can also merge before Shikiru sees and withdraws auto-merge. GitHub
[disables auto-merge for pushes by people without write permission](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/automatically-merging-a-pull-request),
but does not promise this for writers; the CLI's
[`--match-head-commit`](https://cli.github.com/manual/gh_pr_merge) checks the head when the merge
request is made, not throughout the interval between polls.

In merge and squash modes a push service publishes locally integrated bases to `repo.remote`. Each completed
integration is registered with the base's durable pending state in the same transaction that
completes the task, so a crash cannot lose it. The first pending integration fixes the deadline
(`orchestration.push_interval_seconds`, default four hours); later ones do not postpone it, and zero
pushes right after each integration. While work is pending, the service periodically fetches each
base; when the fetched remote ref matches the local base, it acknowledges the integrations observed
by that check and clears their push deadline and previous-push baseline, so later work starts a full
interval from its registration. Missing remote refs and failed reads keep pending work; a failed
check for one base does not delay another base's reconciliation or push.
Pushes run off the engine loop with a timeout, send only
`refs/heads/<base>` without force, tags or task branches, and are acknowledged up to the registered
count, so an integration arriving during a push stays pending. Failures use the engine-fault
backoff and recovery events per base, so a rejected base keeps its work pending without holding
back the others. A remote that is not configured is never pushed to and raises no fault: the work
stays pending and the remote is rechecked after `orchestration.remote_recheck_seconds` (default 60).
The configuration probe runs behind its own guard, so a probe that fails, for example on a malformed
`.git/config`, is an engine fault with the same backoff and recovery events, and the pushes wait
for a successful probe. Shutdown awaits or cancels an outstanding push. Pull-request mode does not create the service. Changed values load on engine restart.

The dashboard header shows beside the base branch how many of its commits the remote-tracking
`refs/remotes/<remote>/<base>` lacks, with the local time of the pending push from the same table.
When `repo.remote` is not configured the header shows it as unavailable and omits the push time.
A missing remote ref, or a read that failed before any sample, is shown as unavailable; a stale
sample keeps its counts marked as previously sampled. A base that diverged from the remote is shown
as not in sync. None of these is ever shown as in sync.

Successful tasks release their active sessions/worktrees. A worktree removal marked as started can
finish after an interruption even if Git already removed its `.git` link; unmarked roots and work
retained by policy remain protected. Cancellation retains the branch and preserves a worktree when
it contains unintegrated work. Terminal detach leaves engine and agents
running. Engine Stop interrupts supervised agent turns and ends orchestration while retaining the
tmux session; task pause/cancel controls have separate semantics. Start reloads persisted state,
reconciles unfinished turns, integration and pending commands, and resumes eligible work. It also ensures the project tmux
session; losing a view does not itself delete task state.

## Operator intervention and views

Pause holds after a turn; Pause now interrupts it. Messages are delivered to a role at the next
turn. Retry re-runs the current step, and prioritization changes dispatch order. These actions use
the same queued-command path from dashboard or MCP.

The task diff popup reads Git on demand and changes no task state. An unfinished task shows
**Changes so far**: all changes compare the worktree, including untracked files, with its merge base,
and a single commit compares with its first parent. A file removed from the index and recreated is
compared with its merge-base content, and disappears when identical. A patch is read only for the
selected file, so one that cannot be shown stays listed, reports its error when selected and leaves
the other files viewable. A Done task reads only recorded
landing evidence from the project repository, so it works after cleanup: merge and squash use the
base and landing commit of the matching `integration_applying` event; a pull request uses the base
recorded when it was opened, prepared or published for a head it landed unchanged, the first parent
of a merge commit, or the parent of a single landed commit. Without matching evidence or Git objects
the popup shows why instead of another range. Patches come from Git with literal paths and without
rename detection, external diff drivers or text conversion.


Take over holds task automation, interrupts its active flow and opens an existing role session
interactively in its tmux pane. Other eligible tasks keep running. A task waiting on an open pull
request has no slot; its session still opens, without taking one. Hand back restores engine
ownership and queues notice that the Operator worked in the session; an independent pause remains
until resumed. Ownership changes and their command IDs are recorded together so command replay
does not duplicate the transition. A lost takeover pane is released and reported.

The dashboard combines task briefings with results, relationships, reports/Git evidence, event and
agent activity, usage and workspace access. Actions are contextual; disabled operations explain
why they are unavailable. History distinguishes recorded evidence from current observations and
missing data. Export writes retained evidence as Markdown/JSON, optionally including agent signals,
without changing engine state. Command history and diagnostics expose delivery failures, engine
faults and resource conditions.

CLI provides setup/lifecycle/status/discovery, task views and controls, and escalation decisions: `status`
shows the project, `task` lists tasks (`--status`, repeatable) and `task ID` shows one task's detail. `task ID`
with exactly one of `--pause [--now]`, `--resume`, `--retry`, `--cancel` or `--wait [--timeout S]` sends the
matching operator command and prints its acknowledgement (a rejected command exits 4), without a
confirmation prompt. `escalation` lists open escalations and `escalation ID` shows one; with exactly one of
`--answer TEXT`, `--retry [--rung R]`, `--accept` or `--cancel` it queues the matching resolution and prints
the acknowledgement the same way. `--wait` polls state on the injected clock: `task ID --wait` until the task is
done, cancelled or escalated; `escalation --wait` until an escalation is open; `escalation ID --wait` until
that escalation is resolved. Each returns at once when already satisfied, prints the state it reached and exits 5
after `--timeout` seconds, defaulting to `[cli] wait_timeout_seconds`; an unknown ID exits 1.
Usage errors, such as several actions, an action without an ID (except `escalation --wait`) or a modifier without
its action, exit 2. JSON results (`task` lists task summaries, `task ID` returns the MCP `get_task` result,
`escalation` lists and shows the MCP escalation views, actions return the acknowledgement) support scripts. MCP
and the dashboard additionally expose prioritization, guidance messages, rung changes, session peeks, take-over
and hand-back, export, command history, diffs, fault dismissal and event waiting, and the dashboard the wizard;
the CLI deliberately omits them. SSH supports
remote discovery and attachment, not a separate distributed scheduler. Discovery isolates stale-project errors so
healthy sessions stay usable, and offers explicit repair actions without mutating project state.
Shikiru admits one attached client per project session; direct raw tmux use is outside that policy.

### JSON error contract

Under `--json`, a command writes its result to stdout and each failure to stderr. A failure is one JSON object with `error` (the kind), `message` (the sentence the text output shows), `exit_code` (the process exit code) and `hints` (the repair commands the text output shows), plus kind-specific fields. The kind is the snake_case name of the error's exception class, so `UsageError` is `usage_error` and `NotInitialisedError` is `not_initialised_error`. Argument parsing failures (unknown options, missing arguments, invalid values) are `usage_error`; an exception no command handled is `unexpected_error`; an `init` whose Doctor checks fail is `setup_failed`, with `config` and `failed_checks`. `--host` validation fails with `usage_error` before ssh starts.

`ls` writes one JSON array to stderr with an object per unavailable project, kind `session_unavailable`, carrying `session`, `tmux_id`, `project_dir`, `reason` and `note`. A remote listing adds `remote_host`. A host that predates these objects sent text, which becomes one `session_unavailable` object whose `message` is that text. Commands that already print their result on stdout, such as a rejected acknowledgement or a failing Doctor report, keep that output and print no stderr object. Every command with JSON output accepts `--json` before or after its name; successful stdout shapes, exit codes and human output are unchanged.

## Configuration, observability and extensions

Configuration merges packaged defaults, project `.shikiru/config.toml` and invocation `--set`
overrides, then validates common and plugin-specific settings. Packaged defaults declare no role
ladders because agents and models are project choices. A ladder rung is either an
`agent:model[:effort]` string or an inline `{ agent, model, effort }` table, and one ladder may mix
both. The short form takes its third part as effort. Implementer levels can be set with, for example,
`--set 'roles.implementer.levels.high=["codex:gpt-6.1-sol:high"]'`. When levels are configured,
legacy Implementer `ladder` and `complexity` entries in the file are ignored, and `--set` overrides
of those entries are rejected. Doctor warns about legacy entries, including when they are ignored.
Existing configurations are not rewritten automatically. When a project adopts levels, a running task
without a stored level starts at its complexity; earlier rework promotions are lost once. `init`,
the wizard and its ladder step write levels. The wizard requires Base and fills each blank Low,
Normal or High from Base.

`init` and the wizard write a rung as a string only when parsing that string gives back the same rung; a model or effort containing `:`, or an
empty effort, is written as a table. The wizard configures repository,
role ladders, trackers, caches, orchestration limits (maximum parallel tasks, iterations, quota wait,
stall and tool timeouts, push interval in seconds, CPU percent and free RAM), the options each agent
plugin offers through its optional `settings()` capability, and integration, and finishes with Doctor.
Core code renders those options generically and never names a provider or option key; a plugin
without the capability is reported on that step and keeps its own defaults. The chosen options are
written under `[agents.<name>.options]` and the plugin factory validates them before anything is written. Its
orchestration values are checked against the step's own rules at Finish, before anything is written,
and an out-of-range value focuses its field; hand-written configs keep the settings validation alone.
Model catalogs come from installed plugin/CLI capabilities; lack of authoritative data is visible
rather than a claim that an arbitrary model is supported. Probe mode runs live checks; ordinary
diagnostics do not run workflow turns. When the engine starts a new run, the dashboard re-applies the
settings its views and widgets read as they render: gauge thresholds, briefing line counts, timeline
refresh, animations, the palette confirmation delay, and the disk, Docker and resource refresh and
sampling intervals. Timeouts, Docker scope, the repository status cache, the motion timer and the
widget list keep the values the dashboard started with. An invalid file keeps the last valid values
and raises a header alert.

Plugins normalize streamed signals, reports, session identity, errors, usage, billing and quota
into [agent contracts](../src/shikiru/agents/contracts.py). The engine imports those contracts,
not provider implementations. Agent and widget plugins are discovered through entry points;
the [SDK](../src/shikiru/agents/sdk/) and [contract kit](../src/shikiru/agents/testing/) support
additional agents. Built-in widgets cover tasks, decisions, usage/quota, host/process resources,
Docker, disk and faults. Layout, titles, warning thresholds, refresh and motion are configurable.

A task's Blockers rows state the cause and next step once, with any applicable guidance. Their
evidence disclosure starts collapsed and keeps its open state across refreshes; its headline gives
how old the observations are, never a count of lines. Quota evidence lists each blocked provider's
windows with the rounded used share, the provider's own reset (or `not reported` when none was
given) and, only when the engine's retry differs from the exhausted reset, a note saying so.
Readings whose reset has passed and providers that do not block the task are left out of it; the
view refreshes when a displayed reset passes. A nested Raw events disclosure, also collapsed,
holds exact timestamps with their original offsets, event references and diagnostics. Recorded
reset values with unknown provenance are described neutrally. The engine's retry is never shown as
a provider reset, and no evidence promises execution at a block's expiry.

The Faults popup section is titled with the open-fault count (`Faults · 3`) and takes no room
while none is open. Each open fault is one compact card: its task (or `project`) and scope, a
recovery status, the practical impact, the latest recorded cause shortened to one line and one
specific next step. The cause is the recorded error text: the event's detail, else its message, and
for a failed command its exit code and stderr rather than its argv; it reads unknown only when no
text was recorded. Statuses keep the real retry policies apart: automatic backoff (base pushes and
remote checks), a bounded number of attempts and then the next engine start (pull request close),
the next engine start only (startup reconciliation) and unknown retry timing (any other
scope). Error classification is stated separately from retry policy. For base pushes and remote
checks, the background push service logs unexpected errors and continues retrying with backoff while
the engine runs; the foreground tick guard's unexpected fault limit does not stop that service. An
unrecoverable fault is flagged as needing the Operator while its card still names its scope's actual
retry policy. A scope the view does not know says its impact is not recorded rather than guessing.
A collapsed `▸ Details` disclosure per card adds, without repeating the impact or next step, the full
error; the failed command, exit code and stderr; first and latest occurrence and the failure count;
its environmental or unexpected classification; the retry policy with its configured backoff
numbers; the next retry time, which is `not recorded` because the engine does not persist it; the traceback; and the
state-database event reference with its path (plus the engine log for scopes that log). Each
`engine_fault` event carries that evidence itself, so the card shows the recorded content rather than
only a path; evidence an older event lacks reads `not recorded`. Repeated failures of the same task
and scope update one card, unrelated faults stay separate, and cards needing the Operator come
before those that retry on their own, each group in order of first occurrence. Cards are keyed by
task and scope, so a refresh keeps each card's disclosure state, focus and scroll position.
Each card has a `Dismiss fault` action in its main area, outside Details and with no help text below
it. The action queues a command for that card's latest event id; if the event is stale, the engine
rejects the command. Dismissal records `engine_fault_dismissed`, closing the open card without
writing `engine_recovered`. The event stays in history, and a later failure of the same task and
scope opens a new streak.

Codex, Muse and Antigravity CLI may record API-equivalent estimates using OpenRouter’s public model list, refreshed daily and retained locally for outages. Exact vendor-prefixed IDs are used; after a Muse exact miss, `-1.0` is removed in full, or otherwise a trailing `.0` is removed; an Antigravity per-call variant such as `gemini-4-hydrogen-low` falls back to its unified base `gemini-4-hydrogen` only when the base price exists, otherwise the exact ID is kept. A transcript call of a verified third-party model is priced under its exact upstream identifier, for example `claude-sonnet-5-5-low` as `anthropic/claude-sonnet-5.5` and `claude-opus-5-5-*` as `anthropic/claude-opus-5.5`; a model without that mapping or a listed price stays unknown. New calls are priced individually at their prompt-length tier, while previously recorded usage is not re-priced. Claude retains its provider-reported cost. Estimates sum each reliably attributable, priceable call or token category once and cover only the usage Shikiru can price; a missing cache-write count, a missing price for one category, or an incomplete stream does not erase the cost of the priceable categories. A run with no priceable call keeps the cost unknown. Muse prices each session-log completion whose `run_id` is a `command_id` that this `muse exec` process emitted on its stream, counting each record ID once. Completions of prior turns, of takeovers and of other processes are excluded, and a completion is priced even when the stream's call count is incomplete. For each command, token categories come from whichever source records more calls, the session log or `run.usage`, so no call is counted from both. A reported cache-write aggregate is retained in Usage, but it is assigned to an individual completion only when the stream and session log cover the same command calls and the same calls for that model, and exactly one call for the model lacks a count. Stream writes without a model are reconciled against logged writes without adding overlapping totals or assigning them to a model. Otherwise its per-call cost is left out; ordinary input for calls that could contain those writes is also excluded, while their output and cache reads remain priceable at the call’s prompt-length tier. A model the stream omits takes the session log's cache writes for that model. Antigravity CLI assigns a stream cache-write residual to a transcript call only when the stream and transcript cover the same calls and exactly one call lacks a count; otherwise the aggregate stays in Usage without being assigned to a per-call price. It prices the transcript records after the initial count and the stream delta. A category with zero tokens does not make a call priced, so a call counts as priced only when a category it actually uses has a price.

Usage preserves provenance and uncertainty: absent tokens/cost/context/billing are not invented,
and quota readings can be stale. A window whose known reset has passed shows as unknown (`○ --%`,
`resets unknown`) until a newer reading replaces it; stored readings still drive blocks and JSON.
Antigravity CLI's model-group windows come from `agy usage --json`, read by a plugin's optional
`usage_limits()` capability in the background and cached for `[dashboard] agent_limits_cache_seconds`.
They show as Limits rows: the agent's name on its own line, then each group as an indented header
with its `5h` row followed by its `7d` row, and `usage unavailable` when a read fails. The
popup reads them for display only and stores nothing; the quota probe above reads the same report
while a block is in effect. The plugin also reports those windows after successful or
quota-failed turns, and the engine stores each group under its scope. The status report shows the
saved windows aggregated under the agent's name, while block reconciliation keeps reading them
per scope.
Project usage merges each agent's live limits with its stored windows by quota scope and window name.
The newest observation of a window wins, and its percentage and reset come from that observation.
A stored window that a live reading omits stays. An agent without a live reading shows its stored
windows, and one whose live read fails shows its stored windows or `usage unavailable` when it has
none. These reads affect display only and do not store quota windows.
Muse's allowance windows come from the bounded `muse usage --json` reader, which shares the command
and parser with the blocking probe and keeps its freshness cutoff. Codex limits come only from its
saved quota windows, so a configured Codex agent without saved windows shows `usage unavailable`.
An active quota block shows as a banner in the home usage section
and in the expanded usage view, counting the tasks waiting on it; a queued task whose recorded wait
reason is quota, or a running task in a mid-turn quota wait, carries an amber `quota` marker in the
task list. The same facts mark the task's tmux window with an amber `⧗ quota` state, and only the
role panes whose own agent is blocked (the acting role for a mid-turn wait) with an amber glyph and
a status strip pinned above the pane's output: `⧗ Quota blocked · next check 05:12 CET`, or
`retry` when the engine's scheduled action is the retry at the block's deadline; no time is shown
while none is scheduled. Pause, intervention, escalation and a taken-over pane keep their own
decoration, and the marks clear when the wait ends. The scheduler republishes them when the wait
changes, so they survive an engine restart or a recreated pane; the engine hands the strip's text to
the pane's `shikiru view` through `quota-status.json` in the role's run directory. Every
human-facing quota deadline is shown in the viewer's local timezone, with the date
only when the reset falls on another local day and a `Z` only for a zero offset; the domain
formatter renders the zone it is given and the dashboard boundary localizes, while storage, events
and JSON stay UTC-aware. CPU/RAM, disk,
Docker and fault diagnostics complement task progress. Notifications go to tmux and an optional
external command receiving JSON on stdin.
A durable delivery cursor replays undelivered urgent events after restart; delivery is not
exactly-once, so external hooks must tolerate repeats.

Rotating engine logs and configurable retention bound stored history. Retention removes eligible
finished run files/events and completed commands while protecting unresolved work, holds, retained
worktrees and unsettled cancelled PRs. Export before expiry when long-term evidence is needed.
Deleting `.shikiru/` destroys its local state; initialization cannot reconstruct deleted history.

### Writing an agent plugin

Reported usage is `spec.usage` plus every model call made by the process, across all runs the
process executes, including runs started by background tasks after the prompt run; a plugin must
never report only the last run. Price each new call that can be reliably attributed, at its prompt-length tier under the OpenRouter
vendor namespace, and price only the token categories attributable to it; a call or category whose
attribution is ambiguous (for example an aggregate cache-write count with no per-call split) is left
out rather than guessed, and cost stays unknown only when no call is priceable. Claude reports its
own cost, and Muse and Antigravity CLI follow the strict-attribution rules above. The contract suite's `RecordedStream`
`expected_usage_delta` checks the final reported usage minus the starting usage, so a last-run-only
parser fails.
A turn that the engine stops after its report, with no terminal result, still reports the usage its calls reported. When a resumed session's result carries cumulative totals, a plugin raises its reported usage to those totals where the stopped turn undercounted; it never adds them to the tokens already reported. A stopped turn without a result cost keeps the cost reported before it.

## Releases and deployment

**Versions.** The version is the git tag `v<major>.<minor>.<patch>` (SemVer; the build backend reads the tag, no file holds the version). The release workflow builds before the tag exists, so it hands the version to the build backend instead. Below 1.0 any minor version may change behavior, the config or the database schema; the release notes say so when it does.

**Releasing is automatic.** The Release workflow runs every day at 00:00 UTC and on demand (Actions, Release, Run workflow, with an optional `version`). It releases the newest commit of `main` on which CI has passed. If there is no commit since the last release that the notes list, or the newest green commit is not after the last release, the run ends successfully without releasing anything; a run on demand does the same. The next version comes from the commits since the last release, as git-cliff computes it from Conventional Commits: below 1.0 a breaking change raises the minor version and anything else the patch version; from 1.0 a breaking change raises the major version, `feat` the minor and anything else the patch. The optional `version` input replaces the proposal. The workflow builds the wheel and sdist with that version, publishes them to PyPI with trusted publishing, and then creates the GitHub release, which creates the tag `v<version>` on that commit, with both files and the notes. The release is marked Latest, below 1.0 too (GitHub does not allow a pre-release to be Latest, so no release is a pre-release). Before anything is published, the built wheel is installed in a clean environment and must report the release version. The upload skips files PyPI already has, so a run that failed after PyPI accepted the files is finished by the next run, which creates the GitHub release; the release has no attached files, because the package is on PyPI. No approval is asked: the `pypi` environment has no reviewer and accepts runs from `main` only, and the only gate is CI on the commit. macOS jobs run on pull requests only, so pushes to `main` pass when their remaining jobs pass. CI passes when its `gate` job passes: every job succeeded, the only failures are macOS jobs GitHub cancelled without assigning a runner, or the macOS jobs were not scheduled on `main`, so the gate judges only the remaining jobs. A real macOS test or smoke failure on a pull request still fails the gate. No CI run is started and no commit is made. No tag exists before publishing, so a failed run leaves nothing to clean up and the next run starts clean.

**Release notes come from commits; there is no changelog file.** git-cliff, configured in `cliff.toml`, writes the notes and proposes the version; no script of ours does. The notes list the commits since the previous tag. Commit subjects follow Conventional Commits, `type(scope)!: description`. The notes group them as Breaking changes (a `!` after the type, or a `BREAKING CHANGE:` line in the body), Features (`feat`), Fixes (`fix`) and Other changes (every other type, as written, such as `perf`). Commits of type `docs`, `test`, `chore`, `ci`, `build`, `style` and `refactor` are left out unless they are breaking, and a release needs at least one commit that is not left out. Each line links its commit. The notes end with a "Full Changelog" compare link to the previous tag and the install command pinned to the version, `uv tool install <distribution>==<version>`. The notes are only as good as the subjects, so a commit that changes behavior, configuration, the database schema says so in its subject or in a `BREAKING CHANGE:` line.

**Installing and updating use the package manager.** Shikiru is installed and updated like any Python tool under its distribution name `shikiru-cli` (PyPI does not allow `shikiru`; the command and package stay `shikiru`): `uv tool install shikiru-cli`, `uv tool upgrade shikiru-cli`, and `uv tool install shikiru-cli==<version>` to go back. Shikiru has no update command of its own. An engine keeps the code it was started with, so after an upgrade `shikiru restart` (per project) moves it to the new code. `restart` stops the engine of the project and starts it again, refuses while a task is running so a turn is not cut off unless `--force` is given, and keeps the project state and the tmux panes, as `stop` does. With `--kill-session`, it closes the tmux session once the engine has stopped, which disconnects its clients and terminates the processes in its panes, then starts a fresh session; a failed stop leaves the session alone.

**One-way schema, with a backup.** Only `start` and `restart` migrate a project's state database: the engine migrates on start, and `restart` checks for running tasks and stops an engine still running an older schema first, using that schema without migrating; it migrates once the old engine has released its lock, just before the new one starts. A refused restart therefore leaves the database unchanged. Before a migration to a newer schema, the database is copied with SQLite's online backup to `.shikiru/backups/state-schema<N>.db`, where N is the schema being left, and the last three are kept. Every other entry point (CLI, MCP server, dashboard and `doctor`) never migrates an existing database. It refuses one whose schema is older than the code's with an error telling the Operator to restart the engine (`shikiru restart`), and leaves it unchanged. It refuses a schema newer than the code knows with an error naming both versions and the newest backup, never opening it. A client that finds no database creates one at the latest schema. `doctor` reports a missing database as not created until the engine starts, and never creates it. Going back to an older release after a migration therefore stops instead of corrupting state; restoring the backup is the owner's decision. Migrations are reviewed as one-way changes.

## Trust and implementation boundaries

Agents run with the Operator's privileges and environment. Claude Code defaults to
`bypassPermissions`; Codex turns use `--dangerously-bypass-approvals-and-sandbox`. Muse defaults
to `--trust-workspace --disable-sandbox --disable-approval`. Agents have the Operator's filesystem
and network access, including outside the task worktree. Explicit Codex `options.args` replace its
default arguments and must include the bypass flag to retain that access. Antigravity CLI is
unsandboxed by default; its `sandbox = "on"` option confines it as described under Antigravity CLI sandbox below. Approval prompts are off because an
unattended turn has no one to answer an escalation. Worktree separation is a convention, not
enforced host isolation. Owner-only state files protect against other local users, not an agent
running as the Operator. Project instructions, provider tools and notification commands can execute with those
privileges; reports/exports may contain sensitive project data. Agent review is assistance, not a
correctness or security proof.

### Antigravity CLI sandbox

`[agents.agy.options] sandbox = "on"` runs Leader, Implementer and Helper calls, and interactive take-over,
in Antigravity CLI's native sandbox (`--sandbox`, with `enableTerminalSandbox`, `toolPermission:
"proceed-in-sandbox"` and `allowNonWorkspaceAccess: false` in a per-process `--settings` object). The
session's `permissions.allow` rules are its only mounts: `write_file` for the task worktree, the
repository's shared Git directory (`<common>` of a linked worktree), the task's run directory and the
plans directory, and `read_file` for the Shikiru state directory and the Python prefixes that run
`shikiru report`. The default session settings (`--dangerously-skip-permissions`, and
`allowNonWorkspaceAccess: true`) are dropped in this mode, because a permission bypass lets
sandboxed-out commands run unprompted; other `args` are kept. Live checks in a disposable repository with a
linked worktree (Antigravity CLI 1.5.28, `claude-sonnet-5-5`, low effort) showed: a bypassed session
wrote to `$HOME` unrestricted; with the bypass dropped the same write failed with `operation not
permitted`; a sandboxed turn committed in the linked worktree, wrote a plan and a report under the
run directory and submitted it with `shikiru report`, and a headless network request failed at DNS
without stalling the turn. The commit and report also worked with the `.git` and interpreter rules
removed, so those rules are explicit rather than proven necessary. Temporary directories stay writable
inside the sandbox, so an unrelated scratch write there is not denied. An interactive take-over starts
under the same settings and then shows Antigravity CLI's own trust prompt for a new folder; it was not
exercised through a handback. `doctor --probe` runs its live turns with the configured options, so
the probe exercises the configured mode.

Implementation boundaries keep decisions auditable: pure domain rules; SQL in `store`; subprocesses
through `process.SubprocessRunner`; time through `clock.Clock`; constructor-injected dependencies;
concrete wiring in `bootstrap.py`; provider details in `plugins/agents/*`. Tunables and validation
live in [defaults](../src/shikiru/config/defaults.toml) and
[settings](../src/shikiru/config/settings.py). The [CLI examples](design/references/cli-output-examples.html)
and [dashboard reference](design/references/dashboard-example.html) retain the visual direction.
