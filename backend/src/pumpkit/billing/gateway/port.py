"""The `BillingGateway` protocol its Stripe and in-memory adapters implement."""

from datetime import datetime
from typing import Any, Optional, Protocol, Sequence

from pumpkit.billing.gateway.types import (
    CheckoutSession,
    HostedCheckout,
    OneOffPrice,
    PaidSignupCheckout,
    Plan,
    SubscriptionState,
    TopUpPurchase,
    WebhookEvent,
)


class BillingGateway(Protocol):
    async def dispatch_checkout(
        self, *, parameters: dict[str, Any], idempotency_key: str
    ) -> CheckoutSession: ...

    async def list_open_checkouts(self) -> list[HostedCheckout]: ...

    async def read_checkout(self, *, session_id: str) -> HostedCheckout: ...

    async def expire_checkout(self, *, session_id: str) -> None: ...

    async def account_identity(self) -> tuple[str, bool]: ...

    async def create_customer(
        self, *, email: str, name: str, user_id: str, idempotency_key: str
    ) -> str:
        """
        Create the provider's customer for a User and return its ID. A repeated
        `idempotency_key` returns the first call's customer instead of a new one.
        """
        ...

    async def find_user_customers(self, *, user_id: str) -> list[str]: ...

    async def create_subscription_checkout(
        self,
        *,
        customer_id: str,
        price_id: str,
        quantity: int,
        user_id: str,
        trial_period_days: Optional[int] = None,
    ) -> CheckoutSession: ...

    async def create_paid_signup_checkout(
        self,
        *,
        customer_id: str,
        user_id: str,
        operation_id: str,
        price_id: str,
        first_payment_at: datetime,
        expires_at: datetime,
    ) -> PaidSignupCheckout:
        """
        Open the Checkout whose completion starts the Plan, trialing until `first_payment_at`.
        Stripe refuses a `first_payment_at` less than 48 hours away.
        """
        ...

    async def list_paid_signup_checkouts(self, *, customer_id: str) -> list[PaidSignupCheckout]: ...

    async def expire_paid_signup_checkout(self, *, session_id: str) -> None: ...

    async def expire_open_checkouts(self, *, customer_id: str) -> list[str]:
        """Expire the customer's open Checkouts so none can start a Subscription; return IDs."""
        ...

    async def create_portal_url(self, *, customer_id: str, restricted: bool = False) -> str: ...

    async def change_plan(
        self,
        *,
        subscription_id: str,
        item_id: str,
        price_id: str,
        operation_id: str,
        first_payment_at: Optional[datetime] = None,
    ) -> None: ...

    async def list_plans(self, keys: Sequence[str]) -> list[Plan]:
        """
        Resolve Plan keys to the provider's current active recurring prices.
        Keys the provider doesn't know are left out; the order isn't guaranteed.
        """
        ...

    async def list_subscriptions(self, *, customer_id: str) -> list[SubscriptionState]:
        """Every Subscription the customer has, Ended ones included."""
        ...

    async def has_open_subscription_checkout(self, *, customer_id: str) -> bool: ...

    async def has_pending_checkout(self, *, customer_id: str) -> bool: ...

    async def has_unsettled_invoices(self, *, customer_id: str) -> bool:
        """Whether any customer invoice still requires settlement, including an older debt."""
        ...

    async def has_owed_invoices(self, *, customer_id: str) -> bool:
        """Whether any finalized invoice is still owed; a draft, such as a renewal's, isn't."""
        ...

    async def cancel_subscription(self, *, subscription_id: str) -> None:
        """Cancel a Subscription now, so it Ends and can never run."""
        ...

    async def defer_renewal(
        self, *, subscription_id: str, target: datetime, operation_id: str
    ) -> None: ...

    async def cancel_renewal(self, *, subscription_id: str, ends_at: datetime) -> None: ...

    async def end_trial(self, *, subscription_id: str) -> Optional[str]:
        """
        End a trialing Subscription's Trial now: the provider charges the first period at once and
        moves the billing cycle anchor to now. A failed charge leaves it past due, not an error.

        Returns the provider's page where the User authenticates the first charge when it waits
        for that (3D Secure), else None. Repeating the update after the Trial leaves its dates
        and invoice unchanged. An error can follow a successful update; the caller must sync.
        """
        ...

    def verify_webhook(self, *, payload: bytes, signature: str) -> WebhookEvent:
        """Verify a webhook payload and its signature, or raise `WebhookSignatureError`."""
        ...

    async def get_one_off_price(self, key: str) -> Optional[OneOffPrice]:
        """The active one-off price with lookup key `key`, or None when the provider has none."""
        ...

    async def create_top_up_checkout(
        self, *, customer_id: str, price_id: str, user_id: str
    ) -> CheckoutSession:
        """A hosted Checkout that takes one payment for one Top-up."""
        ...

    async def list_top_ups(self, *, customer_id: str) -> list[TopUpPurchase]:
        """Every paid Top-up Checkout of the customer, refunded and disputed ones included."""
        ...

    async def get_charge_customer(self, *, charge_id: str) -> Optional[str]:
        """The customer a charge belongs to, for events that name only the charge."""
        ...
