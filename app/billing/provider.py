"""Provider-neutral interface for the two outbound Stripe operations."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class ProviderError(Exception):
    """The billing provider could not complete a request."""


@dataclass(frozen=True)
class CheckoutSession:
    id: str
    url: str
    expires_at: datetime


class BillingProvider(Protocol):
    def create_checkout_session(
        self,
        *,
        reference_id: str,
        tenant_id: str,
        price_id: str,
        success_url: str,
        cancel_url: str,
    ) -> CheckoutSession: ...

    def retrieve_subscription(self, subscription_id: str) -> dict:
        """Return the provider's current subscription object as a plain dict."""
        ...
