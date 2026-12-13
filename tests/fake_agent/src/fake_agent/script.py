"""Parses `SHIKIRU_FAKE_SCRIPT` into `TurnStep`s (see the `fake_agent` package docstring)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from shikiru.agents.contracts import FailureKind
from shikiru.config.settings import ComplexityName


class QuotaWindowStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    used_pct: float
    resets_at: str | None = None
    observed_at: str


class _StepModel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quota_windows: list[QuotaWindowStep] = Field(default_factory=list)
    evidence_fault: str | None = None
    evidence_recovered: bool = False
    evidence_scope: str | None = None
    release_fifo: str = ""
    stall_after_report: bool = False
    chatter_after_report: bool = False
    ignore_stop_after_report: bool = False
    hold_stream_pid_file: str = ""
    fail_after_report: FailureKind | None = None
    context_used_pct: float | None = None


class NewTaskSpec(_StepModel):
    """One `NewTask` a scripted `supersede` or `accept` (plan) step enqueues."""

    title: str
    request: str
    depends_on: list[str] = Field(default_factory=list)


class AcceptStep(_StepModel):
    """Submit a successful report for whatever `report.kind` the current turn dir names.

    `new_tasks` only takes effect for a `plan` report and is ignored for every other report kind.
    `write_plan` writes the plan file for a no-trackers `plan` report instead of committing.
    """

    kind: Literal["accept"] = "accept"
    new_tasks: list[NewTaskSpec] = Field(default_factory=list)
    uncommitted: str = ""
    leave_branch: Literal["", "branch", "detach"] = ""
    corrupt_report: bool = False
    triage_title: str = "fake triage"
    triage_complexity: ComplexityName = "normal"
    write_plan: bool = False


class SupersedeStep(_StepModel):
    """Submit a `supersede` verdict with `new_tasks`; only valid for `report.kind == verdict`."""

    kind: Literal["supersede"] = "supersede"
    new_tasks: list[NewTaskSpec]
    uncommitted: str = ""


class ChangesRequestedStep(_StepModel):
    """Submit a `changes_requested` verdict; only valid when `report.kind` is `verdict`."""

    kind: Literal["changes_requested"] = "changes_requested"


class NeedsDecisionStep(_StepModel):
    """Submit a `needs_decision` report; only valid when `report.kind` is `implementation`."""

    kind: Literal["needs_decision"] = "needs_decision"
    question: str = ""


class EscalateStep(_StepModel):
    """Submit a consult `escalate` decision that asks the Operator `question`."""

    kind: Literal["escalate"] = "escalate"
    question: str = ""


class ReportStep(_StepModel):
    """Submit `report` verbatim as the turn's report, committing a change first if `commit`."""

    kind: Literal["report"] = "report"
    report: dict[str, object]
    commit: bool = False


class NoReportStep(_StepModel):
    """End the turn without ever calling `shikiru report`."""

    kind: Literal["no_report"] = "no_report"


class FailedReportSubmissionStep(_StepModel):
    """Submit invalid report JSON, record the command result, then remain silent."""

    kind: Literal["failed_report_submission"] = "failed_report_submission"


class FailStep(_StepModel):
    """Emit `TurnFailed` directly, without submitting a report."""

    kind: Literal["fail"] = "fail"
    failure_kind: FailureKind
    resets_at: str | None = None


class CrashStep(_StepModel):
    """Exit the REPL process non-zero, simulating a dead pane."""

    kind: Literal["crash"] = "crash"


class StallStep(_StepModel):
    """Read the prompt but never respond to it."""

    kind: Literal["stall"] = "stall"


class DialogStep(_StepModel):
    """Emit `AttentionNeeded` and leave the turn open."""

    kind: Literal["dialog"] = "dialog"
    message: str = ""


type TurnStep = (
    AcceptStep
    | ChangesRequestedStep
    | NeedsDecisionStep
    | EscalateStep
    | NoReportStep
    | FailedReportSubmissionStep
    | FailStep
    | CrashStep
    | StallStep
    | DialogStep
    | SupersedeStep
    | ReportStep
)

_STEPS_ADAPTER: TypeAdapter[list[Annotated[TurnStep, Field(discriminator="kind")]]] = TypeAdapter(
    list[Annotated[TurnStep, Field(discriminator="kind")]]
)


class Script:
    """The ordered list of `TurnStep`s a REPL consumes one per turn, then defaults forever."""

    def __init__(self, steps: list[TurnStep], *, start_index: int = 0) -> None:
        """Hold `steps`, consumed from the start by `next_step()`."""
        self._steps = steps
        self._index = start_index

    @classmethod
    def from_env(cls, raw: str | None, *, start_index: int = 0) -> Script:
        """Parse `SHIKIRU_FAKE_SCRIPT`'s raw value, or build an empty (always-`accept`) script."""
        if not raw:
            return cls([], start_index=start_index)
        return cls(_STEPS_ADAPTER.validate_json(raw), start_index=start_index)

    def next_step(self) -> TurnStep:
        """Return the next scripted step, or `accept` once the script is exhausted."""
        if self._index >= len(self._steps):
            return AcceptStep()
        step = self._steps[self._index]
        self._index += 1
        return step

    @property
    def index(self) -> int:
        """Return the next script index to consume."""
        return self._index
