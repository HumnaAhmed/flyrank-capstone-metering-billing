"""The development-only demo seed: its guards, its API tenants and its worker month."""

import hashlib

import psycopg
import pytest

from conftest import ADMIN_URL, auth

from app.services import utc_now
from scripts import demo_seed
from app.jobs.config import worker_settings
from test_worker import MONTH, MONTH_START, WORKER_URL, rollups, service

LOCAL = "postgresql://owner:secret@127.0.0.1:55433/"


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        LOCAL + "meterflow",
        LOCAL + "meterflow_test",
        "postgresql://owner:secret@db.example.com/meterflow_demo",
        "postgresql:///meterflow_demo",
        LOCAL + "meterflow_demo?host=db.example.com",
        LOCAL + "meterflow_demo?hostaddr=10.0.0.1",
        LOCAL + "meterflow_demo?dbname=meterflow",
    ],
)
def test_the_seed_refuses_anything_but_a_local_demo_database(url):
    with pytest.raises(demo_seed.Refused):
        demo_seed.check_target(url)


def test_the_seed_accepts_a_local_demo_database():
    assert demo_seed.check_target("postgresql+psycopg://o:p@localhost:55433/x_demo").startswith("postgresql://")


@pytest.mark.parametrize(
    "args",
    [["--month", "2026-11"], ["--month", "2999-01", "--yes"], ["--month", "soon", "--yes"], ["--api"]],
)
def test_the_seed_needs_opt_in_and_a_closed_month(args, monkeypatch, capsys):
    monkeypatch.setenv(demo_seed.URL_VARIABLE, LOCAL + "meterflow_demo")
    assert demo_seed.main(args) == 2
    assert capsys.readouterr().err.startswith("refused: ")


def test_the_api_seed_gives_working_keys_and_a_tenant_at_the_quota_boundary(client):
    with psycopg.connect(ADMIN_URL) as connection:
        first = demo_seed.seed_api(connection, utc_now())
    boundary = auth(first["boundary"]["api_key"])

    def generate(headers, key):
        return client.post("/generate", headers={**headers, "Idempotency-Key": key}, json={"prompt": "hi"})

    assert generate(auth(first["demo"]["api_key"]), "one").status_code == 200
    assert generate(boundary, "last").status_code == 200
    refused = generate(boundary, "over")
    assert (refused.status_code, refused.json()["error"]["code"]) == (429, "quota_exceeded")
    usage = client.get("/usage", headers=boundary).json()["usage"]
    assert (usage["api_calls"]["remaining"], usage["ai_tokens"]["remaining"]) == (0, 0)

    # Running it again issues new keys, keeps the old ones and adds no usage.
    with psycopg.connect(ADMIN_URL) as connection:
        second = demo_seed.seed_api(connection, utc_now())
        stored = connection.execute("SELECT key_hash FROM tenant_api_keys").fetchall()
    assert second["demo"]["api_key"] != first["demo"]["api_key"]
    assert client.get("/usage", headers=boundary).json()["usage"] == usage
    assert client.get("/usage", headers=auth(second["boundary"]["api_key"])).json()["usage"] == usage
    hashes = {row[0] for row in stored}
    assert len(hashes) == 4
    assert hashlib.sha256(first["demo"]["api_key"].encode()).hexdigest() in hashes


def test_the_seeded_usage_rolls_up_to_the_figures_the_seed_reports(monkeypatch):
    monkeypatch.setattr(worker_settings, "worker_database_url", WORKER_URL)
    with psycopg.connect(ADMIN_URL) as connection:
        expected = demo_seed.seed(connection, MONTH_START)
    jobs = service()
    assert jobs.enqueue(MONTH) == 1
    assert jobs.run_next() is True
    [(tenant, api_calls, ai_tokens, *_, known_cost, priced, unpriced)] = rollups()
    assert (str(tenant), api_calls, ai_tokens, known_cost) == (
        expected["tenant_id"], expected["api_calls"], expected["ai_tokens"], expected["known_cost_microusd"]
    )
    assert (api_calls, ai_tokens, known_cost, priced, unpriced) == (3, 90, 612, 3, 0)

    with psycopg.connect(ADMIN_URL) as connection, pytest.raises(demo_seed.Refused):
        demo_seed.seed(connection, MONTH_START)
