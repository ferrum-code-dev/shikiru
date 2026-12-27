"""Pydantic settings models for every core configuration key."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from shikiru.agents.contracts import Rung, parse_rung
from shikiru.errors import ConfigError

ComplexityName = Literal["low", "normal", "high"]
LEVEL_ORDER: Final[tuple[ComplexityName, ...]] = ("low", "normal", "high")
MERGE_INTEGRATION = "merge"
SQUASH_INTEGRATION = "squash"
PULL_REQUEST_INTEGRATION = "pr"
IntegrationStrategy = Literal["merge", "squash", "pr"]
CHANGES_REQUESTED_FEEDBACK: Final = "changes_requested"
ANY_COMMENT_FEEDBACK: Final = "any_comment"
PullRequestFeedbackScope = Literal["changes_requested", "any_comment"]
LayoutSplitAxis = Literal["h", "v"]
DOCKER_SCOPE_ALL = "all"
DockerScope = Literal["project", "all"]
PaneName = Literal["system", "leader", "implementer", "shell"]
GIT_DEFAULT_REMOTE = "origin"
MAX_MOTION_REFRESH_HZ = 4
MAX_UNAVAILABLE_RETRIES = 20
MAX_RETRY_DELAY_SECONDS = timedelta.max.days * 86_400 + timedelta.max.seconds
MAX_TIMELINE_PAGE_SIZE = 49
MAX_TIMELINE_SIGNAL_SCAN_ROWS = 1024
MAX_USAGE_PCT = 100
MAX_PR_CHECK_ATTEMPTS = 20


class ConfigModel(BaseModel):
    """Base for every settings model: unknown keys are rejected, values are immutable."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ProjectConfig(ConfigModel):
    """`[project]`."""

    name: str
    trackers: list[str]


class RepoConfig(ConfigModel):
    """`[repo]`: the project's single git repository, rooted at the project root."""

    base: str | None = None
    caches: list[str] = Field(default_factory=list)
    remote: str = GIT_DEFAULT_REMOTE


class SessionSettings(ConfigModel):
    """`[sessions]`: limits for host-to-host session queries."""

    ssh_timeout_seconds: float = Field(gt=0)


class CliSettings(ConfigModel):
    """`[cli]`: limits for command-line waits."""

    wait_timeout_seconds: float = Field(gt=0)


class ResourcesConfig(ConfigModel):
    """`[orchestration.resources]`."""

    max_cpu_pct: int
    min_free_ram_gb: float
    sample_seconds: float = Field(gt=0)
    cpu_window_seconds: float = Field(gt=0)


class TimeoutsConfig(ConfigModel):
    """`[orchestration.timeouts]`, all values in seconds."""

    stall: int
    tool: int
    max_quota_wait: int
    integration_wait: int
    pr_wait: int
    helper: int
    cache_copy: int = Field(gt=0)
    git_command: int = Field(gt=0)


class FaultsConfig(ConfigModel):
    """`[orchestration.faults]`: how the engine retries a failed tick, in seconds and counts."""

    backoff_initial_seconds: float = Field(gt=0)
    backoff_max_seconds: float = Field(gt=0)
    unexpected_fault_limit: int = Field(gt=0)
    stop_notify_seconds: float = Field(gt=0)
    repeat_notify_seconds: float = Field(gt=0)


class RetriesConfig(ConfigModel):
    """`[orchestration.retries]`: bounded retries for unavailable agent providers."""

    unavailable_initial_seconds: float = Field(
        gt=0, le=MAX_RETRY_DELAY_SECONDS, allow_inf_nan=False
    )
    unavailable_multiplier: float = Field(gt=1, allow_inf_nan=False)
    unavailable_max_seconds: float = Field(gt=0, le=MAX_RETRY_DELAY_SECONDS, allow_inf_nan=False)
    unavailable_max_retries: int = Field(ge=0, le=MAX_UNAVAILABLE_RETRIES)

    @model_validator(mode="after")
    def cap_is_at_least_initial_delay(self) -> RetriesConfig:
        if self.unavailable_max_seconds < self.unavailable_initial_seconds:
            message = "unavailable_max_seconds must be at least unavailable_initial_seconds"
            raise ValueError(message)
        return self


