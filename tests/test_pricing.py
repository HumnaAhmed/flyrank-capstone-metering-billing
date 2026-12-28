"""Exact, database-free tests of the pinned pricing and the cost calculator.

Rates (micro-USD per million tokens): input 2,000,000, cached 100,000,
output 10,000,000, from Claude Sonnet 5.5 list prices ($2 / $0.10 / $10 per MTok).
"""

import ast
import pathlib

import pytest

from app import config, pricing
from app.pricing import calculate_cost_microusd as cost


def test_pinned_rates_and_version():
    assert config.PRICING_VERSION == "anthropic-sonnet-5-5-aws-http-api-2026-12-28"
    assert config.INPUT_RATE_MICROUSD_PER_MTOK == 2_000_000
    assert config.CACHED_INPUT_RATE_MICROUSD_PER_MTOK == 100_000
    assert config.OUTPUT_RATE_MICROUSD_PER_MTOK == 10_000_000
    assert all(
        type(value) is int
        for value in (
            config.INPUT_RATE_MICROUSD_PER_MTOK,
            config.CACHED_INPUT_RATE_MICROUSD_PER_MTOK,
            config.OUTPUT_RATE_MICROUSD_PER_MTOK,
        )
    )


def test_rates_are_not_environment_overridable(monkeypatch):
    monkeypatch.setenv("INPUT_RATE_MICROUSD_PER_MTOK", "1")
    monkeypatch.setenv("PRICING_VERSION", "other")
    assert config.Settings().model_dump().keys().isdisjoint(
        {"input_rate_microusd_per_mtok", "pricing_version"}
    )
    assert config.INPUT_RATE_MICROUSD_PER_MTOK == 2_000_000


@pytest.mark.parametrize(
    "tokens, expected",
    [
        ((12, 0, 18, 0), 204),  # 12*2e6 + 18*1e7 = 204,000,000 / 1e6
        ((1_000_000, 0, 0, 0), 2_000_000),  # $2
        ((1_000_000, 1_000_000, 0, 0), 100_000),  # $0.10, all cached
        ((0, 0, 1_000_000, 0), 10_000_000),  # $10
        ((10_000_000, 0, 0, 0), 20_000_000),  # $20
        ((1_000, 400, 500, 200), 6_240),  # 1.2e9 + 4e7 + 5e9 = 6.24e9
        ((1, 0, 0, 0), 2),
        ((0, 0, 1, 0), 10),
    ],
)
def test_exact_costs(tokens, expected):
    assert cost(*tokens) == expected


@pytest.mark.parametrize("reasoning", [0, 200, 500])
def test_reasoning_is_never_priced_separately(reasoning):
    assert cost(1_000, 400, 500, reasoning) == 6_240


def test_cached_tokens_replace_input_charge_not_add_to_it():
    assert cost(1_000, 0, 0, 0) == 2_000
    assert cost(1_000, 1_000, 0, 0) == 100
    assert cost(1_000, 400, 0, 0) == 600 * 2 + 400 * 100 // 1_000  # 1,200 + 40


@pytest.mark.parametrize(
    "cached, expected",
    [(4, 0), (5, 1), (14, 1), (15, 2), (0, 0)],  # 0.4, 0.5, 1.4, 1.5 micro-USD
)
def test_round_half_up(cached, expected):
    assert cost(cached, cached, 0, 0) == expected


def test_result_is_an_int():
    assert type(cost(12, 0, 18, 0)) is int


@pytest.mark.parametrize(
    "tokens",
    [
        (5, 6, 0, 0),  # cached > input
        (0, 0, 5, 6),  # reasoning > output
        (-1, 0, 0, 0),
        (1, 0, -1, 0),
        (1, -1, 0, 0),
        (0, 0, 1, -1),
        (1.0, 0, 0, 0),
        (True, 0, 0, 0),
        ("1", 0, 0, 0),
    ],
)
def test_invalid_counts_are_rejected(tokens):
    with pytest.raises(ValueError):
        cost(*tokens)


@pytest.mark.parametrize(
    "rates",
    [(2, 2, 10), (2, 3, 10), (0, 0, 10), (-1, 1, 10), (2, 1, 0), (2.0, 1, 10)],
)
def test_rate_validation(rates):
    with pytest.raises(ValueError):
        pricing.validate_rates(*rates)
    with pytest.raises(ValueError):
        cost(1, 0, 1, 0, input_rate=rates[0], cached_rate=rates[1], output_rate=rates[2])


def test_pricing_module_uses_no_floating_point():
    source = pathlib.Path(pricing.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        assert not (isinstance(node, ast.Constant) and isinstance(node.value, float))
        assert not (isinstance(node, ast.Name) and node.id in {"float", "round", "Decimal"})
        assert not (isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div))


def test_an_api_call_costs_one_micro_usd():
    assert config.API_CALL_RATE_MICRO_USD == 1
    assert [pricing.calculate_api_call_cost_microusd(n) for n in (0, 1, 7, 1_000)] == [0, 1, 7, 1_000]
    assert type(pricing.calculate_api_call_cost_microusd(1)) is int


@pytest.mark.parametrize("calls", [-1, 1.0, True, None])
def test_invalid_api_call_counts_are_rejected(calls):
    with pytest.raises(ValueError):
        pricing.calculate_api_call_cost_microusd(calls)


def test_one_request_with_cached_tokens_costs_6621_micro_usd():
    # 1 (API call) + 800 x 2 (uncached) + 200 x 0.1 (cached) + 500 x 10 (output)
    assert pricing.calculate_api_call_cost_microusd(1) + cost(1_000, 200, 500, 0) == 6_621
