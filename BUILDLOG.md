# MeterFlow Build Log

## Phase 2 - Core Billing Logic

Implemented with the assistance of Copilot SDK in VS Code.

### Decisions

- FastAPI, SQLAlchemy, Alembic, Pydantic, and psycopg implement the documented
  FastAPI/PostgreSQL architecture.
- PostgreSQL is the primary integration-test database.
- The migration creates `meterflow_app` without a password; deployment
  credentials must be provisioned separately. The role has no superuser or
  `BYPASSRLS` capability and protected tables are owned by the migration role.
- Tenant context is stored in a protected table and scoped to the current
  PostgreSQL backend and transaction. Only the API-key security-definer
  function can establish it; RLS policies do not trust a caller-settable GUC.
- API-key verification uses a narrowly scoped `SECURITY DEFINER` function with a
  fixed search path.
- `/generate` reserves a metering request, locks the current subscription,
  checks both monthly quotas, and atomically inserts at most one API-call event
  and one AI-token event.
- `/generate` simulates 12 input tokens and 18 output tokens. The quantity is
  30. No provider pricing is configured, so the AI-token event is stored with
  `pricing_version = NULL` and `cost_microusd = NULL`; unknown cost is not
  represented as zero.
- Quota and payment outcomes are stored in completed idempotency responses.
- `usage_events` grants no update/delete privilege to the application role.

### Validation

- Initial PostgreSQL run exposed a row-lock issue: `FOR UPDATE` attempted to
  lock joined plan rows. The implementation was corrected to
  `FOR UPDATE OF s`, locking only the tenant subscription row.
- The PostgreSQL integration suite then passed all 10 tests.

## Security audit remediation

- Removed the fixed application-role password. The hardening migration clears
  any existing password; provision a deployment-specific password separately.
- Made the migration's database `CONNECT` grant use `current_database()`.
- Restricted integration tests to the same explicitly configured PostgreSQL
  database whose name ends in `_test`; they refuse other database names.
- Replaced the caller-settable tenant GUC with a protected, transaction-scoped
  context record. The API role cannot read/write context rows or update
  subscription status; usage events remain append-only.
- Made unknown AI event cost nullable and updated the documented response
  contract. `/usage` cost total is null if any current-month AI event is
  unpriced.
- Revision `20261214_0002` is intentionally forward-only; reversing it would
  reintroduce the unsafe GUC context or require discarding unknown-cost state.
- Fresh PostgreSQL migration to revision `20261214_0002` completed successfully.
- Post-remediation PostgreSQL suite: 12 passed, 0 failed, with two dependency
  deprecation warnings. Full output and test names are in `EVIDENCE.md`.

## Phase 2 Cleanup (2026-12-14)

- **Layered architecture cleanup (`app/main.py`)**: Replaced stale `app.metering` imports and raw SQL in `app/main.py` with `AuthenticationService`, `MeteringService`, `UsageService`, and `PlanService` from `app/services.py` (backed by `MeteringRepository` and SQLAlchemy 2.x models).
- **Consistent error handling & request ID (`app/main.py`)**: Added HTTP middleware to assign/propagate `X-Request-ID` on every response, added `StarletteHTTPException` and global `Exception` handlers returning a consistent JSON error envelope with `request_id` and no internal exception details, and preserved `DomainResult` (`400`, `401`, `402`, `403`, `409`, `429`) and `RequestValidationError` (`422`) responses.
- **API contract (`docs/api-contract.md`)**: Updated `GET /usage` documentation to reflect the `402` (`payment_required`) response when a tenant has no current subscription.
- **Forward-only migration docs (`alembic/versions/20261214_0002_audit_hardening.py`)**: Documented why `20261214_0002` is intentionally forward-only and why `downgrade()` is unsupported.
- **Tests (`tests/test_phase2.py`)**: Added `test_unexpected_error_returns_500_with_request_id_and_no_internals` and `test_expected_http_errors_preserve_status_and_request_id`.
- **AI assistance**: Antigravity assisted with the Phase 2 cleanup edits, documentation updates, and verification checks.
- **PostgreSQL regression verification (2026-12-14)**: Fixed `MeteringRepository.flush()` and `UsageService.current_usage` / `PlanService.active_plans` wiring; ran `alembic upgrade head` and `pytest tests/test_phase2.py -vv` against a disposable PostgreSQL 18 cluster (`meterflow_phase2_test` on port `55432`); all 14 tests passed (`14 passed, 2 warnings in 8.01s`), and the disposable cluster was stopped afterward.

