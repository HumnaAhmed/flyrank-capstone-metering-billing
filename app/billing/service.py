"""Checkout rules and webhook-driven subscription synchronisation.

State rules, in the order they are applied to a subscription event:

1. The tenant is known only through a verified checkout that bound the Stripe
   subscription ID. An unbound event is stored as deferred, never applied.
2. The event's customer must equal the bound customer.
3. A cancellation (deleted, or status canceled / incomplete_expired) is final.
   It is applied whatever its timestamp, and nothing afterwards reactivates it.
4. An update older than the last applied update is stale and ignored.
5. An update without the configured Pro price (another, missing or unknown
   price) keeps Stripe's status but sets price_supported to false, which denies
   access. It grants neither Free nor Pro. A newer update with the Pro price
   restores it.
6. Two different states with the same timestamp cannot be ordered. The
   provider's current object decides, but only if it is readable and names this
   subscription and its bound customer. If it is unavailable or untrusted, an
   unsupported price still blocks access at once; anything else fails (503) so
   Stripe retries it. An untrusted object is never used for anything.
"""

import logging
import uuid
from datetime import datetime, timedelta, timezone

from app.billing import webhooks
from app.billing.db import billing_db
from app.billing.provider import BillingProvider, CheckoutSession, ProviderError
from app.billing.repository import BillingRepository
from app.models import Subscription
from app.services import DomainResult, utc_now

logger = logging.getLogger("meterflow.billing")

KNOWN_STATUSES = {
    "active", "trialing", "past_due", "unpaid", "incomplete",
    "incomplete_expired", "canceled", "paused",
}
TERMINAL_STATUSES = {"canceled", "incomplete_expired"}
PAID = {"paid", "no_payment_required"}
CHECKOUT_RESERVATION = timedelta(minutes=30)
# Per tenant, counting every reservation (including failed provider calls).
CHECKOUT_LIMIT = 5
CHECKOUT_WINDOW = timedelta(hours=1)


class CheckoutService:
    def __init__(self, provider: BillingProvider):
        self.provider = provider

    def create(
        self, tenant_id: uuid.UUID, price_id: str, success_url: str, cancel_url: str
    ) -> CheckoutSession:
        with billing_db() as db:
            self.db, self.repository = db, BillingRepository(db)
            return self._create(tenant_id, price_id, success_url, cancel_url)

    def _create(
        self, tenant_id: uuid.UUID, price_id: str, success_url: str, cancel_url: str
    ) -> CheckoutSession:
        now = utc_now()
        self.repository.expire_checkouts(tenant_id, now)
        if self.repository.recent_checkouts(tenant_id, now - CHECKOUT_WINDOW) >= CHECKOUT_LIMIT:
            self.db.commit()
            raise DomainResult(
                429,
                "rate_limited",
                "Too many Checkout Sessions were requested; try again later.",
                {"limit": CHECKOUT_LIMIT, "window_seconds": int(CHECKOUT_WINDOW.total_seconds())},
            )
        checkout_id = self.repository.reserve_checkout(
            tenant_id, price_id, now, now + CHECKOUT_RESERVATION
        )
        if checkout_id is None:
            self.db.rollback()
            raise DomainResult(409, "checkout_pending", "A Checkout Session is already pending.")
        # Commit the claim so no transaction is open during the provider call.
        self.db.commit()
        try:
            session = self.provider.create_checkout_session(
                reference_id=str(checkout_id),
                tenant_id=str(tenant_id),
                price_id=price_id,
                success_url=success_url,
                cancel_url=cancel_url,
            )
        except ProviderError as exc:
            self.repository.update_checkout(checkout_id, status="failed")
            self.db.commit()
            logger.warning("Checkout Session creation failed", exc_info=exc)
            raise DomainResult(503, "billing_unavailable", "The billing provider is unavailable.")
        self.repository.update_checkout(
            checkout_id, status="open", stripe_session_id=session.id, expires_at=session.expires_at
        )
        self.db.commit()
        return session


