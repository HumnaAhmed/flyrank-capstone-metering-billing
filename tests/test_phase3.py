"""Stripe billing against PostgreSQL, with a mock provider and locally signed events.

Nothing here contacts Stripe or proves that real Stripe Checkout works.
"""

import json
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import psycopg
import pytest
import stripe
from fastapi.testclient import TestClient
from pydantic import SecretStr

import stripe_fixtures as fx
from conftest import ADMIN_URL, APP_URL, admin_database, auth, local_env, provision_tenant

from app.billing import db as billing_database
from app.billing.mock_provider import MockBillingProvider
from app.billing.provider import ProviderError
from app.billing.repository import BillingRepository
from app.billing.stripe_provider import StripeBillingProvider
from app.billing.service import CHECKOUT_LIMIT
from app.billing.webhooks import (
    MAX_FUTURE_SKEW_SECONDS,
    InvalidSignature,
    parse_subscription,
    verify_and_parse,
)
from app.config import settings
from app.main import app, get_billing_provider

BILLING_URL = os.environ.get("METERFLOW_TEST_BILLING_URL") or local_env.get("METERFLOW_TEST_BILLING_URL")
if not BILLING_URL:
    pytest.skip(
        "Set METERFLOW_TEST_BILLING_URL (meterflow_billing) to run Phase 3 tests.",
        allow_module_level=True,
    )
if urlparse(BILLING_URL).path.lstrip("/") != admin_database:
    raise RuntimeError("METERFLOW_TEST_BILLING_URL must name the same _test database.")


def plain(url: str) -> str:
    return url.replace("postgresql+psycopg://", "postgresql://", 1)


def query(sql: str, params: tuple = ()) -> list[tuple]:
    with psycopg.connect(ADMIN_URL) as conn:
        return conn.execute(sql, params).fetchall()


@pytest.fixture(autouse=True)
def billing(monkeypatch):
    with psycopg.connect(ADMIN_URL) as conn:
        conn.execute("TRUNCATE stripe_webhook_events, stripe_checkout_sessions")
    for name, value in {
        "billing_database_url": BILLING_URL,
        "stripe_webhook_secret": SecretStr(fx.WEBHOOK_SECRET),
        "stripe_pro_price_id": fx.PRO_PRICE_ID,
        "stripe_success_url": "http://localhost/success",
        "stripe_cancel_url": "http://localhost/cancel",
    }.items():
        monkeypatch.setattr(settings, name, value)
    provider = MockBillingProvider()
    app.dependency_overrides[get_billing_provider] = lambda: provider
    yield provider
    app.dependency_overrides.pop(get_billing_provider, None)


def checkout(client, key, **body):
    return client.post("/billing/checkout", headers=auth(key), json=body or {"plan_code": "pro"})


def deliver(client, payload, **kwargs):
    body, headers = fx.signed(payload, **kwargs)
    return client.post("/webhooks/stripe", content=body, headers=headers)


def pending(client, name="Tenant"):
    """A Free tenant with an open Checkout Session and not-yet-bound Stripe IDs."""
    key, _, tenant_id = provision_tenant(name)
    response = checkout(client, key)
    assert response.status_code == 200, response.text
    return {
        "key": key,
        "tenant": tenant_id,
        "session": response.json()["checkout_session_id"],
        "customer": fx.new_id("cus"),
        "sub": fx.new_id("sub"),
    }


def complete(t, **kwargs):
    return fx.checkout_completed(t["session"], t["tenant"], t["customer"], t["sub"], **kwargs)


def upgraded(client, name="Tenant"):
    t = pending(client, name)
    assert deliver(client, complete(t)).status_code == 202
    assert state(t) == ("pro", "active")
    return t


def state(t) -> tuple[str, str]:
    """(plan, status) of the tenant's current subscription."""
    rows = query(
        "SELECT p.code, s.status FROM subscriptions s JOIN plans p ON p.id = s.plan_id "
        "WHERE s.tenant_id = %s AND s.ended_at IS NULL",
        (t["tenant"],),
    )
    assert len(rows) == 1
    return rows[0]


def outcome(payload) -> tuple[str, str | None]:
    return query(
        "SELECT status, reason FROM stripe_webhook_events WHERE stripe_event_id = %s",
        (payload["id"],),
    )[0]


def event_rows() -> int:
    return query("SELECT COUNT(*) FROM stripe_webhook_events")[0][0]


def generate(client, key, idempotency_key):
    return client.post(
        "/generate",
        headers={**auth(key), "Idempotency-Key": idempotency_key},
        json={"prompt": "hello"},
    )


# Checkout ---------------------------------------------------------------


def test_checkout_creates_pending_session_without_changing_plan(client):
    t = pending(client)
    assert t["session"].startswith("cs_test_mock_")
    assert state(t) == ("free", "active")
    assert query("SELECT status, price_id, tenant_id FROM stripe_checkout_sessions") == [
        ("open", fx.PRO_PRICE_ID, t["tenant"])
    ]


