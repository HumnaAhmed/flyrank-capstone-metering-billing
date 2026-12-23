"""Webhook signature verification and parsing into plain, minimal values."""

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone

import stripe

CHECKOUT_COMPLETED = "checkout.session.completed"
SUBSCRIPTION_UPDATED = "customer.subscription.updated"
SUBSCRIPTION_DELETED = "customer.subscription.deleted"
SUBSCRIPTION_EVENTS = {SUBSCRIPTION_UPDATED, SUBSCRIPTION_DELETED}


# The SDK rejects signatures older than this (its own default, stated explicitly).
SIGNATURE_TOLERANCE_SECONDS = 300
# The SDK accepts any future timestamp. A signature dated further ahead than
# this is refused, which bounds how long a captured delivery stays replayable.
# 60 s covers ordinary clock drift between Stripe and this server; Stripe
# publishes no figure, so this is our own choice.
MAX_FUTURE_SKEW_SECONDS = 60


class InvalidSignature(Exception):
    pass


class MalformedEvent(Exception):
    pass


@dataclass(frozen=True)
class Event:
    id: str
    type: str
    created: datetime
    object_id: str | None
    subscription_id: str | None
    data: dict  # only the fields state synchronisation needs; stored as JSON


def verify_and_parse(
    payload: bytes, signature: str | None, secret: str, now: float | None = None
) -> Event:
    """Check the SDK signature over the raw bytes, then parse those same bytes.

    The SDK's verification is authoritative. The future-timestamp check only
    narrows it, and runs on a header the SDK has already accepted.
    """
    try:
        stripe.Webhook.construct_event(payload, signature, secret, SIGNATURE_TOLERANCE_SECONDS)
    except stripe.SignatureVerificationError as exc:
        raise InvalidSignature() from exc
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise MalformedEvent() from exc
    if _signature_timestamp(signature) > (time.time() if now is None else now) + MAX_FUTURE_SKEW_SECONDS:
        raise InvalidSignature()

    try:
        raw = json.loads(payload)
        if raw["livemode"] is not False:
            raise MalformedEvent()
        event_type = _text(raw["type"])
        obj = raw["data"]["object"]
        object_id = _optional_text(obj.get("id"))
        data: dict = {}
        subscription_id = None
        if event_type == CHECKOUT_COMPLETED:
            data = {
                "mode": _optional_text(obj.get("mode")),
                "payment_status": _optional_text(obj.get("payment_status")),
                "customer": _reference(obj.get("customer")),
                "subscription": _reference(obj.get("subscription")),
                "client_reference_id": _optional_text(obj.get("client_reference_id")),
            }
            subscription_id = data["subscription"]
            object_id = _text(object_id)
        elif event_type in SUBSCRIPTION_EVENTS:
            data = parse_subscription(obj)
            subscription_id = object_id = data["id"]
        return Event(
            id=_text(raw["id"]),
            type=event_type,
            created=datetime.fromtimestamp(int(raw["created"]), timezone.utc),
            object_id=object_id,
            subscription_id=subscription_id,
            data=data,
        )
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError, OSError) as exc:
        raise MalformedEvent() from exc


def _signature_timestamp(header: str | None) -> int:
    """The first t= value, which is the one the SDK signs and checks."""
    try:
        for part in header.split(","):
            key, _, value = part.partition("=")
            if key.strip() == "t":
                return int(value)
    except (AttributeError, ValueError) as exc:
        raise InvalidSignature() from exc
    raise InvalidSignature()


def parse_subscription(obj: dict) -> dict:
    """Reduce a Stripe subscription object (event or API response)."""
    items = (obj.get("items") or {}).get("data") or []
    first = items[0] if len(items) == 1 else {}
    price = first.get("price") or {}
    # Current API versions put the period on the item; older ones on the subscription.
    start = first.get("current_period_start") or obj.get("current_period_start")
    end = first.get("current_period_end") or obj.get("current_period_end")
    if not (isinstance(start, int) and isinstance(end, int) and end > start):
        start = end = None
    return {
        "id": _text(obj["id"]),
        "customer": _reference(obj.get("customer")),
        "status": _text(obj["status"]),
        "price_id": _optional_text(price.get("id")),
        "period_start": start,
        "period_end": end,
    }


def _text(value) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= 255:
        raise MalformedEvent()
    return value


def _optional_text(value) -> str | None:
    return None if value is None else _text(value)


def _reference(value) -> str | None:
    """Stripe references are either an ID or an expanded object."""
    if isinstance(value, dict):
        value = value.get("id")
    return _optional_text(value)
