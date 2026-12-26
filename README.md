# MeterFlow

A tenant-aware FastAPI usage metering and billing backend backed by PostgreSQL.
It implements `POST /generate`, `GET /usage`, `GET /plans`,
`POST /billing/checkout`, and `POST /webhooks/stripe`.
AI-token cost is calculated in integer micro-USD at pinned rates (see "Cost and pricing").
A separate background worker totals each closed month per tenant (see "Background worker").

**Stripe status.** The Stripe Python SDK is integrated, but it has only been
exercised against a mock provider, a replaced SDK HTTP client, and locally
signed events. No real Stripe account, Checkout page, or webhook delivery has
been used or verified. FlyRank approved this because Stripe registration is
unavailable in Pakistan.

## Prerequisites

- Python 3.11 or newer (see `pyproject.toml`).
- A local or disposable PostgreSQL server. SQLite is not used.
- `psql`/`createdb` from your PostgreSQL installation if you use the
  command-line examples below.
- PowerShell examples are shown; adapt the environment-variable syntax for
  your shell.

## Environment variables

Copy the template and replace every placeholder locally. Never commit `.env`.

| Variable | Used by | Purpose |
|---|---|---|
| `DATABASE_URL` | FastAPI application (`app/config.py`, `app/db.py`) | Runtime connection as the least-privilege `meterflow_app` role. This role is subject to RLS, cannot bypass it, and cannot update subscription status or usage events. |
| `MIGRATION_DATABASE_URL` | Alembic only (`alembic/env.py`) | Connection as a database owner/migration role. Migrations create tables owned by this role, create/grant access for `meterflow_app`, and seed plans. The API never uses this credential at runtime. |
| `METERFLOW_TEST_ADMIN_URL` | Integration tests only | Owner connection to the dedicated test database. |
| `METERFLOW_TEST_APP_URL` | Integration tests only | `meterflow_app` connection to the **same** dedicated test database. |
| `METERFLOW_TEST_BILLING_URL` | Phase 3 tests only | `meterflow_billing` connection to the same test database. Phase 3 tests are skipped without it. |
| `BILLING_DATABASE_URL` | `app/billing/service.py` only | Connection as `meterflow_billing`. Any other role is refused. |
| `STRIPE_PROVIDER` | Checkout | `mock` (offline) or `stripe` (SDK, test mode). |
| `STRIPE_SECRET_KEY` | SDK adapter | `sk_test_` or `rk_test_` only; live keys are refused. |
| `STRIPE_WEBHOOK_SECRET` | Webhook | Signing secret used to verify `Stripe-Signature`. |
| `STRIPE_PRO_PRICE_ID` | Checkout and webhook | The only price that can grant Pro. |
| `STRIPE_SUCCESS_URL`, `STRIPE_CANCEL_URL` | Checkout | Browser return URLs. Returning changes no plan. |
| `WORKER_DATABASE_URL` | `python -m app.worker` only | Connection as `meterflow_worker`. Any other role is refused. |
| `WORKER_MAX_ATTEMPTS` | Worker | Total attempts per job, 1-10 (default 3); stored on the job when it is queued. |
| `WORKER_RETRY_BASE_SECONDS` | Worker | First retry delay, doubled each time (default 5). |
| `WORKER_LEASE_SECONDS`, `WORKER_POLL_SECONDS` | Worker | Crash-recovery lease (60) and idle wait (2). |
| `METERFLOW_DEMO_ADMIN_URL` | `scripts.demo_seed` only (development) | Owner connection to a local database ending in `_demo`. |
| `METERFLOW_TEST_WORKER_URL` | Worker tests only | `meterflow_worker` connection to the same test database. Worker tests are skipped without it. |

All `STRIPE_*` settings and `BILLING_DATABASE_URL` are optional at startup.
Billing endpoints answer `503` until they are configured.

`.env.example` contains `replace-me` placeholders only. Replace them in your
local `.env` or process environment; do not commit real passwords, connection
strings, or API keys.

## Application database setup