## Final Phase 2 Cleanup (2026-12-15)

Implemented with the assistance of Kilo.

- **`/usage` 402 contract (`docs/api-contract.md`, `docs/decisions.md`)**: Documented the exact implemented response — HTTP `402`, code `payment_required`, message `"A current subscription is required to report usage."`, `details: null`, plus top-level `request_id` — and recorded in `docs/decisions.md` that returning `402` only when no current subscription row exists (while still serving reads for any current row, including non-usable statuses) is an intentional Phase 2 deviation from the original Phase 1 wording. Endpoint behaviour was not changed.
- **Evidence completion (`EVIDENCE.md`)**: Added the exact names of `test_unexpected_error_returns_500_with_request_id_and_no_internals` and `test_expected_http_errors_preserve_status_and_request_id` to the historical cleanup section, preserving its recorded result (`14 passed, 2 warnings in 8.01s`).
- **README (`README.md`)**: Documented PostgreSQL prerequisites, the distinct roles of `DATABASE_URL` (least-privilege `meterflow_app` runtime) and `MIGRATION_DATABASE_URL` (Alembic owner), ordered install/configure/migrate/provision-password/run commands, plan seeding by the initial migration only (no duplicate seed mechanism), a development-only hashed-API-key provisioning procedure mirroring `tests/conftest.py:provision_tenant` (SHA-256 hash stored, raw key shown once, never committed), and dedicated `*_test` database instructions including the warning never to point the test URLs at the application database and to point `MIGRATION_DATABASE_URL` at the test database when migrating for tests.
- **Project status (`DESIGN.md`)**: Replaced the stale Phase 1-only disclaimer with a status statement: Phase 1 design complete, Phase 2 core metering/billing logic implemented, Stripe integration and final AI pricing deferred (no Stripe implementation included).
- **Stored-error request ID (`app/services.py`, `app/main.py`)**: `MeteringService.generate` now accepts the middleware correlation ID and stores it in new stored error responses; `POST /generate` returns a copy of stored error bodies with the current response's `request_id` and sets the identical `X-Request-ID` header. Status, error code/message/details, and idempotent replay semantics are preserved; only the per-response correlation ID is refreshed on replay. Added `test_stored_generate_error_request_id_matches_header`.
- **Unknown AI cost in test fixtures (`tests/conftest.py`)**: `add_usage` now inserts `cost_microusd=NULL` for seeded `ai_token` events (unknown pricing) while keeping `0` for `api_call` (no separate provider-cost charge). Added `test_seeded_unknown_ai_token_cost_remains_null`, which also verifies the `/usage` cost total stays `null`.
- **Validation (2026-12-15)**: `py -m compileall -q app alembic tests` passed (exit 0). Against a fresh disposable PostgreSQL 18 cluster on port `55432` (`meterflow_cleanup_test`), `alembic upgrade head` passed (exit 0, revision `20261214_0002` verified) and `py -m pytest tests/test_phase2.py -vv` passed with `16 passed, 2 warnings in 7.44s` (exit 0; same Starlette/`httpx` and pytest-asyncio deprecation warnings as before). The disposable cluster was stopped and its temporary data removed. `git diff --check` passed, a credential scan found only placeholders/fake sentinels, and `.env` remains absent, untracked, and gitignored. No files were staged, committed, or pushed.

## Phase 3 - Stripe integration (2026-12-20)

Implemented with the assistance of Claude Code.

### Decisions

- Subscription writes use a new `meterflow_billing` role instead of widening
  `meterflow_app` or adding a `SECURITY DEFINER` upgrade function.
