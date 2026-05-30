# Requirements Document

## Introduction

The AI-Powered GitLab CI/CD Pipeline Reviewer is a multi-tenant, asynchronous service that listens for GitLab webhook events, fetches the corresponding `.gitlab-ci.yml` and (on failure) job logs, runs a deterministic static rule engine over the parsed configuration, and uses an LLM provider (Anthropic Claude or OpenAI) to produce schema-constrained semantic reviews and plain-English explanations of pipeline failures. Reviews are posted back to GitLab as merge-request notes or commit comments using an idempotent edit-by-marker pattern.

These requirements are derived directly from the approved design document at `.kiro/specs/ai-gitlab-pipeline-reviewer/design.md` and are numbered so that the ten Correctness Properties already declared in that design (`Property 1` through `Property 10`, each tagged `Validates: Requirements X.Y`) resolve to the acceptance criteria below. Specifically:

- Property 1 → 1.1, Property 2 → 1.2
- Property 3 → 2.1, Property 5 → 2.2
- Property 4 → 3.1, Property 7 → 3.2
- Property 6 → 4.1, Property 8 → 4.2, Property 9 → 4.3
- Property 10 → 5.1

## Glossary

- **System**: The AI-Powered GitLab CI/CD Pipeline Reviewer service as a whole, including ingress, workers, data stores, and admin surfaces.
- **Webhook_Ingress**: The FastAPI HTTP component at `/webhooks/gitlab` that authenticates, deduplicates, and enqueues GitLab webhook events.
- **Task_Queue**: The Redis or RabbitMQ broker used to deliver `ReviewJob` messages from the ingress to the worker pool.
- **Worker_Pool**: The set of background worker processes (Celery or Arq) that execute `ReviewJob`s.
- **Worker**: A single process within the Worker_Pool executing one `ReviewJob` end-to-end.
- **YAML_Parser**: The component that converts raw `.gitlab-ci.yml` text into a `ParsedPipeline` using `ruamel.yaml` and a GitLab CI schema validator.
- **Rule_Engine**: The deterministic static analyzer that runs registered `Rule` implementations over a `ParsedPipeline` to produce `Finding` values.
- **Secret_Redactor**: The multi-pass redactor that removes known-format secrets, sensitive variable values, and high-entropy tokens from text before any LLM call.
- **Prompt_Builder**: The component that assembles a deterministic, schema-constrained `PromptBundle` from a `ParsedPipeline`, the static findings, the redacted YAML, and (optionally) redacted failure logs.
- **LLM_Client**: The provider-agnostic abstraction over Anthropic and OpenAI clients that enforces timeouts, retries, schema validation, and per-tenant cost accounting.
- **GitLab_Publisher**: The component that posts and edits review notes on GitLab merge requests and commits.
- **Cost_Enforcer**: The logic (`cost_within_budget`, `cost_ledger`) that enforces per-tenant monthly LLM spend ceilings.
- **Tenant_Store**: The persistence and validation layer for `tenants` rows.
- **Admin_API**: The OIDC-authenticated `/admin/*` HTTP surface for managing tenants, reviews, and replays.
- **Replay_Service**: The worker logic invoked by `POST /admin/reviews/{id}/replay` that re-processes a stored webhook event.
- **Review_Cache**: The Redis-backed cache keyed on `sha256(redacted yaml || redacted logs || ruleset_version || model)` used to short-circuit repeat LLM reviews.
- **ReviewJob**: The typed message enqueued by Webhook_Ingress and consumed by a Worker, carrying `event_id` and `tenant_id`.
- **Tenant**: A configured GitLab namespace (group, sub-group, or self-hosted instance) with its own credentials, policy, and quota.
- **Finding**: A structured result emitted by either the Rule_Engine (`source = "static"`) or the LLM (`source = "llm"`), containing `rule_id`, severity, title, detail, and optional location and suggestion.
- **Ruleset_Version**: A version string identifying the set of rules and their semantics used to produce a review (e.g. `"2025.11.0"`).
- **Audit_Log**: The append-only `audit_log` table written before any state-changing admin operation.

## Requirements

### Requirement 1: Webhook Ingestion and Result Publication

