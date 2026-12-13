import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

from fake_agent.script import AcceptStep
from fake_agent.scripted import build_context, submit_scripted_report

_SESSION_ID_FLAG = "--session-id"
_RESUME_FLAG = "--resume"
_PROMPT_FLAG = "-p"
_IMPLEMENTER_ROLE = "implementer"
_STOPPED_TURN_ENV = "SHIKIRU_TEST_CLAUDE_STOPPED_TURN"
_PID_FILE_ENV = "SHIKIRU_TEST_CLAUDE_PID_FILE"
_SESSION_KEY = "session_id"
_LEADER_RESULT = {
    "type": "result",
    "subtype": "success",
    "stop_reason": "end_turn",
    "terminal_reason": "completed",
    "result": "Verification accepted.",
}


def emit(record: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def _session_id() -> str:
    arguments = sys.argv
    session_flag = _SESSION_ID_FLAG if _SESSION_ID_FLAG in arguments else _RESUME_FLAG
    return arguments[arguments.index(session_flag) + 1]


def _prompt() -> str:
    arguments = sys.argv
    return arguments[arguments.index(_PROMPT_FLAG) + 1]


def _submit_report(prompt: str, session_id: str) -> None:
    os.environ["SHIKIRU_FAKE_SESSION_ID"] = session_id
    asyncio.run(submit_scripted_report(build_context(os.environ, Path.cwd()), AcceptStep(), prompt))


def _implementer(prompt: str, session_id: str) -> None:
    records = [
        json.loads(line)
        for line in Path(os.environ[_STOPPED_TURN_ENV]).read_text(encoding="utf-8").splitlines()
    ]
    for record in records[:-1]:
        if _SESSION_KEY in record:
            record[_SESSION_KEY] = session_id
        emit(record)
    _submit_report(prompt, session_id)
    emit(records[-1])
    signal.pause()


def _leader(prompt: str, session_id: str) -> None:
    report_id = "leader-report-redacted"
    emit({"type": "system", "subtype": "init", "session_id": session_id})
    emit(
        {
            "type": "assistant",
            "message": {"content": [{"type": "text", "text": "Verification is complete."}]},
        }
    )
    emit(
        {
            "type": "assistant",
            "message": {
                "content": [
                    {
                        "type": "tool_use",
                        "id": report_id,
                        "name": "shikiru report",
                        "input": {"file": "[redacted report]"},
                    }
                ]
            },
        }
    )
    _submit_report(prompt, session_id)
    emit(_LEADER_RESULT)


def main() -> None:
    Path(os.environ[_PID_FILE_ENV]).write_text(str(os.getpid()), encoding="utf-8")
    prompt = _prompt()
    session_id = _session_id()
    if os.environ["SHIKIRU_ROLE"] == _IMPLEMENTER_ROLE:
        _implementer(prompt, session_id)
    else:
        _leader(prompt, session_id)


if __name__ == "__main__":
    main()
