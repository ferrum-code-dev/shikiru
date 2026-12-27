# Quota waits and implementer levels

Status: Part A and Part B core (config, persistence, selection, recovery) implemented; Part B tooling (`doctor`, `init`, wizard, ladder editor) pending. [design.md](../design.md) describes the current behaviour.

## Problem

One ladder does two jobs: quality escalation after rework, and fallback when an agent is not
available. When quota leaves no usable rung and the reset is further away than
`max_quota_wait`, the task escalates. An escalation never resumes on its own, so the task stays
stopped after the quota returns.

The work has two independent steps. A comes first.

## A. Wait instead of escalate

No new configuration key and no new task state.

- **State:** the task is `queued` with the wait reason `quota`. A running task can return to this
  state. It keeps its step and worktree and frees its slot.
- **Wake time:** shown where quota waits already show: task list, task detail, usage banner and
  `shikiru status`. Example: `waiting: agy quota · retry at 01:40`.
- **Early wake:** every `quota_refresh.interval_seconds` the engine asks the agent plugin for the
  current quota. Free quota releases the block. If a plugin cannot report it, the engine retries
  at the reset time, or after the standard retry delay when the reset is unknown.
- **Refused after wake:** the task waits again.
- **Notification:** one message per wait when a task queues because no agent is free, through the
  tmux message and `notify.command`. Example: `T-21 waiting for quota until Dec 29 18:17`.
- **Existing quota escalations:** stay open until the Operator resolves them.

### `max_quota_wait`

It has one meaning: how long to wait for the current agent before taking another one. The
default changes from 8 hours to 5 minutes.

| Situation                              | Result                              |
|----------------------------------------|-------------------------------------|
| Reset within `max_quota_wait`          | Wait; keep the slot and the session |
| Reset later, another agent free        | Switch                              |
| Reset later, no agent free             | Queue until the earliest reset      |

## B. Named implementer levels

```toml
[roles.implementer.levels]
low    = ["muse:muse-ember-1.0:medium", "codex:gpt-6-luna:high"]
normal = ["claude:claude-haiku-5-5:high", "codex:gpt-6-luna:max"]
high   = ["codex:gpt-6.1-terra:high", "claude:claude-sonnet-5-6:high"]
```

A level is a pool of interchangeable rungs. The order in the array is the preference.

### Configuration

- The names are the task complexities. Their order is fixed: `low`, `normal`, `high`.
- All three levels are required and none can be empty. Otherwise the configuration is invalid.
- Only the Implementer has levels. The Leader and the Helper keep `ladder`, which for them is
  already a plain fallback list.
- The wizard screens do not change. `Base` stays required, and Low, Normal and High stay
  optional. The wizard writes all three levels and fills each blank one from `Base`.
- `--set` supports `levels`, for example `--set 'roles.implementer.levels.high=[...]'`.

### Selection

- A task starts at the level of its complexity.
- After `escalate_after` rejections, rework goes up one level and skips the current agent, model
  and effort. At `high`, it takes the next rung in the pool. This keeps escalation when levels
  hold the same rungs.
- At step start, the engine takes the first free rung in the level, then in higher levels. It
  never takes a lower level. A rung also counts as free when its reset is within
  `max_quota_wait`.
- The task keeps that rung for the step. If the rung fails during the step, the next one is
  chosen in the same order.
- The task stores its level, not the level it borrowed from.
- The Leader takes the first free rung of its `ladder` in the same way.

### When no candidate is free

Candidates are the rungs of the task's level and of all higher levels.

| Cause over all candidates    | Result           |
|------------------------------|------------------|
| Quota                        | Wait             |
| Quota mixed with auth/outage | Wait             |
| Auth or outage only          | Escalate as today |

### Compatibility

- With `levels`, the Implementer's `ladder` and `complexity` ladders in the configuration file
  are ignored. A `--set` of one of them is an error.
- Without `levels`, behaviour is as today, plus A.
- `doctor` warns, and does not fail, when the Implementer defines `ladder` or `complexity`
  ladders. The warning also says when they are ignored.
- A running task stores its level by name. After a project changes to `levels`, running tasks
  start from their complexity level. Promotions from earlier rework are lost once.
- `init`, the wizard and the dashboard editor write `levels`. They never rewrite an existing
  configuration on their own. The editor shows the `normal` level as `Base`.

## Proposed defaults to confirm

- **Manual rung pin:** if the pinned agent is blocked, the task waits. Today an automatic move
  drops the pin.
- **Quota cost:** a low task may borrow from `high`, and so use the quota of the strongest agents.

## Out of scope

A block was once released on a reading of 99.47% used while the provider still refused calls.
This needs a separate investigation.
