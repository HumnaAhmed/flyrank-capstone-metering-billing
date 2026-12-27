"""Validly signed but unacceptable webhooks get a 400 and leave nothing behind.

Events are signed locally; nothing here contacts Stripe.
"""

import json
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import DataError, OperationalError

import stripe_fixtures as fx
from app.billing import webhooks
from app.billing.repository import BillingRepository
from app.main import app
from test_phase3 import (  # noqa: F401  (billing is an autouse fixture)
    billing,
    complete,
    deliver,
    event_rows,
    outcome,
    pending,
    query,
    state,
    upgraded,
)

LIMIT = 256 * 1024
# Levels of objects/arrays, counting the event object itself.
DEPTH = 100

UNSTORABLE = {"nul": "a\x00b", "high_surrogate": "a\ud800", "low_surrogate": "\udc00a"}
UNACCEPTABLE = {**UNSTORABLE, "too_long": "x" * 256, "empty": "", "number": 5, "list": ["a"]}


@pytest.fixture
def client():
    with TestClient(app, raise_server_exceptions=False) as test_client:
        yield test_client


def snapshot() -> list:
    return [
        query(f"SELECT * FROM {table} ORDER BY id")
        for table in (
            "stripe_webhook_events",
            "stripe_checkout_sessions",
            "subscriptions",
            "usage_events",
            "metering_requests",
        )
    ]


def assert_rejected(client, payload, code="malformed_event"):
    before = snapshot()
    response = deliver(client, payload)
    assert response.status_code == 400, response.text
    body = response.json()
    assert set(body) == {"error", "request_id"}
    assert body["request_id"] == response.headers["X-Request-ID"]
    assert body["error"]["code"] == code
    assert body["error"]["details"] is None
    assert snapshot() == before


def replace(payload: dict, path: str, value) -> dict:
    changed = json.loads(json.dumps(payload))
    *parents, last = path.split(".")
    node = changed
    for part in parents:
        node = node[int(part) if part.isdigit() else part]
    node[last] = value
    return changed


# Database-bound fields ---------------------------------------------------

CHECKOUT_FIELDS = [
    "id",
    "type",
    "data.object.id",
    "data.object.mode",
    "data.object.payment_status",
    "data.object.customer",
    "data.object.subscription",
    "data.object.client_reference_id",
]
SUBSCRIPTION_FIELDS = [
    "id",
    "type",
    "data.object.id",
    "data.object.customer",
    "data.object.status",
    "data.object.items.data.0.price.id",
]


@pytest.mark.parametrize("kind", UNACCEPTABLE)
@pytest.mark.parametrize("path", CHECKOUT_FIELDS)
def test_unacceptable_checkout_field(client, path, kind):
    t = pending(client)
    good = complete(t)
    assert_rejected(client, replace(good, path, UNACCEPTABLE[kind]))
    # The corrected event, with the same event ID, is still processed.
    assert deliver(client, good).status_code == 202
    assert state(t) == ("pro", "active")


@pytest.mark.parametrize("kind", UNACCEPTABLE)
@pytest.mark.parametrize("path", SUBSCRIPTION_FIELDS)
def test_unacceptable_subscription_field(client, path, kind):
    t = upgraded(client)
    good = fx.updated(t["sub"], t["customer"], "past_due")
    assert_rejected(client, replace(good, path, UNACCEPTABLE[kind]))
    assert deliver(client, good).status_code == 202
    assert state(t) == ("pro", "past_due")


@pytest.mark.parametrize("path", ["id", "type", "data.object.id"])
@pytest.mark.parametrize("kind", UNSTORABLE)
def test_unacceptable_field_on_an_unhandled_type(client, path, kind):
    payload = fx.event("invoice.paid", {"id": "in_test_1"})
    assert_rejected(client, replace(payload, path, UNSTORABLE[kind]))


