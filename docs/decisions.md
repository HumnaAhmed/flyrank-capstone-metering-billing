# MeterFlow design decisions

| Decision | Choice | Reason |
|---|---|---|
| Pro quotas | 100,000 API calls and 10,000,000 AI tokens/month | 100x Free provides clear upgrade headroom while remaining finite and easy to test. |
| Usage types | Exactly `api_call` and `ai_token` | Keeps core metering limited to the required two quantities. |
| Usage period | UTC calendar month | Gives predictable reset boundaries and consistent aggregation. |
| Quota boundary | Allow a request when `used + requested == limit`; reject when greater | Uses the requested `<=` rule without allowing an overage. |
| Tenant identity | High-entropy bearer API key, stored as hash; tenant derived by authentication | A request body cannot choose another tenant. |
| Defense in depth | Tenant-scoped repository queries plus PostgreSQL RLS backed by protected backend/transaction context | Application roles cannot forge context by setting a session GUC; a missing application filter remains tenant-scoped. |
| Idempotency | `UNIQUE (tenant_id, idempotency_key)` on `metering_requests`, plus `UNIQUE (metering_request_id, usage_type)` on events | One logical operation per tenant/key while supporting the two distinct `/generate` usage events. |
| Concurrent quota checks | Lock the tenant's current subscription row before summing and inserting | Serializes billable quota decisions for one tenant; unrelated tenants remain independent. |
| Duplicate result | Persist request hash, response status, and response JSON in the same transaction as usage | Matching retries return the original result; a key reused with different input gets 409. |
| Cost storage | Nullable integer micro-USD (`BIGINT`; one million units per USD); `NULL` only for events recorded before Phase 4 pricing | Retains sub-cent precision without floating-point storage and keeps unknown cost distinct from zero. |
| Token categories | `cached_input <= input`; `reasoning <= output`; total is input + output | Cached tokens are a cheaper subset of input; reasoning is already part of output and is never double-counted. |
| Stripe | Test mode only; verify signatures; unique event ID; process/retry asynchronously (superseded by Phase 3: synchronous) | Avoids real payments and makes duplicate/out-of-order delivery manageable. |
| Stripe account fallback | Mock adapter and local signed test fixtures | The project remains completable with free local tools; tests must not be presented as a live Stripe transaction. |
| Deployment shape | One API, PostgreSQL, and a small background worker | Separates responsibilities without unnecessary microservices. |

## Phase 2 deviation: `GET /usage` with no current subscription

The original Phase 1 API contract described usage reads for inactive
subscriptions differently. Phase 2 intentionally narrows this: `GET /usage`
returns `200` whenever the tenant has any current subscription row (including
a non-usable status such as `past_due`), so clients can still inspect usage
and subscription state. Only when the tenant has **no** current subscription
row does the endpoint return `402 Payment Required` with error code
`payment_required` and message
`"A current subscription is required to report usage."` (`details` is `null`).
This documents the implemented behaviour rather than changing it silently; the
endpoint behaviour was not altered to match the older wording.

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

## Phase 3 decisions

| Decision | Choice | Reason |
|---|---|---|
| Subscription writes | Separate `meterflow_billing` role | The API role gains no way to change plans. |
| Webhook processing | Synchronous, one transaction | Stripe already retries; replaces the Phase 1 worker. |
| Cancellation | Final; end the Pro row and create a Free row | Keeps history and leaves the tenant usable. |
| Ordering | Event time; same-time conflicts read provider state | No status is assumed to be safer than another. |
| Early events | Store as deferred; validate on replay | Metadata alone never selects a tenant. |
| Unsupported price | Deny with 402; keep Stripe status and plan row | Fails closed without inventing a status or granting Free. |

## Phase 4 decisions

| Decision | Choice | Reason |
|---|---|---|
| Pricing reference | Claude Sonnet 5.5 standard API list prices: input $2, cache read $0.10, output $10 per MTok; version `anthropic-sonnet-5-5-2026-12-22`, superseded by `anthropic-sonnet-5-5-aws-http-api-2026-12-28` (same token rates) | A real, dated, citable price list for a simulated model. |
| Where rates live | Frozen integer constants in `app/config.py`, not environment variables | A deployment cannot silently change what a stored cost means. |
| Money type | Integer micro-USD per million tokens; round half up with integer arithmetic | No float anywhere on the money path. |
| Rounding | Once per event; month total is the sum of stored costs | Auditable; may differ by a few micro-USD from rounding a month once. |
| Reasoning tokens | Part of output, validated, never a separate charge | Prevents double counting. |
| API calls | 1 micro-USD per successful call (2026-12-28; earlier 0), version `anthropic-sonnet-5-5-aws-http-api-2026-12-28` | The brief names no rate. Benchmark: Amazon API Gateway HTTP API, US East (N. Virginia), first 300 million requests at USD $1.00 per million, read on 2026-12-28 from <https://aws.amazon.com/api-gateway/pricing/>. Flat rate only; an assumption, not a FlyRank rate (see README "API-call pricing assumption"). Earlier events keep cost 0. |
| Unknown cost | Historical `NULL` stays `NULL`; `total` is `null` if any event is unpriced, with `known_total` beside it | Unknown is never silently zero; no backfill or repricing. |
| Simulated tokens | Fixed 12/0/18/0 (204 micro-USD, plus 1 for the call); cached and reasoning priced via unit tests and seeded events | Keeps the Phase 2 quota behaviour (30 tokens). |
| Migration | None | Existing columns and grants already support the fields. |
| Phase 2 test changed | `test_successful_generate_creates_exactly_two_usage_events` expected 204 instead of `null` (205 since the API-call rate) | Phase 4 deliberately supersedes "cost unknown until pricing". |

## API-call pricing: history and rate changes

- **Writing.** `MeteringService.generate` (`app/services.py`) stores one
  `api_call` and one `ai_token` event, each with its cost and the same
  `PRICING_VERSION`, and saves the response, all in one transaction. If it rolls
  back, nothing is kept. If the HTTP response is lost after the commit, the
  events stand, and a retry with the same key returns the saved response.
- **Reading.** `ai_token_summary` (`app/repositories.py`) and
  `upsert_usage_rollup` (`app/jobs/repository.py`) sum the stored
  `cost_microusd`. Neither reads a rate.
- **Older rows.** `api_call` events written before 2026-12-28 have cost `0` and
  no version. AI-token events from before Phase 4 have `NULL` cost and version,
  and make `/usage` report a `null` total for their month. No migration, startup
  step or worker job rewrites either.
- **What protects stored costs.** The application's database roles have no
  `UPDATE` or `DELETE` grant on `usage_events`. This is not full immutability:
  the database owner can change rows, and there is no trigger. Saved responses
  are in `metering_requests`.
- **Rollups.** A completed rollup is not recomputed. If an owner deletes its job
  row and queues the month again, it re-sums the stored event costs. Rollups do
  not store pricing versions.
- **Changing a rate.** Edit the constant (a positive integer) in
  `app/config.py`, change `PRICING_VERSION` by hand, update the tests and
  documented totals that pin the old values, and restart the API. No migration
  or cache clearing is needed; saved responses keep the old amounts on purpose.
  The version is a provenance label: nothing derives it, forces it to change, or
  maps it back to rates.
- **Checked on 2026-12-28** with a temporary test, not committed, that changed
  the API-call rate from 1 to 2 and the version at run time: the old request's
  replay still returned 205, a new request cost 206, the month totalled 411, and
  the rollup was 411 both when first computed and when recomputed. No committed
  test changes a rate at run time.
