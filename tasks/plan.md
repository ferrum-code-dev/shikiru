# Plan: Muse Code agent plugin

Status: proposed, 2026-11-12. Evidence comes from Muse Code 1.4.15 (`1.4.15-R8339.1`) probed on macOS
with a logged-in subscription account, and from reading t3code's `packages/provider-muse`.

## Goal

Add `muse` as a third built-in agent next to `claude` and `codex`, with the same capabilities:

- headless turns with session resume and an interactive take-over command,
- usage, quota, compaction and failure signals mapped to the shared contract,
- an authoritative model catalog with per-model efforts,
- `doctor` checks,
- a schema-constrained `headless()` caller, so the helper can run on Muse,
- configuration through `[agents.muse]` options and the setup flow, like the other plugins.

Non-goals: Windows support, Muse subagents/workflows, MCP servers for the agent, approval prompts (turns
run unattended), a Muse-specific dashboard widget.

## Verified facts about Muse

### Turns

- `muse exec --json` prints one JSON record per line (the "MSP" envelope: `schema_version`, `stream`,
  `sequence`, `record_type`, `payload_type`, `payload`). Exit code 0 on success, 1 on a failed run, 2 on a
  usage error, 143 after `SIGTERM`.
- The session id is `stream.id` of every record with `stream.kind == "session"`.
- `muse exec --session-id <uuid>` resumes that session: the stream id stays the same and the model
  remembers the earlier turn. `muse exec resume <id>` does not exist; it becomes prompt text.
- A stopped turn (`SIGTERM`, "flushed session logs") leaves the session resumable.
- The prompt is positional or `--prompt-file <path>`; stdin is not read.
- `--model`, `--reasoning-effort none|minimal|low|medium|high|xhigh|max|ultra`.
- Greeting-like prompts ("hi") are answered locally with `calls: 0`; real work always has `calls >= 1`.

### Records seen in `exec --json`

| `payload_type` | Use |
|---|---|
| `run.model.configured` | model actually used |
| `run.output.delta` | assistant text (`text`) |
| `task.lifecycle.proposed` with `task_kind: "tool.<name>"` | tool started |
| `tool.result` | tool finished: `call_id`, `correlation_facts.{tool_name, outcome}`, `text` is JSON with `command`, `exit_code`, `terminal_status`, `output` |
| `run.usage` | `models[]` (`input_tokens`, `cached_tokens`, `output_tokens`, `reasoning_tokens`, `calls`), `failed_calls`, `allowance` |
| `run.terminal.completed` | final `text` |
| `run.terminal.failed` | `reason` is a plain string; `text` is empty |

`run.usage.allowance` is `null` or `{tier, window{used_percent, resets_at_ms}, weekly{used_percent,
resets_at_ms}, as_of_ms, source}`. Percentages can exceed 100. Cost and context percentage are not reported.

### Failures (exact texts)

| Cause | `reason` / stderr |
|---|---|
| rejected API key | `your API key from META_API_KEY was rejected — update or unset it` |
| not logged in | `missing meta credentials: run \`muse login\` or set META_API_KEY, or save credentials at <path>/auth.json` |
| unknown model | ``model `x` does not exist or you lack access [request_id=…]`` |
| step cap | `model did not reach a terminal state within N step(s)` |

Quota exhaustion: only its reason text was captured (live run, 2026-11-13; no stream was kept, see the fixtures
README). A reconstructed exec quota record (Operator-supplied, observed 2026-10-13; full line unpublished) is
kept as a labelled fixture, not a capture. Not captured: an overloaded/5xx failure after Muse's own 10 stream
retries (status records read `opening meta model stream attempt N/10`), and a context-length failure. Muse's
SDK schema types a quota detail on the `turn/completed` notification, which this plugin does not consume;
whether the exec stream carries it is unknown.

### Sandbox and permissions

- Default sandbox: writes outside the workspace root are blocked (`$HOME` refused, temp dirs allowed),
  git commits from a linked worktree work, network works. There is no writable-roots option. Shikiru's run
  directory lives outside the task worktree, so the default sandbox cannot be used.
- Tested working: `--yolo`, and `--trust-workspace --disable-sandbox` (writes into `$HOME` succeed;
  `--permission-profile :unrestricted` is accepted). The chosen default is the second form, as in t3code.
- `--disable-write` makes `exec --output-schema` fail with the "does not exist or you lack access" model
  error; do not use it. `--disable-shell`, `--disable-web-tools`, `--disable-reminders`, `--no-session-log`
  are fine.
- `-c KEY=VALUE` refuses unknown keys, so configuration cannot be guessed.

### Headless

`muse exec --json --prompt-file P --output-schema S` returns the schema-valid JSON object as the final
`run.terminal.completed.text` (also as the single `run.output.delta`).

