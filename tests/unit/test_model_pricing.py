import pytest

from shikiru.agents.contracts import TokenCounts, Usage
from shikiru.domain.model_pricing import (
    model_price,
    priced_usage,
    token_cost,
    token_cost_partial,
)


def test_token_prices_and_long_prompt_override() -> None:
    prices = {
        "prompt": "1",
        "completion": "2",
        "input_cache_read": "3",
        "input_cache_write": "4",
        "overrides": [
            {
                "min_prompt_tokens": 10,
                "prompt": "5",
                "completion": "6",
                "input_cache_read": "7",
                "input_cache_write": "8",
            }
        ],
    }
    assert token_cost(prices, TokenCounts(4, 2, 3, 2)) == 4 + 4 + 9 + 8
    assert token_cost(prices, TokenCounts(5, 2, 3, 2)) == 25 + 12 + 21 + 16
    del prices["input_cache_write"]
    assert token_cost(prices, TokenCounts(4, 2, 3, 0)) is None


def test_model_match_uses_only_the_approved_retry() -> None:
    models = {
        "meta/muse-wonder-1.0": {"pricing": {"prompt": "1"}},
        "meta/muse-wonder": {"pricing": {"prompt": "2"}},
        "meta/muse-spark-2": {"pricing": {"prompt": "3"}},
        "openai/gpt-test": {"pricing": {"prompt": "4"}},
    }
    assert model_price(models, "meta", "muse-wonder-1.0") == {"prompt": "1"}
    del models["meta/muse-wonder-1.0"]
    assert model_price(models, "meta", "muse-wonder-1.0") == {"prompt": "2"}
    assert model_price(models, "meta", "muse-spark-2.0") == {"prompt": "3"}
    assert model_price(models, "meta", "muse-spark-2.1") is None
    assert model_price(models, "openai", "gpt-test-1.0") is None
    assert model_price(models, "openai", "gpt-test") == {"prompt": "4"}


def test_google_no_silent_fallback_for_unmapped_variant() -> None:
    models = {
        "google/gemini-4-hydrogen": {"pricing": {"prompt": "1"}},
        "google/gemini-4-hydrogen-low": {"pricing": {"prompt": "9"}},
    }
    assert model_price(models, "google", "gemini-4-hydrogen-low") == {"prompt": "9"}
    del models["google/gemini-4-hydrogen-low"]
    assert model_price(models, "google", "gemini-4-hydrogen-low") is None
    assert model_price(models, "google", "gemini-4-hydrogen-ultra") is None
    assert model_price(models, "google", "gemini-4-hydrogen") == {"prompt": "1"}


def test_missing_price_for_one_category_prices_the_available_categories() -> None:
    prices = {"prompt": "1", "completion": "2", "input_cache_read": "3"}
    assert token_cost(prices, TokenCounts(10, 2, 4, 5)) is None
    assert token_cost_partial(prices, TokenCounts(10, 2, 4, 5)) == 10 + 4 + 12
    prices_partial = {
        "google/test": {"pricing": {"prompt": "1", "completion": "2", "input_cache_read": "3"}}
    }
    previous = Usage(0, 0, 0, 0, None, "unknown", None)
    current = Usage(10, 2, 4, 5, None, "unknown", None)
    calls = [("test", TokenCounts(10, 2, 4, 5))]
    assert priced_usage(previous, current, prices_partial, "google", calls).cost_usd == 26.0
    assert (
        priced_usage(previous, current, {"google/test": {"pricing": {}}}, "google", calls).cost_usd
        is None
    )
    prices_strict = {
        "openai/test": {"pricing": {"prompt": "1", "completion": "2", "input_cache_read": "3"}}
    }
    assert priced_usage(previous, current, prices_strict, "openai", calls).cost_usd is None


