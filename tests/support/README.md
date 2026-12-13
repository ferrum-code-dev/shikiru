# Test support

## Slow machines and spawn counts

`SHIKIRU_TEST_SPAWN_DELAY=<seconds>` delays every subprocess the test process spawns through
`SubprocessRunner` (`run`, `spawn`, `spawn_terminal` and `spawn_detached`) by that many real seconds,
so a test that only passes on a fast machine fails here. Run one file with a delay:

    SHIKIRU_TEST_SPAWN_DELAY=0.05 uv run pytest tests/integration/test_engine_faults.py -q

`SHIKIRU_TEST_SPAWN_COUNT_FILE=<path>` appends one line per spawn, the program name, to that file.
Delete the file before a run, then count the spawns of a whole run:

    rm -f /tmp/spawns.txt
    SHIKIRU_TEST_SPAWN_COUNT_FILE=/tmp/spawns.txt uv run pytest tests/integration -q
    wc -l < /tmp/spawns.txt

Both variables are unset by default and then add no delay and write no file. They count and delay only
the spawns the test process makes; the engine and agent processes it starts are separate and are not
affected. Calls through `SubprocessRunner` are always tracked for `processes_in_flight()`.

## Deadlines and the time scale

Every test deadline is written for an unloaded machine and multiplied by one factor from
`tests/support/waiting.py`: `wait_until`, `wait_until_advancing`, `finish_within`, `time_limit`, the
tmux command limit, the CLI limit, the engine start override and each test's pytest-timeout. Ruff
rejects `asyncio.wait_for` and `asyncio.timeout`, which would skip the factor. `SHIKIRU_TEST_TIME_SCALE=<factor>`
sets the factor. Unset, the test process measures it once from a batch of 20 no-op spawns against
their unloaded time, never below 1 and capped at `MAXIMUM_TIME_SCALE`. Those calibration spawns
bypass `SubprocessRunner`, so they are neither delayed nor counted. Run a file on a slow machine
with a fixed factor:

    SHIKIRU_TEST_TIME_SCALE=3 uv run pytest tests/integration/test_tmux_palette_binding.py -q

## Textual waits

Wait with `wait_until` for the state a test expects, and focus a widget with
`tests.support.dashboard.focus` before pressing keys. `pilot.pause()` drains the message queue but
does not wait for workers, so use it only to assert that nothing changed.

## CI shards

`--shard INDEX/COUNT` packs the suite's test files by the milliseconds recorded for each file in
`tests/support/shard_durations.toml`, heaviest first. A file with no entry, such as one added since
the table was recorded, takes the median of the recorded files in its directory under `tests/`, or
of all recorded files when that directory has none. Entries for deleted or renamed files are ignored.
Tests never fail over the table. When shards drift, re-record it from a full run:

    uv run pytest -m 'not e2e and not ci_scripts and not soak' -o addopts= -n auto --dist=loadfile --no-cov -p no:cacheprovider --durations=0 -vv -q > /tmp/durations.txt
    uv run python -m tests.support.shard_durations /tmp/durations.txt

## Fake clocks and teardown

An engine or flow driven by a `FakeClock` ends with `stop_engine(task, clock)`: it cancels the task and
advances the clock until the task has ended, bounded by `ENGINE_STOP_SECONDS`. A plain `await` after
`cancel()` hangs when the teardown sleeps on the fake clock. `wait_until_advancing` with `jump_while`
jumps the clock to the next sleeper only while `jump_while()` is true and no subprocess call is in
flight, so fake time does not outrun a tmux or git call that is still running.

## Tmux servers

Each test worker starts one private tmux server with its first test that needs one. Every
`tmux_server` test gets a fresh `test` session on that server, and its sessions are killed afterwards.
A test that changes server-wide state (options, global environment or key bindings) makes the server
restart before the next test. Engine tests that do not assert pane decorations use
`undecorated_engine_env`: it skips titles, colours and pane state, and keeps real pane creation.

## Agent turns in engine tests

Engine tests run their agent turns on the test fake agent. `engine_env` and `undecorated_engine_env` run the fake CLI as a subprocess, one `fake_agent.turn_cli` process per turn. The `in_process_engine_env` and `in_process_undecorated_engine_env` fixtures run the same turn steps in memory (`fake_agent.in_process.InProcessTurn`), so no process starts per turn. Workflow, recovery, scheduler, pull request, check-repair and feedback tests use the in-process fixtures. Tests of `StreamingTurn`, process lifecycle and signal handling keep the subprocess fake. A script step that needs a real process (`hold_stream_pid_file`, `ignore_stop_after_report`) raises `ProcessOnlyStepError` in memory, so such a test belongs on the subprocess fake.