class NetworkConfig(ConfigModel):
    """`[orchestration.network]`: bounds of the remote calls pull request mode makes."""

    fetch_timeout_seconds: float = Field(gt=0)
    poll_attempts: int = Field(gt=0)
    pr_poll_seconds: float = Field(gt=0)
    pr_close_attempts: int = Field(gt=0)


class QuotaRefreshConfig(ConfigModel):
    """`[orchestration.quota_refresh]`: how often a persisted quota block is revalidated."""

    interval_seconds: float = Field(gt=0)
    timeout_seconds: float = Field(gt=0)


class OrchestrationConfig(ConfigModel):
    """`[orchestration]`."""

    max_parallel: int
    max_iterations: int
    pr_check_max_attempts: int = Field(gt=0, le=MAX_PR_CHECK_ATTEMPTS)
    pr_rerun_runnerless: bool
    integration: IntegrationStrategy
    pr_feedback: PullRequestFeedbackScope
    pr_auto_merge: bool
    push_interval_seconds: int = Field(ge=0)
    remote_recheck_seconds: int = Field(gt=0)
    poll_seconds: int
    shutdown_seconds: float = Field(gt=0)
    report_grace_seconds: float = Field(ge=0)
    dispatch_budget_seconds: float = Field(gt=0)
    engine_start_seconds: float = Field(gt=0)
    resources: ResourcesConfig
    timeouts: TimeoutsConfig
    faults: FaultsConfig
    retries: RetriesConfig
    quota_refresh: QuotaRefreshConfig
    network: NetworkConfig


class EscalationConfig(ConfigModel):
    """`[escalation]`: how much of the work done before an escalation its packet digests."""

    tried_lines: int = Field(gt=0)


class AgentConfig(ConfigModel):
    """`[agents.<name>]`. `options` is validated by that plugin's factory, not here."""

    options: dict[str, Any] = Field(default_factory=dict)


def _rung_from_short_form(value: object) -> object:
    if not isinstance(value, str):
        return value
    try:
        return parse_rung(value)
    except ConfigError as error:
        raise ValueError(str(error)) from error


ConfiguredRung = Annotated[Rung, BeforeValidator(_rung_from_short_form)]


class ComplexityLadder(ConfigModel):
    """One `[roles.implementer.complexity.<name>]` table."""

    ladder: list[ConfiguredRung]


class RoleConfig(ConfigModel):
    """A role's base ladder: `[roles.leader]` and `[roles.helper]`."""

    ladder: list[ConfiguredRung]


class ImplementerLevelsConfig(ConfigModel):
    """`[roles.implementer.levels]`: required non-empty pools for `low`, `normal` and `high`."""

    low: list[ConfiguredRung] = Field(min_length=1)
    normal: list[ConfiguredRung] = Field(min_length=1)
    high: list[ConfiguredRung] = Field(min_length=1)

    def rungs_for(self, level: ComplexityName) -> list[Rung]:
        """Return the configured rungs of `level` in preference order."""
        return list(getattr(self, level))

    def all_rungs(self) -> list[Rung]:
        """Return every configured rung across `low`, `normal` and `high` in level order."""
        return [*self.low, *self.normal, *self.high]


