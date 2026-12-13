# Todo: Muse Code agent plugin

Plan: [plan.md](plan.md). Each entry is a separate task, ordered by the dependencies in the plan report. Run `uv sync --locked` first in a fresh worktree and check that imports resolve to it. Each phase ends green (`PYTEST_ADDOPTS='--dist=loadfile' uv run poe check`) and uses conventional commits.

### Phase 0: captures and spikes (no code)

- [x] 1. Capture redacted genuine exec --json streams in an empty scratch git repository

## Acceptance criteria
- Capture redacted genuine `exec --json` streams in an empty scratch git repository: first turn, resumed turn (`--session-id`), tool turn, stopped turn (`SIGTERM`), headless `--output-schema` result.

- [x] 2. Capture the failure streams and stderr

## Acceptance criteria
- Capture the failure streams and stderr: rejected `META_API_KEY`, missing credentials (empty `XDG_CONFIG_HOME`), unknown model, step cap.

- [x] 3. Capture Muse version, usage and model catalog

## Acceptance criteria
- Capture `muse --version`, `muse usage --json` (logged in and logged out) and a `model/list` reply.

- [x] 4. Capture a successful Muse compaction

## Acceptance criteria
- Spike: force a successful compaction (long conversation, thresholds just above the 2.2% startup prompt) and capture the `context_compaction_installed` event from `session.jsonl`; record how a session id maps to the log path and whether `XDG_DATA_HOME` moves it.

- [x] 5. Confirm the allowance window length