Create the application database first (substitute your local PostgreSQL
administrator and host as needed):

```powershell
createdb -h localhost -U postgres meterflow
```

Install dependencies, configure the environment, and migrate:

```powershell
py -m pip install -r requirements.txt
copy .env.example .env
# Edit .env locally: set a real MIGRATION_DATABASE_URL for the `meterflow`
# database above. Leave DATABASE_URL to be aligned after role provisioning.
py -m alembic upgrade head
```

What the migrations do:

1. `20261214_0001_phase2_core` creates the tables, RLS policies, protected
   tenant-context functions, and the `meterflow_app` login role **without a
   password**, with no superuser, createdb, replication, or `BYPASSRLS`
   capability.
2. The same initial migration seeds the plan catalog — see “Seed data” below.
3. `20261214_0002_audit_hardening` clears any pre-existing `meterflow_app`
   password (`PASSWORD NULL`), tightens grants, and makes unknown AI-token
   cost nullable (historical events keep it; new events are priced in Phase 4).
   Phase 4 adds no migration.

Because the hardening migration clears the application-role password,
provision it **after** migrating, using your secret manager or PostgreSQL
administration tooling (for example, as a PostgreSQL administrator, set a
password for `meterflow_app` interactively; never paste a real password into
this README, source control, or a committed script). Then update
`DATABASE_URL` in `.env` so its password matches the provisioned password.

3. `20261220_0003_stripe_billing` adds `stripe_checkout_sessions`,
   `stripe_webhook_events`, and the `meterflow_billing` role (no password,
   superuser, createdb, createrole, or `BYPASSRLS`). Existing policies and
   `meterflow_app` grants are unchanged. It is forward-only.

4. `20261220_0004_price_support` adds `subscriptions.price_supported`
   (default true). It is forward-only.

5. `20261225_0005_background_jobs` adds `background_jobs`, `job_alerts`,
   `usage_rollups` and the `meterflow_worker` role. Existing tables and data are
   not changed. It is forward-only: `alembic downgrade` refuses, because it
   would discard job history, alerts and rollups.

6. `20261225_0006_worker_column_grants` narrows `meterflow_worker`'s read
   access on `usage_events` from the whole table to the nine columns the rollup
   uses. It changes no data, policy or other role. It is forward-only.

As with `meterflow_app`, set a password for `meterflow_billing` and
`meterflow_worker` yourself after migrating, then put them in
`BILLING_DATABASE_URL` and `WORKER_DATABASE_URL`.

## Seed data

There is no separate seed command and no duplicate seed script. The initial
migration (`alembic/versions/20261214_0001_phase2_core.py`) inserts the two
plans:

- Free (`00000000-0000-0000-0000-000000000001`): 1,000 API calls and
  100,000 AI tokens per UTC calendar month.
- Pro (`00000000-0000-0000-0000-000000000002`): 100,000 API calls and
  10,000,000 AI tokens per UTC calendar month.

Do not insert these rows again manually. Tenants, subscriptions, and API keys
are not seeded by migrations; create a local development tenant as described
next if you want to call the authenticated endpoints by hand. For the
background worker alone, see "Fresh-install demonstration" below.

## Local development provisioning (development only)

The schema has no tenant-registration endpoint. For local manual testing
only, create a tenant, a current Free subscription, and an API key with the
database-owner connection. **Store only the SHA-256 hash of the API key** —
never insert a plaintext API key, and never commit a raw key, a filled-in
`.env`, or the scratch script below.

Save this snippet as a temporary local script outside the repository (for
example under `%TEMP%`), set `DEV_ADMIN_URL` in your own terminal to an owner
connection string for your **local development** database only, run it, copy
the printed raw key into your password manager/your current shell session,
then delete the scratch script:

