"""Antigravity CLI protocol messages used to read a model's context window."""

from __future__ import annotations

import pytest

from shikiru.plugins.agents.agy.acp import (
    AcpError,
    parse_message,
    reply_result,
    session_id_of,
    usage_size,
)

_SESSION_ID = "a09efc3c-4a6b-4578-999b-a737db4309ed"


def _update(update: dict[str, object]) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": _SESSION_ID, "update": update},
    }


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param(
            _update({"sessionUpdate": "usage_update", "used": 0, "size": 1_000_000}),
            1_000_000,
            id="usage-update-reports-the-window-size",
        ),
        pytest.param(
            _update({"sessionUpdate": "config_option_update", "configOptions": []}),
            None,
            id="other-session-updates-carry-no-window",
        ),
        pytest.param(
            {"jsonrpc": "2.0", "id": 3, "result": {}},
            None,
            id="replies-carry-no-window",
        ),
    ],
)
def test_usage_size_reads_only_usage_updates(
    message: dict[str, object], expected: int | None
) -> None:
    assert usage_size(message) == expected


@pytest.mark.parametrize(
    "size",
    [None, 0, -1, "1000000", True],
    ids=["absent", "zero", "negative", "string", "boolean"],
)
def test_a_usage_update_without_a_usable_size_is_a_protocol_error(size: object) -> None:
    update: dict[str, object] = {"sessionUpdate": "usage_update", "used": 0, "size": size}

    with pytest.raises(AcpError):
        usage_size(_update(update))


@pytest.mark.parametrize(
    "candidate",
    [_SESSION_ID, "conversation-1", "00000000-0000-7000-9000-0000000000c1"],
)
def test_a_plain_session_id_is_accepted(candidate: str) -> None:
    assert session_id_of({"sessionId": candidate}) == candidate


@pytest.mark.parametrize(
    "candidate",
    ["../conversations/x", "a b", "", "x/y", None, 42],
    ids=["traversal", "space", "empty", "slash", "absent", "number"],
)
def test_an_unusable_session_id_is_refused(candidate: object) -> None:
    with pytest.raises(AcpError):
        session_id_of({"sessionId": candidate})


def test_a_refused_request_raises_with_the_agents_message() -> None:
    reply = parse_message(
        '{"jsonrpc":"2.0","id":3,"error":{"code":-32602,"message":"Unknown model ID: x"}}'
    )

    with pytest.raises(AcpError, match="Unknown model ID: x"):
        reply_result(reply)


@pytest.mark.parametrize("line", ["not json", "[1, 2]", "42"], ids=["text", "array", "number"])
def test_a_line_that_is_not_a_json_object_is_a_protocol_error(line: str) -> None:
    with pytest.raises(AcpError):
        parse_message(line)