def test_second_checkout_conflicts_until_the_first_expires(client):
    t = pending(client)
    second = checkout(client, t["key"])
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "checkout_pending"
    with psycopg.connect(ADMIN_URL) as conn:
        conn.execute("UPDATE stripe_checkout_sessions SET expires_at = CURRENT_TIMESTAMP")
    assert checkout(client, t["key"]).status_code == 200


@pytest.mark.parametrize(
    "tenant_args, status, code",
    [
        ({"plan_code": "pro"}, 409, "already_subscribed"),
        ({"subscription_status": "past_due"}, 402, "payment_required"),
        ({"status": "suspended"}, 403, "tenant_suspended"),
    ],
)
def test_checkout_rejects_ineligible_tenants(client, tenant_args, status, code):
    key, _, _ = provision_tenant("Ineligible", **tenant_args)
    response = checkout(client, key)
    assert response.status_code == status
    assert response.json()["error"]["code"] == code
    assert query("SELECT COUNT(*) FROM stripe_checkout_sessions") == [(0,)]


def test_checkout_rejects_bad_requests(client):
    key, _, tenant_id = provision_tenant("Bad request")
    assert client.post("/billing/checkout", json={"plan_code": "pro"}).status_code == 401
    assert checkout(client, key, plan_code="free").status_code == 400
    assert checkout(client, key, plan_code="pro", status="active").status_code == 422
    assert checkout(client, key, plan_code="pro", tenant_id=str(tenant_id)).status_code == 422


def test_provider_failure_returns_503_and_frees_the_slot(client, billing, monkeypatch):
    key, _, _ = provision_tenant("Provider down")

    def fail(**_):
        raise ProviderError("down")

    with monkeypatch.context() as patch:
        patch.setattr(billing, "create_checkout_session", fail)
        assert checkout(client, key).status_code == 503
    assert checkout(client, key).status_code == 200


def test_unconfigured_billing_returns_503_and_metering_still_works(client, monkeypatch):
    monkeypatch.setattr(settings, "billing_database_url", None)
    key, _, _ = provision_tenant("Unconfigured")
    assert checkout(client, key).status_code == 503
    assert generate(client, key, "still-works").status_code == 200


# Signature verification --------------------------------------------------


def test_sdk_verification_api_accepts_its_own_header_and_rejects_tampering():
    body, headers = fx.signed(fx.event("ping", {"id": "obj_1"}))
    header = headers["Stripe-Signature"]
    assert stripe.Webhook.construct_event(body, header, fx.WEBHOOK_SECRET).type == "ping"
    with pytest.raises(stripe.SignatureVerificationError):
        stripe.Webhook.construct_event(body + b" ", header, fx.WEBHOOK_SECRET)


@pytest.mark.parametrize("case", ["missing", "wrong_secret", "altered", "stale", "garbage"])
def test_bad_signatures_are_rejected_and_not_stored(client, case):
    t = pending(client)
    body, headers = fx.signed(complete(t))
    if case == "missing":
        headers = {}
    elif case == "wrong_secret":
        body, headers = fx.signed(complete(t), secret="whsec_wrong")
    elif case == "altered":
        body = body.replace(b'"paid"', b'"unpaid"')
    elif case == "stale":
        body, headers = fx.signed(complete(t), timestamp=int(time.time()) - 301)
    else:
        headers = {"Stripe-Signature": "not-a-signature"}
    response = client.post("/webhooks/stripe", content=body, headers=headers)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_signature"
    assert event_rows() == 0
    assert state(t) == ("free", "active")


@pytest.mark.parametrize("payload", ["not json", "[]", '{"id": "evt_1"}', "live"])
def test_signed_but_unacceptable_events_are_rejected(client, payload):
    if payload == "live":
        live = fx.event("ping", {"id": "obj_1"})
        live["livemode"] = True
        payload = json.dumps(live)
    response = deliver(client, payload)
    assert response.status_code == 400
    assert event_rows() == 0


def test_missing_webhook_secret_fails_closed(client, monkeypatch):
    monkeypatch.setattr(settings, "stripe_webhook_secret", None)
    assert deliver(client, fx.event("ping", {"id": "obj_1"})).status_code == 503
    assert event_rows() == 0


def test_oversized_body_is_rejected(client):
    response = client.post("/webhooks/stripe", content=b"x" * (256 * 1024 + 1))
    assert response.status_code == 413


def test_unhandled_event_type_is_acknowledged_and_ignored(client):
    payload = fx.event("invoice.paid", {"id": "in_test_1"})
    assert deliver(client, payload).status_code == 202
    assert outcome(payload) == ("ignored", "unhandled_type")


# Lifecycle ---------------------------------------------------------------


