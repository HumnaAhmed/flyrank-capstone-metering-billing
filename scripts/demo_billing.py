"""DEVELOPMENT / DEMO ONLY: walk the mock Checkout and webhook path over HTTP.

    py -m scripts.demo_billing

It talks only to a running API on this computer that uses STRIPE_PROVIDER=mock.
It never touches the database: every change goes through POST /billing/checkout
and POST /webhooks/stripe, including signature verification and deduplication.
The events are Stripe-shaped and signed here with your local
STRIPE_WEBHOOK_SECRET. Nothing contacts Stripe, so this does not show that real
Stripe delivery works.

Environment: METERFLOW_DEMO_API_KEY, METERFLOW_DEMO_TENANT_ID (both from
`scripts.demo_seed --api`), STRIPE_WEBHOOK_SECRET and STRIPE_PRO_PRICE_ID (the
same values the API was started with).
"""

import argparse
import json
import os
import sys
import time
import uuid
from urllib.parse import urlparse

import httpx
import stripe

from scripts.demo_seed import LOCAL_HOSTS, Refused

MOCK_CHECKOUT_PREFIX = "https://checkout.mock.invalid/"
VARIABLES = (
    "METERFLOW_DEMO_API_KEY",
    "METERFLOW_DEMO_TENANT_ID",
    "STRIPE_WEBHOOK_SECRET",
    "STRIPE_PRO_PRICE_ID",
)


class Failed(Exception):
    """The API did not behave as the demonstration expects."""


def check_base_url(url: str) -> str:
    if urlparse(url).hostname not in LOCAL_HOSTS:
        raise Refused("Only an API on this computer (127.0.0.1 or localhost) is allowed.")
    return url


def _event(event_type: str, obj: dict, created: int) -> str:
    return json.dumps({
        "id": f"evt_demo_{uuid.uuid4().hex}",
        "object": "event",
        "api_version": stripe.api_version,
        "type": event_type,
        "created": created,
        "livemode": False,
        "data": {"object": obj},
    })


def _subscription(subscription: str, customer: str, status: str, price_id: str) -> dict:
    start = int(time.time())
    return {
        "id": subscription,
        "object": "subscription",
        "customer": customer,
        "status": status,
        "items": {"object": "list", "data": [{
            "price": {"id": price_id},
            "current_period_start": start,
            "current_period_end": start + 30 * 24 * 3600,
        }]},
    }


def run(client, api_key: str, tenant_id: str, secret: str, price_id: str, show=print) -> None:
    """Run the demonstration with any client that has httpx's get/post."""
    auth = {"Authorization": f"Bearer {api_key}"}

    def usage() -> str:
        response = client.get("/usage", headers=auth)
        if response.status_code != 200:
            return f"{response.status_code} {response.json()['error']['code']}"
        body = response.json()
        return (
            f"plan={body['subscription']['plan']} status={body['subscription']['status']} "
            f"api_limit={body['usage']['api_calls']['limit']} "
            f"token_limit={body['usage']['ai_tokens']['limit']}"
        )

    def deliver(payload: str, signing_secret: str, signature: str | None = None):
        signature = signature or stripe.WebhookSignature.generate_signature_header(payload, signing_secret)
        response = client.post(
            "/webhooks/stripe",
            content=payload.encode(),
            headers={"Stripe-Signature": signature, "Content-Type": "application/json"},
        )
        return response, signature

    def check(label: str, seen: str, expected: str) -> None:
        show(f"{label}: {seen}")
        if not seen.startswith(expected):
            raise Failed(f"{label}: expected {expected!r}, got {seen!r}")

    def outcome(response) -> str:
        body = response.json()
        detail = body["error"]["code"] if "error" in body else f"duplicate={body['duplicate']}"
        return f"{response.status_code} {detail}"

    check("1. usage before checkout", usage(), "plan=free")

    response = client.post("/billing/checkout", headers=auth, json={"plan_code": "pro"})
    if response.status_code != 200:
        raise Failed(f"checkout: {response.status_code} {response.text}")
    session = response.json()
    if not session["checkout_url"].startswith(MOCK_CHECKOUT_PREFIX):
        raise Refused("The API is not using the mock provider.")
    check("2. mock checkout created", f"{response.status_code} {session['checkout_url'][:44]}...", "200")
    check("   usage after creating it (unchanged)", usage(), "plan=free")

    suffix = uuid.uuid4().hex
    customer, subscription = f"cus_demo_{suffix}", f"sub_demo_{suffix}"
    created = int(time.time())
    completed = _event("checkout.session.completed", {
        "id": session["checkout_session_id"],
        "object": "checkout.session",
        "mode": "subscription",
        "payment_status": "paid",
        "customer": customer,
        "subscription": subscription,
        "client_reference_id": tenant_id,
    }, created)
    response, signature = deliver(completed, secret)
    check("3. signed checkout.session.completed", outcome(response), "202 duplicate=False")
    check("   usage", usage(), "plan=pro")

    response, _ = deliver(completed, secret, signature)
    check("4. same event replayed", outcome(response), "200 duplicate=True")
    check("   usage", usage(), "plan=pro")

    def change(status: str, offset: int) -> str:
        return _event(
            "customer.subscription.updated",
            _subscription(subscription, customer, status, price_id),
            created + offset,
        )

    deleted = _event(
        "customer.subscription.deleted",
        _subscription(subscription, customer, "canceled", price_id),
        created + 3,
    )
    response, _ = deliver(deleted, "whsec_not_the_configured_secret")
    check("5. cancellation with a forged signature", outcome(response), "400 invalid_signature")
    check("   usage (unchanged)", usage(), "plan=pro")

    def generate() -> str:
        response = client.post(
            "/generate",
            headers={**auth, "Idempotency-Key": f"demo-{uuid.uuid4().hex}"},
            json={"prompt": "billing demonstration"},
        )
        body = response.json()
        return f"{response.status_code} {body['error']['code']}" if "error" in body else str(response.status_code)

    response, _ = deliver(change("past_due", 1), secret)
    check("6. signed subscription.updated past_due", outcome(response), "202 duplicate=False")
    check("   usage", usage(), "plan=pro status=past_due")
    check("   generate is refused", generate(), "402 payment_required")

    response, _ = deliver(change("active", 2), secret)
    check("7. signed subscription.updated active", outcome(response), "202 duplicate=False")
    check("   usage", usage(), "plan=pro status=active")
    check("   generate works again", generate(), "200")

    response, _ = deliver(deleted, secret)
    check("8. signed subscription.deleted", outcome(response), "202 duplicate=False")
    check("   usage", usage(), "plan=free")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m scripts.demo_billing", description=__doc__.split("\n")[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args(argv)
    try:
        missing = [name for name in VARIABLES if not os.environ.get(name)]
        if missing:
            raise Refused("Set " + ", ".join(missing) + ".")
        # trust_env=False: never send the local key or events through a proxy.
        with httpx.Client(base_url=check_base_url(args.base_url), timeout=30, trust_env=False) as client:
            run(client, *(os.environ[name] for name in VARIABLES))
    except Refused as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except (Failed, httpx.HTTPError) as exc:
        print(f"failed: {exc}", file=sys.stderr)
        return 1
    print("Mock billing demonstration passed. Real Stripe was not contacted or verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
