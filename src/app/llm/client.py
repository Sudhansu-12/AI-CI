"""Provider-agnostic LLM client surface.

This module defines the public types that the rest of the application depends
on when talking to an LLM provider. Concrete provider adapters (Anthropic,
OpenAI) are implemented in task 8.2 and the retry / repair driver in task 8.3.

What lives here (task 8.1):

* :class:`LLMResponse` - frozen dataclass returned by every provider call.
* :class:`LLMClient` - :class:`typing.Protocol` describing the async surface
  every provider adapter must implement.
* The error hierarchy used by the worker and the retry driver to make
  retry / repair decisions deterministically.
* :func:`get_client` - the factory used by the worker to materialize a
  concrete client for a tenant. It validates the provider against the
  allow-list (``anthropic``, ``openai``) and lazy-imports the concrete
  adapter so this module stays importable before task 8.2 lands.

Error taxonomy
--------------

All typed errors derive from :class:`LLMError`. The retry driver in task 8.3
(Algorithm 3 in the design) treats them as follows:

==============================  ================  ============================
Error                           Retriable?        Handling in Algorithm 3
==============================  ================  ============================
:class:`RateLimitError`         yes               jittered exponential backoff
:class:`ProviderTimeoutError`   yes               jittered exponential backoff
:class:`Provider5xxError`       yes               jittered exponential backoff
:class:`SchemaValidationError`  once (repair)     one repair turn, then raise
:class:`AuthError`              no                propagate immediately
:class:`BadRequestError`        no                propagate immediately
:class:`LLMUnavailable`         terminal          raised after retries exhaust
==============================  ================  ============================

Concretely: the three "transient transport" errors (``RateLimitError``,
``ProviderTimeoutError``, ``Provider5xxError``) are the *only* errors the
retry driver loops on. ``SchemaValidationError`` triggers exactly one repair
turn before propagating. ``AuthError`` and ``BadRequestError`` are caller
mistakes and propagate without retry. ``LLMUnavailable`` is the terminal
wrapper raised when the retry budget is exhausted; it carries the underlying
``cause`` so callers can log it and the worker can fall back to a
static-only review.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

__all__ = [
    "AuthError",
    "BadRequestError",
    "LLMClient",
    "LLMError",
    "LLMResponse",
    "LLMUnavailable",
    "Provider5xxError",
    "ProviderTimeoutError",
    "RateLimitError",
    "SchemaValidationError",
    "SUPPORTED_PROVIDERS",
    "get_client",
]


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LLMResponse:
    """Structured result of a single provider completion.

    All fields are populated by the concrete adapter. ``cost_cents`` is
    computed at the adapter layer from per-model pricing tables (task 8.2)
    so that the rest of the system never has to know provider pricing.

    Attributes:
        content: The raw text returned by the provider. The retry driver
            (task 8.3) is responsible for JSON-parsing and validating this
            against ``PromptBundle.response_schema``.
        input_tokens: Provider-reported prompt token count.
        output_tokens: Provider-reported completion token count.
        model: The exact model id used for the call (e.g.
            ``claude-3-5-sonnet-20241022``).
        cost_cents: Computed cost in integer cents. Persisted into
            ``cost_ledger`` and ``reviews.cost_cents``.
        latency_ms: Wall-clock latency of the provider call in milliseconds,
            used by the ``llm_call_latency_seconds`` metric.
    """

    content: str
    input_tokens: int
    output_tokens: int
    model: str
    cost_cents: int
    latency_ms: int


@runtime_checkable
class LLMClient(Protocol):
    """Async provider-agnostic completion surface.

    Concrete implementations live in :mod:`app.llm.anthropic_client` and
    :mod:`app.llm.openai_client` (task 8.2). The signature mirrors
    Component 6 in the design document; do not add provider-specific
    parameters here. Provider-specific knobs (e.g. Anthropic's
    ``--allow-stored-prompts=false`` equivalent) are configured by the
    adapter at construction time, not on a per-call basis.

    Implementations MUST:

    * Apply the supplied ``request_timeout_s`` to the underlying HTTP call.
    * Translate provider HTTP errors into the typed exceptions defined in
      this module so the retry driver in task 8.3 can route them
      deterministically.
    * Populate every field of :class:`LLMResponse` on success, including
      ``cost_cents`` computed from per-model pricing.
    """

    async def complete(
        self,
        system: str,
        user: str,
        response_schema: dict[str, Any] | None,
        max_output_tokens: int,
        request_timeout_s: float,
    ) -> LLMResponse:
        """Run one completion against the underlying provider.

        Raises:
            RateLimitError: Provider returned 429 or equivalent.
            ProviderTimeoutError: The request exceeded ``request_timeout_s``
                or the provider returned a timeout-shaped error.
            Provider5xxError: Provider returned a 5xx response.
            AuthError: Provider rejected the API key (401 / 403).
            BadRequestError: Provider rejected the request as malformed
                (4xx other than 401/403/429); not retriable.
        """
        ...


# ---------------------------------------------------------------------------
# Error hierarchy
# ---------------------------------------------------------------------------


class LLMError(Exception):
    """Base class for every error raised by this package.

    Catching :class:`LLMError` is the right move when you want to fall back
    to a static-only review and don't care which specific failure mode
    triggered it. The retry driver in task 8.3 catches the *specific*
    subclasses to make per-error retry decisions.
    """


class RateLimitError(LLMError):
    """Provider returned a rate-limit response (HTTP 429 or equivalent).

    Retriable with jittered exponential backoff (Algorithm 3).
    """


class ProviderTimeoutError(LLMError):
    """The provider call exceeded its configured timeout.

    Retriable with jittered exponential backoff (Algorithm 3).
    """


class Provider5xxError(LLMError):
    """Provider returned a 5xx server-side error.

    Retriable with jittered exponential backoff (Algorithm 3).
    """


class AuthError(LLMError):
    """Provider rejected the API key (HTTP 401 / 403).

    NOT retriable - represents a credential or permission misconfiguration
    that retrying cannot fix. The worker propagates this and marks the
    review as failed; the operator must rotate or fix the key.
    """


class BadRequestError(LLMError):
    """Provider rejected the request as malformed (HTTP 4xx other than 401/403/429).

    NOT retriable - typically means a programming error in the prompt
    builder (e.g. exceeded the model's context window, invalid model id).
    """


class SchemaValidationError(LLMError):
    """The provider's JSON output failed schema validation.

    The retry driver in task 8.3 uses this signal to perform exactly one
    repair turn that re-sends the schema to the model. A second
    :class:`SchemaValidationError` propagates; the worker then falls back
    to a static-only review (Requirement 4.4).
    """


class LLMUnavailable(LLMError):
    """Terminal error raised when the retry budget is exhausted.

    The retry driver wraps the last transient error in this exception so
    the worker has a single typed signal to fall back to a static-only
    review without needing to inspect the underlying provider error.

    Attributes:
        cause: The underlying transient error that triggered the final
            retry exhaustion (typically a :class:`RateLimitError`,
            :class:`ProviderTimeoutError`, or :class:`Provider5xxError`).
    """

    def __init__(
        self,
        message: str = "LLM provider unavailable after retries",
        *,
        cause: BaseException | None = None,
    ) -> None:
        super().__init__(message)
        self.cause = cause
        # Preserve standard exception chaining for tracebacks while keeping
        # `cause` available as a typed attribute for programmatic access.
        if cause is not None:
            self.__cause__ = cause


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

#: Allow-list of supported provider identifiers. Mirrors Requirement 9.2's
#: validation rule (``llm_provider`` must be one of these). Tenant CRUD in
#: task 15.2 validates user input against the same set.
SUPPORTED_PROVIDERS: frozenset[str] = frozenset({"anthropic", "openai"})


def get_client(provider: str, api_key: str, model: str) -> LLMClient:
    """Resolve a concrete :class:`LLMClient` for ``provider``.

    Args:
        provider: One of ``"anthropic"`` or ``"openai"``. Comparison is
            exact - the admin API normalizes input before persistence.
        api_key: The raw provider API key (resolved from Vault by the
            caller; this module never reads Vault directly).
        model: The provider model id (e.g. ``"claude-3-5-sonnet-20241022"``
            or ``"gpt-4o-2024-11-20"``).

    Returns:
        A concrete :class:`LLMClient` implementation.

    Raises:
        ValueError: ``provider`` is not in :data:`SUPPORTED_PROVIDERS`.
        LLMUnavailable: The concrete adapter module has not been
            implemented yet (task 8.2). Wrapped so the worker can degrade
            gracefully if it boots against an in-progress build.
    """
    if provider not in SUPPORTED_PROVIDERS:
        raise ValueError(
            f"unsupported LLM provider {provider!r}; "
            f"expected one of {sorted(SUPPORTED_PROVIDERS)}"
        )

    # Concrete adapters land in task 8.2. Import lazily so this module is
    # importable - and `LLMClient` / errors usable by other modules (e.g.
    # the retry driver in task 8.3, the prompt builder's tests) - before
    # the adapter modules exist on disk.
    if provider == "anthropic":
        try:
            from app.llm.anthropic_client import AnthropicClient
        except ImportError as exc:  # pragma: no cover - covered once 8.2 lands
            raise LLMUnavailable(
                "AnthropicClient is not yet implemented (task 8.2)",
                cause=exc,
            ) from exc
        return AnthropicClient(api_key=api_key, model=model)

    # provider == "openai"
    try:
        from app.llm.openai_client import OpenAIClient
    except ImportError as exc:  # pragma: no cover - covered once 8.2 lands
        raise LLMUnavailable(
            "OpenAIClient is not yet implemented (task 8.2)",
            cause=exc,
        ) from exc
    return OpenAIClient(api_key=api_key, model=model)
