from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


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