```python
import hashlib
import os
import secrets
import uuid

import psycopg

admin_url = os.environ["DEV_ADMIN_URL"]  # e.g. postgresql://<owner>@127.0.0.1:5432/meterflow
tenant_id = uuid.uuid4()
subscription_id = uuid.uuid4()
key_id = uuid.uuid4()
free_plan_id = "00000000-0000-0000-0000-000000000001"  # seeded by the initial migration

raw_key = "meterflow_dev_" + secrets.token_hex(32)  # printed once below; never stored
key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
key_prefix = raw_key[:16]

with psycopg.connect(admin_url) as conn:
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO tenants (id, name, status, created_at, updated_at) "
            "VALUES (%s, %s, 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (tenant_id, "Local dev tenant"),
        )
        cur.execute(
            "INSERT INTO subscriptions "
            "(id, tenant_id, plan_id, status, ended_at, created_at, updated_at) "
            "VALUES (%s, %s, %s, 'active', NULL, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            (subscription_id, tenant_id, free_plan_id),
        )
        cur.execute(
            "INSERT INTO tenant_api_keys "
            "(id, tenant_id, name, key_prefix, key_hash, created_at, revoked_at) "
            "VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP, NULL)",
            (key_id, tenant_id, "local-dev", key_prefix, key_hash),
        )
    conn.commit()

print("Tenant ID:", tenant_id)
print("API key (shown once; store it only in your password manager):", raw_key)
```

Notes:

- This mirrors the test helper in `tests/conftest.py` (`provision_tenant`):
  the database stores `key_prefix` plus the SHA-256 `key_hash` only; the raw
  key exists only in the terminal output and your own secret store.
- Run this only against a local development database with an owner
  connection. Never point it at a shared/production database and never commit
  `DEV_ADMIN_URL`, the raw key, or the generated values.
- To revoke the key later, a database owner can set
  `tenant_api_keys.revoked_at` for that key row.

## Run the application

After the application database is migrated and `DATABASE_URL` in `.env`
matches the provisioned `meterflow_app` password:

```powershell
py -m uvicorn app.main:app --reload
```

`GET /plans` is public. `POST /generate` and `GET /usage` require
`Authorization: Bearer <api_key>` from a provisioned tenant as described
above; `/generate` also requires an `Idempotency-Key` header.

## Billing

1. `POST /billing/checkout` with `{"plan_code": "pro"}` and a bearer key
   returns a session ID and URL. The plan does not change yet. With
   `STRIPE_PROVIDER=mock` the URL is a non-working `.invalid` address.
2. `POST /webhooks/stripe` verifies the signature over the raw body, then
   applies `checkout.session.completed`, `customer.subscription.updated`, or
   `customer.subscription.deleted`. A new event returns `202`, a duplicate
   `200`.

State rules (see `app/billing/service.py`):

- The tenant comes from the stored Checkout Session, then from the bound Stripe
  subscription ID. Event metadata is never read.
- Subscription events that arrive before checkout completion are stored as
  deferred, and replayed only if customer and Pro price match the binding.
- Cancellation is final and returns the tenant to Free.
- A subscription update without the configured `STRIPE_PRO_PRICE_ID` (another,
  missing, or unknown price, or more than one item) removes Pro access at once.
  `status` still shows what Stripe reported and the plan is not switched to
  Free; `price_supported` becomes false, and `POST /generate` and `GET /usage`
  return `402`. `POST /billing/checkout` returns `409`, so a second
  subscription is not sold.
- A newer update with the Pro price restores access, subject to the usual
  status rules. Older updates cannot, and nothing restores a canceled
  subscription.
- A `402` already saved for a `/generate` idempotency key is replayed for that
  key even after access returns; use a new key.
- Older updates are ignored. Conflicting updates with the same timestamp are
  resolved from the provider's current subscription; if that is unavailable the
  delivery fails with `503` for Stripe to retry. The lookup is used only if it
  names the same subscription and the customer bound by checkout. An unreadable
  or mismatched response is never used: it cannot restore access, and an
  unsupported price still blocks immediately. The mock provider holds no state,
  so under `mock` such a conflict stays unresolved.

## Background worker

**Job:** `monthly_usage_rollup`. For one tenant and one closed UTC month it
totals the usage events (API calls, token classes, known cost, priced and
unpriced counts) into `usage_rollups`, giving a stored record of past months
off the request path. It calls no external service, changes no subscription,
quota or usage event, and creates no invoice or charge. No real Stripe account
is needed.

