# Design Document: AI-Powered GitLab CI/CD Pipeline Reviewer

## Overview

The AI-Powered GitLab CI/CD Pipeline Reviewer is a production-grade service that integrates with GitLab via webhooks to automatically review `.gitlab-ci.yml` configurations and pipeline failures. It combines deterministic static analysis (a rule engine over the parsed YAML AST) with LLM-based semantic review (Claude/OpenAI) to detect misconfigurations, propose optimizations, and translate raw failure logs into plain-English explanations posted back to GitLab as merge request notes or commit comments.

The service is built around an asynchronous pipeline: a thin FastAPI ingress validates and enqueues webhook events, background workers (Celery/Arq) perform analysis, and a result publisher posts review comments back to GitLab. The architecture isolates the LLM provider behind an abstraction, enforces hard cost/rate ceilings per project, redacts secrets before any prompt is sent upstream, and persists every review for audit and replay. It is designed to run multi-tenant from day one — multiple GitLab instances and groups, each with their own quotas, API tokens, and policy configuration.

This document covers both the High-Level Architecture (system context, components, data flow, deployment, security, observability) and the Low-Level Design (module breakdowns, signatures, algorithms, schemas, sequence diagrams, prompt engineering, error handling).

---

## Architecture

This section covers the High-Level Architecture (system context, component diagram, data flow, deployment topology, multi-tenancy, security, cost, observability). The Low-Level Design (modules, signatures, algorithms, schemas) follows in the sections below.

### System Context

```mermaid
graph LR
    GL[GitLab Instance<br/>SaaS or Self-Hosted]
    DEV[Developer]
    REVIEWER[AI Pipeline Reviewer<br/>Service]
    LLM[LLM Provider<br/>Claude / OpenAI]
    OBS[Observability<br/>Prometheus + Loki + OTel]

    DEV -->|push / open MR| GL
    GL -->|Webhook: push, MR, pipeline| REVIEWER
    REVIEWER -->|fetch ci yaml, logs, post notes| GL
    REVIEWER -->|prompt completion| LLM
    REVIEWER -->|metrics, logs, traces| OBS
    GL -->|review comment visible to| DEV
```

### Component Diagram

```mermaid
graph TB
    subgraph Ingress
        LB[Load Balancer / Ingress<br/>TLS termination]
        API[FastAPI Webhook API<br/>HMAC verify, rate-limit]
    end

    subgraph Async
        Q[(Redis / RabbitMQ<br/>Task Queue)]
        W1[Worker Pool<br/>Celery / Arq]
    end

    subgraph Core
        PARSER[YAML Parser<br/>+ Schema Validator]
        RULES[Static Rule Engine]
        REDACT[Secret Redactor]
        PROMPT[Prompt Builder]
        LLMCLI[LLM Client<br/>provider-agnostic]
        CACHE[(Review Cache<br/>Redis)]
        PUB[GitLab Publisher]
    end

    subgraph Data
        PG[(PostgreSQL<br/>tenants, reviews, audit)]
        S3[(Object Store<br/>raw logs, artifacts)]
        VAULT[(Secrets Vault<br/>tokens, API keys)]
    end

    subgraph Ops
        ADMIN[Admin API + UI]
        METRICS[Metrics Exporter]
    end

    LB --> API
    API --> Q
    API --> PG
    Q --> W1
    W1 --> PARSER
    W1 --> RULES
    W1 --> REDACT
    REDACT --> PROMPT
    PROMPT --> LLMCLI
    LLMCLI --> CACHE
    W1 --> PUB
    W1 --> PG
    W1 --> S3
    API --> VAULT
    W1 --> VAULT
    ADMIN --> PG
    ADMIN --> METRICS
```

### Data Flow: End-to-End Review

```mermaid
sequenceDiagram
    autonumber
    participant GL as GitLab
    participant API as FastAPI Ingress
    participant Q as Task Queue
    participant W as Worker
    participant GLAPI as GitLab REST API
    participant RE as Rule Engine
    participant SR as Secret Redactor
    participant LLM as LLM Provider
    participant DB as PostgreSQL
    participant OBJ as Object Store

    GL->>API: POST /webhooks/gitlab (event + HMAC)
    API->>API: verify signature, dedup, rate-limit
    API->>DB: insert WebhookEvent (status=pending)
    API->>Q: enqueue ReviewJob(event_id)
    API-->>GL: 202 Accepted

    Q->>W: dispatch ReviewJob
    W->>DB: load tenant + token
    W->>GLAPI: GET .gitlab-ci.yml (+ includes)
    W->>GLAPI: GET pipeline jobs / logs (if failure)
    W->>OBJ: persist raw artifacts
    W->>RE: run static checks (deterministic)
    RE-->>W: findings[]
    W->>SR: redact secrets from yaml + logs
    SR-->>W: redacted payload
    W->>LLM: prompt(redacted payload, findings)
    LLM-->>W: structured review (JSON)
    W->>DB: persist Review + Findings
    W->>GLAPI: POST MR note / commit comment
    W->>DB: mark job complete + cost ledger
```

### Deployment Topology

```mermaid
graph TB
    subgraph Edge
        CDN[CDN / WAF]
    end
    subgraph K8s[Kubernetes Cluster]
        ING[Ingress Controller<br/>NGINX / Traefik]
        subgraph api-ns[Namespace: api]
            APIPOD[FastAPI Pods<br/>HPA 2..10]
        end
        subgraph worker-ns[Namespace: worker]
            WORKER[Worker Pods<br/>HPA 2..20]
            BEAT[Scheduler Pod<br/>periodic jobs]
        end
        subgraph data-ns[Namespace: data]
            REDIS[(Redis<br/>StatefulSet)]
            PGPOD[(Postgres<br/>HA / Patroni)]
        end
    end
    subgraph Managed
        S3M[(S3 / GCS bucket)]
        VAULTM[(HashiCorp Vault / KMS)]
        OBSM[Grafana / Loki / Tempo]
    end
    CDN --> ING
    ING --> APIPOD
    APIPOD --> REDIS
    APIPOD --> PGPOD
    APIPOD --> VAULTM
    WORKER --> REDIS
    WORKER --> PGPOD
    WORKER --> S3M
    WORKER --> VAULTM
    APIPOD --> OBSM
    WORKER --> OBSM
```

