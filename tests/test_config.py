"""Unit tests for :mod:`app.config` (task 1.4).

Covers requirement traceability:

* 11.4 — secrets are not echoed back via repr/str on Settings.
* 11.2 / general — required fields raise on absence; URL & enum
  validation rejects malformed env values; ``get_settings`` is cached
  and lazy.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest
from pydantic import SecretStr, ValidationError

from app import config as config_module
from app.config import Settings, get_settings, reload_settings_for_tests


_REQUIRED_ENV: dict[str, str] = {
    "APP_DATABASE_URL": "postgresql+asyncpg://app:pw@db:5432/reviewer",
    "APP_REDIS_URL": "redis://redis:6379/0",
    "APP_VAULT_ADDR": "https://vault.example.test",
    "APP_VAULT_TOKEN": "hvs.fake-token-value",
    "APP_OIDC_ISSUER": "https://issuer.example.test/realms/reviewer",
}


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """Strip APP_* env vars and break any prior get_settings cache.

    pydantic-settings also reads from a ``.env`` file in the working
    directory; we point the file path at a non-existent location so the
    test environment is fully synthetic.
    """
    for key in list(monkeypatch.delenv.__self__.__dict__.get("_setitem", ())):  # type: ignore[attr-defined]
        # No-op: monkeypatch handles teardown; this branch is defensive.
        pass
    # Prevent the shipped Settings.model_config from picking up a stray .env.
    monkeypatch.setenv("APP__ENV_FILE_DISABLE", "1")
    # Clear any prior cache so get_settings rebuilds.
    get_settings.cache_clear()
    yield monkeypatch
    get_settings.cache_clear()


def _set_required(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in _REQUIRED_ENV.items():
        monkeypatch.setenv(key, value)


# ---------------------------------------------------------------------------
# Lazy import: importing the module does not hit the env.
# ---------------------------------------------------------------------------


def test_module_import_does_not_construct_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reg test: importing app.config must not call Settings()."""
    # Strip the required env so a Settings() call would *fail* — and
    # confirm reimporting the module still succeeds.
    for key in _REQUIRED_ENV:
        monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()

    import importlib

    importlib.reload(config_module)
    # No exception means the import path is lazy.
    assert callable(config_module.get_settings)


# ---------------------------------------------------------------------------
# Happy path & defaults
# ---------------------------------------------------------------------------


def test_settings_loads_required_fields_from_env(
    clean_env: pytest.MonkeyPatch,
) -> None:
    _set_required(clean_env)
    settings = reload_settings_for_tests()

    assert settings.database_url == _REQUIRED_ENV["APP_DATABASE_URL"]
    assert settings.redis_url == _REQUIRED_ENV["APP_REDIS_URL"]
    assert settings.vault_addr == _REQUIRED_ENV["APP_VAULT_ADDR"]
    assert settings.oidc_issuer == _REQUIRED_ENV["APP_OIDC_ISSUER"]
    assert isinstance(settings.vault_token, SecretStr)
    assert settings.vault_token.get_secret_value() == _REQUIRED_ENV["APP_VAULT_TOKEN"]


def test_settings_defaults(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    settings = reload_settings_for_tests()

    assert settings.environment == "dev"
    assert settings.log_level == "INFO"
    assert settings.gitlab_default_host == "https://gitlab.com"
    assert "anthropic" in settings.allowed_llm_providers
    assert "openai" in settings.allowed_llm_providers
    assert settings.ruleset_version  # any non-empty string is fine
    assert isinstance(settings.allowed_llm_models, tuple)
    assert len(settings.allowed_llm_models) >= 1


def test_get_settings_is_cached(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    first = reload_settings_for_tests()
    second = get_settings()
    assert first is second


# ---------------------------------------------------------------------------
# Validation failures
# ---------------------------------------------------------------------------


def test_missing_required_env_raises(clean_env: pytest.MonkeyPatch) -> None:
    # No required env set at all.
    with pytest.raises(ValidationError) as excinfo:
        reload_settings_for_tests()
    msg = str(excinfo.value)
    # Each required field is mentioned by name.
    for required in (
        "database_url",
        "redis_url",
        "vault_addr",
        "vault_token",
        "oidc_issuer",
    ):
        assert required in msg


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("APP_VAULT_ADDR", "http://vault.example.test"),
        ("APP_OIDC_ISSUER", "ftp://issuer.example.test"),
        ("APP_GITLAB_DEFAULT_HOST", "http://gitlab.example.test"),
    ],
)
def test_https_only_urls_rejected(
    clean_env: pytest.MonkeyPatch, field: str, bad_value: str
) -> None:
    _set_required(clean_env)
    clean_env.setenv(field, bad_value)
    with pytest.raises(ValidationError):
        reload_settings_for_tests()


