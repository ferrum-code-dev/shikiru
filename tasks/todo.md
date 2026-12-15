# Work

- [ ] Implement configurable task branches and Jira identification in one PR; follow [the implementation plan](plan.md).

## Acceptance criteria
- An optional validated branch template renders supported placeholders with the existing slug behavior across integration modes while the unconfigured default remains unchanged and asks no Jira question.
- The initiating Jira ticket or explicit `NO-JIRA` is selected from clear descriptions, and ambiguous or absent initiators trigger an escalation recommending `NO-JIRA` with validated free-text Jira input.
- Children inherit the parent's persisted decision, and decisions and task branches remain stable across retries, interruptions, restarts, configuration changes, and migration of existing tasks.
- Invalid templates, invalid rendered Git names, and branch collisions fail visibly without adopting, overwriting, or deleting unrelated work.
- Documentation and meaningful domain and integration tests cover the complete workflow, and the required final project check passes.
