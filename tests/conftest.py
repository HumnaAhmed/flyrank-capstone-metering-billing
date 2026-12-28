import hashlib
import os
import uuid
from urllib.parse import urlparse

import psycopg
import pytest
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker


local_env = dotenv_values(".env")
ADMIN_URL = os.environ.get("METERFLOW_TEST_ADMIN_URL") or local_env.get("METERFLOW_TEST_ADMIN_URL")
APP_URL = os.environ.get("METERFLOW_TEST_APP_URL") or local_env.get("METERFLOW_TEST_APP_URL")
if not ADMIN_URL or not APP_URL:
    raise RuntimeError(
        "Set METERFLOW_TEST_ADMIN_URL and METERFLOW_TEST_APP_URL to a dedicated "
        "PostgreSQL database ending in _test before running integration tests."
    )

admin_database = urlparse(ADMIN_URL).path.lstrip("/")
app_database = urlparse(APP_URL).path.lstrip("/")
if admin_database != app_database or not admin_database.endswith("_test"):
    raise RuntimeError("Integration tests are restricted to dedicated databases ending in _test.")

os.environ["DATABASE_URL"] = APP_URL
os.environ["MIGRATION_DATABASE_URL"] = ADMIN_URL.replace(
    "postgresql://",
    "postgresql+psycopg://",
    1,
)

from app.config import PRICING_VERSION
from app.db import get_db
from app.main import app
from app.pricing import calculate_api_call_cost_microusd

test_engine = create_engine(APP_URL, pool_pre_ping=True)
TestSessionLocal = sessionmaker(bind=test_engine, autoflush=False, expire_on_commit=False, class_=Session)


def get_test_db():
    db = TestSessionLocal()
    try:
        yield db
    finally:
        db.close()


app.dependency_overrides[get_db] = get_test_db

FREE_PLAN_ID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def clean_database():
    with psycopg.connect(ADMIN_URL) as conn:
        with conn.cursor() as cur:
            cur.execute("TRUNCATE usage_events, metering_requests, tenant_api_keys, subscriptions, tenants CASCADE")
    yield


def provision_tenant(
    name: str,
    status: str = "active",
    subscription_status: str = "active",
    plan_code: str = "free",
) -> tuple[str, str, uuid.UUID]:
    tenant_id = uuid.uuid4()
    raw_key = f"meterflow-test-{uuid.uuid4().hex}"
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()
    plan_id = FREE_PLAN_ID
    if plan_code == "pro":
        plan_id = "00000000-0000-0000-0000-000000000002"
    with psycopg.connect(ADMIN_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tenants (id,name,status,created_at,updated_at) VALUES (%s,%s,%s,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
                (tenant_id, name, status),
            )
            cur.execute(
                """INSERT INTO subscriptions
                   (id,tenant_id,plan_id,status,ended_at,created_at,updated_at)
                   VALUES (%s,%s,%s,%s,NULL,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
                (uuid.uuid4(), tenant_id, plan_id, subscription_status),
            )
            cur.execute(
                """INSERT INTO tenant_api_keys
                   (id,tenant_id,name,key_prefix,key_hash,created_at,revoked_at)
                   VALUES (%s,%s,%s,%s,%s,CURRENT_TIMESTAMP,NULL)""",
                (uuid.uuid4(), tenant_id, "test", raw_key[:16], key_hash),
            )
    return raw_key, key_hash, tenant_id


def add_usage(
    tenant_id: uuid.UUID,
    usage_type: str,
    quantity: int,
    *,
    tokens: tuple[int, int, int, int] | None = None,
    cost_microusd: int | None = None,
    pricing_version: str | None = None,
    occurred_at=None,
):
    """Seed one usage event as the admin role.

    Defaults keep the Phase 2 behaviour: an ai_token event is all input, with an
    unknown (NULL) cost. `tokens` is (input, cached, output, reasoning); when
    given, `quantity` must equal input + output (the table enforces it).
    """
    request_id = uuid.uuid4()
    with psycopg.connect(ADMIN_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO metering_requests
                   (id,tenant_id,idempotency_key,request_hash,status,response_status,response_body,
                    created_at,completed_at)
                   VALUES (%s,%s,%s,%s,'completed',200,'{}',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
                (request_id, tenant_id, f"seed-{uuid.uuid4()}", "a" * 64),
            )
            values = {
                "input_tokens": None,
                "cached_input_tokens": None,
                "output_tokens": None,
                "reasoning_tokens": None,
            }
            if usage_type == "ai_token":
                values = {
                    "input_tokens": quantity,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_tokens": 0,
                }
                # Quantity must equal input + output.
                values["input_tokens"] = quantity
                if tokens is not None:
                    values = dict(zip(
                        ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens"),
                        tokens,
                    ))
            if usage_type == "api_call" and cost_microusd is None:
                cost_microusd = calculate_api_call_cost_microusd(quantity)
                pricing_version = PRICING_VERSION
            cur.execute(
                """INSERT INTO usage_events
                   (id,tenant_id,metering_request_id,usage_type,quantity,input_tokens,
                    cached_input_tokens,output_tokens,reasoning_tokens,cost_microusd,
                    pricing_version,occurred_at,created_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s, CURRENT_TIMESTAMP),CURRENT_TIMESTAMP)""",
                (
                    uuid.uuid4(),
                    tenant_id,
                    request_id,
                    usage_type,
                    quantity,
                    values["input_tokens"],
                    values["cached_input_tokens"],
                    values["output_tokens"],
                    values["reasoning_tokens"],
                    cost_microusd,
                    pricing_version,
                    occurred_at,
                ),
            )


@pytest.fixture
def client():
    with TestClient(app) as test_client:
        yield test_client


def auth(raw_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw_key}"}
