from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Phase 4 pricing: frozen integers, deliberately NOT environment-overridable, so
# a deployment cannot change what a recorded cost means. Units are micro-USD
# per one million tokens (1,000,000 micro-USD = $1).
# Source: Anthropic API standard pricing for Claude Sonnet 5.5, read from
# https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-22:
# input $2 / MTok, cache reads $0.10 / MTok, output $10 / MTok. Thinking tokens
# are billed as output tokens (same source family, "Thinking pricing").
# The simulated model is priced at these list rates; no provider is called.
#
# API calls: a flat rate per successful call, benchmarked against the first-tier
# request price of Amazon API Gateway HTTP API ($1.00 per million requests),
# https://aws.amazon.com/api-gateway/pricing/ read on 2026-12-28. This is an
# implementation assumption, not a rate set by FlyRank.
#
# The version covers both. Events keep the cost and version stored when they
# were written; change the version whenever any rate changes.
PRICING_VERSION = "anthropic-sonnet-5-5-aws-http-api-2026-12-28"
API_CALL_RATE_MICRO_USD = 1
INPUT_RATE_MICROUSD_PER_MTOK = 2_000_000
CACHED_INPUT_RATE_MICROUSD_PER_MTOK = 100_000
OUTPUT_RATE_MICROUSD_PER_MTOK = 10_000_000


class Settings(BaseSettings):
    database_url: str | None = None
    migration_database_url: str | None = None

    # Phase 3. All optional: the metering API starts without any of them and the
    # billing endpoints answer 503 until they are configured.
    billing_database_url: str | None = None
    stripe_provider: str | None = None  # "mock" or "stripe" (test mode only)
    stripe_secret_key: SecretStr | None = None
    stripe_webhook_secret: SecretStr | None = None
    stripe_pro_price_id: str | None = None
    stripe_success_url: str | None = None
    stripe_cancel_url: str | None = None

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