```text
enqueue (CLI, or the running worker for last month)
   -> background_jobs: pending
   -> claimed (FOR UPDATE SKIP LOCKED, lease): running
        success            -> completed  (rollup and state commit together)
        error, attempts left -> retrying -> running
        error, none left     -> failed + one job_alerts row + ERROR log
```

```powershell
# WORKER_DATABASE_URL must be set (.env or the environment).
py -m app.worker run                        # continuous; queues last month itself
py -m app.worker enqueue --month 2026-11    # queue one closed month
py -m app.worker run --once                 # run everything due, then exit
py -m app.worker status                     # jobs, one JSON object per line
py -m app.worker rollups --month 2026-11    # stored totals, one tenant per line
py -m app.worker alerts                     # permanent failures
```

`status`, `rollups` and `alerts` are **operator commands that show every
tenant** (by ID, never by name). Do not give the worker credential to a tenant.
In `rollups`, `total_cost_microusd` is `null` when any event that month has an
unknown cost, as in `GET /usage`; `known_cost_microusd` covers the priced events.
A rollup is an operational snapshot, not an invoice, and pricing versions are
not stored in it.

### Fresh-install demonstration

Run these in one PowerShell window from the repository root, with the
requirements installed. They create a **throwaway PostgreSQL server** under
`%TEMP%` on port 55433, so no existing database or role is touched. Replace
`<owner-password>` and `<worker-password>` with two made-up passwords made of
letters and digits, and adjust `$pg` to your PostgreSQL `bin` folder.

The database, the worker process, the errors and the retries are real. The
tenant and its usage are **simulated**: `scripts.demo_seed` inserts three
requests, priced by the real pricing function, dated in the chosen month.

<!-- demo:success -->
```powershell
$pg = "C:\Program Files\PostgreSQL\18\bin"
$demo = Join-Path $env:TEMP "meterflow-demo"
if (Test-Path $demo) { throw "Remove $demo first." }
if (Get-NetTCPConnection -LocalPort 55433 -State Listen -ErrorAction SilentlyContinue) { throw "Port 55433 is in use." }
New-Item -ItemType Directory $demo | Out-Null
$env:PGPASSWORD = "<owner-password>"
Set-Content "$demo\pw.txt" $env:PGPASSWORD
& "$pg\initdb.exe" -D "$demo\data" -U demo_owner --auth=scram-sha-256 --pwfile="$demo\pw.txt" -E UTF8
& "$pg\pg_ctl.exe" -D "$demo\data" -o "-p 55433 -c listen_addresses=127.0.0.1" -l "$demo\server.log" -w start
& "$pg\createdb.exe" -h 127.0.0.1 -p 55433 -U demo_owner meterflow_demo

$env:MIGRATION_DATABASE_URL = "postgresql+psycopg://demo_owner:<owner-password>@127.0.0.1:55433/meterflow_demo"
py -m alembic upgrade head
& "$pg\psql.exe" -h 127.0.0.1 -p 55433 -U demo_owner -d meterflow_demo -c "ALTER ROLE meterflow_worker PASSWORD '<worker-password>'"
$env:WORKER_DATABASE_URL = "postgresql+psycopg://meterflow_worker:<worker-password>@127.0.0.1:55433/meterflow_demo"
$env:METERFLOW_DEMO_ADMIN_URL = "postgresql://demo_owner:<owner-password>@127.0.0.1:55433/meterflow_demo"

py -m scripts.demo_seed --month 2026-11 --yes
py -m app.worker enqueue --month 2026-11
py -m app.worker run --once
py -m app.worker status
py -m app.worker rollups --month 2026-11
```

Expected: the job is `completed` after 1 attempt, and the rollup shows 3 API
calls, 90 AI tokens and a cost of 612 micro-USD.

**Optional failure alert.** Take away one permission the job needs, then watch
three attempts fail. `run --once` only runs what is due, so it is repeated after
each retry delay (1 s, then 2 s).