def test_full_lifecycle_upgrade_past_due_recover_cancel(client):
    now = int(time.time())
    t = upgraded(client)
    usage = client.get("/usage", headers=auth(t["key"])).json()
    assert usage["usage"]["api_calls"]["limit"] == 100000

    past_due = fx.updated(t["sub"], t["customer"], "past_due", created=now + 10)
    assert deliver(client, past_due).status_code == 202
    assert state(t) == ("pro", "past_due")
    assert generate(client, t["key"], "blocked").status_code == 402

    deliver(client, fx.updated(t["sub"], t["customer"], "active", created=now + 20))
    assert state(t) == ("pro", "active")
    assert query(
        "SELECT current_period_start IS NOT NULL FROM subscriptions WHERE stripe_subscription_id = %s",
        (t["sub"],),
    ) == [(True,)]

    deliver(client, fx.deleted(t["sub"], t["customer"], created=now + 30))
    assert state(t) == ("free", "active")
    assert generate(client, t["key"], "after-cancel").status_code == 200
    assert query(
        "SELECT status, ended_at IS NOT NULL FROM subscriptions WHERE stripe_subscription_id = %s",
        (t["sub"],),
    ) == [("canceled", True)]
    # A tenant can buy Pro again.
    assert checkout(client, t["key"]).status_code == 200


@pytest.mark.parametrize("status", ["canceled", "incomplete_expired"])
def test_terminal_update_status_cancels(client, status):
    t = upgraded(client)
    deliver(client, fx.updated(t["sub"], t["customer"], status))
    assert state(t) == ("free", "active")


# Duplicates --------------------------------------------------------------


def test_redelivery_is_deduplicated(client):
    t = pending(client)
    payload = complete(t)
    first, second = deliver(client, payload), deliver(client, payload)
    assert (first.status_code, first.json()["duplicate"]) == (202, False)
    assert (second.status_code, second.json()["duplicate"]) == (200, True)
    assert event_rows() == 1
    assert state(t) == ("pro", "active")


def test_concurrent_duplicates_apply_once(client):
    t = upgraded(client)
    payload = fx.deleted(t["sub"], t["customer"])
    with ThreadPoolExecutor(max_workers=4) as pool:
        codes = sorted(r.status_code for r in pool.map(lambda _: deliver(client, payload), range(4)))
    assert codes == [200, 200, 200, 202]
    assert query("SELECT COUNT(*) FROM subscriptions WHERE tenant_id = %s", (t["tenant"],)) == [(2,)]


def test_second_completion_event_for_same_session_is_ignored(client):
    t = upgraded(client)
    again = complete(t)
    deliver(client, again)
    assert outcome(again) == ("ignored", "already_completed")


# Ordering ----------------------------------------------------------------


def test_stale_update_is_ignored(client):
    now = int(time.time())
    t = upgraded(client)
    deliver(client, fx.updated(t["sub"], t["customer"], "active", created=now + 20))
    stale = fx.updated(t["sub"], t["customer"], "past_due", created=now + 10)
    deliver(client, stale)
    assert outcome(stale) == ("ignored", "stale")
    assert state(t) == ("pro", "active")


def test_incomplete_older_than_payment_is_stale(client):
    now = int(time.time())
    t = pending(client)
    deliver(client, complete(t, created=now))
    stale = fx.updated(t["sub"], t["customer"], "incomplete", created=now - 1)
    deliver(client, stale)
    assert outcome(stale) == ("ignored", "stale")
    assert state(t) == ("pro", "active")


def test_same_second_identical_state_needs_no_reconciliation(client):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, fx.updated(t["sub"], t["customer"], "past_due", created=now))
    same = fx.updated(t["sub"], t["customer"], "past_due", created=now)
    assert deliver(client, same).status_code == 202
    assert outcome(same) == ("ignored", "no_change")


@pytest.mark.parametrize("first, second", [("active", "past_due"), ("past_due", "active")])
def test_same_second_conflict_is_never_guessed(client, billing, first, second):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, fx.updated(t["sub"], t["customer"], first, created=now))
    ambiguous = fx.updated(t["sub"], t["customer"], second, created=now)
    rows = event_rows()

    # Current state unavailable: nothing changes and Stripe is asked to retry.
    assert deliver(client, ambiguous).status_code == 503
    assert state(t) == ("pro", first)
    assert event_rows() == rows

    # Redelivery with the provider's current object decides, whichever it is.
    billing.subscriptions[t["sub"]] = fx.subscription_object(t["sub"], t["customer"], second)
    assert deliver(client, ambiguous).status_code == 202
    assert outcome(ambiguous) == ("applied", "reconciled")
    assert state(t) == ("pro", second)


def test_reconciliation_rejects_another_customers_object(client, billing):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, fx.updated(t["sub"], t["customer"], "active", created=now))
    billing.subscriptions[t["sub"]] = fx.subscription_object(t["sub"], "cus_other", "past_due")
    ambiguous = fx.updated(t["sub"], t["customer"], "past_due", created=now)
    rows = event_rows()
    assert deliver(client, ambiguous).status_code == 503
    assert event_rows() == rows
    assert state(t) == ("pro", "active")


