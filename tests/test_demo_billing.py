"""The mock billing demonstration runs the real checkout and webhook path."""

import pytest

from conftest import provision_tenant
from stripe_fixtures import PRO_PRICE_ID, WEBHOOK_SECRET

from scripts import demo_billing
from scripts.demo_seed import Refused
from test_phase3 import billing, query  # noqa: F401  (billing is an autouse fixture)


def test_the_billing_demonstration_passes_against_the_application(client):
    api_key, _, tenant_id = provision_tenant("Billing demo")
    lines = []
    demo_billing.run(client, api_key, str(tenant_id), WEBHOOK_SECRET, PRO_PRICE_ID, show=lines.append)
    assert "4. same event replayed: 200 duplicate=True" in lines
    assert "5. cancellation with a forged signature: 400 invalid_signature" in lines
    assert lines[-1].startswith("   usage: plan=free")
    # Four distinct signed events were stored; the replay and the forgery added none.
    assert query("SELECT COUNT(*) FROM stripe_webhook_events")[0][0] == 4


def test_the_billing_demonstration_fails_when_the_secret_is_wrong(client):
    api_key, _, tenant_id = provision_tenant("Billing demo")
    with pytest.raises(demo_billing.Failed):
        demo_billing.run(client, api_key, str(tenant_id), "whsec_wrong", PRO_PRICE_ID, show=lambda _: None)


@pytest.mark.parametrize("url", ["https://api.example.com", "http://10.0.0.1:8000", "127.0.0.1:8000"])
def test_the_billing_demonstration_only_targets_this_computer(url):
    with pytest.raises(Refused):
        demo_billing.check_base_url(url)


def test_the_billing_demonstration_names_missing_settings(monkeypatch, capsys):
    for name in demo_billing.VARIABLES:
        monkeypatch.delenv(name, raising=False)
    assert demo_billing.main([]) == 2
    assert "STRIPE_WEBHOOK_SECRET" in capsys.readouterr().err
