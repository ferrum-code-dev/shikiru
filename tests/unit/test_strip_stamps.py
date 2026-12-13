from __future__ import annotations

import pytest

from shikiru.domain.steps import Step
from shikiru.domain.tasks import Hold, Mode, Role, Status
from shikiru.operator.strip_views import task_strip_data
from shikiru.ui.strip import StampKind, StripStamp
from tests.support.factories import make_settings, make_task


@pytest.mark.parametrize(
    ("holds", "stamp"),
    [
        pytest.param((), None, id="no-hold"),
        pytest.param((Hold.PAUSED,), StripStamp(StampKind.PAUSED), id="paused"),
        pytest.param(
            (Hold.INTERVENTION,), StripStamp(StampKind.OPERATOR), id="operator-intervention"
        ),
        pytest.param(
            (Hold.PAUSED, Hold.INTERVENTION),
            StripStamp(StampKind.PAUSED),
            id="paused-takes-precedence",
        ),
    ],
)
def test_a_held_task_is_stamped_on_its_strip_by_its_hold(
    holds: tuple[Hold, ...], stamp: StripStamp | None
) -> None:
    task = make_task(
        status=Status.RUNNING,
        mode=Mode.IMPLEMENT,
        step=Step.IMPLEMENT,
        holds=frozenset(holds),
    )

    data = task_strip_data(task, make_settings(), Role.IMPLEMENTER)

    assert data.stamp == stamp