The schema must be a root `type: object` with no top-level `oneOf`/`anyOf`/`allOf`. Codex's strict
mode (and Claude's tool input schema) also requires every property to be listed in `required`, so
the helper composes its schemas as one object with nullable properties (T-157).

### Authentication and quota

- Authentication is `muse login` (stored in `~/.config/muse/auth.json`, honours `XDG_CONFIG_HOME`) or
  `META_API_KEY`, which wins. The host owner chooses, as for Claude and Codex; the plugin passes the
  environment through unchanged and never reads or strips `META_API_KEY`.
- `muse usage --json` exits 0 and prints `{"schemaVersion":1,"allowance":…}` when logged in
  (`allowance: null` with `reason: "server_sent_no_usage"` when the server has no data), and exits 1 with
  `muse usage: not logged in: run \`muse login\` first` when not.

### Model catalog

`muse serve` speaks JSON-RPC 2.0 as one JSON object per line on stdio. `initialize` (params
`clientInfo{name,title,version}`, `capabilities{requestedCapabilities:[]}`), then the `initialized`
notification, then `model/list` returns
`{providerId:"meta", models:[{modelId, isDefault, variants:[efforts], defaultReasoningEffort,
reasoningEffortVariants, contextLimit, outputLimit}]}`. Right now: `muse-wonder-1.0` (default),
`muse-ember-1.0`, `muse-spark-1.3`, `muse-spark-1.2`, all with a 1,007,997-token window. Before
`initialized`, requests fail with `notInitialized`. `muse serve --disable-shell --disable-write
--no-session-log` is enough for read-only catalog calls. The client sends `initialized` and
`model/list` only after the `initialize` reply succeeds, and returns each model's `contextLimit`
alongside the catalog.

### Compaction

- Muse compacts by itself, controlled by `--context-compaction-strategy`,
  `--context-compaction-soft-threshold` and `--context-compaction-hard-threshold` (fractions of the
  window). The startup prompt is about 22.5k tokens (2.2%); a hard threshold below that makes the run
  refuse to start (`startup prompt estimate … reaches hard threshold`).
- `exec --json` prints no compaction record. The on-disk session log does, at
  `<muse home>/sessions/YYYY/MM/DD/<session id>/session.jsonl`. Verified in Phase 0 entry 4:
  - **Session id to path:** the session id is the `stream.id` of the session records and names the
    directory. A resumed turn appends to the same file. The date directory is the session's creation date;
    every run was observed between 17:00 and 18:10 UTC, so local versus UTC is not distinguished, and a
    resume across a day boundary is untested.
  - **Muse home:** `$XDG_DATA_HOME/muse` when `XDG_DATA_HOME` is set, otherwise `~/.local/share/muse`. This
    matches `museHome` in the `initialize` result. Setting `XDG_DATA_HOME` moves the log; the default home
    is not written.
  - **Frame shape:** `session.jsonl` is mixed. Line 1 is a `session_permission_transaction` frame whose
    `children[].record_json` strings each hold one record; every other line is a plain record. The reader
    must unwrap frames and accept both shapes.
  - **Successful compaction:** a `context_compaction_candidate` (`candidate_id`, `trigger`, `timing`,
    `status`, `strategy`, `replacement`) is followed by `context_compaction_installed` (`install_id`,
    `candidate_id`, `trigger`, `timing`, `strategy_id`, `summarized_through`, `replacement`,
    `preserved_segment`, `budget_before` and `budget_after` each with `estimated_prompt_tokens`,
    `prompt_cache_boundary`, `summarizer_usage`, `replay_model_messages`). The first compaction of the spike
    is in `tests/fixtures/agents/muse/session_compaction.jsonl`, with the home path redacted.
  - **Triggers observed:** with soft 2.5% and hard 3.0% thresholds, every candidate was
    `trigger: hard_threshold_blocking`, `timing: mid_turn`. A soft-threshold-only trigger was not observed.
  - A rejected candidate with `hard_threshold_failed` was captured earlier. The `context_compaction_fallback`
    event (`reason`, `can_continue`) has not been captured.
- The session log also carries `model_completed` records with exact per-call usage.

## What t3code teaches

t3code drives `muse serve` (MSP) because it is an interactive UI. Shikiru's contract is
process-per-turn, so `exec` is the better fit; these practices carry over:

- Set `MUSE_NO_AUTO_UPDATE=1` so Muse cannot update itself in the middle of an unattended run.
- Resolve the workspace with `realpath` before passing it on.
- Parse versions with `\d+\.\d+\.\d+-R\d+(\.\d+)?`.
- Read the model catalog and efforts from `model/list`; treat an empty catalog as a warning.
- Quota heuristics when the structured `error.quota` is not available: a message matching `\b429\b` and
  `quota|usage limit` is a usage limit; its reset is the latest future instant among exhausted allowance
  windows (`used_percent >= 100`), the structured `resetsAtMs`, and an ISO timestamp after `resets at`;
  past, non-finite or absurd instants are ignored; with no evidence the reset stays unknown.
- Muse's own stream retries are informational. A failure after them is a real failure.
- t3code never triggers compaction itself; it forwards `session/compact` on request and shows
  `compaction` items and `session/contextUsage`. Shikiru instead hands the threshold to Muse's own flags.

## Design decisions

1. **Transport:** one `muse exec --json` process per turn, driven by the existing `StreamingTurn`, a
   `TurnParser` and a `TurnProcessSequence`, exactly like Codex. `muse serve` is used only for the model
   catalog.
2. **Prompt delivery:** `--prompt-file` pointing at the prompt file the engine already writes into the
   turn directory (`domain.reports.PROMPT_FILENAME`); if the file is not there at turn start, the sequence
   writes its own with `shikiru.private.write_private_text`. Verified during implementation.
3. **Default arguments:** `["--trust-workspace", "--disable-sandbox"]` in the `args` option, overridable
   by the operator like Codex's `args`. `docs/design.md`'s trust section states that Muse runs with the
   sandbox disabled, like Claude's `bypassPermissions`.
4. **Environment:** the turn environment is `os.environ` plus `spec.env` plus `MUSE_NO_AUTO_UPDATE=1`.
5. **Compaction:** `compact_at_pct` (default 80, like Codex) becomes `--context-compaction-soft-threshold`
   = pct/100 and a hard threshold a fixed 0.005 margin above it. `compact_at_pct` accepts 0 to 99.0, so the
   hard threshold stays above the soft one and below 1; larger values are rejected, not clamped. `Compacted` signals are read from
   the session log's `context_compaction_installed` events after the process ends (same approach as
   Codex's rollout). Where the hard threshold would fall under the startup prompt, `doctor` reports it.
6. **Quota:** `QuotaReported` from `run.usage.allowance` (`window` -> `5h`, `weekly` -> `7d`, as read from
   the account's allowance; confirm the window length from `muse serve`'s `usage/changed`
   `windowDurationMins` during the spike). `read_quota` runs `muse usage --json`.
7. **Failure classification** (text based; `FailureKind`):
   - `AUTH`: `rejected`, `missing meta credentials`, `not logged in`.
   - `QUOTA`: `\b429\b` with `quota|usage limit`, or any allowance window at or above 100 on the failed
     turn; reset per the t3code rule, parsed through `ResetTimeParser` for ISO text.
   - `UNAVAILABLE`: `overloaded`, `temporarily unavailable`, `service unavailable`, 5xx status text.
   - `OTHER`: `does not exist or you lack access`, step cap.
   - `UNKNOWN`: everything else, never swallowed.
   - Exit code 1 with no `run.terminal.*` record is `UNKNOWN` with the captured stderr tail.
8. **Billing:** `billing_mode` option, `BILLING_SOURCE_OPERATOR_CONFIG`, as in Codex. Cost stays unknown;
   `Usage.cost_basis` is `unknown`.
9. **Headless:** `muse exec --json --prompt-file P --output-schema S --disable-shell --no-session-log
   --disable-web-tools --disable-reminders [--model M] --reasoning-effort E`, run in the given `cwd` with
   the timeout, then parse the JSON object from the final terminal text. Omit `--model` for the `default`
   rung. Errors raise `HeadlessOutputError` like Codex's. No sandbox flags are added: the call does not write.
10. **Interactive take-over:** `muse resume <session id> --model M [--reasoning-effort E] <args>`; the
    command runs in the task root. For the `default` rung, omit `--model`.
11. **Catalog:** `model_catalog()` runs `muse serve` for one request, caches the result, and maps
    `variants` to `ModelChoice.efforts`; the context window feeds the compaction check in `doctor`.
    The Muse catalog declares the shared `supports_runtime_default` capability without adding a synthetic
    model choice; this capability describes the `default` selection, not an extra provider model.

## Layout

```
src/shikiru/plugins/agents/muse/
  __init__.py        # package marker, like the other plugins
  options.py         # constants, MuseOptions(args, compact_at_pct, billing_mode), MUSE_SETTINGS
  turn.py            # MuseTurnParser, MuseTurnSequence, failure classification, quota helpers
  session_log.py     # locate and read <muse home>/sessions/.../session.jsonl: compactions, usage
  catalog.py         # one-shot `muse serve` JSON-RPC client and model/list parser
  headless.py        # MuseHeadless
  agent.py           # MuseAgent: start_turn, interactive_command, doctor, read_quota, model_catalog,
                     #   settings, headless, billing_declaration; create()
```

Wiring and docs: entry point `muse = "shikiru.plugins.agents.muse.agent:create"` in `pyproject.toml`
(and the `PLR0917` ignore for `headless.py`), the keyword list, `docs/design.md` (agents, quota,
compaction, trust boundaries), `README.md` (built-in agents, prerequisites, trust notes),
`CONTRIBUTING.md` (contract test and live-model constants). The layered import-linter contracts need no
change: `plugins` already depends only on `agents.contracts`, `agents.sdk` and `agents.settings`.

## Signal mapping

| Signal | Source |
|---|---|
| `SessionStarted` | first `stream.id` with `stream.kind == "session"`; also on resume |
| `Message` | `run.output.delta.text` |
| `ToolStarted(name, "")` | `task.lifecycle.proposed` with `task_kind` `tool.<name>`, emitted when proposed so a running tool is visible; Muse sends no arguments there, so the detail is empty. A `tool.result` with no earlier proposal emits it too |
| `ToolDetailReported(name, detail)` | First readable `task.lifecycle.output` chunk for the pending call's `task_id` (bash: `command`, else `description`; file tools: the first line of the result text), truncated to `TOOL_DETAIL_MAX_CHARS`. An uncorrelated `tool.result` also reports its detail immediately; its `call_id` is matched against the `tool_call_id` from `task.lifecycle.started` or the call ID suffix in a `task.lifecycle.scheduled` `idempotency_key` (`tool:<call_id>`). A match names the detail and suppresses repeats. Unmatched or ambiguous results remain unnamed |
| `ToolFinished(name, outcome, exit_code, detail)` | Correlated `tool.result`: `exit_code` from the JSON in `text`; outcome is `FAILURE` for a non-zero exit, else `SUCCESS` when `correlation_facts.outcome` is `success`, else unknown. Result detail is included only if it was not already reported. A proposed tool still pending at finish closes with an unknown outcome and no detail |
| `UsageReported` | `run.usage` summed over `models[]`, added to `spec.usage` when resuming; `cost_usd=None`, `cost_basis="unknown"`, `context_used_pct` from the session log's `estimated_prompt_tokens` over the rung model's window in the catalog, read in `start_turn`, capped at 100; when the catalog is unavailable or lacks the model, `context_used_pct` is `None` and an `EvidenceFault` names the reason, never a guessed window (T-160) |
| `QuotaReported` | `run.usage.allowance` windows |
| `Compacted(pre, post)` | session log `context_compaction_installed` events newer than the count at turn start |
| `TurnEnded` | `run.terminal.completed.text` |
| `TurnFailed` | `run.terminal.failed.reason`, classified as above; interrupted turns end without a failure |

## Init, the wizard and doctor

`shikiru init` and the dashboard wizard are generic: core code never names a provider (`docs/design.md`,
"Configuration, observability and extensions"). They reach every plugin through
`operator.plugin_checks.PluginChecks` and `operator.detectors.ProjectDetectors`, so Muse appears there only
if the plugin satisfies these obligations, each of which is a requirement of this plan:

1. **Detection gate.** `ProjectDetectors._agents()` runs `doctor([])` with options `{}` for every
   registered plugin and keeps only those whose checks all pass. A Muse that is installed but fails any
   check is silently absent from init and the wizard (the error is raised only when no plugin passes).
   So the no-models doctor must be exactly the binary, version and login checks, quick (each bounded by
   `DOCTOR_TIMEOUT_SECONDS`), and must pass for a working install. The login check accepts a stored login
   (`muse usage --json` exits 0) **or** a non-empty `META_API_KEY` in the environment, reported as
   "credentials not verified by doctor", like Codex's custom-provider case; otherwise a host that
   authenticates through the API key would not see Muse in the wizard. Model and compaction-threshold
   checks run only when models are passed.
2. **Model catalog is mandatory, not optional.** The wizard's ladder editor lists an agent only when
   `model_catalog()` returned an authoritative catalog with at least one `offered` model; otherwise the
   agent is shown with its error and cannot be added to a ladder, and `assess_model_choice` needs
   `complete=True` to reject unknown models and efforts. The shared `ModelCatalog.supports_runtime_default`
   capability lets `assess_model_choice` accept the `default` sentinel only for agents that declare it;
   `PluginChecks`, Doctor and the ladder editor all use this assessment. Muse declares the capability,
   preserves the sentinel in `doctor(models)`, and skips context lookup for it. The wizard calls it with
   options `{}` while showing "Discovering supported agent model choices…", so the `muse serve` call must
   be fast, bounded by a timeout, closed cleanly, and return `ModelCatalog(error=…)` on any failure. If the operator's `args`
   select a model or profile, the catalog is reported ambiguous with an error, as Codex does.
3. **Headless is required for the Helper role.** The ladder editor offers only agents whose
   `headless()` is non-`None` for the Helper scope, so `MuseHeadless` (Phase 5) is what makes Muse
   selectable there, as well as what lets the helper run.
4. **Settings.** The wizard renders `settings()` generically and the plugin factory validates the result
   (`options_rejection` calls `create()` with the chosen options). Muse offers exactly the three settings
   the other built-in plugins offer: `compact_at_pct`, `billing_mode`, `args`. The default `args`
   (`--trust-workspace --disable-sandbox`) is shown in the wizard and written to the config like Claude's
   `--permission-mode bypassPermissions`; a blank field means the operator removed it, and the docs say what
   that does (writes outside the worktree are refused). `create()` rejects unknown keys through
   `options_error` so the wizard focuses the offending field.
5. **Generated config.** `render_config` writes an `[agents.muse]` section for every passing plugin and
   uses `project.agents[0]` (alphabetical: `claude`, `codex`, `muse`) with the model `default` for the
   non-interactive default ladders. Muse is therefore the default only when it is the sole installed agent,
   and `muse:default` must work. Claude resolves `default` to its runtime default. Codex's local catalog
   exposes concrete slugs, but its runtime handling of `--model default` remains unverified. Muse will
   support the sentinel explicitly: add `supports_runtime_default` to `ModelCatalog`, have
   `assess_model_choice` accept `default` only when the agent declares that capability, and set it for Muse.
   This makes `PluginChecks` preserve the model for the plugin doctor and lets the Doctor and ladder editor
   validate it through the same assessment. The catalog stays provider-accurate instead of adding a fake
   model. Muse's turn, headless and interactive invocation paths omit `--model` for this rung. That selects
   Muse's observed runtime default `muse-ember-1.0`, not the catalog's `muse-wonder-1.0`.
6. **Doctor at the wizard's last step.** The final Doctor run passes the configured ladder models and the
   catalog, so Muse's `doctor(models)` must accept model names that are valid per the catalog and the
   declared runtime-default sentinel, report efforts only through the catalog, and not require a turn.

## Testing strategy

Per `AGENTS.md`: unit tests for the parser and pure rules; integration tests for the rest; no mocks of our
own classes; no sleeping; coverage stays at or above 80%.

1. **Fixtures** (`tests/fixtures/agents/muse/`, with a README stating version, date and redaction, as for
   Codex): redacted genuine captures of a first turn, a resumed turn, a tool turn, an auth failure, a
   missing-credentials failure, a model failure, a step-cap failure, a stopped turn, a headless result, a
   `model/list` reply, `muse usage --json` output, and session-log excerpts with a compaction. Captures
   that cannot be produced (quota exhaustion, overload) are written by hand and labelled synthetic in the
   README.
2. **Unit tests:** `MuseTurnParser` over each fixture; failure classification table (one table per rule);
   reset selection; threshold-to-flag mapping; version parsing; catalog parsing; shared catalog choice
   assessment for the runtime-default capability.
3. **Integration tests:** `tests/integration/test_muse_headless_contract.py` subclassing
   `AgentContractSuite`; invocation cases for new, resumed, model-change and environment; a headless test
   against a fake `muse` executable script placed on `PATH` that replays fixtures, so the real
   `SubprocessRunner` is exercised; `doctor` against the fake executable for the missing binary, logged-out
   and logged-in cases. Integration coverage verifies the `default` rung survives `PluginChecks`, passes
   Doctor and the ladder editor only when the catalog declares runtime-default support, and starts Muse
   without a `--model` argument for turn, headless and interactive commands.
4. **Contract suite adjustment:** `test_offline_compaction_continues_within_one_turn` requires a recorded
   `Compacted` signal and the three `CompactionCase` scenarios. Muse compacts internally, so the
   `THRESHOLD` case checks the flags passed, `CONTEXT_FAILURE` and `FAILED_RECOVERY` cover the failure
   text and the rejected-candidate fallback. A real `installed` event was captured (Phase 0, entry 4), so the
   suite keeps requiring a `Compacted` signal, and the `THRESHOLD` case must force a candidate with a long
   conversation as the spike did. The internal-compaction extension is needed only if that case cannot be
   made reliable.
   Existing tests that pin the built-in agent set must learn about Muse:
   `tests/integration/test_operator_plugin_checks.py` (`settings` defaults parametrized over `claude` and
   `codex`: add `("muse", ["--trust-workspace", "--disable-sandbox"])`, which also checks the three setting
   keys and the unknown-option rejection), and any test enumerating `AgentRegistry().names()`.
   Wizard coverage uses the fake agent and the real `PluginChecks`: add integration cases that run the
   detection gate, catalog discovery and Helper filtering against a fake `muse` executable on `PATH`
   (installed and logged in, installed and logged out, `META_API_KEY` only, missing binary, slow
   `muse serve`), asserting what the operator can observe: whether Muse is offered, selectable in the
   Leader/Implementer/Helper scopes, and what the generated config contains.
5. **Live checks:** gated like the others (`runs_live_checks_in_default_gate = False`); constants for the
   live model and effort are added to the test module and to `CONTRIBUTING.md`.
6. **E2E rung:** an opt-in `muse` entry in the real-agent e2e configuration (the current constants name
   Codex), costing one small turn per ladder role.

## Risks and open items

- **Compaction record shape:** resolved for hard-threshold compactions. The successful
  `context_compaction_installed` event and its candidate are captured (see Compaction). Still open: whether a
  soft-threshold-only trigger produces a candidate, and the `context_compaction_fallback` shape.
- **Quota and overload captures:** a quota reason text was observed, but its full stream and stderr
  were not retained. Service overload remains unobserved. Classification is text based and
  conservative, with `UNKNOWN` as the default, so an unrecognised failure escalates instead of
  being retried blindly.
- **Session log location:** verified (see Compaction). `<muse home>` is `$XDG_DATA_HOME/muse`, else
  `~/.local/share/muse`, and matches `museHome` from the server's `initialize` result; the log path is
  `sessions/YYYY/MM/DD/<session id>/session.jsonl`. The date directory's timezone and cross-day resume are
  unverified. `doctor` verifies the log exists. A missing log degrades usage and compaction signals but
  never the turn result; the parser records that as a visible `doctor`/fault entry, not a silent fallback.
- **Session log shape:** the first line is a permission-transaction frame; the reader must unwrap
  `children[].record_json` as well as plain records (see Compaction).
- **Default model:** a plain `muse exec` without `--model` ran `muse-ember-1.0` (run source `startup`), not
  the catalog default `muse-wonder-1.0`. Phase 0 entry 8 decides to map the `default` sentinel to that
  runtime behavior by omitting `--model`.
- **Approval behaviour unattended:** with the sandbox disabled and approvals judged by Muse's LLM judge,
  a denied command would surface as a failed tool, not a hang. Verify in the live E2E; `--approval-mode`
  stays operator-configurable through `args`.
- **Version drift:** tested version constant (`1.4.15`) with a `doctor` warning on other versions, as for
  Codex.
- **Wizard visibility:** a plugin whose no-models doctor fails is dropped from init without a message, so a
  slow or flaky Muse check hides the agent. Keep the checks cheap, deterministic and bounded.
- **Catalog latency:** `muse serve` starts a full runtime; measure it (Phase 0) and set the timeout from the
  measurement, not a guess.
- **Interactive resume:** `muse resume <id>` was read from help only; verify in tmux during the E2E.
- **Cost:** the probes used about 25 tiny turns; the E2E rung should stay at one small turn per role. A forced
  compaction run (Phase 0 entry 4) made 4 model calls with 133k input tokens, so it stays out of the default gate.

## Plan: repair failing pull request checks (T-168)

A settled check failure currently ends the PR wait as a stall; the GitHub status adapter reduces
checks to two booleans. Extend that boundary to retain actionable check evidence, then use a
bounded, durable repair flow alongside the existing review-feedback flow. Keep the existing PR
conflict and wait-budget rules, the remote-head safety checks and the verified merge boundary.
The work is ordered as the three entries in `todo.md`; each entry is a separate dependent task.

The attempt-limit default and whether it is configurable per project were settled before
implementation: the Implementer consulted the Leader, who consulted the Operator, and the host
reported no human available to answer mid-run, so the task proceeded on stated defaults. Default
`orchestration.pr_check_max_attempts` is 3 (mirroring `[orchestration.retries]`
`unavailable_max_retries`), configurable per project through that key in `defaults.toml` and
validated in `settings.py`, documented in `docs/design.md` and `README.md`. Task 47 carries this
limit forward to its bounded rounds.
Do not guess that an unfamiliar failure is an infrastructure outage or outside repository control:
make the classification and its evidence explicit, and escalate an identified unfixable failure with
its actual reason. Preserve unavailable details as unavailable rather than inventing them.

Check evidence needs to identify the PR head it describes, the failing check names, results and
available details or links. Distinguish GitHub check runs and status contexts where applicable.
Failure to retrieve evidence must remain visible and must not be treated as a successful check. A
running check prevents a repair round even when another check has failed. Avoid retrying the same
observation merely because it was polled again; after a repair, wait for checks belonging to the
published head to settle before consuming another attempt. Preserve attempt counts and round
progress across restart, interruptions, and publication reconciliation. A changed remote head must
not be overwritten. Review feedback, PR closure, merge conflicts, operator holds and timeout need
explicit interaction with the repair flow, not parallel competing writers.

Reuse feedback-round analysis, implementation, verification and safe publication where appropriate,
without fabricating review comments or posting unsolicited replies. The agent receives the actual
check evidence and can distinguish actionable failures from demonstrated external failures. An
exhausted escalation retains the latest failure evidence and names the exhausted attempts; an
unfixable escalation states the observed cause. Surface active repair and escalation evidence in the
existing dashboard and operator-facing interfaces. Update the design and user configuration guidance
to match the chosen policy. Use real SQLite and git, fake GitHub/agents, `FakeClock` and `wait_until`
in integration coverage, including restart and the published-head checks boundary.

## API-equivalent costs (T-175)

OpenRouter's model-list `pricing.overrides` uses `min_prompt_tokens` to identify long-prompt tiers. Price calculations must use separate input, output, cache-read and cache-write counts and must not guess missing cache rates. Historical usage must retain its recorded cost.

The Operator resolved the Muse retry: after an exact miss, remove `-1.0` in full when present, otherwise remove a trailing `.0`. On 2026-11-17, authenticated Muse turns on a real setup completed for each of the four models in the previously recorded catalog. Each turn reported its requested name in both `run.model.configured.model_id` and the nonzero-call `run.usage.models[].model`:

| Runtime name | OpenRouter ID selected | Required price fields present |
| --- | --- | --- |
| `muse-wonder-1.0` | `meta/muse-wonder` (retry) | No: cache-write price missing |
| `muse-ember-1.0` | `meta/muse-ember` (retry) | Yes |
| `muse-spark-1.3` | `meta/muse-spark-1.3` (exact) | No: cache-write price missing |
| `muse-spark-1.2` | `meta/muse-spark-1.2` (exact) | No: cache-write price missing |

The price-field observations come from OpenRouter's public model list on the same date and may change. A missing cache-write price leaves cost unknown. The live `model/list` call returned an empty list despite successful authentication, so these turns verify the four names from the earlier real catalog, not the completeness of the current catalog. No credentials or raw turn output were retained.

The Codex review rework associates each new token-count record with the most recent `turn_context.model` in the current turn. A missing or malformed model context makes the estimate unknown; a previous turn’s model is not reused.

## Waiting turns in session listing (T-176)

`shikiru ls` counts an active turn (running or integrating) as waiting, not running, when the turn is held, carries a wait reason, or sits in a mid-turn quota wait whose agent block still holds. The Waiting count sits between Running and Queued in the table, the narrow view and JSON. The dashboard and lister share `current_turn_quota_wait`; the lister uses the agent from the current `TURN_STARTED` event so the wait follows the rung the engine actually selected, including start-time overrides and changed or out-of-range stored rung indices. The dashboard supplies its live routing so a task that changed rungs no longer appears to wait on its previous agent. Remote listings require the field, so a remote host running an older shikiru fails to list until it is upgraded.

## Muse API-equivalent cost after report handoff (T-183)

The report handoff (T-179) SIGTERMs the agent process at the end of a turn, so the Muse session log read at `MuseTurn.finish` can hold more model calls than the last `run.usage` stream snapshot (T-181: 113 stream calls vs 120 logged). Pricing all logged calls then disagrees with the stream totals, and the strict `priced_usage` leaves the usage unpriced. `MuseTurn._cumulative_usage` keeps only the first N session-log completions, where N sums the `calls` counts in the last `run.usage` models entries, so the priced calls match the stream totals.

## Task diff review rework (T-195)

Compare recorded landing and pull-request branch IDs as resolved Git commit objects because integration evidence stores full hashes while result commits may be abbreviated. Read changed paths with NUL-delimited Git output so quoted Unicode and special-character filenames remain selectable. Cover both cases with real-Git dashboard integration tests.

The review follow-up makes selected paths literal to Git and resolves staged-delete/recreated overlaps against the merge-base file contents. Identical replacements disappear from the net file list; changed replacements show their content diff.

## Task diff popup completion (T-196)

T-196 replaces T-195 and starts from its candidate. Git now writes every patch the popup shows: a tracked file through `git diff`, an untracked file through `git diff --no-index` against the null device, and a staged-delete/recreated file through `git diff <merge base>:<path> -- <path>`. This replaces the hand-built `difflib` and untracked patches, which joined the headers, hunk header and first removed line, followed untracked symlinks and lost lines containing form feeds. Display diffs drop `--binary`, so binary files show Git's notice, and renames list both paths. Only hunk lines are coloured as added or removed. The landed-evidence rules of T-195 are unchanged.

The review follow-up reads a patch only for the selected file. Listing files asks Git through `--numstat` whether each staged-delete/recreated path is unchanged, which never decodes its content and does not depend on `diff.autoRefreshIndex`; only a path proven unchanged is hidden, so text that is not UTF-8 or an unreadable file reports its error when selected without blocking the file list.

## Dismiss dashboard faults (T-197)

Add a `Dismiss fault` button to each open fault card, outside its Details disclosure. Queue a typed
engine command that targets the card's latest fault event id; reject stale commands if that
scope/task now points at a different occurrence. Record dismissal as its own durable event, fold it
as a closed streak without writing `engine_recovered`, and reset the reporter's repeat window so a
later occurrence opens a fresh card. Keep dismissal events with the other fault history during
retention and show them in task timelines.

## Authentication fallback across the configured order (T-199)

Authentication recovery must consider eligible different agents throughout the task's effective
role ladder, preferring later rungs before earlier ones. Respect quota blocks and other established
availability constraints, and prevent failed agents from cycling back into the same recovery chain.
The T-198 sequence establishes the ordering failure, not Codex's actual availability at that time.
Keep the recovery and rung-selection decisions consistent, preserve provider-change handoff, and
update the documented authentication behavior. One follow-up task owns the behavior and its tests.

## Acceptance criteria
- An authentication failure selects an eligible different agent from the effective configured order, including earlier rungs, and skips blocked or unavailable agents.
- Repeated authentication failures cannot cycle between agents and escalate with the authentication reason when no eligible alternative remains.
- Regression coverage reproduces the Muse quota fallback, low-complexity triage retaining Claude, and Claude authentication failure sequence with an eligible earlier Codex, and covers exhausted alternatives.
- Documentation describes the resulting authentication recovery behavior, and the full project check passes.

## Visible fault dismissal label (T-198)

The T-197 `Dismiss fault` button kept Textual's tall top border (`Button.-style-default` outranks the card's type-selector rule), so a one-row button had no content row and its label was blank. The button now uses Textual's compact style, which removes the borders in every state, and the dismissal integration test checks the rendered label row.

