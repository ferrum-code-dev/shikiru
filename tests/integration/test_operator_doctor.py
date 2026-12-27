from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fake_agent.turn_cli import CRASH_STDERR
from rich.console import Console

from shikiru.agents.registry import AgentRegistry
from shikiru.cli.render import doctor_renderable
from shikiru.domain.caches import CacheEntryEffect
from shikiru.operator.doctor import (
    Doctor,
    DoctorCheck,
    DoctorReport,
    IneffectiveCacheSuggestion,
    LegacyImplementerLadderSuggestion,
    MissingCacheSuggestion,
)
from shikiru.operator.plugin_checks import PluginChecks
from shikiru.operator.probe import AgentProbe
from shikiru.paths import state_db_path
from shikiru.process import SubprocessRunner
from shikiru.store.database import Database
from shikiru.workspace.caches import CACHE_COW_UNSUPPORTED_WARNING, CacheCloner
from shikiru.workspace.git import Git
from tests.support.clock import LONG_AGO, FakeClock
from tests.support.git_repo import CACHE_COPY_TIMEOUT, GIT_COMMAND_TIMEOUT
from tests.support.schema import KNOWN_SCHEMA_VERSION, set_user_version, user_version
from tests.support.waiting import LONG_WAIT_SECONDS, MEDIUM_WAIT_SECONDS

if TYPE_CHECKING:
    from collections.abc import Sequence

pytestmark = pytest.mark.asyncio

SHORT_DIRECTORY_PREFIX = "s"

FAKE_CONFIG = """
[project]
name = "doctor-project"

[agents.fake]

[roles.leader]
ladder = [{agent = "fake", model = "default"}]

[roles.implementer]
escalate_after = 2
ladder = [{agent = "fake", model = "default"}]

[roles.helper]
ladder = [{agent = "fake", model = "default"}]
"""

_LEGACY_LADDER_SUGGESTION = LegacyImplementerLadderSuggestion(
    keys=["roles.implementer.ladder"], ignored=False, uses_levels=False
)


async def _project(tmp_path: Path, config: str = FAKE_CONFIG) -> Path:
    await _git_init(tmp_path)
    return _write_config(tmp_path, config)


async def _git_init(root: Path) -> None:
    await SubprocessRunner().run(
        ["git", "init", "-q"], timeout=MEDIUM_WAIT_SECONDS, cwd=root, check=True
    )


def _write_config(root: Path, config: str = FAKE_CONFIG) -> Path:
    config_dir = root / ".shikiru"
    config_dir.mkdir()
    (config_dir / "config.toml").write_text(config)
    return root


