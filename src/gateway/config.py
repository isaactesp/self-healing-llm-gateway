"""Settings read from environment variables, or from a .env file during development."""

from typing import Annotated, Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEFAULT_MODELS = {
    "openai": "gpt-5.4-mini",
    "anthropic": "claude-haiku-5-5",
    "gemini": "gemini-3.8-flash",
}


class ProviderSettings(BaseSettings):
    """Settings of one provider. Its name is the prefix, as in OPENAI_API_KEY."""

    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True, extra="ignore")

    model: str | None = None
    api_key: SecretStr | None = None
    base_url: str | None = None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_prefix="GATEWAY_", env_ignore_empty=True, extra="ignore"
    )

    # "live" is the default so that a deployment with no keys fails to start instead of
    # answering real users with simulated text.
    mode: Literal["live", "simulated"] = "live"
    providers: Annotated[tuple[str, ...], NoDecode] = tuple(DEFAULT_MODELS)
    request_timeout_seconds: float = Field(default=60, gt=0)
    redis_url: str = "redis://localhost:6379/0"
    health_window_seconds: float = Field(default=60, ge=1)
    breaker_error_rate: float = Field(default=0.5, gt=0, le=1)
    breaker_min_calls: int = Field(default=10, ge=1)
    breaker_p95_seconds: float = Field(default=30, gt=0)
    breaker_open_seconds: float = Field(default=30, gt=0)
    breaker_probe_ratio: float = Field(default=0.1, gt=0, le=1)
    breaker_probe_successes: int = Field(default=3, ge=1)

    @field_validator("providers", mode="before")
    @classmethod
    def split_names(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(name.strip().lower() for name in value.split(",") if name.strip())
        return value

    @model_validator(mode="after")
    def check_providers(self) -> "Settings":
        if not self.providers:
            raise ValueError("at least one provider is required")
        if len(set(self.providers)) != len(self.providers):
            raise ValueError("provider names must be unique")
        return self


def load_provider_settings(name: str) -> ProviderSettings:
    prefix = f"{name.upper()}_"
    settings = ProviderSettings(_env_prefix=prefix)
    settings.model = settings.model or DEFAULT_MODELS.get(name)
    if settings.model is None:
        raise ValueError(f"{prefix}MODEL is required, {name} has no default model")
    return settings
