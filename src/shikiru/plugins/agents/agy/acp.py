"""Antigravity CLI Agent Client Protocol messages, as used to read a model's context window."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from shikiru.errors import ShikiruError
from shikiru.plugins.agents.agy.options import AGY_COMMAND

if TYPE_CHECKING:
    from pathlib import Path

ACP_SUBCOMMAND = "acp"
ACP_ARGV = (AGY_COMMAND, ACP_SUBCOMMAND)
JSON_RPC_VERSION = "2.0"
PROTOCOL_VERSION = 1
INITIALIZE_ID = 1
NEW_SESSION_ID = 2
SET_MODEL_ID = 3
INITIALIZE_METHOD = "initialize"
NEW_SESSION_METHOD = "session/new"
SET_MODEL_METHOD = "session/set_model"
SESSION_UPDATE_METHOD = "session/update"
USAGE_UPDATE = "usage_update"
_JSON_RPC_KEY = "jsonrpc"
_ID_KEY = "id"
_METHOD_KEY = "method"
_PARAMS_KEY = "params"
_UPDATE_KEY = "update"
_SESSION_UPDATE_KEY = "sessionUpdate"
_SIZE_KEY = "size"
_RESULT_KEY = "result"
_ERROR_KEY = "error"
_ERROR_MESSAGE_KEY = "message"
_SESSION_ID_KEY = "sessionId"
_MODEL_ID_KEY = "modelId"
_CWD_KEY = "cwd"
_MCP_SERVERS_KEY = "mcpServers"
_CLIENT_CAPABILITIES_KEY = "clientCapabilities"
_PROTOCOL_VERSION_KEY = "protocolVersion"
_COMPACT_SEPARATORS = (",", ":")
_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9-]+")
_MALFORMED_MESSAGE = "Antigravity CLI emitted a malformed protocol message"
_MALFORMED_USAGE_MESSAGE = "Antigravity CLI reported a usage update without a window size"
_NO_SESSION_MESSAGE = "Antigravity CLI created a session without a usable id"
_REFUSED_MESSAGE = "Antigravity CLI refused the request"


class AcpError(ShikiruError):
    """An `agy acp` exchange did not yield the reply or update it needed."""


def encode(message: Mapping[str, Any]) -> str:
    """Return `message` as one compact JSON line, without its line ending."""
    return json.dumps(message, separators=_COMPACT_SEPARATORS)


def initialize_request() -> dict[str, Any]:
    """Return the `initialize` request that opens the protocol."""
    return {
        _JSON_RPC_KEY: JSON_RPC_VERSION,
        _ID_KEY: INITIALIZE_ID,
        _METHOD_KEY: INITIALIZE_METHOD,
        _PARAMS_KEY: {_PROTOCOL_VERSION_KEY: PROTOCOL_VERSION, _CLIENT_CAPABILITIES_KEY: {}},
    }


def new_session_request(cwd: Path) -> dict[str, Any]:
    """Return the `session/new` request that creates a session in `cwd` without MCP servers."""
    return {
        _JSON_RPC_KEY: JSON_RPC_VERSION,
        _ID_KEY: NEW_SESSION_ID,
        _METHOD_KEY: NEW_SESSION_METHOD,
        _PARAMS_KEY: {_CWD_KEY: str(cwd), _MCP_SERVERS_KEY: []},
    }


def set_model_request(session_id: str, model_id: str) -> dict[str, Any]:
    """Return the `session/set_model` request that switches `session_id` to `model_id`."""
    return {
        _JSON_RPC_KEY: JSON_RPC_VERSION,
        _ID_KEY: SET_MODEL_ID,
        _METHOD_KEY: SET_MODEL_METHOD,
        _PARAMS_KEY: {_SESSION_ID_KEY: session_id, _MODEL_ID_KEY: model_id},
    }


def parse_message(line: str) -> Mapping[str, Any]:
    """Return the JSON object one protocol line carries, raising `AcpError` when it is not one."""
    try:
        decoded = json.loads(line)
    except json.JSONDecodeError as error:
        raise AcpError(_MALFORMED_MESSAGE) from error
    if not isinstance(decoded, Mapping):
        raise AcpError(_MALFORMED_MESSAGE)
    return cast("Mapping[str, Any]", decoded)


def answers(message: Mapping[str, Any], request_id: int) -> bool:
    """Return whether `message` is the reply to the request `request_id`."""
    return message.get(_ID_KEY) == request_id


def reply_result(message: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return a reply's result, raising `AcpError` with the agent's message when it refused."""
    error = message.get(_ERROR_KEY)
    if error is not None:
        raise AcpError(_error_text(error))
    result = message.get(_RESULT_KEY)
    if not isinstance(result, Mapping):
        raise AcpError(_MALFORMED_MESSAGE)
    return cast("Mapping[str, Any]", result)


def session_id_of(result: Mapping[str, Any]) -> str:
    """Return the session id a `session/new` result names, which must be a plain identifier."""
    session_id = result.get(_SESSION_ID_KEY)
    if not isinstance(session_id, str) or _SESSION_ID_PATTERN.fullmatch(session_id) is None:
        raise AcpError(_NO_SESSION_MESSAGE)
    return session_id


def usage_size(message: Mapping[str, Any]) -> int | None:
    """Return the window size of a `usage_update` notification, or `None` for any other message."""
    if message.get(_METHOD_KEY) != SESSION_UPDATE_METHOD:
        return None
    update = _mapping_field(_mapping_field(message, _PARAMS_KEY), _UPDATE_KEY)
    if update is None or update.get(_SESSION_UPDATE_KEY) != USAGE_UPDATE:
        return None
    size = update.get(_SIZE_KEY)
    if type(size) is not int or size <= 0:
        raise AcpError(_MALFORMED_USAGE_MESSAGE)
    return size


def _mapping_field(container: Mapping[str, Any] | None, key: str) -> Mapping[str, Any] | None:
    if container is None:
        return None
    value = container.get(key)
    return cast("Mapping[str, Any]", value) if isinstance(value, Mapping) else None


def _error_text(error: object) -> str:
    if isinstance(error, Mapping):
        message = cast("Mapping[str, Any]", error).get(_ERROR_MESSAGE_KEY)
        if isinstance(message, str) and message:
            return message
    return _REFUSED_MESSAGE