def test_event_type_is_limited_to_its_column(client):
    limit = query(
        "SELECT character_maximum_length FROM information_schema.columns "
        "WHERE table_name = 'stripe_webhook_events' AND column_name = 'event_type'"
    )[0][0]
    assert limit == 120
    assert_rejected(client, fx.event("t" * (limit + 1), {"id": "obj_1"}))
    payload = fx.event("t" * limit, {"id": "obj_1"})
    assert deliver(client, payload).status_code == 202
    assert outcome(payload) == ("ignored", "unhandled_type")


def test_identifiers_at_the_limit_and_ordinary_unicode_are_accepted(client):
    t = pending(client)
    t["customer"] = "c" * 255
    t["sub"] = "sub_é_测试_😀"
    payload = {**complete(t), "id": "e" * 255}
    assert deliver(client, payload).status_code == 202
    assert state(t) == ("pro", "active")


def test_unstorable_text_in_a_field_that_is_not_kept_is_accepted(client):
    payload = fx.event("invoice.paid", {"id": "in_test_1", "memo": "a\x00b\ud800"})
    assert deliver(client, payload).status_code == 202


# Billing periods ---------------------------------------------------------

OUT_OF_RANGE = [(1, 10**20), (-(10**20), 2), (10**18, 10**18 + 1)]


def with_period(payload: dict, start: int, end: int) -> dict:
    item = payload["data"]["object"]["items"]["data"][0]
    item["current_period_start"], item["current_period_end"] = start, end
    return payload


@pytest.mark.parametrize("start, end", OUT_OF_RANGE)
def test_unrepresentable_period_is_ignored_like_any_unusable_period(client, start, end):
    t = upgraded(client)
    payload = with_period(fx.updated(t["sub"], t["customer"], "past_due"), start, end)
    assert deliver(client, payload).status_code == 202
    assert state(t) == ("pro", "past_due")
    assert query(
        "SELECT current_period_start FROM subscriptions WHERE stripe_subscription_id = %s",
        (t["sub"],),
    ) == [(None,)]


def test_deferred_unrepresentable_period_does_not_block_checkout(client):
    t = pending(client)
    early = with_period(fx.updated(t["sub"], t["customer"]), 1, 10**20)
    assert deliver(client, early).status_code == 202
    assert deliver(client, complete(t)).status_code == 202
    assert state(t) == ("pro", "active")


# A stored period survives an update whose period is unusable.

PERIOD = (1_790_000_000, 1_792_592_000)
NEXT_PERIOD = (1_792_592_000, 1_795_184_000)
ABSENT = object()

UNUSABLE_PERIODS = {
    "both_missing": (ABSENT, ABSENT),
    "start_missing": (ABSENT, NEXT_PERIOD[1]),
    "end_missing": (NEXT_PERIOD[0], ABSENT),
    "both_null": (None, None),
    "end_null": (NEXT_PERIOD[0], None),
    "strings": tuple(map(str, NEXT_PERIOD)),
    "floats": tuple(map(float, NEXT_PERIOD)),
    "end_out_of_range": (NEXT_PERIOD[0], 10**20),
    "start_out_of_range": (-(10**20), NEXT_PERIOD[1]),
    "end_before_start": (NEXT_PERIOD[1], NEXT_PERIOD[0]),
}


def set_period(payload: dict, period: tuple) -> dict:
    item = payload["data"]["object"]["items"]["data"][0]
    for name, value in zip(("current_period_start", "current_period_end"), period):
        if value is ABSENT:
            del item[name]
        else:
            item[name] = value
    return payload


def update_at(t, offset: int, status: str, period: tuple) -> dict:
    """An update `offset` seconds after the test's first one, so ordering is exact.

    The base time is read once per test: reading the clock on every call let a
    second tick over between two calls and give different offsets the same time.
    """
    created = t.setdefault("base_time", int(time.time())) + offset
    return set_period(fx.updated(t["sub"], t["customer"], status, created=created), period)


