"""A fake `agy` executable on `PATH`, configured per test through environment variables."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from shikiru.plugins.agents.agy.options import AGY_COMMAND

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pytest

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "agents" / "agy"
LOGGED_IN_VERSION = (_FIXTURES / "agy_version.txt").read_text(encoding="utf-8")
LOGGED_IN_STATUS = (_FIXTURES / "login_status.txt").read_text(encoding="utf-8")
LOGGED_OUT_STDOUT = "Not signed in. Run `agy login` to sign in.\n"
MODELS_TEXT = (_FIXTURES / "models.txt").read_text(encoding="utf-8")
_EXECUTABLE_MODE = 0o755
_VERSION_ENV = "FAKE_AGY_VERSION"
_LOGIN_EXIT_ENV = "FAKE_AGY_LOGIN_EXIT"
_LOGIN_STDOUT_ENV = "FAKE_AGY_LOGIN_STDOUT"
_MODELS_TEXT_ENV = "FAKE_AGY_MODELS_TEXT"
_MODELS_EXIT_ENV = "FAKE_AGY_MODELS_EXIT"
_USAGE_STDOUT_ENV = "FAKE_AGY_USAGE_STDOUT"
_USAGE_EXIT_ENV = "FAKE_AGY_USAGE_EXIT"
_STREAM_ENV = "FAKE_AGY_STREAM"
_STREAM_EXIT_ENV = "FAKE_AGY_STREAM_EXIT"
_STREAM_SCRIPT_ENV = "FAKE_AGY_STREAM_SCRIPT"
_ACP_MODE_ENV = "FAKE_AGY_ACP_MODE"
_ACP_SIZE_ENV = "FAKE_AGY_ACP_SIZE"
_GEMINI_HOME_ENV = "GEMINI_HOME"
_DEFAULT_ACP_SIZE = 1_000_000
ARGV_LOG_ENV = "FAKE_AGY_ARGV_LOG"
HOLD_SECONDS_ENV = "FAKE_AGY_HOLD_SECONDS"
ENGINE_MODE_ENV = "FAKE_AGY_ENGINE_MODE"
ENGINE_HOLD_FIRST_ROLE_ENV = "FAKE_AGY_ENGINE_HOLD_FIRST_ROLE"
ENGINE_SESSION_IDS_ENV = "FAKE_AGY_ENGINE_SESSION_IDS"
_FAKE_AGY = """
import json
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

def log_record(record):
    path = os.environ.get("FAKE_AGY_ARGV_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as log:
            log.write(json.dumps(record) + "\\n")

role = os.environ.get("SHIKIRU_ROLE")
turn_name = None
if os.environ.get("SHIKIRU_RUN_DIR") and role:
    current_turn = Path(os.environ["SHIKIRU_RUN_DIR"]) / role / "current_turn"
    if current_turn.exists():
        turn_name = current_turn.resolve().name

def stop(signum, frame):
    argv = sys.argv[1:]
    kind = "headless" if "--output-format" in argv else "interactive"
    log_record(
        {
            "event": "terminated",
            "role": role,
            "turn": turn_name,
            "kind": kind,
            "signal": signum,
        }
    )
    raise SystemExit(128 + signum)

if os.environ.get("FAKE_AGY_ENGINE_MODE"):
    signal.signal(signal.SIGTERM, stop)

def emit(record):
    sys.stdout.write(json.dumps(record) + "\\n")
    sys.stdout.flush()

def next_stream():
    script = os.environ.get("FAKE_AGY_STREAM_SCRIPT")
    if not script:
        return os.environ["FAKE_AGY_STREAM"], int(os.environ["FAKE_AGY_STREAM_EXIT"])
    counter = Path(script + ".count")
    index = int(counter.read_text()) if counter.exists() else 0
    counter.write_text(str(index + 1))
    entries = json.loads(Path(script).read_text(encoding="utf-8"))
    entry = entries[min(index, len(entries) - 1)]
    return entry["stream"], entry["exit"]

def engine_turn(argv):
    run_dir = Path(os.environ["SHIKIRU_RUN_DIR"])
    role = os.environ["SHIKIRU_ROLE"]
    turn_dir = (run_dir / role / "current_turn").resolve()
    session_id = json.loads(os.environ["FAKE_AGY_ENGINE_SESSION_IDS"])[role]
    requested_session = argv[argv.index("--conversation") + 1] if "--conversation" in argv else None
    if requested_session is not None:
        session_id = requested_session
    emit({"event": "init", "conversation_id": session_id, "init": {"model": "gemini-4-hydrogen"}})
    count_path = run_dir / (".fake-agy-count-" + role)
    count = int(count_path.read_text() if count_path.exists() else "0")
    count_path.write_text(str(count + 1))
    if role == os.environ.get("FAKE_AGY_ENGINE_HOLD_FIRST_ROLE") and count == 0:
        signal.pause()
    kind = (turn_dir / "report.kind").read_text().strip()
    if kind == "triage":
        report = {
            "title": "Exercise resumed review",
            "mode": "implement",
            "complexity": "normal",
            "acceptance_criteria": ["Complete the task"],
            "references": [],
        }
    elif kind == "implementation":
        report = {
            "status": "completed",
            "summary": "Implemented",
            "commits": [],
            "tests": [],
            "trackers_updated": True,
        }
    elif kind == "verdict":
        report = {
            "decision": "accept",
            "summary": "Reviewed",
            "commit_subject": "fix: exercise resumed review",
        }
    else:
        raise SystemExit("unexpected report kind: " + kind)
    draft = turn_dir / "report.draft.json"
    draft.write_text(json.dumps(report))
    command = "shikiru report --file " + str(draft)
    emit(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "ACTIVE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"parameters": {"CommandLine": command}},
            },
        }
    )
    result = subprocess.run(
        [sys.executable, "-P", "-m", "shikiru", "report", "--file", str(draft)],
        cwd=os.getcwd(),
        capture_output=True,
        text=True,
    )
    emit(
        {
            "event": "step_update",
            "step_update": {
                "step_index": 1,
                "state": "DONE",
                "step_type": "tool",
                "tool_name": "run_command",
                "tool_info": {"output": result.stdout + result.stderr},
            },
        }
    )
    if result.returncode:
        raise SystemExit(result.returncode)
    signal.pause()