## Latest CI refresh failures (T-201)

Run 45644430047 showed two separate timing and scrolling failures. On macOS, the focused fault card remained the same object, expanded, and focused after refresh, but its region no longer fit inside the scroller. Restoring visibility alone did not preserve the documented screen position. On Ubuntu, the fullscreen test called `scroll.focus()` and immediately sent Pilot keypresses; Textual schedules focus for a later event-loop turn, so the keys arrived before the scroller had focus and the expected offsets never changed. The dashboard now retains the focused widget's screen row across layout changes with a visibility fallback, and the test waits for focus before driving actual keyboard scrolling.

## Codex turn permissions (T-202)

Default Codex turn arguments bypass approvals and sandboxing for new and resumed turns. Explicit agent arguments replace that default. Remove the obsolete sandbox probe and Git-root configuration, document operator-level access, and exercise turn commands and live resume access.

Review follow-up: the Doctor reference no longer lists the removed sandbox check. An isolated attempt without credentials received HTTP 401. With the Operator-authorized authenticated Codex environment, the live test verifies outside-worktree writes for the first and resumed turns and confirms the workspace-write sandbox denies that location.

Release smoke follow-up: wait for each ladder editor selection to render before sending the next Down key, so the wizard processes each movement before Helper is opened.

## Optional auto-merge for pull requests (T-203)

