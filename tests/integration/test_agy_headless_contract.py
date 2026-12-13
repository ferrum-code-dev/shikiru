"""Exercise Antigravity CLI's headless contract with recorded `stream-json` turns."""

from __future__ import annotations

import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel

from shikiru.agents.contracts import (
    COST_BASIS_UNKNOWN,
    ROLE_ENV_VAR,
    RUN_DIR_ENV_VAR,
    RUNTIME_DEFAULT_MODEL,
    AgentFactory,
    Compacted,
    FailureKind,
    Message,
    Rung,
    SessionStarted,
    ToolFinished,
    ToolKind,
    ToolOutcome,
    ToolStarted,
    TurnEnded,
    TurnFailed,
    TurnSpec,
    Usage,
    UsageReported,
)
from shikiru.agents.testing import (
    AgentContractSuite,
    CompactionCase,
    CompactionScenario,
    InvocationCase,
    RecordedStream,
    ReplayedProcess,
)
from shikiru.plugins.agents.agy.agent import AgyAgent, create
from shikiru.plugins.agents.agy.options import (
    AGY_COMMAND,
    AUTO_COMPACT_OVERRIDE_ENV_VAR,
    COMPACT_PROMPT,
    CONVERSATION_FLAG,
    DEFAULT_ARGS,
    EFFORT_FLAG,
    MODEL_FLAG,
    OUTPUT_FORMAT_FLAG,
    PRINT_FLAG,
    STREAM_JSON_VALUE,
)
from shikiru.plugins.agents.agy.turn import AgyTurnParser, anchored_prompt
from tests.support.clock import FakeClock

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from shikiru.agents.contracts import Agent, AgentSignal
    from shikiru.agents.sdk.turn import TurnProcessSequence

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "agy"
_NOW = datetime(2026, 12, 11, 13, 0, tzinfo=UTC)
_EXIT_OK = 0
_EXIT_FAILED = 1
_EXIT_QUOTA = 3
_SESSION_FIRST = "00000000-0000-7000-9000-000000000001"
_SESSION_TOOL = "00000000-0000-7000-9000-000000000002"
_SESSION_COMPACTED = "00000000-0000-7000-9000-000000000003"
_ROLE = "implementer"
_PROMPT = "complete the requested turn"
_ASK_PROMPT = "Answer with the word OK as JSON."
_OTHER_MODEL = "gemini-4-hydrogen"
_EFFORT = "high"
_LIVE_CHANGE_MODEL = "gemini-4-hydrogen"
_HEADLESS_MODEL = "gemini-4-hydrogen"
_CONTEXT_SESSION = "00000000-0000-7000-9000-000000000006"
_COMPACT_OVERRIDE = "80%"
_LIVE_COMPACT_AT_PCT_OPTION = "compact_at_pct"
_LIVE_COMPACT_AT_PCT = 5.0
_ENV_COMMAND = "env"
_TOOL_COMMAND = "git status"


class _Answer(BaseModel):
    answer: str


def _usage(input_tokens: int, output_tokens: int, cache_read_tokens: int) -> UsageReported:
    return UsageReported(
        Usage(input_tokens, output_tokens, cache_read_tokens, 0, None, COST_BASIS_UNKNOWN, None)
    )


def _stream(
    stem: str,
    *,
    session_id: str | None,
    expected: Sequence[AgentSignal] = (),
    exit_code: int = _EXIT_OK,
    expected_usage_delta: Usage | None = None,
) -> RecordedStream:
    return RecordedStream(
        name=stem,
        stdout=_FIXTURES / f"{stem}.jsonl",
        stderr=_FIXTURES / f"{stem}.stderr.log",
        exit_code=exit_code,
        expected_signals=list(expected),
        session_id=session_id,
        expected_usage_delta=expected_usage_delta,
    )


