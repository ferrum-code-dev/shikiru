# Shikiru (しきる)

[![Release](https://img.shields.io/github/v/release/ferrum-code-dev/shikiru?include_prereleases)](https://github.com/ferrum-code-dev/shikiru/releases)
[![License](https://img.shields.io/github/license/ferrum-code-dev/shikiru)](https://github.com/ferrum-code-dev/shikiru/blob/main/LICENSE)
[![CI](https://github.com/ferrum-code-dev/shikiru/actions/workflows/ci.yml/badge.svg)](https://github.com/ferrum-code-dev/shikiru/actions/workflows/ci.yml)

Shikiru coordinates coding agents through a development workflow: request in, reviewed change out.
It asks you when a decision needs human judgment. It runs locally with Git worktrees, a persistent
engine and a terminal dashboard in tmux. Claude Code, Codex CLI, Muse Code and Google Antigravity
CLI are built in; different agents and models can take different roles on the same task.

Routine escalations handled for you, the rest sent to your phone? See
[shikiri-yaku](https://github.com/ferrum-code-dev/shikiri-yaku).

![Shikiru terminal dashboard](docs/assets/shikiru-dashboard.gif)

## Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install and update](#install-and-update)
- [Quick start](#quick-start)
- [CLI](#cli)
- [Dashboard](#dashboard)
- [Agents and recovery](#agents-and-recovery)
- [Configuration and integration](#configuration-and-integration)
- [Persistence](#persistence)
- [Safety](#safety)
- [Contributing and design](#contributing-and-design)

## How it works

| Role | Responsibility |
| --- | --- |
| **Operator** | You. Submit requests, set policy, inspect results, answer decisions. |
| **Leader** | Triages requests, plans larger work, answers questions, reviews changes. |
| **Implementer** | Changes code, runs checks, updates trackers, resolves conflicts. |
| **Helper** | Rebuilds missing reports or classifies unknown failures. Does not run the workflow. |
| **Engine** | Deterministic coordinator: schedules tasks, validates reports, manages Git, records state. |

Each request gets a task ID (`T-1`), a branch and a worktree. The Leader routes it:

- **Implement:** the Implementer changes code. The Leader accepts, requests another iteration,
  raises a decision, or replaces the task.
- **Plan:** the Leader commits a plan and can create dependent tasks. A plan-only request can end there.

Accepted work rebases onto the base branch and integrates locally or through a GitHub pull request.
Requests needing your input become **escalations** (`E-1`, etc.) with answer options. Other tasks
keep running.

## Requirements

- Python 3.14+ and [uv](https://docs.astral.sh/uv/).
- Git 2.45+ and tmux 3.5+.
- One Git repository per project, with at least one commit at its root. No submodules or multi-repo projects.
- Claude Code, Codex CLI, Muse Code or Google Antigravity CLI (`agy`), installed and signed in.
- `gh` and a GitHub remote, only for pull-request integration.

## Install and update

```sh
uv tool install shikiru-cli
shikiru --help
```

The distribution is `shikiru-cli`; the command is `shikiru`. Avoid `--editable` for a long-running
install, since it follows the working tree.

Update, then restart each project with a running engine. The engine keeps the code it started with:

```sh
uv tool upgrade shikiru-cli
shikiru restart          # refuses while a task runs; add --force to override
```

The tmux dashboard also keeps its old code. Reload it with either:

- `shikiru restart --kill-session` (closes the session and its panes, then starts a new one), or
- `shikiru restart`, then in the dashboard window enter `respawn-window -k` at the tmux prompt (`Ctrl+b`, then `:`).

Go back to a release:

```sh
uv tool install shikiru-cli==<version>
shikiru restart
```

Develop from a checkout: see [CONTRIBUTING.md](CONTRIBUTING.md). CI runs on Ubuntu 24.04, and on macOS 15 for pull requests only.

## Quick start

From the root of a committed project repository:

```sh
cd /path/to/project
shikiru init
shikiru doctor
shikiru start
shikiru submit "Fix a small, specific issue and verify it"
shikiru attach
```

`init` runs a wizard: it checks the repository, sets agent ladders, tracker and cache paths,
orchestration limits and integration mode, reviews each agent's options, then writes
`.shikiru/config.toml` and runs Doctor. Cancel with the Cancel button.

- `shikiru init --yes` writes editable defaults with model placeholders. Replace them with models your
  agent supports, then run `doctor`.
- `shikiru doctor` checks setup without running task turns. `doctor --probe` also runs live checks and
  can use paid provider usage. Doctor also lists informational cache suggestions after its checks: detected
  caches missing from `caches`, and configured entries with no effect. Suggestions never fail Doctor or
  change its exit status.

## CLI

Commands find the nearest `.shikiru/` above the current directory. Use `--project VALUE` to choose one explicitly: the exact `[project] name` of a live project, or a directory path. A value starting with `/`, `~`, `./` or `../` is always a path, so use one when a live project shares its name with a directory. `init` accepts an uninitialized repository the same way. `--help` on each command lists its options.

| Command | Use |
| --- | --- |
| `init` | Configure a repository. `--yes` writes defaults. |
| `start` | Start or reuse the engine and its tmux session. `--attach` enters it. |
| `stop` | Stop orchestration, keep state and panes. `--kill-session` also closes the tmux session. |
| `restart` | Stop and start the engine so it runs installed code. `--kill-session` also replaces the tmux session. |
| `submit "REQUEST"` | Queue work and print its task ID. |
| `status` | Engine, queue, tasks, escalations, usage. `--watch` for updates. |
| `task` | List tasks; `--status STATUS` filters and repeats. `task T-1` shows one task. `task T-1` with `--pause [--now]`, `--resume`, `--retry`, `--cancel` or `--wait [--timeout SECONDS]` controls it. |
| `escalation` | List open escalations. `escalation E-1` shows one; with `--answer TEXT`, `--retry [--rung AGENT:MODEL[:EFFORT]]`, `--accept` or `--cancel` it resolves it; with `--wait [--timeout SECONDS]` it waits. |
| `ls` | List project sessions. |
| `attach` | Attach to the selected project (default: current), or pick a numbered session. |
| `doctor` | Diagnose requirements, config, plugins and state. `--probe` adds live checks. |
| `mcp` | Serve operator tools over stdio to an MCP client. |

```sh
shikiru submit --mode implement --complexity high --priority 10 --after T-1 "Implement the accepted design"
shikiru status --watch
shikiru task --status running --status escalated
shikiru task T-2
shikiru task T-2 --pause --now
shikiru task T-2 --wait --timeout 600
shikiru escalation E-1 --answer "Use the existing parser"
shikiru escalation E-1 --retry --rung claude:opus:high
shikiru escalation --wait
shikiru --json status
shikiru --project /path/to/project --set orchestration.max_parallel=1 start
```

- `--after` is repeatable. `--leader` and `--implementer` pin a role as `agent:model[:effort]`.
- `--json` gives machine-readable output.
- `--kill-session` on `stop` or `restart` closes the project's tmux session only after the engine has
  stopped. Closing it disconnects every attached client and terminates the processes in its panes,
  including the dashboard. Run it from a shell outside that session, since closing the session also
  ends the command running in it. `restart` then creates a new session.
- `task T-n` takes at most one action. Actions act at once and ask no confirmation; the engine's
  acknowledgement is printed, and a rejected command exits 4. `--now` belongs to `--pause` and
  `--timeout` to `--wait`. `--wait` returns once the task is done, cancelled or escalated (at once if it
  already is) and prints it; it exits 5 when `--timeout` seconds pass first, or `[cli]
  wait_timeout_seconds` (default 3600) without the option. Usage errors exit 2.
- `escalation` lists open escalations and `escalation E-n` shows one. `escalation E-n` also takes at most one
  resolution: `--answer TEXT`, `--retry` (with `--rung AGENT:MODEL[:EFFORT]` to re-run on another rung),
  `--accept` or `--cancel`. Like task actions it acts at once, prints the engine's acknowledgement and exits 4 when
  the command is rejected. `--wait` without an ID returns once an escalation is open and lists them; with an ID
  it returns once that escalation is resolved and shows it (both at once when already so). An unknown ID exits 1,
  and `--timeout` and exit 5 work as for `task`.
- Prioritize, message, rung changes, peek, take-over, hand-back, export, command history, diff, the wizard and
  fault dismissal are available only through MCP and the dashboard.
- A task ID means the request was recorded, not finished. Check `status`, `task T-n` or the dashboard.
- Deleting `.shikiru/` loses its state. `init` creates new state; it does not recover old tasks.
- One attached client per project session. Detach the first client before attaching from another terminal.

### Remote hosts

`--host HOST` is a global option like `--project`. It runs the command on an SSH host instead of locally:

```sh
shikiru --host buildbox --project /srv/app status
shikiru --host buildbox ls
shikiru --host buildbox attach
```

The dispatch happens before local project resolution: `--host` forwards all remaining arguments (without `--host`) to a remote `shikiru` over `ssh`, preserving exit status and stdio. `--project` is treated as a remote path. Human-facing commands allocate a remote pseudo-terminal (`ssh -t`) when local stdin, stdout and stderr are terminals; `attach` and `start --attach` always request one. SSH combines output and errors in a pseudo-terminal. Every `--json` invocation and `mcp` run without one, as do commands with redirected input or output (except attachment), so their streams stay separate (`shikiru --host buildbox status >status.txt 2>errors.txt`). When stdout is a terminal but stderr is redirected, stdout retains its colors while stderr stays separate.

The command-specific `ls --host` and `attach --host` options are removed. Use the global form.

Remote working-directory discovery is the same as local: the nearest `.shikiru/` above the remote current directory, or the path or exact project name given by `--project`, resolved on the remote host. The remote host must have `shikiru` on its `PATH`, SSH access, tmux and the same interpreter dependencies as a local run.

## Dashboard

- **Home:** engine, repository state, queue, active work, decisions, usage.
- **Task details:** briefing, results, dependencies, reports and Git evidence, activity, sessions.
- Keys: `Up`/`Down` select, `f` filter by status, `/` search, `m` load older tasks, `?` help.
- **Diff:** with the Results section selected, `d` (or **More… → View diff** in Actions) opens the
  task's Git diff. **Commit** defaults to **All changes**, the net task diff; choose an individual
  commit by its short hash and subject. **File** lists the changed files and shows the first one at
  first; a renamed file appears as its removed and added paths. `Tab` moves between the dropdowns
  and the patch, which the arrow keys scroll both ways. Added lines are green, removed lines red and
  hunk headers in the accent colour. Completed tasks show the commits they landed (merge, squash or
  pull request) even after cleanup. Live tasks are labelled **Changes so far**; the scope line says
  whether uncommitted changes, including untracked files, are included. `f` expands the popup to
  full screen and `f` again restores it, keeping the selections and scroll position. `Esc` closes
  the popup. Empty diffs, binary files, text that is not UTF-8, unavailable evidence and Git errors
  are shown as such, never replaced by other changes.

Open **Actions** with `Ctrl+P` or `F12`, or your tmux prefix then Space. They apply to the selected
task and role. Availability depends on state; **More…** shows the rest.

| Action | Effect |
| --- | --- |
| Submit / Prioritize | Add work or change dispatch priority. |
| Message | Send guidance to a role at its next turn. |
| Take over / Hand back | Stop automation and drive the role's agent interactively. Hand back returns control to the engine. |
| Pause / Resume | Hold after the current turn, or interrupt now. Other tasks continue. |
| Rung | Switch a role's agent, model or effort from its next turn. |
| Open session | Inspect a role's activity without taking over. |
| Retry / Cancel | Re-run the current step, or abandon the task and keep its branch. |
| Answer | Resolve an escalation with an offered choice or your own answer. |
| Export | Write task evidence as Markdown or JSON. |
| View diff | Open the task's Git diff: all changes or one commit, file by file. |
| Command history / Diagnostics | Inspect commands, engine health and faults. |

Tmux: each task has a window with a pane per role. Default prefix `Ctrl+B`; prefix then `d` detaches
without stopping the engine. `shikiru attach` reconnects.

## Agents and recovery

- **Rung:** one agent, model and effort choice.
- **Ladder:** ordered rungs. Shikiru moves down under its recovery policy, even to another provider.
- Leader and Implementer have their own ladders. Implementer also has `low`, `normal` and `high`
  complexity ladders.

A rung in `.shikiru/config.toml` is a string `"agent:model"` or `"agent:model:effort"`, or a table
`{ agent, model, effort }`. Forms can mix in one ladder:

```toml
[roles.leader]
ladder = ["codex:gpt-6.1-sol:high", { agent = "claude", model = "claude-sonnet-5-5" }]
```

Use the table form when a model or effort contains `:` or effort is empty.

### Google Antigravity CLI (`agy`)

Install and sign in to `agy` (`agy login`); `shikiru init` and `shikiru doctor` check the binary,
version (1.5.28 or newer) and login. Its models come from `agy models`, grouped into base models with
their supported efforts, so the wizard offers the same model and effort choices as other agents:

```toml
[roles.leader]
ladder = ["agy:gemini-4-hydrogen:low"]   # model gemini-4-hydrogen, effort low
```

`agy:default` selects the runtime default model without an effort. Native model IDs keep any
suffix that is part of their name. `[agents.agy.options]` accepts:

- `compact_at_pct` (default `80`): the context use at which Antigravity CLI compacts, applied to
  every `agy` process through `AGY_CLI_AUTO_COMPACT_OVERRIDE`, including resumed turns, Helper calls
  and `agy` takeovers.
- `billing_mode` and `args`, as for the other agents.

Google documents this native compaction override in the [Antigravity CLI 1.5.15 release
notes](https://github.com/google-antigravity/antigravity-cli/releases/tag/1.5.15).

**Migration (breaking configuration):** earlier builds accepted effort-suffixed model names such as
`agy:gemini-4-hydrogen-low`. The engine refuses to start with such a rung and names its replacement;
`doctor` reports it as unsupported with the same replacement. Rewrite each one as `agy:<base model>:<effort>`, for example
`agy:gemini-4-hydrogen:low`, in `.shikiru/config.toml`, and use the same form in `--rung`, `--leader`
and `--implementer` values. The wizard writes the new form when you save a ladder.

Recovery, in short:

- **Rejected work:** another review iteration, possibly on a stronger rung.
- **Provider unavailable:** bounded backoff, then fallback.
- **Quota:** waits for reset, or moves to another provider's rung when the wait budget runs out.
- **Stall:** limited continuation attempts.
- **Auth failure or exhausted limits:** asks you. Nothing completes silently.

Quota waits show `⧗ quota` in the task's tmux tab and a `⧗ Quota blocked` strip in each affected pane.
Reset times use your local timezone. Token counts, cost and billing appear only when the agent reports them.

## Configuration and integration

Settings merge in order: packaged defaults, then `.shikiru/config.toml`, then `--set key.path=value`
for one invocation. A running engine keeps its settings; stop and start it to apply policy changes.
An invalid config keeps the last valid values and shows a header alert.

The complete list of fields and defaults is in
[defaults.toml](src/shikiru/config/defaults.toml) and [settings validation](src/shikiru/config/settings.py).
Design details are in [the design](docs/design.md#configuration-observability-and-extensions).

### Integration

Set `orchestration.integration`:

- **`merge`:** rebase and apply accepted work to the local base.
- **`squash`:** land the task as one commit on the current base, with its full tree.
- **`pr`:** push the task branch, open or adopt a GitHub PR, and wait for merge.

Shikiru never bypasses repository review policy. Task commits follow the project's documented commit
convention, or Conventional Commits, and carry a `Task: T-n` trailer.

With `pr`, `orchestration.pr_feedback` picks which reviews start a feedback round: `changes_requested`
(default) or `any_comment`. Shikiru never dismisses reviews, resolves threads or approves; it merges
only through the optional auto-merge below. A PR closed without merge escalates; only an explicit
retry opens a new PR. Once all checks have settled,
Shikiru can analyse and repair failing checks, verify and publish a fix, and wait for checks on the
new head. It escalates demonstrated external failures and exhausted repair attempts with their
evidence. A pending check keeps it waiting. `orchestration.pr_check_max_attempts` (default `3`, per
project) bounds the repair rounds. The task's dashboard briefing and Results fold, its `shikiru task T-n`
detail (human and `--json`) and the MCP `get_task` result show the active (or interrupted) repair
attempt and stage, the failing checks with their detail links, and — once attempts are exhausted —
the exhaustion reason with the exact failing checks and detail links recorded by that escalation.

When every settled failure is a runnerless GitHub Actions cancellation or a demonstrated
shard-prerequisite failure, Shikiru checks for a newer run on the same pull request or head and
waits for it. To allow one automatic rerun per head when there is no newer run, set
`orchestration.pr_rerun_runnerless = true` (default `false`). The GitHub credentials used by `gh`
need Actions read access for the evidence and Actions write access to rerun failed jobs. The
reservation and an event are recorded before the request, so a restart or uncertain response
cannot send a second automatic rerun. A second runnerless cancellation escalates with its evidence;
real failures follow the ordinary repair flow. Evidence that is missing or does not establish this
specific cause never authorizes a rerun.

A pull request's title is the Leader's accepted commit subject followed by the task ID, for example
`feat: add retries (T-12)`, and its title and description are refreshed after each accepted feedback or
check repair round.

Set `orchestration.pr_auto_merge = true` (default `false`; configuration file only; effective only with
`pr`) to have Shikiru ask GitHub to squash-merge each pull request once the base branch's requirements
are met. The PR title remains `<subject> (T-n)`; the squash commit subject adds the PR number for
navigation, for example `feat: add search (T-12) (#4)`. The whole-change description is preserved,
so a `BREAKING CHANGE:` line survives on the base branch. Shikiru withdraws the request while the
task is held or paused, cancelled, or has a feedback or check repair round in progress. It confirms
on GitHub that the request is gone before a round starts. A withdrawal that cannot be confirmed
escalates the task instead of letting the round run. It requests the merge again once the round has published or the
task resumes. It then completes the task from the merged commit as
it does without the setting. Before enabling it:

- the repository must allow auto-merge and squash merging;
- required status checks must be configured on the base branch, because without them GitHub considers
  a new pull request mergeable at once.

If GitHub refuses the request (auto-merge not allowed, squash merging disabled, missing permission),
the task escalates with GitHub's reason; Shikiru never merges directly as a substitute. Feedback that
arrives shortly before the last requirement is met may not be processed, because GitHub can merge first.

If the local base cannot fast-forward to the merged remote tip, the task escalates as integration
blocked and your uncommitted work is left untouched. Resolve it, then retry.

### Pushes

In `merge` and `squash` modes, `orchestration.push_interval_seconds` (default `14400`) sets how often
the base branch is pushed. Pushes are never forced, and task branches and tags are never pushed.
`0` pushes after every integration. A rejected push is retried with backoff. An unconfigured remote
is rechecked every `orchestration.remote_recheck_seconds` (default `60`). Pending work survives restarts.

### Caches, notifications and retries

- **Caches:** selected Git-ignored paths can be cloned into task worktrees with copy-on-write. If the
  filesystem cannot, Shikiru warns and skips them; it never silently makes a full copy. `init` and
  `doctor` suggest detected Git-ignored cache folders missing from `[repo] caches`: `.venv`,
  `node_modules`, `target`, `.gradle`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.tox`, `.next`,
  `.nuxt`, `.dart_tool` and `vendor`. Doctor also flags entries that match nothing or only paths Git
  does not ignore. Suggestions are informational and omitted when copy-on-write is unsupported.
- **Notifications:** tmux messages and an optional `notify` command report completions, escalations,
  waits and faults. Hooks should tolerate duplicates after a crash.
- **Retries:** `[orchestration.retries]` sets provider-unavailable backoff. Defaults: 30 s, ×4, 300 s
  maximum, 3 retries. Engine-tick retries are separate, under `[orchestration.faults]`.

### Automation and plugins

- CLI `--json` and the MCP server (`shikiru mcp`) expose the same operator services as the dashboard.
  The [MCP tools](src/shikiru/mcp/server.py) are the contract.
- Agent and widget plugins use Python entry points. Start from the
  [agent contract](src/shikiru/agents/contracts.py), [SDK](src/shikiru/agents/sdk/) and
  [contract test kit](src/shikiru/agents/testing/).

## Persistence

The engine runs independently of the terminal. `shikiru start` reloads state, reconciles unfinished
work and resumes eligible tasks.

- **Detach:** ends your connection only.
- **Stop:** interrupts running turns and ends orchestration. State and tmux session remain.
- **Pause or cancel one task:** other tasks keep going.

| Path | Contents |
| --- | --- |
| `.shikiru/config.toml` | Project settings. |
| `.shikiru/state.db` | Tasks, commands, events, sessions, decisions. |
| `.shikiru/backups/` | `state.db` copies from before each schema migration. The newest three are kept. |
| `.shikiru/worktrees/` | Per-task Git checkouts. |
| `.shikiru/runs/` | Prompts, reports, facts, streams and logs. |
| `.shikiru/logs/engine.log` | Rotating engine log. |

Use `doctor` for setup problems, `status` for progress, and dashboard Diagnostics for live faults.
Retention removes finished evidence after configured horizons; export anything you need to keep.
To roll back a migration, stop the engine and copy the newest file in `.shikiru/backups/` over `state.db`.
Do not repair corrupt state by deleting `.shikiru/`.

## Safety

Shikiru orchestrates agents; it does not sandbox them.

- Agents run as your user, with your environment and credentials. Use only repositories and hosts you trust.
- Claude Code defaults to `--permission-mode bypassPermissions`.
- Codex turns use `--dangerously-bypass-approvals-and-sandbox`. Agents have your filesystem and
  network access, including Git refs, hooks and configuration. Setting `agents.codex.options.args`
  replaces this default; include the flag explicitly to retain it.
- Muse defaults to `--trust-workspace --disable-sandbox --disable-approval`.
- Antigravity CLI turns use `--dangerously-skip-permissions` with per-call settings that allow
  host access (`allowNonWorkspaceAccess`).
- Worktrees separate task files but do not isolate tasks from the main checkout or each other.
- Project instructions and notification commands run with your privileges.
- Prompts, reports and exports can contain sensitive content. Review them before sharing.

Review changes and commits before you trust them. A passing agent review does not prove correctness.

## Shikiri-yaku

[Shikiri-yaku](https://github.com/ferrum-code-dev/shikiri-yaku) is a companion service that watches
your projects' escalations, handles routine ones (retries, quota waits, restarts, approved installs)
and forwards the rest to Telegram. It uses only `shikiru mcp` and the CLI.

## Contributing and design

See [CONTRIBUTING.md](CONTRIBUTING.md) for validation, real-agent checks and releases.
[The design](docs/design.md) explains architecture and invariants, including
[writing an agent plugin](docs/design.md#writing-an-agent-plugin). Interface references:
[CLI examples](docs/design/references/cli-output-examples.html) and
[dashboard reference](docs/design/references/dashboard-example.html).