- Webhooks are processed synchronously in one transaction; the background
  worker in the Phase 1 design was not built.
- Ordering uses event timestamps, with cancellation final. Same-timestamp
  conflicts are never ranked by status; the provider's current object decides.
- After signature verification the raw JSON is parsed directly, because
  `StripeObject` is not a `dict` in the pinned SDK.
- The tenant is bound only through our stored Checkout Session.

### Problems found while building

- A webhook that failed with `503` or `500` left its billing session open,
  holding locks, so a redelivery blocked and the test run hung. The billing
  service now owns the session in a `with` block.
- Ending a subscription row while `/generate` waited on it would have produced
  a saved, replayable `402`. `lock_current_subscription` now retries once.
- The existing RLS policy on `subscriptions` applies to every role, so
  `meterflow_billing` needs EXECUTE on `meterflow_current_tenant()`, which
  returns NULL for it.

### Validation

16 Phase 2 tests passed before changes; 92 tests passed on a fresh cluster
after. No real Stripe service was contacted. Details are in `EVIDENCE.md`.

## Phase 3 - Unsupported prices fail closed (2026-12-20)

Implemented with the assistance of Claude Code.

- The first Phase 3 rule ignored updates carrying another price, which left the
  tenant on Pro. Such updates now remove access.
- Stripe's status is not rewritten. A separate `price_supported` column
  (migration `20261220_0004`) records entitlement, so the plan row and status
  stay truthful and no Free entitlement is implied.
- This applies to early (deferred) events too: they are still replayed only
  after the customer and binding match, and a wrong price can only restrict.
- Same-timestamp conflicts: an unsupported price blocks immediately if the
  provider's current object is unavailable; a restore is never guessed.
- 107 tests passed on fresh databases; details are in `EVIDENCE.md`.

## Phase 3 - Final verification (2026-12-20)

Reviewed with the assistance of Claude Code.

- Fixed an ordering gap for unsupported prices with an unrecognised status, and
  removed the usable placeholder webhook secret from `.env.example`.
- Restored the customer-check test case lost when price tests were replaced.
- `python -m pytest -v` on a fresh database: 110 passed, 0 failed. Stripe itself
  was not contacted.

## Phase 3 - Hardening pass (2026-12-22)

Implemented with the assistance of Claude Code.

- Signatures dated more than 60 seconds ahead are refused after the SDK check.
- A same-timestamp lookup is trusted only if it names the same subscription and
  bound customer; otherwise it is ignored, and the delivery is retried unless an
  unsupported price lets access be restricted at once.
- Checkout is limited to 5 requests per tenant per hour. The webhook endpoint is
  not limited in the application; the README documents proxy-level limits.
- `python -m pytest -v` on a fresh database: 135 passed, 0 failed. Stripe itself
  was not contacted.

## Phase 3 - Post-documentation rerun (2026-12-22)

- Reran `python -m pytest -v` on a new empty cluster after the documentation was
  final: 135 passed, 0 failed; `alembic current` reports `20261220_0004 (head)`.
  No code changed between runs. Stripe itself was not contacted.

## Phase 4 - Cost calculation (2026-12-22)

Implemented with the assistance of Claude Code.

- Baseline: 135 tests passed before changes.
- Added frozen integer pricing constants to `app/config.py` and a pure,
  integer-only calculator in `app/pricing.py` (round half up, input validation).
  Rates are Claude Sonnet 5.5 list prices; not environment-overridable.
- `/generate` now prices the AI-token event inside its transaction and stores
  `cost_microusd` and `pricing_version`; simulated tokens stay 12/0/18/0 (204).
- `/usage` gained `known_total`, `priced_events`, `unpriced_events`,
  `pricing_versions` and a token breakdown; `total` stays `null` if any event is
  unpriced. API calls cost 0.
- No migration; historical `NULL` costs are never backfilled or repriced.
- Changed one Phase 2 assertion that encoded "cost unknown until pricing".
- Added `capstone.yaml` with an assumed schema (no official template), and
  updated README, DESIGN, architecture (diagram refreshed), API contract, data
  model, decisions and `.env.example`.
