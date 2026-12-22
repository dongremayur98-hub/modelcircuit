from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="MC_", env_file=".env", extra="ignore")

    env: str = "dev"
    log_level: str = "INFO"
    log_json: bool = True

    database_url: str = "postgresql+asyncpg://modelcircuit:modelcircuit@localhost:5432/modelcircuit"
    redis_url: str = "redis://localhost:6379/0"

    models_config_path: Path = Path("config/models.yaml")

    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    gemini_api_key: str = ""
    gemini_base_url: str = "https://generativelanguage.googleapis.com/v1beta"

    # Upstream HTTP behaviour
    upstream_connect_timeout_s: float = 5.0
    upstream_read_timeout_s: float = 120.0
    upstream_max_connections: int = 500
    upstream_max_keepalive: int = 100
    upstream_max_retries: int = Field(default=2, ge=0, le=5)
    upstream_retry_base_delay_s: float = 0.25

    # Budget reservations: an unfinished request's hold is returned after this long.
    budget_reservation_ttl_s: int = 360
    budget_sweep_interval_s: float = 30.0

    # What the rate limiter does when Redis is unreachable.
    ratelimit_fail_mode: Literal["open", "closed"] = "closed"

    # Monthly budget (USD) given to a tenant created without an explicit one.
    default_monthly_budget_usd: Decimal = Decimal("10")

    # Auth cache TTL (API key -> tenant) in Redis
    auth_cache_ttl_s: int = 60


@lru_cache
def get_settings() -> Settings:
    return Settings()