async def _cli(root: Path, *args: str, **extra_environment: str) -> tuple[int, str, str]:
    environment = dict(os.environ, NO_COLOR="1", **extra_environment)
    environment["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{environment['PATH']}"
    result = await SubprocessRunner().run(
        [sys.executable, "-m", "shikiru", "--project", str(root), *args],
        timeout=LONG_WAIT_SECONDS,
        cwd=root,
        env=environment,
    )
    return result.returncode, result.stdout, result.stderr


async def test_doctor_reports_core_and_configured_plugin_checks(tmp_path: Path) -> None:
    root = await _project(tmp_path)

    code, stdout, stderr = await _cli(root, "--json", "doctor")
    human_code, human_stdout, human_stderr = await _cli(root, "doctor")

    assert stderr == ""
    report = json.loads(stdout)
    checks = {check["name"]: check for check in report["checks"]}
    assert {
        "tmux",
        "git",
        "repository",
        "config",
        "db",
        "cow",
        "plugin:fake",
        "plugin:fake:binary",
        "plugins",
    } <= checks.keys()
    for name in (
        "tmux",
        "git",
        "repository",
        "config",
        "db",
        "plugin:fake:binary",
        "plugin:fake",
        "plugins",
    ):
        assert checks[name]["ok"] is True
        assert checks[name]["detail"]
    assert checks["cow"]["detail"]
    assert report["ok"] is True
    assert all(check["ok"] for check in checks.values())
    assert code == 0
    assert not state_db_path(root).exists()
    assert human_code == 0
    assert human_stderr == ""
    human_text = "".join(human_stdout.split())
    for check in checks.values():
        if check["name"] in {"plugin:fake", "plugins"}:
            continue
        assert "".join(str(check["detail"]).split()) in human_text


async def test_doctor_reports_invalid_model_and_effort_once_in_human_output(
    tmp_path: Path,
) -> None:
    config = """
[project]
name = "doctor-project"

[agents.fake]

[roles.leader]
ladder = [{agent = "fake", model = "strong", effort = "extreme"}]

[roles.implementer]
escalate_after = 2
ladder = [{agent = "fake", model = "defualt", effort = "high"}]

[roles.helper]
ladder = [{agent = "fake", model = "strong", effort = "high"}]
"""
    root = await _project(tmp_path, config)

    code, stdout, stderr = await _cli(root, "--json", "doctor")
    human_code, human_stdout, human_stderr = await _cli(root, "doctor")

    report = json.loads(stdout)
    checks = {check["name"]: check for check in report["checks"]}
    choice_check = checks["plugin:fake:model_choices"]
    assert code == 1
    assert stderr == ""
    assert report["ok"] is False
    assert choice_check["ok"] is False
    assert "defualt" in choice_check["detail"]
    assert "default" in choice_check["detail"]
    assert "extreme" in choice_check["detail"]
    assert checks["plugin:fake"]["ok"] is False
    assert human_code == 1
    assert human_stderr == ""
    compact_human = "".join(human_stdout.split())
    assert "".join(choice_check["detail"].split()) in compact_human
    assert human_stdout.count("defualt") == 1
    assert human_stdout.count("extreme") == 1


async def test_doctor_keeps_existing_choices_usable_when_catalog_discovery_is_unavailable(
    tmp_path: Path,
) -> None:
    config = FAKE_CONFIG.replace(
        "[agents.fake]",
        '[agents.fake.options]\nmodel_catalog_error = "discovery failed"',
    )
    root = await _project(tmp_path, config)

    code, stdout, stderr = await _cli(root, "--json", "doctor")

    report = json.loads(stdout)
    checks = {check["name"]: check for check in report["checks"]}
    catalog_check = checks["plugin:fake:model_choices"]
    assert code == 0
    assert stderr == ""
    assert report["ok"] is True
    assert catalog_check["ok"] is True
    assert "catalog unavailable" in catalog_check["detail"]
    assert "discovery failed" in catalog_check["detail"]
    assert "unsupported model" not in catalog_check["detail"]


_GPT_6_LUNA_CATALOG = json.dumps(
    {
        "models": [
            {
                "slug": "gpt-6-luna",
                "context_window": 200_000,
                "visibility": "list",
                "supported_in_api": True,
                "supported_reasoning_levels": [{"effort": "low"}],
            }
        ]
    }
)


_CODEX_CAPTURE_NAME = "codex-invocations.txt"


def _debug_model_invocations(tmp_path: Path) -> int:
    capture = tmp_path / _CODEX_CAPTURE_NAME
    return capture.read_text(encoding="utf-8").splitlines().count("debug models")


def _fake_codex_environment(tmp_path: Path, catalog: str) -> dict[str, str]:
    executable_directory = tmp_path / "bin"
    executable_directory.mkdir()
    executable = executable_directory / "codex"
    executable.write_text(
        "\n".join(
            (
                f"#!{sys.executable}",
                "import os, sys",
                "args = sys.argv[1:]",
                "capture = os.environ['SHIKIRU_TEST_CODEX_CAPTURE']",
                "with open(capture, 'a', encoding='utf-8') as log:",
                "    log.write(' '.join(args) + '\\n')",
                "if args == ['--version']:",
                "    print('codex-cli 0.163.0')",
                "elif args == ['login', 'status']:",
                "    print('Logged in')",
                "elif args == ['debug', 'models']:",
                "    print(os.environ['SHIKIRU_TEST_CODEX_CATALOG'])",
                "elif args and args[0] == 'sandbox':",
                "    position = args.index('--') + 1",
                "    os.execvpe(args[position], args[position:], os.environ)",
                "else:",
                "    raise SystemExit(2)",
            )
        ),
        encoding="utf-8",
    )
    executable.chmod(0o755)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    capture = tmp_path / _CODEX_CAPTURE_NAME

    return {
        "PATH": f"{executable_directory}{os.pathsep}{os.environ['PATH']}",
        "CODEX_HOME": str(codex_home),
        "SHIKIRU_TEST_CODEX_CATALOG": catalog,
        "SHIKIRU_TEST_CODEX_CAPTURE": str(capture),
    }


async def test_doctor_reports_one_actionable_invalid_codex_model_failure(
    tmp_path: Path,
) -> None:
    config = """
[project]
name = "doctor-project"

[agents.codex]

[roles.leader]
ladder = [{agent = "codex", model = "GPT-6-Luna"}]

[roles.implementer]
escalate_after = 2
ladder = [{agent = "codex", model = "GPT-6-Luna"}]

[roles.helper]
ladder = [{agent = "codex", model = "GPT-6-Luna"}]
"""
    root = await _project(tmp_path, config)
    env = _fake_codex_environment(tmp_path, _GPT_6_LUNA_CATALOG)
    code, stdout, stderr = await _cli(root, "--json", "doctor", **env)
    human_code, human_stdout, human_stderr = await _cli(root, "doctor", **env)

    report = json.loads(stdout)
    checks = {check["name"]: check for check in report["checks"]}
    choices = checks["plugin:codex:model_choices"]
    assert code == 1
    assert stderr == ""
    assert report["ok"] is False
    assert choices["ok"] is False
    assert "unsupported model 'GPT-6-Luna'" in choices["detail"]
    assert "use 'gpt-6-luna'" in choices["detail"]
    assert "plugin:codex:context_window" not in checks
    assert human_code == 1
    assert human_stderr == ""
    assert human_stdout.count("GPT-6-Luna") == 1
    assert human_stdout.count("use 'gpt-6-luna'") == 1
    assert "context window" not in human_stdout
    assert "compaction" not in human_stdout
    assert _debug_model_invocations(tmp_path) == 2


async def test_doctor_rejects_codex_runtime_default_as_an_undeclared_model(
    tmp_path: Path,
) -> None:
    config = """
[project]
name = "doctor-project"

[agents.codex]

[roles.leader]
ladder = [{agent = "codex", model = "default"}]

[roles.implementer]
escalate_after = 2
ladder = [{agent = "codex", model = "default"}]

[roles.helper]
ladder = [{agent = "codex", model = "default"}]
"""
    root = await _project(tmp_path, config)
    env = _fake_codex_environment(tmp_path, _GPT_6_LUNA_CATALOG)

    code, stdout, stderr = await _cli(root, "--json", "doctor", **env)

    report = json.loads(stdout)
    checks = {check["name"]: check for check in report["checks"]}
    choices = checks["plugin:codex:model_choices"]
    assert code == 1
    assert stderr == ""
    assert report["ok"] is False
    assert choices["ok"] is False
    assert "unsupported model 'default'" in choices["detail"]
    assert "does not declare a runtime default" in choices["detail"]


FAKE_VERSION_SCRIPT = """#!/bin/sh
if [ "$1" = "{flag}" ]; then echo "{output}"; exit 0; fi
exec {real} "$@"
"""


def _tool_reporting(directory: Path, tool: str, flag: str, output: str) -> Path:
    real = shutil.which(tool)
    assert real is not None
    script = directory / tool
    script.write_text(FAKE_VERSION_SCRIPT.format(flag=flag, output=output, real=real))
    script.chmod(0o755)
    return directory


@pytest.mark.parametrize(
    ("tool", "flag", "output"),
    [
        ("tmux", "-V", "tmux 3.4"),
        ("git", "--version", "git version 2.44.0"),
    ],
)
async def test_doctor_fails_a_tool_older_than_the_documented_floor(
    tmp_path: Path, tool: str, flag: str, output: str
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    root = await _project(project)
    shims = tmp_path / "shims"
    shims.mkdir()
    _tool_reporting(shims, tool, flag, output)

    code, stdout, _ = await _cli(
        root, "--json", "doctor", PATH=f"{shims}{os.pathsep}{os.environ['PATH']}"
    )

    check = {check["name"]: check for check in json.loads(stdout)["checks"]}[tool]
    assert check["ok"] is False
    assert code != 0
    assert output in check["detail"]


def _sockets_in(directory: Path) -> list[Path]:
    return [path for path in directory.rglob("*") if path.is_socket()]


async def test_doctor_leaves_no_tmux_socket_behind(tmp_path: Path) -> None:
    root = await _project(tmp_path)
    with tempfile.TemporaryDirectory(prefix=SHORT_DIRECTORY_PREFIX) as sockets:
        code, _, _ = await _cli(root, "doctor", TMUX_TMPDIR=sockets)

        assert code == 0
        assert await asyncio.to_thread(_sockets_in, Path(sockets)) == []


async def test_doctor_fails_a_project_root_inside_a_repository(tmp_path: Path) -> None:
    await _git_init(tmp_path)
    nested = tmp_path / "nested"
    nested.mkdir()
    root = _write_config(nested)

    code, stdout, _ = await _cli(root, "--json", "doctor")

    checks = {check["name"]: check for check in json.loads(stdout)["checks"]}
    assert checks["repository"]["ok"] is False
    assert str(root) in checks["repository"]["detail"]
    assert code != 0


async def test_doctor_fails_a_database_whose_schema_is_newer_than_the_code(tmp_path: Path) -> None:
    root = await _project(tmp_path)
    database_path = state_db_path(root)
    Database(database_path).connect_and_migrate().close()
    newer_version = Database(database_path).health() + 1
    connection = Database(database_path).connect_and_migrate()
    try:
        connection.execute(f"PRAGMA user_version = {newer_version}")
    finally:
        connection.close()

    code, stdout, _ = await _cli(root, "--json", "doctor")

    checks = {check["name"]: check for check in json.loads(stdout)["checks"]}
    assert checks["db"]["ok"] is False
    assert f"version {newer_version}" in checks["db"]["detail"]
    assert code != 0


async def test_doctor_fails_an_older_database_and_leaves_it_unmigrated(tmp_path: Path) -> None:
    root = await _project(tmp_path)
    database_path = state_db_path(root)
    Database(database_path).connect().close()
    set_user_version(database_path, KNOWN_SCHEMA_VERSION - 1)

    code, stdout, _ = await _cli(root, "--json", "doctor")

    checks = {check["name"]: check for check in json.loads(stdout)["checks"]}
    assert checks["db"]["ok"] is False
    assert "shikiru restart" in checks["db"]["detail"]
    assert user_version(database_path) == KNOWN_SCHEMA_VERSION - 1
    assert code != 0


async def test_doctor_names_invalid_configuration_and_keeps_diagnostics_json_safe(
    tmp_path: Path,
) -> None:
    project = tmp_path / "[literal]"
    project.mkdir()
    root = await _project(project, '[project\nname = "broken"\n')

    code, stdout, stderr = await _cli(root, "--json", "doctor")
    human_code, human_stdout, human_stderr = await _cli(root, "doctor")

    assert code == 1
    assert stderr == ""
    report = json.loads(stdout)
    config_checks = [check for check in report["checks"] if check["name"] == "config"]
    assert len(config_checks) == 1
    assert config_checks[0]["ok"] is False
    assert report["ok"] is False
    assert "broken" not in stdout
    assert human_code == 1
    assert human_stderr == ""
    human_text = "".join(human_stdout.split())
    config_detail = config_checks[0]["detail"]
    assert "".join(str(config_detail).split()) in human_text
    assert "[literal]" in human_text


async def test_doctor_keeps_unsupported_cow_as_a_passing_degraded_check(
    tmp_path: Path,
) -> None:
    root = await _project(tmp_path)
    runner = SubprocessRunner()
    clock = FakeClock(LONG_AGO)
    doctor = Doctor(
        root,
        cache_cloner=CacheCloner(runner, cow_args=None, copy_timeout=CACHE_COPY_TIMEOUT),
        git=Git(runner, command_timeout=GIT_COMMAND_TIMEOUT),
        runner=runner,
        clock=clock,
        plugin_checks=PluginChecks(AgentRegistry(), runner, clock),
        probe=AgentProbe(AgentRegistry(), runner, clock),
    )

    report = await doctor.run()

    checks = {check.name: check for check in report.checks}
    assert report.ok is True
    assert checks["cow"].ok is True


MULTI_RUNG_CONFIG = """
[project]
name = "doctor-project"

[agents.fake]

[roles.leader]
ladder = [{agent = "fake", model = "default"}]

[roles.implementer]
escalate_after = 2
ladder = [{agent = "fake", model = "default"}, {agent = "fake", model = "strong", effort = "high"}]

[roles.implementer.complexity.high]
ladder = [{agent = "fake", model = "strong", effort = "high"}]

[roles.helper]
ladder = [{agent = "fake", model = "smoke", effort = "low"}]
"""
MULTI_RUNG_PROBES = ["probe:fake:default", "probe:fake:strong:high", "probe:fake:smoke:low"]


def _probe_checks(stdout: str) -> dict[str, dict[str, object]]:
    checks = json.loads(stdout)["checks"]
    return {check["name"]: check for check in checks if check["name"].startswith("probe:")}


async def test_doctor_probe_passes_when_each_ladder_agent_submits_a_valid_report(
    tmp_path: Path,
) -> None:
    root = await _project(tmp_path)

    code, stdout, _ = await _cli(root, "--json", "doctor", "--probe")

    assert code == 0
    assert _probe_checks(stdout)["probe:fake:default"]["ok"] is True


async def test_doctor_probe_runs_one_turn_per_distinct_ladder_rung(tmp_path: Path) -> None:
    root = await _project(tmp_path, MULTI_RUNG_CONFIG)

    code, stdout, _ = await _cli(root, "--json", "doctor", "--probe")

    probes = [check for check in json.loads(stdout)["checks"] if check["name"].startswith("probe:")]
    assert code == 0
    assert [probe["name"] for probe in probes] == MULTI_RUNG_PROBES
    assert all(probe["ok"] for probe in probes)


async def test_doctor_probe_names_the_failing_rung(tmp_path: Path) -> None:
    root = await _project(tmp_path, MULTI_RUNG_CONFIG)

    code, stdout, _ = await _cli(
        root,
        "--json",
        "doctor",
        "--probe",
        SHIKIRU_FAKE_SCRIPT='[{"kind": "accept"}, {"kind": "crash"}]',
    )

    probes = _probe_checks(stdout)
    assert code == 1
    assert {name for name, probe in probes.items() if not probe["ok"]} == {"probe:fake:strong:high"}
    assert CRASH_STDERR in str(probes["probe:fake:strong:high"]["detail"])


async def test_doctor_probe_failure_shows_the_stream_tail_and_stderr(tmp_path: Path) -> None:
    root = await _project(tmp_path)
    human_project = tmp_path / "human"
    human_project.mkdir()
    human_root = await _project(human_project)

    code, stdout, _ = await _cli(
        root, "--json", "doctor", "--probe", SHIKIRU_FAKE_SCRIPT='[{"kind": "crash"}]'
    )
    human_code, human_stdout, human_stderr = await _cli(
        human_root, "doctor", "--probe", SHIKIRU_FAKE_SCRIPT='[{"kind": "crash"}]'
    )

    probe = _probe_checks(stdout)["probe:fake:default"]
    assert code == 1
    assert probe["ok"] is False
    assert '"event":"session_started"' in str(probe["detail"])
    assert CRASH_STDERR in str(probe["detail"])
    assert human_code == 1
    assert human_stderr == ""
    human_text = "".join(human_stdout.split())
    assert '"event":"session_started"' in human_text
    assert "".join(CRASH_STDERR.split()) in human_text


PLAIN_COPY_ARGS = ("cp",)


def _with_caches(caches: Sequence[str]) -> str:
    return f"{FAKE_CONFIG}\n[repo]\ncaches = {json.dumps(list(caches))}\n"


def _rewrite_config(root: Path, config: str) -> None:
    (root / ".shikiru" / "config.toml").write_text(config)


def _git_ignore(root: Path, *patterns: str) -> None:
    (root / ".gitignore").write_text("\n".join(patterns) + "\n")


def _directory_with_file(root: Path, name: str) -> None:
    (root / name).mkdir()
    (root / name / "artifact").write_text("cached")


async def _suggestion_report(
    root: Path, *, cow_args: tuple[str, ...] | None = PLAIN_COPY_ARGS
) -> DoctorReport:
    runner = SubprocessRunner()
    clock = FakeClock(LONG_AGO)
    doctor = Doctor(
        root,
        cache_cloner=CacheCloner(runner, cow_args=cow_args, copy_timeout=CACHE_COPY_TIMEOUT),
        git=Git(runner, command_timeout=GIT_COMMAND_TIMEOUT),
        runner=runner,
        clock=clock,
        plugin_checks=PluginChecks(AgentRegistry(), runner, clock),
        probe=AgentProbe(AgentRegistry(), runner, clock),
    )
    return await doctor.run()


def _rendered(report: DoctorReport) -> list[str]:
    buffer = io.StringIO()
    console = Console(file=buffer, width=100, color_system=None, force_terminal=False)
    console.print(doctor_renderable(report, width=100))
    return buffer.getvalue().splitlines()


@pytest.mark.parametrize(
    ("folder", "path_kind", "configured", "suggested"),
    [
        (".mypy_cache", "ignored_directory", False, True),
        (".ruff_cache", "ignored_directory", False, True),
        (".tox", "ignored_directory", False, True),
        (".next", "ignored_directory", False, True),
        (".nuxt", "ignored_directory", False, True),
        (".dart_tool", "ignored_directory", False, True),
        ("vendor", "ignored_directory", False, True),
        ("node_modules", "ignored_directory", False, True),
        (".mypy_cache", "directory", False, False),
        (".next", "ignored_directory", True, False),
        ("build", "ignored_directory", False, False),
        ("vendor", "ignored_file", False, False),
    ],
)
async def test_doctor_suggests_only_unconfigured_git_ignored_cache_folders(
    tmp_path: Path, folder: str, path_kind: str, configured: bool, suggested: bool
) -> None:
    await _git_init(tmp_path)
    is_ignored = path_kind != "directory"
    is_directory = path_kind != "ignored_file"
    if is_ignored:
        pattern = f"{folder}/" if is_directory else folder
        _git_ignore(tmp_path, pattern)
    path = tmp_path / folder
    if is_directory:
        _directory_with_file(tmp_path, folder)
    else:
        path.write_text("cached")
    _write_config(tmp_path, _with_caches([folder] if configured else []))

    report = await _suggestion_report(tmp_path)

    missing = [
        suggestion
        for suggestion in report.suggestions
        if isinstance(suggestion, MissingCacheSuggestion)
    ]
    assert bool(missing) is suggested
    if suggested:
        assert missing == [MissingCacheSuggestion(paths=[folder])]
    assert report.ok is True
    assert _rendered(report)[-1].startswith("✔ Doctor passed")


async def test_doctor_suggests_nothing_when_every_detected_cache_is_configured(
    tmp_path: Path,
) -> None:
    await _git_init(tmp_path)
    _git_ignore(tmp_path, "node_modules/")
    _directory_with_file(tmp_path, "node_modules")
    _write_config(tmp_path, _with_caches(["node_modules"]))

    report = await _suggestion_report(tmp_path)

    assert report.suggestions == [_LEGACY_LADDER_SUGGESTION]
    assert "Detected cache not in config" not in "\n".join(_rendered(report))


@pytest.mark.parametrize(
    "configured",
    [
        pytest.param(["node_modules/"], id="trailing-slash"),
        pytest.param(["node_*"], id="glob"),
    ],
)
async def test_doctor_does_not_suggest_a_cache_that_a_configured_pattern_already_copies(
    tmp_path: Path, configured: list[str]
) -> None:
    await _git_init(tmp_path)
    _git_ignore(tmp_path, "node_modules/")
    _directory_with_file(tmp_path, "node_modules")
    _write_config(tmp_path, _with_caches(configured))

    report = await _suggestion_report(tmp_path)

    assert not [s for s in report.suggestions if isinstance(s, MissingCacheSuggestion)]


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        pytest.param(".next", CacheEntryEffect.MATCHES_NOTHING, id="matches-nothing"),
        pytest.param("dist/", CacheEntryEffect.NOT_GIT_IGNORED, id="not-git-ignored"),
        pytest.param("/elsewhere", CacheEntryEffect.MATCHES_NOTHING, id="not-a-relative-pattern"),
    ],
)
async def test_doctor_flags_a_cache_entry_that_has_no_effect(
    tmp_path: Path, entry: str, reason: CacheEntryEffect
) -> None:
    await _git_init(tmp_path)
    _git_ignore(tmp_path, ".next/")
    _directory_with_file(tmp_path, "dist")
    _write_config(tmp_path, _with_caches([entry]))

    report = await _suggestion_report(tmp_path)

    assert report.suggestions == [
        _LEGACY_LADDER_SUGGESTION,
        IneffectiveCacheSuggestion(entry=entry, reason=reason),
    ]
    assert report.ok is True


