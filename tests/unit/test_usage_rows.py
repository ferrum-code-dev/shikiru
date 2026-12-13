import io
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from rich.console import Console

from shikiru.dashboard.contract import TaskSessionView
from shikiru.dashboard.usage_body import Column, UsageBody, usage_rows
from shikiru.domain.levels import UsageLevel
from shikiru.ui.section import BOLD_STEEL
from shikiru.ui.tokens import SECONDARY_TEXT_COLOR

if TYPE_CHECKING:
    from rich.console import Group
    from rich.text import Text

DASH = "\N{EM DASH}"


def _session(role: str, model: str, **fields: Any) -> TaskSessionView:
    values: dict[str, Any] = {
        "role": role,
        "agent": "claude",
        "model": model,
        "effort": None,
        "session_id": None,
        "status": "live",
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "cost_usd": None,
        "cost_basis": "billed",
        "context_used_pct": None,
        **fields,
    }
    return TaskSessionView(**values)


SESSIONS = (
    _session(
        "implementer",
        "a-rather-long-model-name",
        status="closed",
        current_lineage=False,
        usage_reported=True,
        input_tokens=250_000,
        output_tokens=50_000,
        cost_usd=0.0,
    ),
    _session(
        "leader",
        "opus-5",
        usage_reported=True,
        input_tokens=1_000_000,
        output_tokens=100_000,
        cost_usd=0.4,
        context_used_pct=42.4,
        context_level=UsageLevel.WARN,
    ),
    _session("implementer", "sonnet-5", usage_reported=False, context_used_pct=71),
    _session(
        "implementer",
        "sub-model",
        usage_reported=True,
        input_tokens=5,
        cost_usd=0.9,
        billing_mode="subscription",
    ),
)

WIDTH_COLUMNS = (
    (100, (Column.ROLE, Column.MODEL, Column.TOKENS, Column.CACHE, Column.COST, Column.CONTEXT)),
    (44, (Column.ROLE, Column.TOKENS, Column.CACHE)),
    (34, (Column.ROLE, Column.TOKENS, Column.CACHE)),
)


def test_usage_table_orders_current_first_humanises_values_and_drops_columns_by_width() -> None:
    table = usage_rows(SESSIONS, 100)

    assert [row.cells[Column.MODEL] for row in table.rows] == [
        "opus-5",
        "sonnet-5",
        "sub-model",
        "a-rather-long-model-name",
    ]
    assert [row.old for row in table.rows] == [False, False, False, True]
    assert [row.cells[Column.TOKENS] for row in table.rows] == [
        "1M / 100k",
        DASH,
        "5 / 0",
        "250k / 50k",
    ]
    assert [row.cells[Column.CACHE] for row in table.rows] == [
        "0 / 0",
        DASH,
        "0 / 0",
        "0 / 0",
    ]
    assert [row.cells[Column.COST] for row in table.rows] == ["$0.40", DASH, DASH, "$0.00"]
    assert [row.cells[Column.CONTEXT] for row in table.rows] == ["42%", DASH, DASH, DASH]
    assert table.rows[0].level is UsageLevel.WARN
    for width, columns in WIDTH_COLUMNS:
        assert usage_rows(SESSIONS, width).columns == columns
    assert usage_rows(SESSIONS, 60).widths[Column.MODEL] < len(SESSIONS[0].model)


_ROUNDED_TOKEN_PAIRS = (
    ((0, 0), "0 / 0"),
    ((5, 0), "5 / 0"),
    ((999, 1), "999 / 1"),
    ((1_000, 1_500), "1k / 1.5k"),
    ((1_050, 12_355), "1.05k / 12.4k"),
    ((83_500, 999_499), "83.5k / 999k"),
    ((999_500, 1_340_000), "1M / 1.34M"),
    ((999_950, 100_000), "1M / 100k"),
    ((1_000_000, 0), "1M / 0"),
)


@pytest.mark.parametrize(("counts", "expected"), _ROUNDED_TOKEN_PAIRS)
def test_token_pairs_round_reported_counts_to_three_significant_digits(
    counts: tuple[int, int], expected: str
) -> None:
    input_tokens, output_tokens = counts
    session = _session(
        "leader",
        "opus-5",
        usage_reported=True,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )

    [row] = usage_rows([session], 100).rows

    assert row.cells[Column.TOKENS] == expected


