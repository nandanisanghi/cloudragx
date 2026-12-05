from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CLOUDRAGX_", env_file=".env", extra="ignore")

    env: str = "development"
    database_url: str = "sqlite:///./cloudragx.db"

    # Telemetry store: "durable" (default: in memory, observed data also kept in a local SQLite file and reloaded
    # on start), "memory" (nothing kept) or "clickhouse" (real volumes)
    telemetry_backend: str = "durable"
    telemetry_path: str | None = None  # default: next to a SQLite database, else ./cloudragx-telemetry.db
    telemetry_retention_hours: float = 24.0
    resume_observed: bool = True  # restart observed environments that were running when the API stopped
    clickhouse_host: str = "localhost"
    clickhouse_port: int = 8123
    clickhouse_user: str = "default"
    clickhouse_password: str = ""
    clickhouse_database: str = "cloudragx"

    jwt_secret: str = "dev-only-change-me-0123456789abcdef"
    jwt_ttl_minutes: int = 720
    admin_email: str = "admin@cloudragx.local"
    admin_password: str = "admin12345"

    cors_origins: str = "http://localhost:3000,http://127.0.0.1:3000"

    # Embedded runtime: run simulator + incident engine threads inside the API process.
    run_embedded_runtime: bool = True
    sim_ticks_per_second: float = 2.0  # real-time pacing of live simulations

    # LLM (optional). Without a key the deterministic investigator is used.
    anthropic_api_key: str | None = None
    llm_model: str = "claude-opus-5-5"
    # Ask: keep each user's conversations (private to them, deletable); false = nothing is stored
    assistant_save_history: bool = True
    llm_max_steps: int = 12

    # Early-warning (prior-fault) detection in live/demo environments: warn before alarms fire, and open a preventive
    # incident when a resource is on course to hit its limit within 15 minutes
    early_warning: bool = True

    # Real cloud actions stay off unless explicitly enabled AND the environment is marked mutable.
    allow_real_actions: bool = False

    rate_limit_per_minute: int = 600


@lru_cache
def get_settings() -> Settings:
    return Settings()
