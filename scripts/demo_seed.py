"""DEVELOPMENT / DEMO ONLY: put demo tenants and usage into a disposable database.

    py -m scripts.demo_seed --api --yes              # tenants and API keys for the API
    py -m scripts.demo_seed --month 2026-11 --yes    # a closed month for the worker

`--api` creates a Free tenant and a second Free tenant one request short of both
monthly quotas, and prints a new random API key for each. Only the SHA-256 hash
is stored. Running it again adds new keys and leaves the usage as it is.

The usage is simulated (no model and no Stripe are called) but priced by the
real pricing function, in the same two events per request that POST /generate
writes. It connects with METERFLOW_DEMO_ADMIN_URL, only to a local database
whose name ends in `_demo`, and only inserts: it never deletes or truncates.
"""

import argparse
import hashlib
import json
import os
import secrets
import sys
import uuid
from datetime import date, datetime, timedelta

import psycopg
from psycopg.conninfo import conninfo_to_dict

from app.config import PRICING_VERSION
from app.jobs.service import PermanentJobError, period_bounds
from app.pricing import calculate_api_call_cost_microusd, calculate_cost_microusd
from app.services import SIMULATED_INPUT_TOKENS, SIMULATED_OUTPUT_TOKENS, utc_now

URL_VARIABLE = "METERFLOW_DEMO_ADMIN_URL"
DEMO_TENANT = uuid.UUID("de300000-0000-4000-8000-000000000001")
REQUESTS = 3
API_TENANTS = {
    "demo": (uuid.UUID("de300000-0000-4000-8000-000000000002"), "Demo API tenant (simulated)"),
    "boundary": (uuid.UUID("de300000-0000-4000-8000-000000000003"), "Demo quota-boundary tenant (simulated)"),
}
FREE_PLAN = uuid.UUID("00000000-0000-0000-0000-000000000001")
# One /generate short of the Free limits (1,000 calls and 100,000 tokens).
BOUNDARY_API_CALLS = 999
BOUNDARY_AI_TOKENS = 99_970
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class Refused(Exception):
    """The target is not clearly a disposable local database."""


def check_target(url: str | None) -> str:
    if not url:
        raise Refused(f"{URL_VARIABLE} is not set.")
    url = url.replace("postgresql+psycopg://", "postgresql://", 1)
    # Parsed as libpq will read it, so ?host= or ?dbname= cannot redirect it.
    target = conninfo_to_dict(url)
    if target.get("host") not in LOCAL_HOSTS or target.get("hostaddr") or target.get("service"):
        raise Refused("Only a database on this computer (127.0.0.1 or localhost) is allowed.")
    if not str(target.get("dbname", "")).endswith("_demo"):
        raise Refused("The database name must end in _demo.")
    return url


def seed(connection: psycopg.Connection, start: datetime) -> dict:
    """Insert the demo tenant and its month of usage, in the caller's transaction."""
    added = connection.execute(
        "INSERT INTO tenants (id, name, status, created_at, updated_at)"
        " VALUES (%s, 'Demo tenant (simulated)', 'active', now(), now())"
        " ON CONFLICT (id) DO NOTHING",
        (DEMO_TENANT,),
    ).rowcount
    if not added:
        raise Refused("This database already has the demo tenant; use a fresh one.")
    tokens = SIMULATED_INPUT_TOKENS + SIMULATED_OUTPUT_TOKENS
    cost = calculate_cost_microusd(SIMULATED_INPUT_TOKENS, 0, SIMULATED_OUTPUT_TOKENS, 0)
    for number in range(1, REQUESTS + 1):
        request = uuid.uuid4()
        when = start + timedelta(days=number)
        connection.execute(
            "INSERT INTO metering_requests (id, tenant_id, idempotency_key, request_hash, status,"
            " response_status, response_body, created_at, completed_at)"
            " VALUES (%s, %s, %s, %s, 'completed', 200, '{}', %s, %s)",
            (request, DEMO_TENANT, f"demo-{number}", "0" * 64, when, when),
        )
        connection.execute(
            "INSERT INTO usage_events (id, tenant_id, metering_request_id, usage_type, quantity,"
            " cost_microusd, pricing_version, occurred_at, created_at)"
            " VALUES (%s, %s, %s, 'api_call', 1, %s, %s, %s, %s)",
            (uuid.uuid4(), DEMO_TENANT, request, calculate_api_call_cost_microusd(1),
             PRICING_VERSION, when, when),
        )
        connection.execute(
            "INSERT INTO usage_events (id, tenant_id, metering_request_id, usage_type, quantity,"
            " input_tokens, cached_input_tokens, output_tokens, reasoning_tokens, cost_microusd,"
            " pricing_version, occurred_at, created_at)"
            " VALUES (%s, %s, %s, 'ai_token', %s, %s, 0, %s, 0, %s, %s, %s, %s)",
            (uuid.uuid4(), DEMO_TENANT, request, tokens, SIMULATED_INPUT_TOKENS,
             SIMULATED_OUTPUT_TOKENS, cost, PRICING_VERSION, when, when),
        )
    return {
        "tenant_id": str(DEMO_TENANT),
        "api_calls": REQUESTS,
        "ai_tokens": REQUESTS * tokens,
        "known_cost_microusd": REQUESTS * (calculate_api_call_cost_microusd(1) + cost),
    }


