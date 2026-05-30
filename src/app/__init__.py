"""ai-gitlab-pipeline-reviewer application package.

Top-level package for the AI-powered GitLab CI/CD Pipeline Reviewer.
Subpackages map 1:1 to the components in design.md § Overview:

* :mod:`app.api`       — FastAPI ingress, admin API, health endpoints.
* :mod:`app.analysis`  — YAML parser, rule engine, redactor, prompt builder.
* :mod:`app.llm`       — Provider-agnostic LLM client (Anthropic / OpenAI).
* :mod:`app.gitlab`    — GitLab REST client and review publisher.
* :mod:`app.cost`      — Cost ledger, budget enforcer, review cache.
* :mod:`app.db`        — SQLAlchemy models, sessions, RLS helpers.
* :mod:`app.workers`   — arq worker, ``run_review_job`` orchestrator.
* :mod:`app.secrets`   — Vault / KMS wrapper.
* :mod:`app.storage`   — Object-store wrapper for raw payloads and logs.
* :mod:`app.obs`       — Metrics, tracing, structured logging.
* :mod:`app.config`    — Pydantic-settings configuration loader.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