def test_cancellation_applies_even_when_older_and_is_final(client):
    now = int(time.time())
    t = upgraded(client)
    deliver(client, fx.updated(t["sub"], t["customer"], "active", created=now + 30))
    deliver(client, fx.deleted(t["sub"], t["customer"], created=now + 10))
    assert state(t) == ("free", "active")

    late = fx.updated(t["sub"], t["customer"], "active", created=now + 99)
    deliver(client, late)
    assert outcome(late) == ("ignored", "already_canceled")
    deliver(client, complete(t, created=now + 100))
    assert state(t) == ("free", "active")


# Deferred events ---------------------------------------------------------


def test_update_before_checkout_is_deferred_then_replayed(client):
    now = int(time.time())
    t = pending(client)
    early = fx.updated(t["sub"], t["customer"], "past_due", created=now + 5)
    assert deliver(client, early).status_code == 202
    assert outcome(early) == ("deferred", "not_bound")
    assert state(t) == ("free", "active")

    deliver(client, complete(t, created=now))
    assert outcome(early) == ("applied", None)
    assert state(t) == ("pro", "past_due")


def test_delete_before_checkout_ends_on_free(client):
    t = pending(client)
    early = fx.deleted(t["sub"], t["customer"])
    deliver(client, early)
    deliver(client, complete(t))
    assert outcome(early) == ("applied", None)
    assert state(t) == ("free", "active")


def test_deferred_update_from_another_customer_is_not_replayed(client):
    t = pending(client)
    early = fx.updated(t["sub"], "cus_other", "past_due")
    deliver(client, early)
    deliver(client, complete(t))
    assert outcome(early) == ("ignored", "customer_mismatch")
    assert state(t) == ("pro", "active")


def test_deferred_cancel_with_other_price_withholds_pro(client):
    t = pending(client)
    early = fx.deleted(t["sub"], t["customer"], price_id="price_other")
    deliver(client, early)
    completion = complete(t)
    deliver(client, completion)
    assert outcome(completion) == ("ignored", "conflicting_cancel")
    assert outcome(early) == ("deferred", "not_bound")
    assert state(t) == ("free", "active")


def test_metadata_alone_never_binds_a_tenant(client):
    t = pending(client)
    forged = fx.updated(t["sub"], t["customer"], metadata={"tenant_id": str(t["tenant"])})
    deliver(client, forged)
    assert outcome(forged) == ("deferred", "not_bound")
    assert state(t) == ("free", "active")


def test_completion_racing_an_early_update_loses_neither(client):
    for attempt in range(5):
        t = pending(client, f"Race {attempt}")
        early = fx.updated(t["sub"], t["customer"], "past_due", created=int(time.time()) + 5)
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda p: deliver(client, p), [complete(t), early]))
        assert state(t) == ("pro", "past_due")
        assert outcome(early)[0] == "applied"


# Binding -----------------------------------------------------------------


@pytest.mark.parametrize(
    "case, reason",
    [
        ("unknown_session", "unknown_session"),
        ("tenant", "tenant_mismatch"),
        ("unpaid", "unpaid"),
        ("price", "price_mismatch"),
    ],
)
def test_untrusted_completions_grant_nothing(client, monkeypatch, case, reason):
    t = pending(client)
    payload = complete(t, payment_status="unpaid" if case == "unpaid" else "paid")
    if case == "unknown_session":
        payload["data"]["object"]["id"] = "cs_test_unknown"
    if case == "tenant":
        payload["data"]["object"]["client_reference_id"] = str(uuid.uuid4())
    if case == "price":
        monkeypatch.setattr(settings, "stripe_pro_price_id", "price_reconfigured")
    assert deliver(client, payload).status_code == 202
    assert outcome(payload) == ("ignored", reason)
    assert state(t) == ("free", "active")


@pytest.mark.parametrize("price_id", [fx.PRO_PRICE_ID, "price_other"])
def test_bound_updates_must_match_customer(client, price_id):
    t = upgraded(client)
    payload = fx.updated(t["sub"], "cus_other", "past_due", price_id=price_id)
    deliver(client, payload)
    assert outcome(payload) == ("ignored", "customer_mismatch")
    assert state(t) == ("pro", "active")
    assert price_supported(t)


def test_reused_stripe_ids_cannot_bind_a_second_tenant(client):
    a, b = upgraded(client, "A"), pending(client, "B")
    b["customer"], b["sub"] = a["customer"], a["sub"]
    payload = complete(b)
    deliver(client, payload)
    assert outcome(payload) == ("ignored", "stripe_id_in_use")
    assert state(b) == ("free", "active")


def test_events_for_one_tenant_leave_the_other_unchanged(client):
    a, b = upgraded(client, "A"), upgraded(client, "B")
    deliver(client, fx.deleted(a["sub"], a["customer"]))
    assert state(a) == ("free", "active")
    assert state(b) == ("pro", "active")


# Atomicity and concurrency -----------------------------------------------