- Pull request titles are `<subject> (T-n)` from the accepted subject. A feedback verdict's accepted subject now counts as the latest accepted one, so a republished round refreshes the title and auto-merge values.
- Requests are sent from the PR wait, which already runs on every poll and after adoption. Each poll reads GitHub's `autoMergeRequest` and sends nothing when GitHub already holds the wanted subject and description. Each request is recorded as `pr_auto_merge_requested` before it is sent, so an accepted request is never lost to a stop before its reply.
- Withdrawals are confirmed on GitHub: after `--disable-auto` Shikiru reads `autoMergeRequest` again and fails if it is still held. They run synchronously before a feedback or check repair round starts and before a held task stops, so no round step runs while the request may still merge. A background reconciler covers holds and cancellations the flow does not see, including after a restart. The closer withdraws before closing a cancelled task's PR.
- Per-task request and withdrawal calls are serialized. After `gh` accepts an enable, Shikiru rereads task state and withdraws before unlocking if the task became non-final. A withdrawal inspects GitHub even without a local request event, covering an adopted PR that already has auto-merge enabled.
- A lost reply to a request is confirmed on GitHub: if the request is held, it is accepted; otherwise it is a refusal.
- Auto-merge status reads, request reads, enables and withdrawals use `network.poll_attempts` with the configured fault backoff and fault reporting. A confirmed transient recovery resolves its fault; exhausted reads and operations become `IntegrationBlocked` with the cause.
- A hold detected during retries of the initial auto-merge read triggers confirmed withdrawal before the request returns. Ambiguous enables read PR status and auto-merge state, including after backoff; an already merged PR returns through the existing landing path instead of being retried or refused.
- After the auto-merge operation, the PR wait rechecks the hold and exits through `IntegrationHeld` before the next poll sleep; resumption can restart the flow without waiting for `network.pr_poll_seconds`.
- The background reconciler checks a task when it becomes non-final and on engine start, then no more often than `network.pr_poll_seconds` while the task stays non-final. Synchronous withdrawal before a hold or round remains in place; an exhausted background withdrawal is reported as an engine fault and retried on backoff.
- Auto-merge squash commit subjects append the PR number from its URL (`<subject> (T-n) (#number)`) for navigation; the PR title remains `<subject> (T-n)`.
- The inflight-request integration test waits for GitHub's auto-merge state to clear after the fake `gh` logs the withdrawal, then asserts both withdrawals were issued.
- Rework after third review: GitHub can report a null `commitHeadline`, which remains a valid nonmatching request and can be withdrawn before a feedback round. A restart test interrupts an accepted, unanswered `gh` request, rebuilds the coordinator and withdraws it for a held task.
- Rework after integration review: throttle unchanged non-final reconciliation to the PR poll interval, retry auto-merge reads/enables/withdrawals with fault reporting, confirm remote state before retrying ambiguous enables, and escalate exhausted operations with their cause.
- Live `gh` behaviour for a PR already in clean status is not verified here; a refusal there would escalate visibly.