RECORDED_SESSIONS = (
    _session(
        "implementer",
        "opus-5",
        status="closed",
        current_lineage=False,
        usage_reported=True,
        input_tokens=1_340_000,
        output_tokens=1_340_000,
    ),
    _session(
        "leader",
        "opus-5",
        usage_reported=True,
        input_tokens=1_340_000,
        output_tokens=83_500,
        cache_read_tokens=9_000_000,
        cache_write_tokens=400,
        context_used_pct=20,
    ),
    _session("helper", "opus-5", usage_reported=True),
    _session("helper", "opus-5"),
)


def _body_lines(sessions: tuple[TaskSessionView, ...], width: int) -> list[str]:
    view: Any = SimpleNamespace(usage=object(), sessions=sessions)
    console = Console(width=width, record=True, color_system=None, file=io.StringIO())
    console.print(UsageBody(view))
    return console.export_text().splitlines()


def _line_with(lines: list[str], needle: str) -> str:
    return next(line for line in lines if needle in line)


def test_wide_usage_table_keeps_input_and_output_apart_and_shows_unknown_as_dashes() -> None:
    lines = _body_lines(RECORDED_SESSIONS, 120)

    assert any("Tokens i/o" in line and "Cache r/w" in line for line in lines)
    assert _line_with(lines, "Leader").split()[-8:] == [
        "1.34M",
        "/",
        "83.5k",
        "9M",
        "/",
        "400",
        DASH,
        "20%",
    ]
    assert _line_with(lines, "Implementer").split()[-9:] == [
        "1.34M",
        "/",
        "1.34M",
        "0",
        "/",
        "0",
        DASH,
        DASH,
        "old",
    ]
    assert _line_with(lines, "0 / 0").split()[-8:] == ["0", "/", "0", "0", "/", "0", DASH, DASH]
    unknown = next(line for line in lines if "Helper" in line and "0 / 0" not in line)
    assert unknown.split()[-4:] == [DASH, DASH, DASH, DASH]


@pytest.mark.parametrize("width", [36, 32])
def test_narrow_usage_table_stacks_each_session_under_its_role_with_i_o_and_r_w_pairs(
    width: int,
) -> None:
    stacked = [line.split() for line in _body_lines(RECORDED_SESSIONS, width)]

    assert ["i/o", "1.34M", "/", "83.5k"] in stacked
    assert ["r/w", "9M", "/", "400"] in stacked
    assert ["i/o", "1.34M", "/", "1.34M"] in stacked
    assert ["r/w", "0", "/", "0"] in stacked
    assert ["Implementer", "old"] in stacked
    assert ["i/o", "0", "/", "0"] in stacked
    assert ["i/o", DASH] in stacked
    assert ["r/w", DASH] in stacked


def test_legacy_token_totals_show_recorded_values_while_unreported_sessions_stay_unknown() -> None:
    legacy = _session(
        "implementer",
        "opus-5",
        legacy_token_totals=True,
        input_tokens=500,
        output_tokens=50,
        cost_usd=1.25,
        cost_basis="billed",
        context_used_pct=10,
    )
    silent = _session("leader", "opus-5", usage_reported=False)

    lines = _body_lines((legacy, silent, silent), 90)

    assert _line_with(lines, "Implementer").split()[-8:] == [
        "500",
        "/",
        "50",
        "0",
        "/",
        "0",
        "$1.25",
        "10%",
    ]
    silent_rows = [line for line in lines if "Leader" in line]
    assert len(silent_rows) == 2
    assert all(line.split()[-1] == DASH for line in silent_rows)
    assert any(line.startswith("!") and "billing unknown" in line for line in lines)


def _heading_text(view: Any) -> Text:
    console = Console(width=100)
    body = UsageBody(view)
    group = cast("Group", next(iter(body.__rich_console__(console, console.options))))
    return cast("Text", group.renderables[0])


def test_usage_body_starts_with_the_totals_not_its_fold_title() -> None:
    view: Any = SimpleNamespace(usage=object(), sessions=SESSIONS)
    console = Console(width=100, record=True, color_system=None)

    console.print(UsageBody(view))

    first = console.export_text().splitlines()[0]
    assert first.startswith("$")
    assert first.endswith("tokens")
    heading = _heading_text(view)
    painted = {(heading.plain[span.start : span.end], str(span.style)) for span in heading.spans}
    assert (first.split(" · ")[-1].removesuffix(" tokens"), BOLD_STEEL) in painted
    assert (" tokens", SECONDARY_TEXT_COLOR) in painted