- Result: 191 passed, 0 failed on a fresh database at revision `20261220_0004`.

## Fix: 500 on invalid input (2026-12-24)

Found by a Claude Code audit, fixed with Claude Code.

- Cause: the validation handler returned Pydantic's raw errors, including the
  client's input; bytes, `NaN` and lone surrogates cannot be written as JSON, so
  the handler itself crashed.
- Earlier work missed it: no test sent a non-JSON or unencodable body.
- Fix: `app/main.py` returns only `type`, `loc` and `msg`. The `422` response
  no longer includes `input`, `ctx` or `url`.
- `python -m pytest -v` on a new disposable PostgreSQL 18 cluster: 252 passed.
- Still open, outside this fix: some validly signed but abnormal webhook
  payloads return 500 (deep nesting, NUL or lone surrogate, very long type).

## Fix: 500 on signed but unacceptable webhooks (2026-12-24)

Fixed with Claude Code.

- Cause: parsed values were checked for type and length 255 only, and the SDK's
  `construct_event` was used for verification although it also parses.
- Earlier work missed it: webhook tests used well-formed values.
- Fix (`app/billing/webhooks.py`): verify with the SDK's signature check, then
  parse once; limit nesting to 100 levels; refuse NUL and surrogates; limit the
  event type to its column; ignore billing periods that are not timestamps.
- Found while testing: an out-of-range period in an early update blocked the
  later checkout completion.
- `python -m pytest -v`: 399 passed. After 33 more billing-period tests (no
  application change): 432 passed.

## Background job with retries and failure alert (2026-12-25)

Implemented with Claude Code; closes shared requirement 3 of the brief.

- Job: a monthly usage rollup per tenant. It is slow/bulk work that fits off the
  request path, needs no external provider and changes no billing state.
- Rejected: reconciling Checkout sessions that failed to save. The remote ID is
  lost, the provider interface has no lookup and the mock keeps no state across
  processes, so it could only be demonstrated by inventing Stripe behaviour.
- PostgreSQL queue (`FOR UPDATE SKIP LOCKED`, lease and token); no new
  dependency. A new least-privilege role rather than widening existing ones.
  The migration is forward-only.
- Problems found while building: a database error logged about 100 lines of
  library stack (now one line of project locations); a demo script that did not
  read a worker's output pipe blocked that worker and left it running until it
  was stopped by process ID.
- Result: 485 passed, 0 failed, 0 skipped. Details are in `EVIDENCE.md`.
- Limits: the alert is stored and logged, not sent anywhere; the worker is not
  started by the API; a failed job needs a database owner to requeue it.

## Background worker audit fixes (2026-12-25)

Implemented with Claude Code, from a pre-push audit of commit `44a67d8`.

| Finding | Root cause | Fix |
|---|---|---|
| A failing scheduler blocked queued jobs | Scheduling and processing shared one `try`, scheduling first | Scheduling has its own error boundary and log line |
| README demo did nothing on a fresh install | No tenant or usage existed, and no password step | Guarded `scripts/demo_seed.py` and a run-as-written PowerShell procedure |
| Worker could read every `usage_events` column | `0005` granted table-level `SELECT` | New migration `0006` grants nine columns |
| Nothing read the rollups | No command | Read-only `rollups` command |
| A frozen worker could hold a job forever | Idle transactions had no time limit | `idle_in_transaction_session_timeout` of one lease on worker connections |
| A bad worker setting stopped the API | Worker fields were in the shared settings | Moved to `app/jobs/config.py` |

- `0005` was not edited. It was never pushed or merged, but it could not be
  confirmed that no kept database had applied it, so the change is forward-only
  in `0006`.
- Scheduling only the previous month is kept and documented. The brief requires
  background execution, not catch-up scheduling.
- Security check: the worker has no superuser, `BYPASSRLS`, membership or
  ownership. It still reads all tenants' usage rows by design; see
  `docs/architecture.md`.