## Runnerless CI recovery (T-207)

Read Actions job and log evidence before identifying runnerless cancellations and their shard
prerequisite failures. Wait for newer applicable workflow runs, otherwise reserve one rerun per
head durably before requesting it. Record the reservation as an Operator event and keep the
permission default-off; a repeated cancellation or an uncertain write is surfaced to the Operator.
The schema migration keeps the per-head limit after event retention.

## Stale check-repair evidence (T-209)

A blocked check-repair retry reused the snapshot frozen when the round started, so a moved head
or a rerun was analysed and escalated with stale head and run links. Before every analysis the
round compares its snapshot with the current PR status. Moved or rerun evidence ends the round so
normal intake starts one on the current evidence; a moved failing head is recorded as observed so
intake accepts it after an earlier published repair. Pending checks wait; passing checks end the
round without repair and record the passing head for later intake; unavailable evidence blocks with
the current head and runs. Pending rounds release their slot and resume from normal polling when
checks settle, with auto-merge withdrawn throughout. A round that ends without repair is not an
attempt. A later failure on a previously repaired head starts a new record, retaining the earlier
repair and its published tip.

CI repair: finish a marked interrupted worktree removal when its `.git` link has already gone,
while retaining unmarked roots and work that the caller requires keeping.

## Muse multi-run usage and cost (T-210)