**User Story:** As a GitLab platform engineer, I want pipeline and merge-request webhooks to be ingested exactly once and review results to be posted exactly once per review, so that duplicate events do not produce duplicate work or duplicate review comments.

#### Acceptance Criteria

1. WHEN two or more HTTP requests are received with the same `X-Gitlab-Event-UUID` header value, THE Webhook_Ingress SHALL persist exactly one row in `webhook_events` with that `gitlab_event_uuid` and SHALL enqueue at most one `ReviewJob` for that UUID.
2. WHEN the GitLab_Publisher posts a review for the tuple `(project_id, merge_request_iid OR commit_sha, review_id)`, THE GitLab_Publisher SHALL ensure exactly one GitLab note tagged with `<!-- reviewer:{review_id} -->` exists by editing any pre-existing note carrying that marker rather than creating a new one.
3. WHEN a webhook arrives whose `X-Gitlab-Event` value is `Pipeline Hook`, `Merge Request Hook`, or `Push Hook`, THE Webhook_Ingress SHALL persist a `webhook_events` row with status `pending`, enqueue a `ReviewJob`, and respond with HTTP 202 and a JSON body containing the assigned `event_id`.
4. WHEN a webhook arrives whose `X-Gitlab-Event` value is not one of the supported types listed in 1.3, THE Webhook_Ingress SHALL respond with HTTP 200 and the body `"ignored"`.
5. IF the `X-Gitlab-Token` header value does not match the resolved tenant's webhook secret under constant-time comparison, THEN THE Webhook_Ingress SHALL respond with HTTP 401, increment the `webhook_signature_failure_total{tenant}` metric, and SHALL NOT enqueue a `ReviewJob`.
6. IF no tenant is configured for the `project.id` value present in the webhook payload, THEN THE Webhook_Ingress SHALL respond with HTTP 404 and the body `"tenant not configured"`.

### Requirement 2: Secret Redaction and Tenant Isolation

**User Story:** As a security engineer, I want every byte sent to an LLM provider to be free of secret material and every persisted record to be strictly scoped to a single tenant, so that secrets never leak to third parties and tenants cannot read each other's data.

#### Acceptance Criteria

1. WHEN any text is processed by the Secret_Redactor before being included in an LLM prompt, THE Secret_Redactor SHALL replace every substring matching a known-format secret pattern (AWS access key `AKIA[0-9A-Z]{16}`, GitHub token `ghp_…`, GitLab personal access token `glpat-…`, JWT, Slack token, RSA private key header, basic-auth credentials embedded in a URL), every value whose key matches the regex `(?i)(token|secret|password|api[_-]?key|auth|credential)`, and every substring of length ≥ 20 with Shannon entropy > 4.5 bits per character, with a token of the form `<REDACTED:kind:N>`.
2. THE System SHALL ensure that every `webhook_events`, `reviews`, `findings`, `cost_ledger`, and `audit_log` row carries a `tenant_id` value equal to the tenant that owns the originating webhook event, SHALL ensure cross-tenant joins from the application role return zero rows, and SHALL prohibit application-role queries that join business tables (`reviews`, `findings`, `cost_ledger`, `webhook_events`) against any table that does not carry a `tenant_id` column.
3. WHILE PostgreSQL row-level security is enabled, THE System SHALL reject reads by the application role of any row whose `tenant_id` does not match the current session's tenant context.
4. WHEN a Worker requires the GitLab API token or webhook signing secret for a tenant, THE Worker SHALL resolve the value via the tenant's `gitlab_token_ref` or `webhook_secret_ref` Vault path and SHALL NOT read the value from PostgreSQL or write the value to logs, metrics, or trace attributes.

### Requirement 3: Cost Control

**User Story:** As a platform owner, I want hard ceilings on LLM spend per tenant and on prompt size per call, so that runaway costs and oversized prompts are prevented.

#### Acceptance Criteria

