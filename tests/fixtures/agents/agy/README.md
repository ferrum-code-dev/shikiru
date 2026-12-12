# Antigravity CLI (agy) fixtures

These fixtures were written from live probes of Google Antigravity CLI 1.5.28
on macOS (2026-12-11). The `stream-json` record shapes, error texts and model
list follow the observed output, but the files are hand-written (the probes
were not retained as captures). Session ids are synthetic.

- `turn_first`, `turn_resume`, `turn_tool` (JSONL and stderr logs): new,
  resumed and tool-using turns. The resumed fixture's `result.usage` is
  cumulative across the conversation while the step usages sum to the
  per-process delta, as observed.
- `turn_compacted`: two `checkpoint` steps (context compactions) in one
  successful turn, as observed during a large-context probe.
- `turn_stopped`: a SIGTERM-stopped turn whose result is an `ERROR` with
  error `interrupted`, observed live; exit code 1.
- `turn_unknown_model`, `turn_quota`, `turn_context_failure` and
  `turn_unmapped_failure`: terminal `ERROR` results with the observed
  unknown-model, quota (`Resets in 165h32m53s`, exit code 3), context-length
  and unrecognized texts.
- `turn_headless_result`: a `--json-schema` turn with `structured_output` in
  the result, as observed.
- `models.txt`: `agy models` output (id, display name).
- `agy_version.txt`: `agy --version` output.
- `login_status.txt`: `agy login --status` output while signed in.
- `usage_two_groups.json`: synthetic `agy usage --json` report in the live shape: two model
  groups, the same window types in each, and one bucket without `reset_time`. Its values are
  invented; the live account's numbers are not kept.

Usage pricing reads the session transcript at
`~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`.
Its `PLANNER_RESPONSE` records carry `model`, `input_tokens`, `cache_read_tokens` and
`output_tokens` per call; `CHECKPOINT` (compaction) records carry the same counts without a
model; neither `GENERIC` tool records nor any record carries cache-write counts or prices. The
`stream-json` usage likewise carries no cache-write counts, so the recorded turns stay unpriced;
the priced-turn tests add `cache_write_tokens` to their synthetic streams and transcripts.
The parser and priced-turn tests write synthetic transcripts of the same shapes to a
temporary home.