def test_failure_mid_sync_rolls_back_and_redelivery_succeeds(monkeypatch):
    client = TestClient(app, raise_server_exceptions=False)
    t = upgraded(client)
    payload = fx.deleted(t["sub"], t["customer"])
    rows = event_rows()

    def boom(self, subscription):
        raise RuntimeError("insert failed")

    with monkeypatch.context() as patch:
        patch.setattr(BillingRepository, "add_subscription", boom)
        assert deliver(client, payload).status_code == 500
    assert state(t) == ("pro", "active")
    assert event_rows() == rows
    assert deliver(client, payload).status_code == 202
    assert state(t) == ("free", "active")


def test_generate_waiting_on_a_cancelled_row_uses_the_replacement(client):
    t = upgraded(client)
    result = {}
    with psycopg.connect(ADMIN_URL) as conn:
        # Hold the row the way a cancellation does, then commit while /generate waits.
        conn.execute(
            "UPDATE subscriptions SET status = 'canceled', ended_at = CURRENT_TIMESTAMP "
            "WHERE tenant_id = %s AND ended_at IS NULL",
            (t["tenant"],),
        )
        conn.execute(
            "INSERT INTO subscriptions (id, tenant_id, plan_id, status, created_at, updated_at) "
            "SELECT %s, %s, id, 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP "
            "FROM plans WHERE code = 'free'",
            (uuid.uuid4(), t["tenant"]),
        )
        thread = threading.Thread(
            target=lambda: result.update(response=generate(client, t["key"], "during-cancel"))
        )
        thread.start()
        deadline = time.time() + 10
        while time.time() < deadline:
            if query("SELECT COUNT(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND datname = current_database()")[0][0]:
                break
            time.sleep(0.05)
        else:
            pytest.fail("/generate never waited on the subscription lock")
        conn.commit()
        thread.join(10)
    assert result["response"].status_code == 200


# Database roles ----------------------------------------------------------


def denied(url: str, sql: str) -> None:
    with psycopg.connect(plain(url)) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE subscriptions SET status = 'active'",
        "UPDATE subscriptions SET plan_id = plan_id",
        "UPDATE subscriptions SET price_supported = TRUE",
        "INSERT INTO subscriptions (id) VALUES (gen_random_uuid())",
        "DELETE FROM subscriptions",
        "SELECT * FROM stripe_checkout_sessions",
        "SELECT * FROM stripe_webhook_events",
        "INSERT INTO stripe_webhook_events (id) VALUES (gen_random_uuid())",
        "SET ROLE meterflow_billing",
    ],
)
def test_app_role_gains_no_billing_power(sql):
    denied(APP_URL, sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM usage_events",
        "SELECT * FROM metering_requests",
        "SELECT * FROM tenant_api_keys",
        "SELECT * FROM tenants",
        "SELECT * FROM meterflow_tenant_contexts",
        "DELETE FROM subscriptions",
        "UPDATE subscriptions SET tenant_id = tenant_id",
        "UPDATE plans SET monthly_api_call_limit = 1",
        "DELETE FROM stripe_webhook_events",
        "SELECT resolve_meterflow_api_key(repeat('a', 64)::char(64))",
        "SET ROLE meterflow_app",
    ],
)
def test_billing_role_is_limited_to_billing(sql):
    denied(BILLING_URL, sql)


def test_role_attributes_and_rls():
    assert query(
        "SELECT rolname, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb, rolreplication "
        "FROM pg_roles WHERE rolname IN ('meterflow_app', 'meterflow_billing') ORDER BY rolname"
    ) == [
        ("meterflow_app", False, False, False, False, False),
        ("meterflow_billing", False, False, False, False, False),
    ]
    assert query(
        "SELECT COUNT(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.member "
        "WHERE r.rolname IN ('meterflow_app', 'meterflow_billing')"
    ) == [(0,)]
    assert query(
        "SELECT bool_and(relrowsecurity) FROM pg_class "
        "WHERE relname IN ('subscriptions', 'stripe_checkout_sessions', 'stripe_webhook_events')"
    ) == [(True,)]
    with psycopg.connect(plain(BILLING_URL)) as conn:
        assert conn.execute("SELECT current_user").fetchone() == ("meterflow_billing",)


def test_billing_connection_refuses_other_roles(monkeypatch):
    monkeypatch.setattr(settings, "billing_database_url", APP_URL)
    with pytest.raises(RuntimeError, match="must connect as meterflow_billing"):
        with billing_database.billing_db() as db:
            db.connection()


def test_only_the_billing_service_imports_the_billing_connection():
    root = Path(__file__).parents[1] / "app"
    importers = {
        path.relative_to(root).as_posix()
        for path in root.rglob("*.py")
        if re.search(r"app\.billing\.db|billing_db\b", path.read_text(encoding="utf-8"))
    }
    assert importers == {"billing/db.py", "billing/service.py"}


# SDK adapter -------------------------------------------------------------


