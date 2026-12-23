"""Stripe-shaped test events, signed locally. These are not Stripe deliveries."""

import json
import secrets
import time
import uuid

import stripe

PRO_PRICE_ID = "price_test_meterflow_pro"
# Generated per test run, so no webhook secret is ever committed.
WEBHOOK_SECRET = "whsec_" + secrets.token_hex(32)


def new_id(prefix: str) -> str:
    return f"{prefix}_test_{uuid.uuid4().hex}"


def event(event_type: str, obj: dict, created: int | None = None) -> dict:
    return {
        "id": new_id("evt"),
        "object": "event",
        "api_version": stripe.api_version,
        "type": event_type,
        "created": int(time.time()) if created is None else created,
        "livemode": False,
        "data": {"object": obj},
    }


def checkout_completed(
    session_id: str,
    tenant_id,
    customer: str,
    subscription: str,
    *,
    payment_status: str = "paid",
    created: int | None = None,
) -> dict:
    return event(
        "checkout.session.completed",
        {
            "id": session_id,
            "object": "checkout.session",
            "mode": "subscription",
            "payment_status": payment_status,
            "customer": customer,
            "subscription": subscription,
            "client_reference_id": str(tenant_id),
        },
        created,
    )


def subscription_object(
    subscription: str,
    customer: str,
    status: str = "active",
    price_id: str = PRO_PRICE_ID,
    metadata: dict | None = None,
) -> dict:
    start = 1_790_000_000
    return {
        "id": subscription,
        "object": "subscription",
        "customer": customer,
        "status": status,
        "metadata": metadata or {},
        "items": {
            "object": "list",
            "data": [
                {
                    "id": "si_test_item",
                    "object": "subscription_item",
                    "price": {"id": price_id, "object": "price"},
                    "current_period_start": start,
                    "current_period_end": start + 2_592_000,
                }
            ],
        },
    }


def updated(subscription: str, customer: str, status: str = "active", *, created=None, **kwargs) -> dict:
    return event(
        "customer.subscription.updated",
        subscription_object(subscription, customer, status, **kwargs),
        created,
    )


def deleted(subscription: str, customer: str, *, created=None, **kwargs) -> dict:
    return event(
        "customer.subscription.deleted",
        subscription_object(subscription, customer, "canceled", **kwargs),
        created,
    )


def signed(payload: dict | str, secret: str = WEBHOOK_SECRET, timestamp: int | None = None):
    """Return (body, headers) signed with the SDK's own test-header helper."""
    body = payload if isinstance(payload, str) else json.dumps(payload)
    header = stripe.WebhookSignature.generate_signature_header(body, secret, timestamp)
    return body.encode(), {"Stripe-Signature": header}