One `muse exec` process can emit several runs (the prompt run plus background-terminal runs). Each
`run.usage` covers only its own run, so keeping only the last one undercounts tokens and leaves cost
unknown. Muse now sums `run.usage` across all runs of one process keyed by `command_id`, prices
session-log completions since the start mark only when their count matches the summed stream call
count, and otherwise leaves cost unknown rather than pricing a truncated subset. A last run without
`run.usage` still keeps the earlier runs. Pricing requires an exact known count match, including
zero completions and unknown stream counts. The agent contracts state that reported usage is
`spec.usage` plus every model call across all runs and that `PriceUsage` leaves cost unknown on any
mismatch; the contract suite checks the final reported usage minus the starting usage through
`RecordedStream.expected_usage_delta`, and the fake agent plus Muse each exercise a multi-run
stream.

## Google Antigravity CLI agent (T-212)

Add `agy` as a fourth built-in agent next to `claude`, `codex` and `muse`, with the same
capabilities: headless turns with conversation resume and interactive take-over, `checkpoint`
context-compaction signals, an authoritative model catalog, `doctor` checks, a schema-constrained
`headless()` caller, and configuration through `[agents.agy]` options and the setup flow.

### Verified facts about Antigravity CLI 1.5.28

- `agy --output-format stream-json --dangerously-skip-permissions --model <m> -p '<prompt>'`
  (flags first: `-p` consumes the next argument as the prompt, so it comes last) prints NDJSON:
  `init`, `step_update` and `result`. A fresh process runs per Shikiru turn with the task
  worktree as `cwd`; `--conversation <id>` resumes the exact conversation.
