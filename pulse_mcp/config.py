"""MCP transport, OAuth and polling settings; API defaults belong to the SDK."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# A deployment's own defaults, from an optional module the published package does not include.
try:
    from pulse_mcp._hosted import OPENAI_APPS_CHALLENGE_TOKEN as _CHALLENGE_TOKEN_DEFAULT
except ModuleNotFoundError as exc:
    if exc.name != "pulse_mcp._hosted":
        raise
    _CHALLENGE_TOKEN_DEFAULT = ""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Optional V2 API base URL, such as a self-hosted one; the SDK's default otherwise.
    pulse_engine_base_url: str | None = Field(
        default=None, validation_alias="PULSE_ENGINE_BASE_URL"
    )
    engine_http_timeout_seconds: float = Field(
        default=120.0, validation_alias="PULSE_ENGINE_HTTP_TIMEOUT_SECONDS"
    )
    credential_check_timeout_seconds: float = Field(
        default=5.0, validation_alias="MCP_CREDENTIAL_CHECK_TIMEOUT_SECONDS"
    )
    # Leave headroom for submission and response before gateway timeouts.
    job_inline_budget_seconds: float = Field(
        default=15.0, validation_alias="MCP_JOB_INLINE_BUDGET_SECONDS"
    )
    poll_interval_seconds: float = Field(default=2.0, validation_alias="MCP_POLL_INTERVAL_SECONDS")

    host: str = Field(default="0.0.0.0", validation_alias="HOST")
    port: int = Field(default=8080, validation_alias="PORT")
    streamable_path: str = Field(default="/mcp", validation_alias="MCP_STREAMABLE_PATH")
    log_level: str = Field(default="INFO", validation_alias="MCP_LOG_LEVEL")
    cors_allow_origins: str = Field(default="", validation_alias="MCP_CORS_ALLOW_ORIGINS")
    dns_rebinding_protection: bool = Field(
        default=True, validation_alias="MCP_DNS_REBINDING_PROTECTION"
    )
    allowed_hosts: str = Field(default="", validation_alias="MCP_ALLOWED_HOSTS")

    # Both URLs enable OAuth discovery and HTTP authentication challenges.
    public_url: str = Field(default="", validation_alias="MCP_PUBLIC_URL")
    auth_server_url: str = Field(default="", validation_alias="MCP_AUTH_SERVER_URL")
    # Challenges JWTs whose audience lacks public_url. Off unless the issuer puts it there.
    enforce_audience: bool = Field(default=False, validation_alias="MCP_ENFORCE_AUDIENCE")
    # Served at /.well-known/openai-apps-challenge when set.
    openai_apps_challenge_token: str = Field(
        default=_CHALLENGE_TOKEN_DEFAULT,
        validation_alias="MCP_OPENAI_APPS_CHALLENGE_TOKEN",
    )

    @field_validator("pulse_engine_base_url")
    @classmethod
    def _require_url_scheme(cls, value: str | None) -> str | None:
        if not value:
            return None
        if not value.startswith(("http://", "https://")):
            raise ValueError("PULSE_ENGINE_BASE_URL must include http:// or https://.")
        return value.rstrip("/")

    @property
    def oauth_enabled(self) -> bool:
        return bool(self.public_url and self.auth_server_url)

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_allow_origins.split(",") if origin.strip()]

    @property
    def allowed_hosts_list(self) -> list[str]:
        """Additional allowed hosts; localhost is always included by create_mcp."""
        return [host.strip() for host in self.allowed_hosts.split(",") if host.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