def _turn_argv(
    spec: TurnSpec,
    *,
    session_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> tuple[str, ...]:
    argv: list[str] = [AGY_COMMAND, OUTPUT_FORMAT_FLAG, STREAM_JSON_VALUE]
    if model is not None:
        argv.extend((MODEL_FLAG, model))
    if effort is not None:
        argv.extend((EFFORT_FLAG, effort))
    if session_id is not None:
        argv.extend((CONVERSATION_FLAG, session_id))
    argv.extend(DEFAULT_ARGS)
    argv.extend((PRINT_FLAG, anchored_prompt(spec.cwd, spec.prompt)))
    return tuple(argv)


def _compaction_argv(session_id: str) -> tuple[str, ...]:
    return (
        AGY_COMMAND,
        OUTPUT_FORMAT_FLAG,
        STREAM_JSON_VALUE,
        CONVERSATION_FLAG,
        session_id,
        *DEFAULT_ARGS,
        PRINT_FLAG,
        COMPACT_PROMPT,
    )


def _interactive_argv(
    session_id: str, *, model: str | None = None, effort: str | None = None
) -> tuple[str, ...]:
    argv: list[str] = [
        _ENV_COMMAND,
        f"{AUTO_COMPACT_OVERRIDE_ENV_VAR}={_COMPACT_OVERRIDE}",
        AGY_COMMAND,
        CONVERSATION_FLAG,
        session_id,
    ]
    if model is not None:
        argv.extend((MODEL_FLAG, model))
    if effort is not None:
        argv.extend((EFFORT_FLAG, effort))
    argv.extend(DEFAULT_ARGS)
    return tuple(argv)


class TestAgyHeadlessContract(AgentContractSuite):
    """Exercise Antigravity CLI's process-per-turn contract with recorded streams."""

    runs_live_checks_in_default_gate = False
    compaction_cases = frozenset({CompactionCase.THRESHOLD, CompactionCase.FAILED_RECOVERY})
    live_compaction_turn = True

    def agent_factory(self) -> AgentFactory:
        return create

    def agent_options(self) -> Mapping[str, Any]:
        return {}

    def build_spec(
        self,
        tmp_path: Path,
        *,
        resume_session_id: str | None,
        usage: Any = None,
        model: str | None = None,
    ) -> TurnSpec:
        repo = tmp_path / "repo"
        run_dir = tmp_path / "run"
        for directory in (repo, run_dir, tmp_path):
            directory.mkdir(parents=True, exist_ok=True)
        turn_dir = Path(tempfile.mkdtemp(dir=tmp_path, prefix="turn-"))
        return TurnSpec(
            rung=Rung(agent=AGY_COMMAND, model=model or RUNTIME_DEFAULT_MODEL),
            role=_ROLE,
            prompt=_PROMPT,
            cwd=repo,
            run_dir=run_dir,
            turn_dir=turn_dir,
            add_dirs=(),
            env={RUN_DIR_ENV_VAR: str(run_dir), ROLE_ENV_VAR: _ROLE},
            session_id=resume_session_id,
            usage=usage,
        )

    def parser_for(self, sample: RecordedStream) -> AgyTurnParser:
        del sample
        clock = FakeClock(_NOW)
        return AgyTurnParser(clock)

    def recorded_streams(self) -> Sequence[RecordedStream]:
        return [
            _stream(
                "turn_first",
                session_id=_SESSION_FIRST,
                expected=[
                    SessionStarted(_SESSION_FIRST),
                    Message("Running git status."),
                    Message("\n"),
                    ToolStarted("run_command", _TOOL_COMMAND, ToolKind.RAN),
                    ToolFinished("run_command", ToolOutcome.SUCCESS, 0, "On branch main"),
                    Message("Clean tree."),
                    Message("\n"),
                    _usage(11_989, 167, 7_756),
                    TurnEnded("Clean tree.\n"),
                ],
                expected_usage_delta=Usage(11_989, 167, 7_756, 0, None, COST_BASIS_UNKNOWN, None),
            ),
            _stream(
                "turn_resume",
                session_id=_SESSION_FIRST,
                expected=[
                    SessionStarted(_SESSION_FIRST),
                    Message("Resumed."),
                    Message("\n"),
                    _usage(2_313, 76, 7_901),
                    TurnEnded("Resumed.\n"),
                ],
                expected_usage_delta=Usage(2_313, 76, 7_901, 0, None, COST_BASIS_UNKNOWN, None),
            ),
            _stream(
                "turn_tool",
                session_id=_SESSION_TOOL,
                expected=[
                    SessionStarted(_SESSION_TOOL),
                    ToolStarted("read_file", "/workspace/missing.txt", ToolKind.READ),
                    ToolFinished("read_file", ToolOutcome.FAILURE, None, "file does not exist"),
                    ToolStarted("run_command", _TOOL_COMMAND, ToolKind.RAN),
                    ToolFinished(
                        "run_command", ToolOutcome.FAILURE, 128, "fatal: not a git repository"
                    ),
                    Message("Done."),
                    Message("\n"),
                    _usage(5_400, 20, 100),
                    TurnEnded("Done.\n"),
                ],
            ),
            _stream(
                "turn_compacted",
                session_id=_SESSION_COMPACTED,
                expected=[
                    SessionStarted(_SESSION_COMPACTED),
                    Compacted(),
                    Message("Continuing after first compaction."),
                    Message("\n"),
                    Compacted(),
                    Message("Continuing after second compaction."),
                    Message("\n"),
                    _usage(624_377, 4_815, 642_465),
                    TurnEnded("Finished.\n"),
                ],
                expected_usage_delta=Usage(
                    624_377, 4_815, 642_465, 0, None, COST_BASIS_UNKNOWN, None
                ),
            ),
        ]

    def error_streams(self) -> Sequence[RecordedStream]:
        return [
            _stream(
                "turn_quota",
                session_id="00000000-0000-7000-9000-000000000005",
                exit_code=_EXIT_QUOTA,
                expected=[
                    SessionStarted("00000000-0000-7000-9000-000000000005"),
                    _usage(1_000, 30, 200),
                    TurnFailed(
                        FailureKind.QUOTA,
                        "Individual quota reached. Please upgrade your subscription to increase "
                        "your limits. Resets in 165h32m53s.",
                        datetime(2026, 12, 18, 10, 32, 53, tzinfo=UTC),
                    ),
                ],
            ),
            _stream(
                "turn_context_failure",
                session_id="00000000-0000-7000-9000-000000000006",
                exit_code=_EXIT_FAILED,
                expected=[
                    SessionStarted("00000000-0000-7000-9000-000000000006"),
                    _usage(900, 25, 150),
                    TurnFailed(
                        FailureKind.OTHER,
                        "context length exceeded for the current conversation",
                        None,
                    ),
                ],
            ),
            _stream(
                "turn_unmapped_failure",
                session_id="00000000-0000-7000-9000-000000000007",
                exit_code=_EXIT_FAILED,
                expected=[
                    SessionStarted("00000000-0000-7000-9000-000000000007"),
                    TurnFailed(FailureKind.UNKNOWN, "model stopped with an unknown reason", None),
                ],
            ),
        ]

    def invocation_cases(self, tmp_path: Path) -> Sequence[InvocationCase]:
        new = self.build_spec(tmp_path / "new", resume_session_id=None)
        resumed = self.build_spec(tmp_path / "resumed", resume_session_id=_SESSION_FIRST)
        changed = replace(
            self.build_spec(tmp_path / "changed", resume_session_id=_SESSION_FIRST),
            rung=Rung(agent=AGY_COMMAND, model=_OTHER_MODEL, effort=_EFFORT),
        )
        environment = self.build_spec(tmp_path / "environment", resume_session_id=None)

        def turn_env(spec: TurnSpec) -> dict[str, str]:
            return {
                RUN_DIR_ENV_VAR: str(spec.run_dir),
                ROLE_ENV_VAR: _ROLE,
                AUTO_COMPACT_OVERRIDE_ENV_VAR: _COMPACT_OVERRIDE,
            }

        return [
            InvocationCase(
                name="a new turn starts a session on the runtime default model",
                options={},
                spec=new,
                expected_argv=[_turn_argv(new)],
                expected_env=[turn_env(new)],
                outcome_streams=[_stream("turn_first", session_id=_SESSION_FIRST)],
                expected_final_signals=[
                    SessionStarted(_SESSION_FIRST),
                    TurnEnded("Clean tree.\n"),
                ],
                interactive_session_id=_SESSION_FIRST,
                expected_interactive_command=_interactive_argv(_SESSION_FIRST),
            ),
            InvocationCase(
                name="a resumed turn passes its conversation id",
                options={},
                spec=resumed,
                expected_argv=[_turn_argv(resumed, session_id=_SESSION_FIRST)],
                expected_env=[turn_env(resumed)],
                outcome_streams=[_stream("turn_resume", session_id=_SESSION_FIRST)],
                expected_final_signals=[SessionStarted(_SESSION_FIRST), TurnEnded("Resumed.\n")],
            ),
            InvocationCase(
                name="a model and effort change applies to the resumed conversation",
                options={},
                spec=changed,
                expected_argv=[
                    _turn_argv(
                        changed,
                        session_id=_SESSION_FIRST,
                        model=_OTHER_MODEL,
                        effort=_EFFORT,
                    )
                ],
                expected_env=[turn_env(changed)],
                outcome_streams=[_stream("turn_resume", session_id=_SESSION_FIRST)],
                expected_final_signals=[SessionStarted(_SESSION_FIRST), TurnEnded("Resumed.\n")],
                interactive_session_id=_SESSION_FIRST,
                expected_interactive_command=_interactive_argv(
                    _SESSION_FIRST, model=_OTHER_MODEL, effort=_EFFORT
                ),
            ),
            InvocationCase(
                name="the turn environment inherits the Shikiru turn environment",
                options={},
                spec=environment,
                expected_argv=[_turn_argv(environment)],
                expected_env=[turn_env(environment)],
                outcome_streams=[_stream("turn_first", session_id=_SESSION_FIRST)],
                expected_final_signals=[
                    SessionStarted(_SESSION_FIRST),
                    TurnEnded("Clean tree.\n"),
                ],
            ),
        ]

    def process_sequence(self, agent: Agent, spec: TurnSpec) -> TurnProcessSequence:
        return cast("AgyAgent", agent).process_sequence(spec)

    def compaction_scenarios(self, tmp_path: Path) -> Sequence[CompactionScenario]:
        threshold = self.build_spec(tmp_path / "threshold", resume_session_id=None)
        recovery = self.build_spec(tmp_path / "recovery", resume_session_id=None)
        return [
            CompactionScenario(
                name="checkpoint compactions continue within one turn",
                case=CompactionCase.THRESHOLD,
                options={},
                spec=threshold,
                processes=[
                    ReplayedProcess(
                        stream=_stream(
                            "turn_compacted", session_id="00000000-0000-7000-9000-000000000003"
                        )
                    )
                ],
                expected_argv=[_turn_argv(threshold)],
            ),
            CompactionScenario(
                name="a context failure whose native compaction fails stays a failure",
                case=CompactionCase.FAILED_RECOVERY,
                options={},
                spec=recovery,
                processes=[
                    ReplayedProcess(
                        stream=_stream(
                            "turn_context_failure",
                            session_id=_CONTEXT_SESSION,
                            exit_code=_EXIT_FAILED,
                        )
                    ),
                    ReplayedProcess(
                        stream=_stream(
                            "turn_context_failure",
                            session_id=_CONTEXT_SESSION,
                            exit_code=_EXIT_FAILED,
                        )
                    ),
                ],
                expected_argv=[
                    _turn_argv(recovery),
                    _compaction_argv(_CONTEXT_SESSION),
                ],
            ),
        ]

    def live_compaction_options(self) -> Mapping[str, Any]:
        return {_LIVE_COMPACT_AT_PCT_OPTION: _LIVE_COMPACT_AT_PCT}

    def live_change_model(self, first_model: str) -> str:
        del first_model
        return _LIVE_CHANGE_MODEL

    def headless_ask_schema_model(self) -> type[BaseModel] | None:
        return _Answer

    def headless_ask_model(self) -> str:
        return _HEADLESS_MODEL

    def headless_ask_prompt(self) -> str:
        return _ASK_PROMPT