async def test_doctor_does_not_flag_a_cache_entry_when_one_match_is_git_ignored(
    tmp_path: Path,
) -> None:
    await _git_init(tmp_path)
    _git_ignore(tmp_path, "build-*/")
    _directory_with_file(tmp_path, "build-cache")
    _directory_with_file(tmp_path, "build-notes")
    _write_config(tmp_path, _with_caches(["build-*"]))

    report = await _suggestion_report(tmp_path)

    assert not [s for s in report.suggestions if isinstance(s, IneffectiveCacheSuggestion)]


async def test_doctor_omits_cache_suggestions_when_copy_on_write_is_unsupported(
    tmp_path: Path,
) -> None:
    await _git_init(tmp_path)
    _git_ignore(tmp_path, "node_modules/", ".next/")
    _directory_with_file(tmp_path, "node_modules")
    _write_config(tmp_path, _with_caches([".next"]))

    report = await _suggestion_report(tmp_path, cow_args=None)

    checks = {check.name: check for check in report.checks}
    assert checks["cow"].detail == CACHE_COW_UNSUPPORTED_WARNING
    assert report.suggestions == [_LEGACY_LADDER_SUGGESTION]
    assert report.ok is True


async def test_doctor_suggestions_leave_checks_status_and_summary_unchanged(
    tmp_path: Path,
) -> None:
    await _git_init(tmp_path)
    _git_ignore(tmp_path, "node_modules/", ".next/")
    _directory_with_file(tmp_path, "node_modules")
    _write_config(tmp_path, _with_caches([".next"]))
    with_suggestions = await _suggestion_report(tmp_path)
    _rewrite_config(tmp_path, _with_caches(["node_modules"]))
    without_suggestions = await _suggestion_report(tmp_path)

    assert with_suggestions.suggestions != []
    assert without_suggestions.suggestions == [_LEGACY_LADDER_SUGGESTION]
    assert [check.name for check in with_suggestions.checks] == [
        check.name for check in without_suggestions.checks
    ]
    assert with_suggestions.ok is without_suggestions.ok is True
    assert _rendered(with_suggestions)[-1] == _rendered(without_suggestions)[-1]


