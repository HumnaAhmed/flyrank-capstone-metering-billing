import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN_URL, APP_URL, add_usage, auth, provision_tenant

from app.config import PRICING_VERSION
from app.main import app


def event_counts(tenant_id: uuid.UUID) -> tuple[int, int]:
    with psycopg.connect(ADMIN_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT usage_type, COUNT(*) FROM usage_events WHERE tenant_id = %s GROUP BY usage_type",
                (tenant_id,),
            )
            counts = dict(cur.fetchall())
    return counts.get("api_call", 0), counts.get("ai_token", 0)


def event_sums(tenant_id: uuid.UUID) -> tuple[int, int]:
    with psycopg.connect(ADMIN_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT usage_type, SUM(quantity) FROM usage_events WHERE tenant_id = %s GROUP BY usage_type",
                (tenant_id,),
            )
            sums = dict(cur.fetchall())
    return sums.get("api_call", 0), sums.get("ai_token", 0)


def test_successful_generate_creates_exactly_two_usage_events(client):
    raw_key, _, tenant_id = provision_tenant("Success")
    response = client.post(
        "/generate",
        headers={**auth(raw_key), "Idempotency-Key": "success-key"},
        json={"prompt": "Summarize this sample text."},
    )
    assert response.status_code == 200
    assert response.json()["usage"]["api_calls"] == 1
    # Phase 4 supersedes the Phase 2 "unknown cost" here: 12 input and 18
    # output tokens at the pinned rates cost 204 micro-USD, plus 1 for the API call.
    assert response.json()["usage"]["cost_microusd"] == 205
    assert event_counts(tenant_id) == (1, 1)
    usage = client.get("/usage", headers=auth(raw_key))
    assert usage.json()["cost"]["total"] == 205


def test_duplicate_replays_original_saved_response(client):
    raw_key, _, tenant_id = provision_tenant("Replay")
    headers = {**auth(raw_key), "Idempotency-Key": "same-key"}
    first = client.post("/generate", headers=headers, json={"prompt": "One prompt"})
    replay = client.post("/generate", headers=headers, json={"prompt": "One prompt"})
    assert first.status_code == 200
    assert replay.status_code == 200
    assert replay.json() == first.json()
    assert event_counts(tenant_id) == (1, 1)


def test_same_key_with_different_payload_conflicts(client):
    raw_key, _, tenant_id = provision_tenant("Conflict")
    first = client.post(
        "/generate",
        headers={**auth(raw_key), "Idempotency-Key": "conflict-key"},
        json={"prompt": "First"},
    )
    second = client.post(
        "/generate",
        headers={**auth(raw_key), "Idempotency-Key": "conflict-key"},
        json={"prompt": "Second"},
    )
    assert first.status_code == 200
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "idempotency_conflict"
    assert event_counts(tenant_id) == (1, 1)


def test_exact_quota_boundary_is_allowed(client):
    raw_key, _, tenant_id = provision_tenant("Boundary")
    add_usage(tenant_id, "api_call", 999)
    add_usage(tenant_id, "ai_token", 99970)
    response = client.post(
        "/generate",
        headers={**auth(raw_key), "Idempotency-Key": "boundary-key"},
        json={"prompt": "At limit"},
    )
    assert response.status_code == 200
    assert event_sums(tenant_id) == (1000, 100000)


def test_api_quota_exceeded_without_partial_usage(client):
    raw_key, _, tenant_id = provision_tenant("API quota")
    add_usage(tenant_id, "api_call", 1000)
    before = event_counts(tenant_id)
    response = client.post(
        "/generate",
        headers={**auth(raw_key), "Idempotency-Key": "api-over-key"},
        json={"prompt": "Over API quota"},
    )
    assert response.status_code == 429
    assert response.json()["error"]["details"]["usage_type"] == "api_call"
    assert event_counts(tenant_id) == before