@pytest.mark.parametrize(
    ("prices", "tokens", "expected"),
    [
        ({"prompt": "1"}, TokenCounts(0, 5, 0, 0), None),
        ({"prompt": "1"}, TokenCounts(10, 0, 0, 0), 10.0),
        ({"prompt": "1", "completion": "0"}, TokenCounts(10, 5, 0, 0), 10.0),
    ],
    ids=(
        "unpriced-nonzero-category-with-an-unused-priced-category",
        "priced-category-with-no-other-usage",
        "genuinely-zero-rate-category-is-priced",
    ),
)
def test_partial_cost_counts_a_category_only_when_it_has_usage(
    prices: dict[str, str], tokens: TokenCounts, expected: float | None
) -> None:
    assert token_cost_partial(prices, tokens) == expected


def test_pricing_only_new_calls_preserves_prior_cost() -> None:
    prices = {
        "openai/test": {
            "pricing": {
                "prompt": "1",
                "completion": "2",
                "input_cache_read": "3",
                "input_cache_write": "4",
                "overrides": [{"min_prompt_tokens": 10, "prompt": "5"}],
            }
        }
    }
    previous = Usage(10, 1, 0, 0, 7.0, "api_equivalent", None)
    current = Usage(25, 3, 0, 0, None, "unknown", None)
    calls = [("test", TokenCounts(5, 1, 0, 0)), ("test", TokenCounts(10, 1, 0, 0))]
    assert priced_usage(previous, current, prices, "openai", calls).cost_usd == 66.0
    unknown_previous = Usage(10, 1, 0, 0, None, "unknown", None)
    assert priced_usage(unknown_previous, current, prices, "openai", calls).cost_usd is None
    assert priced_usage(previous, current, prices, "openai", calls[:1]).cost_usd is None


def test_partial_preserves_prior_estimate_across_resumes() -> None:
    prices = {
        "google/test": {
            "pricing": {
                "prompt": "1",
                "completion": "2",
                "input_cache_read": "3",
                "input_cache_write": "4",
            }
        }
    }
    prior_known = Usage(10, 1, 0, 0, 7.0, "api_equivalent", None)
    current = Usage(25, 3, 0, 0, None, "unknown", None)
    assert priced_usage(prior_known, current, prices, "google", []).cost_usd == 7.0
    assert (
        priced_usage(
            prior_known, current, prices, "google", [("unknown", TokenCounts(5, 1, 0, 0))]
        ).cost_usd
        == 7.0
    )
    prior_unknown = Usage(10, 1, 0, 0, None, "unknown", None)
    calls = [("test", TokenCounts(5, 1, 0, 0))]
    assert priced_usage(prior_unknown, current, prices, "google", calls).cost_usd == 7.0
    assert priced_usage(prior_known, current, prices, "google", []).cost_basis == "api_equivalent"
    assert priced_usage(prior_unknown, current, prices, "google", []).cost_usd is None


def test_codex_keeps_strict_all_or_nothing_policy() -> None:
    prices = {
        "openai/test": {
            "pricing": {
                "prompt": "1",
                "completion": "2",
                "input_cache_read": "3",
                "input_cache_write": "4",
            }
        }
    }
    previous = Usage(0, 0, 0, 0, None, "unknown", None)
    current = Usage(10, 2, 0, 0, None, "unknown", None)
    calls = [("test", TokenCounts(5, 1, 0, 0))]
    assert priced_usage(previous, current, prices, "openai", calls).cost_usd is None
    assert (
        priced_usage(
            previous, current, {"google/test": prices["openai/test"]}, "google", calls
        ).cost_usd
        == 7.0
    )
    prices_missing = {
        "openai/test": {"pricing": {"prompt": "1", "completion": "2", "input_cache_read": "3"}}
    }
    assert priced_usage(previous, current, prices_missing, "openai", calls).cost_usd is None
    assert (
        priced_usage(
            previous,
            current,
            {
                "google/test": {
                    "pricing": {"prompt": "1", "completion": "2", "input_cache_read": "3"}
                }
            },
            "google",
            calls,
        ).cost_usd
        == 7.0
    )
