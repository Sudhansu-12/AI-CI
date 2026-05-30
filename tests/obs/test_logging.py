"""Unit tests for :mod:`app.obs.logging` (task 1.4).

Validates Requirement 11.2 (every log line carries the four canonical
IDs when bound) and Requirement 11.4 (sensitive keys are scrubbed from
every emitted record).
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterator
from contextlib import redirect_stderr

import pytest
import structlog

from app.obs.logging import (
    REDACTED_PLACEHOLDER,
    bind_request_context,
    clear_request_context,
    configure_logging,
    get_logger,
    redact_sensitive_processor,
)


@pytest.fixture(autouse=True)
def _reset_structlog() -> Iterator[None]:
    """Reset structlog state between tests so context does not leak."""
    clear_request_context()
    structlog.reset_defaults()
    yield
    clear_request_context()
    structlog.reset_defaults()


# ---------------------------------------------------------------------------
# Processor unit tests (no I/O, no global state).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "TOKEN",
        "gitlab_token",
        "secret",
        "client_secret",
        "password",
        "PASSWORD",
        "api_key",
        "api-key",
        "apiKey",
        "auth",
        "Authorization",
        "credential",
        "credentials",
    ],
)
def test_redactor_drops_sensitive_top_level_keys(key: str) -> None:
    event_dict = {"event": "x", key: "super-secret-value"}
    out = redact_sensitive_processor(None, "info", event_dict)
    assert out[key] == REDACTED_PLACEHOLDER
    assert "super-secret-value" not in json.dumps(out)


@pytest.mark.parametrize(
    "key",
    ["tenant_id", "event_id", "review_id", "trace_id", "user_email", "review_count"],
)
def test_redactor_keeps_non_sensitive_keys(key: str) -> None:
    event_dict = {"event": "x", key: "value-1"}
    out = redact_sensitive_processor(None, "info", event_dict)
    assert out[key] == "value-1"


def test_redactor_walks_nested_dicts() -> None:
    payload = {
        "event": "x",
        "request": {
            "headers": {"Authorization": "Bearer abc", "X-Trace": "t1"},
            "body": {"username": "alice", "password": "p"},
        },
    }
    out = redact_sensitive_processor(None, "info", payload)
    headers = out["request"]["headers"]
    body = out["request"]["body"]
    assert headers["Authorization"] == REDACTED_PLACEHOLDER
    assert headers["X-Trace"] == "t1"
    assert body["password"] == REDACTED_PLACEHOLDER
    assert body["username"] == "alice"
    # No raw secret survives anywhere in the rendered JSON.
    assert "Bearer abc" not in json.dumps(out)
    assert '"p"' not in json.dumps(out).replace(REDACTED_PLACEHOLDER, "")


def test_redactor_walks_lists_and_tuples() -> None:
    out = redact_sensitive_processor(
        None,
        "info",
        {
            "event": "x",
            "items": [
                {"token": "t1", "name": "a"},
                {"token": "t2", "name": "b"},
            ],
            "tup": ({"secret": "s"}, "ok"),
        },
    )
    assert out["items"][0]["token"] == REDACTED_PLACEHOLDER
    assert out["items"][1]["token"] == REDACTED_PLACEHOLDER
    assert out["items"][0]["name"] == "a"
    assert out["tup"][0]["secret"] == REDACTED_PLACEHOLDER
    assert out["tup"][1] == "ok"
    serialised = json.dumps(out, default=list)
    assert "t1" not in serialised
    assert "t2" not in serialised


def test_redactor_preserves_other_event_metadata() -> None:
    out = redact_sensitive_processor(
        None,
        "info",
        {"event": "review.posted", "review_id": "r-1", "duration_ms": 42},
    )
    assert out["event"] == "review.posted"
    assert out["review_id"] == "r-1"
    assert out["duration_ms"] == 42


# ---------------------------------------------------------------------------
# End-to-end: configure structlog, capture output, assert JSON shape.
# ---------------------------------------------------------------------------


def _emit_and_capture(emit) -> list[dict[str, object]]:
    """Run ``emit`` with structlog configured for JSON output and capture
    each line as a parsed JSON object."""
    buf = io.StringIO()
    configure_logging(level="DEBUG", json_output=True)
    # Replace the configured factory with one writing into our buffer
    # so we don't depend on stderr capture quirks across pytest plugins.
    structlog.configure(
        processors=structlog.get_config()["processors"],
        wrapper_class=structlog.get_config()["wrapper_class"],
        logger_factory=structlog.PrintLoggerFactory(file=buf),
        cache_logger_on_first_use=False,
    )
    with redirect_stderr(buf):
        emit()
    lines = [line for line in buf.getvalue().splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def test_log_line_includes_bound_ids() -> None:
    bind_request_context(
        tenant_id="t-1",
        event_id="e-1",
        review_id="r-1",
        trace_id="trace-1",
    )
    log = get_logger("app.test")
    records = _emit_and_capture(lambda: log.info("review.started"))
    assert records, "expected at least one emitted log line"
    rec = records[-1]
    assert rec["event"] == "review.started"
    assert rec["tenant_id"] == "t-1"
    assert rec["event_id"] == "e-1"
    assert rec["review_id"] == "r-1"
    assert rec["trace_id"] == "trace-1"
    assert rec["level"] == "info"
    assert "timestamp" in rec


def test_partial_context_only_includes_bound_ids() -> None:
    bind_request_context(tenant_id="t-1", trace_id="trace-1")
    log = get_logger("app.test")
    records = _emit_and_capture(lambda: log.info("ingress.received"))
    rec = records[-1]
    assert rec["tenant_id"] == "t-1"
    assert rec["trace_id"] == "trace-1"
    assert "event_id" not in rec
    assert "review_id" not in rec


def test_emitted_record_redacts_sensitive_kwargs() -> None:
    log = get_logger("app.test")
    records = _emit_and_capture(
        lambda: log.info(
            "gitlab.fetch",
            project_id=42,
            gitlab_token="glpat-redact-me",
            api_key="ak_redact_me",
            headers={"Authorization": "Bearer leak"},
        )
    )
    rec = records[-1]
    raw = json.dumps(rec)
    # Each sensitive key is redacted in place; nothing leaks anywhere.
    assert rec["gitlab_token"] == REDACTED_PLACEHOLDER
    assert rec["api_key"] == REDACTED_PLACEHOLDER
    assert rec["headers"]["Authorization"] == REDACTED_PLACEHOLDER
    assert "glpat-redact-me" not in raw
    assert "ak_redact_me" not in raw
    assert "Bearer leak" not in raw
    # Non-sensitive context survives.
    assert rec["project_id"] == 42


def test_clear_request_context_removes_ids() -> None:
    bind_request_context(tenant_id="t-1", event_id="e-1")
    clear_request_context()
    log = get_logger("app.test")
    records = _emit_and_capture(lambda: log.info("after.clear"))
    rec = records[-1]
    assert "tenant_id" not in rec
    assert "event_id" not in rec