class RecordingHTTPClient(stripe.HTTPClient):
    """Replaces the network, so the SDK's real request encoding is exercised."""

    name = "recording"

    def __init__(self, status: int, body: dict):
        super().__init__()
        self.status, self.body, self.calls = status, body, []

    def request(self, method, url, headers, post_data=None):
        self.calls.append((method, url, headers, post_data))
        return json.dumps(self.body), self.status, {}

    def close(self):
        pass


def adapter(status: int, body: dict):
    http = RecordingHTTPClient(status, body)
    return StripeBillingProvider("sk_test_" + "0" * 24, http_client=http), http


def create_with(provider):
    return provider.create_checkout_session(
        reference_id="ref-1",
        tenant_id="tenant-1",
        price_id=fx.PRO_PRICE_ID,
        success_url="http://localhost/success",
        cancel_url="http://localhost/cancel",
    )


def test_adapter_sends_expected_checkout_request():
    provider, http = adapter(
        200,
        {
            "id": "cs_test_1",
            "object": "checkout.session",
            "livemode": False,
            "url": "https://checkout.stripe.com/c/pay/cs_test_1",
            "expires_at": 1_800_000_000,
        },
    )
    assert create_with(provider).id == "cs_test_1"
    method, url, headers, post_data = http.calls[0]
    assert (method, urlparse(url).path) == ("post", "/v1/checkout/sessions")
    assert headers["Idempotency-Key"] == "meterflow-checkout-ref-1"
    sent = parse_qs(post_data)
    assert sent["mode"] == ["subscription"]
    assert sent["line_items[0][price]"] == [fx.PRO_PRICE_ID]
    assert sent["client_reference_id"] == ["tenant-1"]


def test_adapter_retrieves_subscription_as_plain_data():
    provider, _ = adapter(200, fx.subscription_object("sub_test_1", "cus_test_1", "past_due"))
    parsed = parse_subscription(provider.retrieve_subscription("sub_test_1"))
    assert (parsed["status"], parsed["price_id"]) == ("past_due", fx.PRO_PRICE_ID)


def test_adapter_translates_errors_and_refuses_live_keys():
    provider, _ = adapter(400, {"error": {"type": "invalid_request_error", "message": "no"}})
    with pytest.raises(ProviderError):
        create_with(provider)
    with pytest.raises(ProviderError):
        provider.retrieve_subscription("sub_test_1")
    with pytest.raises(ValueError):
        StripeBillingProvider("sk_live_" + "0" * 24)


# Unsupported prices ------------------------------------------------------


def price_supported(t) -> bool:
    return query(
        "SELECT price_supported FROM subscriptions WHERE tenant_id = %s AND ended_at IS NULL",
        (t["tenant"],),
    )[0][0]


def priced(t, items: str, status: str = "active", created: int | None = None) -> dict:
    """An update whose items are Pro, another price, or missing/unusable."""
    payload = fx.updated(t["sub"], t["customer"], status, created=created)
    subscription = payload["data"]["object"]
    data = subscription["items"]["data"]
    if items == "other":
        data[0]["price"]["id"] = "price_other"
    elif items == "no_price":
        del data[0]["price"]
    elif items == "null_price_id":
        data[0]["price"]["id"] = None
    elif items == "no_items":
        del subscription["items"]
    elif items == "two_items":
        data.append(dict(data[0]))
    else:
        assert items == "pro"
    return payload


def assert_blocked(client, t, idempotency_key: str) -> None:
    assert generate(client, t["key"], idempotency_key).status_code == 402
    usage = client.get("/usage", headers=auth(t["key"]))
    assert usage.status_code == 402
    assert usage.json()["error"]["code"] == "payment_required"


def assert_allowed(client, t, idempotency_key: str) -> None:
    assert generate(client, t["key"], idempotency_key).status_code == 200
    usage = client.get("/usage", headers=auth(t["key"]))
    assert usage.status_code == 200
    assert usage.json()["usage"]["api_calls"]["limit"] == 100000


@pytest.mark.parametrize("items", ["other", "no_price", "null_price_id", "no_items", "two_items"])
def test_unsupported_price_blocks_access_and_keeps_stripe_status(client, items):
    t = upgraded(client)
    assert_allowed(client, t, "before")
    payload = priced(t, items)
    assert deliver(client, payload).status_code == 202
    assert outcome(payload) == ("applied", "unsupported_price")
    assert state(t) == ("pro", "active")  # neither downgraded to Free nor relabelled
    assert not price_supported(t)
    assert_blocked(client, t, "after")
    assert checkout(client, t["key"]).status_code == 409


def test_unsupported_price_records_the_real_status(client):
    t = upgraded(client)
    deliver(client, priced(t, "other", "past_due"))
    assert state(t) == ("pro", "past_due")
    assert_blocked(client, t, "blocked")