def seed_api(connection: psycopg.Connection, now: datetime) -> dict:
    """Insert the API demo tenants if missing and give each a new API key."""
    tenants = {}
    for label, (tenant, name) in API_TENANTS.items():
        added = connection.execute(
            "INSERT INTO tenants (id, name, status, created_at, updated_at)"
            " VALUES (%s, %s, 'active', now(), now()) ON CONFLICT (id) DO NOTHING",
            (tenant, name),
        ).rowcount
        if added:
            connection.execute(
                "INSERT INTO subscriptions (id, tenant_id, plan_id, status, created_at, updated_at)"
                " VALUES (%s, %s, %s, 'active', now(), now())",
                (uuid.uuid4(), tenant, FREE_PLAN),
            )
            if label == "boundary":
                _seed_boundary_usage(connection, tenant, now)
        # A random key, shown once; the database keeps only its hash.
        key = "meterflow_demo_" + secrets.token_hex(32)
        connection.execute(
            "INSERT INTO tenant_api_keys (id, tenant_id, name, key_prefix, key_hash, created_at)"
            " VALUES (%s, %s, 'demo', %s, %s, now())",
            (uuid.uuid4(), tenant, key[:16], hashlib.sha256(key.encode()).hexdigest()),
        )
        tenants[label] = {"tenant_id": str(tenant), "api_key": key}
    return tenants


def _seed_boundary_usage(connection: psycopg.Connection, tenant: uuid.UUID, now: datetime) -> None:
    """This month's usage, as one simulated request."""
    request = uuid.uuid4()
    cost = calculate_cost_microusd(BOUNDARY_AI_TOKENS, 0, 0, 0)
    connection.execute(
        "INSERT INTO metering_requests (id, tenant_id, idempotency_key, request_hash, status,"
        " response_status, response_body, created_at, completed_at)"
        " VALUES (%s, %s, 'demo-boundary', %s, 'completed', 200, '{}', %s, %s)",
        (request, tenant, "0" * 64, now, now),
    )
    connection.execute(
        "INSERT INTO usage_events (id, tenant_id, metering_request_id, usage_type, quantity,"
        " cost_microusd, pricing_version, occurred_at, created_at)"
        " VALUES (%s, %s, %s, 'api_call', %s, %s, %s, %s, %s)",
        (uuid.uuid4(), tenant, request, BOUNDARY_API_CALLS,
         calculate_api_call_cost_microusd(BOUNDARY_API_CALLS), PRICING_VERSION, now, now),
    )
    connection.execute(
        "INSERT INTO usage_events (id, tenant_id, metering_request_id, usage_type, quantity,"
        " input_tokens, cached_input_tokens, output_tokens, reasoning_tokens, cost_microusd,"
        " pricing_version, occurred_at, created_at)"
        " VALUES (%s, %s, %s, 'ai_token', %s, %s, 0, 0, 0, %s, %s, %s, %s)",
        (uuid.uuid4(), tenant, request, BOUNDARY_AI_TOKENS, BOUNDARY_AI_TOKENS,
         cost, PRICING_VERSION, now, now),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.demo_seed", description=__doc__.split("\n")[0])
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--month", help="a closed month, YYYY-MM, for the worker demo")
    what.add_argument("--api", action="store_true", help="tenants and API keys for the API demo")
    parser.add_argument("--yes", action="store_true", help="confirm writing demo data")
    args = parser.parse_args(argv)
    try:
        if not args.yes:
            raise Refused("Add --yes to confirm writing demo data.")
        if not args.api:
            month: date = datetime.strptime(args.month, "%Y-%m").date()
            start, _ = period_bounds(month, utc_now())
        with psycopg.connect(check_target(os.environ.get(URL_VARIABLE))) as connection:
            if not connection.info.dbname.endswith("_demo"):
                raise Refused("The database name must end in _demo.")
            if args.api:
                result = {"simulated": True, "tenants": seed_api(connection, utc_now())}
            else:
                result = {"month": args.month, "simulated": True, **seed(connection, start)}
    except (Refused, PermanentJobError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
