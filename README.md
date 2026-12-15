# Shikiru (しきる)

[![Release](https://img.shields.io/github/v/release/ferrum-code-dev/shikiru?include_prereleases)](https://github.com/ferrum-code-dev/shikiru/releases)
[![License](https://img.shields.io/github/license/ferrum-code-dev/shikiru)](https://github.com/ferrum-code-dev/shikiru/blob/main/LICENSE)
[![CI](https://github.com/ferrum-code-dev/shikiru/actions/workflows/ci.yml/badge.svg)](https://github.com/ferrum-code-dev/shikiru/actions/workflows/ci.yml)

Shikiru runs coding agents as a team on one request and returns a reviewed change.
It asks you only when a decision needs human judgment.
It runs locally with Git worktrees, a persistent engine and a tmux dashboard.
Built-in agents: Claude Code, Codex CLI, Muse Code and Google Antigravity CLI (`agy`).

Routine escalations for you, the rest to your phone? See [shikiri-yaku](https://github.com/ferrum-code-dev/shikiri-yaku).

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

| Role | Job |
| --- | --- |
| **Operator** | You. Submit requests, set policy, inspect results, answer decisions. |
| **Leader** | Triages requests, plans larger work, reviews changes. |
| **Implementer** | Changes code, runs checks, resolves conflicts. |
| **Helper** | Rebuilds missing reports or classifies unknown failures. |
| **Engine** | Deterministic coordinator: schedules tasks, validates reports, manages Git, records state. |

Each request gets a task ID (`T-1`), a branch and a worktree.
The Leader routes it as **Implement** or **Plan**; see [workflow](docs/design.md#workflow).
Accepted work rebases onto the base branch and integrates locally or through a GitHub pull request.
Requests needing your input become **escalations** (`E-1`).
Other tasks keep running.

## Requirements

- Python 3.14+ and [uv](https://docs.astral.sh/uv/).
- Git 2.45+ and tmux 3.5+.
- One Git repository per project, committed at its root. No submodules or multi-repo projects.
- One of Claude Code, Codex CLI, Muse Code or `agy`, installed and signed in.
- `gh` and a GitHub remote, only for pull-request integration.

## Install and update

```sh
uv tool install shikiru-cli
shikiru --help
```

The distribution is `shikiru-cli`; the command is `shikiru`.
Avoid `--editable` for a long-running install.

```sh
uv tool upgrade shikiru-cli
shikiru restart          # refuses while a task runs; add --force to override
```

Update, then run `shikiru restart` in each project; it also starts a stopped engine.
The engine keeps the code it started with. Only `start` and `restart` migrate `state.db`; other commands refuse an older one until then.
Reload the dashboard with `shikiru restart --kill-session` or plus `respawn-window -k` at the tmux prompt (`Ctrl+b`, then `:`).
`--kill-session` closes the tmux session after the engine stops; this disconnects clients and terminates processes in its panes.
Run it from outside that session, since closing also ends the command running in it.
Pin a version with `uv tool install shikiru-cli==<version>` and `shikiru restart`.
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

`init` checks the repository, sets ladders, trackers, caches, limits and integration mode, then writes `.shikiru/config.toml` and runs Doctor.
Use `init --yes` for editable defaults, then replace the models and run `doctor`.
`doctor --probe` adds live checks.

## CLI

Commands find the nearest `.shikiru/` above the current directory, except inside a task worktree
(`.shikiru/worktrees/`), where they need `--project`.
Use `--project VALUE` for a live project name or a directory path.
A value starting with `/`, `~`, `./` or `../` is always a path.
Run `--help` for options and exit codes.

| Command | Use |
| --- | --- |
| `init` | Configure a repository. `--yes` writes defaults. |
| `start` | Start or reuse the engine and tmux session. `--attach` enters it. |
| `stop` | Stop orchestration, keep state and panes. |
| `restart` | Stop and start the engine on installed code. |
| `submit "REQUEST"` | Queue work and print its task ID. |
| `status` | Engine, queue, tasks, escalations, usage. `--watch` for updates. |
| `task` | List tasks; `--status STATUS` filters. `task T-1` shows one task. |
| `escalation` | List open escalations. `escalation E-1` shows one. |
| `ls` | List project sessions. |
| `attach` | Attach to the selected project, or pick a numbered session. |
| `doctor` | Diagnose requirements, config, plugins and state. |
| `mcp` | Serve operator tools over stdio to an MCP client. |

Control one task with one action: `shikiru task T-2 --pause [--now] | --resume | --retry | --cancel | --wait [--timeout SECONDS]`.
Control one escalation with one resolution: `shikiru escalation E-1 --answer TEXT | --retry [--rung AGENT:MODEL[:EFFORT]] | --accept | --cancel`, or `shikiru escalation E-1 --wait [--timeout SECONDS]`.
Wait returns at once when already done, open or resolved.
`--after` is repeatable; `--leader` and `--implementer` pin `agent:model[:effort]`.
Prioritize, message, rung changes, take-over, hand-back, export, diff, the wizard and fault dismissal exist only through MCP and the dashboard.
Deleting `.shikiru/` loses its state.
One attached client per project session.

```sh
shikiru status --watch
shikiru task T-2 --pause --now
shikiru task T-2 --wait --timeout 600
shikiru escalation E-1 --answer "Use the existing parser"
shikiru escalation --wait
shikiru --json status
shikiru --project /path/to/project --set orchestration.max_parallel=1 start
```

Details: [operator views](docs/design.md#operator-intervention-and-views) and [CLI examples](docs/design/references/cli-output-examples.html).

### JSON output

`--json` works before or after the command name of every command with JSON output. Results go to stdout as JSON. A failure goes to stderr as JSON with the kind (`error`), `message`, `exit_code` and `hints`, the repair commands the text output shows. The exit code is unchanged. See the [JSON error contract](docs/design.md#json-error-contract).

### Remote hosts

`--host HOST` is a global option like `--project`.

```sh
shikiru --host buildbox --project /srv/app status
shikiru --host buildbox attach
```

`--host` forwards all remaining arguments over `ssh` to a remote `shikiru`; `--project` is a remote path.
The remote host needs `shikiru` on `PATH`, SSH access, tmux and the same interpreter dependencies.
`attach` and `start --attach` always use a pseudo-terminal.
Other interactive commands use one when stdin, stdout and stderr are all terminals, combining streams; `--json`, `mcp` and redirected streams keep streams separate.
Use the global form; `ls --host` and `attach --host` are removed.

## Dashboard

- **Home:** engine, repository state, queue, active work, decisions, usage.
- **Task details:** briefing, results, dependencies, reports and Git evidence, activity, sessions.
- Keys: `Up`/`Down` select, `f` filter, `/` search, `m` load older, `?` help.
- **Diff:** with Results selected, `d` opens the Git diff (**All changes** by default); `f` toggles full screen, `Esc` closes.

Open **Actions** with `Ctrl+P` or `F12`, or your tmux prefix then Space.

| Action | Effect |
| --- | --- |
| Submit / Prioritize | Add work or change priority. |
| Message | Send guidance for the next turn. |
| Take over / Hand back | Drive the role interactively. |
| Pause / Resume | Hold or interrupt now. |
| Rung | Switch agent, model or effort. |
| Open session | Inspect a role. |
| Retry / Cancel | Re-run or abandon, keep the branch. |
| Answer | Resolve an escalation. |
| Export | Write evidence as Markdown or JSON. |
| View diff | Open the Git diff. |
| Command history / Diagnostics | Inspect commands, health and faults. |

Each task has a tmux window with a pane per role.
Default prefix `Ctrl+B`; prefix then `d` detaches without stopping the engine.
`shikiru attach` reconnects.

Details: [views](docs/design.md#operator-intervention-and-views) and [dashboard reference](docs/design/references/dashboard-example.html).

## Agents and recovery

A **rung** is one agent, model and effort choice; a **ladder** is an ordered list of rungs.
Shikiru moves down under its recovery policy, even to another provider.
Leader and Implementer have their own ladders; Implementer also has `low`, `normal` and `high` complexity ladders.

A rung is `"agent:model"`, `"agent:model:effort"` or a table `{ agent, model, effort }`.

```toml
[roles.leader]
ladder = ["codex:gpt-6.1-sol:high", { agent = "claude", model = "claude-sonnet-5-5" }]
```

Use the table form when a model or effort contains `:` or effort is empty.
For `agy`, sign in with `agy login` and use `agy:<base model>:<effort>`.
To confine `agy` to its task, set `sandbox = "on"` under `[agents.agy.options]`; the default is `"off"`.

Recovery: rejected work gets another iteration; unavailable providers back off then fall back; quota waits or moves to another provider; stalls get limited continuations; auth failure asks you.
Nothing completes silently.
Quota waits show `⧗ quota` in the task's tmux tab and `⧗ Quota blocked` in each affected pane.

Details: [scheduling and recovery](docs/design.md#scheduling-agent-selection-and-recovery).

## Configuration and integration

Settings merge: packaged defaults, then `.shikiru/config.toml`, then `--set key.path=value` for one invocation.
A running engine keeps its settings; stop and start it to apply policy changes.
Full fields: [defaults.toml](src/shikiru/config/defaults.toml) and [settings validation](src/shikiru/config/settings.py).

Set `orchestration.integration` to **`merge`**, **`squash`** or **`pr`**; see [Git integration](docs/design.md#git-integration-and-lifecycle).

- `merge` rebases and applies accepted work to the local base.
- `squash` lands the task as one commit with its full tree.
- `pr` pushes the branch, opens or adopts a GitHub PR and waits for merge.

Optionally set `[repo].branch_template`, for example `"feature/{jira_id}-{slug}"`. Templates
accept `{task_id}`, `{slug}` and `{jira_id}`. Without a template, branches keep the
`shikiru/T-n-slug` format and Jira is never requested. See [the design guide](docs/design.md#task-branches-and-jira-identification)
for Jira selection and branch safety.

Shikiru never bypasses repository review policy.
Task commits follow the project's commit convention, or Conventional Commits, and carry a `Task: T-n` trailer.
With `pr` it never dismisses reviews, resolves threads, approves or merges directly; closed PRs escalate and only an explicit retry opens a new PR.
Check repair, runnerless reruns, auto-merge and push interval are configured per [configuration](docs/design.md#configuration-observability-and-extensions).
Caches, notifications and retries are documented there.
`--json` and `shikiru mcp` expose the same operator services as the dashboard; the [MCP tools](src/shikiru/mcp/server.py) are the contract.

## Persistence

The engine runs independently of the terminal; `shikiru start` reloads state and resumes eligible tasks.

| Path | Contents |
| --- | --- |
| `.shikiru/config.toml` | Project settings. |
| `.shikiru/state.db` | Tasks, commands, events, sessions, decisions. |
| `.shikiru/backups/` | `state.db` copies before each schema migration (newest three kept). |
| `.shikiru/worktrees/` | Per-task Git checkouts. |
| `.shikiru/runs/` | Prompts, reports, facts, streams and logs. |
| `.shikiru/logs/engine.log` | Rotating engine log. |

Export anything you need to keep; retention removes finished evidence after configured horizons.
To roll back a migration, stop the engine and copy the newest file in `.shikiru/backups/` over `state.db`.
Do not repair corrupt state by deleting `.shikiru/`.

## Safety

Shikiru orchestrates agents; it does not sandbox them.

- Agents run as your user, with your environment and credentials. Use only repositories and hosts you trust.
- Claude Code defaults to `--permission-mode bypassPermissions`.
- Codex turns use `--dangerously-bypass-approvals-and-sandbox`. Agents have your filesystem and network access, including Git refs, hooks and configuration. Setting `agents.codex.options.args` replaces this default; include the flag explicitly to retain it.
- Muse defaults to `--trust-workspace --disable-sandbox --disable-approval`.
- Antigravity CLI turns use `--dangerously-skip-permissions` with per-call settings that allow host access (`allowNonWorkspaceAccess`). With `sandbox = "on"` they run in its native sandbox instead: writes are limited to the task worktree, its Git metadata, the plans and the run directory.
- Worktrees separate task files but do not isolate tasks from the main checkout or each other.
- Project instructions and notification commands run with your privileges.
- Prompts, reports and exports can contain sensitive content. Review them before sharing.

Review changes and commits before you trust them.
A passing agent review does not prove correctness.

Details: [trust boundaries](docs/design.md#trust-and-implementation-boundaries).

## Contributing and design

See [CONTRIBUTING.md](CONTRIBUTING.md) for validation, real-agent checks and releases.
[The design](docs/design.md) explains architecture and invariants, including [writing an agent plugin](docs/design.md#writing-an-agent-plugin).
Interface references: [CLI examples](docs/design/references/cli-output-examples.html) and [dashboard reference](docs/design/references/dashboard-example.html).
