"""Unit tests for the pure test shard rule."""

from __future__ import annotations

import pytest

from tests.support.shards import SHARD_OPTION, Shard, pack_files, parse_shard

pytestmark = pytest.mark.ci_scripts


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        pytest.param("1/3", Shard(1, 3), id="first"),
        pytest.param("3/3", Shard(3, 3), id="last"),
        pytest.param("0/3", ValueError, id="below-first-rejected"),
        pytest.param("4/3", ValueError, id="beyond-count-rejected"),
        pytest.param("1", ValueError, id="missing-count-rejected"),
        pytest.param("a/3", ValueError, id="non-integer-rejected"),
    ],
)
def test_a_shard_is_an_index_within_its_count(
    text: str, expected: Shard | type[ValueError]
) -> None:
    if expected is ValueError:
        with pytest.raises(ValueError, match=SHARD_OPTION):
            parse_shard(text)
    else:
        assert parse_shard(text) == expected


@pytest.mark.parametrize(
    ("weights", "count", "expected"),
    [
        pytest.param(
            {"a.py": 5, "b.py": 4, "c.py": 3, "d.py": 2, "e.py": 1},
            2,
            {"a.py": 1, "b.py": 2, "c.py": 2, "d.py": 1, "e.py": 1},
            id="heaviest-first-into-the-lightest-shard",
        ),
        pytest.param(
            {"c.py": 1, "a.py": 1, "b.py": 1},
            2,
            {"a.py": 1, "b.py": 2, "c.py": 1},
            id="equal-weights-ordered-by-name",
        ),
    ],
)
def test_files_are_packed_by_weight_into_the_lightest_shard(
    weights: dict[str, int], count: int, expected: dict[str, int]
) -> None:
    assert pack_files(weights, count) == expected


def test_packing_does_not_depend_on_the_order_files_are_listed_in() -> None:
    weights = {f"test_{number}.py": number % 4 + 1 for number in range(12)}
    reversed_weights = dict(reversed(list(weights.items())))

    assert pack_files(weights, 3) == pack_files(reversed_weights, 3)


@pytest.mark.parametrize("count", [1, 2, 3])
def test_shards_partition_the_files_of_the_suite(count: int) -> None:
    weights = {f"test_{number}.py": number + 1 for number in range(10)}

    parts = [Shard(index, count).select(weights) for index in range(1, count + 1)]

    assert sorted(name for part in parts for name in part) == sorted(weights)