def write_message(message):
    sys.stdout.write(json.dumps(message) + "\\n")
    sys.stdout.flush()

def notify(session_id, update):
    params = {"sessionId": session_id, "update": update}
    write_message({"jsonrpc": "2.0", "method": "session/update", "params": params})

def create_session_files(home, session_id):
    (home / "conversations").mkdir(parents=True, exist_ok=True)
    (home / "conversations" / (session_id + ".db")).write_text("", encoding="utf-8")
    (home / "brain" / session_id / "scratch").mkdir(parents=True, exist_ok=True)

def acp_event(event, **fields):
    log_record({"argv": ["acp", event], "event": event, **fields})

def run_acp():
    mode = os.environ.get("FAKE_AGY_ACP_MODE", "ok")
    size = int(os.environ.get("FAKE_AGY_ACP_SIZE", "1000000"))
    home = Path(os.environ["GEMINI_HOME"])
    session_id = str(uuid.uuid4())
    acp_event("started", pid=os.getpid())
    while True:
        line = sys.stdin.readline()
        if not line:
            return
        request = json.loads(line)
        method = request["method"]
        if method == "initialize":
            write_message({"jsonrpc": "2.0", "id": request["id"], "result": {"protocolVersion": 1}})
        elif method == "session/new":
            create_session_files(home, session_id)
            result = {"sessionId": session_id}
            write_message({"jsonrpc": "2.0", "id": request["id"], "result": result})
        elif method == "session/set_model":
            model_id = request["params"]["modelId"]
            acp_event("set-model", modelId=model_id)
            if mode == "hang":
                signal.pause()
            if mode == "reject_model":
                refusal = {"code": -32602, "message": "Unknown model ID: " + model_id}
                write_message({"jsonrpc": "2.0", "id": request["id"], "error": refusal})
            else:
                write_message({"jsonrpc": "2.0", "id": request["id"], "result": {}})
            notify(session_id, {"sessionUpdate": "config_option_update", "configOptions": []})
            notify(session_id, {"sessionUpdate": "usage_update", "used": 0, "size": size})

argv = sys.argv[1:]
headless = "--output-format" in argv and "stream-json" in argv
if os.environ.get("FAKE_AGY_ARGV_LOG"):
    log_record(
        {
            "argv": argv,
            "compact": os.environ.get("AGY_CLI_AUTO_COMPACT_OVERRIDE"),
            "role": role,
            "turn": turn_name,
            "kind": "headless" if headless else "interactive",
        }
    )
if argv == ["--version"]:
    sys.stdout.write(os.environ["FAKE_AGY_VERSION"])
    sys.exit(0)
if argv == ["login", "--status"]:
    sys.stdout.write(os.environ["FAKE_AGY_LOGIN_STDOUT"])
    sys.exit(int(os.environ["FAKE_AGY_LOGIN_EXIT"]))
if argv == ["models"]:
    sys.stdout.write(os.environ["FAKE_AGY_MODELS_TEXT"])
    sys.exit(int(os.environ["FAKE_AGY_MODELS_EXIT"]))
if argv == ["usage", "--json"]:
    sys.stdout.write(os.environ["FAKE_AGY_USAGE_STDOUT"])
    sys.exit(int(os.environ["FAKE_AGY_USAGE_EXIT"]))
if argv == ["acp"]:
    run_acp()
    sys.exit(0)
