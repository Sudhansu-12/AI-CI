"""Failure log summarizer (Algorithm 4 / Requirement 7.1).

Produces a compact, prompt-safe summary of one or more failed CI job logs.
For every failed job the summarizer extracts:

* a **head** of up to 1000 characters,
* an **error window** of up to 400 characters centered on the first match
  of any case-insensitive error pattern
  (``error``, ``fatal``, ``exception``, ``ERROR``, ``FAILED``),
* a **tail** of up to 1000 characters,

joins all per-job chunks with a ``\\n---\\n`` separator, and truncates the
final result to at most 4096 characters so the prompt builder can rely on
a hard upper bound regardless of how noisy the input logs are.

The accumulator loop preserves the design's invariant
``total_len(out) ≤ 4096 + per_job_chunk_size`` while iterating; the final
slice tightens that to ``len(result) ≤ 4096`` unconditionally.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

# ---------------------------------------------------------------------------
# Algorithm 4 budget constants (see design.md § Algorithms / Requirement 7.1).
# ---------------------------------------------------------------------------

HEAD_CHARS: Final[int] = 1000
TAIL_CHARS: Final[int] = 1000
ERROR_WINDOW_CHARS: Final[int] = 400
TOTAL_BUDGET_CHARS: Final[int] = 4096

#: Patterns scanned for the error window. Listed verbatim from the task
#: description; matching is case-insensitive so the lowercase and uppercase
#: variants in the list are equivalent at runtime.
ERROR_PATTERNS: Final[tuple[str, ...]] = (
    "error",
    "fatal",
    "exception",
    "ERROR",
    "FAILED",
)

_ERROR_REGEX: Final[re.Pattern[str]] = re.compile(
    "|".join(re.escape(p) for p in ERROR_PATTERNS),
    flags=re.IGNORECASE,
)

#: Separator between per-job chunks in the joined output.
JOB_SEPARATOR: Final[str] = "\n---\n"


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FailedJob:
    """A failed GitLab CI job and its raw log text.

    The summarizer treats ``log`` as already-decoded UTF-8; binary stripping
    is the responsibility of the GitLab fetcher upstream.
    """

    name: str
    stage: str
    exit_code: int
    log: str


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _extract_error_window(log: str, max_chars: int = ERROR_WINDOW_CHARS) -> str:
    """Return up to ``max_chars`` characters centered on the first error match.

    The window is anchored on the *first* match of :data:`_ERROR_REGEX` and is
    clipped to the bounds of ``log``. When the centered window would extend
    past the end of the log, it slides left so the returned slice is exactly
    ``min(max_chars, len(log))`` characters whenever a match exists.

    Returns the empty string when the log is empty, ``max_chars`` is
    non-positive, or no error pattern is found.
    """
    if not log or max_chars <= 0:
        return ""
    match = _ERROR_REGEX.search(log)
    if match is None:
        return ""

    half = max_chars // 2
    start = max(0, match.start() - half)
    end = min(len(log), start + max_chars)
    # Slide the window left if we hit the right boundary so we still return
    # up to max_chars when possible.
    if end - start < max_chars:
        start = max(0, end - max_chars)
    return log[start:end]


def _format_job_chunk(job: FailedJob) -> str:
    """Render a single failed job into the head / error / tail layout."""
    head = job.log[:HEAD_CHARS]
    # ``log[-TAIL_CHARS:]`` is safe for short logs (returns the whole string).
    # The pseudocode treats head and tail as independent extracts; potential
    # overlap on short logs is acceptable and bounded by HEAD + TAIL.
    tail = job.log[-TAIL_CHARS:] if len(job.log) > HEAD_CHARS else ""
    error_window = _extract_error_window(job.log)
    return (
        f"### Job: {job.name} (stage: {job.stage}, exit: {job.exit_code})\n"
        f"[head]\n{head}\n"
        f"[error context]\n{error_window}\n"
        f"[tail]\n{tail}\n"
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def summarize_logs(failed_jobs: list[FailedJob]) -> str:
    """Summarize a list of failed jobs into a string of at most 4096 chars.

    Implements Algorithm 4: per-job head/tail/error-window extraction, joined
    by ``JOB_SEPARATOR``, with an early break once the running concatenated
    length exceeds the 4096 budget and a final hard slice to enforce the
    bound regardless of input size.

    Args:
        failed_jobs: ordered list of :class:`FailedJob` values. An empty list
            yields the empty string.

    Returns:
        A summary string ``s`` with ``len(s) <= 4096``. When at least one job
        is provided, the summary is guaranteed to begin with the chunk for
        the first job (potentially truncated at the budget boundary).
    """
    chunks: list[str] = []
    running_total = 0

    for job in failed_jobs:
        chunk = _format_job_chunk(job)
        chunks.append(chunk)
        # Account for the separator that will be inserted between this chunk
        # and any prior chunk during ``str.join``.
        running_total += len(chunk) + (len(JOB_SEPARATOR) if len(chunks) > 1 else 0)
        if running_total > TOTAL_BUDGET_CHARS:
            # Budget exceeded: stop accumulating; the trailing slice below
            # enforces the strict ≤ 4096 postcondition.
            break

    joined = JOB_SEPARATOR.join(chunks)
    return joined[:TOTAL_BUDGET_CHARS]


__all__ = [
    "ERROR_PATTERNS",
    "ERROR_WINDOW_CHARS",
    "FailedJob",
    "HEAD_CHARS",
    "JOB_SEPARATOR",
    "TAIL_CHARS",
    "TOTAL_BUDGET_CHARS",
    "summarize_logs",
]
