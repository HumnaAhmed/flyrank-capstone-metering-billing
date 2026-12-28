"""Pure, integer-only cost calculation for API calls and AI tokens.

An API call costs API_CALL_RATE_MICRO_USD. For AI tokens:

cost_microusd = round_half_up(
    ((input - cached) * input_rate + cached * cached_rate + output * output_rate)
    / 1_000_000
)

* Rates are micro-USD per million tokens, so tokens x rate / 1,000,000 is
  micro-USD.
* `cached` is the part of `input` served from cache; it is charged at the
  cheaper rate instead of the input rate, never in addition to it.
* `output` already includes reasoning tokens. Reasoning is validated
  (reasoning <= output) but never priced separately, so it cannot be counted twice.
* No float, Decimal or round() is used anywhere.
"""

from app.config import (
    API_CALL_RATE_MICRO_USD,
    CACHED_INPUT_RATE_MICROUSD_PER_MTOK,
    INPUT_RATE_MICROUSD_PER_MTOK,
    OUTPUT_RATE_MICROUSD_PER_MTOK,
    PRICING_VERSION,
)

TOKENS_PER_MTOK = 1_000_000


def validate_rates(input_rate: int, cached_rate: int, output_rate: int) -> None:
    for name, rate in (("input", input_rate), ("cached input", cached_rate), ("output", output_rate)):
        if type(rate) is not int or rate <= 0:
            raise ValueError(f"The {name} rate must be a positive integer.")
    if cached_rate >= input_rate:
        raise ValueError("The cached input rate must be lower than the input rate.")


validate_rates(
    INPUT_RATE_MICROUSD_PER_MTOK,
    CACHED_INPUT_RATE_MICROUSD_PER_MTOK,
    OUTPUT_RATE_MICROUSD_PER_MTOK,
)


if type(API_CALL_RATE_MICRO_USD) is not int or API_CALL_RATE_MICRO_USD <= 0:
    raise ValueError("The API call rate must be a positive integer.")


def _count(name: str, value: int) -> int:
    if type(value) is not int or value < 0:
        raise ValueError(f"{name} tokens must be a non-negative integer.")
    return value


def calculate_api_call_cost_microusd(calls: int) -> int:
    """Cost of an api_call event in whole micro-USD."""
    if type(calls) is not int or calls < 0:
        raise ValueError("API calls must be a non-negative integer.")
    return calls * API_CALL_RATE_MICRO_USD


def calculate_cost_microusd(
    input_tokens: int,
    cached_input_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    *,
    input_rate: int = INPUT_RATE_MICROUSD_PER_MTOK,
    cached_rate: int = CACHED_INPUT_RATE_MICROUSD_PER_MTOK,
    output_rate: int = OUTPUT_RATE_MICROUSD_PER_MTOK,
) -> int:
    """Cost of one AI-token event in whole micro-USD, rounded half up."""
    input_tokens = _count("Input", input_tokens)
    cached_input_tokens = _count("Cached input", cached_input_tokens)
    output_tokens = _count("Output", output_tokens)
    reasoning_tokens = _count("Reasoning", reasoning_tokens)
    if cached_input_tokens > input_tokens:
        raise ValueError("Cached input tokens cannot exceed input tokens.")
    if reasoning_tokens > output_tokens:
        raise ValueError("Reasoning tokens cannot exceed output tokens.")
    validate_rates(input_rate, cached_rate, output_rate)

    numerator = (
        (input_tokens - cached_input_tokens) * input_rate
        + cached_input_tokens * cached_rate
        + output_tokens * output_rate
    )
    # Reasoning tokens are inside output_tokens and are deliberately not used here.
    return (numerator + TOKENS_PER_MTOK // 2) // TOKENS_PER_MTOK