- `init` carries `conversation_id`, `model`, `cwd` and `permission_mode`; it is also the first
  event on resume with the same id.
- `step_update` has `step_index`, `state` (`ACTIVE`/`DONE`/`ERROR`) and `step_type`
  (`user_input`, `agent_response`, `tool`, `system_message`, `checkpoint`, `finish`,
  `error_message`). Agent responses stream `text_delta` and carry `usage` on `DONE` (input,
  output, thinking, cache reads, total). Tool steps carry `tool_name` and `tool_info`:
  `run_command` `parameters.CommandLine`, output `Command exited with code N.\n\nCommand output:\n...`;
  file tools take `parameters.Path`; a failed tool is `state: ERROR` with
  `tool_info.error.message`.
- `result` is `SUCCESS` (with `response`, `num_turns`, `usage`) or `ERROR` (with `error`,
  `finished_reason`). Result `usage` is cumulative across the conversation; the resumable delta
  is the sum of this process's step usages. A SIGTERM-stopped turn ends with `error:
  "interrupted"`, `finished_reason: "interrupted"`, exit 1, and the conversation resumes.
- Unknown model: a bare `ERROR` result (no `init`), `invalid model selection (--model "x"
  --effort ""): model x is not recognized...`, exit 1. `--model <id> --effort <e>` with a
  combined id errors (`--model gemini-4-hydrogen-medium conflicts with --effort=high`); a base
  name plus effort works (`--model gemini-4-hydrogen --effort high`), and `--effort` alone
  works. Omitting `--model` uses the runtime default.
- Quota exhaustion: `ERROR` result `Individual quota reached... Resets in 165h32m53s.` with
  stderr `AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","error_code":429,...}`, exit 3.
- Compactions appear as `checkpoint` steps (`DONE`, ~30 s, large usage with `input_tokens`
  ~300k); the conversation store confirms they are context summaries (`step_type` in the
  `~/.gemini/antigravity-cli/conversations/<id>.db` store is opaque protobuf, not parsed).
- `agy models` prints tab-separated `id\tdisplay` lines on stdout (`Fetching available
  models...` to stderr): `gemini-4-hydrogen-{high,xhigh,medium,low}`. Per-model effort lists are
  not reported. `agy login --status` prints `Signed in as <account> (...)`. `agy usage`
  reports a weekly remaining fraction with a reset time.
- With `--add-dir <plans>`, `init.cwd` is still the worktree but `run_command` runs in the
  plans directory. Without `--add-dir`, `run_command` runs in the worktree and file/shell
  writes outside the worktree succeed with per-call `--settings
  {"agentMode":"","enableTerminalSandbox":false,"allowNonWorkspaceAccess":true}`.

### Design decisions

1. **Prompt delivery:** `-p` with the worktree-anchored prompt text as the last argument; the
   external `turn_dir/prompt.md` is still written for the record.
2. **Worktree anchoring:** the plugin prepends `Your task worktree is <abs path>. Run every
   shell and Git command from that directory...` to the prompt, and does not pass `--add-dir`.
3. **Default args:** `--dangerously-skip-permissions` plus the per-invocation `--settings`
   above, in `args`, overridable like Muse's trust flags.
4. **Usage:** `spec.usage` plus every step usage in the process (checkpoints included); never
   the cumulative result usage. Cost is API-equivalent only when the turn's session-transcript
   per-call records (`brain/<id>/.system_generated/logs/transcript.jsonl`, `PLANNER_RESPONSE`
   entries with model and input/output/cache-read counts) reconcile exactly with the reported
   delta and OpenRouter prices exist; otherwise unknown. Compaction (`CHECKPOINT`) entries
   carry no model, so their presence keeps the cost unknown. No cache-write counts exist in
   any source; reported zero writes are only the carried base, never an observed charge.
