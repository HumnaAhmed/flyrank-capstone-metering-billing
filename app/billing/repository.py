"""Queries executed as meterflow_billing."""

import uuid
from datetime import datetime

from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.models import Plan, StripeCheckoutSession, StripeWebhookEvent, Subscription

PENDING = ("creating", "open")


class BillingRepository:
    def __init__(self, db: Session):
        self.db = db

    def plan_id(self, code: str) -> uuid.UUID:
        return self.db.execute(select(Plan.id).where(Plan.code == code)).scalar_one()

    # Checkout sessions

    def expire_checkouts(self, tenant_id: uuid.UUID, now: datetime) -> None:
        self.db.execute(
            update(StripeCheckoutSession)
            .where(
                StripeCheckoutSession.tenant_id == tenant_id,
                StripeCheckoutSession.status.in_(PENDING),
                StripeCheckoutSession.expires_at <= now,
            )
            .values(status="expired")
        )

    def reserve_checkout(
        self, tenant_id: uuid.UUID, price_id: str, now: datetime, expires_at: datetime
    ) -> uuid.UUID | None:
        """Claim the tenant's single pending slot; None if it is already taken."""
        return self.db.execute(
            insert(StripeCheckoutSession)
            .values(
                id=uuid.uuid4(),
                tenant_id=tenant_id,
                price_id=price_id,
                status="creating",
                created_at=now,
                expires_at=expires_at,
            )
            .on_conflict_do_nothing(
                index_elements=[StripeCheckoutSession.tenant_id],
                index_where=text("status IN ('creating', 'open')"),
            )
            .returning(StripeCheckoutSession.id)
        ).scalar_one_or_none()

    def recent_checkouts(self, tenant_id: uuid.UUID, since: datetime) -> int:
        return self.db.execute(
            select(func.count())
            .select_from(StripeCheckoutSession)
            .where(
                StripeCheckoutSession.tenant_id == tenant_id,
                StripeCheckoutSession.created_at > since,
            )
        ).scalar_one()

    def update_checkout(self, checkout_id: uuid.UUID, **values) -> None:
        self.db.execute(
            update(StripeCheckoutSession)
            .where(StripeCheckoutSession.id == checkout_id)
            .values(**values)
        )

    def lock_checkout(self, stripe_session_id: str) -> StripeCheckoutSession | None:
        return self.db.execute(
            select(StripeCheckoutSession)
            .where(StripeCheckoutSession.stripe_session_id == stripe_session_id)
            .with_for_update()
        ).scalar_one_or_none()

    # Subscriptions

    def lock_current_subscription(self, tenant_id: uuid.UUID) -> Subscription | None:
        statement = (
            select(Subscription)
            .where(Subscription.tenant_id == tenant_id, Subscription.ended_at.is_(None))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return (
            self.db.execute(statement).scalar_one_or_none()
            or self.db.execute(statement).scalar_one_or_none()
        )

    def lock_bound_subscription(self, stripe_subscription_id: str) -> Subscription | None:
        """The row (current or ended) a verified checkout bound to this Stripe ID."""
        return self.db.execute(
            select(Subscription)
            .where(Subscription.stripe_subscription_id == stripe_subscription_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def stripe_ids_in_use(self, customer_id: str, subscription_id: str) -> bool:
        return self.db.execute(
            select(func.count())
            .select_from(Subscription)
            .where(
                (Subscription.stripe_customer_id == customer_id)
                | (Subscription.stripe_subscription_id == subscription_id)
            )
        ).scalar_one() > 0

    def add_subscription(self, subscription: Subscription) -> None:
        self.db.add(subscription)
        self.db.flush()

    # Webhook events

    def lock_stripe_subscription(self, stripe_subscription_id: str) -> None:
        """Serialise all events for one Stripe subscription until commit."""
        self.db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"stripe-subscription:{stripe_subscription_id}"},
        )

    def record_event(self, event, now: datetime) -> uuid.UUID | None:
        """Insert the event ID; None means this delivery is a duplicate."""
        return self.db.execute(
            insert(StripeWebhookEvent)
            .values(
                id=uuid.uuid4(),
                stripe_event_id=event.id,
                event_type=event.type,
                stripe_object_id=event.object_id,
                stripe_subscription_id=event.subscription_id,
                event_created=event.created,
                payload=event.data,
                status="received",
                received_at=now,
            )
            .on_conflict_do_nothing(index_elements=[StripeWebhookEvent.stripe_event_id])
            .returning(StripeWebhookEvent.id)
        ).scalar_one_or_none()

    def finish_event(self, row_id: uuid.UUID, status: str, reason: str | None, now: datetime) -> None:
        self.db.execute(
            update(StripeWebhookEvent)
            .where(StripeWebhookEvent.id == row_id)
            .values(status=status, reason=reason, processed_at=now)
        )

    def deferred_events(self, stripe_subscription_id: str) -> list[StripeWebhookEvent]:
        return list(
            self.db.execute(
                select(StripeWebhookEvent)
                .where(
                    StripeWebhookEvent.stripe_subscription_id == stripe_subscription_id,
                    StripeWebhookEvent.status == "deferred",
                )
                .order_by(StripeWebhookEvent.event_created, StripeWebhookEvent.stripe_event_id)
            ).scalars()
        )

    def latest_applied_event_time(
        self, stripe_subscription_id: str, event_type: str
    ) -> datetime | None:
        return self.db.execute(
            select(func.max(StripeWebhookEvent.event_created)).where(
                StripeWebhookEvent.stripe_subscription_id == stripe_subscription_id,
                StripeWebhookEvent.event_type == event_type,
                StripeWebhookEvent.status == "applied",
            )
        ).scalar_one()