<!-- demo:failure -->
```powershell
$env:WORKER_RETRY_BASE_SECONDS = "1"
& "$pg\psql.exe" -h 127.0.0.1 -p 55433 -U demo_owner -d meterflow_demo -c "REVOKE INSERT ON usage_rollups FROM meterflow_worker"
py -m app.worker enqueue --month 2026-10
py -m app.worker run --once
Start-Sleep -Seconds 2
py -m app.worker run --once
Start-Sleep -Seconds 3
py -m app.worker run --once
py -m app.worker status
py -m app.worker alerts
& "$pg\psql.exe" -h 127.0.0.1 -p 55433 -U demo_owner -d meterflow_demo -c "GRANT INSERT ON usage_rollups TO meterflow_worker"
```

Expected: the October job is `failed` after 3 attempts, with one alert of
category `database_error:42501`.

**Clean up** the throwaway server (only this folder is deleted):

<!-- demo:cleanup -->
```powershell
& "$pg\pg_ctl.exe" -D "$demo\data" -m fast -w -t 180 stop
if ($LASTEXITCODE -eq 0) { Remove-Item -Recurse -Force $demo }
Remove-Item Env:PGPASSWORD, Env:MIGRATION_DATABASE_URL, Env:WORKER_DATABASE_URL, Env:METERFLOW_DEMO_ADMIN_URL, Env:WORKER_RETRY_BASE_SECONDS -ErrorAction SilentlyContinue
```

### Behaviour

- **Retries.** Three attempts in total by default; the delay after attempt *n*
  is `WORKER_RETRY_BASE_SECONDS x 2^(n-1)` (5 s, then 10 s). For production use
  a base of 60 s or more and a lease of 300 s.
- **Permanent input errors** (a month that is not closed, with a one-hour grace)
  are refused at enqueue, or fail on the first attempt without retries.
- **Alerts.** A job becomes `failed` in the same transaction that writes its
  alert. The alert and the `JOB_FAILED_ALERT` log line hold identifiers,
  attempt count, a failure category (such as `database_error:42501`) and time,
  never exception messages.
- **Scheduling.** Only `run` schedules, every 60 s, and **only the previous
  month**. `run --once` never schedules. If no worker runs for more than a
  month, the months in between are **not** caught up: queue each with
  `enqueue --month`. A tenant created after a month was queued gets a job at
  the next scheduling pass only while that month is still the previous one.
- **Scheduler errors** are logged as `worker_schedule_error` and do not stop
  queued jobs; scheduling is tried again 60 s later.
- **Database outage.** `run` stays up, logs `worker_database_error` and carries
  on when the database returns. Nothing is processed or marked complete
  meanwhile, and an outage raises no alert. The one-shot commands exit with an
  error.
- **Concurrency.** Several workers may run. A job is unique per type, tenant and
  month, so queuing it twice does nothing.

**When a worker stops mid-job** (the attempt it used still counts):

| Situation | What happens |
|---|---|
| Process dies | Its transaction rolls back; another worker takes the job after the lease. |
| Process freezes but stays connected, between statements | PostgreSQL ends its idle transaction after one lease (`idle_in_transaction_session_timeout`, set on worker connections), which frees the job. It can no longer commit. |
| Network lost | Same as above if the transaction is idle. Not tested with a real network partition; detection also depends on the server's TCP settings. |
| Statement still running | Not affected by the idle timeout. The rollup statement is limited to one lease (`statement_timeout`), so a month too large for the lease fails and is retried: raise `WORKER_LEASE_SECONDS`. |

**Limits.** Nothing sends the alert anywhere (no email or chat): read the log or
run `alerts`. The worker does not start with the API; you run it. A `failed`
job stays failed; to run it again, a database owner **deletes** its
`background_jobs` row (this also deletes the alert) and queues it again.
Resetting the row with `UPDATE` instead keeps the old alert and adds no new one.
Rollups are not exposed by the API and are not recomputed once completed, so
usage imported into a month afterwards is not included.