def test_restoring_pro_price_restores_access(client):
    now = int(time.time())
    t = upgraded(client)
    deliver(client, priced(t, "other", created=now + 10))
    assert_blocked(client, t, "while-blocked")
    deliver(client, priced(t, "pro", created=now + 20))
    assert price_supported(t)
    assert_allowed(client, t, "restored")
    # The saved 402 is still replayed for its own idempotency key.
    assert generate(client, t["key"], "while-blocked").status_code == 402


def test_restored_price_does_not_override_a_non_usable_status(client):
    now = int(time.time())
    t = upgraded(client)
    deliver(client, priced(t, "other", created=now + 10))
    deliver(client, priced(t, "pro", "past_due", created=now + 20))
    assert price_supported(t)
    assert generate(client, t["key"], "past-due").status_code == 402


def test_stale_pro_update_cannot_lift_a_price_block(client):
    now = int(time.time())
    t = upgraded(client)
    deliver(client, priced(t, "other", created=now + 20))
    stale = priced(t, "pro", created=now + 10)
    deliver(client, stale)
    assert outcome(stale) == ("ignored", "stale")
    assert_blocked(client, t, "still-blocked")


@pytest.mark.parametrize("offset", [-10, 100])
def test_no_price_event_reactivates_a_canceled_subscription(client, offset):
    now = int(time.time())
    t = upgraded(client)
    deliver(client, priced(t, "other", created=now + 10))
    deliver(client, fx.deleted(t["sub"], t["customer"], created=now + 20, price_id="price_other"))
    assert state(t) == ("free", "active")
    for items in ("pro", "other"):
        late = priced(t, items, created=now + 20 + offset)
        deliver(client, late)
        assert outcome(late) == ("ignored", "already_canceled")
        assert state(t) == ("free", "active")
    assert price_supported(t)
    assert query(
        "SELECT status, ended_at IS NOT NULL FROM subscriptions WHERE stripe_subscription_id = %s",
        (t["sub"],),
    ) == [("canceled", True)]


def test_deferred_unsupported_price_blocks_on_replay(client):
    t = pending(client)
    early = priced(t, "other", "past_due")
    deliver(client, early)
    deliver(client, complete(t))
    assert outcome(early) == ("applied", "unsupported_price")
    assert state(t) == ("pro", "past_due")
    assert_blocked(client, t, "blocked")


@pytest.mark.parametrize("status", ["active", "past_due"])
def test_same_second_unsupported_price_blocks_without_provider(client, status):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, priced(t, "pro", created=now))
    payload = priced(t, "other", status, created=now)
    assert deliver(client, payload).status_code == 202
    assert outcome(payload) == ("applied", "blocked_unordered")
    assert state(t) == ("pro", "active")  # status is not guessed
    assert_blocked(client, t, "blocked")


def test_same_second_restore_is_not_guessed(client, billing):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, priced(t, "other", created=now))
    restore = priced(t, "pro", created=now)
    assert deliver(client, restore).status_code == 503
    assert not price_supported(t)
    billing.subscriptions[t["sub"]] = priced(t, "pro")["data"]["object"]
    assert deliver(client, restore).status_code == 202
    assert_allowed(client, t, "restored")


def test_reconciled_unsupported_price_blocks(client, billing):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, priced(t, "pro", created=now))
    billing.subscriptions[t["sub"]] = priced(t, "other")["data"]["object"]
    payload = priced(t, "pro", "past_due", created=now)
    deliver(client, payload)
    assert outcome(payload) == ("applied", "reconciled")
    assert_blocked(client, t, "blocked")


def test_unsupported_price_with_unknown_status_stays_blocked_against_older_events(client):
    now = int(time.time())
    t = upgraded(client)
    deliver(client, priced(t, "other", "some_future_status", created=now + 20))
    assert state(t) == ("pro", "active")  # the unknown status is not stored
    deliver(client, priced(t, "pro", created=now + 10))
    assert not price_supported(t)
    assert_blocked(client, t, "still-blocked")


def test_reconciled_unsupported_price_with_unknown_status_blocks(client, billing):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, priced(t, "pro", created=now))
    billing.subscriptions[t["sub"]] = priced(t, "other", "some_future_status")["data"]["object"]
    deliver(client, priced(t, "pro", "past_due", created=now))
    assert_blocked(client, t, "blocked")


# Future timestamps -------------------------------------------------------


def test_small_clock_skew_is_accepted(client):
    t = pending(client)
    response = deliver(client, complete(t), timestamp=int(time.time()) + 30)
    assert response.status_code == 202
    assert state(t) == ("pro", "active")


@pytest.mark.parametrize("offset", [120, 3600, 10**9])
def test_future_timestamps_are_rejected_and_not_stored(client, offset):
    t = pending(client)
    response = deliver(client, complete(t), timestamp=int(time.time()) + offset)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "invalid_signature"
    assert event_rows() == 0
    assert state(t) == ("free", "active")


