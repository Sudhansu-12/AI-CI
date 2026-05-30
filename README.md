# AI-Powered GitLab CI/CD Pipeline Reviewer

Multi-tenant, asynchronous service that listens for GitLab webhook events,
runs a deterministic static rule engine over `.gitlab-ci.yml`, and uses an
LLM (Anthropic Claude or OpenAI) to produce schema-constrained semantic
reviews and plain-English failure explanations posted back to GitLab.

See [`.kiro/specs/ai-gitlab-pipeline-reviewer`](.kiro/specs/ai-gitlab-pipeline-reviewer/)
for the requirements, design, and task plan.

## Layout

```
src/app/
  api/            # FastAPI ingress, admin API, healthchecks
  analysis/       # parser, rules, redactor, prompt_builder, summarizer
  llm/            # provider-agnostic client + Anthropic / OpenAI implementations
  gitlab/         # REST client + publisher
  cost/           # ledger, cache, budget enforcer
  db/             # SQLAlchemy models, session, RLS helpers
  workers/        # arq worker, run_review_job, markdown renderer
  secrets/        # Vault wrapper
  storage/        # object-store wrapper
  obs/            # metrics, tracing, logging
  config.py       # pydantic-settings
tests/            # mirrors src/app
```

## Status

Task 1.1 (project skeleton) is in progress. Subsequent tasks land per
[`tasks.md`](.kiro/specs/ai-gitlab-pipeline-reviewer/tasks.md).