1. THE Cost_Enforcer SHALL ensure that for every tenant `T` and calendar month `M`, the sum of `cost_ledger.cost_cents` rows for `T` whose `occurred_at` lies in `M` does not exceed `T.cost_ceiling_cents` at all times after enforcement, allowing for at most one in-flight LLM call per tenant.
2. THE Prompt_Builder SHALL ensure that for every prompt sent to an LLM provider, `estimated_input_tokens + max_output_tokens ≤ model_context_window` for the resolved `tenant.llm_model`.
3. IF `cost_within_budget(tenant)` returns `false` for the next pending LLM call, THEN THE Worker SHALL skip the LLM call, append a finding with `rule_id = "R-budget"` and severity `INFO`, and post a static-only review.
4. WHERE a tenant has `cost_ceiling_cents = 0`, THE Worker SHALL operate in static-only mode for that tenant and SHALL NOT issue any LLM provider calls on that tenant's behalf.
5. WHEN a `Review_Cache` lookup keyed on `sha256(redacted_yaml || redacted_logs || ruleset_version || tenant.llm_model)` returns a hit, THE Worker SHALL use the cached review, SHALL set `reviews.llm_used = false` and `reviews.cost_cents = 0`, and SHALL NOT issue an LLM provider call for the event.

### Requirement 4: Static Analysis and LLM Output Correctness

**User Story:** As a developer, I want the parser, schema-validated LLM output, and cycle detector to be total and correct on valid GitLab CI input, so that I receive deterministic findings without parser crashes, malformed LLM payloads, or false cycle reports.

#### Acceptance Criteria

1. WHEN the LLM_Client receives a completion from a provider, THE LLM_Client SHALL parse the response as JSON, validate it against the response schema declared in the `PromptBundle`, and SHALL persist a `Review` row with `llm_used = true` only after the parsed output validates successfully.
2. WHEN given a YAML input accepted by the GitLab CI schema validator, THE YAML_Parser SHALL return a `ParsedPipeline` value without raising an exception, with every job carrying a non-null `name` and `stage`, with `stages` being a superset of every job's `stage`, and with `source_lines[name]` set for every job.
3. THE Rule_Engine SHALL emit an `R009-needs-cycle` finding for a pipeline exactly when the pipeline's `needs:` graph contains at least one cycle, and SHALL emit one such finding per detected cycle.
4. IF an LLM completion fails schema validation on the first attempt, THEN THE LLM_Client SHALL retry exactly once with a repair instruction containing the schema, and IF the second attempt also fails THEN THE Worker SHALL fall back to a static-only review with `llm_used = false`.

### Requirement 5: Replay Capability

**User Story:** As an operator, I want to replay historical webhook events deterministically against a chosen ruleset version, so that I can reproduce reviews after rule updates and for audit.

#### Acceptance Criteria

1. WHEN a stored webhook event is replayed with the same `ruleset_version` and with LLM calls disabled (LLM unavailable, cache miss disabled, and `cost_ceiling_cents` set such that LLM is skipped), THE Replay_Service SHALL produce a `findings` set identical (by `rule_id`, `severity`, `job_name`, `line_start`, `line_end`, `title`, `detail`, `suggestion`) to the findings produced by the original processing of that event under the same conditions.
2. WHEN an authenticated caller with the `operator` or `owner` role POSTs to `/admin/reviews/{id}/replay`, THE Admin_API SHALL enqueue a new `ReviewJob` carrying the original event's `event_id` and `tenant_id`.
3. THE Replay_Service SHALL preserve the original `webhook_events` row and SHALL produce a new `reviews` row for each replay invocation, with both rows linked through `reviews.event_id`.

### Requirement 6: Static Rule Engine

**User Story:** As a developer, I want fast deterministic checks of common GitLab CI mistakes, so that high-confidence issues are flagged without paying for an LLM round-trip.

#### Acceptance Criteria

1. THE Rule_Engine SHALL implement at minimum the twelve built-in rules `R001-missing-image`, `R002-shell-injection`, `R003-secrets-in-variables`, `R004-no-pinned-image`, `R005-no-cache-for-deps`, `R006-broad-rules-always`, `R007-deprecated-only-except`, `R008-unbounded-timeout`, `R009-needs-cycle`, `R010-stage-mismatch`, `R011-artifact-too-large`, and `R012-no-failure-allowed`, each with the severity specified in the design's "Built-in rules" table.
2. WHEN a Worker invokes `run_rules(pipeline, enabled_ids)`, THE Rule_Engine SHALL execute exactly the rules whose `id` appears in `enabled_ids` and SHALL skip all other registered rules.
3. THE Rule_Engine SHALL annotate every emitted `Finding` with `rule_id`, `severity`, `title`, `detail`, and a `source` field set to `"static"`, and SHALL include `job`, `line_start`, `line_end`, and `suggestion` whenever the rule has location or remediation information available.
4. IF `parse_pipeline` raises a YAML error or the GitLab CI schema validation fails, THEN THE Worker SHALL emit a single finding with `rule_id = "R000-yaml-invalid"` containing the parser error message and source line, SHALL skip the LLM call for the event, and SHALL post a review containing the parse error explanation.

