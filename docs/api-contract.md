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

A request that fails validation returns `422 validation_error`. This includes a
body that is not sent as `Content-Type: application/json` (missing header, form
data, plain text or binary), malformed or empty JSON, a non-object root, and
missing, unknown or wrongly typed fields. `details.errors` lists only where and
why; submitted values are never returned, although the name of an unknown
field does appear in `loc`:

```json
{ "errors": [ { "type": "missing", "loc": ["body", "prompt"], "msg": "Field required" } ] }
```

A body that cannot be decoded at all (for example invalid UTF-8) returns
`400 http_error`. On protected routes, a missing or invalid API key returns
`401` before the body is validated, except that a body sent as JSON that cannot
be parsed is refused first (`422` if malformed, `400` if undecodable).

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
      "cost_microusd": 204
    }
  }
  ```

  The simulated counts are fixed at 12 input, 0 cached, 18 output and 0
  reasoning tokens. `cost_microusd` is the integer micro-USD cost at the pinned
  rates (`12 x 2,000,000 + 18 x 10,000,000`, divided by 1,000,000, is 204); it
  is never a float and never `null` for a new request. An idempotent replay
  returns the original status and body, so a response saved before Phase 4
  still shows `null`.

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
      "ai_tokens": {
        "used": 340,
        "limit": 100000,
        "remaining": 99660,
        "breakdown": { "input": 136, "cached_input": 0, "output": 204, "reasoning": 0 }
      }
    },
    "cost": {
      "unit": "micro_usd",
      "total": 2448,
      "known_total": 2448,
      "priced_events": 12,
      "unpriced_events": 0,
      "pricing_versions": ["anthropic-sonnet-5-5-2026-12-22"]
    }
  }
  ```

  `remaining` is `max(limit - used, 0)`. `breakdown.input` includes cached
  tokens and `breakdown.output` includes reasoning tokens; they are summed over
  the period's AI-token events. `known_total` is the integer sum of priced
  AI-token event costs in micro-USD. `total` equals `known_total`, except that
  it is `null` when `unpriced_events > 0` (an event with unknown cost), so
  unknown cost is never shown as zero. A period with no events has `total` 0.
  `pricing_versions` lists the distinct versions used. API calls cost 0 and are
  not counted in `priced_events`. Example values are illustrative; all numbers
  are integers.

- A current subscription whose price is not the configured Pro price
  (`price_supported = false`) also returns `402 payment_required`, here and on
  `POST /generate`.

- Errors: `401` missing or invalid key; `402` unsupported price, or no current subscription row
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

Creates a Checkout Session to upgrade a Free tenant to Pro. Test mode or mock
only. The price is server configuration and is not accepted from the client.

- Headers: `Authorization: Bearer <api_key>`. No `Idempotency-Key`.
- Request: `{ "plan_code": "pro" }`. Any other field is rejected.
- Success `200 OK`:

  ```json
  {
    "checkout_session_id": "cs_test_example",
    "checkout_url": "https://checkout.stripe.com/...",
    "expires_at": "2026-12-20T22:00:00Z"
  }
  ```

- Errors: `400 unsupported_plan`; `401`; `402 payment_required`; `403`; `409
  already_subscribed` or `checkout_pending`; `422` extra or missing fields;
  `429 rate_limited` (more than 5 requests per tenant per hour);
  `503 billing_unavailable`.

## `POST /webhooks/stripe`

- Headers: `Stripe-Signature`. No tenant bearer key.
- Body: raw event JSON, at most 256 KiB. The signature is verified with the
  Stripe SDK (300-second tolerance) before any database work. A signature
  dated more than 60 seconds ahead of the server clock is also refused.
- Handled: `checkout.session.completed`, `customer.subscription.updated`,
  `customer.subscription.deleted`. Other types are recorded and ignored.
- Success: `202 { "received": true, "duplicate": false }` for a new event,
  already processed or deferred when returned; `200` with `"duplicate": true`
  for a repeat. Ignored events also return `202`.
- Errors: `400 invalid_signature` or `malformed_event` (includes live-mode
  events); `413 payload_too_large`; `503 billing_unavailable` (unconfigured, or
  events that cannot yet be ordered); `500` persistence failure. Nothing is
  recorded on an error, so redelivery is safe.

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
