"""Stripe Python SDK adapter. Test-mode keys only."""

from datetime import datetime, timezone

import stripe

from app.billing.provider import CheckoutSession, ProviderError

TEST_KEY_PREFIXES = ("sk_test_", "rk_test_")


class StripeBillingProvider:
    def __init__(self, api_key: str, http_client: stripe.HTTPClient | None = None):
        if not api_key.startswith(TEST_KEY_PREFIXES):
            raise ValueError("Only Stripe test-mode secret keys are accepted.")
        self._client = stripe.StripeClient(
            api_key,
            http_client=http_client or stripe.RequestsClient(timeout=10),
            max_network_retries=1,
        )

    def create_checkout_session(
        self,
        *,
        reference_id: str,
        tenant_id: str,
        price_id: str,
        success_url: str,
        cancel_url: str,
    ) -> CheckoutSession:
        try:
            session = self._client.v1.checkout.sessions.create(
                params={
                    "mode": "subscription",
                    "line_items": [{"price": price_id, "quantity": 1}],
                    "payment_method_types": ["card"],
                    "client_reference_id": tenant_id,
                    "success_url": success_url,
                    "cancel_url": cancel_url,
                },
                options={"idempotency_key": f"meterflow-checkout-{reference_id}"},
            )
        except stripe.StripeError as exc:
            raise ProviderError("Stripe could not create the Checkout Session.") from exc
        if session.livemode or not session.url:
            raise ProviderError("Stripe returned an unusable Checkout Session.")
        return CheckoutSession(
            id=session.id,
            url=session.url,
            expires_at=datetime.fromtimestamp(session.expires_at, timezone.utc),
        )

    def retrieve_subscription(self, subscription_id: str) -> dict:
        try:
            subscription = self._client.v1.subscriptions.retrieve(subscription_id)
        except stripe.StripeError as exc:
            raise ProviderError("Stripe could not return the subscription.") from exc
        data = subscription.to_dict()
        if data.get("livemode") is True:
            raise ProviderError("Stripe returned a live-mode subscription.")
        return data
