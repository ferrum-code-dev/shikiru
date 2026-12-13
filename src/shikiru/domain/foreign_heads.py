"""The durable state of a pull request's foreign-head analysis."""

from __future__ import annotations

from enum import StrEnum, auto

from shikiru.domain.tasks import DomainModel


class ForeignHeadStage(StrEnum):
    """The stage at which a foreign head is waiting."""

    ANALYSIS = auto()
    ADOPTION = auto()
    OPERATOR = auto()
    REPLACE = auto()
    REPLAY = auto()
    REPLAY_VERIFY = auto()
    PUBLISH = auto()


class ForeignHeadRound(DomainModel):
    """The foreign head and the previously accepted head being compared."""

    task_id: str
    pull_request_url: str
    foreign_sha: str
    previous_sha: str
    stage: ForeignHeadStage
    decision: str = ""
    local_sha: str = ""
