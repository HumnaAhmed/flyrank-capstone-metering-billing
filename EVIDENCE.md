# MeterFlow Evidence

## Initial Phase 2 PostgreSQL integration tests

Command:

```powershell
py -m pytest tests/test_phase2.py -vv
```

Executed result:

```text
10 tests collected
10 passed
0 failed
```

This run preceded the security-audit remediation recorded below.

Suite coverage:

- Successful `/generate` creates exactly one `api_call` and one `ai_token`
  usage event.
- Matching idempotency replay returns the original response and does not add
  usage events.
- Reusing an idempotency key with a different payload returns `409`.
- Exact Free-plan API and AI-token quota boundaries are accepted.
- API quota and AI-token quota exceedances return `429` and add no partial
  usage.
- Past-due subscription returns `402` and adds no usage.
- Tenant usage reads are isolated through the application role and RLS.
- Suspended tenant returns `403`.
- Concurrent duplicate `/generate` requests create only one usage-event pair.

## Security remediation PostgreSQL validation

Fresh database migration command:

```powershell
$env:MIGRATION_DATABASE_URL='postgresql+psycopg://postgres@127.0.0.1:55432/meterflow_hardened_test'
$env:DATABASE_URL='postgresql+psycopg://meterflow_app@127.0.0.1:55432/meterflow_hardened_test'
py -m alembic upgrade head
```

Result: exit code `0`; the new database migrated to `20261214_0002`.

Integration test command:

```powershell
$env:METERFLOW_TEST_ADMIN_URL='postgresql://postgres@127.0.0.1:55432/meterflow_hardened_test'
$env:METERFLOW_TEST_APP_URL='postgresql+psycopg://meterflow_app@127.0.0.1:55432/meterflow_hardened_test'
py -m pytest tests/test_phase2.py -vv
```

Actual result:

```text
collected 12 items
12 passed, 2 warnings in 5.07s
```

Test names:

- `test_successful_generate_creates_exactly_two_usage_events`
- `test_duplicate_replays_original_saved_response`
- `test_same_key_with_different_payload_conflicts`
- `test_exact_quota_boundary_is_allowed`
- `test_api_quota_exceeded_without_partial_usage`
- `test_ai_quota_exceeded_without_partial_usage`
- `test_inactive_subscription_is_rejected_without_usage`
- `test_tenant_usage_isolation`
- `test_tenant_suspended_is_forbidden`
- `test_forged_tenant_guc_does_not_grant_rls_access`
- `test_application_role_cannot_update_subscriptions_or_usage_events`
- `test_concurrent_duplicate_requests_create_one_pair`

Warnings were from Starlette's deprecated `httpx` TestClient integration and
pytest-asyncio's deprecated event-loop-policy API.

Read-only PostgreSQL checks on the migrated test database verified:

- `meterflow_app`: `rolsuper = false`, `rolbypassrls = false`, password unset.
- Protected application tables owned by `postgres`; RLS enabled on tenant-owned
  data tables.
- No application-role SELECT/INSERT on protected tenant-context rows.
- No application-role update privilege on subscription status or usage events,
  and no delete privilege on usage events.
- Migration revision `20261214_0002`; no tenant-context rows remained committed
  after requests completed.

## Phase 2 Cleanup Verification (2026-12-14)

- **Python syntax check**:
  - Command: `C:\Users\DELL\AppData\Local\Programs\Python\Python314\python.exe -m compileall -q app alembic tests`
  - Result: Passed (exit code 0).
- **PostgreSQL integration tests**:
  - Database: Disposable local PostgreSQL 18 cluster on port `55432`, database `meterflow_phase2_test` (stopped after run).
  - Migration command: `C:\Users\DELL\AppData\Local\Programs\Python\Python314\python.exe -m alembic upgrade head` (exit code 0).
  - Test command: `C:\Users\DELL\AppData\Local\Programs\Python\Python314\python.exe -m pytest tests/test_phase2.py -vv`
  - Result: `14 passed, 2 warnings in 8.01s` (exit code 0). All 12 existing Phase 2 tests and 2 new error-handling/request-ID tests passed:
    - `test_unexpected_error_returns_500_with_request_id_and_no_internals`
    - `test_expected_http_errors_preserve_status_and_request_id`
- **Repository hygiene**:
  - `git diff --check`: Passed (exit code 0).
  - `.env` is not present and remains gitignored.

## Final Phase 2 Cleanup Verification (2026-12-15)

- **Python syntax check**:
  - Command: `py -m compileall -q app alembic tests`
  - Result: Passed (exit code 0).
- **Fresh PostgreSQL migration**:
  - Database: Fresh disposable local PostgreSQL 18 cluster on port `55432`,
    database `meterflow_cleanup_test` (cluster stopped and its temporary
    data directory removed after the run).
  - Migration command:
    `$env:MIGRATION_DATABASE_URL='postgresql+psycopg://postgres@127.0.0.1:55432/meterflow_cleanup_test'; py -m alembic upgrade head`
  - Result: Exit code `0`. Verified `alembic_version` is `20261214_0002`.
- **PostgreSQL integration tests**:
  - Test command: `py -m pytest tests/test_phase2.py -vv` with
    `METERFLOW_TEST_ADMIN_URL` (database owner) and
    `METERFLOW_TEST_APP_URL` (`meterflow_app`) both pointing to
    `meterflow_cleanup_test`.
  - Result: `16 passed, 2 warnings in 7.44s` (exit code 0). This includes the
    14 tests documented above plus:
    - `test_stored_generate_error_request_id_matches_header`
    - `test_seeded_unknown_ai_token_cost_remains_null`
  - Coverage confirmed by the run: idempotency replay/conflict, quota
    boundaries, concurrent duplicate requests, tenant isolation, suspended
    tenant, forged-GUC rejection, application-role privilege restrictions,
    unexpected-error handling, stored `402` body/header `request_id`
    consistency with preserved replay error semantics, and seeded unknown
    AI-token cost remaining `NULL` (with `api_call` cost `0` unchanged and
    `/usage` cost total `null`).
  - Warnings were the same dependency deprecations as before: Starlette's
    deprecated `httpx` TestClient integration and pytest-asyncio's deprecated
    event-loop-policy API.
- **Repository hygiene**:
  - `git diff --check`: Passed (exit code 0).
  - Credential scan: no live credentials, private keys, or `sk_live`/`sk_test`
    secrets found; only `replace-me` placeholders in `.env.example`, the fake
    leak-test sentinel in `tests/test_phase2.py`, and `PASSWORD NULL` in the
    hardening migration.
  - `.env` is not present, is untracked, and is ignored
    (`.gitignore:1:.env`).
  - No files were staged, committed, or pushed during this cleanup.
