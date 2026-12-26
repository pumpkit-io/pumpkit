"""
The `BillingGateway` port: every call Pumpkit makes to its billing provider.

Only the billing mediator (via `get_billing_gateway`) and the Subscriptions
module (to sync a customer) call it. It takes and returns plain data and never
touches the database: persisting results is the callers' job.

A provider failure is a `BillingProviderError` (a 502 with an `error_id`); a
webhook that fails verification is a `WebhookSignatureError`, the sender's fault.

`StripeBillingGateway` is the only Stripe SDK user; tests swap in `FakeBillingGateway`.
"""

from functools import lru_cache

from pumpkit.billing.gateway.checkout_parameters import (
    checkout_parameters,
    legacy_paid_signup_parameters_match,
)
from pumpkit.billing.gateway.errors import (
    BillingProviderError,
    CheckoutNotCreated,
    CheckoutOutcomeUnknown,
    DeferralRefused,
    WebhookSignatureError,
)
from pumpkit.billing.gateway.fake import (
    CheckoutCall,
    CustomerCall,
    FakeBillingGateway,
    TopUpCheckoutCall,
)
from pumpkit.billing.gateway.port import BillingGateway
from pumpkit.billing.gateway.stripe_gateway import StripeBillingGateway, stripe_client
from pumpkit.billing.gateway.types import (
    TRIAL_END_FLOOR,
    CheckoutSession,
    HostedCheckout,
    OneOffPrice,
    PaidSignupCheckout,
    Plan,
    SubscriptionState,
    TopUpPurchase,
    WebhookEvent,
)

__all__ = [
    "BillingGateway",
    "BillingProviderError",
    "CheckoutCall",
    "CheckoutNotCreated",
    "CheckoutOutcomeUnknown",
    "CheckoutSession",
    "CustomerCall",
    "DeferralRefused",
    "FakeBillingGateway",
    "HostedCheckout",
    "OneOffPrice",
    "PaidSignupCheckout",
    "Plan",
    "StripeBillingGateway",
    "SubscriptionState",
    "TRIAL_END_FLOOR",
    "TopUpCheckoutCall",
    "TopUpPurchase",
    "WebhookEvent",
    "WebhookSignatureError",
    "checkout_parameters",
    "get_billing_gateway",
    "legacy_paid_signup_parameters_match",
    "stripe_client",
]


@lru_cache
def get_billing_gateway() -> BillingGateway:
    """FastAPI dependency for the `BillingGateway` port."""
    return StripeBillingGateway()