## Cost and pricing

AI-token cost is calculated in integer micro-USD (1,000,000 micro-USD = $1)
inside the `/generate` transaction and stored on the `ai_token` usage event with
the pricing version. No floating-point number is used for money.

```text
cost_microusd = round_half_up(
    ((input - cached) * input_rate + cached * cached_rate + output * output_rate)
    / 1,000,000)
```

- `cached` is the part of `input` read from cache; it is charged at the cheaper
  rate instead of the input rate, not in addition to it.
- `output` already includes `reasoning` tokens. Reasoning is validated
  (`reasoning <= output`) but never priced separately, so it is never counted twice.
- Rates are pinned as integer constants in `app/config.py` (not environment
  variables), in micro-USD per million tokens. They are Anthropic's API
  standard prices for Claude Sonnet 5.5 as read from
  <https://platform.claude.com/docs/en/about-claude/pricing> on 2026-12-22:

| Token class | Published | Pinned rate | Version |
|---|---|---|---|
| Input | $2 / MTok | `2,000,000` | `anthropic-sonnet-5-5-2026-12-22` |
| Cached input (cache read) | $0.10 / MTok | `100,000` | |
| Output (includes reasoning) | $10 / MTok | `10,000,000` | |

- The simulated `/generate` event is always 12 input, 0 cached, 18 output and
  0 reasoning tokens: `12 x 2,000,000 + 18 x 10,000,000 = 204,000,000`, divided
  by 1,000,000 is exactly **204 micro-USD** ($0.000204). No AI provider is
  called; the rates only price the simulated tokens.
- **API calls** are metered against the quota but cost **0** micro-USD, because
  no separate API-call price has been specified.
- Each event is rounded once and stored; a month's total is the sum of stored
  event costs, so it can differ by a few micro-USD from rounding the whole month
  once. Changing the rates later affects only new events: every event keeps its
  own `pricing_version`, and history is never repriced or backfilled.
- **Unknown is not zero.** Events recorded before pricing existed keep a `NULL`
  cost. If any event this month is unpriced, `cost.total` is `null` and
  `known_total` still shows the priced part. A month with no events costs `0`.

`GET /usage` reports, for the current UTC month (`[start, end)` on
`occurred_at`):

```json
{
  "period": {"start": "2026-12-01T00:00:00Z", "end": "2027-01-01T00:00:00Z"},
  "subscription": {"plan": "free", "status": "active"},
  "usage": {
    "api_calls": {"used": 1, "limit": 1000, "remaining": 999},
    "ai_tokens": {"used": 30, "limit": 100000, "remaining": 99970,
      "breakdown": {"input": 12, "cached_input": 0, "output": 18, "reasoning": 0}}
  },
  "cost": {"unit": "micro_usd", "total": 204, "known_total": 204,
           "priced_events": 1, "unpriced_events": 0,
           "pricing_versions": ["anthropic-sonnet-5-5-2026-12-22"]}
}
```

`breakdown.input` includes cached tokens and `breakdown.output` includes
reasoning tokens. Cached and reasoning counts other than zero are exercised by
unit tests and seeded database events, not by `/generate`.

The cost model assumes `cached` means cache *reads*. Anthropic also bills cache
*writes* (1.25x or 2x the input price); the schema has no field for them, so
they are not modelled. Anthropic's API reports cache reads outside
`input_tokens`; a real adapter would add them in before storing.

## Request limits and deployment

- **Webhook timestamps.** After the SDK verifies the signature, a signature
  older than 300 seconds or more than 60 seconds in the future is refused
  (`400`). The 60-second allowance for clock drift is this project's choice;
  Stripe does not publish one.
- **Checkout** is limited to 5 Checkout Session requests per tenant per hour,
  counting failed provider calls; the sixth gets `429 rate_limited`. This
  protects the provider calls and needs no shared state, because it is counted
  in the database.
