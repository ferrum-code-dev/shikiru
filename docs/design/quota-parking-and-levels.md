# Quota parking and implementer levels

Status: proposed, not implemented. [design.md](../design.md) describes the current behaviour.

## Problem

One ladder does two jobs: quality escalation after rework, and fallback when an agent is not
available. When quota leaves no usable rung and the reset is further away than
`max_quota_wait`, the task escalates. An escalation never resumes on its own, so the task stays
stopped after the quota returns.

The work has two independent steps. A comes first.

## A. Park instead of escalate

No configuration change.

- **Trigger:** quota leaves no usable agent for the role.
- **While parked:** the task keeps its worktree and step, frees its slot and shows the wake time.
- **Wake:** at the earliest reset, or when a probe shows free quota. With an unknown reset, the
  engine keeps probing.
- **Refused after wake:** the task parks again.
- **`max_quota_wait`:** still decides when a ladder moves to another agent. It no longer causes
  an escalation. A longer park sends one notification.
- **Existing quota escalations:** stay open until the Operator resolves them.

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

### Selection

- A task starts at the level of its complexity.
- Rework raises the level after `escalate_after` rejections.
- At step start, the engine takes the first free rung in the level, then in higher levels. It
  never takes a lower level.
- The task keeps that rung for the step. If the rung fails during the step, the next one is
  chosen in the same order.
- The task stores its level, not the level it borrowed from.
- The Leader takes the first free rung of its `ladder` in the same way.

### When no candidate is free

Candidates are the rungs of the task's level and of all higher levels.

| Cause over all candidates    | Result           |
|------------------------------|------------------|
| Quota                        | Park             |
| Quota mixed with auth/outage | Park             |
| Auth or outage only          | Escalate as today |

### Compatibility

- With `levels`, the Implementer's `ladder` and `complexity` ladders are ignored, including
  `--set` changes to them.
- Without `levels`, behaviour is as today, plus A.
- `doctor` warns, and does not fail, when the Implementer defines `ladder` or `complexity`
  ladders. The warning also says when they are ignored.
- A running task stores its level by name. After a project changes to `levels`, running tasks
  start from their complexity level. Promotions from earlier rework are lost once.
- `init`, the wizard and the dashboard editor write `levels`. They never rewrite an existing
  configuration on their own.

## Proposed defaults to confirm

- **Manual rung pin:** if the pinned agent is blocked, the task parks. Today an automatic move
  drops the pin.
- **Quota cost:** a low task may borrow from `high`, and so use the quota of the strongest agents.

## Out of scope

A block was once released on a reading of 99.47% used while the provider still refused calls.
This needs a separate investigation.
