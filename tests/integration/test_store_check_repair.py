"""Persist check repair observations across polling and database reopen."""

from __future__ import annotations

from typing import TYPE_CHECKING

from shikiru.domain.check_repair import CheckFailure, CheckRepairStage
from shikiru.domain.feedback import FeedbackSnapshot
from shikiru.store.check_repair import CheckRepairStore
from shikiru.store.database import Database
from shikiru.store.feedback import FeedbackStore

if TYPE_CHECKING:
    from pathlib import Path

    from shikiru.domain.feedback_rounds import FeedbackRound


def test_repair_rounds_survive_reopen_and_preserve_revisited_heads(tmp_path: Path) -> None:
    database = Database(tmp_path / "state.db")
    connection = database.connect_and_migrate()
    store = CheckRepairStore(connection)
    failure = CheckFailure(name="tests", result="FAILURE", kind="CheckRun", details_url=None)
    first = store.start("T-1", "pr/1", "head-1", [failure])
    assert store.advance(
        first.id, CheckRepairStage.ANALYSIS, CheckRepairStage.PUBLICATION, verified_sha="fixed"
    )
    assert not store.advance(first.id, CheckRepairStage.ANALYSIS, CheckRepairStage.PUBLICATION)
    connection.close()

    connection = database.connect_and_migrate()
    store = CheckRepairStore(connection)
    restored = store.rounds("T-1", "pr/1")
    assert len(restored) == 1
    assert restored[0].failures == [failure]
    assert restored[0].stage is CheckRepairStage.PUBLICATION
    assert restored[0].verified_sha == "fixed"
    assert store.advance(
        first.id, CheckRepairStage.PUBLICATION, CheckRepairStage.PUBLISHED, published_sha="fixed"
    )
    second = store.start("T-1", "pr/1", "head-1", [failure])
    assert second.id != first.id
    assert store.rounds("T-1", "pr/1")[0].published_sha == "fixed"
    connection.close()


def test_latest_accepted_head_is_the_newest_push_or_publication(tmp_path: Path) -> None:
    connection = Database(tmp_path / "state.db").connect_and_migrate()
    store = FeedbackStore(connection)
    failure = CheckFailure(name="tests", result="FAILURE", kind="CheckRun", details_url=None)
    snapshot = FeedbackSnapshot(pull_request_url="pr/1", head_sha="head-1", failures=[failure])

    def start() -> FeedbackRound:
        return store.start(
            task_id="T-1",
            pull_request_url="pr/1",
            review_ids=[],
            comment_ids=[],
            snapshot=snapshot,
            expected_remote_sha="head-1",
        )

    first = start()
    store.save_published(first.id, "published")
    store.record_pushed("T-1", "pr/1", "pushed")
    assert store.latest_accepted_sha("T-1", "pr/1") == "pushed"
    second = start()
    store.save_published(second.id, "newest")
    assert store.latest_accepted_sha("T-1", "pr/1") == "newest"
    assert store.known_heads("T-1", "pr/1") == {"published", "pushed", "newest"}
    connection.close()
