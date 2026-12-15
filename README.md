# MeterFlow

Phase 2 is a tenant-aware FastAPI usage metering backend backed by PostgreSQL.
It implements `POST /generate`, `GET /usage`, and `GET /plans`.
No Stripe Checkout, webhooks, or final pricing calculations are included.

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
   cost nullable.

Because the hardening migration clears the application-role password,
provision it **after** migrating, using your secret manager or PostgreSQL
administration tooling (for example, as a PostgreSQL administrator, set a
password for `meterflow_app` interactively; never paste a real password into
this README, source control, or a committed script). Then update
`DATABASE_URL` in `.env` so its password matches the provisioned password.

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
next if you want to call the authenticated endpoints by hand.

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
py -m pytest tests/test_phase2.py -vv
```

Replace `<test-owner>` and `<app-password>` locally for your PostgreSQL setup
(or use your local trust-auth test cluster’s passwordless form); never commit
the filled-in values. The migration run creates/seeds the test database,
including the Free/Pro plans and the `meterflow_app` role. Running pytest
afterwards reuses that already-migrated test database.