- **Webhook** is not limited inside the application. A request without a valid
  signature costs one HMAC check and no database work, the body is capped at
  256 KiB, and a limit on the endpoint could delay real deliveries during a
  burst. Apply limits at your reverse proxy or gateway instead: a generous
  per-IP request rate, the same 256 KiB body cap, and optionally an allow-list
  of Stripe's published webhook source IPs.
- A replayed, validly signed delivery inside the 300-second window is absorbed
  by event-ID deduplication.
- `/generate`, `/usage`, and `/plans` have quota checks but no request-rate
  limit; that was true before Phase 3.

## Integration tests

The tests require PostgreSQL (not SQLite) and a **separate dedicated test
database whose name ends in `_test`** (for example `meterflow_test`). The
test fixture truncates tenant tables, so it refuses any database whose name
does not end in `_test` and requires both test URLs to name the same
database.

> **Warning:** never point `METERFLOW_TEST_ADMIN_URL` or
> `METERFLOW_TEST_APP_URL` at the application database (`meterflow`). Both
> variables must point to the same dedicated `*_test` database — the admin
> URL as the test-database owner, the app URL as `meterflow_app`. Pointing
> them at the application database would truncate application data.

Create and migrate the dedicated test database first. `MIGRATION_DATABASE_URL`
must point to that same `*_test` database for this Alembic run:

```powershell
createdb -h localhost -U postgres meterflow_test

$env:MIGRATION_DATABASE_URL = 'postgresql+psycopg://<test-owner>@127.0.0.1:5432/meterflow_test'
py -m alembic upgrade head

$env:METERFLOW_TEST_ADMIN_URL = 'postgresql://<test-owner>@127.0.0.1:5432/meterflow_test'
$env:METERFLOW_TEST_APP_URL = 'postgresql+psycopg://meterflow_app:<app-password>@127.0.0.1:5432/meterflow_test'
$env:METERFLOW_TEST_BILLING_URL = 'postgresql+psycopg://meterflow_billing:<billing-password>@127.0.0.1:5432/meterflow_test'
$env:METERFLOW_TEST_WORKER_URL = 'postgresql+psycopg://meterflow_worker:<worker-password>@127.0.0.1:5432/meterflow_test'
py -m pytest -v
```

Replace `<test-owner>` and `<app-password>` locally for your PostgreSQL setup
(or use your local trust-auth test cluster’s passwordless form); never commit
the filled-in values. The migration run creates/seeds the test database,
including the Free/Pro plans and the `meterflow_app` role. Running pytest
afterwards reuses that already-migrated test database.

Phase 3 tests sign their events at run time with a randomly generated secret;
no Stripe credentials are needed.

## Known limitations

- Nothing is verified against real Stripe. In particular, the event payload
  shapes and the webhook endpoint's API version are unconfirmed.
- Price support is decided when an event is processed. Changing
  `STRIPE_PRO_PRICE_ID` does not re-evaluate existing subscriptions until their
  next update.
- The webhook endpoint has no in-application rate limit (see "Request limits
  and deployment"), and `stripe_checkout_sessions` and `stripe_webhook_events`
  have no retention policy.
- The checkout limit is counted per tenant in the database, so concurrent
  requests could exceed it by a small margin.
- Delayed payment methods (`checkout.session.async_payment_succeeded`),
  `invoice.*` events, refunds, and plan changes are not handled.
- Webhook events are processed inside the webhook request; the background
  worker does not process them, and Stripe's redelivery is their retry.
- A deferred event that never matches a checkout stays stored.
- If saving a created Session fails, a payment for it is not recognised
  (`unknown_session`) and needs manual reconciliation.
- Pricing is a simulation: no AI provider is called, `/generate` always uses 12/0/18/0
  tokens, and cache writes are not modelled. Rates are a dated snapshot of a
  published price list and must be reviewed by hand before reuse.
- Events recorded before Phase 4 keep an unknown (`NULL`) cost; there is no
  backfill, so a month that contains one reports `total: null`.
- `/usage` covers the current UTC month only; there is no history or invoice endpoint.
- One API process holds both database credentials; the separate role limits
  what each query path can do, not what a fully compromised process can do.
