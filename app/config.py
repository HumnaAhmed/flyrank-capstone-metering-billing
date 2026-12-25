from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# Phase 4 pricing: frozen integers, deliberately NOT environment-overridable, so
# a deployment cannot change what a recorded cost means. Units are micro-USD
# per one million tokens (1,000,000 micro-USD = $1).
# Source: Anthropic API standard pricing for Claude Sonnet 5.5, read from
# https://platform.claude.com/docs/en/about-claude/pricing on 2026-12-22:
# input $2 / MTok, cache reads $0.10 / MTok, output $10 / MTok. Thinking tokens
# are billed as output tokens (same source family, "Thinking pricing").
# The simulated model is priced at these list rates; no provider is called.
PRICING_VERSION = "anthropic-sonnet-5-5-2026-12-22"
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

    # Background worker (`python -m app.worker`). The API does not use these.
    worker_database_url: str | None = None
    worker_max_attempts: int = Field(default=3, ge=1, le=10)
    worker_retry_base_seconds: float = Field(default=5, ge=0, le=3600)
    worker_lease_seconds: float = Field(default=60, ge=1, le=3600)
    worker_poll_seconds: float = Field(default=2, ge=0.1, le=3600)

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