## Acceptance criteria
- Spike: confirm the allowance `window` length (5 hours?) from `usage/changed` `windowDurationMins`.
- Confirmed: `windowDurationMins` is `300` (5 hours). The Muse SDK project recorded a `usage/changed` observation of a 300-minute window after a short turn ([issue #44](https://github.com/meta-models/muse-code-sdk/issues/44)); the protocol schema describes it as the provider's 5-hour-class block ([field reference](https://meta-models.github.io/muse-code-sdk/next/generated/msp/types/subscriptionusagewindow/)). Local reproduction was unavailable because this Muse CLI session is not logged in.

- [x] 6. Verify turn prompt file availability

## Acceptance criteria
- Spike: check whether the engine's `prompt.md` is in `turn_dir` when a turn starts, and decide between reusing it and writing a prompt file.
- Confirmed: `TurnManager._prepare_turn_dir` writes `turn_dir/prompt.md` before `TurnManager.run` invokes `on_start`; the agent's `start_turn` runs afterward in `_attempts`. Muse can pass that existing file to `--prompt-file`; retain the plan's write-if-missing fallback as a defensive path.

- [x] 7. Measure Muse doctor and catalog latency

## Acceptance criteria
- Measure `muse --version`, `muse usage --json` and the `muse serve` catalog round trip (cold and warm) to set the doctor and catalog timeouts.
- Measured with Muse 1.4.15, logged in, `MUSE_NO_AUTO_UPDATE=1`; wall clock from spawn to exit (version, usage) or to the `model/list` reply, then stdin closed and exit awaited (catalog). Warm: the normal data home, 10 runs. Cold: a fresh `XDG_DATA_HOME`, `XDG_CACHE_HOME` and `XDG_STATE_HOME` per run, 5 runs; the OS page cache was not dropped (no root). Each catalog call starts its own `muse serve`, so cold and warm differ by Muse's on-disk state, not by process start.
- `muse --version`: warm median 10 ms (9–12, n=10); cold median 10 ms (9–11, n=5).
- `muse usage --json`: warm median 2.19 s (1.33–2.60 s, n=10); cold median 1.70 s (0.92–2.29 s, n=5); every run exited 0 with an allowance. Network-bound. Without the auto-update guard (n=5): median 1.47 s (1.10–2.46 s), no clear difference.
- Catalog round trip: warm median 458 ms (455–493 ms, n=10), `providerCatalog` with 4 models, shutdown 9 ms. Initialize and `model/list` replies arrive about 1 ms apart, so the round trip is almost all server start-up.
- Catalog, cold: median 484 ms (483–494 ms, n=5) with the login credential copied but no cached catalog. It returns `bundledCatalog` with **zero models** and no error, and three consecutive cold calls did the same. Neither `muse serve` nor `muse usage` wrote the cache, so a machine without it would show no Muse models. The source of the cache is not established. The catalog must treat an empty bundled catalog as not authoritative (an error), never as "no models".
- Timeouts (for entries 20 and 25): `muse --version` and `muse usage --json` use the shared `DOCTOR_TIMEOUT_SECONDS` (60 s, about 23× the slowest usage run), so no Muse-specific doctor constant. Catalog: 10 s, about 20× the slowest round trip of 494 ms. Claude uses 20 s.

- [x] 8. Check default model handling

## Acceptance criteria
- Check how `claude` and `codex` treat the `default` model that non-interactive `init` writes, and decide Muse's behaviour to match.
- Claude Code 2.1.322 documents `default` as a model selection resolved to the account, organization, or configured runtime default. Its bounded local CLI probe produced no output before interruption, so this finding is based on [Claude's model configuration docs](https://code.claude.com/docs/en/model-config).
- Codex CLI 0.167.1 documents `--model` as overriding the configured model, and `codex debug models` lists concrete slugs without a `default` entry. The local `codex exec --model default` probe failed before model validation because the app server could not initialize (`Operation not permitted`). Runtime handling is therefore **unverified**; do not infer rejection from catalog absence.
- Decision for Muse: support the `default` sentinel so generated `muse:default` works, matching Claude's documented behavior. Add `ModelCatalog.supports_runtime_default`; `assess_model_choice` accepts the sentinel only when declared, so `PluginChecks`, Doctor and the ladder editor agree. Muse declares it, skips model context lookup for the sentinel, and omits `--model` at turn start, using its observed runtime default (`muse-ember-1.0`) rather than the catalog default (`muse-wonder-1.0`). This expands later catalog, shared assessment, turn sequence and integration-test entries as recorded in `tasks/plan.md`.

- [x] 9. Review wizard and plugin checks

## Acceptance criteria
- Read the wizard and `PluginChecks` flow once more against the plan's "Init, the wizard and doctor" section.
- Reviewed against `plan.md` "Init, the wizard and doctor" (items 1–6). Matches the code: detection runs `PluginChecks.check(name, {})` with no models and no catalog (`ProjectDetectors._agents`); the ladder picker lists only agents with an error-free catalog and at least one `offered` model (`InitWizardApp._load_model_catalogs`); headless gates the Helper scope; blank `args` writes `[]` and `options_rejection` focuses the rejected key; `render_config` uses the alphabetically first passing agent; the final Doctor passes configured models and the catalog (`Doctor._plugin_checks`); core code names no provider.
- Not yet present, as the plan expects: `ModelCatalog.supports_runtime_default`, the `default` sentinel, and the Muse plugin (entries 11 and 19–25).
- Open for the plan: a catalog error reaches the final Doctor as "could not be fully verified" (`_model_choices_check`), so the plugin still passes. The ladder step reads its catalog with options `{}` before the Agents step, so `args` that select a model are caught only at Doctor time. Codex behaves the same. Decide whether Muse should fail Doctor in that case.
- Muse's catalog should set `complete=True`, as Codex does. Claude's catalog leaves it `False`, so `assess_model_choice` would not reject unknown models for Claude.

- [x] 10. Document Muse fixtures

## Acceptance criteria
- Write `tests/fixtures/agents/muse/README.md` (version, date, what is redacted, what is synthetic).

### Phase 1: options and parser

- [x] 11. Add Muse options and protocol constants

## Acceptance criteria
- `plugins/agents/muse/__init__.py`, `options.py`: constants (`muse`, `exec`, `--json`, `--session-id`, `--prompt-file`, `--output-schema`, flags, record types), `MuseOptions` (`args` default `--trust-workspace --disable-sandbox`, `compact_at_pct`, `billing_mode`), `MUSE_SETTINGS` from `shared_settings`.
- Shared `ModelCatalog.supports_runtime_default` capability and `assess_model_choice` behavior: `default` is supported only when the catalog declares it.

- [x] 12. Parse Muse turn streams

## Acceptance criteria
- `turn.py`: `MuseTurnParser.feed/finish` maps records to signals (session, message, tools, usage, quota, terminal), malformed-line handling, interrupted turns and resumed usage accumulation. Tool detail is reported as soon as output arrives; uncorrelated results are deduplicated against pending calls using the started call ID or scheduled idempotency key.

- [x] 13. Classify Muse failures and reset times

## Acceptance criteria
- Failure classification (auth, quota with reset selection, unavailable, other, unknown) as a pure function; reset selection through `ResetTimeParser`.

- [x] 14. Test Muse stream parsing and failure rules

## Acceptance criteria
- Unit tests over the Phase 0 fixtures: one table per rule, including unrecognised text -> `UNKNOWN`; test shared model-choice assessment with and without runtime-default support. Tool fixtures cover immediate detail, same-call uncorrelated-result deduplication for bash and file tools, and unnamed unrelated results.

### Phase 2: process sequence and compaction

- [x] 15. Read Muse session logs

## Acceptance criteria
- `session_log.py`: locate the session log, read compaction and `model_completed` events, count compactions at turn start.

- [x] 16. Run Muse turn processes

## Acceptance criteria
- `MuseTurnSequence.start/advance`: argv (`exec --json`, optional `--session-id`, `--model`, `--reasoning-effort`, compaction thresholds, `args`, `--prompt-file`), environment with `MUSE_NO_AUTO_UPDATE=1`, one retry after a context failure. Omit `--model` for the `default` rung. Create `prompt.md` from `spec.prompt` when the engine has not written it; `compact_at_pct` accepts 0 to 99.0.

- [x] 17. Report Muse compaction and context usage

## Acceptance criteria
- Compaction signals from the session log; `context_used_pct` from the prompt estimate.

- [x] 18. Test Muse thresholds and session logs

## Acceptance criteria
- Unit tests for threshold-to-flag mapping and log parsing.

### Phase 3: agent, doctor, quota, interactive

- [x] 19. Implement the Muse agent

## Acceptance criteria
- `agent.py`: `MuseAgent.start_turn` (`StreamingTurn.start`), `interactive_command`, `settings`, `billing_declaration`, `create` with `options_error`.

- [x] 20. Add Muse installation and login checks

## Acceptance criteria
- `doctor([])` (the init/wizard detection gate): binary, version (warn off the tested `1.4.15`), login = `muse usage --json` exit 0 **or** non-empty `META_API_KEY` ("not verified by doctor"). Quick, bounded, deterministic; failing any check hides Muse from init and the wizard.

- [x] 21. Check Muse models and compaction in doctor

## Acceptance criteria
- `doctor(models)`: add model checks against the catalog and the compaction threshold versus the startup prompt; no turn is run. Preserve the declared `default` sentinel through shared checks and skip model-specific context lookup for it.

- [x] 22. Expose and validate Muse settings

## Acceptance criteria
- Settings: exactly `compact_at_pct`, `billing_mode`, `args` (default `--trust-workspace --disable-sandbox`); `create()` rejects unknown keys via `options_error`.

- [x] 23. Read Muse quota

## Acceptance criteria
- `read_quota`: `muse usage --json` -> `QuotaReading` (null allowance -> `None`).

- [x] 24. Test Muse doctor and quota integration

## Acceptance criteria
- Integration tests with a fake `muse` executable on `PATH`: missing binary, logged out, logged in, quota probe.

### Phase 4: model catalog

- [x] 25. Implement Muse model catalog transport

## Acceptance criteria
- `catalog.py`: one-shot `muse serve --disable-shell --disable-write --no-session-log` client (`initialize`, `initialized`, `model/list`), timeouts, clean shutdown, parse into `ModelCatalog`.

- [x] 26. Expose the Muse model catalog

## Acceptance criteria
- `MuseAgent.model_catalog()` with caching and an error catalog on failure; `complete=True`, each model `offered`; `supports_runtime_default=True`; ambiguous-`args` error like Codex; bounded by the measured timeout. The wizard lists an agent in ladders only when this succeeds, so this phase gates wizard support.

- [x] 27. Test Muse model catalog discovery

## Acceptance criteria
- Tests: parser unit tests; integration test against the fake executable speaking the same lines; assert the catalog advertises runtime-default support without adding a synthetic model choice.

### Phase 5: helper headless

- [x] 28. Implement Muse headless calls

## Acceptance criteria
- `headless.py`: `MuseHeadless.ask` (prompt and schema in a temp directory, flags per the plan, timeout, parse the final JSON object, `HeadlessOutputError` on missing or invalid output); omit `--model` when the rung is `default`.

- [x] 29. Expose Muse headless support

## Acceptance criteria
- `MuseAgent.headless()` returns it; add the `PLR0917` ignore. The wizard offers an agent for the Helper scope only when this is non-`None`.

- [x] 30. Test Muse headless calls

## Acceptance criteria
- Tests: success, invalid JSON, missing result, non-zero exit, via the fake executable.

### Phase 6: wiring, contract suite, docs

- [x] 31. Register the Muse agent

## Acceptance criteria
- `pyproject.toml`: entry point, keyword, ruff ignore; confirm `uv run lint-imports` passes.

- [x] 32. Add Muse agent contract tests

## Acceptance criteria
- `tests/integration/test_muse_headless_contract.py` on `AgentContractSuite`; adjust the suite for internal compaction if no real `installed` event could be captured (separate commit `test(agents): allow agents that compact internally`).

- [x] 33. Update built-in agent tests

## Acceptance criteria
- Update `tests/integration/test_operator_plugin_checks.py` (settings defaults for `muse`) and any test enumerating the registered agents.

- [x] 34. Test Muse setup and wizard integration

## Acceptance criteria
- Wizard/init integration tests with a fake `muse` on `PATH`: offered when installed and logged in or `META_API_KEY` only; absent when missing or logged out; selectable for Leader, Implementer and Helper; `default` validates only for catalogs that declare runtime-default support through `PluginChecks`, Doctor and the ladder editor; slow `muse serve` shows the catalog error; generated `[agents.muse]` section.

- [x] 35. Document Muse design and trust boundaries

## Acceptance criteria
- `docs/design.md`: agent list, quota rule, compaction, trust boundary (sandbox disabled).

- [x] 36. Document Muse prerequisites and live tests

## Acceptance criteria
- `README.md`, `CONTRIBUTING.md`: built-in agents, prerequisites (`muse login`), live-test constants.

### Phase 7: live verification

- [x] 37. Run Muse live contract checks

## Acceptance criteria
- Live contract checks with a real `muse` (`SHIKIRU_E2E=1`, as for Codex): first turn writes a valid report, usage, stop leaves the session resumable, headless `ask`, compaction.

- [x] 38. Verify Muse through the engine in tmux

## Acceptance criteria
- Opt-in e2e rung with a Muse ladder; verify an unattended run through the engine in tmux, including `interactive_command` take-over and a commit from a linked worktree.

- [x] 39. Run the final project check

## Acceptance criteria
- `PYTEST_ADDOPTS='--dist=loadfile' uv run poe check` green on the final tree.

- [x] 40. Replace synthetic failure captures when available

## Acceptance criteria
- Replace synthetic quota/overload fixtures with real captures when the first occurrence is seen.

### Phase 8: helper schema fix (T-157)

- [x] 41. Compose self-contained helper schemas

## Acceptance criteria
- `classify_failure` and `rebuild_report` send one root object schema with every `$ref` resolved and no top-level `oneOf`; the schema is valid for Claude, Codex and Muse; `unrecoverable` is a field of that object.

- [x] 42. Test composed helper schemas with a JSON Schema validator

## Acceptance criteria
- Every report kind and the classification schema pass `check_schema`, resolve all references and accept an Unrecoverable payload; the classification sample is accepted; a completed report with null optional fields is returned.

- [x] 43. Check Muse helper trust and session-log flags

## Acceptance criteria
- Determine whether untrusted workspace and `--no-session-log` make the Muse helper rung fail with a valid schema.

### Phase 9: Muse context usage (T-160)

- [x] 44. Report Muse context usage from the catalog window

## Acceptance criteria
- `start_turn` awaits the cached catalog and passes the window of the rung's model to the turn; `UsageReported.context_used_pct` is the latest prompt estimate over that window, capped at 100.
- A catalog that is unavailable or lacks the model leaves `context_used_pct` unknown and emits an `EvidenceFault` naming the reason; no window is guessed, and a previous turn's share is cleared rather than carried over.
- The fake Muse integration tests cover a listed window (25% for 50,000 of 200,000 tokens), an unlisted model and an unavailable catalog.

### Phase 10: expired quota windows (T-162)

- [x] 45. Show an expired quota window as unknown

## Acceptance criteria
- A window whose known reset has passed shows `○ --%` and `resets unknown` in the dashboard and `shikiru status`; a window without a reset keeps its percentage and shows `resets unknown`.
- The stored reading, block logic, JSON output and blocker evidence keep the raw values; the rule lives once in `effective_used_pct` and `reset_is_known`.
- Domain tables cover expired, exactly-at-reset, future and no-reset windows; a FakeClock integration test shows an expired 100% window as unknown with the stored value still 100.0.

### PR check repair (T-168)

#### Task 46

- [x] 46. Capture failing check evidence and settle retry policy

## Acceptance criteria
- Consult the Leader on the default repair-attempt limit and per-project configurability, and record the decision in `tasks/plan.md` before implementing policy; the Leader consults the Operator if needed.
- GitHub PR status exposes failing check names, results, available details or links, and the head to which they apply while preserving pending-check and conflict behavior.
- Missing or failed evidence retrieval is visible and is not interpreted as a passing check; tests cover check runs, status contexts and pending checks.
- Tick this entry and document any chosen configuration in the appropriate project documentation.

#### Task 47

- [x] 47. Repair settled failing checks through bounded durable rounds

## Acceptance criteria
- A PR with a fixable failing check ends up merged without operator involvement.
- A PR with a persistently failing check escalates after the attempt limit, with the failure details attached.
- Merge conflicts and the wait-budget timeout behave as they do today.
- A repair round starts only when all checks have settled, gives the agent the failing check evidence, verifies and safely publishes its fix, and waits for the published head's checks before another attempt.
- Attempts and round progress survive restart and repeated polls without duplicate attempts or unsafe pushes; review feedback, holds, closure and remote-head changes are handled safely.
- A demonstrated infrastructure or external failure escalates with its evidence and actual reason; exhausted attempts are identified in the escalation reason.
- Integration tests cover successful repair, exhaustion, unfixable failures, pending checks, restart, publication reconciliation, conflicts and timeout using the established test infrastructure.
- Tick this entry and update the design documentation for the implemented workflow.

#### Task 48

- [x] 48. Show check repair in operator views

## Acceptance criteria
- The dashboard and operator-facing views identify a task actively fixing PR checks and expose the relevant failure details.
- Exhausted repair attempts appear with an explicit exhaustion reason and attached failure evidence in operator views.
- Integration tests exercise the visible repair and escalation states, including refresh or restart where applicable.
- Tick this entry and update user-facing documentation for the final behavior.

### Billed vs estimated cost (T-172)

- [x] Show API-declared Claude costs as billed
  - Acceptance: an API-declared agent with a provider-reported cost shows it as billed; a subscription agent still shows an estimate; a task mixing both shows two separate figures, not a blended one; existing behaviour is otherwise unchanged.
  - Rework (review): classification follows the run's persisted billing declaration (`TurnSpec.billing_mode`, set from `selection.run.billing_mode`), not the current agent options, so a resumed session keeps its original basis after a configuration change. Integration coverage in `tests/integration/test_claude_billed_cost.py` drives a real Claude turn over both change directions, and runs a mixed task through the engine flow (API implementer, subscription leader) to the dashboard usage panel, which shows the billed and estimated totals separately.

### API-equivalent costs for Codex and Muse (T-175)

- [x] Fetch and retain OpenRouter model prices and apply them to current turn usage for the existing usage views.
- [x] Resolve the Muse retry: remove `-1.0` in full, otherwise remove `.0`, only after an exact miss.
- [x] Verify the four previously cataloged Muse runtime model names on an authenticated real setup; record the empty current catalog response.
- [x] Run the final project check.
- [x] Rework Codex estimates to use the runtime model recorded for each call; unknown runtime models stay unknown.

### Waiting turns in shikiru ls (T-176)

- [x] Count held, wait-reason and mid-turn quota-waiting turns as Waiting in `shikiru ls`
  - Acceptance: the table, narrow view and JSON show a Waiting count between Running and Queued. A turn is waiting while it is held, while it carries a wait reason, or while its quota block holds; it counts as running again once the block lifts or the turn restarts after its quota failure. `shikiru ls` uses the agent recorded by `TURN_STARTED`, including when project settings differ or the stored rung index is out of range; the dashboard stops showing the wait after routing changes. Queued and escalated counts are unchanged. Integration coverage in `tests/integration/test_operator_sessions.py`.

### Cache folder candidates for init (T-178)

- [x] Suggest the well-known cache and dependency folders that are Git-ignored
  - Acceptance: `init` suggests `.mypy_cache`, `.ruff_cache`, `.tox`, `.next`, `.nuxt`, `.dart_tool` and `vendor` alongside the existing names, only when Git ignores the directories. Matching ignored files are not suggested. `build` is not suggested: it is a generic output name that this repository also writes release-smoke artifacts into. Integration coverage in `tests/integration/test_init_cache_detection.py`.
- [x] Make `doctor` suggest newly detected Git-ignored cache folders missing from `[repo] caches`
  - Acceptance: Doctor lists informational suggestions for detected folders missing from configured cache patterns; suggestions never affect its status. The README lists the detected names. Integration coverage in `tests/integration/test_operator_doctor.py`.
- [x] Agree the final cache list with the Product Owner before merge.
  - Agreed: `.venv`, `node_modules`, `target`, `.gradle`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.tox`, `.next`, `.nuxt`, `.dart_tool` and `vendor`; `build` excluded. Detection stays limited to Git-ignored folders, and doctor's cache suggestions stay non-failing.

### Report handoff ends the turn (T-179)

- [x] Stop a turn as soon as it submits its report instead of waiting for its agent process to end
  - Acceptance: the monitor stops the turn through `Turn.stop()` once a new valid report appears, drains it within `shutdown_seconds`, then the existing report validation, workflow and Git checks run. A terminal signal already waiting is consumed first; a report that is invalid or unchanged since the attempt began never triggers the stop. Prompts tell agents that submitting is their final action. Integration coverage in `tests/integration/test_engine_report_handoff.py`.
- [x] Rework the handoff after review: honour a terminal drained during the stop, check the report after every signal, parse it only when it changes, and cover failure, chatter, ignored-stop and cancellation races
  - Acceptance: `tests/integration/test_engine_report_handoff.py` covers a failure arriving with the report, a continuously emitting agent, an agent ignoring the stop (killed after the grace period) and cancellation while stopping. The fake CLI parser honours `interrupted` like the real plugins.
- [x] Rework the handoff after the second review: give the agent `report_grace_seconds` to end its own turn, and treat an unended stream after the stop as stalled
  - Acceptance: ordinary turns keep their final usage and message; a lingering agent costs at most the grace period; a drain timeout returns `Stalled` and does not consume the report. Integration coverage in `tests/integration/test_engine_report_handoff.py`.

### Stream holder spawn in report handoff tests (T-180)

- [x] Fix the Ubuntu CI failure of the stream-holder handoff test
  - Acceptance: the fake agent starts its detached stream holder in its own process group instead of its own session, because the uv-managed Linux Python lacks `POSIX_SPAWN_SETSID`; the test no longer fails with a missing `stream-holder.pid` on Linux. Integration coverage in `tests/integration/test_engine_report_handoff.py`.

### Muse API-equivalent cost after report handoff (T-183)

- [x] Price Muse turns whose session log holds more completions than the stream's last `run.usage`
  - Acceptance: `MuseTurn._cumulative_usage` keeps only the first N session-log completions, where N is the sum of the `calls` counts in the last `run.usage` models entries, so the priced calls match the stream totals; `priced_usage` stays strict. Integration coverage in `tests/integration/test_muse_priced_turn.py` uses a fake Muse whose session log holds extra trailing completions beyond the stream's last `run.usage`. Replay of T-181 session `01a20a54-9b19-7661-9ef1-5db3cf6410d5` prices the first 113 calls at about 0.108 USD with `muse-ember-1.0`.

### Task diff review rework (T-195)

- [x] Match landed commits by resolved Git object ID
  - Acceptance: merge and squash landing evidence with full commit IDs resolves to the same objects as abbreviated result commits; a PR whose branch head is itself a task merge commit keeps the full net task range and commit option.
- [x] Preserve quoted filenames in diff file selection
  - Acceptance: changed file names use NUL-delimited Git output and a real-Git integration test selects a Unicode and special-character path and renders its patch.
- [x] Keep selected pathspecs literal
  - Acceptance: a real-Git test changes both `[ab].txt` and `a.txt`, selects `[ab].txt`, and sees only that file's patch.
- [x] Compare recreated staged deletions with the merge-base version
  - Acceptance: real-Git tests cover identical replacements (no net changed file) and changed replacements (only the actual net content changes).

### Task diff popup (T-196)

- [x] Show a task's Git diff from the Results section (`d`) and **More… → View diff**
  - Acceptance: commit and file dropdowns, coloured two-way scrollable patch, `f` fullscreen keeping selections and scroll, `Esc` close, **Changes so far** labelling, landed merge, squash and pull request evidence after cleanup, and visible empty, binary, non-UTF-8, missing-evidence and Git-error states. Integration coverage in `tests/integration/test_task_diff.py`, with real engine landings in `tests/integration/test_engine_squash.py` and `tests/integration/test_engine_pull_request.py`.
- [x] Render changed staged-deletion replacements as a correct patch
  - Acceptance: headers, hunk header, removed and added lines render as separate, coloured lines; identical replacements stay out of the file list; literal and Unicode paths keep working.
- [x] Keep other files selectable when one staged-deletion replacement cannot be shown
  - Acceptance: real-Git tests cover an invalid UTF-8 and an unreadable replacement beside a valid changed file; the error is confined to the affected file and identical replacements stay out of the list.

### Dismiss dashboard faults (T-197)

- [x] Add a direct `Dismiss fault` action to each open fault card, outside Details and without help text beneath it.
  - Acceptance: dismissal removes the card and updates the open count; a durable dismissed event preserves history without marking recovery; after restart, a new occurrence of the same scope/task opens a fresh card. Cover event folding, stale commands, the dashboard action and persistence with domain and SQLite-backed integration tests.

### Authentication fallback across the configured order (T-199 follow-up)

- [x] Allow authentication recovery to select eligible earlier agents without retry loops.

## Acceptance criteria
- An authentication failure selects an eligible different agent from the effective configured order, including earlier rungs, and skips blocked or unavailable agents.
- Repeated authentication failures cannot cycle between agents and escalate with the authentication reason when no eligible alternative remains.
- Regression coverage reproduces the Muse quota fallback, low-complexity triage retaining Claude, and Claude authentication failure sequence with an eligible earlier Codex, and covers exhausted alternatives.
- Documentation describes the resulting authentication recovery behavior, and the full project check passes.

### Visible fault dismissal label (T-198)

- [x] Make the `Dismiss fault` label readable on each open fault card
  - Acceptance: the button renders its label on its own row instead of a blank line, and the dashboard fault-dismissal integration test asserts the label is on screen while dismissal still queues the fault event.

### Latest CI refresh failures (T-201)

- [x] Preserve a focused fault's screen position after refresh and wait for scroller focus before keyboard input.
  - Acceptance: the context popup preserves the focused widget's screen row across layout updates and restores visibility if that row cannot be retained. The diff test waits for deferred focus, then verifies arrow-key scrolling and fullscreen preservation.

### Codex turn permissions (T-202)

- [x] Default new and resumed Codex turns to unsandboxed permissions, preserve explicit arguments, update Doctor and document filesystem and network access.
- [x] Cover command construction and explicit arguments; extend the opt-in live worktree/resume test to check writes outside the worktree.
- [x] Verify authenticated live first and resumed turns can write outside the worktree, and that the workspace-write sandbox denies the same location.
- [x] Remove the obsolete Codex sandbox check from the Doctor reference.

- [x] Synchronize release smoke ladder navigation with each visible scope before opening Helper.

### Optional auto-merge for pull requests (T-203)

- [x] Title pull requests with the accepted commit subject followed by the task ID, refreshed on adoption and after each accepted feedback or check repair round.
  - Acceptance: the title is `<subject> (T-n)` regardless of the setting; a feedback or check repair round that publishes refreshes it together with the description.
- [x] Request GitHub auto-merge when `orchestration.pr_auto_merge` is `true` and withdraw it while the task is held, cancelled or has an unfinished round.
  - Acceptance: `gh pr merge <url> --auto --squash --subject --body --match-head-commit` for the published head; idempotent across restarts and adopted PRs; the request follows a republished round; a refusal escalates with GitHub's reason; nothing is sent when the setting is `false`.
- [x] Document the setting, the repository prerequisites and the accepted limitation in `README.md` and `docs/design.md`.
- [x] Cover the `gh` boundary with the fake `gh`: request argv, republish, withdrawal on hold, cancellation and an active round, refusal, and the title.
- [x] Rework after review: confirm withdrawal before a feedback or check repair round starts, and reconcile a request GitHub accepted whose reply was lost.
  - Acceptance: a round does not start while its withdrawal is unconfirmed (the task escalates); a withdrawal reads GitHub's `autoMergeRequest` and fails if the request is still held; a request is recorded before it is sent and a lost reply is confirmed on GitHub rather than refused; gh-boundary tests cover both and a parser unit test covers the held request.
- [x] Rework after review: serialize in-flight enables with withdrawals, recheck task state after enable, and withdraw adopted GitHub requests before an active round.
  - Acceptance: when a hold arrives during `gh pr merge --auto`, the accepted request is withdrawn before the task lock is released; with no local request event, first-poll feedback still withdraws the PR's existing GitHub request.
- [x] Rework after third review: accept a null GitHub commit headline as a valid nonmatch and prove restart withdrawal after remote acceptance but before the `gh` call completes.
  - Acceptance: parser tests accept `commitHeadline: null`; the fake `gh` test interrupts after recording auto-merge, restarts with the task held, and observes the request withdrawn.
- [x] Rework after integration review: throttle unchanged non-final reconciliation and retry auto-merge GitHub reads, enables and withdrawals with bounded backoff and fault reporting.
  - Acceptance: repeated held sweeps make no GitHub reads before `network.pr_poll_seconds`; each affected read and operation recovers after one transient failure; exhausted attempts surface as `IntegrationBlocked` with the cause; enable retries confirm remote state before resending.
- [x] Rework after follow-up review: stop request-state retries safely when a task becomes held, and treat an already merged PR as landed after an ambiguous enable.
  - Acceptance: a hold during a failed auto-merge read withdraws any existing remote request; a lost enable reply after immediate merge enters normal completion; an ambiguous retry checks PR and auto-merge state after backoff.
- [x] Rework after follow-up review: exit the PR wait immediately when a hold is detected after an auto-merge state retry.
  - Acceptance: a flow-level test pauses during a failed state read, verifies withdrawal and flow completion without advancing the PR poll interval, then resumes and observes auto-merge requested again.
- [x] Include the PR number from its URL in the auto-merge squash commit subject while retaining the PR title; verify both through the fake GitHub integration.
  - Rework after integration failure: wait for the fake GitHub auto-merge state to clear after the second disable command is logged, and assert that two withdrawals were issued.


### Runnerless CI recovery (T-207)

- [x] Identify runnerless Actions cancellations and shard-only dependent failures from job and log evidence; wait for newer applicable runs.
- [x] Reserve one rerun per head durably, emit an Operator event, and escalate repeated cancellations or uncertain writes.
- [x] Default the new Actions write permission off and document its required GitHub permissions.
- [x] Exercise rerun success, newer runs, repeated cancellations, real failures and restart with fake GitHub.
- [ ] Obtain Operator confirmation of the optional Actions write permission before shipping.

### Stale check-repair evidence (T-209)

- [x] End a blocked check-repair round whose head moves or whose rerun changes runs, so normal intake starts one on the current evidence; wait when pending and finish without repair when passing.
- [x] Start a new repair round for a later failure after a passing retry, on the same head or a moved head.
- [x] Accept the passing head of a round that ended without repair, so a later failure on it is repaired.
- [x] Preserve each repair record when failures recur on a previously repaired head.
- [x] Accept a moved failing head observed by a blocked retry after an earlier published repair, so new analysis and escalation use current run links.
- [x] Analyse current run links when a blocked retry returns to a previously repaired head, preserving history and the attempt limit.
- [x] Resume pending check repairs when polling observes settled checks, keeping auto-merge withdrawn while a round is active.
- [x] Recover a marked interrupted worktree removal with a missing `.git` link and preserve unmarked or retained work.

### Muse multi-run usage and cost (T-210)

- [x] Sum `run.usage` across all runs of one `muse exec` process keyed by `command_id`, and price all session-log completions since the start mark only when their count matches the summed stream call count, leaving cost unknown on mismatch rather than pricing a truncated subset.
  - Acceptance: integration tests emit two runs in one process, asserting summed tokens and a priced cost; the mismatch case asserts unknown cost. `docs/design.md` states the summing and strict-matching rule.
- [x] Require an exact known count match before pricing, including zero completions and unknown stream counts, and document the process-wide cumulative usage and `PriceUsage` contracts.
  - Acceptance: contract suite asserts final reported usage minus starting usage through `expected_usage_delta`, the fake agent and Muse each exercise a multi-run stream, and the plugin-writing guidance links from `README.md`.
- [x] Account for mixed per-run cache-write reporting so a model that one run reports and another omits keeps every write once, using the session log's writes for that model.
  - Acceptance: a unit parser test feeds two runs of one model in one process, one reporting 7 cache writes and one omitting the field, with session completions of 7 and 5 writes; it asserts 12 writes, the summed input and a priced cost.
- [x] Reconcile session-log cache writes only when the completion count matches the summed stream calls; otherwise keep only the stream-reported writes, so extra, missing or unattributed completions never corrupt earlier runs' usage.
  - Acceptance: a parser test table covers an extra completion after the stream (no negative input, no writes attributed), a missing completion for a stream call, and a final run with completions but no `run.usage`, each asserting its usage and unknown cost.

### Google Antigravity CLI agent (T-212)

- [x] Implement the `agy` plugin: options, `stream-json` parser (init/steps/result, tool kinds,
  failure classification), worktree-anchored prompt, per-process usage delta, headless
  `--json-schema`, `agy models` catalog, doctor (binary/version/login/model), interactive
  take-over, `shikiru.agents` entry point.
  - Acceptance: unit tests over hand-written fixtures of the observed shapes; contract suite
    subclass with invocation cases; doctor, catalog, headless, init and wizard integration
    tests with a fake `agy` executable; `poe check` green.
- [x] Enforce the minimum supported agy version (`1.5.28`) in doctor: older and unparseable
  versions fail, newer versions warn.
  - Acceptance: doctor tests cover the tested, newer, older and unparseable outputs.
- [x] Price agy usage as API-equivalent only when the turn's per-call session-transcript
  records reconcile with the reported delta and listed prices exist; otherwise unknown.
  - Acceptance: parser tests cover a reconciled first turn, a priced-stored-base resume, a
    missing transcript, a mismatched transcript, a model-less compaction record and a missing
    price; a pool-level integration test prices a real fake-agy turn and leaves the cost
    unknown when the records overrun the stream.
- [x] Keep agy cost unknown unless cache-write counts are established: the stream and every
  transcript record must report them, and an unreadable or malformed transcript is incomplete
  evidence on both the snapshot and finish paths, keeping the terminal result.
  - Acceptance: parser tests cover a stream without cache writes, a transcript call without them,
    and an unreadable transcript at snapshot and at finish; transcript unit tests cover absent,
    negative and malformed counts and undecodable bytes; the pool-level test leaves the cost
    unknown for a stream that omits cache writes.
- [x] Run the authenticated live checks (leader/implementer reports, linked-worktree Git and
  plans writes, helper schema, same-ID resume with model/effort change, report-triggered stop
  and resume, usage reconciliation).
  - Acceptance: `SHIKIRU_E2E=1` live contract checks pass. Done in T-213 on 2026-12-11 once the
    weekly quota had recovered: the agy live contract checks passed, and a disposable project completed triage,
    implementation, a rework and a resumed review through merge.

### Antigravity CLI repairs (T-213)

- [x] Emit `SessionStarted` from the first valid `agy` init event of every process, so resumed
  turns start their session; the streaming turn still rejects a mismatched conversation ID.
  - Acceptance: a resumed turn through `AgentPool` and the real streaming turn starts its session,
    and a turn that starts another session fails; the parser test fails on the old init handling.
- [x] Recognise a report invocation before its display detail is shortened, keeping the valid
  written report requirement.
  - Acceptance: a long `cd ... && shikiru report` invocation passes with a valid report and fails
    without one; `doctor --probe` passes in a disposable project under a long path.
- [x] Accept only the unified `agy:<base model>:<effort>` rung; reject legacy effort-suffixed names
  with the replacement at engine start and in doctor, and keep native IDs whose suffix is part of
  the name.
  - Acceptance: doctor and the start check name `agy:gemini-4-hydrogen:low`; the wizard writes and
    reloads the unified notation for Leader, Implementer and Helper.
- [x] Apply `compact_at_pct` through `AGY_CLI_AUTO_COMPACT_OVERRIDE` to turns, resumes, Helper
  calls and interactive take-over.
  - Acceptance: argv and environment are asserted for turns, resumes and Helper calls; the live
    contract check compacts at 5% with the native override.
- [x] Validate each agy init before it starts the session, so a malformed first init does not
  consume the first valid one.
  - Acceptance: a streaming-boundary test feeds a malformed init before the resumed stream and
    expects SessionStarted from the valid init; it fails on the previous ordering.
- [x] Name the unified rung in the normal Doctor path and the wizard, through the catalog's
  replacement mapping rather than a base-model suggestion.
  - Acceptance: normal Doctor with a legacy rung reports `agy:gemini-4-hydrogen:low`; the catalog
    maps each legacy variant to its unified rung.
- [x] Cover the report-triggered stop and takeover handback without losing the session.
  - Acceptance: a stopped turn resumes its conversation, and a takeover command for that
    conversation is followed by a resumed turn on the same ID; live, a takeover recalled a planted
    word and the next resumed turn recalled it too.

### Priceable API-equivalent estimates for agy and Muse (T-214)

- [x] Price each reliably attributable agy call once, keeping a call's available categories when its cache-write count is not logged.
  - Acceptance: an agy parser test prices stream cache writes of 7 only when stream and transcript cover the same calls; an incomplete transcript keeps the aggregate in Usage without assigning it to the logged call; a test with several unlogged calls leaves writes unattributed and still prices the rest; a unit table covers `resolve_cache_writes`.
- [x] Price Muse session-log completions whose stream totals are incomplete, reconciling each token category once, and keep an unlogged cache-write count from becoming a fabricated zero.
  - Acceptance: a `MuseTurnParser` boundary test with one stream call of 7 cache writes and a logged completion without the field expects 73 input, 10 output, 20 cache read, 7 writes and cost 181; two unlogged calls keep the 7 aggregate writes in Usage, subtract them from ordinary input, and exclude ambiguous ordinary input and writes from per-call cost while retaining output and cache-read cost; an incomplete log cannot take a residual from the stream. The replay table covers the logged-versus-stream token source.
- [x] Do not count a zero-token category as priced, so a call whose only priced category has no usage stays unknown.
  - Acceptance: a pricing table covers a prompt-only price with output-only usage (unknown) and a prompt price with zero output (priced).
- [x] Reconcile anonymous stream writes without double-counting logged writes, and require matching per-model call counts before assigning a residual.
  - Acceptance: process-boundary cases cover overlapping anonymous writes, anonymous writes with an unlogged call, and equal command totals with mismatched model calls.
- [x] Document that estimates cover only the usage Shikiru can price, and state the cache-write reconciliation rule in `docs/design.md`.

### Antigravity CLI quota in Project usage (T-225)

- [x] Show agy `usage --json` model-group windows in Project usage → Limits, display only.
  - Acceptance: a fake-agy regression through the real Project usage popup shows both groups, duplicate window types, a percentage and an absent reset with no task recorded; a failed command or a sign-in without model groups shows `usage unavailable` with no figure; the read runs in the background once per `agent_limits_cache_seconds`; agy windows are never stored as quota readings, so blocks, reconciliation and ladder choice are unaffected.

### Test performance and macOS stability (T-218)

- [x] Share one private tmux server per xdist worker, with a fresh session per test.
  - Acceptance: `tests/support/tmux.py` starts one server per worker and kills it at worker exit; the server state (including server options) is read in one tmux call per test and a test that changes it gets a restarted server; `test_tmux_session.py` and `test_tmux_decorator.py` pass together in one worker.
- [x] Skip tmux decoration in engine integration tests that do not assert it.
  - Acceptance: `undecorated_engine_env` backs the listed engine files and the other engine files that never read decorations; the listed files pass with decoration skipped and make 5,696 fewer tmux spawns.
- [x] Read server-wide tmux state in one batched call per test, capturing the baseline once per server start.
  - Acceptance: `test_engine_holds.py` makes 54 tmux spawns, down from 134, with the server-state check at one spawn per test.
- [x] Retry the fold header click until it lands, after the task briefing renders (CI shard 1 flake on PR #21).
  - Acceptance: `test_each_fold_opens_by_key_or_click_without_creating_commands` waits for the briefing and retries the click inside `wait_until`; it passes eight times in a row locally.

### Antigravity CLI completion (T-226)

- [x] Report agy context occupancy only when a headless source exists; otherwise leave it unknown and document why.
  - Acceptance: a parser test over each headless turn shape (first, resume, tool, compacted) expects no `ContextWindowReported`; `docs/design.md` lists the checked sources (stream-json, transcript, print-mode `/context`, statusLine).
- [x] Price verified third-party models served by agy from their upstream identity (Sonnet 5.5, Opus 5.5), keeping Gemini on Google pricing and unmapped models unknown.
  - Acceptance: the captured Sonnet turn (6692 input, 4 output, 8755 cached) prices from `anthropic/claude-sonnet-5.5`; a turn without a catalog mapping stays unknown. Open: the Opus mapping is not confirmed against a live served identity.
- [x] Compact and retry once on a genuine context-length failure; an unsuccessful or unsupported compaction keeps the failure.
  - Acceptance: fake-agy integration tests cover recovery (usage counted once), no-checkpoint and unsupported compaction, a bounded second overflow, a quota failure that is never compacted, and an overflow before a conversation ID is known that is not compacted (a direct sequence test, since the stream runner never advances without a session). Live: `/compact` verified on a small conversation; the overflow-then-retry path is not exercised live.
- [x] Add an opt-in agy sandbox (`sandbox = "on"`) for Leader, Implementer and Helper, including take-over, default unchanged.
  - Acceptance: default turns keep the bypass flag; sandboxed turns carry the root rules and no bypass flag; take-over uses the task worktree; the Doctor probe runs the configured mode. Live: linked-worktree commit, plan write and report accepted inside the roots; `$HOME` write denied. Take-over reached the trust prompt in tmux; handback not exercised live.
- [x] Model-group-aware agy quota recovery (`Gemini Models` and `Claude and GPT models`, `weekly` and `5h` buckets).
  - Acceptance: a table over fresh readings releases an `agy:gemini` or `agy:claude-gpt` block only when that group's windows are fresh and healthy, and a legacy or agent-wide `agy` block only when every group is (a partial report never releases it); a stale reading releases nothing and an unusable report keeps the block; one probe reads usage once for every blocked group; each group's windows are stored under its scope; the domain tables show an exhausted group leaves the other group's rung eligible, a group block holds an `agy:default` rung, and an auth-blocked agent stays blocked in every group; Claude, Codex and Muse keep their scope as the agent name.
  - Design: a quota scope is the agent name, or `<agent>:<group>` for a plugin that splits its quota (`QuotaScoping` in `agents/contracts.py`). Blocks, windows, ladder moves, scheduling, waits and the dashboard key on the scope; auth and unavailability chains still skip by agent name. The store keeps its `agent` column, now holding the scope, so no schema migration is needed; a persisted `agy` block is read as agent-wide.
  - Covered by `tests/integration/test_agy_quota_recovery.py`: a quota failure runs `TurnRecovery` with the real agy plugin and fake agy; one usage read after exhaustion, a move to the other group, an agent-wide block for an unknown group, a failed read recorded as a fault while the block holds, and a partial reading never releases a group. The regression runs through `TurnRecovery`, not the full flow.
  - Former gap (closed): no engine-level test runs an agy quota failure through the flow, so the persisted agent-wide block for an unknown-group rung is covered by the scope mapping and the reconciler tables only. Engine recovery and the queued-task move are covered by the domain tables and the scheduler tests with the fake agent.

### In-process engine turns (T-221)

- [x] Run the fake agent's turn steps in memory through an `InProcessTurn` that implements the `Turn` protocol, sharing the subprocess fake's steps, parser and process sequence.
  - Acceptance: `fake_agent.turn_cli` steps take a `ScriptContext` and a `TurnHost`; the subprocess CLI and `InProcessTurn` run the same `run_command`, and `tests/integration/test_fake_agent_*.py` and `test_agent_sdk_turn.py` pass unchanged.
- [x] Migrate the engine workflow, recovery, scheduler, pull request, check-repair and feedback integration tests to the in-process fixtures.
  - Acceptance: the 13 listed files (271 tests) pass on `in_process_undecorated_engine_env` or, for the scheduler test that drives real turns, `in_process_engine_env`; `test_engine_report_handoff.py`, `test_turn_processes.py` and `test_agent_sdk_turn.py` keep the subprocess fake.
- [x] Keep the `shikiru report` command as a subprocess, so report submission still runs the real CLI.
  - Acceptance: the in-process turn submits reports through `shikiru report` with the turn's environment; `ProcessOnlyStepError` refuses the two steps that need a real process.

### Noisy real-OS integration tests (T-220)

- [x] Replace the endless CPU burner in the ResourceSampler integration test with two burners that each spin for 0.1 CPU-second and then block until the test kills them.
  - Acceptance: `tests/integration/test_resource_sampler_cpu.py` contains no `while True` loop, no burner exits before the test kills it, and it passes in repeated serial runs (about 0.5 s each) and under `-n 4`; a busy child's first sample and its replacement's first sample stay above zero and below 1.5 times one core's share.
- [x] Scale the SQLite lock wait in the command lock test with `scaled`.
  - Acceptance: `PRAGMA busy_timeout` is set to the scaled 50 ms; the test still expects a Shikiru database error while another connection holds the write lock. `wait_until` already scales its own timeouts, so the other waits in `test_operator_services.py` are unchanged.
- [x] Run CLI routing, selection, quoting and error-path attach tests over pipes with a fake `tmux`, keeping a real PTY for the tmux-attachment boundary.
  - Acceptance: the attach CLI tests that used to attach through a PTY now run through `SubprocessRunner.run` with stdin input; the ambiguous-selection retry test asserts the guarded `attach-session` target from the fake `tmux` capture. Real PTYs remain only in tests that need a live tmux client (managed attach, no-op attach, busy refusal, concurrent admission, guarded switch, remote admission) and in the Ctrl-C-at-the-prompt test, because the interrupt is delivered by the terminal driver.
