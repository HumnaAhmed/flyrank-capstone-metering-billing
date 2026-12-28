"""Phase 4: exact cost calculation, monthly rollups and /usage totals.

Rates (micro-USD per million tokens): input 2,000,000, cached 100,000, output
10,000,000. The simulated /generate event (12 input, 0 cached, 18 output,
0 reasoning) costs exactly 204 micro-USD, plus 1 for the API call.
"""

import json
import uuid
from datetime import datetime, timezone

import psycopg
import pytest
from fastapi.testclient import TestClient

from conftest import ADMIN_URL, APP_URL, add_usage, auth, provision_tenant

VERSION = "anthropic-sonnet-5-5-aws-http-api-2026-12-28"


def generate(client, key, idempotency_key):
    return client.post(
        "/generate",
        headers={**auth(key), "Idempotency-Key": idempotency_key},
        json={"prompt": "Summarize this sample text."},
    )


def usage(client, key):
    response = client.get("/usage", headers=auth(key))
    assert response.status_code == 200
    return response.json()


def events(tenant_id):
    with psycopg.connect(ADMIN_URL) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT usage_type, quantity, input_tokens, cached_input_tokens, output_tokens, "
            "reasoning_tokens, cost_microusd, pricing_version FROM usage_events "
            "WHERE tenant_id = %s ORDER BY usage_type, created_at",
            (tenant_id,),
        )
        return cur.fetchall()


def sql_cost_sum(tenant_id):
    with psycopg.connect(ADMIN_URL) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(SUM(cost_microusd), 0) FROM usage_events "
            "WHERE tenant_id = %s",
            (tenant_id,),
        )
        return cur.fetchone()[0]


def freeze_clock(monkeypatch, moment):
    monkeypatch.setattr("app.services.utc_now", lambda: moment)


def seed_priced(tenant_id, tokens, cost, version=VERSION, occurred_at=None):
    add_usage(
        tenant_id,
        "ai_token",
        tokens[0] + tokens[2],
        tokens=tokens,
        cost_microusd=cost,
        pricing_version=version,
        occurred_at=occurred_at,
    )


# /generate stores and returns the exact cost -----------------------------


def test_generate_stores_and_returns_205_micro_usd(client):
    key, _, tenant_id = provision_tenant("Cost generate")
    response = generate(client, key, "cost-1")
    assert response.status_code == 200
    body = response.json()
    assert body["usage"]["cost_microusd"] == 205
    assert type(body["usage"]["cost_microusd"]) is int
    assert body["usage"]["ai_tokens"] == {
        "input": 12,
        "cached_input": 0,
        "output": 18,
        "reasoning": 0,
        "total": 30,
    }
    rows = {row[0]: row for row in events(tenant_id)}
    assert rows["ai_token"][1:] == (30, 12, 0, 18, 0, 204, VERSION)
    # The API-call event carries the configured API-call cost and pricing version.
    assert rows["api_call"][1:] == (1, None, None, None, None, 1, VERSION)


def test_usage_reports_the_cost_and_breakdown(client):
    key, _, tenant_id = provision_tenant("Cost usage")
    generate(client, key, "cost-usage")
    body = usage(client, key)
    assert body["usage"]["api_calls"] == {"used": 1, "limit": 1000, "remaining": 999}
    assert body["usage"]["ai_tokens"] == {
        "used": 30,
        "limit": 100000,
        "remaining": 99970,
        "breakdown": {"input": 12, "cached_input": 0, "output": 18, "reasoning": 0},
    }
    assert body["cost"] == {
        "unit": "micro_usd",
        "total": 205,
        "known_total": 205,
        "priced_events": 1,
        "unpriced_events": 0,
        "pricing_versions": [VERSION],
    }
    assert body["subscription"] == {"plan": "free", "status": "active"}
    assert body["cost"]["total"] == sql_cost_sum(tenant_id)