class WebhookService:
    def __init__(self, provider: BillingProvider | None, pro_price_id: str):
        self.provider = provider
        self.pro_price_id = pro_price_id

    def handle(self, event: webhooks.Event) -> bool:
        """Apply one verified event atomically. Returns True for a duplicate."""
        with billing_db() as db:
            self.db, self.repository = db, BillingRepository(db)
            return self._handle(event)

    def _handle(self, event: webhooks.Event) -> bool:
        now = utc_now()
        row_id = self.repository.record_event(event, now)
        if row_id is None:
            self.db.rollback()
            return True
        if event.subscription_id:
            self.repository.lock_stripe_subscription(event.subscription_id)

        if event.type == webhooks.CHECKOUT_COMPLETED:
            status, reason = self._complete_checkout(event, now)
        elif event.type in webhooks.SUBSCRIPTION_EVENTS:
            status, reason = self._sync(event.type, event.created, event.data, now)
        else:
            status, reason = "ignored", "unhandled_type"
        self.repository.finish_event(row_id, status, reason, now)

        # Replay only once this checkout has established the binding.
        if event.type == webhooks.CHECKOUT_COMPLETED and status == "applied":
            for deferred in self.repository.deferred_events(event.subscription_id):
                result = self._sync(
                    deferred.event_type, deferred.event_created, deferred.payload, now
                )
                self.repository.finish_event(deferred.id, *result, now)

        self.db.commit()
        if status == "ignored":
            logger.info("Ignored Stripe event %s (%s): %s", event.id, event.type, reason)
        return False

    def _complete_checkout(self, event: webhooks.Event, now: datetime) -> tuple[str, str | None]:
        data = event.data
        checkout = self.repository.lock_checkout(event.object_id)
        if checkout is None:
            return "ignored", "unknown_session"
        if checkout.status == "completed":
            return "ignored", "already_completed"
        if data["client_reference_id"] != str(checkout.tenant_id):
            return "ignored", "tenant_mismatch"
        if checkout.price_id != self.pro_price_id:
            return "ignored", "price_mismatch"
        customer, subscription_id = data["customer"], data["subscription"]
        if data["mode"] != "subscription" or not customer or not subscription_id:
            return "ignored", "not_a_subscription"
        if data["payment_status"] not in PAID:
            return "ignored", "unpaid"

        current = self.repository.lock_current_subscription(checkout.tenant_id)
        if (
            current is None
            or current.stripe_subscription_id is not None
            or current.plan_id != self.repository.plan_id("free")
        ):
            return "ignored", "already_subscribed"
        if self.repository.stripe_ids_in_use(customer, subscription_id):
            return "ignored", "stripe_id_in_use"

        # A cancellation that arrived early but names another price is not
        # replayed, yet it is enough doubt to withhold paid access.
        for deferred in self.repository.deferred_events(subscription_id):
            payload = deferred.payload
            if (
                self._is_terminal(deferred.event_type, payload)
                and payload["customer"] == customer
                and payload["price_id"] != self.pro_price_id
            ):
                return "ignored", "conflicting_cancel"

        current.plan_id = self.repository.plan_id("pro")
        current.status = "active"
        current.price_supported = True
        current.stripe_customer_id = customer
        current.stripe_subscription_id = subscription_id
        current.updated_at = now
        self.db.flush()
        self.repository.update_checkout(
            checkout.id,
            status="completed",
            stripe_customer_id=customer,
            stripe_subscription_id=subscription_id,
            completed_at=now,
        )
        return "applied", None

    @staticmethod
    def _is_terminal(event_type: str, data: dict) -> bool:
        return event_type == webhooks.SUBSCRIPTION_DELETED or data["status"] in TERMINAL_STATUSES

    def _sync(
        self, event_type: str, created: datetime, data: dict, now: datetime
    ) -> tuple[str, str | None]:
        subscription_id = data["id"]
        row = self.repository.lock_bound_subscription(subscription_id)
        if row is None:
            return "deferred", "not_bound"
        if data["customer"] != row.stripe_customer_id:
            return "ignored", "customer_mismatch"
        if row.ended_at is not None:
            return "ignored", "already_canceled"

        if self._is_terminal(event_type, data):
            # Revoking access is allowed for the bound subscription even if its
            # price changed. Deferred cancellations are checked before binding.
            self._cancel(row, data["status"], now)
            return "applied", None
        supported = data["price_id"] == self.pro_price_id
        if data["status"] not in KNOWN_STATUSES:
            if supported:
                return "ignored", "unknown_status"
            self._block(row, now)
            return "applied", "unsupported_price"

        # "incomplete" describes the time before payment; a completed checkout
        # that is at least as new has already superseded it.
        paid_at = self.repository.latest_applied_event_time(
            subscription_id, webhooks.CHECKOUT_COMPLETED
        )
        if data["status"] == "incomplete" and paid_at and created <= paid_at:
            return "ignored", "stale"

        latest = self.repository.latest_applied_event_time(
            subscription_id, webhooks.SUBSCRIPTION_UPDATED
        )
        if latest and created < latest:
            return "ignored", "stale"
        if latest and created == latest:
            if self._matches(row, data):
                return "ignored", "no_change"
            try:
                data = self._current_state(row, subscription_id)
            except DomainResult:
                if supported:
                    raise
                # Restricting needs no ordering; the status is left as it is.
                self._block(row, now)
                return "applied", "blocked_unordered"
            if data["status"] in TERMINAL_STATUSES:
                self._cancel(row, data["status"], now)
                return "applied", "reconciled"
            if data["status"] not in KNOWN_STATUSES:
                if data["price_id"] == self.pro_price_id:
                    return "ignored", "unknown_status"
                self._block(row, now)
                return "applied", "unsupported_price"
            self._update(row, data, now)
            return "applied", "reconciled"

        self._update(row, data, now)
        return "applied", None if supported else "unsupported_price"

    def _current_state(self, row: Subscription, subscription_id: str) -> dict:
        """The provider's view of this subscription, or a retryable 503.

        The object must be readable and name this subscription and the
        customer bound by a verified checkout; anything else is untrusted.
        """
        try:
            if self.provider is None:
                raise ProviderError("No billing provider is configured.")
            data = webhooks.parse_subscription(self.provider.retrieve_subscription(subscription_id))
            if data["id"] != subscription_id or data["customer"] != row.stripe_customer_id:
                raise ProviderError("The provider returned a different subscription.")
            return data
        except (ProviderError, webhooks.MalformedEvent, LookupError, TypeError, ValueError, AttributeError) as exc:
            logger.warning("Cannot trust current state for %s", subscription_id, exc_info=exc)
            raise DomainResult(
                503, "billing_unavailable", "The event cannot be ordered yet; retry later."
            )

    @staticmethod
    def _period(data: dict) -> tuple[datetime | None, datetime | None]:
        if data["period_start"] is None:
            return None, None
        return (
            datetime.fromtimestamp(data["period_start"], timezone.utc),
            datetime.fromtimestamp(data["period_end"], timezone.utc),
        )

    def _matches(self, row: Subscription, data: dict) -> bool:
        start, end = self._period(data)
        return (
            row.status == data["status"]
            and row.price_supported == (data["price_id"] == self.pro_price_id)
            and (start is None or (row.current_period_start, row.current_period_end) == (start, end))
        )

    def _update(self, row: Subscription, data: dict, now: datetime) -> None:
        start, end = self._period(data)
        row.status = data["status"]
        row.price_supported = data["price_id"] == self.pro_price_id
        if start is not None:
            row.current_period_start, row.current_period_end = start, end
        row.updated_at = now
        self.db.flush()

    def _block(self, row: Subscription, now: datetime) -> None:
        row.price_supported = False
        row.updated_at = now
        self.db.flush()

    def _cancel(self, row: Subscription, status: str, now: datetime) -> None:
        """End the paid row (kept as history) and return the tenant to Free."""
        row.status = status if status in TERMINAL_STATUSES else "canceled"
        row.ended_at = now
        row.updated_at = now
        # Flush first: only one row per tenant may have ended_at IS NULL.
        self.db.flush()
        self.repository.add_subscription(
            Subscription(
                id=uuid.uuid4(),
                tenant_id=row.tenant_id,
                plan_id=self.repository.plan_id("free"),
                status="active",
                created_at=now,
                updated_at=now,
            )
        )
