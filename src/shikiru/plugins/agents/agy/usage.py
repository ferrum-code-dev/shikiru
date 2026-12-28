"""Reads the model-group quota windows that `agy usage --json` reports."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ValidationError

from shikiru.agents.contracts import (
    PERCENT,
    QUOTA_WINDOW_FIVE_HOUR,
    QUOTA_WINDOW_SEVEN_DAY,
    QuotaWindow,
)
from shikiru.errors import ShikiruError
from shikiru.plugins.agents.agy.quota import GROUP_SCOPES

if TYPE_CHECKING:
    from collections.abc import Sequence

_SUCCESS_STATUS = "SUCCESS"
_UNUSABLE_REPORT = "agy usage reported no usable model group limits"
_DUPLICATE_WINDOW = "agy usage reported more than one window named {name!r}"
_AGY_WEEKLY_WINDOW = "weekly"
_WINDOW_NAMES = {_AGY_WEEKLY_WINDOW: QUOTA_WINDOW_SEVEN_DAY}


class _Bucket(BaseModel):
    window: str
    remaining_fraction: float
    reset_time: datetime | None = None


class _Group(BaseModel):
    name: str
    buckets: list[_Bucket]


class _Data(BaseModel):
    groups: list[_Group]


class _Command(BaseModel):
    data: _Data


class _Report(BaseModel):
    status: str
    command: _Command


def parse_usage_windows(output: str, observed_at: datetime) -> tuple[QuotaWindow, ...]:
    """Return one window per group bucket, named by its group and window, from `agy usage` JSON.

    A group with a bucket whose remaining fraction is outside 0-1 is rejected whole, keeping
    the windows of the other groups. Raises `ShikiruError` when the report is not a successful
    one with usable buckets, so a failed command or a sign-in without model groups never yields
    a made-up reading.
    """
    try:
        report = _Report.model_validate_json(output)
    except ValidationError as error:
        raise ShikiruError(_UNUSABLE_REPORT) from error
    if report.status != _SUCCESS_STATUS:
        raise ShikiruError(_UNUSABLE_REPORT)
    windows = tuple(
        _window(group.name, bucket, observed_at)
        for group in report.command.data.groups
        if _fractions_are_usable(group.buckets)
        for bucket in _five_hour_first(group.buckets)
    )
    _reject_unusable(windows)
    return windows


def _fractions_are_usable(buckets: Sequence[_Bucket]) -> bool:
    return all(0 <= bucket.remaining_fraction <= 1 for bucket in buckets)


def _five_hour_first(buckets: Sequence[_Bucket]) -> list[_Bucket]:
    return sorted(buckets, key=lambda bucket: bucket.window != QUOTA_WINDOW_FIVE_HOUR)


def _window(group: str, bucket: _Bucket, observed_at: datetime) -> QuotaWindow:
    return QuotaWindow(
        name=f"{group} {_WINDOW_NAMES.get(bucket.window, bucket.window)}",
        used_pct=PERCENT * (1 - bucket.remaining_fraction),
        resets_at=bucket.reset_time,
        observed_at=observed_at,
        scope=GROUP_SCOPES.get(group),
    )


def _reject_unusable(windows: Sequence[QuotaWindow]) -> None:
    if not windows:
        raise ShikiruError(_UNUSABLE_REPORT)
    names = [window.name for window in windows]
    for name in names:
        if names.count(name) > 1:
            raise ShikiruError(_DUPLICATE_WINDOW.format(name=name))
