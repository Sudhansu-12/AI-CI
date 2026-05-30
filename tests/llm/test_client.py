"""Unit tests for :mod:`app.llm.client` (task 8.1).

These tests pin the public surface that downstream tasks (8.2 retry / repair
in task 8.3, the worker in task 13.1) depend on:

* The error hierarchy is rooted at :class:`LLMError`.
* :class:`LLMUnavailable` accepts and exposes a ``cause`` parameter, and
  participates in standard exception chaining.
* :class:`LLMClient` is a runtime-checkable :class:`typing.Protocol` so the
  retry driver and tests can duck-type fake clients.
* :func:`get_client` validates the provider against the
  ``anthropic | openai`` allow-list (Requirement 9.2) and degrades
  gracefully via :class:`LLMUnavailable` while concrete adapters (task 8.2)
  are not yet on disk.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from typing import Any

import pytest

from app.llm.client import (
    SUPPORTED_PROVIDERS,
    AuthError,
    BadRequestError,
    LLMClient,
    LLMError,
    LLMResponse,
    LLMUnavailable,
    Provider5xxError,
    ProviderTimeoutError,
    RateLimitError,
    SchemaValidationError,
    get_client,
)


# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------


class TestErrorHierarchy:
    @pytest.mark.parametrize(
        "exc_type",
        [
            RateLimitError,
            ProviderTimeoutError,
            Provider5xxError,
            AuthError,
            BadRequestError,
            SchemaValidationError,
            LLMUnavailable,
        ],
    )
    def test_typed_errors_inherit_from_llm_error(
        self, exc_type: type[LLMError]
    ) -> None:
        assert issubclass(exc_type, LLMError)
        assert issubclass(exc_type, Exception)

    def test_llm_error_is_an_exception(self) -> None:
        assert issubclass(LLMError, Exception)

    def test_typed_errors_are_distinct(self) -> None:
        # Sanity: catching a sibling must not catch another sibling.
        with pytest.raises(RateLimitError):
            raise RateLimitError("boom")
        with pytest.raises(ProviderTimeoutError):
            raise ProviderTimeoutError("boom")
        # AuthError is not a RateLimitError, etc.
        try:
            raise AuthError("creds")
        except RateLimitError:  # pragma: no cover - shouldn't fire
            pytest.fail("AuthError should not be caught as RateLimitError")
        except AuthError:
            pass


class TestLLMUnavailable:
    def test_default_message_and_no_cause(self) -> None:
        err = LLMUnavailable()
        assert "unavailable" in str(err).lower()
        assert err.cause is None

    def test_custom_message(self) -> None:
        err = LLMUnavailable("custom failure mode")
        assert str(err) == "custom failure mode"

    def test_cause_is_exposed_and_chained(self) -> None:
        underlying = RateLimitError("429 from provider")
        err = LLMUnavailable("retries exhausted", cause=underlying)

        assert err.cause is underlying
        # Standard exception chaining is preserved for tracebacks.
        assert err.__cause__ is underlying

    def test_cause_accepts_arbitrary_baseexception(self) -> None:
        # `cause` is typed as BaseException so anything wrappable in
        # `raise ... from ...` is acceptable.
        underlying = TimeoutError("socket timeout")
        err = LLMUnavailable(cause=underlying)
        assert err.cause is underlying

    def test_raise_from_chains_correctly(self) -> None:
        try:
            try:
                raise Provider5xxError("503")
            except Provider5xxError as exc:
                raise LLMUnavailable("done", cause=exc) from exc
        except LLMUnavailable as final:
            assert isinstance(final.cause, Provider5xxError)
            assert isinstance(final.__cause__, Provider5xxError)


# ---------------------------------------------------------------------------
# LLMResponse dataclass
# ---------------------------------------------------------------------------


class TestLLMResponse:
    def test_constructs_with_all_fields(self) -> None:
        resp = LLMResponse(
            content='{"ok": true}',
            input_tokens=120,
            output_tokens=45,
            model="claude-3-5-sonnet-20241022",
            cost_cents=7,
            latency_ms=842,
        )
        assert resp.content == '{"ok": true}'
        assert resp.input_tokens == 120
        assert resp.output_tokens == 45
        assert resp.model == "claude-3-5-sonnet-20241022"
        assert resp.cost_cents == 7
        assert resp.latency_ms == 842

    def test_is_frozen(self) -> None:
        resp = LLMResponse(
            content="x",
            input_tokens=1,
            output_tokens=1,
            model="m",
            cost_cents=0,
            latency_ms=1,
        )
        with pytest.raises(FrozenInstanceError):
            resp.cost_cents = 999  # type: ignore[misc]


# ---------------------------------------------------------------------------
# LLMClient Protocol
# ---------------------------------------------------------------------------


class _FakeClient:
    """Minimal stand-in implementing the :class:`LLMClient` Protocol."""

    async def complete(
        self,
        system: str,
        user: str,
        response_schema: dict[str, Any] | None,
        max_output_tokens: int,
        request_timeout_s: float,
    ) -> LLMResponse:
        return LLMResponse(
            content="ok",
            input_tokens=1,
            output_tokens=1,
            model="fake",
            cost_cents=0,
            latency_ms=1,
        )


class TestLLMClientProtocol:
    def test_runtime_checkable_accepts_conforming_class(self) -> None:
        assert isinstance(_FakeClient(), LLMClient)

    def test_runtime_checkable_rejects_non_conforming(self) -> None:
        class Empty:
            pass

        assert not isinstance(Empty(), LLMClient)


# ---------------------------------------------------------------------------
# get_client factory
# ---------------------------------------------------------------------------


class TestGetClient:
    def test_supported_providers_set(self) -> None:
        assert SUPPORTED_PROVIDERS == frozenset({"anthropic", "openai"})

    @pytest.mark.parametrize("provider", ["", "claude", "gpt", "ANTHROPIC", "azure"])
    def test_rejects_unsupported_providers(self, provider: str) -> None:
        with pytest.raises(ValueError, match="unsupported LLM provider"):
            get_client(provider, api_key="sk-test", model="whatever")

    @pytest.mark.parametrize("provider", ["anthropic", "openai"])
    def test_accepts_supported_providers(self, provider: str) -> None:
        # Concrete adapters land in task 8.2. Until then the factory must
        # raise LLMUnavailable rather than ValueError so the worker can
        # tell "not built yet" apart from "operator misconfigured".
        with pytest.raises(LLMUnavailable) as excinfo:
            get_client(provider, api_key="sk-test", model="whatever")
        assert isinstance(excinfo.value.cause, ImportError)