async def test_doctor_cli_json_keeps_ok_and_exit_status_with_suggestions(tmp_path: Path) -> None:
    await _git_init(tmp_path)
    _git_ignore(tmp_path, "node_modules/")
    _directory_with_file(tmp_path, "node_modules")
    _write_config(tmp_path, _with_caches([".next"]))

    code, stdout, stderr = await _cli(tmp_path, "--json", "doctor")

    report = json.loads(stdout)
    assert code == 0
    assert stderr == ""
    assert report["ok"] is True
    assert isinstance(report["suggestions"], list)


async def test_rendered_suggestions_use_distinct_markers_without_color() -> None:
    report = DoctorReport.from_checks(
        [DoctorCheck(name="git", ok=True, detail="Version 2.55.0")],
        [
            MissingCacheSuggestion(paths=["node_modules", ".venv"]),
            IneffectiveCacheSuggestion(entry="dist/", reason=CacheEntryEffect.NOT_GIT_IGNORED),
            IneffectiveCacheSuggestion(entry=".next", reason=CacheEntryEffect.MATCHES_NOTHING),
        ],
    )

    lines = _rendered(report)

    assert "  + Detected cache not in config: node_modules, .venv" in lines
    assert any(line.startswith('  ! Cache entry has no effect: "dist/"') for line in lines)
    assert any(line.startswith('  ! Cache entry has no effect: ".next"') for line in lines)
    assert lines[-1].startswith("✔ Doctor passed")


