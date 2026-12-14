from __future__ import annotations

import json

import pytest

from shikiru.cli.json_error import (
    SESSION_UNAVAILABLE_KIND,
    has_json,
    parse_remote_diagnostics,
    remote_error_payloads,
)


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["--json", "ls"], True),
        (["ls", "--json"], True),
        (["submit", "--", "--json"], False),
        (["ls"], False),
    ],
)
def test_has_json_sees_the_flag_only_before_the_argument_terminator(
    arguments: list[str], expected: bool
) -> None:
    assert has_json(arguments) is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (json.dumps([{"error": "session_unavailable"}]), [{"error": "session_unavailable"}]),
        (json.dumps({"error": "session_unavailable"}), [{"error": "session_unavailable"}]),
        ("remote diagnostic text", None),
        (json.dumps(5), None),
        (json.dumps([1]), None),
    ],
)
def test_remote_diagnostics_are_parsed_only_when_they_are_json_objects(
    raw: str, expected: list[dict[str, object]] | None
) -> None:
    assert parse_remote_diagnostics(raw) == expected


def test_remote_text_from_an_older_host_becomes_one_session_failure_tagged_with_the_host() -> None:
    payloads = remote_error_payloads("✕ Project state is unavailable\n", "buildbox")

    assert payloads == [
        {
            "error": SESSION_UNAVAILABLE_KIND,
            "message": "✕ Project state is unavailable",
            "exit_code": 1,
            "hints": [],
            "remote_host": "buildbox",
        }
    ]
