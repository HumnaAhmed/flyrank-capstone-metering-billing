"""Settings only the worker reads, so a mistake in them cannot stop the API."""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class WorkerSettings(BaseSettings):
    worker_database_url: str | None = None
    worker_max_attempts: int = Field(default=3, ge=1, le=10)
    worker_retry_base_seconds: float = Field(default=5, ge=0, le=3600)
    worker_lease_seconds: float = Field(default=60, ge=1, le=3600)
    worker_poll_seconds: float = Field(default=2, ge=0.1, le=3600)

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


worker_settings = WorkerSettings()