LEVELS_WITH_LEGACY_CONFIG = """
[project]
name = "doctor-project"

[agents.fake]

[roles.leader]
ladder = [{agent = "fake", model = "default"}]

[roles.implementer]
escalate_after = 2
ladder = [{agent = "fake", model = "default"}]

[roles.implementer.levels]
low = ["fake:default"]
normal = ["fake:default"]
high = ["fake:strong:high"]

[roles.implementer.complexity.high]
ladder = [{agent = "fake", model = "strong", effort = "high"}]

[roles.helper]
ladder = [{agent = "fake", model = "default"}]
"""

LEVELS_ONLY_CONFIG = """
[project]
name = "doctor-project"

[agents.fake]

[roles.leader]
ladder = [{agent = "fake", model = "default"}]

[roles.implementer]
escalate_after = 2

[roles.implementer.levels]
low = ["fake:default"]
normal = ["fake:default"]
high = ["fake:default"]

[roles.helper]
ladder = [{agent = "fake", model = "default"}]
"""


async def test_doctor_warns_legacy_implementer_ladder_is_ignored_when_levels_are_configured(
    tmp_path: Path,
) -> None:
    root = await _project(tmp_path, LEVELS_WITH_LEGACY_CONFIG)

    code, stdout, stderr = await _cli(root, "--json", "doctor")
    human_code, human_stdout, human_stderr = await _cli(root, "doctor")

    report = json.loads(stdout)
    assert code == 0
    assert stderr == ""
    assert report["ok"] is True
    assert [
        suggestion
        for suggestion in report["suggestions"]
        if suggestion["kind"] == "legacy_implementer_ladder"
    ] == [
        {
            "kind": "legacy_implementer_ladder",
            "keys": ["roles.implementer.ladder", "roles.implementer.complexity"],
            "ignored": True,
            "uses_levels": True,
        }
    ]
    assert human_code == 0
    assert human_stderr == ""
    compact_human = "".join(human_stdout.split())
    assert "ignoredbecause" in compact_human
    assert "roles.implementer.levels" in compact_human


async def test_doctor_warns_legacy_implementer_ladder_without_levels(tmp_path: Path) -> None:
    root = await _project(tmp_path)

    report = await _suggestion_report(root)

    assert report.ok is True
    assert _LEGACY_LADDER_SUGGESTION in report.suggestions
    compact_rendered = "".join("\n".join(_rendered(report)).split())
    assert "legacysettings" in compact_rendered
    assert "migratetoroles.implementer.levels" in compact_rendered


async def test_doctor_does_not_warn_for_levels_only_implementer(tmp_path: Path) -> None:
    root = await _project(tmp_path, LEVELS_ONLY_CONFIG)

    report = await _suggestion_report(root)

    assert report.ok is True
    assert not [
        suggestion
        for suggestion in report.suggestions
        if isinstance(suggestion, LegacyImplementerLadderSuggestion)
    ]
