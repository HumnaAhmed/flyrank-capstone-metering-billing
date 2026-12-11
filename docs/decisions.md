# MeterFlow design decisions

| Decision | Choice | Reason |
|---|---|---|
| Pro quotas | 100,000 API calls and 10,000,000 AI tokens/month | 100x Free provides clear upgrade headroom while remaining finite and easy to test. |
| Usage types | Exactly `api_call` and `ai_token` | Keeps core metering limited to the required two quantities. |
| Usage period | UTC calendar month | Gives predictable reset boundaries and consistent aggregation. |
| Quota boundary | Allow a request when `used + requested == limit`; reject when greater | Uses the requested `<=` rule without allowing an overage. |
| Tenant identity | High-entropy bearer API key, stored as hash; tenant derived by authentication | A request body cannot choose another tenant. |
| Defense in depth | Tenant-scoped repository queries plus PostgreSQL RLS | A missing application filter should not disclose another tenant's data. |
| Idempotency | `UNIQUE (tenant_id, idempotency_key)` on `metering_requests`, plus `UNIQUE (metering_request_id, usage_type)` on events | One logical operation per tenant/key while supporting the two distinct `/generate` usage events. |
| Concurrent quota checks | Lock the tenant's current subscription row before summing and inserting | Serializes billable quota decisions for one tenant; unrelated tenants remain independent. |
| Duplicate result | Persist request hash, response status, and response JSON in the same transaction as usage | Matching retries return the original result; a key reused with different input gets 409. |
| Cost storage | Integer micro-USD (`BIGINT`; one million units per USD) | Retains sub-cent precision without floating-point storage. Pricing stays unconfigured until a verified Phase 4 source is selected. |
| Token categories | `cached_input <= input`; `reasoning <= output`; total is input + output | Cached tokens are a cheaper subset of input; reasoning is already part of output and is never double-counted. |
| Stripe | Test mode only; verify signatures; unique event ID; process/retry asynchronously | Avoids real payments and makes duplicate/out-of-order delivery manageable. |
| Stripe account fallback | Mock adapter and local signed test fixtures | The project remains completable with free local tools; tests must not be presented as a live Stripe transaction. |
| Deployment shape | One API, PostgreSQL, and a small background worker | Separates responsibilities without unnecessary microservices. |

## Explicit non-goals

- No real-money payments, live Stripe mode, or production payment credentials.
- No complete invoicing, tax calculation, refunds, or accounting ledger.
- No real AI provider call or provider-specific pricing in Phase 1.
- No API implementation, billing engine, database migrations, or background
  worker implementation in Phase 1.
- No additional core usage types beyond API calls and AI tokens.

Stripe test credentials and webhook secrets must be supplied through local
environment configuration or a secret manager in a later phase; they must
never be committed to Git. If Stripe account access is blocked, use the
documented mock/test-fixture path rather than claiming live integration.