def test_future_skew_boundary_is_exact():
    payload = fx.event("ping", {"id": "obj_1"})
    stamp = int(time.time())
    body, headers = fx.signed(payload, timestamp=stamp)
    header = headers["Stripe-Signature"]
    verify_and_parse(body, header, fx.WEBHOOK_SECRET, now=stamp - MAX_FUTURE_SKEW_SECONDS)
    with pytest.raises(InvalidSignature):
        verify_and_parse(body, header, fx.WEBHOOK_SECRET, now=stamp - MAX_FUTURE_SKEW_SECONDS - 1)


def test_future_check_never_replaces_sdk_verification():
    body, headers = fx.signed(fx.event("ping", {"id": "obj_1"}), secret="whsec_wrong")
    with pytest.raises(InvalidSignature):
        verify_and_parse(body, headers["Stripe-Signature"], fx.WEBHOOK_SECRET)


# Untrusted current-state lookups -----------------------------------------

UNTRUSTED = ["wrong_customer", "wrong_subscription", "missing_status", "bad_items", "not_an_object"]


def untrusted(t, kind):
    """A lookup result that claims the Pro price but cannot be trusted."""
    obj = priced(t, "pro")["data"]["object"]
    if kind == "wrong_customer":
        obj["customer"] = "cus_other"
    elif kind == "wrong_subscription":
        obj["id"] = "sub_other"
    elif kind == "missing_status":
        del obj["status"]
    elif kind == "bad_items":
        obj["items"] = "not-a-list"
    else:
        return None
    return obj


@pytest.mark.parametrize("kind", UNTRUSTED)
def test_untrusted_lookup_never_lifts_an_unsupported_price_block(client, billing, kind):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, priced(t, "other", created=now))
    billing.subscriptions[t["sub"]] = untrusted(t, kind)
    restore = priced(t, "pro", created=now)
    rows = event_rows()
    assert deliver(client, restore).status_code == 503  # retryable
    assert event_rows() == rows
    assert not price_supported(t)
    assert_blocked(client, t, "blocked")


@pytest.mark.parametrize("kind", UNTRUSTED)
def test_untrusted_lookup_cannot_stop_a_restriction(client, billing, kind):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, priced(t, "pro", created=now))
    billing.subscriptions[t["sub"]] = untrusted(t, kind)
    block = priced(t, "other", "past_due", created=now)
    assert deliver(client, block).status_code == 202
    assert outcome(block) == ("applied", "blocked_unordered")
    assert state(t) == ("pro", "active")  # the status is not guessed
    assert_blocked(client, t, "blocked")


@pytest.mark.parametrize("kind", UNTRUSTED)
def test_untrusted_lookup_never_changes_a_supported_subscription(client, billing, kind):
    now = int(time.time()) + 10
    t = upgraded(client)
    deliver(client, priced(t, "pro", created=now))
    billing.subscriptions[t["sub"]] = untrusted(t, kind)
    assert deliver(client, priced(t, "pro", "past_due", created=now)).status_code == 503
    assert state(t) == ("pro", "active")


def test_adapter_refuses_a_live_mode_subscription():
    live = fx.subscription_object("sub_test_1", "cus_test_1")
    live["livemode"] = True
    provider, _ = adapter(200, live)
    with pytest.raises(ProviderError):
        provider.retrieve_subscription("sub_test_1")


# Checkout rate limit -----------------------------------------------------


def free_checkout_slot() -> None:
    with psycopg.connect(ADMIN_URL) as conn:
        conn.execute("UPDATE stripe_checkout_sessions SET status = 'expired' WHERE status = 'open'")


def test_checkout_is_rate_limited_per_tenant(client):
    key, _, _ = provision_tenant("Limited")
    other, _, _ = provision_tenant("Unaffected")
    for _ in range(CHECKOUT_LIMIT):
        assert checkout(client, key).status_code == 200
        free_checkout_slot()
    limited = checkout(client, key)
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == "rate_limited"
    assert limited.json()["error"]["details"]["limit"] == CHECKOUT_LIMIT
    assert query("SELECT COUNT(*) FROM stripe_checkout_sessions")[0][0] == CHECKOUT_LIMIT
    assert checkout(client, other).status_code == 200

    with psycopg.connect(ADMIN_URL) as conn:
        conn.execute("UPDATE stripe_checkout_sessions SET created_at = created_at - interval '2 hours'")
    assert checkout(client, key).status_code == 200


def test_failed_provider_calls_count_toward_the_limit(client, billing, monkeypatch):
    key, _, _ = provision_tenant("Failing")

    def fail(**_):
        raise ProviderError("down")

    monkeypatch.setattr(billing, "create_checkout_session", fail)
    for _ in range(CHECKOUT_LIMIT):
        assert checkout(client, key).status_code == 503
    assert checkout(client, key).status_code == 429


def test_webhook_delivery_is_not_rate_limited(client):
    for _ in range(CHECKOUT_LIMIT * 4):
        payload = fx.event("invoice.paid", {"id": "in_test_1"})
        assert deliver(client, payload).status_code == 202
