# MeterFlow API contract

All JSON uses UTF-8. Tenant routes derive tenant identity from
`Authorization: Bearer <api_key>`; clients must not send a tenant ID to select
their account. `/plans` is public. Stripe webhooks use the raw request body and
`Stripe-Signature`, not bearer authentication.

Errors use one shape:

```json
{
  "error": {
    "code": "quota_exceeded",
    "message": "The monthly API-call quota would be exceeded.",
    "details": {
      "usage_type": "api_call",
      "used": 1000,
      "requested": 1,
      "limit": 1000,
      "period_start": "2026-12-01T00:00:00Z"
    }
  },
  "request_id": "uuid"
}
```

`details` may be `null` when not applicable. Error codes are stable machine
identifiers. The request ID is a server-generated correlation ID.

## `POST /generate`

Dummy billable action; does not call an AI provider. The server simulates token
usage and records exactly one `api_call` event and one `ai_token` event.

- Headers: `Authorization: Bearer <api_key>`,
  `Idempotency-Key: <opaque client-generated value>` (required; 1–255
  characters).
- Request:

  ```json
  { "prompt": "Summarize this sample text." }
  ```

- Success `200 OK`:

  ```json
  {
    "metering_request_id": "uuid",
    "result": { "text": "Simulated response." },
    "usage": {
      "api_calls": 1,
      "ai_tokens": {
        "input": 12,
        "cached_input": 0,
        "output": 18,
        "reasoning": 0,
        "total": 30
      },
      "cost_microusd": null
    }
  }
  ```

  Counts above illustrate the response shape only; simulated token counts and
  configured pricing are not prescribed by this example. `cost_microusd` is
  `null` while pricing is unconfigured; unknown cost is never represented as
  zero. When known, cost is an integer. An idempotent replay returns the
  original status and body.

- Errors: `400` malformed `Idempotency-Key`; `401` missing or invalid key;
  `402` missing or non-usable subscription; `403` suspended tenant; `409` same
  key reused for a different operation or normalized request body; `429` quota exceeded;
  `422` schema validation error; `500` unexpected server failure. The 429
  `usage_type` is either `api_call` or `ai_token`; the response reports the
  relevant used, requested, limit, and UTC period.

Quota rejection is saved as the idempotent result but creates no usage events.
The exact limit is accepted; a positive request beyond it is rejected. An
internal transaction failure is rolled back and is retryable.

## `GET /usage`

Returns the authenticated tenant's current UTC calendar-month counters and
subscription state. When a tenant has a current subscription row — including an
`active`, `trialing`, or other non-usable status — this read remains available
so the client can inspect usage and subscription status. If the tenant has no
current subscription row, the endpoint returns `402 Payment Required`:

```json
{
  "error": {
    "code": "payment_required",
    "message": "A current subscription is required to report usage.",
    "details": null
  },
  "request_id": "uuid"
}
```

This `402` behaviour is an intentional Phase 2 decision. The original Phase 1
contract described usage reads for inactive subscriptions differently; Phase 2
keeps reads available whenever a current subscription row exists (whatever its
status) and reserves `402` for the case where there is no current subscription
row to report against. See `docs/decisions.md`.

- Headers: `Authorization: Bearer <api_key>`.
- Success `200 OK`:

  ```json
  {
    "period": {
      "start": "2026-12-01T00:00:00Z",
      "end": "2027-01-01T00:00:00Z"
    },
    "subscription": { "plan": "free", "status": "active" },
    "usage": {
      "api_calls": { "used": 12, "limit": 1000, "remaining": 988 },
      "ai_tokens": { "used": 340, "limit": 100000, "remaining": 99660 }
    },
    "cost": { "unit": "micro_usd", "total": null }
  }
  ```

  `remaining` is `max(limit - used, 0)`. `total` is `null` if any AI-token
  event in the current period has unknown cost; otherwise it is the integer
  sum of AI-token event costs in micro-USD, not a floating-point dollar value.
  API calls have no separate provider-cost charge in the core model. Example
  values are illustrative.

- Errors: `401` missing or invalid key; `402` no current subscription row
  (`payment_required`: `"A current subscription is required to report usage."`,
  `details` is `null`); `403` suspended tenant; `500` unexpected server failure.

## `GET /plans`

Lists active plans, their two monthly quotas, and display names. It is public
and does not expose Stripe secrets or imply a subscription price.

- Headers: none required.
- Success `200 OK`:

  ```json
  {
    "plans": [
      {
        "code": "free",
        "name": "Free",
        "monthly_limits": { "api_calls": 1000, "ai_tokens": 100000 }
      },
      {
        "code": "pro",
        "name": "Pro",
        "monthly_limits": {
          "api_calls": 100000,
          "ai_tokens": 10000000
        }
      }
    ]
  }
  ```

- Errors: `500` unexpected server failure.

## `POST /billing/checkout`

Creates a Stripe Checkout session to upgrade an eligible tenant from Free to
Pro. Test mode only; Stripe price IDs are configured in a later phase and are
not accepted from the client.

- Headers: `Authorization: Bearer <api_key>`. This endpoint is not a billable
  usage request, so the MeterFlow `Idempotency-Key` contract for `/generate`
  does not apply.
- Request:

  ```json
  { "plan_code": "pro" }
  ```

- Success `200 OK`:

  ```json
  {
    "checkout_session_id": "cs_test_example",
    "checkout_url": "https://checkout.stripe.com/...",
    "expires_at": "2026-12-11T22:00:00Z"
  }
  ```

- Errors: `400` unsupported plan; `401` missing or invalid key; `402`
  non-usable subscription/payment restriction; `403` suspended tenant; `409`
  tenant already has Pro or another conflicting subscription state;
  `503` test-mode Stripe unavailable; `500` unexpected server failure.

## `POST /webhooks/stripe`

Accepts Stripe subscription lifecycle events. Verify the signature against the
raw body using a test-mode webhook secret before parsing or persisting. Required
events: `checkout.session.completed`, `customer.subscription.updated`, and
`customer.subscription.deleted`.

- Headers: `Stripe-Signature: <Stripe signature>`. No tenant bearer key.
- Request: raw Stripe event JSON; the event ID, event type, and relevant
  subscription/customer identifiers are persisted for deduplication and
  processing.
- Success: `202 Accepted` when a new verified event is durably queued; `200 OK`
  for an already-recorded duplicate event.

  New event response:

  ```json
  { "received": true, "duplicate": false }
  ```

  Duplicate response:

  ```json
  { "received": true, "duplicate": true }
  ```

- Errors: `400` invalid signature or malformed event; `500` persistence failure
  (Stripe should retry).

Webhook processing synchronizes local subscription state idempotently. Event
IDs are unique in storage; retries are handled by the background worker.

## Shared status semantics

- `401 Unauthorized`: absent, invalid, or revoked API key.
- `402 Payment Required`: no usable subscription or a payment-restricted
  subscription (`past_due`, `unpaid`, `incomplete`, `incomplete_expired`,
  `paused`, canceled, or missing). `active` and `trialing` are usable.
- `403 Forbidden`: the authenticated tenant is suspended.
- `429 Too Many Requests`: this action would exceed the relevant monthly
  usage quota, with `api_call` or `ai_token` identified in error details.
- `409 Conflict`: an idempotency key is reused for different request content.
- `422 Unprocessable Content`: request schema validation failed.
