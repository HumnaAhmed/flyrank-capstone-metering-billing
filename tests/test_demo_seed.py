"""The development-only demo seed: its guards, and that its usage rolls up."""

import psycopg
import pytest

from conftest import ADMIN_URL

from scripts import demo_seed
from test_worker import MONTH, MONTH_START, rollups, service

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
    [["--month", "2026-11"], ["--month", "2999-01", "--yes"], ["--month", "soon", "--yes"]],
)
def test_the_seed_needs_opt_in_and_a_closed_month(args, monkeypatch, capsys):
    monkeypatch.setenv(demo_seed.URL_VARIABLE, LOCAL + "meterflow_demo")
    assert demo_seed.main(args) == 2
    assert capsys.readouterr().err.startswith("refused: ")


def test_the_seeded_usage_rolls_up_to_the_figures_the_seed_reports():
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