if "--output-format" in argv and "stream-json" in argv:
    if os.environ.get("FAKE_AGY_ENGINE_MODE"):
        engine_turn(argv)
    stream, stream_exit = next_stream()
    sys.stdout.write(stream)
    sys.stdout.flush()
    if os.environ.get("FAKE_AGY_HOLD_SECONDS"):
        import time

        time.sleep(float(os.environ["FAKE_AGY_HOLD_SECONDS"]))
    sys.exit(stream_exit)
if os.environ.get("FAKE_AGY_ENGINE_MODE"):
    signal.pause()
sys.exit(2)
"""


def install_fake_agy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    logged_in: bool = True,
    models_text: str | None = None,
) -> None:
    """Put a fake `agy` first on `PATH` that reports a login state and a model list."""
    fake_bin = tmp_path / "fake-agy-bin"
    fake_bin.mkdir()
    executable = fake_bin / AGY_COMMAND
    executable.write_text(f"#!{sys.executable}\n{_FAKE_AGY}", encoding="utf-8")
    executable.chmod(_EXECUTABLE_MODE)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv(_VERSION_ENV, LOGGED_IN_VERSION)
    monkeypatch.setenv(_LOGIN_EXIT_ENV, "0" if logged_in else "1")
    monkeypatch.setenv(_LOGIN_STDOUT_ENV, LOGGED_IN_STATUS if logged_in else LOGGED_OUT_STDOUT)
    monkeypatch.setenv(_MODELS_TEXT_ENV, MODELS_TEXT if models_text is None else models_text)
    monkeypatch.setenv(_MODELS_EXIT_ENV, "0")
    monkeypatch.setenv(_STREAM_ENV, "")
    monkeypatch.setenv(_STREAM_EXIT_ENV, "0")
    monkeypatch.setenv(_GEMINI_HOME_ENV, str(tmp_path / "agy-home"))
    install_fake_acp(monkeypatch)
    install_fake_usage(monkeypatch, stdout="", exit_code=1)


def install_fake_acp(
    monkeypatch: pytest.MonkeyPatch, *, mode: str = "ok", size: int = _DEFAULT_ACP_SIZE
) -> None:
    """Make `agy acp` report `size` as the window; `mode` is `ok`, `reject_model` or `hang`."""
    monkeypatch.setenv(_ACP_MODE_ENV, mode)
    monkeypatch.setenv(_ACP_SIZE_ENV, str(size))


def install_fake_usage(monkeypatch: pytest.MonkeyPatch, *, stdout: str, exit_code: int = 0) -> None:
    """Make `agy usage --json` print `stdout` and exit with `exit_code`."""
    monkeypatch.setenv(_USAGE_STDOUT_ENV, stdout)
    monkeypatch.setenv(_USAGE_EXIT_ENV, str(exit_code))


def record_invocations(monkeypatch: pytest.MonkeyPatch, log: Path) -> None:
    """Append each fake `agy` invocation's argv and compaction override to `log` as JSON lines."""
    monkeypatch.setenv(ARGV_LOG_ENV, str(log))


def install_fake_engine_agy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    log: Path,
    hold_first_role: str,
    session_ids: dict[str, str],
) -> None:
    """Install the fake CLI that writes real reports and holds turns for engine handoffs."""
    install_fake_agy(tmp_path, monkeypatch)
    record_invocations(monkeypatch, log)
    monkeypatch.setenv(ENGINE_MODE_ENV, "1")
    monkeypatch.setenv(ENGINE_HOLD_FIRST_ROLE_ENV, hold_first_role)
    monkeypatch.setenv(ENGINE_SESSION_IDS_ENV, json.dumps(session_ids))


def install_fake_stream(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stream: str,
    exit_code: int = 0,
) -> None:
    """Make the fake `agy` stream-json turns print `stream` and exit with `exit_code`."""
    monkeypatch.setenv(_STREAM_ENV, stream)
    monkeypatch.setenv(_STREAM_EXIT_ENV, str(exit_code))


def install_scripted_streams(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, responses: Sequence[tuple[str, int]]
) -> None:
    """Make successive fake `agy` stream-json processes print `responses` in order.

    Each process takes the next `(stream, exit_code)` pair; the last pair repeats once the list
    is used up.
    """
    script = tmp_path / "fake-agy-streams.json"
    entries = [{"stream": stream, "exit": exit_code} for stream, exit_code in responses]
    script.write_text(json.dumps(entries), encoding="utf-8")
    monkeypatch.setenv(_STREAM_SCRIPT_ENV, str(script))


def hold_stream_open(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Keep each fake `agy` stream-json process running for `seconds` after its stream prints."""
    monkeypatch.setenv(HOLD_SECONDS_ENV, str(seconds))


def remove_agy_from_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop every `PATH` entry that provides a real `agy`, leaving the other tools reachable."""
    entries = os.environ["PATH"].split(os.pathsep)
    kept = [entry for entry in entries if not (Path(entry) / AGY_COMMAND).exists()]
    monkeypatch.setenv("PATH", os.pathsep.join(kept))
    assert shutil.which(AGY_COMMAND) is None