5. **Failure classification** (text): auth (`not logged in`, `unauthorized`, ...), quota
   (`quota`, `rate limit`, `RESOURCE_EXHAUSTED`, 429; reset from `Resets in NhNmNs`), other
   (model conflicts, context-length texts), unavailable (overloaded, HTTP 5xx-ish texts),
   else `UNKNOWN`.
6. **Catalog:** `ModelChoice(efforts=None)`, `complete=True`,
   `supports_runtime_default=True` (omitting `--model` verified); efforts unknown because
   `agy models` does not report them, so doctor reports them unverified, never as failures.
   The `default` rung omits `--model` like Muse.
7. **Interactive take-over:** `agy --conversation <id> [--model] [--effort] <args>` in the task
   worktree; verified in tmux showing the resumed conversation.
8. **Suite extension:** agy compacts internally with no operator knob, so
   `AgentContractSuite.compaction_cases` is `{THRESHOLD, FAILED_RECOVERY}` (checkpoint
   fixtures) and `live_compaction_turn` is `False`. A context-length failure is retried once
   after `/compact` (see Antigravity CLI completion, T-226).

## Priceable API-equivalent estimates (T-214)

Agy and Muse estimates sum each reliably attributable, priceable call or token category once and cover only the usage Shikiru can price. A call's cache-write count comes from its own log record when logged. An unlogged count takes the stream's cache-write total left over by the logged counts only when the stream and log cover the same calls, the stream reports writes on every usage entry and exactly one call lacks a count; otherwise the aggregate stays in Usage without being assigned to a per-call price. For Muse, ordinary input potentially containing those writes is also excluded from the estimate, retaining other priceable categories and the original prompt length for tier selection. Muse reconciles anonymous stream writes against logged totals without adding possible overlap, and requires matching per-model call counts before assigning a residual. A zero-token category never makes a call priced. The shared rule lives in `agents/sdk/cache_writes.py`, and `docs/design.md` states it for both providers.

## Test performance and macOS stability (T-218)

Each xdist worker starts one private tmux server, and each `tmux_server` test gets a fresh `test` session on it that is killed afterwards. The server's state (server and session options, global environment, window options and key bindings) is read in one tmux call per test and compared with the baseline the server had when it started. A test that changes it makes the server restart, so later tests see the defaults. The server's environment excludes the `SHIKIRU_TASK`, `SHIKIRU_PROJECT`, `SHIKIRU_SLOT` and `SHIKIRU_FAKE_*` variables that `clear_fake_cli_environment` isolates; both use `tests/support/fake_cli_environment.py`. Engine tests that do not assert pane decorations use `undecorated_engine_env`, whose `NoopPaneDecorator` skips titles, colours and pane state. Pane and window creation stay real: a no-op `Tmux` would have to fake the pane and window state those flows read. For the six engine files named in the request, the decorator accounted for 5,696 of 7,246 tmux spawns (18,946 spawns in total before, 13,250 with decoration skipped).

The fold-click test in `test_dashboard_task_detail.py` failed on Ubuntu CI shard 1: Textual's `Pilot.click` computes the offset before its pause, so a briefing render or scroll during the pause sent the click to another widget. The test now waits for the briefing and retries the header click inside `wait_until`. The same change lands in T-220.

## Antigravity CLI completion (T-226)

- **Context telemetry:** unknown, not a guess. Headless `agy` exposes no context occupancy:
  stream-json and the transcript carry only usage counters, `agy -p "/context"` is refused in print
  mode (exit 2), and the statusLine `context_window` block is TUI-only. No `ContextWindowReported` is
  emitted; a unit test pins this for each headless turn shape. The OpenRouter window for
  `google/gemini-4-hydrogen` is not used because it would be a guess about the served model.
- **Pricing:** agy turns on `claude-sonnet-5-5` price as `anthropic/claude-sonnet-5.5` and
  `claude-opus-5-5` as `anthropic/claude-opus-5.5`, both from the OpenRouter public list. The Opus
  mapping rests on the catalog display name; no live check confirmed the served identity. Gemini
  stays on Google pricing; an unmapped model stays unknown.
- **Overflow:** a context-length failure sends `/compact` on the same conversation
  (`-p "/compact"`, verified live: a checkpoint step, `SUCCESS`, exit 0) and then retries the
  anchored prompt once. An unsuccessful or unsupported compaction keeps the original failure. The
  live overflow-then-retry path was not exercised (it needs a conversation near the window limit);
  fake-agy integration tests cover it.
- **Sandbox:** opt-in `sandbox = "on"` adds `--sandbox` and a `--settings` JSON with
  `toolPermission: proceed-in-sandbox` and per-root `write_file`/`read_file` rules, and drops
  `--dangerously-skip-permissions`, which bypassed the sandbox in live probes. Verified live: a
  linked-worktree commit, a plan write and a `shikiru report` succeed; a `$HOME` write is denied; a
  network request fails without stalling.
- **Model-group quota recovery:** implemented as quota scopes (`agy:gemini`, `agy:claude-gpt`, and the
  agent-wide `agy` for an unidentified group). A rung's scope comes from its model family
  (`gemini-*`, `claude-*`/`gpt-*`), matching the members `agy usage --json` lists per group. Blocks,
  windows, ladder moves, scheduling, waits and the dashboard key on the scope; auth and unavailable
  chains still skip by agent name. A reading's windows are partitioned by their group and each block
  is released only by fresh evidence for its own scope, or for every group when agent-wide. One probe
  per agent covers every blocked scope. A quota failure first reads usage once, bounded, so the
  exhausted windows and reset time are stored before the block is set; an agent-wide block takes its
  reset from every group. Compaction runs only once the conversation ID is known.

## In-process engine turns (T-221)

The subprocess fake starts one `fake_agent.turn_cli` process per turn, and each start races the engine's FakeClock. `InProcessTurn` runs the same turn steps as coroutines: each process of the plugin's sequence is parsed from its command line, run with the same `run_command`, and its stream goes through the same `FakeTurnParser`, so the signals match. The turn keeps the stream and stderr logs and drops the `SessionStarted` repeated by a compaction or continuation process, as `StreamingTurn` does. `shikiru report` stays a subprocess, so report submission exercises the real CLI. The turn has no operating system process: `pid` raises, `on_process` is never called, and the steps that need a real process raise `ProcessOnlyStepError`. Engine files that drive turns through the fake but do not test the process boundary use `in_process_undecorated_engine_env`, or `in_process_engine_env` when they assert decorations.
