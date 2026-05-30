"""Runtime configuration for ai-gitlab-pipeline-reviewer.

Loaded from environment variables (prefixed ``APP_``) and an optional
``.env`` file. Construction is deferred to :func:`get_settings`, which
returns a process-wide singleton so importing this module never touches
the environment.

The fields here mirror the configuration knobs called out in the design
document and in task 1.3 of the implementation plan: database / Redis
URLs, Vault address & token, OIDC issuer, the GitLab default host, the
allow-list of LLM providers and models, and the ruleset version. Each
field is range- or shape-validated at load time so a misconfigured
deployment fails fast at startup rather than at first webhook.
"""

from __future__ import annotations

import functools
import json
from typing import Any

from pydantic import Field, SecretStr, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

__all__ = ["Settings", "get_settings", "reload_settings_for_tests"]


# Defaults are intentionally narrow: every supported value MUST appear in
# the design's "Built-in rules" / LLM tables. Operators add to these via
# the per-tenant ``llm_provider`` / ``llm_model`` fields, but the global
# allow-list still gates what tenants may select.
_DEFAULT_PROVIDERS: frozenset[str] = frozenset({"anthropic", "openai"})
_DEFAULT_MODELS: tuple[str, ...] = (
    "claude-3-5-sonnet-20241022",
    "claude-3-5-haiku-20241022",
    "gpt-4o",
    "gpt-4o-mini",
)
_SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"anthropic", "openai"})
_VALID_ENVIRONMENTS: frozenset[str] = frozenset({"dev", "staging", "prod", "test"})
_VALID_LOG_LEVELS: frozenset[str] = frozenset(
    {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
)


class Settings(BaseSettings):
    """Process-wide runtime configuration.

    Construction reads ``APP_*`` env vars (case-insensitive) layered over
    a ``.env`` file. Required fields without defaults raise
    :class:`pydantic.ValidationError` if absent; that is the desired
    behaviour for production deployments where Helm/ExternalSecrets is
    expected to inject every value.
    """

    model_config = SettingsConfigDict(
        env_prefix="APP_",
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # -- Environment -------------------------------------------------------
    environment: str = Field(default="dev")
    log_level: str = Field(default="INFO")
    ruleset_version: str = Field(default="2025.11.0")

    # -- Persistence ------------------------------------------------------
    database_url: str
    redis_url: str

    # -- Secrets / identity ----------------------------------------------
    vault_addr: str
    vault_token: SecretStr
    oidc_issuer: str

    # -- GitLab ----------------------------------------------------------
    gitlab_default_host: str = "https://gitlab.com"

    # -- LLM allow-lists -------------------------------------------------
    allowed_llm_providers: frozenset[str] = Field(default=_DEFAULT_PROVIDERS)
    allowed_llm_models: tuple[str, ...] = Field(default=_DEFAULT_MODELS)

    # -- Validators (mode="before" parse env strings into collections) ---

    @field_validator(
        "allowed_llm_providers",
        "allowed_llm_models",
        mode="before",
    )
    @classmethod
    def _parse_iterable(cls, v: Any) -> Any:
        """Accept JSON arrays or comma-separated strings from env values.

        ``APP_ALLOWED_LLM_MODELS=gpt-4o, claude-3-5-sonnet-20241022``
        and the equivalent JSON-array form both work; programmatic
        ``Settings(allowed_llm_models=("gpt-4o",))`` is unchanged.
        """
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped:
                return ()
            if stripped.startswith("["):
                return json.loads(stripped)
            return [item.strip() for item in stripped.split(",") if item.strip()]
        return v

    # -- Validators (mode="after" semantic checks) -----------------------

    @field_validator("allowed_llm_providers", mode="after")
    @classmethod
    def _check_providers(cls, v: frozenset[str]) -> frozenset[str]:
        if not v:
            raise ValueError("allowed_llm_providers must not be empty")
        unknown = v - _SUPPORTED_PROVIDERS
        if unknown:
            raise ValueError(
                f"unknown LLM provider(s): {sorted(unknown)}; "
                f"supported: {sorted(_SUPPORTED_PROVIDERS)}"
            )
        return v

    @field_validator("allowed_llm_models", mode="after")
    @classmethod
    def _check_models(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if not v:
            raise ValueError("allowed_llm_models must not be empty")
        return v

    @field_validator(
        "vault_addr", "oidc_issuer", "gitlab_default_host", mode="after"
    )
    @classmethod
    def _require_https(cls, v: str, info: ValidationInfo) -> str:
        if not v.startswith("https://"):
            raise ValueError(
                f"{info.field_name} must be an https:// URL, got: {v!r}"
            )
        return v

    @field_validator("database_url", mode="after")
    @classmethod
    def _check_database_url(cls, v: str) -> str:
        # Accept both sync and async PostgreSQL drivers; the application
        # uses asyncpg, but Alembic migrations may use psycopg.
        if not (
            v.startswith("postgresql://")
            or v.startswith("postgresql+asyncpg://")
            or v.startswith("postgresql+psycopg://")
        ):
            raise ValueError(
                "database_url must use the postgresql:// or "
                "postgresql+asyncpg:// scheme"
            )
        return v

    @field_validator("redis_url", mode="after")
    @classmethod
    def _check_redis_url(cls, v: str) -> str:
        if not (v.startswith("redis://") or v.startswith("rediss://")):
            raise ValueError(
                "redis_url must use the redis:// or rediss:// scheme"
            )
        return v

    @field_validator("environment", mode="after")
    @classmethod
    def _check_environment(cls, v: str) -> str:
        if v not in _VALID_ENVIRONMENTS:
            raise ValueError(
                f"environment must be one of {sorted(_VALID_ENVIRONMENTS)}, "
                f"got {v!r}"
            )
        return v

    @field_validator("log_level", mode="after")
    @classmethod
    def _check_log_level(cls, v: str) -> str:
        upper = v.upper()
        if upper not in _VALID_LOG_LEVELS:
            raise ValueError(
                f"log_level must be one of {sorted(_VALID_LOG_LEVELS)}, "
                f"got {v!r}"
            )
        return upper


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide :class:`Settings` instance.

    The first call constructs ``Settings()``, reading from environment
    variables and any ``.env`` file. Subsequent calls return the cached
    instance. Importing this module does not call ``Settings()``; that is
    a deliberate property so unit tests can import :mod:`app.config`
    without an env-populated host.
    """
    return Settings()  # type: ignore[call-arg]


def reload_settings_for_tests() -> Settings:
    """Reset the cached settings instance and rebuild it from the env.

    Test-only helper. Production code MUST NOT call this; mid-process
    reconfiguration would race with anything that captured the previous
    instance.
    """
    get_settings.cache_clear()
    return get_settings()
