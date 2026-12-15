# Task branch templates and Jira identification

## Implementation task: configurable task branches

Implement the complete change in one PR. `tasks/todo.md` contains its completion entry.

The scheduler currently prepares a worktree before any agent turn, and `TaskRootBuilder` derives a branch from the task ID and title. `RepoState` records the resulting branch only after root preparation. Escalation answers ordinarily route back through a Leader turn. The implementation must address these boundaries instead of assuming triage has already run or that an existing branch belongs to the task.

### Configuration and names

- Add optional `[repo] branch_template` to `.shikiru/config.toml`. When absent retain exactly `shikiru/{task_id}-{slug}`, including the existing title slug algorithm, and do not request Jira information. Templates apply to every integration mode.
- Support only literal text and the simple placeholders `{task_id}`, `{slug}`, and `{jira_id}`; reject unknown fields, malformed braces, conversions, format specifications, and empty templates with actionable configuration errors. Validate the fully rendered name against Git's branch-ref rules before creating anything; an empty slug or other expansion that makes the name invalid must fail visibly. Document the grammar and examples.
- A configured name is used exactly as rendered; do not silently append a task ID or substitute another name. Reserve the rendered branch durably for its task before Git effects. Treat any unowned existing local branch, conflicting ref, or branch reserved by another task as a collision, including a branch at the base commit. Surface an actionable blocking error or escalation and preserve all existing refs and worktrees. Only reuse a branch or worktree proven to belong to the same task, checking its actual HEAD and ownership; never adopt or delete unrelated work. Account for simultaneous tasks and interrupted creation.

### Jira decision and lifecycle

- Only a template containing `{jira_id}` requires a Jira decision. Select the initiating ticket from the submitted task description, not incidental context tickets. A clear explicit no-ticket statement yields `NO-JIRA`. A missing or ambiguous initiator, including multiple IDs without a clear initiator, requires an operator decision. Do not infer the initiator from mention order; use a conservative, documented identification policy that recognizes clear descriptions and escalates uncertainty. Other tickets remain available as context for commit descriptions.
- Make the decision before branch creation, including for explicitly routed tasks that bypass triage. The existing pre-root scheduler boundary cannot depend on a normal worktree-based agent turn: implement a safe pre-checkout decision path, or a suitably supervised pre-checkout Leader decision, integrated with scheduling and recovery. No checkout or branch may be created while the required decision is unresolved.
- Use the existing escalation and durable command flows, adapting them as needed to offer `NO-JIRA` as the recommended choice and accept free-text Jira IDs. Define a documented identifier grammar (uppercase project key and numeric issue number, plus the exact sentinel `NO-JIRA`), normalize valid input consistently, and reject invalid answers without resolving the escalation or starting work. A valid answer persists the decision and resumes root preparation directly, not the unrelated normal consult transition. Ensure CLI, dashboard and MCP resolution surfaces can express the decision.
- Persist the chosen Jira ID or explicit `NO-JIRA` separately from an unresolved or unnecessary decision, and persist the branch reservation before creating it. Children, including plan follow-ups and supersession replacements, inherit the parent's decision even if their own description mentions other IDs. A child of a parent with no decision that later needs `{jira_id}` must resolve the original initiating request rather than invent a decision. Coordinate inheritance and concurrent dispatch transactionally so siblings cannot diverge.
- Freeze each task's selected decision and rendered branch once reserved; retries, crashes between reservation and Git effects, engine restarts, and later configuration changes must reuse them. Existing tasks with `repo` retain its recorded branch and are not renamed or retroactively questioned. For legacy tasks without a recorded decision, do not fabricate one: preserve any existing checkout and resolve an actually needed decision before creating a new templated branch. Include a safe schema migration and recovery path consistent with the project's one-way migration and backup rules.

### Verification and documentation

Update configuration and workflow documentation, including the default, identification and escalation, inheritance, migrations, invalid names and collision recovery. Test domain parsing and validation rules, and integration behavior at real SQLite and Git boundaries with the fake agent where needed. Cover the default and each integration mode, explicit and contextual Jira descriptions, ambiguity and no-ticket decisions, invalid and valid operator answers across supported surfaces, inheritance and replacements, branch collisions, concurrent reservations, interruption/restart/retry, existing tasks and configuration changes. Follow repository test conventions and run the required final `PYTEST_ADDOPTS='--dist=loadfile' uv run poe check` gate.

## Acceptance criteria
- An optional validated branch template renders supported placeholders with the existing slug behavior across integration modes while the unconfigured default remains unchanged and asks no Jira question.
- The initiating Jira ticket or explicit `NO-JIRA` is selected from clear descriptions, and ambiguous or absent initiators trigger an escalation recommending `NO-JIRA` with validated free-text Jira input.
- Children inherit the parent's persisted decision, and decisions and task branches remain stable across retries, interruptions, restarts, configuration changes, and migration of existing tasks.
- Invalid templates, invalid rendered Git names, and branch collisions fail visibly without adopting, overwriting, or deleting unrelated work.
- Documentation and meaningful domain and integration tests cover the complete workflow, and the required final project check passes.
