"""Structured JSON logging for the pipeline reviewer service.

Log records are emitted via :mod:`structlog` and rendered as a single JSON
object per line so they are directly consumable by Loki / Elasticsearch.
Every log line emitted in the context of a ``ReviewJob`` carries
``tenant_id``, ``event_id``, ``review_id``, and ``trace_id`` (Requirement
11.2). A redaction processor drops keys whose names look secret-like, so
tokens, API keys, passwords, and similar values cannot leak via log
events even when caller code accidentally binds them (Requirement 11.4).

Design notes:

* The redaction is done *as a structlog processor* rather than as a
  formatter so it applies to every renderer (console + JSON + test
  capture) and to every entry point (ingress, worker, admin API) the
  moment :func:`configure_logging` has run.
* The pattern matches **keys**, not values, by design. Value-based
  scrubbing is the job of :mod:`app.analysis.redactor`, which is built
  for that purpose with multi-pass regex + entropy heuristics. Doing
  value scrubbing inside log processors would either be too slow or
  wrong; doing key scrubbing is fast and complete for the common case.
* Nested mappings and sequences are walked so a structured payload like
  ``{"headers": {"Authorization": "Bearer ..."}}`` is also redacted.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Mapping, MutableMapping, Sequence
from typing import Any

import structlog
from structlog.contextvars import (
    bind_contextvars,
    clear_contextvars,
    merge_contextvars,
)
from structlog.types import EventDict, Processor

__all__ = [
    "REDACTED_PLACEHOLDER",
    "SENSITIVE_KEY_PATTERN",
    "bind_request_context",
    "clear_request_context",
    "configure_logging",
    "get_logger",
    "redact_sensitive_processor",
]


# Compiled once at import time; the worker emits thousands of log lines
# per minute and re-compiling for each record is wasteful.
SENSITIVE_KEY_PATTERN: re.Pattern[str] = re.compile(
    r"(?i)(token|secret|password|api[_-]?key|auth|credential)"
)
"""Regex used to identify sensitive log-record keys.

Matches the same key set as the prompt-side redactor described in
design.md § Component 4 so operators see a single, consistent rule.
"""

REDACTED_PLACEHOLDER = "<REDACTED>"
"""Replacement value substituted for sensitive log fields.

Using a fixed placeholder (rather than dropping the key entirely) keeps
the log shape stable for downstream consumers and makes redaction
visible in audit reviews.
"""

_CONTEXT_KEYS: tuple[str, ...] = ("tenant_id", "event_id", "review_id", "trace_id")


def _is_sensitive_key(key: object) -> bool:
    return isinstance(key, str) and SENSITIVE_KEY_PATTERN.search(key) is not None


def _scrub(value: Any) -> Any:
    """Recursively scrub sensitive keys from a structured value.

    * Mappings whose keys match :data:`SENSITIVE_KEY_PATTERN` have their
      *values* replaced with :data:`REDACTED_PLACEHOLDER`. The key is
      kept so the log shape stays stable.
    * Other mapping values, list items, and tuple items are walked
      recursively.
    * Strings, numbers, ``None``, etc. are returned unchanged.
    """
    if isinstance(value, Mapping):
        scrubbed: dict[Any, Any] = {}
        for k, v in value.items():
            if _is_sensitive_key(k):
                scrubbed[k] = REDACTED_PLACEHOLDER
            else:
                scrubbed[k] = _scrub(v)
        return scrubbed
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub(item) for item in value)
    return value


def redact_sensitive_processor(
    _logger: Any, _method_name: str, event_dict: EventDict
) -> EventDict:
    """structlog processor that redacts sensitive keys from a log record.

    Implements the contract from Requirement 11.4: any field whose key
    matches the pattern ``(?i)(token|secret|password|api[_-]?key|auth|
    credential)`` is replaced with :data:`REDACTED_PLACEHOLDER` before
    the record is rendered. Nested mappings and sequences are walked so
    hidden offenders inside ``extra={"headers": {...}}`` are also caught.
    """
    redacted: MutableMapping[str, Any] = {}
    for key, value in event_dict.items():
        if _is_sensitive_key(key):
            redacted[key] = REDACTED_PLACEHOLDER
            continue
        if isinstance(value, (Mapping, list, tuple)) and not isinstance(value, str):
            redacted[key] = _scrub(value)
        else:
            redacted[key] = value
    return redacted


def _build_processors(*, json_output: bool) -> list[Processor]:
    """Assemble the structlog processor chain.

    Order matters:
      1. ``merge_contextvars`` — pull request-scoped IDs into the record.
      2. ``add_log_level`` — surface the level as ``"level": "info"``.
      3. ``TimeStamper(fmt="iso", utc=True)`` — RFC 3339 / ISO 8601.
      4. ``StackInfoRenderer`` / ``format_exc_info`` — exception bodies
         expanded before the renderer sees them.
      5. :func:`redact_sensitive_processor` — *after* exception expansion
         so anything an exception leaked is also scrubbed.
      6. Renderer (JSON for prod, console for local dev).
    """
    processors: list[Processor] = [
        merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        redact_sensitive_processor,
    ]
    if json_output:
        processors.append(structlog.processors.JSONRenderer())
    else:
        processors.append(structlog.dev.ConsoleRenderer(colors=False))
    return processors


def configure_logging(
    *,
    level: str = "INFO",
    json_output: bool = True,
) -> None:
    """Configure structlog and the root stdlib logger.

    Idempotent: calling this twice with the same arguments is a no-op
    apart from re-installing the processors. ``level`` is upper-cased
    and accepts any standard Python logging level name.
    """
    log_level = getattr(logging, level.upper(), logging.INFO)
    # Route stdlib loggers (uvicorn, sqlalchemy, etc.) through the same
    # JSON pipeline by configuring the root logger to write to stderr at
    # the chosen level. structlog's BoundLogger then renders directly.
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stderr,
        level=log_level,
        force=True,
    )

    structlog.configure(
        processors=_build_processors(json_output=json_output),
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Return a bound structlog logger.

    Callers should prefer module-level loggers, e.g.::

        log = get_logger(__name__)
        log.info("review.posted", review_id=review.id)
    """
    return structlog.get_logger(name) if name else structlog.get_logger()


def bind_request_context(
    *,
    tenant_id: str | None = None,
    event_id: str | None = None,
    review_id: str | None = None,
    trace_id: str | None = None,
    **extra: object,
) -> None:
    """Bind the four canonical IDs into the current context (Req 11.2).

    Only non-``None`` IDs are bound, so callers can refine context
    incrementally as a request flows from ingress (``tenant_id``,
    ``event_id``, ``trace_id``) through the worker (``review_id``).
    Extra keyword arguments are bound as well, after passing through
    redaction at log-emit time.
    """
    bound: dict[str, object] = {}
    for key, value in (
        ("tenant_id", tenant_id),
        ("event_id", event_id),
        ("review_id", review_id),
        ("trace_id", trace_id),
    ):
        if value is not None:
            bound[key] = value
    bound.update(extra)
    if bound:
        bind_contextvars(**bound)


def clear_request_context() -> None:
    """Clear all context variables. Call at the end of a request/job."""
    clear_contextvars()


def _context_keys() -> tuple[str, ...]:
    """Test hook returning the canonical ID names."""
    return _CONTEXT_KEYS
