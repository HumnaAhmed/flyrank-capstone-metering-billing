"""Refused requests leave no rows behind (PostgreSQL, real authentication)."""

import psycopg
import pytest

from conftest import ADMIN_URL, auth, provision_tenant
from test_error_handling import INVALID_BODIES


def snapshot(tenant_id) -> list:
    queries = (
        "SELECT COUNT(*) FROM metering_requests WHERE tenant_id = %s",
        "SELECT COUNT(*) FROM usage_events WHERE tenant_id = %s",
        "SELECT COUNT(*) FROM stripe_checkout_sessions WHERE tenant_id = %s",
        "SELECT plan_id, status, ended_at, updated_at FROM subscriptions WHERE tenant_id = %s",
    )
    with psycopg.connect(ADMIN_URL) as conn:
        return [conn.execute(sql, (tenant_id,)).fetchall() for sql in queries]


@pytest.mark.parametrize("path, field", [("/generate", "prompt"), ("/billing/checkout", "plan_code")])
def test_invalid_bodies_persist_nothing(client, path, field):
    raw_key, _, tenant_id = provision_tenant("Invalid input")
    before = snapshot(tenant_id)
    for case, (body, content_type) in INVALID_BODIES.items():
        headers = {**auth(raw_key), "Idempotency-Key": "reused-key"}
        if content_type:
            headers["Content-Type"] = content_type
        response = client.post(path, content=body.replace(b"FIELD", field.encode()), headers=headers)
        assert response.status_code == 422, case
    assert snapshot(tenant_id) == before


def test_a_refused_request_does_not_consume_its_idempotency_key(client):
    raw_key, _, _ = provision_tenant("Retry after 422")
    headers = {**auth(raw_key), "Idempotency-Key": "retry-key"}
    refused = client.post("/generate", content=b'{"prompt":"a"}', headers=headers)
    assert refused.status_code == 422
    assert client.post("/generate", json={"prompt": "a"}, headers=headers).status_code == 200


@pytest.mark.parametrize("path", ["/generate", "/billing/checkout"])
def test_unknown_api_key_is_a_401(client, path):
    response = client.post(path, content=b"x", headers=auth("not-a-real-key"))
    assert response.status_code == 401
