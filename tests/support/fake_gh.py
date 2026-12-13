"""A fake `gh` for pull request tests; its pull requests are JSON files in a state directory.

A pull request record holds its reviews, its inline discussions (each with its comments in
order) and its conversation comments. GraphQL reads serve them in pages of `PAGE_LIMIT` nodes;
REST posts append the posted comment to the record. A `fail-<operation>` budget file makes that
many calls of the operation fail, as a network blip does.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

URL_PREFIX = "https://github.invalid/shikiru/fake/pull/"
PR_COMMAND = "pr"
API_COMMAND = "api"
_ALLOW_ESCAPE_SEQUENCES = "--allow-escape-sequences"
_ACTIONS_PATH = "/actions/"
_ACTIONS_RUNS_PATH = "/actions/runs/"
_JOB_PATH_INDEX = -2
GRAPHQL_TARGET = "graphql"
POST_METHOD = "POST"
METHOD_FLAG = "--method"
HOST_FLAG = "--hostname"
RAW_FIELD_FLAG = "-f"
TYPED_FIELD_FLAG = "-F"
PULLS_DIR = "pulls"
CALLS_LOG = "calls.jsonl"
HOLD_PREFIX = "hold-"
FAIL_PREFIX = "fail-"
GRAPHQL_BUDGET = "graphql"
POST_BUDGET = "post"
LOST_POST_BUDGET = "lost-post"
CLOSE_ON_GRAPHQL_BUDGET = "close-on-graphql"
AUTO_MERGE_BUDGET = "auto-merge"
LOST_AUTO_MERGE_BUDGET = "lost-auto-merge"
WITHDRAW_BUDGET = "withdraw"
AUTO_MERGE_READ_BUDGET = "view-auto-merge"
STATUS_READ_BUDGET = "view-status"
ACCEPTED_AUTO_MERGE_HOLD = "merge-accepted"
AUTO_FLAG = "--auto"
AUTO_MERGE_REQUEST_FIELD = "autoMergeRequest"
DISABLE_AUTO_FLAG = "--disable-auto"
SQUASH_FLAG = "--squash"
SUBJECT_FLAG = "--subject"
TITLE_FLAG = "--title"
BODY_FLAG = "--body"
MATCH_HEAD_FLAG = "--match-head-commit"
_AUTO_MERGE_REFUSED = "auto-merge is not allowed for this repository"
_AUTO_MERGE_FLAGS = (AUTO_FLAG, DISABLE_AUTO_FLAG, SQUASH_FLAG)
PAGE_LIMIT = 2
FAKE_LOGIN = "shikiru-fake"
FAKE_TIMESTAMP = "2026-01-02T03:04:05Z"
_OPEN = "OPEN"
_PARTIAL_SUFFIX = ".partial"
_REVIEW_COMMENTS_KIND = "pulls"
_CONVERSATION_KIND = "issues"
_OPERATION_NAME = re.compile(r"\bquery (\w+)")
_COMMENTS_ENDPOINT = re.compile(
    r"repos/[^/]+/[^/]+/(?P<kind>pulls|issues)/(?P<number>[0-9]+)/comments"
)
_NETWORK_DOWN = "network unreachable"
_LOST_AFTER_RECORD = "network unreachable after the comment was recorded"
_NO_PULL_REQUEST = "Could not resolve to a PullRequest"
_NO_THREAD = "no review thread opens with the comment being replied to"
_UNSUPPORTED_GRAPHQL = "does not support this GraphQL operation"
_INT32_MAX = 2**31 - 1


class _GhError(Exception):
    """A call the fake answers with a failure, printed to stderr."""


def _unsupported(request: object) -> _GhError:
    return _GhError(f"does not support {request}")


@dataclass(frozen=True)
class _ApiRequest:
    method: str | None
    target: str
    fields: dict[str, Any]

    @classmethod
    def parse(cls, args: list[str]) -> _ApiRequest:
        method: str | None = None
        target = ""
        fields: dict[str, Any] = {}
        words = iter(args[1:])
        for word in words:
            if word == METHOD_FLAG:
                method = next(words)
            elif word == _ALLOW_ESCAPE_SEQUENCES:
                continue
            elif word == HOST_FLAG:
                next(words)
            elif word in (RAW_FIELD_FLAG, TYPED_FIELD_FLAG):
                key, _, value = next(words).partition("=")
                fields[key] = int(value) if word == TYPED_FIELD_FLAG else value
            else:
                target = word
        return cls(method, target, fields)


def write_record(path: Path, record: dict[str, Any]) -> None:
    partial = path.with_name(path.name + _PARTIAL_SUFFIX)
    partial.write_text(json.dumps(record))
    partial.replace(path)


def _hold(state: Path, subcommand: str) -> None:
    hold = state / f"{HOLD_PREFIX}{subcommand}"
    if hold.exists():
        with hold.open() as fifo:
            fifo.read()


def _failing(state: Path, operation: str) -> bool:
    budget = state / f"{FAIL_PREFIX}{operation}"
    remaining = int(budget.read_text()) if budget.exists() else 0
    if remaining > 0:
        budget.write_text(str(remaining - 1))
    return remaining > 0


def _pull_request_path(state: Path, number: str) -> Path:
    return state / PULLS_DIR / f"{number}.json"


def _find_record(state: Path, number: str) -> dict[str, Any] | None:
    path = _pull_request_path(state, number)
    return json.loads(path.read_text()) if path.exists() else None


def _records(state: Path) -> list[tuple[str, dict[str, Any]]]:
    pulls = state / PULLS_DIR
    count = len(list(pulls.glob("*.json")))
    return [
        (f"{URL_PREFIX}{number}", json.loads((pulls / f"{number}.json").read_text()))
        for number in range(1, count + 1)
    ]


def _flag_values(options: list[str]) -> dict[str, str]:
    pairs = iter(options)
    return dict(zip(pairs, pairs, strict=True))


def _create(state: Path, options: list[str]) -> str:
    values = _flag_values(options)
    pulls = state / PULLS_DIR
    number = len(list(pulls.glob("*.json"))) + 1
    branch_ref = Path.cwd() / ".git" / "refs" / "heads" / values["--head"]
    head = (
        branch_ref.read_text().strip()
        if branch_ref.is_file()
        else "head000000000000000000000000000000000001"
    )
    record: dict[str, Any] = {
        "state": _OPEN,
        "mergeCommit": None,
        "mergeable": "MERGEABLE",
        "statusCheckRollup": [],
        "base": values["--base"],
        "head": values["--head"],
        "title": values["--title"],
        "body": values["--body"],
        "headRefOid": head,
        "autoMerge": None,
        "reviews": [],
        "reviewThreads": [],
        "conversationComments": [],
    }
    write_record(_pull_request_path(state, str(number)), record)
    _hold(state, "create")
    return f"{URL_PREFIX}{number}"


def _list(state: Path, options: list[str]) -> str:
    values = _flag_values(options)
    matching = [
        {"url": url}
        for url, record in _records(state)
        if record["head"] == values["--head"]
        and record["base"] == values["--base"]
        and record["state"].lower() == values["--state"]
    ]
    return json.dumps(matching)


def _auto_merge_request_view(auto_merge: dict[str, Any] | None) -> dict[str, Any] | None:
    if auto_merge is None:
        return None
    return {
        "mergeMethod": auto_merge["method"],
        "commitHeadline": auto_merge["subject"],
        "commitBody": auto_merge["body"] or None,
    }


def _view(state: Path, url: str, options: list[str]) -> str:
    fields = options[options.index("--json") + 1].split(",")
    operation = AUTO_MERGE_READ_BUDGET if AUTO_MERGE_REQUEST_FIELD in fields else STATUS_READ_BUDGET
    if _failing(state, operation):
        raise _GhError(_NETWORK_DOWN)
    record = json.loads(_pull_request_path(state, url.removeprefix(URL_PREFIX)).read_text())
    values = {
        field: _auto_merge_request_view(record["autoMerge"])
        if field == AUTO_MERGE_REQUEST_FIELD
        else record[field]
        for field in fields
    }
    return json.dumps(values)


def _close(state: Path, url: str) -> str:
    _hold(state, "close")
    path = _pull_request_path(state, url.removeprefix(URL_PREFIX))
    write_record(path, {**json.loads(path.read_text()), "state": "CLOSED"})
    return ""


def _edit(state: Path, url: str, options: list[str]) -> str:
    path = _pull_request_path(state, url.removeprefix(URL_PREFIX))
    values = _flag_values(options)
    record = json.loads(path.read_text())
    record["body"] = values[BODY_FLAG]
    if TITLE_FLAG in values:
        record["title"] = values[TITLE_FLAG]
    write_record(path, record)
    _hold(state, "edit")
    return ""


def _merge(state: Path, url: str, options: list[str]) -> str:
    path = _pull_request_path(state, url.removeprefix(URL_PREFIX))
    record = json.loads(path.read_text())
    if DISABLE_AUTO_FLAG in options:
        if _failing(state, WITHDRAW_BUDGET):
            raise _GhError(_NETWORK_DOWN)
        record["autoMerge"] = None
    elif AUTO_FLAG in options:
        if _failing(state, AUTO_MERGE_BUDGET):
            raise _GhError(_AUTO_MERGE_REFUSED)
        values = _flag_values([option for option in options if option not in _AUTO_MERGE_FLAGS])
        _hold(state, "merge")
        record["autoMerge"] = {
            "method": "SQUASH",
            "subject": values[SUBJECT_FLAG],
            "body": values[BODY_FLAG],
            "head": values[MATCH_HEAD_FLAG],
        }
        write_record(path, record)
        _hold(state, ACCEPTED_AUTO_MERGE_HOLD)
        if _failing(state, LOST_AUTO_MERGE_BUDGET):
            raise _GhError(_LOST_AFTER_RECORD)
        return ""
    else:
        raise _unsupported(["pr", "merge", *options])
    write_record(path, record)
    return ""


def _connection(nodes: list[dict[str, Any]], cursor: str | None) -> dict[str, Any]:
    start = 0 if cursor is None else int(cursor)
    end = start + PAGE_LIMIT
    return {
        "nodes": nodes[start:end],
        "pageInfo": {"hasNextPage": end < len(nodes), "endCursor": str(end)},
    }


def _thread_payload(thread: dict[str, Any]) -> dict[str, Any]:
    return {**thread, "comments": _connection(thread["comments"], None)}


def _pull_request_data(
    state: Path, fields: dict[str, Any], build: Callable[[dict[str, Any]], dict[str, Any]]
) -> dict[str, Any]:
    record = _find_record(state, str(fields["number"]))
    return {"repository": {"pullRequest": None if record is None else build(record)}}


def _head_data(state: Path, fields: dict[str, Any]) -> dict[str, Any]:
    return _pull_request_data(
        state,
        fields,
        lambda record: {"state": record["state"], "headRefOid": record["headRefOid"]},
    )


def _reviews_data(state: Path, fields: dict[str, Any]) -> dict[str, Any]:
    return _pull_request_data(
        state,
        fields,
        lambda record: {"reviews": _connection(record["reviews"], fields.get("cursor"))},
    )


def _threads_data(state: Path, fields: dict[str, Any]) -> dict[str, Any]:
    return _pull_request_data(
        state,
        fields,
        lambda record: {
            "reviewThreads": _connection(
                [_thread_payload(thread) for thread in record["reviewThreads"]],
                fields.get("cursor"),
            )
        },
    )


def _conversation_data(state: Path, fields: dict[str, Any]) -> dict[str, Any]:
    return _pull_request_data(
        state,
        fields,
        lambda record: {
            "comments": _connection(record["conversationComments"], fields.get("cursor"))
        },
    )


def _find_thread(state: Path, thread_id: str) -> dict[str, Any] | None:
    for _, record in _records(state):
        for thread in record["reviewThreads"]:
            if thread["id"] == thread_id:
                return thread
    return None


def _thread_comments_data(state: Path, fields: dict[str, Any]) -> dict[str, Any]:
    thread = _find_thread(state, fields["threadId"])
    node = (
        None
        if thread is None
        else {"comments": _connection(thread["comments"], fields.get("cursor"))}
    )
    return {"node": node}


_GRAPHQL_OPERATIONS: dict[str, Callable[[Path, dict[str, Any]], dict[str, Any]]] = {
    "PullRequestHead": _head_data,
    "PullRequestReviews": _reviews_data,
    "PullRequestReviewThreads": _threads_data,
    "ReviewThreadComments": _thread_comments_data,
    "PullRequestConversation": _conversation_data,
}


def _close_pull_requests(state: Path) -> None:
    for path in (state / PULLS_DIR).glob("*.json"):
        write_record(path, {**json.loads(path.read_text()), "state": "CLOSED"})


def _graphql(state: Path, fields: dict[str, Any]) -> str:
    if _failing(state, CLOSE_ON_GRAPHQL_BUDGET):
        _close_pull_requests(state)
    name = _OPERATION_NAME.search(fields["query"])
    operation = None if name is None else _GRAPHQL_OPERATIONS.get(name.group(1))
    if operation is None:
        raise _GhError(_UNSUPPORTED_GRAPHQL)
    return json.dumps({"data": operation(state, fields)})


def comment_database_ids(database_id: int) -> dict[str, Any]:
    """The identity fields of a comment as GitHub reports them.

    `databaseId` is a 32-bit field GitHub reports as null beyond its range; `fullDatabaseId`
    is the 64-bit identity, serialised as a decimal string.
    """
    return {
        "databaseId": database_id if database_id <= _INT32_MAX else None,
        "fullDatabaseId": str(database_id),
    }


def _comment_ids(record: dict[str, Any]) -> list[int]:
    threads = [comment for thread in record["reviewThreads"] for comment in thread["comments"]]
    comments = [*threads, *record["conversationComments"]]
    return [int(comment["fullDatabaseId"]) for comment in comments]


def _posted_comment(number: str, record: dict[str, Any], body: str) -> dict[str, Any]:
    database_id = max(_comment_ids(record), default=0) + 1
    return {
        "id": f"IC_fake_{database_id}",
        **comment_database_ids(database_id),
        "url": f"{URL_PREFIX}{number}#comment-{database_id}",
        "body": body,
        "createdAt": FAKE_TIMESTAMP,
        "author": {"login": FAKE_LOGIN},
        "pullRequestReview": None,
    }


def _rest_payload(comment: dict[str, Any]) -> dict[str, Any]:
    return {
        "node_id": comment["id"],
        "id": int(comment["fullDatabaseId"]),
        "html_url": comment["url"],
        "user": {"login": comment["author"]["login"]},
        "created_at": comment["createdAt"],
        "body": comment["body"],
    }


def _thread_opened_by(record: dict[str, Any], database_id: int) -> dict[str, Any]:
    for thread in record["reviewThreads"]:
        if thread["comments"] and int(thread["comments"][0]["fullDatabaseId"]) == database_id:
            return thread
    raise _GhError(_NO_THREAD)


def _post(state: Path, request: _ApiRequest) -> str:
    endpoint = _COMMENTS_ENDPOINT.fullmatch(request.target)
    if endpoint is None:
        raise _unsupported(request.target)
    number = endpoint.group("number")
    record = _find_record(state, number)
    if record is None:
        raise _GhError(_NO_PULL_REQUEST)
    comment = _posted_comment(number, record, request.fields["body"])
    if endpoint.group("kind") == _REVIEW_COMMENTS_KIND:
        _thread_opened_by(record, request.fields["in_reply_to"])["comments"].append(comment)
    else:
        record["conversationComments"].append(comment)
    write_record(_pull_request_path(state, number), record)
    if _failing(state, LOST_POST_BUDGET):
        raise _GhError(_LOST_AFTER_RECORD)
    return json.dumps(_rest_payload(comment))


def _actions(state: Path, request: _ApiRequest) -> str:
    record = _find_record(state, "1")
    if record is None:
        raise _GhError(_NO_PULL_REQUEST)
    path = request.target.split("?", 1)[0]
    if path.endswith("/rerun-failed-jobs"):
        if request.method != POST_METHOD:
            raise _unsupported(request.target)
        if _failing(state, "rerun"):
            raise _GhError(_NETWORK_DOWN)
        record["actions_reruns"] = record.get("actions_reruns", 0) + 1
        write_record(_pull_request_path(state, "1"), record)
        return ""
    if path.endswith("/logs"):
        job = path.split("/")[_JOB_PATH_INDEX]
        return record.get("actions_logs", {}).get(job, "")
    if path.endswith("/jobs"):
        run_id = path.split("/")[_JOB_PATH_INDEX]
        jobs = record.get("actions_jobs_by_run", {}).get(run_id, record.get("actions_jobs", []))
        return json.dumps({"total_count": len(jobs), "jobs": jobs})
    if path.endswith("/runs"):
        runs = record.get("actions_runs", [])
        return json.dumps({"total_count": len(runs), "workflow_runs": runs})
    if _ACTIONS_RUNS_PATH in path:
        run_id = path.rsplit("/", 1)[-1]
        return json.dumps(
            record.get("actions_runs_by_id", {}).get(run_id, record.get("actions_run", {}))
        )
    raise _unsupported(request.target)


def _api(state: Path, request: _ApiRequest) -> str:
    if _ACTIONS_PATH in request.target:
        return _actions(state, request)
    if request.target == GRAPHQL_TARGET:
        if _failing(state, GRAPHQL_BUDGET):
            raise _GhError(_NETWORK_DOWN)
        return _graphql(state, request.fields)
    if request.method == POST_METHOD:
        if _failing(state, POST_BUDGET):
            raise _GhError(_NETWORK_DOWN)
        return _post(state, request)
    raise _unsupported(request.target)


def _serve(state: Path, args: list[str]) -> str:
    if args[:1] == [API_COMMAND]:
        return _api(state, _ApiRequest.parse(args))
    if args[:1] == [PR_COMMAND] and _failing(state, args[1]):
        raise _GhError(_NETWORK_DOWN)
    return _pull_request_command(state, args)


def _pull_request_command(state: Path, args: list[str]) -> str:
    match args:
        case ["pr", "create", *options]:
            return _create(state, options)
        case ["pr", "list", *options]:
            return _list(state, options)
        case ["pr", "view", url, *options]:
            return _view(state, url, options)
        case ["pr", "close", url]:
            return _close(state, url)
        case ["pr", "edit", url, *options]:
            return _edit(state, url, options)
        case ["pr", "merge", url, *options]:
            return _merge(state, url, options)
        case _:
            raise _unsupported(args)


def main(argv: list[str]) -> int:
    """Serve `gh pr create`, `list`, `close URL` and `view URL --json FIELDS`, and the feedback
    GraphQL reads and REST comment posts of `gh api`; reject the rest.

    While the `hold-create` FIFO exists, `pr create` records its pull request and then blocks
    before printing it, as if the engine died between opening and recording it; `hold-close`
    blocks `pr close` before it acts; `hold-merge` blocks an auto-merge request before GitHub
    accepts it and `hold-merge-accepted` blocks it after acceptance. A `fail-<operation>` file
    holding a count makes that many
    calls of the operation fail, as a network blip does: `pr <subcommand>`, `graphql`, `post`
    (before it records anything) or `lost-post` (after it records the comment)."""
    state = Path(argv[0])
    args = argv[1:]
    with (state / CALLS_LOG).open("a") as log:
        log.write(json.dumps(args) + "\n")
    try:
        output = _serve(state, args)
    except _GhError as error:
        sys.stderr.write(f"fake gh: {error}\n")
        return 1
    sys.stdout.write(output + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