def test_ai_quota_exceeded_without_partial_usage(client):
    raw_key, _, tenant_id = provision_tenant("Token quota")
    add_usage(tenant_id, "api_call", 999)
    add_usage(tenant_id, "ai_token", 99971)
    before = event_counts(tenant_id)
    response = client.post(
        "/generate",
        headers={**auth(raw_key), "Idempotency-Key": "token-over-key"},
        json={"prompt": "Over token quota"},
    )
    assert response.status_code == 429
    assert response.json()["error"]["details"]["usage_type"] == "ai_token"
    assert event_counts(tenant_id) == before


def test_inactive_subscription_is_rejected_without_usage(client):
    raw_key, _, tenant_id = provision_tenant(
        "Inactive",
        subscription_status="past_due",
    )
    response = client.post(
        "/generate",
        headers={**auth(raw_key), "Idempotency-Key": "inactive-key"},
        json={"prompt": "Blocked"},
    )
    assert response.status_code == 402
    assert event_counts(tenant_id) == (0, 0)


def test_tenant_usage_isolation(client):
    key_a, _, tenant_a = provision_tenant("Tenant A")
    key_b, _, tenant_b = provision_tenant("Tenant B")
    add_usage(tenant_a, "api_call", 10)
    add_usage(tenant_b, "api_call", 20)
    usage_a = client.get("/usage", headers=auth(key_a))
    usage_b = client.get("/usage", headers=auth(key_b))
    assert usage_a.status_code == 200
    assert usage_b.status_code == 200
    assert usage_a.json()["usage"]["api_calls"]["used"] == 10
    assert usage_b.json()["usage"]["api_calls"]["used"] == 20


def test_tenant_suspended_is_forbidden(client):
    raw_key, _, tenant_id = provision_tenant("Suspended", status="suspended")
    response = client.post(
        "/generate",
        headers={**auth(raw_key), "Idempotency-Key": "suspended-key"},
        json={"prompt": "Blocked"},
    )
    assert response.status_code == 403
    assert event_counts(tenant_id) == (0, 0)


def test_forged_tenant_guc_does_not_grant_rls_access(client):
    raw_key, _, tenant_id = provision_tenant("RLS protected context")
    add_usage(tenant_id, "api_call", 1)
    psycopg_url = APP_URL.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(psycopg_url) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT set_config('app.tenant_id', %s, true)", (str(tenant_id),))
            cur.execute("SELECT COUNT(*) FROM usage_events")
            assert cur.fetchone()[0] == 0

    authorized = client.get("/usage", headers=auth(raw_key))
    assert authorized.status_code == 200
    assert authorized.json()["usage"]["api_calls"]["used"] == 1