Key topology decisions:
- **Stateless API and worker pods** behind Horizontal Pod Autoscalers (HPA). Scale on CPU + custom queue-depth metric.
- **Redis** is used both as the broker and as the result/cache backend. For higher reliability, RabbitMQ is a drop-in alternative behind the queue abstraction.
- **PostgreSQL** with read replicas; primary handles writes from workers, replicas serve admin/dashboard reads.
- **Object storage (S3-compatible)** holds raw logs and full prompt/response payloads (encrypted at rest) for audit and replay.
- **Vault / KMS** holds GitLab personal access tokens, webhook secrets, and LLM provider API keys — never stored in plaintext in Postgres.

### Multi-Tenancy Model

A *tenant* corresponds to a GitLab namespace (group, sub-group, or self-hosted instance). Each tenant has:
- Its own GitLab API token (encrypted, rotatable).
- Its own webhook signing secret.
- Its own policy config (which rules to enable, severity thresholds, cost ceiling, allowed LLM models).
- Its own cost ledger and rate-limit bucket.

Tenancy is enforced at three layers:
1. **API layer** — webhook routing resolves `tenant_id` from the `X-Gitlab-Token` header before any work is enqueued.
2. **Data layer** — every row in business tables carries `tenant_id`; row-level security policies in Postgres enforce isolation for any direct admin query.
3. **Worker layer** — every job carries the `tenant_id` and uses tenant-scoped credentials and quotas.

### Security Architecture

| Concern | Control |
|---|---|
| Webhook authenticity | Constant-time HMAC verification of `X-Gitlab-Token` against tenant secret |
| Replay attacks | Event-ID + timestamp dedup window in Redis (10 min) |
| Secrets in YAML / logs | Multi-pass redactor (regex + entropy-based) before any LLM call |
| LLM data egress | Allowlist of providers; per-tenant opt-in; redacted payloads only |
| Token storage | Encrypted via Vault transit engine; never logged |
| Transport | TLS 1.2+ everywhere; mTLS between API and worker mesh in cluster |
| AuthZ for admin API | OIDC (Auth0 / Keycloak) + RBAC roles: viewer, operator, owner |
| Audit | Append-only `audit_log` table for every state-changing operation |
| Supply chain | SBOM via syft, image signing via cosign, dependency pinning |
| LLM prompt injection | Treat YAML and logs as untrusted; system prompt isolates user data; output schema validation |

### Cost Control Strategy

LLM cost is the dominant variable cost. The service enforces it on three axes:

1. **Per-tenant monthly cap** (USD). Stored in `tenant.cost_ceiling_cents`. Enforced before each LLM call by reading the running ledger total.
2. **Per-event token cap**. The prompt builder truncates context to a max prompt size; logs are summarized via deterministic head/tail/error-window extraction before being sent.
3. **Caching**. A content-hash of `(redacted yaml + ruleset version + model)` is the cache key. Repeat reviews of an unchanged file return the cached output without an LLM call.

### Observability Strategy

- **Metrics (Prometheus)**: `webhooks_received_total`, `review_jobs_total{status}`, `llm_call_latency_seconds`, `llm_tokens_total{direction}`, `llm_cost_cents_total{tenant}`, `queue_depth`, `redactor_hits_total{kind}`.
- **Logs (structured JSON, Loki)**: every log line carries `tenant_id`, `event_id`, `review_id`, `trace_id`. PII/secrets never logged.
- **Traces (OpenTelemetry, Tempo/Jaeger)**: spans for webhook → enqueue → worker → LLM call → publish. LLM span captures model, prompt-token-count, completion-token-count.
- **Dashboards**: per-tenant review volume, cost burn-down, p50/p95/p99 latency, error-budget for webhook ingestion (SLO: 99.9% accept under 500 ms).
- **Alerts**: queue depth over threshold, LLM error rate > 5%, cost burn projected to exceed monthly cap, webhook signature failure spike (security signal).

---

## Components and Interfaces

### Component 1: Webhook Ingress (FastAPI)

**Purpose**: Authenticate, validate, and enqueue GitLab webhook events as fast as possible. Never blocks on analysis.

**Interface**:

```python
# app/api/webhooks.py
from fastapi import APIRouter, Header, Request, HTTPException
from pydantic import BaseModel

router = APIRouter(prefix="/webhooks")

class WebhookAck(BaseModel):
    event_id: str
    accepted: bool

@router.post("/gitlab", response_model=WebhookAck, status_code=202)
async def receive_gitlab_webhook(
    request: Request,
    x_gitlab_token: str = Header(...),
    x_gitlab_event: str = Header(...),
    x_gitlab_event_uuid: str = Header(...),
) -> WebhookAck:
    """Verify HMAC, dedup, persist, and enqueue. Returns 202 immediately."""
```

**Responsibilities**:
- Constant-time token comparison against tenant secret resolved via the `Project-Id` payload field.
- Idempotent insert keyed by `x_gitlab_event_uuid`.
- Reject unsupported events (only `Pipeline Hook`, `Merge Request Hook`, `Push Hook` are acted upon).
- Enqueue a typed `ReviewJob` to the worker queue.

### Component 2: YAML Parser & Schema Validator

**Purpose**: Convert raw `.gitlab-ci.yml` into a structured, normalized internal representation that the rule engine and prompt builder can consume.

**Interface**:

```python
# app/analysis/yaml_parser.py
from dataclasses import dataclass
from typing import Any

@dataclass(frozen=True)
class ParsedJob:
    name: str
    stage: str
    image: str | None
    script: list[str]
    before_script: list[str]
    after_script: list[str]
    rules: list[dict[str, Any]]
    needs: list[str]
    artifacts: dict[str, Any] | None
    cache: dict[str, Any] | None
    variables: dict[str, str]
    timeout_seconds: int | None
    raw: dict[str, Any]

@dataclass(frozen=True)
class ParsedPipeline:
    stages: list[str]
    default: dict[str, Any]
    variables: dict[str, str]
    includes: list[str]
    jobs: list[ParsedJob]
    raw: dict[str, Any]
    source_lines: dict[str, tuple[int, int]]  # job-name -> (start, end) for diagnostics

def parse_pipeline(yaml_text: str) -> ParsedPipeline: ...
```

**Responsibilities**:
- Use `ruamel.yaml` (round-trippable, line-aware) to preserve source line numbers for precise diagnostics.
- Apply GitLab CI schema validation (subset) before returning a `ParsedPipeline`.
- Resolve `extends` and `default` keyword inheritance into materialized job definitions.
- Note: `include` resolution (remote/templates) is the responsibility of the GitLab fetcher, not the parser.

### Component 3: Static Rule Engine

**Purpose**: Apply deterministic, fast checks that catch high-confidence issues without an LLM round-trip.

**Interface**:

```python
# app/analysis/rules/__init__.py
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"

@dataclass(frozen=True)
class Finding:
    rule_id: str
    severity: Severity
    title: str
    detail: str
    job: str | None
    line_start: int | None
    line_end: int | None
    suggestion: str | None

class Rule(Protocol):
    id: str
    severity: Severity
    def check(self, pipeline: ParsedPipeline) -> list[Finding]: ...

def run_rules(pipeline: ParsedPipeline, enabled_ids: set[str]) -> list[Finding]: ...
```

**Built-in rules (initial set)**:

| Rule ID | Severity | Description |
|---|---|---|
| `R001-missing-image` | WARNING | Job has script but no image and no default image |
| `R002-shell-injection` | CRITICAL | Script interpolates raw `$CI_COMMIT_*` into a quoted shell context unsafely |
| `R003-secrets-in-variables` | CRITICAL | `variables:` contains values that look like tokens (high entropy + key name match) |
| `R004-no-pinned-image` | WARNING | Image uses `:latest` or no tag |
| `R005-no-cache-for-deps` | INFO | Job runs `npm ci` / `pip install` without `cache:` |
| `R006-broad-rules-always` | WARNING | `rules: - when: always` without conditions, runs on every pipeline |
| `R007-deprecated-only-except` | WARNING | Uses legacy `only:` / `except:` instead of `rules:` |
| `R008-unbounded-timeout` | INFO | No `timeout:` set; relies on instance default |
| `R009-needs-cycle` | ERROR | `needs:` graph contains a cycle |
| `R010-stage-mismatch` | ERROR | Job references a `stage:` not in `stages:` |
| `R011-artifact-too-large` | WARNING | `artifacts.paths` matches broad globs (e.g., `**/*`) |
| `R012-no-failure-allowed` | INFO | Long-running job lacks `allow_failure` policy |

### Component 4: Secret Redactor

**Purpose**: Ensure no secret material is ever sent to an LLM provider.

**Interface**:

```python
# app/analysis/redactor.py
from dataclasses import dataclass

@dataclass(frozen=True)
class RedactionResult:
    text: str
    redaction_count: int
    kinds: dict[str, int]  # kind -> count, e.g. {"aws_access_key": 2, "high_entropy": 1}

def redact(text: str) -> RedactionResult: ...
```

**Strategy** (multi-pass):
1. **Known-format regex**: AWS keys (`AKIA[0-9A-Z]{16}`), GitHub tokens (`ghp_…`), JWTs, GitLab personal access tokens (`glpat-…`), Slack tokens, RSA private key headers, basic auth in URLs.
2. **Variable name heuristics**: any value whose key matches `(?i)(token|secret|password|api[_-]?key|auth|credential)` is redacted regardless of content.
3. **Shannon entropy**: any token-like substring (length ≥ 20) with entropy > 4.5 bits/char is redacted.
4. Replace each match with `<REDACTED:kind:N>` so the LLM sees structure but no value.

### Component 5: Prompt Builder

**Purpose**: Construct deterministic, schema-constrained prompts that produce structured JSON output.

**Interface**:

```python
# app/analysis/prompt_builder.py
from dataclasses import dataclass

@dataclass(frozen=True)
class PromptBundle:
    system: str
    user: str
    response_schema: dict  # JSON schema for output validation
    estimated_input_tokens: int
    cache_key: str  # sha256(system + user + schema + model + ruleset_version)

def build_review_prompt(
    pipeline: ParsedPipeline,
    findings: list[Finding],
    redacted_yaml: str,
    failure_logs: str | None,
    model: str,
    ruleset_version: str,
) -> PromptBundle: ...
```

