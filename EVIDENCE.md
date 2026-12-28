# MeterFlow Evidence

## Capstone requirement evidence index

One entry for each of the ten boxes in Section 6 of the brief, then the shared
requirements. Page numbers are the brief's. The historical logs follow this index.

**How the output below was produced (2026-12-26).** The README "Quick start" and
"Background worker" blocks were run as written, from a clean copy of the project,
against a new throwaway PostgreSQL 18.4 server on `127.0.0.1:55433` with Python
3.14.0. Only the password placeholders were substituted. Dependencies were
already installed; a fresh `pip install` was not exercised. Request IDs are
shortened and long JSON is trimmed where marked `...`; keys and secrets are
never shown.

**Reproduce:** README "Quick start" (commands below are named `Q2` for its API
calls and `Q3` for `py -m scripts.demo_billing`). Tests:
`py -m pytest -v <file>::<test>` as set up in README "Integration tests".
Full-suite result for this revision, run once on 2026-12-26
(`py -m pytest -v -p no:cacheprovider`, Python 3.14.0, PostgreSQL 18.4):
**539 passed, 0 failed, 0 skipped, 2 dependency deprecation warnings, 444.92 s.**
By group: Phase 2 18, Phase 3 119, Phase 4 and pricing 56, worker 83. The
previously timing-sensitive webhook test also passed 10 runs in a row.

| # | Box (brief page) | Status |
|---|---|---|
| 1 | Exactly one usage event under retries (p4) | VERIFIED NOW |
| 2 | Usage checked against plan; over limit rejected (p5) | VERIFIED NOW |
| 3 | 429 / 402 with an explanation (p5) | VERIFIED NOW |
| 4 | Monthly usage rolls up into a cost per tenant (p5) | VERIFIED NOW (API-call rate is an assumption: see note) |
| 5 | Cached, reasoning and output pricing (p5) | VERIFIED NOW (tests) |
| 6 | Pricing constants pinned, totals proven (p5) | VERIFIED NOW |
| 7 | Subscription checkout in Stripe test mode (p5) | APPROVED MOCK PATH — REAL STRIPE NOT VERIFIED |
| 8 | Webhooks verify, deduplicate, update plan/status (p5) | VERIFIED NOW with locally signed events; REAL STRIPE NOT VERIFIED |
| 9 | Data model; tenants isolated (p5) | VERIFIED NOW |
| 10 | README, diagram, setup, required files (p5, p7) | VERIFIED NOW (diagram rendering on GitHub not checked) |

### 1. "A billable action creates exactly one usage event, even under retries" (p4)

- Implementation: `app/services.py` (`MeteringService.generate`),
  `app/repositories.py` (`reserve_request`), unique constraints in migration 0001.
- Tests: `tests/test_phase2.py`: `test_successful_generate_creates_exactly_two_usage_events`
  (one `api_call` and one `ai_token`), `test_duplicate_replays_original_saved_response`,
  `test_same_key_with_different_payload_conflicts`,
  `test_overlapping_requests_for_the_last_unit_use_it_once[same-key]`;
  `tests/test_phase4.py::test_a_pricing_failure_stores_nothing_and_the_key_can_be_retried` (atomic rollback).
- Observed (Q2), the same request twice, then the key with a different body:

```text
POST /generate -> 200 {"metering_request_id":"8ed31245-...","usage":{"api_calls":1,"ai_tokens":{"input":12,"cached_input":0,"output":18,"reasoning":0,"total":30},"cost_microusd":204}, ...}
POST /generate -> 200 {... same "metering_request_id":"8ed31245-..." and same figures ...}
POST /generate -> 409 {"error":{"code":"idempotency_conflict","message":"The idempotency key was already used with different request content.", ...}}
GET /usage -> 200 {... "api_calls":{"used":1,...},"ai_tokens":{"used":30,...},"cost":{... "total":204,"priced_events":1 ...}}
```

### 2. "Usage is checked against the tenant's plan; requests over the limit are rejected" (p5)

- Implementation: `MeteringService.generate`; the subscription row is locked
  before usage is summed (`lock_current_subscription`).
- Tests: `test_exact_quota_boundary_is_allowed`,
  `test_api_quota_exceeded_without_partial_usage`,
  `test_ai_quota_exceeded_without_partial_usage`,
  `test_overlapping_requests_for_the_last_unit_use_it_once[different-keys]`:
  two overlapping requests at 999/1,000 give one `200` and one `429`. With the
  row lock removed by hand, that test failed with `[200, 200] == [200, 429]`.
- Observed (Q2), tenant seeded at 999 calls and 99,970 tokens:

```text
GET /usage -> 200 {... "api_calls":{"used":999,"limit":1000,"remaining":1},"ai_tokens":{"used":99970,"limit":100000,"remaining":30 ...}}
POST /generate -> 200 {...}
POST /generate -> 429 (body in box 3)
GET /usage -> 200 {... "api_calls":{"used":1000,"limit":1000,"remaining":0},"ai_tokens":{"used":100000,"limit":100000,"remaining":0 ...}}
```

### 3. "Responses carry the correct status codes (429 / 402) and a message explaining why" (p5)

- Implementation: `MeteringService.generate`, error handlers in `app/main.py`.
- Tests: the quota tests above;
  `test_inactive_subscription_is_rejected_without_usage`.
- Observed (Q2, then Q3 step 6 for a `past_due` subscription):

```text
POST /generate -> 429 {"error":{"code":"quota_exceeded","message":"The monthly API-call quota would be exceeded.","details":{"usage_type":"api_call","used":1000,"requested":1,"limit":1000,"period_start":"2026-12-01T00:00:00Z"}}, ...}
6. signed subscription.updated past_due: 202 duplicate=False
   generate is refused: 402 payment_required
```

- Note: `GET /usage` stays `200` for a `past_due` tenant and reports the status
  (see `docs/decisions.md`).

### 4. "Monthly usage rolls up into a cost figure per tenant" (p5)

- Implementation: `UsageService.current_usage`,
  `MeteringRepository.ai_token_summary`; past months: `app/jobs/`.
- Tests: `tests/test_phase4.py`: `test_usage_reports_the_cost_and_breakdown`,
  `test_three_requests_cost_615`,
  `test_events_from_before_the_api_call_rate_keep_their_zero_cost`,
  `test_several_api_calls_are_each_charged_once`, `test_another_tenants_events_never_change_my_cost`,
  `test_month_boundaries_are_half_open_utc`.
- Observed (Q2 boundary tenant, then the worker demonstration), before the
  API-call rate was added:

```text
GET /usage -> 200 {... "cost":{"unit":"micro_usd","total":200144,"known_total":200144,"priced_events":2,"unpriced_events":0,"pricing_versions":["anthropic-sonnet-5-5-2026-12-22"]}}
{"month": "2026-11", "api_calls": 3, "ai_tokens": 90, "input_tokens": 36, "output_tokens": 54, "total_cost_microusd": 612, "priced_events": 3, "unpriced_events": 0, ...}
```

  200144 = 199940 (99,970 seeded input tokens) + 204 (the request).