class ImplementerConfig(ConfigModel):
    """`[roles.implementer]`: named levels, or a legacy base ladder with complexity overrides."""

    ladder: list[ConfiguredRung] = Field(default_factory=list)
    levels: ImplementerLevelsConfig | None = None
    escalate_after: int
    complexity: dict[ComplexityName, ComplexityLadder] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _ladder_required_without_levels(self) -> ImplementerConfig:
        if self.levels is None and not self.ladder:
            message = "roles.implementer.ladder must be non-empty when levels is not configured"
            raise ValueError(message)
        return self

    @property
    def uses_levels(self) -> bool:
        """Whether named implementer levels are configured."""
        return self.levels is not None

    def level_rungs(self, level: ComplexityName) -> list[Rung]:
        """Return the rungs of `level` when `levels` is configured."""
        if self.levels is None:
            message = "roles.implementer.levels is not configured"
            raise ValueError(message)
        return self.levels.rungs_for(level)

    def candidate_rungs(self, level: ComplexityName) -> list[Rung]:
        """Return the rungs of `level` followed by every higher level, never a lower one."""
        if self.levels is None:
            message = "roles.implementer.levels is not configured"
            raise ValueError(message)
        start = LEVEL_ORDER.index(level)
        rungs: list[Rung] = []
        for candidate_level in LEVEL_ORDER[start:]:
            rungs.extend(self.levels.rungs_for(candidate_level))
        return rungs

    def ladder_for(self, complexity: ComplexityName) -> list[Rung]:
        """Resolve the ladder for `complexity`, using `levels` when configured."""
        if self.levels is not None:
            return self.candidate_rungs(complexity)
        override = self.complexity.get(complexity)
        return override.ladder if override is not None else list(self.ladder or ())


class RolesConfig(ConfigModel):
    """`[roles]`."""

    leader: RoleConfig
    implementer: ImplementerConfig
    helper: RoleConfig


class PaneLeaf(ConfigModel):
    """A dashboard layout leaf naming the pane it holds."""

    pane: PaneName
    size: int | None = None


class LayoutSplit(ConfigModel):
    """A dashboard layout split holding nested panes or further splits."""

    split: LayoutSplitAxis
    panes: list[LayoutNode]


LayoutNode = LayoutSplit | PaneLeaf


class TitlesConfig(ConfigModel):
    """`[dashboard.titles]` (field templates and context thresholds)."""

    window: str
    leader: str
    implementer: str
    system: str
    shell: str
    context_warn_pct: int = Field(gt=0, le=MAX_USAGE_PCT)
    context_alert_pct: int = Field(gt=0, le=MAX_USAGE_PCT)

    @model_validator(mode="after")
    def _context_warn_below_alert(self) -> TitlesConfig:
        if self.context_warn_pct >= self.context_alert_pct:
            message = (
                "dashboard.titles.context_warn_pct must be below dashboard.titles.context_alert_pct"
            )
            raise ValueError(message)
        return self


class GaugesConfig(ConfigModel):
    """`[dashboard.gauges]`: subscription-limit gauge thresholds."""

    quota_warn_pct: int = Field(gt=0, le=MAX_USAGE_PCT)
    quota_alert_pct: int = Field(gt=0, le=MAX_USAGE_PCT)

    @model_validator(mode="after")
    def _quota_warn_below_alert(self) -> GaugesConfig:
        if self.quota_warn_pct >= self.quota_alert_pct:
            message = (
                "dashboard.gauges.quota_warn_pct must be below dashboard.gauges.quota_alert_pct"
            )
            raise ValueError(message)
        return self


class DashboardMotionConfig(ConfigModel):
    """Motion cadence and presentation timings for the dashboard."""

    refresh_hz: int = Field(gt=0, le=MAX_MOTION_REFRESH_HZ)
    stream_active_seconds: float | None = Field(
        default=None,
        gt=0,
        description=(
            "Deprecated compatibility setting; signal freshness no longer controls live motion."
        ),
    )
    stamp_flash_milliseconds: int = Field(gt=0)
    escalation_pulse_hz: int = Field(gt=0)
    task_event_limit: int = Field(gt=0)
    merge_event_limit: int = Field(gt=0)


