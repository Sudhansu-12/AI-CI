"""Smoke tests verifying the package layout from task 1.1 is importable.

These tests guarantee that the scaffolding from task 1.1 stays intact while
later tasks fill in real implementations. They MUST NOT be removed when
subpackages gain functionality; they should be updated as new symbols
become public.
"""

from __future__ import annotations

import importlib

import pytest

EXPECTED_SUBPACKAGES = (
    "app",
    "app.api",
    "app.analysis",
    "app.llm",
    "app.gitlab",
    "app.cost",
    "app.db",
    "app.workers",
    "app.secrets",
    "app.storage",
    "app.obs",
    "app.config",
)


@pytest.mark.parametrize("module_name", EXPECTED_SUBPACKAGES)
def test_subpackage_importable(module_name: str) -> None:
    module = importlib.import_module(module_name)
    assert module is not None


def test_app_version_is_pep440() -> None:
    import app

    parts = app.__version__.split(".")
    assert len(parts) >= 2
    assert all(p.isdigit() for p in parts[:2])