def test_replay_returns_the_saved_cost_and_adds_no_event(client):
    key, _, tenant_id = provision_tenant("Cost replay")
    first = generate(client, key, "same-key")
    replay = generate(client, key, "same-key")
    assert replay.json() == first.json()
    assert replay.json()["usage"]["cost_microusd"] == 205
    assert len(events(tenant_id)) == 2
    assert usage(client, key)["cost"]["total"] == 205


def test_three_requests_cost_615(client):
    key, _, tenant_id = provision_tenant("Cost three")
    for index in range(3):
        assert generate(client, key, f"three-{index}").status_code == 200
    cost = usage(client, key)["cost"]
    assert cost["total"] == cost["known_total"] == 615
    assert cost["priced_events"] == 3
    assert sql_cost_sum(tenant_id) == 615


def test_empty_month_is_zero_not_unknown(client):
    key, _, _ = provision_tenant("Cost empty")
    body = usage(client, key)
    assert body["cost"] == {
        "unit": "micro_usd",
        "total": 0,
        "known_total": 0,
        "priced_events": 0,
        "unpriced_events": 0,
        "pricing_versions": [],
    }
    assert body["usage"]["ai_tokens"]["breakdown"] == {
        "input": 0,
        "cached_input": 0,
        "output": 0,
        "reasoning": 0,
    }


# Cached and reasoning tokens through seeded events ----------------------


def test_seeded_cached_and_reasoning_events_roll_up_exactly(client):
    key, _, tenant_id = provision_tenant("Cost seeded")
    seed_priced(tenant_id, (1000, 400, 500, 200), 6240)  # 6,240 exactly
    seed_priced(tenant_id, (5, 5, 0, 0), 1)  # 0.5 rounds half up to 1
    assert generate(client, key, "seeded-generate").status_code == 200  # 204

    body = usage(client, key)
    assert body["cost"]["total"] == 6240 + 1 + 205 == 6446
    assert body["cost"]["known_total"] == 6446
    assert body["cost"]["priced_events"] == 3
    assert body["usage"]["ai_tokens"]["breakdown"] == {
        "input": 1000 + 5 + 12,
        "cached_input": 400 + 5,
        "output": 500 + 18,
        "reasoning": 200,
    }
    # Reasoning is already inside output; quota counts input + output only.
    assert body["usage"]["ai_tokens"]["used"] == 1500 + 5 + 30
    assert body["cost"]["total"] == sql_cost_sum(tenant_id)


def test_seeded_costs_match_the_calculator():
    from app.pricing import calculate_cost_microusd as cost

    assert cost(1000, 400, 500, 200) == 6240
    assert cost(5, 5, 0, 0) == 1
    assert cost(12, 0, 18, 0) == 204


# Unknown costs are never zero ---------------------------------------------


def test_an_unpriced_event_makes_the_total_unknown(client):
    key, _, tenant_id = provision_tenant("Cost unknown")
    seed_priced(tenant_id, (1000, 400, 500, 200), 6240)
    add_usage(tenant_id, "ai_token", 40)  # legacy event: cost NULL, version NULL
    cost = usage(client, key)["cost"]
    assert cost["total"] is None
    assert cost["known_total"] == 6240
    assert cost["priced_events"] == 1
    assert cost["unpriced_events"] == 1
    assert cost["pricing_versions"] == [VERSION]
    with psycopg.connect(ADMIN_URL) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT COUNT(*) FROM usage_events WHERE tenant_id = %s AND cost_microusd IS NULL",
            (tenant_id,),
        )
        assert cur.fetchone()[0] == 1  # still NULL, never rewritten


def test_new_events_do_not_reprice_or_backfill_old_ones(client):
    key, _, tenant_id = provision_tenant("Cost no backfill")
    add_usage(tenant_id, "ai_token", 40)
    assert generate(client, key, "after-legacy").status_code == 200
    costs = sorted(
        (row[6] for row in events(tenant_id) if row[0] == "ai_token"),
        key=lambda value: (value is not None, value),
    )
    assert costs == [None, 204]
    cost = usage(client, key)["cost"]
    assert (cost["total"], cost["known_total"], cost["unpriced_events"]) == (None, 205, 1)