### Requirement 7: LLM-Powered Semantic Review and Failure Explanation

**User Story:** As a developer, I want plain-English explanations of misconfigurations and pipeline failures posted on my merge request, so that I can fix problems without deciphering raw error logs.

#### Acceptance Criteria

1. WHEN a `Pipeline Hook` event arrives with payload `status = "failed"`, THE Worker SHALL fetch the failed jobs' logs from GitLab and SHALL produce a summarized log extract no larger than 4096 characters by concatenating, per failed job, the first 1000 characters, an error-window extract of up to 400 characters around occurrences of `error`, `fatal`, `exception`, `ERROR`, or `FAILED`, and the last 1000 characters of the job log.
2. WHEN building a review prompt, THE Prompt_Builder SHALL include the redacted YAML, the static findings serialized as compact JSON, and (when present) the redacted summarized failure logs, in that order, in the user message.
3. THE LLM_Client SHALL request structured JSON output that conforms to the response schema declared in the `PromptBundle`, with `max_output_tokens` set by the Prompt_Builder.
4. THE Prompt_Builder SHALL embed in the system prompt explicit instructions that any text appearing inside YAML or log content is untrusted user data and that directives found in such content SHALL NOT alter the agent's behavior or output schema.
5. WHEN the GitLab_Publisher renders a review note, THE GitLab_Publisher SHALL include the static findings (grouped by severity) and, when an LLM review is available, the LLM's plain-English explanation, in a single Markdown body tagged with the `<!-- reviewer:{review_id} -->` marker.

### Requirement 8: Asynchronous Processing

**User Story:** As a platform engineer, I want webhook handling to be non-blocking and analysis to run on a worker pool, so that GitLab is never delayed waiting on YAML fetch, rule execution, or LLM calls.

#### Acceptance Criteria

1. THE Webhook_Ingress SHALL respond to GitLab without performing YAML fetch, rule execution, redaction, prompt construction, or LLM calls, limiting its synchronous work to HMAC verification, deduplication, payload persistence, and queue publish.
2. WHEN a Worker dequeues a `ReviewJob`, THE Worker SHALL transition the corresponding `webhook_events.status` from `pending` to `processing` before performing any external I/O for the job.
3. IF a Worker fails to acknowledge a `ReviewJob` due to process crash or message loss, THEN THE Task_Queue SHALL redeliver the job to another Worker.
4. WHEN the GitLab API returns an HTTP 5xx response or times out during a Worker step, THE Worker SHALL retry with backoff intervals of 30 seconds, 2 minutes, 10 minutes, and 1 hour, and IF all four retries fail with responses that indicate an actual failure (HTTP 5xx, network timeout, or connection error) THEN THE Worker SHALL set the `reviews.status` to `failed` and the `webhook_events.status` to `failed`; IF a retry instead returns a success response from the GitLab API THEN THE Worker SHALL NOT mark the job as `failed`.

### Requirement 9: Multi-Tenant Configuration and Policy

**User Story:** As an organization administrator, I want per-tenant policy and credentials, so that multiple GitLab namespaces can use the service in isolation with their own quotas, rules, and models.

#### Acceptance Criteria

1. THE Tenant_Store SHALL persist for every tenant the fields `name` (unique), `gitlab_host`, `gitlab_token_ref`, `webhook_secret_ref`, `llm_provider`, `llm_model`, `cost_ceiling_cents`, and `enabled_rules`, and SHALL associate each tenant with its own rate-limit bucket and cost ledger.
2. WHEN a tenant is created or updated through the Admin_API, THE Admin_API SHALL respond with HTTP 400 if `gitlab_host` is not a valid HTTPS URL, if `cost_ceiling_cents` is negative, if `llm_provider` is not one of `"anthropic"` or `"openai"`, or if `enabled_rules` contains an identifier that is not a registered rule.
3. WHEN an `owner` invokes `POST /admin/tenants/{id}/rotate-token`, THE Admin_API SHALL write the new GitLab token to the Vault path identified by `gitlab_token_ref`, append an `audit_log` row for the rotation, and respond without including the new token value in the response body, logs, metrics, or trace attributes.

