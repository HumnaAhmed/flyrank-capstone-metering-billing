# MeterFlow — Phase 1 Design

MeterFlow is a small, multi-tenant FastAPI service that measures API calls and
AI tokens, checks each tenant's monthly plan limits before a billable action,
and reports usage cost. The first billable action is a dummy `POST /generate`;
it simulates token usage and does not call an AI provider.

## Plans and usage

The core has exactly two usage types: `api_call` and `ai_token`. The Free plan
allows 1,000 API calls and 100,000 AI tokens per UTC calendar month. The Pro
plan allows 100,000 API calls and 10,000,000 AI tokens per month. Pro's 100x
headroom makes it meaningfully larger for a capstone demo while keeping quotas
finite and testable. Subscription prices are intentionally undecided; no
provider or Stripe price is invented here.

Before a billable action, the service checks `current month usage + requested
quantity <= plan limit`. Reaching the limit exactly is allowed; the next
positive request is rejected with HTTP 429. Missing or non-usable subscriptions
are rejected with HTTP 402; suspended tenants receive HTTP 403. Usage months
are UTC calendar months.

## Data and request safety

The core tables are `tenants`, `plans`, `subscriptions`, and `usage_events`.
Supporting tables store hashed API keys, idempotency results, and Stripe
webhook event IDs. Every usage event has exactly one tenant. Tenant identity
comes from a verified bearer API key, never a request-body `tenant_id`.
Tenant-scoped repository queries and PostgreSQL row-level security (RLS)
prevent cross-tenant access. A fixed-search-path security-definer key resolver
stores the authenticated tenant in a protected backend/transaction context;
RLS policies read this context without trusting a caller-settable session
variable.

`POST /generate` requires an `Idempotency-Key`. A unique
`(tenant_id, idempotency_key)` record reserves the logical request and stores
its request hash and completed response. The transaction writes at most one
`api_call` and one `ai_token` event for that request, protected by a second
unique constraint on `(request_id, usage_type)`. Replays with the same body
return the stored result; reuse with a different body returns 409. Quota checks,
events, and the saved response commit together.

The singular `MeterService.record(tenant, usage_type, quantity,
idempotency_key)` operation records one type; `/generate` reserves the external
key once and groups both event types in one transaction.

## Cost and boundaries

Known event costs are stored as integer micro-USD (`1,000,000 micro-USD = $1`),
never floating point. Phase 4 prices AI-token events with integer rates pinned
in `app/config.py` (Claude Sonnet 5.5 list prices, version
`anthropic-sonnet-5-5-2026-12-22`: input 2,000,000, cached input 100,000,
output 10,000,000 micro-USD per million tokens). Cost is
`round_half_up(((input - cached_input) * input_rate + cached_input *
cached_rate + output * output_rate) / 1,000,000)`. Reasoning tokens are
included in output, not added a second time. API calls count toward quota but
cost 0, because no separate API-call price was specified. Events recorded before
pricing existed keep an unknown (`null`) cost and are never repriced; a total
that includes one is `null`, not zero. No AI provider is called.

The system is a layered FastAPI application backed by PostgreSQL and SQLAlchemy,
with a background worker to retry and process verified Stripe webhooks. Stripe
will be test-mode only; if account access is unavailable, local signed fixtures
and a mock adapter are the documented fallback. See [architecture](docs/architecture.md),
[API contract](docs/api-contract.md), [data model](docs/data-model.md), and
[decisions](docs/decisions.md) for details.

**Project status.** Phase 1 design and Phase 2 core metering are implemented.
Phase 3 adds Stripe Checkout creation and signed webhook synchronisation,
verified only with a mock provider and locally signed events, not against real
Stripe. Webhooks are processed synchronously, not by a worker as first
designed; the background worker (`python -m app.worker`) instead produces
monthly usage rollups with bounded retries and failure alerts. Phase 4 adds pinned-rate cost calculation and monthly cost totals in `/usage`.