def test_mixed_pricing_versions_are_listed(client):
    key, _, tenant_id = provision_tenant("Cost versions")
    seed_priced(tenant_id, (10, 0, 0, 0), 20, version="older-version")
    generate(client, key, "versions")
    cost = usage(client, key)["cost"]
    assert cost["pricing_versions"] == sorted(["older-version", VERSION])
    assert cost["total"] == 225


def test_events_from_before_the_api_call_rate_keep_their_zero_cost(client):
    key, _, tenant_id = provision_tenant("Cost zero-rate history")
    add_usage(tenant_id, "api_call", 5, cost_microusd=0)  # as stored before this rate
    assert generate(client, key, "new-rate").status_code == 200
    old, new = sorted(
        (row[6], row[7] or "") for row in events(tenant_id) if row[0] == "api_call"
    )
    assert (old, new) == ((0, ""), (1, VERSION))
    body = usage(client, key)
    assert body["usage"]["api_calls"]["used"] == 6
    assert body["cost"]["total"] == 205
    assert body["cost"]["priced_events"] == 1  # still counts AI-token events only


def test_several_api_calls_are_each_charged_once(client):
    key, _, tenant_id = provision_tenant("Cost api calls only")
    add_usage(tenant_id, "api_call", 7)
    cost = usage(client, key)["cost"]
    assert (cost["total"], cost["priced_events"], cost["unpriced_events"]) == (7, 0, 0)
    assert cost["pricing_versions"] == [VERSION]
    assert sql_cost_sum(tenant_id) == 7


# Month boundaries -----------------------------------------------------------


def test_month_boundaries_are_half_open_utc(client, monkeypatch):
    key, _, tenant_id = provision_tenant("Cost boundaries")
    freeze_clock(monkeypatch, datetime(2027, 1, 15, 12, tzinfo=timezone.utc))
    seed_priced(tenant_id, (5, 0, 0, 0), 10, occurred_at=datetime(2027, 1, 1, tzinfo=timezone.utc))
    seed_priced(
        tenant_id, (5, 0, 0, 0), 100,
        occurred_at=datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=timezone.utc),
    )
    seed_priced(tenant_id, (5, 0, 0, 0), 1000, occurred_at=datetime(2027, 2, 1, tzinfo=timezone.utc))
    seed_priced(
        tenant_id, (5, 0, 0, 0), 5,
        occurred_at=datetime(2027, 1, 31, 23, 59, 59, 999999, tzinfo=timezone.utc),
    )
    body = usage(client, key)
    assert body["period"] == {"start": "2027-01-01T00:00:00Z", "end": "2027-02-01T00:00:00Z"}
    assert body["cost"]["total"] == 15
    assert body["cost"]["priced_events"] == 2
    assert body["usage"]["ai_tokens"]["used"] == 10


def test_december_rolls_into_january(client, monkeypatch):
    key, _, tenant_id = provision_tenant("Cost december")
    freeze_clock(monkeypatch, datetime(2026, 12, 15, tzinfo=timezone.utc))
    seed_priced(tenant_id, (5, 0, 0, 0), 7, occurred_at=datetime(2026, 12, 1, tzinfo=timezone.utc))
    seed_priced(tenant_id, (5, 0, 0, 0), 900, occurred_at=datetime(2027, 1, 1, tzinfo=timezone.utc))
    seed_priced(
        tenant_id, (5, 0, 0, 0), 800,
        occurred_at=datetime(2026, 11, 30, 23, 59, 59, 999999, tzinfo=timezone.utc),
    )
    body = usage(client, key)
    assert body["period"]["end"] == "2027-01-01T00:00:00Z"
    assert body["cost"]["total"] == 7


