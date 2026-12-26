# MeterFlow architecture

## Components and request flow

MeterFlow is one deployable FastAPI application and one PostgreSQL database,
not a set of microservices. Stripe webhooks are processed inside the request.
A second process from the same code, `python -m app.worker`, runs background
jobs from a PostgreSQL table. There are three runtime database roles:
`meterflow_app` for tenant traffic, `meterflow_billing` (only `app/billing/`)
for subscription writes, and `meterflow_worker` (only `app/jobs/`) for jobs.

```mermaid
flowchart LR
    Client[Client] -->|Bearer API key| HTTP[FastAPI HTTP layer]
    HTTP --> Auth[API-key authentication]
    Auth --> Metering[Metering service: /generate, /usage]
    Metering --> Pricing[Pricing calculator<br/>integer micro-USD, pinned rates in config]
    Metering --> Repo[Repositories as meterflow_app]
    Repo --> DB[(PostgreSQL with RLS)]
    DB --> Core[Tenants, plans, subscriptions]
    DB --> Usage[Metering requests and usage events<br/>tokens, cost_microusd, pricing_version]
    Client -->|POST /billing/checkout| HTTP
    HTTP --> Billing[Billing service]
    Billing -->|mock provider or Stripe SDK, test mode| Provider[Billing provider]
    Provider -.->|signed webhook, verified with SDK| HTTP
    Billing --> BillingDB[Billing repository as meterflow_billing]
    BillingDB --> DB
```

## Background job, retries and alert

```mermaid
flowchart LR
    Client[API client] --> API[FastAPI request path<br/>role meterflow_app]
    API -->|writes usage| Usage[(usage_events)]

    subgraph Worker process: python -m app.worker, role meterflow_worker
        Scheduler[scheduler<br/>previous month, every 60 s]
        Processor[job processor]
    end

    Scheduler -->|enqueue| Jobs[(background_jobs<br/>durable queue)]
    Operator[operator CLI] -->|enqueue a month| Jobs
    Jobs -->|claim: SKIP LOCKED + lease| Processor
    Usage -->|every tenant, 9 columns, read only| Processor
    Processor -->|success, one transaction| Rollups[(usage_rollups)]
    Processor -->|error, attempts left: backoff| Jobs
    Processor -->|attempts exhausted, one transaction| Alerts[(job_alerts)]
    Processor -->|ERROR JOB_FAILED_ALERT| Log[process log]
    Operator -->|status, rollups, alerts| Jobs & Rollups & Alerts
```

The API never runs jobs and does not depend on the worker. The scheduler and the
processor fail independently: a database error while scheduling is logged and
queued jobs are still processed.

Claiming commits first, so a running attempt is visible and counted. The
work transaction then locks the job, checks it still holds the lease, writes
the rollup and marks the job `completed` together. A dead worker's job is
reclaimed when its lease expires; a frozen one loses its idle transaction after
one lease.

**Cross-tenant boundary.** One worker totals every tenant and cannot establish
a tenant context, so the tenant policies show it nothing. An additional
`SELECT`-only policy (`worker_usage_read`) gives it every tenant's usage rows,
and column grants limit what it sees in them to the nine columns it totals.
RLS stays on, the role has no `BYPASSRLS`, and it can write no billing or
metering table. The remaining risk: whoever holds the worker credential can
read all tenants' usage quantities, costs and times, and can alter job, alert
and rollup rows. Treat it as an operator credential.

Phase 4 cost path: `/generate` computes the event cost with the pure pricing
calculator inside the same transaction that reserves the idempotency key,
checks quota and inserts both usage events, so cost, events and the saved
response commit or roll back together. `/usage` sums stored event costs for the
current UTC month. Stripe has only been exercised with a mock provider and
locally signed events, never real Stripe.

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
- `UsageService` builds the authenticated tenant's current-month usage, token
  breakdown and cost response from stored events.
- `app/pricing.py` is the pure, integer-only cost calculator; it validates token
  counts and has no database or configuration side effects. Rates and the
  pricing version live in `app/config.py`.
- `CheckoutService` and `WebhookService` (in `app/billing/`) create a test-mode
  Checkout session and apply verified, deduplicated webhook events
  synchronously.
- `SubscriptionService` only reads whether a tenant may upgrade.

The dummy generate operation determines simulated token counts server-side.
Quota decisions happen before the billable action. No external AI call is
performed; simulated token counts are priced at pinned rates.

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

### Webhook processing

Webhooks are processed synchronously: signature verification, then one
transaction that records the event ID, takes an advisory lock on the Stripe
subscription ID, and applies the change. A failure rolls everything back and
Stripe redelivers. The background worker does not process webhooks.

`app/billing/` holds the provider interface, mock and SDK adapters, event
parsing, and the only code that connects as `meterflow_billing`. Everything
else keeps using `meterflow_app`.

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

AI-token events are priced in the `/generate` transaction by the pure
`app/pricing.py` calculator using integer rates pinned in `app/config.py`.
Events recorded before Phase 4 keep an unknown (`NULL`) cost and are never
repriced. `/usage` reports a `null` cost total if any AI-token event in the
period is unpriced, plus `known_total` and the unpriced count; unknown cost is
never shown as zero.

Stripe is restricted to test mode. If credentials or an account are
unavailable, later integration work must use a mock adapter and local signed
test fixtures; it must not claim that a live Stripe flow succeeded.
