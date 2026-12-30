"""Application configuration loaded from environment variables via pydantic-settings.

Single source of truth for all config — never read os.environ directly elsewhere.
"""

import json
from functools import lru_cache
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class ApiUser(BaseModel):
    name: str
    role: Literal["viewer", "approver"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # LLM
    llm_provider: str = Field(
        default="openai",
        pattern="^(openai|fake)$",
        description="Use 'fake' for offline demos and tests — no API key required.",
    )
    openai_api_key: str = Field(default="", repr=False, description="OpenAI API key")
    openai_base_url: str = Field(
        default="https://api.openai.com/v1", description="LLM base URL"
    )
    llm_model: str = Field(default="gpt-4o-mini")
    llm_temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    llm_max_retries: int = Field(default=3, ge=1)

    # Checkpointing (per-incident thread state)
    checkpoint_backend: str = Field(default="memory", pattern="^(memory|postgres)$")
    database_url: str = Field(default="", repr=False)

    # Long-term Store (cross-incident memory). Defaults to the checkpoint backend
    # so a single CHECKPOINT_BACKEND=postgres makes both layers durable.
    memory_backend: str = Field(default="", pattern="^(memory|postgres)?$")

    # API
    api_host: str = Field(default="0.0.0.0")
    api_port: int = Field(default=8000, ge=1, le=65535)
    api_debug: bool = Field(default=False)

    # Access. All empty by default, which refuses every request. See api/security.py.
    # repr=False here and above keeps secrets out of logs and failed test output.
    api_users: Annotated[dict[str, ApiUser], NoDecode] = Field(
        default_factory=dict, description="SHA-256 of each person's token -> name and role"
    )
    pagerduty_webhook_secret: str = Field(default="", repr=False)
    datadog_webhook_token: str = Field(default="", repr=False)

    # LangSmith
    langchain_tracing_v2: bool = Field(default=False)
    langchain_api_key: str = Field(default="", repr=False)
    langchain_project: str = Field(default="incident-commander")

    # App behaviour
    environment: str = Field(default="development")
    log_level: str = Field(default="INFO")
    max_investigation_cycles: int = Field(default=5, ge=1, le=20)
    rollback_enabled: bool = Field(default=True)

    # After a rollback: how healthy is healthy, and how long to wait for it.
    recovery_max_error_rate_pct: float = Field(default=1.0, ge=0)
    recovery_checks: int = Field(default=5, ge=1)
    recovery_wait_seconds: float = Field(default=30, ge=0)

    # A run that takes longer is stopped and handed to a person.
    run_timeout_seconds: float = Field(default=900, gt=0)
    escalation_webhook_url: str = Field(
        default="", repr=False, description="Told when a person has to take over, e.g. Slack"
    )

    @field_validator("api_users", mode="before")
    @classmethod
    def parse_api_users(cls, v: Any) -> Any:
        """JSON from the environment. A blank value means nobody, not an error."""
        return json.loads(v or "{}") if isinstance(v, str) else v

    @field_validator("checkpoint_backend")
    @classmethod
    def validate_checkpoint_backend(cls, v: str) -> str:
        if v == "postgres":
            # Defer the database_url check to runtime to allow env override ordering
            pass
        return v

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def effective_memory_backend(self) -> str:
        """Store backend, falling back to the checkpoint backend when unset."""
        return self.memory_backend or self.checkpoint_backend

    @property
    def postgres_enabled(self) -> bool:
        """True when durable Postgres persistence is both requested and configured."""
        return self.checkpoint_backend == "postgres" and bool(self.database_url)

    @property
    def postgres_memory_enabled(self) -> bool:
        return self.effective_memory_backend == "postgres" and bool(self.database_url)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the application settings singleton. Cached after first call."""
    return Settings()