- Result: 529 passed, 0 failed, 0 skipped, after one failure in an existing
  timing-sensitive webhook test (details in `EVIDENCE.md`).
- Still open: alerts are not delivered anywhere; only the previous month is
  scheduled; a lost network connection was not tested; that webhook test is
  still timing-sensitive.

## Final submission readiness (2026-12-26)

Implemented with Claude Code, from a read-only audit of commit `c93bab7` against
the original brief. The code, tests and text in this entry were written by the
AI; the author set the scope and safety rules. No application code under `app/`
changed.

| Gap | Change |
|---|---|
| No architecture diagram in README | Added a Mermaid diagram |
| No way to create a tenant and API key without writing Python | `scripts.demo_seed --api` |
| Checkout and webhooks needed code to demonstrate | `scripts/demo_billing.py`, over HTTP only |
| Evidence was a chronological log | Per-requirement index at the top of `EVIDENCE.md` |
| Timing-sensitive webhook test | One base time per test instead of reading the clock on each call |
| No test of two requests overlapping at the quota limit | Added; it fails if the row lock is removed |
| Design documents named a `MeterService.record` method that does not exist | Corrected |

Where the AI was wrong on the way:

- The first billing demo expected `GET /usage` to refuse a `past_due` tenant.
  Only `/generate` does; the demo was corrected, not the application.
- One seed test needed `WORKER_DATABASE_URL`, which the README's test steps did
  not set. The test now sets it itself.
- The earlier audit treated `test_concurrent_duplicate_requests_create_one_pair`
  as concurrency proof. Its two requests share one event loop and the route runs
  database code on it, so they do not overlap in the database. The new test does.

Result: 539 passed, 0 failed, 0 skipped (2026-12-26).

Still open: the written Stripe mock approval is not in the repository; the
brief does not say what an API call costs; real Stripe is unverified.

## Stripe mock approval recorded (2026-12-27)

The project author located the official answer in the capstone's public Q&A
(asked by another intern, Aroosa, about the same Pakistan/Stripe problem) and
supplied its contents. Claude Code transcribed it into `EVIDENCE.md` and updated
the README reference; it did not view the portal itself. No code changed. Real
Stripe is still unverified, and the API-call price question is still open.

## Non-zero API-call rate (2026-12-28)

- Previous rate: 0 micro-USD per API call. New rate: 1 micro-USD per successful call.
- Reason: the brief asks for API calls to reach a monthly cost but names no rate,
  so a published non-zero benchmark was chosen: Amazon API Gateway HTTP API,
  US East (N. Virginia), first 300 million requests at USD $1.00 per million.
  Source, read on 2026-12-28: <https://aws.amazon.com/api-gateway/pricing/>.
  It is an assumption, not a FlyRank rate.
- Pricing version: `anthropic-sonnet-5-5-2026-12-22` became
  `anthropic-sonnet-5-5-aws-http-api-2026-12-28`. Token rates are unchanged.
- History: nothing is repriced. Earlier `api_call` events keep cost 0 and no
  version, earlier token events keep the old version, and saved idempotent
  responses replay as they were. No migration was needed.
- `/generate` now returns the whole request's cost (205, was 204); `/usage` and
  rollups sum every stored event cost.

Claude Code made the change and the tests; the author chose the rate and the
benchmark. The first test run failed on test expectations that assumed only token
events carried a cost (a version constant and a SQL sum); those tests were fixed.

Result: 547 passed, 0 failed, 0 skipped; README demonstrations rerun and matching.

## Pricing documentation check (2026-12-28)

Claude Code traced event writing, replay, `/usage`, rollups and database grants,
and aligned the documents. Two statements it had written earlier were wrong: the
brief asks for constants "pinned in config", not "versioned", and nothing records
that a question about the API-call rate was sent to FlyRank. Both are corrected.
Only documentation changed. Targeted tests: 165 passed, plus 20 selected Phase 3
tests; the full suite was not rerun. Real Stripe was not tested.