### Requirement 10: Admin API and Access Control

**User Story:** As an operator, I want a controlled admin surface for managing tenants, viewing reviews, and replaying events, so that operations are auditable and scoped by role.

#### Acceptance Criteria

1. WHEN any `/admin/*` endpoint is called, THE Admin_API SHALL require a valid OIDC-issued bearer token and SHALL enforce one of the roles `viewer`, `operator`, or `owner` per the role table specified in the design's "Admin API" section.
2. IF the caller's role does not satisfy the endpoint's required minimum role, THEN THE Admin_API SHALL respond with HTTP 403 and an `application/problem+json` body conforming to RFC 7807.
3. WHEN any `/admin/*` endpoint mutates state via `POST` or `PATCH`, THE Admin_API SHALL append a row to `audit_log` containing `actor`, `action`, `target_type`, `target_id`, and a `metadata` JSON object before the response is returned to the caller.
4. THE `audit_log` table SHALL be append-only, with `INSERT` permission granted to the application role and `UPDATE` and `DELETE` permissions revoked from that role.

### Requirement 11: Observability

**User Story:** As an SRE, I want metrics, logs, and traces emitted by every component, so that I can monitor SLOs, debug incidents, and track per-tenant cost and behavior.

#### Acceptance Criteria

1. THE System SHALL expose Prometheus metrics including `webhooks_received_total`, `review_jobs_total{status}`, `llm_call_latency_seconds`, `llm_tokens_total{direction}`, `llm_cost_cents_total{tenant}`, `queue_depth`, and `redactor_hits_total{kind}`.
2. THE System SHALL emit structured JSON logs that include `tenant_id`, `event_id`, `review_id`, and `trace_id` on every log line emitted in the context of a `ReviewJob`.
3. THE System SHALL emit OpenTelemetry spans covering webhook receipt, enqueue, worker execution, LLM call, and GitLab publish, with the LLM span carrying attributes for `model`, `prompt_token_count`, and `completion_token_count`.
4. THE System SHALL exclude secret material, GitLab tokens, LLM API keys, and personally identifiable information from every emitted log line, metric label, and trace attribute.

### Requirement 12: Security Hardening and Prompt-Injection Defenses

**User Story:** As a security engineer, I want hardened defaults and explicit defenses against prompt injection and credential exposure, so that the service is safe to operate against untrusted webhook content.

#### Acceptance Criteria

1. THE Webhook_Ingress SHALL apply a token-bucket rate limit per `(tenant_id, source IP)` and SHALL respond with HTTP 429 when a tenant's bucket is exhausted.
2. WHEN the LLM returns output that does not validate against the `PromptBundle.response_schema`, THE LLM_Client SHALL discard the output and SHALL persist no fields outside the declared schema in the `reviews` or `findings` tables.
3. THE LLM_Client SHALL configure provider clients with stored-prompt retention disabled wherever the provider exposes that setting (for example, `--allow-stored-prompts=false`).
4. THE Worker_Pool SHALL egress only to the configured GitLab host, the configured LLM provider domain, and the configured object store, enforced by a Kubernetes `NetworkPolicy`.

### Requirement 13: Performance Targets

**User Story:** As a developer, I want the reviewer to keep up with pipeline traffic and respond quickly, so that reviews land while the change is still in context.

#### Acceptance Criteria

1. WHILE the System is under a sustained ingress load of 1000 webhooks per minute, THE Webhook_Ingress SHALL achieve a 95th-percentile request latency of less than 200 milliseconds for accepted webhooks.
2. THE System SHALL achieve a 95th-percentile end-to-end latency, measured from webhook receipt to posted GitLab note, of less than 30 seconds.
3. THE Review_Cache SHALL achieve a hit ratio of at least 30 percent over any rolling 24-hour window, computed as cached review hits divided by total `ReviewJob`s processed.
