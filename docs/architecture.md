# MeterFlow architecture

## Components and request flow

MeterFlow is one deployable FastAPI application, one PostgreSQL database, and a
small background worker—not a set of microservices. The API and worker share
business services and repositories, but run with separate process entry points
and appropriately scoped database permissions.

```mermaid
flowchart LR
    Client[Client] -->|Bearer API key| HTTP[FastAPI HTTP layer]
    HTTP --> Auth[API-key authentication]
    Auth --> Service[Business services]
    Service --> Repo[Repositories]
    Repo --> DB[(PostgreSQL)]
    DB --> Core[Tenants, plans, subscriptions, usage events]
    DB --> Support[API keys, metering requests, Stripe events]
    Service -->|test-mode only, later phase| Stripe[Stripe Checkout / API]
    Stripe -->|signed webhook| HTTP
    DB -->|pending / retryable events| Worker[Background worker]
    Worker --> Service
```

### API / HTTP layer

FastAPI routes validate request and response schemas, authenticate API keys,
derive the tenant context, translate domain outcomes to HTTP status codes, and
set the request/correlation ID. It does not calculate quotas or issue database
queries directly. `/plans` is public; tenant routes require bearer
authentication. The Stripe webhook route verifies the signature against the
unmodified raw request body before accepting an event.

### Service / business logic layer

Services own policy and transaction boundaries:

- `MeterService.record(tenant, usage_type, quantity, idempotency_key)` handles
  one usage type as one idempotent operation. The `/generate` orchestration
  reserves its client key once, then applies the same quota and event-writing
  logic to both usage types in one transaction; it does not call `record`
  twice with the same key.
- `UsageService` builds the authenticated tenant's current-month usage and cost
  response.
- `BillingService` creates a test-mode Checkout session and records the
  verified webhook event for asynchronous processing.
- `SubscriptionService` applies valid Stripe subscription state changes.

The dummy generate operation determines simulated token counts server-side.
Quota decisions happen before the billable action. No external AI call is
performed in Phase 1.

### Repository / data access layer

Repositories encapsulate SQLAlchemy queries and persistence. Tenant-owned reads
and writes always take the tenant ID from authenticated request context and
include it in query predicates. Repository methods do not accept a freely
supplied tenant ID from a body. Repositories use transactions and PostgreSQL
constraints as the final integrity boundary.

### Database layer

PostgreSQL stores the four core entities (`tenants`, `plans`, `subscriptions`,
`usage_events`) and the supporting API-key, metering-request, and webhook-event
tables. UUIDs identify records; timestamps use `timestamptz`; usage quantities
are integers; money is integer micro-USD. PostgreSQL RLS is enabled on
tenant-owned tables. The API runtime role is not the table owner and does not
have `BYPASSRLS`. API-key verification uses a narrowly scoped
`SECURITY DEFINER` function with a fixed search path. For a valid active key,
the function writes the tenant ID to a protected context table keyed by
PostgreSQL backend PID and transaction ID. RLS policies read the context via a
separate `SECURITY DEFINER` function; the API role cannot read, write, or forge
context rows by setting a session variable. The context is cleared before a
successful transaction commits and is rolled back on failure. Application
predicates provide an additional isolation layer.

### Background job layer

A worker claims pending or retryable Stripe webhook rows using
`FOR UPDATE SKIP LOCKED`, processes each event idempotently, and updates the
matching subscription. For subscription lifecycle notifications it reconciles
against the current Stripe test-mode subscription state (rather than blindly
applying a stale event snapshot), verifies the tenant/customer association, and
then commits the local state change. Failures are recorded with a bounded
attempt count and backoff; exhausted events remain visible for operator review
rather than being silently discarded. A unique Stripe event ID prevents
duplicate deliveries from causing duplicate state changes. The worker is a
later-phase component, not part of today's implementation.

## Billable request and quota transaction

1. Authenticate the API key and derive its tenant. Validate
   `Idempotency-Key` and hash the operation identifier, normalized request
   body, and canonical metering quantities/types.
2. In one database transaction, insert the metering-request reservation under
   unique `(tenant_id, idempotency_key)`. A conflicting insert waits for the
   first transaction; then the caller reads the saved request. A different
   operation or request hash returns 409; a completed matching request returns
   its saved status and body.
3. For a new request, lock the single current subscription row for the tenant.
   Reject missing or non-billable subscription status with 402. The row lock
   serializes quota checks for concurrent billable requests from that tenant.
4. At PostgreSQL's `READ COMMITTED` isolation level, sum this tenant's usage
   for the relevant UTC month and usage type. If
   current plus requested exceeds the plan limit, save the stable 429 result
   with no usage events. Otherwise insert the event(s) and the response in the
   same transaction.
5. Commit. If the transaction fails, its reservation, usage events, and result
   all roll back; a retry can safely process the request. A successful replay
   returns the original response rather than charging again.

For a direct `MeterService.record` call, one logical request creates one event.
For `/generate`, one logical request creates one API-call event and one
AI-token event. Both use the same parent metering request; `usage_events`
allows at most one row per `(request_id, usage_type)`, so the expected pair is
not mistaken for a duplicate. At exactly the limit, a request is allowed; any
subsequent positive quantity is rejected before the dummy action.

## Tenant isolation and failure boundaries

Tenant identity is established only by resolving a stored API-key hash. The
body cannot select another tenant. Tenant-scoped repositories and RLS enforce
the same tenant boundary in application and database layers. Public plans and
verified Stripe event intake are not tenant data reads; webhook processing
resolves the subscription to its tenant before applying tenant-scoped updates.
Database constraints remain authoritative if application code has a bug.

AI-token event cost is unknown (`NULL`) until valid pinned pricing
configuration exists. Usage responses report a `null` cost total if any
AI-token event in the period is unpriced; this avoids representing unknown
cost as zero.

Stripe is restricted to test mode. If credentials or an account are
unavailable, later integration work must use a mock adapter and local signed
test fixtures; it must not claim that a live Stripe flow succeeded.