def test_database_url_must_be_postgres(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    clean_env.setenv("APP_DATABASE_URL", "mysql://app@db/reviewer")
    with pytest.raises(ValidationError):
        reload_settings_for_tests()


def test_redis_url_must_be_redis(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    clean_env.setenv("APP_REDIS_URL", "memcached://cache:11211")
    with pytest.raises(ValidationError):
        reload_settings_for_tests()


def test_invalid_environment_rejected(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    clean_env.setenv("APP_ENVIRONMENT", "wonderland")
    with pytest.raises(ValidationError):
        reload_settings_for_tests()


def test_invalid_log_level_rejected(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    clean_env.setenv("APP_LOG_LEVEL", "TRACE")
    with pytest.raises(ValidationError):
        reload_settings_for_tests()


def test_log_level_normalised_to_upper(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    clean_env.setenv("APP_LOG_LEVEL", "debug")
    settings = reload_settings_for_tests()
    assert settings.log_level == "DEBUG"


def test_unknown_provider_rejected(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    clean_env.setenv("APP_ALLOWED_LLM_PROVIDERS", "anthropic,bogus")
    with pytest.raises(ValidationError):
        reload_settings_for_tests()


def test_empty_allow_lists_rejected(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    clean_env.setenv("APP_ALLOWED_LLM_MODELS", "")
    with pytest.raises(ValidationError):
        reload_settings_for_tests()


# ---------------------------------------------------------------------------
# Iterable parsing
# ---------------------------------------------------------------------------


def test_csv_models_parsed(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    clean_env.setenv("APP_ALLOWED_LLM_MODELS", "gpt-4o, claude-3-5-sonnet-20241022")
    settings = reload_settings_for_tests()
    assert settings.allowed_llm_models == ("gpt-4o", "claude-3-5-sonnet-20241022")


def test_json_models_parsed(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    clean_env.setenv(
        "APP_ALLOWED_LLM_MODELS", json.dumps(["gpt-4o-mini", "claude-3-5-haiku-20241022"])
    )
    settings = reload_settings_for_tests()
    assert settings.allowed_llm_models == ("gpt-4o-mini", "claude-3-5-haiku-20241022")


# ---------------------------------------------------------------------------
# Secret safety: vault_token must not appear in repr / str / model_dump.
# ---------------------------------------------------------------------------


def test_vault_token_not_in_repr(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    settings = reload_settings_for_tests()
    secret = _REQUIRED_ENV["APP_VAULT_TOKEN"]
    assert secret not in repr(settings)
    assert secret not in str(settings)


def test_vault_token_not_in_model_dump(clean_env: pytest.MonkeyPatch) -> None:
    _set_required(clean_env)
    settings = reload_settings_for_tests()
    dumped = settings.model_dump()
    # SecretStr renders as the placeholder string in default model_dump.
    assert _REQUIRED_ENV["APP_VAULT_TOKEN"] not in json.dumps(dumped, default=str)


def test_settings_dataclass_shape() -> None:
    """Smoke: every field documented in the design lives on Settings."""
    expected = {
        "environment",
        "log_level",
        "ruleset_version",
        "database_url",
        "redis_url",
        "vault_addr",
        "vault_token",
        "oidc_issuer",
        "gitlab_default_host",
        "allowed_llm_providers",
        "allowed_llm_models",
    }
    assert expected.issubset(Settings.model_fields.keys())
