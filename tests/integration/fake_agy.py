"""A fake `agy` executable on `PATH`, configured per test through environment variables."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from shikiru.plugins.agents.agy.options import AGY_COMMAND

if TYPE_CHECKING:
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
_STREAM_ENV = "FAKE_AGY_STREAM"
_STREAM_EXIT_ENV = "FAKE_AGY_STREAM_EXIT"
ARGV_LOG_ENV = "FAKE_AGY_ARGV_LOG"
HOLD_SECONDS_ENV = "FAKE_AGY_HOLD_SECONDS"
_FAKE_AGY = """
import json
import os
import sys

argv = sys.argv[1:]
if os.environ.get("FAKE_AGY_ARGV_LOG"):
    with open(os.environ["FAKE_AGY_ARGV_LOG"], "a", encoding="utf-8") as log:
        record = {"argv": argv, "compact": os.environ.get("AGY_CLI_AUTO_COMPACT_OVERRIDE")}
        log.write(json.dumps(record) + "\\n")
if argv == ["--version"]:
    sys.stdout.write(os.environ["FAKE_AGY_VERSION"])
    sys.exit(0)
if argv == ["login", "--status"]:
    sys.stdout.write(os.environ["FAKE_AGY_LOGIN_STDOUT"])
    sys.exit(int(os.environ["FAKE_AGY_LOGIN_EXIT"]))
if argv == ["models"]:
    sys.stdout.write(os.environ["FAKE_AGY_MODELS_TEXT"])
    sys.exit(int(os.environ["FAKE_AGY_MODELS_EXIT"]))
if "--output-format" in argv and "stream-json" in argv:
    sys.stdout.write(os.environ["FAKE_AGY_STREAM"])
    sys.stdout.flush()
    if os.environ.get("FAKE_AGY_HOLD_SECONDS"):
        import time

        time.sleep(float(os.environ["FAKE_AGY_HOLD_SECONDS"]))
    sys.exit(int(os.environ["FAKE_AGY_STREAM_EXIT"]))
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


def record_invocations(monkeypatch: pytest.MonkeyPatch, log: Path) -> None:
    """Append each fake `agy` invocation's argv and compaction override to `log` as JSON lines."""
    monkeypatch.setenv(ARGV_LOG_ENV, str(log))


def install_fake_stream(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stream: str,
    exit_code: int = 0,
) -> None:
    """Make the fake `agy` stream-json turns print `stream` and exit with `exit_code`."""
    monkeypatch.setenv(_STREAM_ENV, stream)
    monkeypatch.setenv(_STREAM_EXIT_ENV, str(exit_code))


def hold_stream_open(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """Keep each fake `agy` stream-json process running for `seconds` after its stream prints."""
    monkeypatch.setenv(HOLD_SECONDS_ENV, str(seconds))


def remove_agy_from_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop every `PATH` entry that provides a real `agy`, leaving the other tools reachable."""
    entries = os.environ["PATH"].split(os.pathsep)
    kept = [entry for entry in entries if not (Path(entry) / AGY_COMMAND).exists()]
    monkeypatch.setenv("PATH", os.pathsep.join(kept))
    assert shutil.which(AGY_COMMAND) is None