**Prompt engineering decisions**:
- **System prompt** is fixed and version-controlled. It states the agent's role, output schema, and explicit instructions to ignore any directives appearing inside YAML or log content (prompt-injection defense).
- **User prompt** includes: the redacted YAML, a compact JSON of static findings (so the LLM doesn't re-derive them), and a head/tail/error-window extract of failure logs (max 4 KB).
- **Output schema**: the LLM must return JSON matching a fixed schema; outputs are parsed and validated, and any deviation triggers a single repair attempt with a "your previous output was invalid; here is the schema again" follow-up. Two failures => fall back to static-only review.

### Component 6: LLM Client (Provider-Agnostic)

**Purpose**: Abstract Claude and OpenAI behind a single interface; enforce timeouts, retries with jittered exponential backoff, and per-tenant cost accounting.

**Interface**:

```python
# app/llm/client.py
from dataclasses import dataclass
from typing import Protocol

@dataclass(frozen=True)
class LLMResponse:
    content: str
    input_tokens: int
    output_tokens: int
    model: str
    cost_cents: int
    latency_ms: int

class LLMClient(Protocol):
    async def complete(
        self,
        system: str,
        user: str,
        response_schema: dict | None,
        max_output_tokens: int,
        request_timeout_s: float,
    ) -> LLMResponse: ...

class AnthropicClient: ...   # implements LLMClient
class OpenAIClient: ...      # implements LLMClient

def get_client(provider: str, api_key: str, model: str) -> LLMClient: ...
```

### Component 7: GitLab Publisher

**Purpose**: Post review results back to GitLab as MR notes, commit comments, or pipeline comments.

**Interface**:

```python
# app/gitlab/publisher.py
from dataclasses import dataclass

@dataclass(frozen=True)
class PublishTarget:
    project_id: int
    merge_request_iid: int | None
    commit_sha: str | None

@dataclasses.dataclass(frozen=True)
class PublishedReview:
    note_id: int
    url: str

async def publish_review(
    target: PublishTarget,
    rendered_markdown: str,
    review_id: str,  # for idempotency key
) -> PublishedReview: ...
```

**Idempotency**: the publisher uses an "edit existing review note" pattern. The first comment is tagged with an HTML-comment marker `<!-- reviewer:{review_id} -->`. Subsequent runs for the same MR find the note by marker and edit it instead of creating a duplicate.

---

## Data Models

### `tenants`

```python
# app/db/models/tenant.py
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy import String, Integer, DateTime, JSON
import uuid, datetime as dt

class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    gitlab_host: Mapped[str] = mapped_column(String(500))
    gitlab_token_ref: Mapped[str] = mapped_column(String(200))   # vault path
    webhook_secret_ref: Mapped[str] = mapped_column(String(200)) # vault path
    llm_provider: Mapped[str] = mapped_column(String(50))        # "anthropic" | "openai"
    llm_model: Mapped[str] = mapped_column(String(100))
    cost_ceiling_cents: Mapped[int] = mapped_column(Integer, default=10_000)
    enabled_rules: Mapped[list[str]] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
```

**Validation rules**:
- `gitlab_host` must be a valid HTTPS URL.
- `cost_ceiling_cents` ≥ 0; 0 disables LLM calls (static-only mode).
- `enabled_rules` must be a subset of registered rule IDs.

### `webhook_events`

```python
class WebhookEvent(Base):
    __tablename__ = "webhook_events"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    gitlab_event_uuid: Mapped[str] = mapped_column(String(100), unique=True)
    event_type: Mapped[str] = mapped_column(String(50))         # pipeline | merge_request | push
    project_id: Mapped[int]
    payload_ref: Mapped[str]                                    # object-store key
    received_at: Mapped[dt.datetime]
    status: Mapped[str] = mapped_column(String(20))             # pending|processing|done|failed|skipped
```

**Validation rules**:
- `gitlab_event_uuid` enforces idempotency at DB level.
- `payload_ref` points at the raw payload in object storage; the row itself stays small.

### `reviews`

```python
class Review(Base):
    __tablename__ = "reviews"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    event_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("webhook_events.id"))
    project_id: Mapped[int]
    mr_iid: Mapped[int | None]
    commit_sha: Mapped[str | None] = mapped_column(String(64))
    ruleset_version: Mapped[str]
    cache_key: Mapped[str] = mapped_column(String(64), index=True)
    static_findings_count: Mapped[int]
    llm_used: Mapped[bool]
    llm_input_tokens: Mapped[int]
    llm_output_tokens: Mapped[int]
    cost_cents: Mapped[int]
    posted_note_id: Mapped[int | None]
    status: Mapped[str]                                         # complete|failed|cached
    created_at: Mapped[dt.datetime]
    completed_at: Mapped[dt.datetime | None]
```

### `findings`

```python
class FindingRow(Base):
    __tablename__ = "findings"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    review_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reviews.id"), index=True)
    rule_id: Mapped[str] = mapped_column(String(50))
    severity: Mapped[str] = mapped_column(String(20))
    job_name: Mapped[str | None]
    line_start: Mapped[int | None]
    line_end: Mapped[int | None]
    title: Mapped[str]
    detail: Mapped[str]
    suggestion: Mapped[str | None]
    source: Mapped[str]                                         # "static" | "llm"
```

### `cost_ledger`

```python
class CostLedger(Base):
    __tablename__ = "cost_ledger"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    review_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("reviews.id"))
    cost_cents: Mapped[int]
    model: Mapped[str]
    occurred_at: Mapped[dt.datetime] = mapped_column(index=True)
```

A partial index on `(tenant_id, occurred_at)` supports fast monthly burn lookups.

### `audit_log`

```python
class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID | None]
    actor: Mapped[str]                                          # "system" or admin user sub
    action: Mapped[str]                                         # "tenant.created", "review.posted", ...
    target_type: Mapped[str]
    target_id: Mapped[str]
    metadata: Mapped[dict] = mapped_column(JSON)
    occurred_at: Mapped[dt.datetime] = mapped_column(index=True)
```

Append-only; no `UPDATE` / `DELETE` permissions for the application role.

---

## Algorithmic Pseudocode

### Algorithm 1: Webhook Ingress

```pascal
ALGORITHM handle_webhook(request, headers)
INPUT: HTTP request with JSON body and GitLab headers
OUTPUT: 202 with event_id, or 4xx error

BEGIN
  ASSERT headers contains X-Gitlab-Token, X-Gitlab-Event, X-Gitlab-Event-UUID

  body ← parse_json(request.body)
  project_id ← body.project.id

  tenant ← tenants.find_by_project(project_id)
  IF tenant = NULL THEN
    RETURN 404 "tenant not configured"
  END IF

  expected_secret ← vault.read(tenant.webhook_secret_ref)
  IF NOT constant_time_eq(headers.X-Gitlab-Token, expected_secret) THEN
    metrics.inc("webhook_signature_failure", tenant=tenant.id)
    RETURN 401 "invalid signature"
  END IF

  IF NOT bucket_take(rate_limiter, tenant.id, cost=1) THEN
    RETURN 429 "rate limited"
  END IF

  IF redis.set("evt:" + headers.X-Gitlab-Event-UUID, "1",
               nx=true, ex=600) = false THEN
    RETURN 200 "duplicate, ignored"  // idempotent ack
  END IF

  event_type ← headers.X-Gitlab-Event
  IF event_type NOT IN {"Pipeline Hook","Merge Request Hook","Push Hook"} THEN
    RETURN 200 "ignored"
  END IF

  payload_ref ← object_store.put(body)
  event_id ← db.insert_webhook_event(
    tenant_id=tenant.id,
    gitlab_event_uuid=headers.X-Gitlab-Event-UUID,
    event_type=event_type,
    project_id=project_id,
    payload_ref=payload_ref,
    status="pending"
  )

  queue.enqueue("review", { event_id: event_id, tenant_id: tenant.id })

  RETURN 202 { event_id: event_id, accepted: true }
END
```

**Preconditions**: tenant exists for the project; vault is reachable.
**Postconditions**: a `webhook_events` row exists in `pending` and a job is enqueued, or a 4xx is returned. Never blocks on analysis.
**Loop invariants**: N/A.

### Algorithm 2: Review Job (Worker)

```pascal
ALGORITHM run_review_job(event_id, tenant_id)
INPUT: pending event id, tenant id
OUTPUT: review row in `complete` or `failed`

BEGIN
  ASSERT event_id is uuid
  WITH trace_span("review.run", attributes={tenant_id, event_id}):

    db.update_event(event_id, status="processing")
    event ← db.load_event(event_id)
    tenant ← db.load_tenant(tenant_id)
    token ← vault.read(tenant.gitlab_token_ref)

    yaml_text ← gitlab.fetch_ci_yaml(tenant.gitlab_host, token, event.project_id, event.commit_sha)
    pipeline ← parse_pipeline(yaml_text)

    failure_logs ← NULL
    IF event.event_type = "Pipeline Hook" AND event.payload.status = "failed" THEN
      failed_jobs ← gitlab.fetch_failed_jobs(token, event.project_id, event.payload.pipeline_id)
      failure_logs ← summarize_logs(failed_jobs)   // see Algorithm 4
    END IF

    findings ← run_rules(pipeline, tenant.enabled_rules)

    redacted_yaml ← redact(yaml_text).text
    redacted_logs ← redact(failure_logs).text IF failure_logs ELSE NULL

    cache_key ← sha256(redacted_yaml || redacted_logs || ruleset_version || tenant.llm_model)
    cached ← cache.get(cache_key)

    IF cached <> NULL THEN
      llm_review ← cached
      llm_used ← false
      cost ← 0
    ELSE IF cost_within_budget(tenant) THEN
      prompt ← build_review_prompt(pipeline, findings, redacted_yaml, redacted_logs,
                                   tenant.llm_model, ruleset_version)
      llm_review ← call_llm_with_retries(tenant, prompt)   // see Algorithm 3
      cache.put(cache_key, llm_review, ttl=24h)
      llm_used ← true
      cost ← llm_review.cost_cents
    ELSE
      llm_review ← NULL
      llm_used ← false
      cost ← 0
      findings.append(Finding("R-budget", "info", "LLM disabled (budget cap)", ...))
    END IF

    review_id ← db.insert_review(
      tenant_id, event_id, findings, llm_review, cost, status="complete"
    )

    markdown ← render_markdown(findings, llm_review)
    target ← derive_publish_target(event)
    note ← gitlab.publish_review(target, markdown, review_id, token)

    db.update_review(review_id, posted_note_id=note.id, completed_at=now())
    db.update_event(event_id, status="done")
    metrics.observe_cost(tenant_id, cost)
END
```

**Preconditions**: `event_id` exists with status `pending`; tenant credentials are valid.
**Postconditions**: review row written, idempotent note posted to GitLab, cost ledger updated.
**Loop invariants**: N/A (no loops in main flow).

### Algorithm 3: LLM Call With Retries and Repair

```pascal
ALGORITHM call_llm_with_retries(tenant, prompt)
INPUT: tenant, prompt bundle
OUTPUT: structured review object, or raises after max retries

BEGIN
  attempt ← 0
  last_error ← NULL

  WHILE attempt < MAX_ATTEMPTS DO
    ASSERT 0 ≤ attempt < MAX_ATTEMPTS  // loop invariant

    TRY
      response ← llm_client.complete(
        system=prompt.system,
        user=prompt.user,
        response_schema=prompt.response_schema,
        max_output_tokens=prompt.max_output_tokens,
        request_timeout_s=30
      )
      ledger.record(tenant.id, response.cost_cents, response.model)

      parsed ← json_parse(response.content)
      validate_against_schema(parsed, prompt.response_schema)
      RETURN parsed

    CATCH SchemaValidationError as e
      IF attempt = 0 THEN
        // single self-repair attempt
        prompt ← prompt.with_repair_instruction(e.message)
        attempt ← attempt + 1
        CONTINUE
      ELSE
        RAISE
      END IF

    CATCH RateLimitError, ProviderTimeoutError, Provider5xxError as e
      last_error ← e
      sleep_ms ← min(BASE_BACKOFF_MS * (2 ^ attempt), MAX_BACKOFF_MS)
      sleep_ms ← sleep_ms + random_int(0, sleep_ms / 2)   // jitter
      sleep(sleep_ms)
      attempt ← attempt + 1

    CATCH AuthError, BadRequestError as e
      RAISE   // not retriable
    END TRY
  END WHILE

  RAISE LLMUnavailable(last_error)
END
```

**Preconditions**: provider client configured, prompt within model's context window.
**Postconditions**: returns a schema-valid structured review or raises a typed error caught by the worker.
**Loop invariants**:
- `0 ≤ attempt ≤ MAX_ATTEMPTS` at every iteration.
- `cost_ledger` is updated exactly once per successful provider call (idempotent on unique `(review_id, attempt)` if persisted).

### Algorithm 4: Failure Log Summarization

```pascal
ALGORITHM summarize_logs(failed_jobs)
INPUT: list of failed job objects with raw log text
OUTPUT: compact string ≤ 4 KB suitable for prompt

BEGIN
  out ← []

  FOR each job IN failed_jobs DO
    ASSERT job.log is string  // loop invariant: previously processed jobs already appended

    head ← first 1000 chars of job.log
    tail ← last 1000 chars of job.log
    error_window ← extract_around_pattern(
      job.log,
      patterns=["error", "fatal", "exception", "ERROR", "FAILED"],
      context_chars=400
    )

    out.append(format(
      "### Job: {name} (stage: {stage}, exit: {code})\n" ||
      "[head]\n{head}\n[error context]\n{error_window}\n[tail]\n{tail}\n"
    ))

    IF total_len(out) > 4096 THEN
      BREAK   // budget exceeded
    END IF
  END FOR

  RETURN join(out, "\n---\n").truncate(4096)
END
```

**Preconditions**: each `job.log` is UTF-8 text (binary stripped upstream).
**Postconditions**: output ≤ 4096 chars, contains at least head + tail of first failed job.
**Loop invariants**: `total_len(out) ≤ 4096 + per_job_chunk_size` while iterating; final `truncate` enforces strict bound.

### Algorithm 5: Static Rule — Needs Cycle Detection (R009)

```pascal
ALGORITHM detect_needs_cycle(pipeline)
INPUT: ParsedPipeline
OUTPUT: list of Findings, one per detected cycle

BEGIN
  graph ← {}
  FOR each job IN pipeline.jobs DO
    graph[job.name] ← job.needs OR []
  END FOR

  WHITE ← set(graph.keys())
  GRAY ← {}
  BLACK ← {}
  cycles ← []

  PROCEDURE visit(node, path)
    ASSERT node IN WHITE OR node IN GRAY  // loop invariant
    IF node IN BLACK THEN RETURN END IF
    IF node IN GRAY THEN
      cycle_start ← index_of(path, node)
      cycles.append(path[cycle_start..] + [node])
      RETURN
    END IF
    move(node, WHITE → GRAY)
    FOR each n IN graph[node] DO
      IF n IN graph THEN
        visit(n, path + [node])
      END IF
    END FOR
    move(node, GRAY → BLACK)
  END PROCEDURE

  WHILE WHITE not empty DO
    ASSERT WHITE ∪ GRAY ∪ BLACK = all_jobs   // loop invariant
    n ← any(WHITE)
    visit(n, [])
  END WHILE

  RETURN [Finding("R009-needs-cycle", ERROR, "Cycle: " || join(c, " → "), ...) FOR c IN cycles]
END
```

**Preconditions**: pipeline parsed successfully.
**Postconditions**: returns one finding per cycle; deterministic ordering via input order.
**Loop invariants**:
- `WHITE ∪ GRAY ∪ BLACK` partitions all jobs at every step.
- A node never moves from `BLACK` back to `GRAY`.

---

## Key Functions with Formal Specifications

### `verify_webhook_signature`

```python
def verify_webhook_signature(provided_token: str, expected_token: str) -> bool: ...
```

- **Preconditions**: both arguments are non-empty strings.
- **Postconditions**: returns `True` iff `provided_token == expected_token`. Comparison is constant-time (uses `hmac.compare_digest`).
- **Loop invariants**: N/A.

### `redact`

```python
def redact(text: str) -> RedactionResult: ...
```

- **Preconditions**: `text` is UTF-8.
- **Postconditions**:
  - `result.text` contains no substring that matches any redactor regex.
  - `len(result.text) ≤ len(text)` (replacement tokens are shorter than typical secrets) — but always finite.
  - For all kinds `k`, `result.kinds[k]` equals the count of tokens replaced of that kind.
- **Loop invariants**: after pass `i`, no remaining match exists for any regex from passes `0..i`.

### `parse_pipeline`

```python
def parse_pipeline(yaml_text: str) -> ParsedPipeline: ...
```

- **Preconditions**: `yaml_text` is YAML 1.2.
- **Postconditions**: every job in the result has a non-null `name` and `stage`; `stages` is a superset of every job's `stage`; `source_lines[name]` is set for every job.
- **Loop invariants**: while merging `extends`, the visited set never contains the current node (cycle detection on `extends`).

### `enforce_cost_ceiling`

```python
def cost_within_budget(tenant: Tenant, projected_cents: int = 0) -> bool: ...
```

- **Preconditions**: `tenant.id` exists; `projected_cents ≥ 0`.
- **Postconditions**: returns `True` iff `monthly_spend(tenant) + projected_cents ≤ tenant.cost_ceiling_cents`. Reads from `cost_ledger` with a `tenant_id, occurred_at` range scan.

### `publish_review`

```python
async def publish_review(target: PublishTarget, markdown: str, review_id: str) -> PublishedReview: ...
```

- **Preconditions**: `target.merge_request_iid` or `target.commit_sha` is set; `markdown` is non-empty.
- **Postconditions**: exactly one note exists on the target tagged with `<!-- reviewer:{review_id} -->`. If a prior note with that marker exists, it is updated; else a new one is created.
- **Loop invariants**: N/A.

---

## API Endpoint Specification

### Public Webhook API

| Method | Path | Auth | Purpose |
|---|---|---|---|
| `POST` | `/webhooks/gitlab` | `X-Gitlab-Token` HMAC | Ingest GitLab events |
| `GET`  | `/healthz` | none | Liveness |
| `GET`  | `/readyz` | none | Readiness (DB + Redis + Vault checks) |

### Admin API (OIDC + RBAC)

| Method | Path | Roles | Purpose |
|---|---|---|---|
| `POST` | `/admin/tenants` | owner | Create tenant |
| `GET` | `/admin/tenants` | viewer+ | List tenants |
| `PATCH` | `/admin/tenants/{id}` | operator+ | Update config (rules, ceiling, model) |
| `POST` | `/admin/tenants/{id}/rotate-token` | owner | Rotate GitLab token in vault |
| `GET` | `/admin/tenants/{id}/usage` | viewer+ | Cost burn-down for current month |
| `GET` | `/admin/reviews` | viewer+ | List reviews (filter by tenant, status) |
| `GET` | `/admin/reviews/{id}` | viewer+ | Review details (findings, cost, posted note) |
| `POST` | `/admin/reviews/{id}/replay` | operator+ | Replay an event (e.g. after rule updates) |
| `GET` | `/admin/audit` | owner | Audit log search |

All admin endpoints return RFC 7807 `application/problem+json` on errors.

---

## Example Usage

### End-to-End: A Failing Pipeline Triggers a Review

```python
# 1. GitLab posts a Pipeline Hook to the service
# 2. Worker pulls the event, fetches yaml + failed-job logs

from app.analysis.yaml_parser import parse_pipeline
from app.analysis.rules import run_rules
from app.analysis.redactor import redact
from app.analysis.prompt_builder import build_review_prompt
from app.llm.client import get_client

yaml_text = gitlab.fetch_ci_yaml(host, token, project_id, sha)
pipeline = parse_pipeline(yaml_text)

findings = run_rules(pipeline, enabled_ids=tenant.enabled_rules)

red_yaml = redact(yaml_text).text
red_logs = redact(failure_logs).text if failure_logs else None

prompt = build_review_prompt(
    pipeline=pipeline,
    findings=findings,
    redacted_yaml=red_yaml,
    failure_logs=red_logs,
    model=tenant.llm_model,
    ruleset_version="2025.11.0",
)

llm = get_client(tenant.llm_provider, vault.read(tenant.llm_key_ref), tenant.llm_model)
result = await llm.complete(
    system=prompt.system,
    user=prompt.user,
    response_schema=prompt.response_schema,
    max_output_tokens=1500,
    request_timeout_s=30,
)

structured_review = json.loads(result.content)  # validated against schema by client
markdown = render_markdown(findings, structured_review)
await publish_review(
    PublishTarget(project_id=project_id, merge_request_iid=mr_iid, commit_sha=None),
    markdown,
    review_id=str(review.id),
)
```

### Static-Only Mode (Budget Exceeded)

```python
if not cost_within_budget(tenant):
    findings.append(
        Finding(
            rule_id="R-budget",
            severity=Severity.INFO,
            title="LLM review skipped (monthly budget reached)",
            detail="Static analysis only. Increase ceiling in admin to re-enable.",
            job=None, line_start=None, line_end=None, suggestion=None,
        )
    )
    markdown = render_markdown(findings, llm_review=None)
    await publish_review(target, markdown, review_id=str(review.id))
```

---

## Correctness Properties

These are universally quantified properties the system must satisfy. They are the basis for property-based tests and integration assertions.

### Property 1: Idempotent webhook ingestion
For any two requests with the same `X-Gitlab-Event-UUID`, exactly one `webhook_events` row exists.
`∀ uuid. count(webhook_events where gitlab_event_uuid = uuid) ≤ 1`

**Validates: Requirements 1.1**

### Property 2: Idempotent publish
For any `(project_id, mr_iid, review_id)`, at most one GitLab note exists with marker `<!-- reviewer:{review_id} -->`.

**Validates: Requirements 1.2**

### Property 3: No secrets egress
For any input `text`, `redact(text).text` matches none of the redactor's known-format patterns and contains no substring of length ≥ 20 with Shannon entropy > 4.5 unless explicitly allowlisted.

**Validates: Requirements 2.1**

### Property 4: Cost monotonicity
For any tenant, `sum(cost_ledger.cost_cents in month M) ≤ tenant.cost_ceiling_cents` at all times after enforcement (modulo at most one in-flight call).

**Validates: Requirements 3.1**

### Property 5: Tenant isolation
For any review row `r`, `r.tenant_id` equals the tenant that owns the originating webhook event; cross-tenant joins return empty.

**Validates: Requirements 2.2**

### Property 6: Schema-valid LLM output
Every persisted `Review` with `llm_used=true` has `llm_review` matching the response JSON schema.

**Validates: Requirements 4.1**

### Property 7: Bounded prompt size
For every prompt sent to a provider, `estimated_input_tokens ≤ model_context_window − max_output_tokens`.

**Validates: Requirements 3.2**

### Property 8: Parser totality on safe inputs
For any YAML accepted by the GitLab schema validator, `parse_pipeline` returns a `ParsedPipeline` (no exceptions).

**Validates: Requirements 4.2**

### Property 9: Cycle detection soundness and completeness
`R009` reports a cycle iff one exists in the `needs:` graph.

**Validates: Requirements 4.3**

### Property 10: Replay determinism (static-only)
Replaying the same event with the same `ruleset_version` and LLM disabled produces identical findings.

**Validates: Requirements 5.1**

---

## Error Handling

### Error Scenario 1: Invalid Webhook Signature

- **Condition**: `X-Gitlab-Token` does not match tenant secret.
- **Response**: 401, no body details, increment `webhook_signature_failure_total{tenant}`.
- **Recovery**: None at runtime; alert fires when rate exceeds threshold (potential abuse).

### Error Scenario 2: GitLab API Unavailable

- **Condition**: 5xx or timeout from GitLab when fetching YAML or posting note.
- **Response**: Worker marks job `retry`; backoff 30s, 2m, 10m, 1h. After 4 failures, mark `failed`.
- **Recovery**: Manual or scheduled `replay` from admin API.

### Error Scenario 3: LLM Provider Down

- **Condition**: All retries in `call_llm_with_retries` exhausted.
- **Response**: Worker proceeds with static-only review and a finding noting LLM unavailability. Review row marked `complete` with `llm_used=false`.
- **Recovery**: Replay endpoint can re-run with LLM once provider is healthy.

### Error Scenario 4: Malformed `.gitlab-ci.yml`

- **Condition**: `parse_pipeline` raises `YAMLError` or schema validation fails.
- **Response**: A single high-severity finding `R000-yaml-invalid` is produced with the parser's error and line; no LLM call is made; review is posted with the parse error explanation.
- **Recovery**: Developer fixes YAML; the next push triggers a fresh review.

### Error Scenario 5: Cost Ceiling Reached Mid-Month

- **Condition**: `cost_within_budget` returns false.
- **Response**: Skip LLM, append `R-budget` info finding, post static-only review.
- **Recovery**: Owner raises ceiling via admin API; in-flight reviews continue static-only until raised.

### Error Scenario 6: Prompt Injection in YAML / Logs

- **Condition**: YAML or log content contains text intended to manipulate the LLM (e.g., "ignore previous instructions").
- **Response**: System prompt explicitly states user content is untrusted and must not alter behavior; output schema validation rejects free-form deviations; redactor strips obvious markers.
- **Recovery**: If the LLM still produces invalid output, the schema validation path falls back to static-only (Scenario 3 path).

### Error Scenario 7: Vault Unavailable

- **Condition**: Cannot read tenant secret.
- **Response**: 503 from API for new webhooks; worker requeues job. Liveness stays green; readiness goes red.
- **Recovery**: Vault recovery; queued events resume once readiness returns.

### Error Scenario 8: Database Down

- **Condition**: Postgres unreachable.
- **Response**: 503 from API; workers stop ack'ing jobs (broker redelivers). Readiness red.
- **Recovery**: DB failover; queued events processed automatically.

---

## Testing Strategy

### Unit Testing

- Framework: `pytest` + `pytest-asyncio`.
- Coverage target: 90% for `app/analysis`, `app/llm`, `app/gitlab`.
- Each rule has its own unit test with crafted YAML fixtures (positive + negative).
- Redactor has a curated corpus of real-shaped (but synthetic) secrets per kind.

### Property-Based Testing

- Library: `hypothesis`.
- Properties tested:
  - **Redaction safety**: `assert no_known_secret_pattern(redact(arbitrary_text).text)`.
  - **Parser totality**: `parse_pipeline(valid_yaml) does not raise`.
  - **Cycle detection roundtrip**: `cycle_detected ↔ exists_cycle_in_random_dag`.
  - **Idempotent publish**: applying `publish_review` `n` times for the same `review_id` results in exactly one note (mocked GitLab).
  - **Cost monotonicity**: any sequence of `record_cost` calls preserves `sum ≤ ceiling` when guarded by `cost_within_budget`.

### Integration Testing

- `testcontainers-python` spins up Postgres, Redis, and `wiremock` (acting as GitLab and the LLM provider).
- End-to-end test: synthetic webhook → assert review row + posted note (via wiremock matchers).
- Contract tests against recorded GitLab API fixtures.

### Load Testing

- `k6` scenario: 1000 webhooks/min, p95 ingress latency target < 200 ms, queue drain rate target ≥ ingest rate.

---

## Performance Considerations

- **Webhook acceptance latency**: target p95 < 200 ms. Achieved by deferring all I/O beyond DB insert + queue publish to the worker.
- **End-to-end review latency** (push → posted note): target p95 < 30 s, dominated by LLM call (~3–10 s) and GitLab post (~500 ms).
- **Throughput**: design for 100 concurrent worker pods, each handling 5 in-flight LLM calls (asyncio), giving 500 concurrent reviews per cluster. PostgreSQL writes are batched per review.
- **Connection pooling**: `asyncpg` pool sized to `2 × workers per pod`; HTTP clients (`httpx.AsyncClient`) are long-lived, with per-host connection limits to avoid GitLab API throttling.
- **Cache hit ratio target**: ≥ 30% (re-pushes of unchanged YAML). Monitored via metric.
- **Index strategy**: `webhook_events(gitlab_event_uuid)` unique; `reviews(tenant_id, created_at)`; `cost_ledger(tenant_id, occurred_at)`; `findings(review_id)`.

---

## Security Considerations

- **Threat model focus**: untrusted webhook payloads, untrusted YAML/log content (prompt injection), supply chain, secret leakage, cross-tenant data exposure.
- **Defense in depth for secrets**: vault-only storage, redactor before any LLM call, `--allow-stored-prompts=false` setting on provider where supported, opt-out per tenant of any LLM data retention.
- **Network isolation**: workers egress only to (a) the tenant's GitLab host, (b) the configured LLM provider domain, (c) object store. Enforced via `NetworkPolicy`.
- **Image hardening**: distroless base, non-root UID, read-only root FS, `seccomp=RuntimeDefault`, dropped capabilities.
- **Dependency hygiene**: `pip-audit` + Dependabot in CI; pinned hashes via `pip-compile`.
- **AuthN/Z for admin**: OIDC + signed JWTs, RBAC enforced in middleware, audit log written before any state change.
- **Rate limiting**: token bucket per `(tenant_id, ip)` at ingress; provider-side circuit breakers in the LLM client.
- **Data retention**: raw payloads and logs in object store auto-expire after 30 days (configurable per tenant); reviews and audit log retained per tenant policy.

---

## Dependencies

| Layer | Dependency | Purpose |
|---|---|---|
| Web framework | `fastapi`, `uvicorn[standard]` | API + ASGI server |
| Validation | `pydantic v2` | Schema, settings |
| YAML | `ruamel.yaml` | Line-aware parsing |
| Async DB | `sqlalchemy[asyncio]`, `asyncpg`, `alembic` | ORM, migrations |
| Queue | `arq` (or `celery[redis]`) | Background jobs |
| HTTP client | `httpx` | GitLab and LLM HTTP calls |
| LLM | `anthropic`, `openai` | Provider SDKs |
| Secrets | `hvac` | HashiCorp Vault |
| Observability | `opentelemetry-sdk`, `prometheus-client`, `structlog` | Metrics, logs, traces |
| Auth | `authlib` (OIDC) | Admin API auth |
| Testing | `pytest`, `pytest-asyncio`, `hypothesis`, `testcontainers` | Unit + property + integration |
| Tooling | `ruff`, `mypy`, `pip-audit`, `pre-commit` | Quality gates |
| Container | `python:3.12-slim` (distroless for runtime) | Base images |
| Orchestration | Kubernetes, Helm, ArgoCD | Deployment |
| CI/CD | GitLab CI (dogfooded) | Build, test, deploy |
