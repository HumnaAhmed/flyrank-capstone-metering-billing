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