def test_application_role_cannot_update_subscriptions_or_usage_events():
    psycopg_url = APP_URL.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(psycopg_url) as conn:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT has_column_privilege(current_user, 'subscriptions', 'status', 'UPDATE'),
                       has_table_privilege(current_user, 'usage_events', 'UPDATE'),
                       has_table_privilege(current_user, 'usage_events', 'DELETE')
            """)
            assert cur.fetchone() == (False, False, False)


def test_concurrent_duplicate_requests_create_one_pair(client):
    raw_key, _, tenant_id = provision_tenant("Concurrent")
    headers = {**auth(raw_key), "Idempotency-Key": "concurrent-key"}

    def send():
        return client.post(
            "/generate",
            headers=headers,
            json={"prompt": "Concurrent prompt"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: send(), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 200]
    assert responses[0].json() == responses[1].json()
    assert event_counts(tenant_id) == (1, 1)


@pytest.mark.parametrize(
    ("keys", "expected_statuses"),
    [(("first-key", "second-key"), [200, 429]), (("same-key", "same-key"), [200, 200])],
    ids=["different-keys", "same-key"],
)
def test_overlapping_requests_for_the_last_unit_use_it_once(keys, expected_statuses):
    """Both requests are held inside their transactions at the same time.

    Each TestClient runs its own event loop, so the two requests reach
    PostgreSQL together on separate connections. Blocking inserts into
    usage_events until both wait on a lock forces them to overlap; without the
    subscription row lock, both would have read 999 used and both succeeded.
    """
    raw_key, _, tenant_id = provision_tenant("Overlap")
    add_usage(tenant_id, "api_call", 999)

    def send(key):
        return TestClient(app).post(
            "/generate", headers={**auth(raw_key), "Idempotency-Key": key}, json={"prompt": "Same prompt"}
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        with psycopg.connect(ADMIN_URL) as gate:
            gate.execute("LOCK TABLE usage_events IN EXCLUSIVE MODE")
            futures = [pool.submit(send, key) for key in keys]
            deadline = time.monotonic() + 20
            with psycopg.connect(ADMIN_URL, autocommit=True) as watcher:
                while watcher.execute("SELECT COUNT(DISTINCT pid) FROM pg_locks WHERE NOT granted").fetchone()[0] < 2:
                    assert time.monotonic() < deadline, "the two requests never overlapped"
                    time.sleep(0.02)
        responses = [future.result(timeout=30) for future in futures]

    assert sorted(response.status_code for response in responses) == expected_statuses
    assert event_sums(tenant_id) == (1000, 30)
    # The seeded event plus exactly one api_call and one ai_token event.
    assert event_counts(tenant_id) == (2, 1)
    if keys[0] == keys[1]:
        assert responses[0].json() == responses[1].json()


def test_unexpected_error_returns_500_with_request_id_and_no_internals(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.services import PlanService

    def boom(self):
        raise RuntimeError("secret_db_password=supersecret")

    monkeypatch.setattr(PlanService, "active_plans", boom)
    client_no_raise = TestClient(app, raise_server_exceptions=False)
    response = client_no_raise.get("/plans")
    assert response.status_code == 500
    body = response.json()
    assert body["error"]["code"] == "internal_error"
    assert body["error"]["details"] is None
    assert "supersecret" not in response.text
    assert "RuntimeError" not in response.text
    assert body["request_id"]
    assert response.headers["X-Request-ID"] == body["request_id"]
    uuid.UUID(body["request_id"])


def test_expected_http_errors_preserve_status_and_request_id(client):
    unauthorized = client.get("/usage")
    assert unauthorized.status_code == 401
    assert unauthorized.json()["error"]["code"] == "unauthorized"
    assert unauthorized.headers["X-Request-ID"] == unauthorized.json()["request_id"]

    not_found = client.get("/nonexistent-route")
    assert not_found.status_code == 404
    assert not_found.json()["error"]["code"] == "http_error"
    assert not_found.headers["X-Request-ID"] == not_found.json()["request_id"]


def test_stored_generate_error_request_id_matches_header(client):
    raw_key, _, tenant_id = provision_tenant(
        "Stored 402",
        subscription_status="past_due",
    )
    headers = {**auth(raw_key), "Idempotency-Key": "stored-402-key"}
    first = client.post("/generate", headers=headers, json={"prompt": "Blocked"})
    assert first.status_code == 402
    assert first.json()["error"]["code"] == "payment_required"
    assert first.json()["request_id"] == first.headers["X-Request-ID"]
    uuid.UUID(first.json()["request_id"])
    assert event_counts(tenant_id) == (0, 0)

    replay = client.post("/generate", headers=headers, json={"prompt": "Blocked"})
    assert replay.status_code == 402
    assert replay.json()["error"] == first.json()["error"]
    assert replay.json()["request_id"] == replay.headers["X-Request-ID"]
    first_body = dict(first.json())
    replay_body = dict(replay.json())
    first_body.pop("request_id")
    replay_body.pop("request_id")
    assert replay_body == first_body
    assert event_counts(tenant_id) == (0, 0)


def test_seeded_unknown_ai_token_cost_remains_null(client):
    raw_key, _, tenant_id = provision_tenant("Unknown AI cost")
    add_usage(tenant_id, "api_call", 1)
    add_usage(tenant_id, "ai_token", 30)

    with psycopg.connect(ADMIN_URL) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT usage_type, cost_microusd, pricing_version "
                "FROM usage_events WHERE tenant_id = %s ORDER BY usage_type",
                (tenant_id,),
            )
            rows = {usage_type: (cost, version) for usage_type, cost, version in cur.fetchall()}
    assert rows["api_call"] == (1, PRICING_VERSION)
    assert rows["ai_token"] == (None, None)

    usage = client.get("/usage", headers=auth(raw_key))
    assert usage.status_code == 200
    assert usage.json()["cost"]["total"] is None