def subscriptions(t) -> list[dict]:
    """Every row the tenant has, the current one last."""
    columns = (
        "id", "plan", "status", "price_supported", "start", "end", "customer", "sub", "ended_at",
    )
    rows = query(
        "SELECT s.id, p.code, s.status, s.price_supported, "
        "extract(epoch FROM s.current_period_start)::bigint, "
        "extract(epoch FROM s.current_period_end)::bigint, "
        "s.stripe_customer_id, s.stripe_subscription_id, s.ended_at "
        "FROM subscriptions s JOIN plans p ON p.id = s.plan_id WHERE s.tenant_id = %s "
        "ORDER BY s.ended_at NULLS LAST",
        (t["tenant"],),
    )
    return [dict(zip(columns, row)) for row in rows]


def unfinished_events() -> int:
    return query(
        "SELECT COUNT(*) FROM stripe_webhook_events WHERE status = 'received' OR processed_at IS NULL"
    )[0][0]


def with_stored_period(client) -> dict:
    t = upgraded(client)
    assert deliver(client, update_at(t, 1, "active", PERIOD)).status_code == 202
    (row,) = subscriptions(t)
    assert (row["start"], row["end"]) == PERIOD
    return t


@pytest.mark.parametrize("status", ["active", "past_due"])
@pytest.mark.parametrize("kind", UNUSABLE_PERIODS)
def test_unusable_period_keeps_the_stored_one(client, kind, status):
    t = with_stored_period(client)
    (before,) = subscriptions(t)
    events = event_rows()

    payload = update_at(t, 2, status, UNUSABLE_PERIODS[kind])
    assert deliver(client, payload).status_code == 202
    # Only the status follows the event; no other column or row changes.
    assert subscriptions(t) == [{**before, "status": status}]
    assert outcome(payload) == ("applied", None)
    assert (event_rows(), unfinished_events()) == (events + 1, 0)

    # A later valid update corrects the period.
    assert deliver(client, update_at(t, 3, "active", NEXT_PERIOD)).status_code == 202
    (after,) = subscriptions(t)
    assert (after["start"], after["end"]) == NEXT_PERIOD
    assert after == {**before, "start": NEXT_PERIOD[0], "end": NEXT_PERIOD[1]}


@pytest.mark.parametrize("status", ["past_due", "active"])
def test_unusable_period_leaves_status_to_the_usual_rules(client, status):
    t = with_stored_period(client)
    assert deliver(client, update_at(t, 3, "past_due", (None, None))).status_code == 202
    (before,) = subscriptions(t)

    # An older event is stale even though its period is valid.
    older = update_at(t, 2, status, NEXT_PERIOD)
    assert deliver(client, older).status_code == 202
    assert outcome(older) == ("ignored", "stale")
    assert subscriptions(t) == [before]


@pytest.mark.parametrize("kind", UNUSABLE_PERIODS)
def test_unusable_period_cannot_reactivate_a_canceled_subscription(client, kind):
    t = with_stored_period(client)
    assert deliver(client, fx.deleted(t["sub"], t["customer"])).status_code == 202
    canceled, free = subscriptions(t)
    assert (canceled["status"], canceled["start"], canceled["end"]) == ("canceled", *PERIOD)
    assert (free["plan"], free["start"], free["sub"]) == ("free", None, None)

    late = update_at(t, 5, "active", UNUSABLE_PERIODS[kind])
    assert deliver(client, late).status_code == 202
    assert outcome(late) == ("ignored", "already_canceled")
    assert subscriptions(t) == [canceled, free]
    assert unfinished_events() == 0


def test_failure_during_an_unusable_period_update_changes_nothing(client, monkeypatch):
    t = with_stored_period(client)
    before = snapshot()
    payload = update_at(t, 2, "past_due", (None, 10**20))

    def fail(*args, **kwargs):
        raise RuntimeError("after the subscription was updated")

    with monkeypatch.context() as patch:
        patch.setattr(BillingRepository, "finish_event", fail)
        assert deliver(client, payload).status_code == 500
    assert snapshot() == before

    assert deliver(client, payload).status_code == 202
    (row,) = subscriptions(t)
    assert (row["status"], row["start"], row["end"]) == ("past_due", *PERIOD)