def test_an_unpriced_event_in_another_month_does_not_make_this_month_unknown(client, monkeypatch):
    key, _, tenant_id = provision_tenant("Cost other month")
    freeze_clock(monkeypatch, datetime(2027, 3, 10, tzinfo=timezone.utc))
    add_usage(tenant_id, "ai_token", 40, occurred_at=datetime(2027, 2, 10, tzinfo=timezone.utc))
    seed_priced(tenant_id, (5, 0, 0, 0), 10, occurred_at=datetime(2027, 3, 2, tzinfo=timezone.utc))
    cost = usage(client, key)["cost"]
    assert (cost["total"], cost["unpriced_events"]) == (10, 0)


def test_generate_under_a_frozen_clock_lands_in_that_month(client, monkeypatch):
    key, _, tenant_id = provision_tenant("Cost clock")
    freeze_clock(monkeypatch, datetime(2027, 6, 30, 23, 59, 59, tzinfo=timezone.utc))
    assert generate(client, key, "clock").status_code == 200
    assert usage(client, key)["cost"]["total"] == 205
    freeze_clock(monkeypatch, datetime(2027, 7, 1, tzinfo=timezone.utc))
    assert usage(client, key)["cost"]["total"] == 0


# Tenant isolation, integrity and non-events --------------------------------


def test_another_tenants_events_never_change_my_cost(client):
    key_a, _, tenant_a = provision_tenant("Cost tenant A")
    key_b, _, tenant_b = provision_tenant("Cost tenant B")
    generate(client, key_a, "iso-a")
    seed_priced(tenant_b, (1000, 400, 500, 200), 6240)
    add_usage(tenant_b, "ai_token", 40)
    a = usage(client, key_a)
    assert a["cost"]["total"] == 205 and a["cost"]["unpriced_events"] == 0
    b = usage(client, key_b)
    assert b["cost"]["total"] is None and b["cost"]["known_total"] == 6240


def test_usage_numbers_are_json_integers(client):
    key, _, _ = provision_tenant("Cost json")
    generate(client, key, "json-ints")

    def reject_float(text):
        raise AssertionError(f"float in response: {text}")

    body = json.loads(
        client.get("/usage", headers=auth(key)).text, parse_float=reject_float
    )
    assert body["cost"]["total"] == 205


def test_application_role_cannot_rewrite_a_cost(client):
    _, _, tenant_id = provision_tenant("Cost append only")
    seed_priced(tenant_id, (5, 0, 0, 0), 10)
    with psycopg.connect(APP_URL.replace("+psycopg", "")) as conn, conn.cursor() as cur:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            cur.execute("UPDATE usage_events SET cost_microusd = 0")


def test_refused_requests_record_no_cost(client):
    key, _, tenant_id = provision_tenant("Cost 402", subscription_status="canceled")
    assert generate(client, key, "refused").status_code == 402
    assert events(tenant_id) == []

    key, _, tenant_id = provision_tenant("Cost 429")
    seed_priced(tenant_id, (99_990, 0, 0, 0), 199_980)
    response = generate(client, key, "over-quota")
    assert response.status_code == 429
    assert len(events(tenant_id)) == 1
    assert usage(client, key)["cost"]["total"] == 199_980


def test_a_pricing_failure_stores_nothing_and_the_key_can_be_retried(monkeypatch):
    from app.main import app

    key, _, tenant_id = provision_tenant("Cost atomic")

    def boom(*args, **kwargs):
        raise ValueError("pricing failed")

    monkeypatch.setattr("app.services.calculate_cost_microusd", boom)
    failing = TestClient(app, raise_server_exceptions=False)
    assert generate(failing, key, "retry-me").status_code == 500
    assert events(tenant_id) == []

    monkeypatch.undo()
    with TestClient(app) as healthy:
        retry = generate(healthy, key, "retry-me")
        assert retry.status_code == 200
        assert retry.json()["usage"]["cost_microusd"] == 205
    assert len(events(tenant_id)) == 2


def test_pro_tenant_costs_match_free(client):
    key, _, _ = provision_tenant("Cost pro", plan_code="pro")
    generate(client, key, "pro")
    body = usage(client, key)
    assert body["cost"]["total"] == 205
    assert body["usage"]["ai_tokens"]["limit"] == 10_000_000
