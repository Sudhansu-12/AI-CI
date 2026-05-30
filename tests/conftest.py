"""Top-level pytest configuration and fixtures.

Subpackage-specific fixtures live in ``tests/<subpackage>/conftest.py``.
This file owns only project-wide concerns:

* Anchoring the asyncio event-loop policy used by ``pytest-asyncio``.
* Hypothesis profile selection (``dev`` for local, ``ci`` with more examples on CI).
* Common deterministic-clock and TMP fixtures used across the test suite.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from hypothesis import HealthCheck, Verbosity, settings

# ---------------------------------------------------------------------------
# Hypothesis profiles
# ---------------------------------------------------------------------------

settings.register_profile(
    "dev",
    max_examples=50,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    verbosity=Verbosity.normal,
)
settings.register_profile(
    "ci",
    max_examples=500,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
    verbosity=Verbosity.normal,
)
settings.register_profile(
    "debug",
    max_examples=10,
    deadline=None,
    verbosity=Verbosity.verbose,
)

settings.load_profile(os.getenv("HYPOTHESIS_PROFILE", "dev"))


# ---------------------------------------------------------------------------
# Project paths
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def project_root() -> Path:
    """Absolute path to the repository root."""
    return Path(__file__).resolve().parent.parent


@pytest.fixture
def tmp_workspace(tmp_path: Path) -> Iterator[Path]:
    """A fresh, isolated temp directory per test."""
    yield tmp_path


# ---------------------------------------------------------------------------
# Async / event-loop ergonomics (configured globally via pytest.ini_options).
# ---------------------------------------------------------------------------
# `asyncio_mode = "auto"` is set in pyproject.toml; no fixture wiring needed
# here. Subpackages that need a custom event loop scope should override it
# with their own conftest.