# Parsing -----------------------------------------------------------------


def raw_event(extra: str) -> str:
    """A valid unhandled event with one more member written as raw JSON."""
    return json.dumps(fx.event("invoice.paid", {"id": "in_test_1"}))[:-1] + ',"x":' + extra + "}"


def nested(levels: int, opening: str = "[", closing: str = "]") -> str:
    """An event whose deepest container is at `levels`."""
    inner = levels - 1
    innermost = "1" if opening != "[" else ""
    return raw_event(opening * inner + innermost + closing * inner)


DEEP = {
    "just_over": nested(DEPTH + 1),
    "objects": nested(1000, '{"a":', "}"),
    "arrays": nested(3000),
    "extreme_arrays": nested(100_000),
    "extreme_objects": nested(40_000, '{"a":', "}"),
}


@pytest.mark.parametrize("case", DEEP)
def test_excessive_nesting(client, case):
    assert len(DEEP[case]) <= LIMIT
    assert_rejected(client, DEEP[case])


@pytest.mark.parametrize("levels", [10, DEPTH])
def test_nesting_up_to_the_limit_is_accepted(client, levels):
    assert deliver(client, nested(levels)).status_code == 202


@pytest.mark.parametrize(
    "body",
    ["{", "", "[1]", '"a"', "null", '{"id":1}', raw_event("1") + "x", "\ufeff" + raw_event("1")],
)
def test_malformed_json(client, body):
    assert_rejected(client, body)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_non_standard_constants(client, constant):
    # Harmless in a field that is never read; refused where a value is needed.
    payload = fx.event("invoice.paid", {"id": "in_test_1"})
    body = json.dumps({**payload, "created": "?"}).replace('"?"', constant)
    assert_rejected(client, body)
    assert deliver(client, raw_event(constant)).status_code == 202


def test_thin_events_are_still_refused(client):
    payload = fx.event("invoice.paid", {"id": "in_test_1"})
    assert_rejected(client, {**payload, "object": "v2.core.event"})


# Signature and size come first -------------------------------------------


@pytest.mark.parametrize("case", ["missing", "wrong", "non_ascii"])
@pytest.mark.parametrize(
    "body", [DEEP["extreme_arrays"], "{", raw_event("1")], ids=["deep", "broken", "valid"]
)
def test_nothing_is_parsed_before_the_signature_is_accepted(client, monkeypatch, case, body):
    parsed = []
    monkeypatch.setattr(webhooks.json, "loads", lambda *args, **kwargs: parsed.append(args))
    content, headers = fx.signed(body, secret="whsec_wrong")
    if case == "missing":
        headers = {}
    elif case == "non_ascii":
        headers = {"Stripe-Signature": headers["Stripe-Signature"].encode() + b"\xe9"}
    response = client.post("/webhooks/stripe", content=content, headers=headers)
    monkeypatch.undo()
    assert response.status_code == 400
    assert response.json()["error"]["code"] in ("invalid_signature", "malformed_event")
    assert not parsed
    assert event_rows() == 0


def test_body_size_limit_is_exact(client):
    base = raw_event('""')
    body = base[:-2] + "a" * (LIMIT - len(base)) + '"}'
    assert len(body) == LIMIT
    assert deliver(client, body).status_code == 202
    over = body[:-2] + 'a"}'
    assert deliver(client, over).status_code == 413


# Genuine failures stay 500 -----------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        OperationalError("INSERT", {}, Exception("connection lost")),
        DataError("INSERT", {}, Exception("secret-detail")),
        RecursionError("secret-detail"),
        ValueError("secret-detail"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_failure_while_persisting_stays_a_safe_500(client, monkeypatch, error):
    payload = fx.event("invoice.paid", {"id": "in_test_1"})

    def fail(*args, **kwargs):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(BillingRepository, "record_event", fail)
        response = deliver(client, payload)
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "secret-detail" not in response.text
    assert event_rows() == 0
    assert deliver(client, payload).status_code == 202
