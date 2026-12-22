"""Offline stand-in for Stripe. Nothing here contacts or verifies Stripe."""

import uuid
from datetime import datetime, timedelta, timezone

from app.billing.provider import CheckoutSession, ProviderError


class MockBillingProvider:
    def __init__(self) -> None:
        # Tests may register "current state" objects for retrieve_subscription.
        self.subscriptions: dict[str, dict] = {}

    def create_checkout_session(
        self,
        *,
        reference_id: str,
        tenant_id: str,
        price_id: str,
        success_url: str,
        cancel_url: str,
    ) -> CheckoutSession:
        session_id = f"cs_test_mock_{uuid.uuid4().hex}"
        return CheckoutSession(
            id=session_id,
            url=f"https://checkout.mock.invalid/{session_id}",
            expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
        )

    def retrieve_subscription(self, subscription_id: str) -> dict:
        if subscription_id not in self.subscriptions:
            raise ProviderError("The mock provider has no current state for this subscription.")
        return self.subscriptions[subscription_id]