class DashboardConfig(ConfigModel):
    """`[dashboard]`."""

    widgets: list[str]
    layout: LayoutSplit
    titles: TitlesConfig
    gauges: GaugesConfig
    animations: bool
    motion: DashboardMotionConfig
    docker_refresh_seconds: float = Field(gt=0)
    docker_timeout_seconds: float = Field(gt=0)
    docker_scope: DockerScope
    disk_refresh_seconds: float = Field(gt=0)
    disk_size_refresh_seconds: float = Field(gt=0)
    disk_warn_free_pct: int = Field(gt=0, le=MAX_USAGE_PCT)
    disk_alert_free_pct: int = Field(gt=0, le=MAX_USAGE_PCT)
    repo_status_cache_seconds: float = Field(gt=0)
    task_work_cache_seconds: float = Field(gt=0)
    agent_limits_cache_seconds: float = Field(gt=0)
    timeline_page_size: int = Field(gt=0, le=MAX_TIMELINE_PAGE_SIZE)
    timeline_scan_rows: int = Field(gt=0, le=MAX_TIMELINE_SIGNAL_SCAN_ROWS)
    timeline_refresh_seconds: float = Field(gt=0)
    recent_task_limit: int = Field(gt=0)
    recent_task_window: int = Field(gt=0)
    last_words_chars: int = Field(gt=0)
    now_max_lines: int = Field(gt=0)
    now_compact_lines: int = Field(gt=0)
    results_commits: int = Field(gt=0)
    action_confirmation_seconds: float = Field(gt=0)

    @model_validator(mode="after")
    def _recent_limit_covers_window(self) -> DashboardConfig:
        if self.recent_task_limit < self.recent_task_window:
            message = "dashboard.recent_task_limit must be at least dashboard.recent_task_window"
            raise ValueError(message)
        return self

    @model_validator(mode="after")
    def _disk_alert_below_warn(self) -> DashboardConfig:
        if self.disk_alert_free_pct >= self.disk_warn_free_pct:
            message = "dashboard.disk_alert_free_pct must be below dashboard.disk_warn_free_pct"
            raise ValueError(message)
        return self


class NotifyConfig(ConfigModel):
    """`[notify]`: the hook and the seconds it may run before it is killed."""

    command: str
    timeout_seconds: float = Field(gt=0)


class DoctorConfig(ConfigModel):
    """`[doctor]`: `doctor --probe` limits."""

    probe_timeout: float
    probe_stream_tail_lines: int


class LoggingConfig(ConfigModel):
    """`[logging]`: engine log rotation."""

    engine_log_max_bytes: int = Field(gt=0)
    engine_log_backups: int = Field(ge=0)


class RetentionConfig(ConfigModel):
    """`[retention]`: how long finished history is kept."""

    interval_seconds: float = Field(gt=0)
    finished_task_days: float = Field(gt=0)
    event_days: float = Field(gt=0)
    command_days: float = Field(gt=0)


class Settings(ConfigModel):
    """The full merged and validated Shikiru configuration."""

    project: ProjectConfig
    repo: RepoConfig = Field(default_factory=RepoConfig)
    sessions: SessionSettings
    cli: CliSettings
    orchestration: OrchestrationConfig
    escalation: EscalationConfig
    agents: dict[str, AgentConfig] = Field(default_factory=dict)
    roles: RolesConfig
    dashboard: DashboardConfig
    notify: NotifyConfig
    doctor: DoctorConfig
    logging: LoggingConfig
    retention: RetentionConfig

    def ladder_rungs(self) -> list[Rung]:
        """Return every active configured rung across leader, implementer and helper."""
        implementer = self.roles.implementer
        if implementer.levels is not None:
            return [
                *self.roles.leader.ladder,
                *implementer.levels.all_rungs(),
                *self.roles.helper.ladder,
            ]
        rungs = [*self.roles.leader.ladder, *(implementer.ladder or ())]
        for override in implementer.complexity.values():
            rungs.extend(override.ladder)
        rungs.extend(self.roles.helper.ladder)
        return rungs

    def ladder_models(self, agent: str) -> tuple[str, ...]:
        """Return the distinct models the configured ladders select for `agent`."""
        return tuple(sorted({rung.model for rung in self.ladder_rungs() if rung.agent == agent}))

    @model_validator(mode="after")
    def _every_ladder_agent_has_a_table(self) -> Settings:
        wanted = {rung.agent for rung in self.ladder_rungs()}
        missing = sorted(wanted - self.agents.keys())
        if missing:
            names = ", ".join(missing)
            message = f"no [agents.<name>] table for: {names}"
            raise ValueError(message)
        return self

    @model_validator(mode="after")
    def _helper_ladder_is_nonempty(self) -> Settings:
        if not self.roles.helper.ladder:
            message = "roles.helper.ladder must contain at least one rung"
            raise ValueError(message)
        return self