- **API-call rate (p4: "API calls to a monthly cost").** 1 micro-USD per
  successful call since 2026-12-28, benchmarked against Amazon API Gateway HTTP
  API ([AWS pricing](https://aws.amazon.com/api-gateway/pricing/); details in README "API-call pricing assumption"). It is an
  implementation assumption, not a FlyRank rate; no FlyRank answer about it has
  been recorded. Observed outputs elsewhere in this file that show 204, 612 or
  200144 were recorded before the change. See "API-call rate" below.

### 5. "AI token pricing handles cached input tokens, reasoning tokens, and output pricing correctly" (p5)

- Implementation: `app/pricing.py`.
- Tests: `tests/test_pricing.py`: `test_exact_costs`,
  `test_cached_tokens_replace_input_charge_not_add_to_it`,
  `test_reasoning_is_never_priced_separately`, `test_round_half_up`;
  `tests/test_phase4.py::test_seeded_cached_and_reasoning_events_roll_up_exactly`.
- Observed: these files pass (56 passed together, 2026-12-26). `/generate`
  always uses 12 input, 0 cached, 18 output, 0 reasoning, so cached and
  reasoning pricing is shown by tests, not through the API. Worked totals are in
  "Phase 4: cost calculation" below.

### 6. "Pricing constants are pinned in config, with proof of correct totals in EVIDENCE.md" (p5)

- Implementation: `app/config.py`: input 2,000,000, cached input 100,000,
  output 10,000,000 micro-USD per million tokens, version
  `anthropic-sonnet-5-5-aws-http-api-2026-12-28`;
  API calls 1 micro-USD each.
- Tests: `test_pinned_rates_and_version`, `test_an_api_call_costs_one_micro_usd`,
  `test_one_request_with_cached_tokens_costs_6621_micro_usd`, `test_rates_are_not_environment_overridable`,
  `test_pricing_module_uses_no_floating_point`.
- Observed (Q2): `12 x 2,000,000 + 18 x 10,000,000 = 204,000,000`, divided by
  1,000,000 = 204, matching `"cost_microusd":204`.

### 7. "Subscription checkout works end-to-end in Stripe test mode" (p5)

- Implementation: `POST /billing/checkout`, `app/billing/service.py`, mock and
  SDK providers.
- Tests: `tests/test_phase3.py`: `test_full_lifecycle_upgrade_past_due_recover_cancel`,
  `test_adapter_sends_expected_checkout_request`,
  `test_adapter_translates_errors_and_refuses_live_keys`.
- Observed (Q3):

```text
1. usage before checkout: plan=free status=active api_limit=1000 token_limit=100000
2. mock checkout created: 200 https://checkout.mock.invalid/cs_test_mock_d...
   usage after creating it (unchanged): plan=free status=active api_limit=1000 token_limit=100000
3. signed checkout.session.completed: 202 duplicate=False
   usage: plan=pro status=active api_limit=100000 token_limit=10000000
```

- **Not verified:** real Stripe network delivery and a real Checkout: no Stripe
  account, hosted Checkout page, test card or Stripe CLI was used. No live
  Stripe credentials or payments were used.

#### Official FlyRank Approval — Stripe Mock/Test Fixtures

- Source: FlyRank Intern Portal → Backend AI Engineering → LLM Usage Metering &
  Billing Service → Q&A → Questions (the capstone's public Q&A).
- Portal-displayed timestamp: August 11, 2026, 8:01:34 PM.
- Question, asked by Aroosa (not by this project's author):

  > "Hi! Stripe does not currently support accounts in Pakistan, so I cannot
  > obtain Stripe test credentials. Can I implement the Stripe integration using
  > the SDK with mocked/test fixtures, or should I switch to another capstone?"

- Official FlyRank answer:

  > "Hi Aroosa, you are welcome to use any resources at your disposal to
  > complete the assignment and capstone. That means that you can continue with
  > this capstone using the SDK with mocked/test fixtures, or you can choose
  > another capstone or alternative to Stripe."

- Application to MeterFlow: the answer covers the same Pakistan/Stripe
  situation and explicitly permits the Stripe SDK with mocked/test fixtures.
- Limitation: the approval does not verify anything. Real Stripe network
  delivery and real Checkout remain unverified.
- Provenance: the project author located this entry and supplied its text on
  2026-12-27. It is transcribed here; no screenshot is stored in the repository.

### 8. "Webhooks verify signatures, ignore duplicate events, and update tenant plan/status" (p5)

- Implementation: `app/billing/webhooks.py`, `WebhookService`.
- Tests: `test_bad_signatures_are_rejected_and_not_stored`,
  `test_redelivery_is_deduplicated`, `test_concurrent_duplicates_apply_once`,
  `tests/test_webhook_hardening.py`.
- Observed (Q3):

```text
4. same event replayed: 200 duplicate=True
   usage: plan=pro status=active api_limit=100000 token_limit=10000000
5. cancellation with a forged signature: 400 invalid_signature
   usage (unchanged): plan=pro status=active api_limit=100000 token_limit=10000000
6. signed subscription.updated past_due: 202 duplicate=False
   usage: plan=pro status=past_due api_limit=100000 token_limit=10000000
7. signed subscription.updated active: 202 duplicate=False
   generate works again: 200
8. signed subscription.deleted: 202 duplicate=False
   usage: plan=free status=active api_limit=1000 token_limit=100000
```

### 9. "Database includes tenants, plans, subscriptions, and usage events; customer data isolated per tenant" (p5)

- Implementation: migrations 0001-0006, row-level security, `app/models.py`.
- Tests: `test_tenant_usage_isolation`, `test_forged_tenant_guc_does_not_grant_rls_access`,
  `test_application_role_cannot_update_subscriptions_or_usage_events`,
  `tests/test_phase3.py::test_role_attributes_and_rls`.
- Observed: all six migrations applied to an empty server, the demo tenants
  reported separate usage (box 1: 1 call; box 2: 999), and these tests pass.

### 10. "README + architecture diagram + setup instructions; the required files from Section 10 present" (p5, p7)

- README has a Mermaid architecture diagram, the Quick start (one run command
  plus a seed step) and limitations. `capstone.yaml`, `EVIDENCE.md`,
  `BUILDLOG.md` and `.env.example` are present.
- Observed: the README blocks ran as written. The diagram's rendering on GitHub
  has not been viewed for this revision.

### Shared requirements (p8)

| Requirement | Evidence | Status |
|---|---|---|
| Layered design | `app/main.py`, `services.py`, `repositories.py`, `billing/`, `jobs/` | Source review |
| Bad input gives clean 4xx | `422` in Q2; `tests/test_error_handling*.py`, `test_webhook_hardening.py` | VERIFIED NOW |
| Background job, off the request path | README "Background worker"; output below | VERIFIED NOW |
| Retries and failure alert | output below; `tests/test_worker.py` | VERIFIED NOW; the alert is stored and logged, not sent |
| Migrations, indexes, isolation | box 9 | VERIFIED NOW |
| Retried action happens once | boxes 1 and 8 | VERIFIED NOW |
| Secrets from env, never logged | `.env` ignored; `test_the_alert_is_durable_single_and_free_of_sensitive_text` | Source review and tests |
| AI cost per call, budget guard | No AI provider is called | NOT APPLICABLE (the brief, p6, allows simulated tokens) |
| Stripe test mode only; integer money (p3) | live keys and events refused; `test_pricing_module_uses_no_floating_point` | VERIFIED NOW |

Worker demonstration, trimmed:

```text
INFO job_claimed job_id=b4b4b608-... attempt=1/3
INFO job_completed job_id=b4b4b608-... attempt=1
WARNING job_retry_scheduled job_id=0c83f27d-... attempt=1/3 category=database_error:42501 delay_seconds=1.0
WARNING job_retry_scheduled job_id=0c83f27d-... attempt=2/3 category=database_error:42501 delay_seconds=2.0
ERROR JOB_FAILED_ALERT job_id=0c83f27d-... job_type=monthly_usage_rollup period=2026-10-01 attempts=3/3 category=database_error:42501
{"job_id": "0c83f27d-...", "job_type": "monthly_usage_rollup", "period_start": "2026-10-01", "attempts": 3, "category": "database_error:42501", ...}
```

---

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

## Phase 3 verification (2026-12-20)

Environment: Windows 11, Python 3.14.0, PostgreSQL 18 (disposable local
clusters, trust authentication), `stripe==17.2.0` (pinned API version
`2026-12-16.endive`). PyPI listed 17.2.0 as the newest release, declaring
Python 3.9+. Only Python 3.14 was tested.

**These results do not show that real Stripe Checkout or real webhook delivery
works.** The provider is a mock, the SDK adapter tests replace the HTTP client,
and events are signed locally.

Baseline before any change:

```text
python -m pytest tests/test_phase2.py -v
16 passed, 2 warnings in 6.71s
```

Final run on a brand-new cluster, database `meterflow_fresh_test`, with
`MIGRATION_DATABASE_URL`, `METERFLOW_TEST_ADMIN_URL`, `METERFLOW_TEST_APP_URL`
and `METERFLOW_TEST_BILLING_URL` pointing at it:

```text
python -m alembic upgrade head      # exit 0, revision 20261220_0003
python -m pytest -v                 # 92 passed, 2 warnings in 56.76s
```

92 = 16 Phase 2 tests (unchanged) + 76 Phase 3 test cases. The two warnings are
the same dependency deprecations seen in Phase 2.

Role check on that cluster:

| Role | superuser / bypassrls / createrole / createdb | Table privileges |
|---|---|---|
| `meterflow_app` | all false | unchanged: SELECT plans, subscriptions; SELECT/INSERT metering_requests, usage_events; UPDATE `subscriptions.updated_at` |
| `meterflow_billing` | all false (also NOINHERIT) | SELECT plans; SELECT/INSERT subscriptions and the two Stripe tables; column-limited UPDATE |

Neither role has a password set by the migrations. Permission denials for both
roles are asserted in `tests/test_phase3.py`.

Lock-retry check: with the retry in `lock_current_subscription` temporarily
removed, `test_generate_waiting_on_a_cancelled_row_uses_the_replacement` failed
(`402 == 200`); with it restored, it passed.

## Unsupported-price rule verification (2026-12-20)

Same environment and caveats as above: mock provider and locally signed events,
not real Stripe.

Behaviour verified: an update for a bound subscription without the configured
Pro price (another price, no price, null price ID, no items, two items) keeps
Stripe's status and the Pro plan row, sets `price_supported = false`, and makes
`/generate` and `/usage` return `402`. A newer Pro-price update restores access;
older ones do not; no event reactivates a canceled subscription.

Run on a brand-new cluster, one fresh database per part, each migrated from
empty to `20261220_0004`. The three parts ran at the same time:

```text
python -m alembic upgrade head                      # exit 0, each database
python -m pytest tests/test_phase2.py -v            # 16 passed
python -m pytest tests/test_phase3.py -v -k "price or role or adapter or same_second"
                                                    # 46 passed, 45 deselected
python -m pytest tests/test_phase3.py -v -k "not (price or role or adapter or same_second)"
                                                    # 45 passed, 46 deselected
```

Total: **107 passed, 0 failed** (16 Phase 2, 91 Phase 3).

An earlier single-process run of the whole suite gave 106 passed, 1 failed: the
new deferred-replay test expected no reason code, while the code records
`unsupported_price`. Only that assertion was changed before the run above. The
single-process run of the final code is recorded in the next section.

Of the earlier 92 cases, 88 are unchanged. Four parametrized cases that expected
a mismatched price to be ignored, or checked the customer alongside it, were
replaced by two customer-mismatch tests and the new price tests. One
application-role denial case and 16 price cases were added.

## Phase 3 final verification (2026-12-20)

**Current result: 110 passed, 0 failed** (16 Phase 2, 94 Phase 3), in one
process. Earlier counts above are history. Real Stripe Checkout and real
webhook delivery were **not** tested.

Fresh PostgreSQL 18 cluster, empty database (0 tables), with
`MIGRATION_DATABASE_URL`, `METERFLOW_TEST_ADMIN_URL`, `METERFLOW_TEST_APP_URL`
and `METERFLOW_TEST_BILLING_URL` pointing at it:

```text
python -m alembic upgrade head      # exit 0, revision 20261220_0004
python -m pytest -v
collected 110 items
110 passed, 2 warnings in 79.07s (0:01:19)
```

The first single-process run of this review, before the changes below, gave
`107 passed, 2 warnings in 75.24s`.

Review findings, fixed:

- An unsupported price with an unrecognised status blocked access but did not
  advance event ordering, so an older Pro update could lift the block. The two
  new tests for this failed before the fix and passed after it.
- `.env.example` set `STRIPE_WEBHOOK_SECRET` to a public placeholder that the
  app would accept. It is now empty, so the webhook returns `503` until set.
- A replaced test no longer covered a wrong customer with the correct Pro
  price. It now runs with both prices.

Replaced tests: customer rejection is still asserted for direct and deferred
events. The two cases that expected another price to be ignored now expect it
to block, following the unsupported-price rule; an early event with another
price is now replayed after customer and binding checks, and can only restrict.

Secret check: no key-shaped Stripe secrets or private keys in tracked or new
files or in Git history; `.env` is absent and ignored; connection strings in
tracked files use placeholders.

## Phase 3 hardening verification (2026-12-22)

**Current result: 135 passed, 0 failed** (16 Phase 2, 119 Phase 3), in one
process. Earlier counts above are history. Real Stripe Checkout and real
webhook delivery were **not** tested.

Fresh PostgreSQL 18 cluster, empty database (0 tables):

```text
python -m alembic upgrade head      # exit 0, revision 20261220_0004
python -m pytest -v
collected 135 items
135 passed, 2 warnings in 119.15s (0:01:59)
```

Changes verified by the 25 new tests (110 + 25 = 135):

- Future signature timestamps: +30 s accepted; +120 s, +1 hour and +10^9 s
  rejected with `400` and nothing stored; the 60 s boundary is exact; a wrong
  secret is still rejected by the SDK check.
- Same-timestamp lookups: a response with the wrong customer, wrong
  subscription ID, missing status, malformed items, or no object returns `503`
  when it would restore or change access (nothing stored, block stays), and
  cannot stop an unsupported price from blocking. A live-mode lookup is refused
  by the adapter.
- Checkout limit: 5 per tenant per hour, `429` on the sixth, other tenants
  unaffected, failed provider calls counted, window expires; webhook delivery
  is not limited.

One existing test changed: a wrong-customer lookup used to be ignored; it now
returns `503` and changes nothing.

Mutation check: with the timestamp check, the lookup identity check, and the
checkout limit each disabled, 12 of the new tests failed; the files were then
restored unchanged and the full run above was made on them.

## Post-documentation rerun (2026-12-22)

After the documentation was finalised, the suite was run once more on a new
empty PostgreSQL 18 cluster, with no code changes in between:

```text
python -m alembic upgrade head      # exit 0
python -m alembic current           # 20261220_0004 (head)
python -m pytest -v                 # 135 passed, 2 warnings in 104.08s (0:01:44)
```

This is the latest result and matches the count above (16 Phase 2, 119
Phase 3); only the run time differs. As before, real Stripe was not tested.

## Phase 4 - cost calculation (2026-12-22)

**Current result: 191 passed, 0 failed**, in one process: 16 Phase 2, 119
Phase 3, 36 pricing unit tests (`tests/test_pricing.py`, parametrised cases
counted) and 20 PostgreSQL integration tests (`tests/test_phase4.py`). Earlier
counts above are history. No AI provider and no Stripe account was used.

Baseline before any change: `135 passed in 112.25s` on a fresh cluster.

Fresh PostgreSQL 18 cluster, empty database (0 tables):

```text
python -m alembic upgrade head      # exit 0
python -m alembic current           # 20261220_0004 (head)  - no Phase 4 migration
python -m pytest -v                 # collected 191; 191 passed, 2 warnings in 144.43s
```

Pinned rates (micro-USD per million tokens), Claude Sonnet 5.5 list prices read
from the Anthropic pricing page on 2026-12-22: input 2,000,000 ($2), cached
input 100,000 ($0.10), output 10,000,000 ($10); version
`anthropic-sonnet-5-5-2026-12-22`.

Exact calculations asserted (`I / cached / O / reasoning`):

| Tokens | Arithmetic | micro-USD |
|---|---|---|
| 12 / 0 / 18 / 0 (`/generate`) | 12x2e6 + 18x1e7 = 204,000,000 / 1e6 | **204** |
| 1,000,000 / 0 / 0 / 0 | | 2,000,000 |
| 1,000,000 / 1,000,000 / 0 / 0 | | 100,000 |
| 0 / 0 / 1,000,000 / 0 | | 10,000,000 |
| 1,000 / 400 / 500 / 200 | 600x2e6 + 400x1e5 + 500x1e7 = 6.24e9 / 1e6 | **6,240** |
| same, reasoning 0 or 500 | reasoning not priced | 6,240 |
| cached = input = 4, 5, 14, 15 | 0.4, 0.5, 1.4, 1.5 | 0, 1, 1, 2 (half up) |

Integration results: one `/generate` stores 204 and the version and `/usage`
shows 204; an idempotent replay returns 204 with no new event; three requests
give 612; seeded 6,240 + 1 plus one request give 6,445 with breakdown input
1,017, cached 405, output 518, reasoning 200; a legacy `NULL` event makes
`total` null while `known_total` stays 6,445; month start is included, month end
and the microsecond before the start are excluded (December rolls into January);
another tenant's events change nothing; `meterflow_app` cannot update a cost;
402 and 429 requests record no event; a pricing failure stores nothing and the
same key succeeds on retry.

One existing test changed on purpose:
`test_successful_generate_creates_exactly_two_usage_events` asserted that cost
is `null`; Phase 4 supersedes this and it now expects 204. The seeded-unknown
test is unchanged and still passes. The seeding helper in `tests/conftest.py`
gained optional arguments; its defaults behave as before.

Mutation check: floor rounding (3 failures), reasoning added to output (4),
unknown cost shown as zero (3), cost not stored (11) and an inclusive month end
(2) were each caught; files were then restored byte for byte before the full run.

Not verified: any real AI provider or Anthropic billing; real Stripe (see above).

## Invalid input returns 4xx, not 500 (2026-12-24)

Before the fix, an authenticated `POST /generate` or `POST /billing/checkout`
returned `500` for a body not sent as JSON (no `Content-Type`, form data, plain
text, binary), for `NaN`/`Infinity`, and for a lone surrogate in a value or key.

Executed without a database (authentication stubbed; the database URL points at
a closed port):

```text
python -m pytest tests/test_error_handling.py --noconftest
before the fix: 43 failed, 13 passed
after the fix:  56 passed
python -m pytest tests/test_pricing.py --noconftest
36 passed
```

Then on a new, disposable PostgreSQL 18.4 cluster, both databases migrated from
empty to `20261220_0004` (Python 3.14.0, FastAPI 0.162.0, Pydantic 2.14.2,
SQLAlchemy 2.1.10):

```text
python -m pytest -v
collected 252 items
252 passed, 2 warnings in 118.19s
```

252 = the earlier 191, 56 no-database error tests and 5 database tests in
`tests/test_error_handling_db.py`. The warnings are the same two dependency
deprecations as before. This is the latest full result.

A real uvicorn server was also probed with the code from `main` and with the
fix (84 requests each, real authentication and database): `main` returned 500
for 25 of them; with the fix the only 500s were three deliberately induced
database permission failures, and no non-2xx request wrote a row.

This does not show that no input can cause a 500. Known and not fixed: a
**validly signed** webhook still returns 500, storing nothing, for very deeply
nested JSON, a NUL or lone surrogate in a stored field, or an event type over
120 characters.

## Signed webhooks with unacceptable input return 400 (2026-12-24)

This addresses the signed-webhook `500`s listed as not fixed in the section
above. All events were signed locally with a random test secret. No Stripe
account, Checkout or webhook delivery was involved.

Causes on `main`:

- Deep nesting: the SDK's `construct_event` verifies, then builds SDK objects
  recursively (`RecursionError`, from about 500 nested objects).
- NUL, lone surrogate, or an event type over 120 characters: reached the
  database insert (`DataError`, `UnicodeEncodeError`).
- A billing period outside the datetime range: `OverflowError`. In an update
  that arrived before checkout completion it was stored as deferred, and then
  made the completion itself fail with `500` on replay.

Executed on a disposable PostgreSQL 18.4 cluster (Python 3.14.0, FastAPI
0.162.0, stripe 17.2.0, Pydantic 2.14.2, SQLAlchemy 2.1.10):

```text
python -m pytest tests/test_webhook_hardening.py
before the fix: 61 failed, 86 passed
after the fix:  147 passed
python -m pytest -v     (new database migrated from empty to 20261220_0004)
collected 399 items
399 passed, 2 warnings in 321.68s
```

399 = the earlier 252 and 147 webhook tests. The warnings are the same two
dependency deprecations. A local run; a later one is recorded below.

Real uvicorn servers running `main` and the fixed code got the same 39 signed,
unsigned and oversized requests: `main` returned `500` for 20, the fix for none.
Rejected requests changed no event, checkout or subscription row.

This does not show that no input can cause a `500`.

### Stored billing period preserved (2026-12-24, later run)

33 database tests were added after the run above: an update with a missing,
`null`, wrong-type or out-of-range period leaves the stored period and applies
the status by the usual rules; a later valid update corrects it; a canceled
subscription stays canceled; a failure mid-update changes nothing. No
application code changed. On a new disposable PostgreSQL 18.4 cluster:

```text
python -m pytest tests/test_webhook_hardening.py    180 passed
python -m pytest tests/test_phase3.py               119 passed
python -m pytest -v                                 432 passed, 2 warnings in 320.89s
```

432 = 399 + 33. With the stored period deliberately cleared by an in-memory
fault, 21 of the 33 failed (the preservation and rollback tests). This is the
latest full result, from a local run.

### Mutation checks, known leniency and open observations (2026-12-24)

Mutation checks were run on the same application code, before the 33 tests
above were added. Each protection was removed or broken in turn; its targeted
tests passed on unmodified code, failed with it, and the file was restored
byte for byte. All 10 were caught: `RecursionError` handling, the depth limit,
the NUL and surrogate check, the event type limit, the billing period range
check, the thin-event refusal, signature-before-parsing, the signature check,
database errors staying `500`, and duplicate detection. An earlier attempt at
these runs overlapped the computer sleeping and hit connection timeouts; it is
not counted.

Known and unchanged from `main`: `created` is converted with `int()`, so a
numeric string, decimal or boolean is accepted (`true` becomes a 1970 time).

Observed and not investigated: the 432-test run, started with `-W default`,
also printed psycopg `ResourceWarning`s ("connection was deleted while still
open"). Python hides these by default. They are not resolved.

Real Stripe Checkout and webhook delivery remain unverified.

## Background job, retries and failure alert (2026-12-25)

Brief, shared requirement 3. Local run: PostgreSQL 18.4, a disposable cluster on
127.0.0.1:55433, Python 3.14.0. The existing PostgreSQL service was not used.

### Automated tests

`python -m pytest` (with all four `METERFLOW_TEST_*_URL` variables), at Alembic
revision `20261225_0005`: **485 passed, 0 failed, 0 skipped**, 2
dependency deprecation warnings.

| File | Tests |
|---|---:|
| `tests/test_worker.py` (new) | 53 |
| `tests/test_webhook_hardening.py` | 180 |
| `tests/test_phase3.py` | 119 |
| `tests/test_error_handling.py`, `..._db.py` | 61 |
| `tests/test_pricing.py` | 36 |
| `tests/test_phase4.py` | 20 |
| `tests/test_phase2.py` | 16 |

Upgrading a populated database from `0004` to `0005` left row checksums and the
`meterflow_app` / `meterflow_billing` grants identical; `alembic downgrade -1`
refused.

### Mutation checks

Each was applied temporarily, the worker tests run, and the file restored byte
for byte. All 9 were caught: retry disabled; maximum attempts ignored; duplicate
alert inserted (unique constraint also dropped); row lock removed from the
claim; expired lease not recovered; exception swallowed; job completed despite
failure; lease fencing removed; failure committed before its alert.

### Demonstrations

Real `python -m app.worker` processes against a real database. No Stripe or
other external service is involved, so nothing is mocked. Failures are forced
by revoking a real grant, and demo D holds a table lock so that a job stays in
flight long enough to observe.

```text
=== Demo A: success ===
$ python -m app.worker enqueue --month 2026-11
    {"month": "2026-11", "enqueued": 1}
    [exit 0]
$ python -m app.worker enqueue --month 2026-11   (duplicate)
    {"month": "2026-11", "enqueued": 0}
    [exit 0]
-- queued
    job (status, attempts/max, last_error): [('pending', 0, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [] | alerts: 0
$ python -m app.worker run --once
    2026-12-25 17:42:13,826 INFO job_claimed job_id=52f9c34e-5508-4ed1-9122-b1b781a04533 attempt=1/3
    2026-12-25 17:42:13,838 INFO job_completed job_id=52f9c34e-5508-4ed1-9122-b1b781a04533 attempt=1
    2026-12-25 17:42:13,840 INFO worker_idle processed=1
    [exit 0]
-- after one run
    job (status, attempts/max, last_error): [('completed', 1, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [(1, 30, 204)] | alerts: 0

=== Demo B: transient failure, then success (base delay 5 s) ===
$ python -m app.worker enqueue --month 2026-11
    {"month": "2026-11", "enqueued": 1}
    [exit 0]
-- [injected fault] owner: REVOKE SELECT ON usage_events FROM meterflow_worker
$ python -m app.worker run --once
    2026-12-25 17:42:17,701 INFO job_claimed job_id=3d48e92d-5f66-4fe0-a32f-cc59256ed60c attempt=1/3
    2026-12-25 17:42:17,728 WARNING job_error job_id=3d48e92d-5f66-4fe0-a32f-cc59256ed60c category=database_error:42501 location=repository.py:21 _execute <- repository.py:165 upsert_usage_rollup <- service.py:55 rollup_monthly_usage
    2026-12-25 17:42:17,735 WARNING job_retry_scheduled job_id=3d48e92d-5f66-4fe0-a32f-cc59256ed60c attempt=1/3 category=database_error:42501 delay_seconds=5.0
    2026-12-25 17:42:17,740 INFO worker_idle processed=1
    [exit 0]
-- after attempt 1
    job (status, attempts/max, last_error): [('retrying', 1, 3, 'database_error:42501')]
    rollup (api_calls, ai_tokens, cost_microusd): [] | alerts: 0
$ python -m app.worker run --once   (immediately: retry not due yet)
    2026-12-25 17:42:19,484 INFO worker_idle processed=0
    [exit 0]
-- [fault removed] owner: GRANT SELECT ON usage_events TO meterflow_worker
$ python -m app.worker run --once   (after 5.5 s)
    2026-12-25 17:42:26,555 INFO job_claimed job_id=3d48e92d-5f66-4fe0-a32f-cc59256ed60c attempt=2/3
    2026-12-25 17:42:26,564 INFO job_completed job_id=3d48e92d-5f66-4fe0-a32f-cc59256ed60c attempt=2
    2026-12-25 17:42:26,568 INFO worker_idle processed=1
    [exit 0]
-- after attempt 2
    job (status, attempts/max, last_error): [('completed', 2, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [(1, 30, 204)] | alerts: 0

=== Demo C: permanent failure and durable alert (base delay 2 s) ===
$ python -m app.worker enqueue --month 2026-11
    {"month": "2026-11", "enqueued": 1}
    [exit 0]
-- [injected fault] owner: REVOKE SELECT ON usage_events FROM meterflow_worker
$ python -m app.worker run      (continuous, WORKER_RETRY_BASE_SECONDS=2)
    2026-12-25 17:42:29,846 INFO worker_started
    2026-12-25 17:42:30,130 INFO job_claimed job_id=dc1a97e9-c1bf-486f-b332-12f1684903ac attempt=1/3
    2026-12-25 17:42:30,144 WARNING job_error job_id=dc1a97e9-c1bf-486f-b332-12f1684903ac category=database_error:42501 location=repository.py:21 _execute <- repository.py:165 upsert_usage_rollup <- service.py:55 rollup_monthly_usage
    2026-12-25 17:42:30,147 WARNING job_retry_scheduled job_id=dc1a97e9-c1bf-486f-b332-12f1684903ac attempt=1/3 category=database_error:42501 delay_seconds=2.0
    2026-12-25 17:42:32,182 INFO job_claimed job_id=dc1a97e9-c1bf-486f-b332-12f1684903ac attempt=2/3
    2026-12-25 17:42:32,189 WARNING job_error job_id=dc1a97e9-c1bf-486f-b332-12f1684903ac category=database_error:42501 location=repository.py:21 _execute <- repository.py:165 upsert_usage_rollup <- service.py:55 rollup_monthly_usage
    2026-12-25 17:42:32,192 WARNING job_retry_scheduled job_id=dc1a97e9-c1bf-486f-b332-12f1684903ac attempt=2/3 category=database_error:42501 delay_seconds=4.0
    2026-12-25 17:42:36,309 INFO job_claimed job_id=dc1a97e9-c1bf-486f-b332-12f1684903ac attempt=3/3
    2026-12-25 17:42:36,317 WARNING job_error job_id=dc1a97e9-c1bf-486f-b332-12f1684903ac category=database_error:42501 location=repository.py:21 _execute <- repository.py:165 upsert_usage_rollup <- service.py:55 rollup_monthly_usage
    2026-12-25 17:42:36,399 ERROR JOB_FAILED_ALERT job_id=dc1a97e9-c1bf-486f-b332-12f1684903ac job_type=monthly_usage_rollup tenant_id=e857503e-7d5a-4a99-b76b-1bcca640509a period=2026-11-01 attempts=3/3 category=database_error:42501 at=2026-12-25T12:42:36.399184+00:00
-- worker process 2512 terminated
-- after termination
    job (status, attempts/max, last_error): [('failed', 3, 3, 'database_error:42501')]
    rollup (api_calls, ai_tokens, cost_microusd): [] | alerts: 1
$ python -m app.worker alerts
    {"job_id": "dc1a97e9-c1bf-486f-b332-12f1684903ac", "job_type": "monthly_usage_rollup", "tenant_id": "e857503e-7d5a-4a99-b76b-1bcca640509a", "period_start": "2026-11-01", "attempts": 3, "category": "database_error:42501", "created_at": "2026-12-25 17:42:36.318058+05:00"}
    [exit 0]
-- [fault removed] owner: GRANT SELECT ON usage_events TO meterflow_worker
$ python -m app.worker run --once   (restarted worker)
    2026-12-25 17:42:42,983 INFO worker_idle processed=0
    [exit 0]
$ python -m app.worker alerts   (after restart)
    {"job_id": "dc1a97e9-c1bf-486f-b332-12f1684903ac", "job_type": "monthly_usage_rollup", "tenant_id": "e857503e-7d5a-4a99-b76b-1bcca640509a", "period_start": "2026-11-01", "attempts": 3, "category": "database_error:42501", "created_at": "2026-12-25 17:42:36.318058+05:00"}
    [exit 0]
-- after restart: still failed, not retried
    job (status, attempts/max, last_error): [('failed', 3, 3, 'database_error:42501')]
    rollup (api_calls, ai_tokens, cost_microusd): [] | alerts: 1

=== Demo D1: two workers, one job ===
$ python -m app.worker enqueue --month 2026-11
    {"month": "2026-11", "enqueued": 1}
    [exit 0]
-- [test control] owner locks usage_events so a running job stays in flight
$ python -m app.worker run --once   (worker 2, while worker 1 holds the job)
    2026-12-25 17:42:49,801 INFO worker_idle processed=0
    [exit 0]
-- lock released; worker 1 output:
    2026-12-25 17:42:48,234 INFO job_claimed job_id=427b21bf-9d01-46f1-93f8-f2bf606a642c attempt=1/3
    2026-12-25 17:42:49,955 INFO job_completed job_id=427b21bf-9d01-46f1-93f8-f2bf606a642c attempt=1
    2026-12-25 17:42:49,960 INFO worker_idle processed=1
-- after both workers
    job (status, attempts/max, last_error): [('completed', 1, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [(1, 30, 204)] | alerts: 0

=== Demo D2: worker killed mid-job, recovered after the lease (10 s) ===
$ python -m app.worker enqueue --month 2026-11
    {"month": "2026-11", "enqueued": 1}
    [exit 0]
-- [test control] owner locks usage_events so a running job stays in flight
    2026-12-25 17:42:53,527 INFO job_claimed job_id=273c6f07-a339-4e6d-b1aa-9b391c7f0f3b attempt=1/3
-- worker process 13760 killed while executing
-- right after the crash
    job (status, attempts/max, last_error): [('running', 1, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [] | alerts: 0
$ python -m app.worker run --once   (before the lease expires)
    2026-12-25 17:42:57,554 INFO worker_idle processed=0
    [exit 0]
$ python -m app.worker run --once   (after the lease expired)
    2026-12-25 17:43:05,132 INFO job_claimed job_id=273c6f07-a339-4e6d-b1aa-9b391c7f0f3b attempt=2/3
    2026-12-25 17:43:05,159 INFO job_completed job_id=273c6f07-a339-4e6d-b1aa-9b391c7f0f3b attempt=2
    2026-12-25 17:43:05,166 INFO worker_idle processed=1
    [exit 0]
-- recovered
    job (status, attempts/max, last_error): [('completed', 2, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [(1, 30, 204)] | alerts: 0
```

## Background worker audit fixes (2026-12-25)

Local run on PostgreSQL 18.4 and Python 3.14.0, on throwaway clusters on
127.0.0.1:55433 at revision `20261225_0006`. No existing database was
connected to. This section supersedes the figures above; note that the
`GRANT SELECT ON usage_events` used above to undo a fault would now widen the
worker's access, so the demonstrations use `INSERT ON usage_rollups` instead.

### Scheduler failure isolation: before and after

The new tests, run against the unchanged worker from commit `44a67d8`:

```text
E       AssertionError: assert ('pending', 0) == ('completed', 1)
E
E         At index 0 diff: 'pending' != 'completed'
E         Use -v to get more diff
___________ test_a_failed_schedule_is_retried_at_the_next_interval ____________
    def test_a_failed_schedule_is_retried_at_the_next_interval(monkeypatch, caplog, scheduling_denied):
E       AssertionError: tried at 0s and 60s, not on every poll
E       assert 0 == 2
E        +  where 0 = len([])
E        +    where [] = schedule_errors(<_pytest.logging.LogCaptureFixture object at 0x00000241C7F0D590>)
E       assert 0 == 3
E        +  where 0 = len([])
E        +    where [] = <test_worker.Recorder object at 0x00000241C7E8B230>.calls
FAILED tests/test_worker.py::test_a_queued_job_runs_even_when_scheduling_is_denied
FAILED tests/test_worker.py::test_a_failed_schedule_is_retried_at_the_next_interval
FAILED tests/test_worker.py::test_retries_and_the_alert_still_work_while_scheduling_is_denied
3 failed, 10 passed, 52 deselected, 2 warnings in 14.12s
```

The same file after the fix:

```text
65 passed, 2 warnings in 49.68s
```

### Worker column access: before and after

The new permission tests before migration `0006`:

```text
FAILED tests/test_worker.py::test_worker_role_cannot_go_beyond_its_job[SELECT * FROM usage_events]
FAILED tests/test_worker.py::test_worker_role_cannot_go_beyond_its_job[SELECT id FROM usage_events]
FAILED tests/test_worker.py::test_worker_role_cannot_go_beyond_its_job[SELECT metering_request_id FROM usage_events]
FAILED tests/test_worker.py::test_worker_role_cannot_go_beyond_its_job[SELECT pricing_version FROM usage_events]
FAILED tests/test_worker.py::test_worker_role_cannot_go_beyond_its_job[SELECT created_at FROM usage_events]
FAILED tests/test_worker.py::test_worker_role_cannot_go_beyond_its_job[SELECT tenant_id, metering_request_id FROM usage_e]
FAILED tests/test_worker.py::test_worker_reads_exactly_the_usage_columns_the_rollup_needs
7 failed, 19 passed, 47 deselected, 2 warnings in 7.51s
```

Upgrading a populated database from `0004` and from `0005` to `0006` left row
checksums, `meterflow_app` / `meterflow_billing` / `PUBLIC` grants, existing
policies and RLS flags identical. For the worker, table-wide `SELECT` on
`usage_events` went from true to false, leaving `tenant_id`, `usage_type`,
`quantity`, `input_tokens`, `cached_input_tokens`, `output_tokens`,
`reasoning_tokens`, `cost_microusd` and `occurred_at`.

### Automated tests

**529 passed, 0 failed, 0 skipped**, 2 dependency deprecation warnings.

| File | Tests |
|---|---:|
| `tests/test_worker.py` | 83 |
| `tests/test_demo_seed.py` (new) | 14 |
| `tests/test_webhook_hardening.py` | 180 |
| `tests/test_phase3.py` | 119 |
| `tests/test_error_handling.py`, `..._db.py` | 61 |
| `tests/test_pricing.py` | 36 |
| `tests/test_phase4.py` | 20 |
| `tests/test_phase2.py` | 16 |

The first full run had 1 failure (528 passed), in
`test_unusable_period_leaves_status_to_the_usual_rules[past_due]`. It is a
timing flaw in that existing test, present on `main`: `update_at` reads the
clock on every call, so a second ticking between calls gives the "older" event
the same timestamp as the newer one. With the module's clock forced to advance
on each reading, both cases fail every time. The test was left unchanged and the
full suite passed on rerun.

### Mutation checks

Each was applied temporarily and the files restored by checksum. All 11 were
caught: scheduler failure blocks processing again; scheduler error swallowed;
retry disabled; duplicate alert (unique constraint also dropped); claim row lock
removed; expired lease not recovered; completion despite a failed rollup;
idle-transaction timeout removed; demo seed creates no usage; rollup listing
not read-only; one extra column granted to the worker.

### Fresh-install demonstration

The three PowerShell blocks in README were extracted and run unchanged, with
only the two password placeholders substituted, on a newly initialised server:

```text
##### success
server started
{"month": "2026-11", "simulated": true, "tenant_id": "de300000-0000-4000-8000-000000000001", "api_calls": 3, "ai_tokens": 90, "known_cost_microusd": 612}
{"month": "2026-11", "enqueued": 1}
{"tenant_id": "de300000-0000-4000-8000-000000000001", "month": "2026-11", "api_calls": 3, "ai_tokens": 90, "input_tokens": 36, "cached_input_tokens": 0, "output_tokens": 54, "reasoning_tokens": 0, "total_cost_microusd": 612, "known_cost_microusd": 612, "priced_events": 3, "unpriced_events": 0, "computed_at": "2026-12-25T13:25:52Z"}
##### failure
{"month": "2026-10", "enqueued": 1}
2026-12-25 18:26:06,931 ERROR JOB_FAILED_ALERT job_id=5ef71dd3-f029-4b5c-af03-85e31191f8f2 job_type=monthly_usage_rollup tenant_id=de300000-0000-4000-8000-000000000001 period=2026-10-01 attempts=3/3 category=database_error:42501 at=2026-12-25T13:26:06.931865+00:00
{"job_id": "5ef71dd3-f029-4b5c-af03-85e31191f8f2", "job_type": "monthly_usage_rollup", "tenant_id": "de300000-0000-4000-8000-000000000001", "period_start": "2026-10-01", "attempts": 3, "category": "database_error:42501", "created_at": "2026-12-25 18:26:06.844202+05:00"}
##### cleanup
server stopped
```

### Process demonstrations

Real `python -m app.worker` processes; faults are real grant changes, a table
lock or a suspended process. Demos A-D (success, retry then success, failure
with one alert surviving a restart, two workers on one job, killed worker
recovered after its lease) behaved as before, now with 3 simulated requests:
3 API calls, 90 tokens, 612 micro-USD. New demos, verbatim:

```text
=== Demo E2: worker process suspended mid-job (frozen, connection alive; lease 10 s) ===
$ python -m app.worker enqueue --month 2026-11
    {"month": "2026-11", "enqueued": 1}
    [exit 0]
-- [test control] owner locks usage_events so a running job stays in flight
-- [test control] worker process 9716 suspended
    its database session: [('idle in transaction',)]
-- frozen, holding the job
    job (status, attempts/max, last_error): [('running', 1, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [] | alerts: 0
$ python -m app.worker run --once   (worker 2, immediately)
    2026-12-25 18:50:15,037 INFO worker_idle processed=0
    [exit 0]
    its database session after 12 s: []
$ python -m app.worker run --once   (worker 2, after the lease)
    2026-12-25 18:50:28,676 INFO job_claimed job_id=23ca8d0a-4bc8-40e2-9e69-25845c071c41 attempt=2/3
    2026-12-25 18:50:28,687 INFO job_completed job_id=23ca8d0a-4bc8-40e2-9e69-25845c071c41 attempt=2
    2026-12-25 18:50:28,689 INFO worker_idle processed=1
    [exit 0]
-- taken over
    job (status, attempts/max, last_error): [('completed', 2, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [(3, 90, 612)] | alerts: 0
-- [test control] stale worker resumed; its output:
    2026-12-25 18:50:10,860 INFO job_claimed job_id=23ca8d0a-4bc8-40e2-9e69-25845c071c41 attempt=1/3
    2026-12-25 18:50:29,083 WARNING job_error job_id=23ca8d0a-4bc8-40e2-9e69-25845c071c41 category=database_error:no_sqlstate location=repository.py:21 _execute <- repository.py:166 upsert_usage_rollup <- service.py:55 rollup_monthly_usage
    2026-12-25 18:50:29,240 WARNING job_lease_lost job_id=23ca8d0a-4bc8-40e2-9e69-25845c071c41
    2026-12-25 18:50:29,246 INFO worker_idle processed=1
-- after the stale worker finished
    job (status, attempts/max, last_error): [('completed', 2, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [(3, 90, 612)] | alerts: 0
    rollup not rewritten by the stale worker: True

=== Demo F: scheduler failure does not block a queued job (about 70 s) ===
$ python -m app.worker enqueue --month 2026-11
    {"month": "2026-11", "enqueued": 1}
    [exit 0]
-- [injected fault] owner: REVOKE SELECT (id) ON tenants FROM meterflow_worker
-- queued job, scheduler broken
    job (status, attempts/max, last_error): [('completed', 1, 3, None)]
    rollup (api_calls, ai_tokens, cost_microusd): [(3, 90, 612)] | alerts: 0
    2026-12-25 18:50:32,565 INFO worker_started
    2026-12-25 18:50:32,831 ERROR worker_schedule_error type=ProgrammingError category=database_error:42501
    2026-12-25 18:50:32,855 INFO job_claimed job_id=ca525de1-77cd-4794-ae2d-9f033f251b77 attempt=1/3
    2026-12-25 18:50:32,870 INFO job_completed job_id=ca525de1-77cd-4794-ae2d-9f033f251b77 attempt=1
    2026-12-25 18:51:33,337 ERROR worker_schedule_error type=ProgrammingError category=database_error:42501
-- worker process 19020 terminated after 65 more seconds

=== Demo G: least privilege ===
$ python -m app.worker enqueue --month 2026-11
    {"month": "2026-11", "enqueued": 1}
    [exit 0]
$ python -m app.worker run --once
    2026-12-25 18:51:41,577 INFO job_claimed job_id=539ae935-9113-43ea-8bd6-a321260cfbb9 attempt=1/3
    2026-12-25 18:51:41,599 INFO job_completed job_id=539ae935-9113-43ea-8bd6-a321260cfbb9 attempt=1
    2026-12-25 18:51:41,603 INFO worker_idle processed=1
    [exit 0]
$ python -m app.worker rollups --month 2026-11
    {"tenant_id": "de300000-0000-4000-8000-000000000001", "month": "2026-11", "api_calls": 3, "ai_tokens": 90, "input_tokens": 36, "cached_input_tokens": 0, "output_tokens": 54, "reasoning_tokens": 0, "total_cost_microusd": 612, "known_cost_microusd": 612, "priced_events": 3, "unpriced_events": 0, "computed_at": "2026-12-25T13:51:41Z"}
    [exit 0]
    meterflow_worker   SELECT * FROM usage_events                           denied [42501]
    meterflow_worker   SELECT metering_request_id FROM usage_events         denied [42501]
    meterflow_worker   SELECT pricing_version FROM usage_events             denied [42501]
    meterflow_worker   SELECT key_hash FROM tenant_api_keys                 denied [42501]
    meterflow_worker   SELECT * FROM subscriptions                          denied [42501]
    meterflow_worker   UPDATE usage_events SET quantity = 1                 denied [42501]
    meterflow_worker   SELECT tenant_id, quantity FROM usage_events         allowed, 6 row(s)
    meterflow_app      SELECT count(*) FROM usage_events                    allowed, [(0,)]
    meterflow_app      SELECT * FROM usage_rollups                          denied [42501]
    meterflow_billing  SELECT count(*) FROM usage_events                    denied [42501]
```

## API-call rate (2026-12-28)

1 micro-USD per successful API call, version
`anthropic-sonnet-5-5-aws-http-api-2026-12-28`; token rates unchanged.
Benchmark: Amazon API Gateway HTTP API, US East (N. Virginia), first 300 million
requests at USD $1.00 per million, read on 2026-12-28 from
<https://aws.amazon.com/api-gateway/pricing/>. It is an implementation
assumption, not a FlyRank rate.

One request with 1,000 input tokens (200 cached) and 500 output tokens:
`1 + 800 x 2 + 200 x 0.1 + 500 x 10 = 6,621` micro-USD (6,620 before).
The simulated `/generate` request costs 205 (204 before).

Full suite on a fresh PostgreSQL 18 cluster: **547 passed, 0 failed, 0 skipped**,
2 deprecation warnings, 379.09 s.

The README demonstrations, run verbatim apart from the password placeholders:

```text
POST /generate -> 200 {... "cost_microusd":205}
GET /usage -> 200 {... "cost":{"unit":"micro_usd","total":205,"known_total":205,"priced_events":1, ...}}
GET /usage -> 200 {... "api_calls":{"used":1000, ...}, "cost":{... "total":201144, ...}}   (boundary tenant)
{"month": "2026-11", "api_calls": 3, "ai_tokens": 90, ..., "total_cost_microusd": 615, "priced_events": 3, "unpriced_events": 0}
```

201144 = 199940 (seeded tokens) + 999 (seeded calls) + 205 (the request).

Where the behaviour lives and which tests cover it:

| Behaviour | Source | Tests |
|---|---|---|
| Rates and version | `app/config.py`, `app/pricing.py` | `test_pinned_rates_and_version`, `test_an_api_call_costs_one_micro_usd` |
| Cost and version stored per event | `MeteringService.generate`, `add_usage_event` | `test_generate_stores_and_returns_205_micro_usd` |
| `/usage` and rollup sum stored costs | `ai_token_summary`, `upsert_usage_rollup` | `test_mixed_pricing_versions_are_listed`, `test_events_from_before_the_api_call_rate_keep_their_zero_cost`, `test_rollups_lists_every_tenant_and_marks_unknown_cost` |
| Replay returns the saved response | `MeteringService.generate` | `test_replay_returns_the_saved_cost_and_adds_no_event` |
| Rejected or rolled back: no events | same | `test_refused_requests_record_no_cost`, `test_a_pricing_failure_stores_nothing_and_the_key_can_be_retried` |
| Application role cannot rewrite costs | migration grants | `test_application_role_cannot_rewrite_a_cost` |

Run on 2026-12-28 for this check: `test_pricing.py`, `test_phase2.py`,
`test_phase4.py` and `test_worker.py`, 165 passed; `test_phase3.py -k
"unsupported or past_due"`, 20 passed. A rate change at run time was checked
with a temporary test (see `docs/decisions.md`).
