"""The Stripe parameters a Checkout is created with, for either seller."""

from datetime import datetime
from typing import Any, Optional
from urllib.parse import urlsplit

from stripe.params.checkout import SessionCreateParams as CheckoutSessionCreateParams

from pumpkit.core.config import BILLING_PAGE, settings


def checkout_parameters(
    *,
    kind: str,
    customer_id: str,
    user_id: str,
    price_id: str,
    trial_days: Optional[int] = None,
    operation_id: Optional[str] = None,
    first_payment_at: Optional[datetime] = None,
    expires_at: Optional[datetime] = None,
    seller_managed: Optional[bool] = None,
    billing_return_url: Optional[str] = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "mode": "payment" if kind == "top_up" else "subscription",
        "customer": customer_id,
        "client_reference_id": user_id,
        "line_items": [{"price": price_id, "quantity": 1}],
        **seller_params(seller_managed),
    }
    if kind == "subscription":
        params.update(
            success_url=settings.stripe_checkout_success_url(),
            cancel_url=settings.stripe_checkout_cancel_url(),
            allow_promotion_codes=True,
        )
        if trial_days is not None:
            params["subscription_data"] = {"trial_period_days": trial_days}
    elif kind == "top_up":
        params.update(
            metadata=dict(TOP_UP_METADATA),
            success_url=settings.stripe_top_up_success_url(),
            cancel_url=settings.billing_page_url(),
        )
    else:
        if first_payment_at is None or expires_at is None or operation_id is None:
            raise ValueError("Paid signup parameters are incomplete")
        metadata = {"pumpkit_paid_signup": operation_id}
        params.update(
            metadata=metadata,
            subscription_data={
                "trial_end": int(first_payment_at.timestamp()),
                "metadata": metadata,
            },
            expires_at=int(expires_at.timestamp()),
            success_url=billing_return_url or settings.billing_page_url(),
            cancel_url=billing_return_url or settings.billing_page_url(),
        )
    return params


def legacy_paid_signup_parameters_match(
    parameters: dict[str, Any],
    *,
    user_id: str,
    customer_id: str,
    operation_id: str,
    offer: dict,
) -> bool:
    try:
        managed = parameters["managed_payments"]["enabled"]
        destination = parameters["success_url"]
        if not isinstance(managed, bool) or not isinstance(destination, str):
            return False
        parsed = urlsplit(destination)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.path != BILLING_PAGE
            or parsed.query
            or parsed.fragment
        ):
            return False
        expected = checkout_parameters(
            kind="arranged_paid_signup",
            customer_id=customer_id,
            user_id=user_id,
            operation_id=operation_id,
            price_id=offer["price_id"],
            first_payment_at=datetime.fromisoformat(offer["first_payment_at"]),
            expires_at=datetime.fromisoformat(offer["checkout_expires_at"]),
            seller_managed=managed,
            billing_return_url=destination,
        )
        return parameters == expected
    except (KeyError, TypeError, ValueError):
        return False


# Marks the Checkouts that buy a Top-up among a customer's Checkouts.
TOP_UP_METADATA = {"pumpkit_purchase": "top_up"}


def seller_params(managed: Optional[bool] = None) -> CheckoutSessionCreateParams:
    """Seller-specific Checkout parameters, including frozen historical inputs."""
    managed_payments = settings.STRIPE_MANAGED_PAYMENTS if managed is None else managed
    if managed_payments:
        # Stripe collects tax, VAT IDs and the address itself, and refuses the settings below.
        return {"managed_payments": {"enabled": True}}
    return {
        "automatic_tax": {"enabled": True},
        "tax_id_collection": {"enabled": True},
        "customer_update": {"address": "auto", "name": "auto"},
        # Stripe turns Managed Payments on by default for new accounts, so seller mode turns it off.
        "managed_payments": {"enabled": False},
    }
