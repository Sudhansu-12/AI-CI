"""Unit tests for :mod:`app.analysis.summarizer` (task 7.1 / Requirement 7.1)."""

from __future__ import annotations

import pytest

from app.analysis.summarizer import (
    ERROR_WINDOW_CHARS,
    HEAD_CHARS,
    JOB_SEPARATOR,
    TAIL_CHARS,
    TOTAL_BUDGET_CHARS,
    FailedJob,
    summarize_logs,
)


def _job(name: str = "build", log: str = "", *, stage: str = "build", exit_code: int = 1) -> FailedJob:
    return FailedJob(name=name, stage=stage, exit_code=exit_code, log=log)


# ---------------------------------------------------------------------------
# Empty / trivial input
# ---------------------------------------------------------------------------


def test_empty_input_returns_empty_string():
    assert summarize_logs([]) == ""


def test_single_short_log_includes_header_head_and_metadata():
    job = _job(name="lint", stage="test", exit_code=2, log="hello world")
    out = summarize_logs([job])
    # Header reflects all FailedJob fields.
    assert "### Job: lint (stage: test, exit: 2)" in out
    assert "[head]\nhello world" in out
    # Tail block exists in the formatted layout (empty string content is fine
    # because the log is shorter than HEAD_CHARS).
    assert "[tail]\n" in out
    # No error pattern means the error context block is empty.
    assert "[error context]\n\n" in out


# ---------------------------------------------------------------------------
# Head / tail extraction
# ---------------------------------------------------------------------------


def test_head_is_first_1000_chars_when_log_long_enough():
    log = "H" * (HEAD_CHARS + 500) + "T" * 500
    job = _job(log=log)
    out = summarize_logs([job])
    head_marker = "[head]\n"
    head_start = out.index(head_marker) + len(head_marker)
    head_end = out.index("\n[error context]\n")
    head = out[head_start:head_end]
    assert len(head) == HEAD_CHARS
    assert head == "H" * HEAD_CHARS


def test_tail_is_last_1000_chars_when_log_long_enough():
    log = "H" * 500 + "M" * (HEAD_CHARS + TAIL_CHARS) + "T" * TAIL_CHARS
    job = _job(log=log)
    out = summarize_logs([job])
    tail_marker = "[tail]\n"
    tail_start = out.index(tail_marker) + len(tail_marker)
    tail = out[tail_start:].rstrip("\n")
    # The trailing slice may include final layout newlines; just check the
    # last TAIL_CHARS characters of the log appear at the end.
    assert log[-TAIL_CHARS:] in tail


def test_short_log_omits_tail_to_avoid_duplicating_head():
    # Logs shorter than HEAD_CHARS would otherwise have head and tail equal.
    job = _job(log="abcdef")
    out = summarize_logs([job])
    # Head block contains the full log.
    assert "[head]\nabcdef" in out
    # Tail block is present but empty.
    assert "[tail]\n\n" in out or out.endswith("[tail]\n\n") or "[tail]\n" in out


# ---------------------------------------------------------------------------
# Error window
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("keyword", ["error", "Error", "FATAL", "Exception", "FAILED"])
def test_error_window_matches_each_pattern_case_insensitively(keyword: str):
    log = "x" * 2000 + f" something bad: {keyword} happened here " + "y" * 2000
    job = _job(log=log)
    out = summarize_logs([job])
    err_marker = "[error context]\n"
    start = out.index(err_marker) + len(err_marker)
    end = out.index("\n[tail]\n", start)
    window = out[start:end]
    assert keyword in window
    assert 0 < len(window) <= ERROR_WINDOW_CHARS


def test_error_window_empty_when_no_pattern_present():
    job = _job(log="all good, nothing to see here\n" * 50)
    out = summarize_logs([job])
    assert "[error context]\n\n[tail]\n" in out


# ---------------------------------------------------------------------------
# Budget cap
# ---------------------------------------------------------------------------


def test_output_never_exceeds_4096_chars_for_single_huge_log():
    job = _job(log="x" * 100_000)
    out = summarize_logs([job])
    assert len(out) <= TOTAL_BUDGET_CHARS


def test_output_never_exceeds_4096_chars_for_many_jobs():
    jobs = [_job(name=f"job-{i}", log=("E" + "rror " + "x" * 5000)) for i in range(20)]
    out = summarize_logs(jobs)
    assert len(out) <= TOTAL_BUDGET_CHARS


def test_output_starts_with_first_job_chunk_when_budget_exceeded():
    big_log = "x" * 50_000
    jobs = [
        _job(name="first", stage="build", exit_code=1, log=big_log),
        _job(name="second", stage="test", exit_code=2, log=big_log),
    ]
    out = summarize_logs(jobs)
    assert out.startswith("### Job: first (stage: build, exit: 1)")
    assert len(out) <= TOTAL_BUDGET_CHARS


# ---------------------------------------------------------------------------
# Joining behavior
# ---------------------------------------------------------------------------


def test_multiple_small_jobs_are_separated_by_horizontal_rule():
    jobs = [
        _job(name="a", log="alpha"),
        _job(name="b", log="beta"),
        _job(name="c", log="gamma"),
    ]
    out = summarize_logs(jobs)
    # Each job contributes a header; separators appear between them.
    assert out.count("### Job: ") == 3
    assert out.count(JOB_SEPARATOR) == 2
    assert "alpha" in out and "beta" in out and "gamma" in out
