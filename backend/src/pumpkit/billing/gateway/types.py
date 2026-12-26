"""The plain data the `BillingGateway` port takes and returns."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from pumpkit.billing.subscription_status import SubscriptionStatus


@dataclass(frozen=True)
class CheckoutSession:
    """A hosted Subscription Checkout the User is sent to."""

    id: str
    url: str


@dataclass(frozen=True)
class HostedCheckout:
    id: str
    status: str
    customer_id: Optional[str]
    user_id: Optional[str]
    mode: str
    payment_status: str
    success_url: str
    cancel_url: str
    metadata: dict[str, str]
    managed_payments: bool
    url: Optional[str] = None
    subscription_id: Optional[str] = None
    livemode: bool = False


# Stripe refuses a Checkout whose trial ends less than 48 hours after the Checkout opens.
TRIAL_END_FLOOR = timedelta(hours=48)


@dataclass(frozen=True)
class PaidSignupCheckout:
    """
    The subscription-mode Checkout that arranges a paid Subscription during Free access.
    `subscription_id` is the Subscription it started, once complete.
    """

    id: str
    customer_id: str
    operation_id: str
    status: str
    url: Optional[str] = None
    subscription_id: Optional[str] = None


@dataclass(frozen=True)
class Plan:
    """
    A Plan key (the provider's price lookup key) resolved to its current price:
    `amount` in the currency's minor units every `interval_count` `interval`s.
    """

    key: str
    price_id: str
    product_name: str
    amount: int
    currency: str
    interval: str
    interval_count: int


@dataclass(frozen=True)
class SubscriptionState:
    """
    A Subscription as the provider holds it now. `plan_key` is the price's
    lookup key, None when the price has none. `billing_cycle_anchor` is when its
    paid periods start: the Trial's end after a Trial, else its start. `cancel_at`
    is when a cancelled one ends, None while it renews.
    """

    id: str
    status: SubscriptionStatus
    price_id: Optional[str]
    plan_key: Optional[str]
    current_period_end: Optional[datetime]
    created_at: datetime
    cancel_at: Optional[datetime] = None
    trial_start: Optional[datetime] = None
    trial_end: Optional[datetime] = None
    billing_cycle_anchor: Optional[datetime] = None
    has_pending_update: bool = False
    schedule_id: Optional[str] = None
    latest_invoice_status: Optional[str] = None
    item_id: Optional[str] = None
    item_count: int = 0
    interval: Optional[str] = None
    interval_count: Optional[int] = None
    billing_mode: Optional[str] = None
    current_period_start: Optional[datetime] = None
    paid_current_period: bool = False
    paused: bool = False
    coupon_operation: Optional[str] = None
    paid_signup_operation: Optional[str] = None
    plan_change_operation: Optional[str] = None


@dataclass(frozen=True)
class OneOffPrice:
    """A price lookup key resolved to its current one-off price, in the currency's minor units."""

    key: str
    price_id: str
    amount: int
    currency: str


@dataclass(frozen=True)
class TopUpPurchase:
    """
    A paid Top-up Checkout as the provider holds it now. `reversed` when its payment was refunded,
    in whole or in part, or disputed: what is left of the Top-up is then removed.
    """

    checkout_session_id: str
    paid_at: datetime
    reversed: bool
    charge_id: Optional[str] = None


@dataclass(frozen=True)
class WebhookEvent:
    """
    A verified webhook event. Webhooks are nudges (ADR 0004): nothing else of
    the payload leaves the gateway. A dispute names no customer, only its `charge_id`.
    """

    id: str
    type: str
    customer_id: Optional[str]
    charge_id: Optional[str] = None
