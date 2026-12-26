"""Reads Stripe objects, as dicts, into the port's plain data."""

from datetime import datetime, timezone
from typing import Any, Optional, cast, get_args

from pumpkit.billing.gateway.checkout_parameters import TOP_UP_METADATA
from pumpkit.billing.gateway.errors import BillingProviderError, WebhookSignatureError
from pumpkit.billing.gateway.types import (
    HostedCheckout,
    OneOffPrice,
    PaidSignupCheckout,
    Plan,
    SubscriptionState,
    TopUpPurchase,
    WebhookEvent,
)
from pumpkit.billing.subscription_status import SubscriptionStatus


def hosted_checkout(data: dict[str, Any]) -> HostedCheckout:
    if not all(
        isinstance(data.get(key), str) for key in ["id", "status", "mode", "payment_status"]
    ):
        raise BillingProviderError("Checkout response is incomplete")
    if not isinstance(data.get("livemode"), bool):
        raise BillingProviderError("Checkout account mode could not be established")
    if data.get("client_reference_id") is not None and not isinstance(
        data["client_reference_id"], str
    ):
        raise BillingProviderError("Checkout reference is invalid")
    metadata = data.get("metadata") or {}
    if not isinstance(metadata, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in metadata.items()
    ):
        raise BillingProviderError("Checkout attribution is invalid")
    for key in ["success_url", "cancel_url", "url"]:
        if data.get(key) is not None and not isinstance(data[key], str):
            raise BillingProviderError("Checkout destination is invalid")
    managed = data.get("managed_payments")
    if not isinstance(managed, dict) or not isinstance(managed.get("enabled"), bool):
        raise BillingProviderError("Checkout seller could not be established")
    return HostedCheckout(
        id=data["id"],
        status=data["status"],
        customer_id=object_id(data.get("customer")),
        user_id=data.get("client_reference_id"),
        mode=data["mode"],
        payment_status=data["payment_status"],
        success_url=data.get("success_url") or "",
        cancel_url=data.get("cancel_url") or "",
        metadata=data.get("metadata") or {},
        managed_payments=managed["enabled"],
        url=data.get("url"),
        subscription_id=object_id(data.get("subscription")),
        livemode=data["livemode"],
    )


def plan_from_price(price: dict[str, Any]) -> Optional[Plan]:
    """A Stripe price as a Plan, or None when it can't be one (not recurring, no flat amount)."""
    recurring = price.get("recurring")
    if not price.get("lookup_key") or not recurring or price.get("unit_amount") is None:
        return None
    product = price.get("product")
    if not isinstance(product, dict) or product.get("deleted"):
        product = {}
    return Plan(
        key=price["lookup_key"],
        price_id=price["id"],
        product_name=product.get("name") or price.get("nickname") or price["lookup_key"],
        amount=price["unit_amount"],
        currency=price["currency"],
        interval=recurring["interval"],
        interval_count=recurring.get("interval_count") or 1,
    )


def _first_item(subscription: dict[str, Any]) -> dict[str, Any]:
    """A Stripe subscription's first item, or an empty one when it has none."""
    items = (subscription.get("items") or {}).get("data") or []
    return items[0] if items else {}


def _timestamp(seconds: int) -> datetime:
    """A Stripe timestamp (Unix seconds) as an aware UTC datetime."""
    return datetime.fromtimestamp(seconds, tz=timezone.utc)


def _optional_timestamp(seconds: Optional[int]) -> Optional[datetime]:
    return _timestamp(seconds) if seconds else None


def subscription_state(subscription: dict[str, Any]) -> SubscriptionState:
    """A Stripe subscription as plain data, or `BillingProviderError` when it can't be one."""
    status = subscription.get("status")
    if status not in get_args(SubscriptionStatus):
        raise BillingProviderError(f"Stripe subscription has an unknown status: {status!r}")
    first_item = _first_item(subscription)
    price = first_item.get("price")
    if not isinstance(price, dict):
        price = {"id": price} if isinstance(price, str) else {}
    price = cast(dict[str, Any], price)
    # Current Stripe API versions put the period end on the subscription items.
    period_end = subscription.get("current_period_end") or first_item.get("current_period_end")
    # Flexible billing mode records a cancellation as `cancel_at`, the older way as a flag.
    cancel_at = subscription.get("cancel_at") or (
        period_end if subscription.get("cancel_at_period_end") else None
    )
    return SubscriptionState(
        id=subscription["id"],
        status=cast(SubscriptionStatus, status),
        price_id=price.get("id"),
        plan_key=price.get("lookup_key"),
        current_period_end=_optional_timestamp(period_end),
        created_at=_timestamp(subscription["created"]),
        cancel_at=_optional_timestamp(cancel_at),
        trial_start=_optional_timestamp(subscription.get("trial_start")),
        trial_end=_optional_timestamp(subscription.get("trial_end")),
        billing_cycle_anchor=_optional_timestamp(subscription.get("billing_cycle_anchor")),
        has_pending_update=subscription.get("pending_update") is not None,
        schedule_id=object_id(subscription.get("schedule")),
        item_id=first_item.get("id"),
        item_count=len(subscription.get("items", {}).get("data", []))
        if not subscription.get("items", {}).get("has_more") and first_item.get("quantity") == 1
        else 0,
        interval=price.get("recurring", {}).get("interval"),
        interval_count=price.get("recurring", {}).get("interval_count"),
        billing_mode=(subscription.get("billing_mode") or {}).get("type"),
        current_period_start=_optional_timestamp(
            first_item.get("current_period_start") or subscription.get("current_period_start")
        ),
        paused=bool(subscription.get("pause_collection")),
        coupon_operation=subscription.get("metadata", {}).get("pumpkit_coupon_operation"),
        paid_signup_operation=subscription.get("metadata", {}).get("pumpkit_paid_signup"),
        plan_change_operation=subscription.get("metadata", {}).get("pumpkit_plan_change"),
        paid_current_period=_paid_current_period(subscription, first_item),
        latest_invoice_status=(
            subscription["latest_invoice"].get("status") or "unknown"
            if isinstance(subscription.get("latest_invoice"), dict)
            else "unknown"
            if subscription.get("latest_invoice")
            else None
        ),
    )


def paid_signup_checkout(session: dict[str, Any]) -> PaidSignupCheckout:
    customer = object_id(session.get("customer"))
    operation = session.get("metadata", {}).get("pumpkit_paid_signup")
    if not customer or not operation or session.get("mode") != "subscription":
        raise BillingProviderError("Stripe returned an unrelated paid signup Checkout")
    return PaidSignupCheckout(
        id=session["id"],
        customer_id=customer,
        operation_id=operation,
        status=session.get("status", "unknown"),
        url=session.get("url"),
        subscription_id=object_id(session.get("subscription")),
    )


def _paid_current_period(subscription: dict[str, Any], item: dict[str, Any]) -> bool:
    invoice = subscription.get("latest_invoice")
    if (
        not isinstance(invoice, dict)
        or invoice.get("status") != "paid"
        or invoice.get("amount_paid", 0) <= 0
        or invoice.get("amount_remaining", 0) != 0
    ):
        return False
    start = item.get("current_period_start") or subscription.get("current_period_start")
    end = item.get("current_period_end") or subscription.get("current_period_end")
    return bool(
        start
        and end
        and any(
            line.get("period", {}).get("start") == start
            and line.get("period", {}).get("end") == end
            and line.get("amount", 0) > 0
            and (
                line.get("subscription_item")
                or (line.get("parent") or {})
                .get("subscription_item_details", {})
                .get("subscription_item")
            )
            == item.get("id")
            for line in invoice.get("lines", {}).get("data", [])
        )
    )


def object_id(field: Any) -> Optional[str]:
    """A Stripe field that refers to another object, sent as an ID or expanded, as the ID."""
    if isinstance(field, str):
        return field
    if isinstance(field, dict):
        return field.get("id")
    return None


def one_off_price(price: dict[str, Any]) -> Optional[OneOffPrice]:
    if (
        not price.get("lookup_key")
        or price.get("type") != "one_time"
        or price.get("unit_amount") is None
    ):
        return None
    return OneOffPrice(
        key=price["lookup_key"],
        price_id=price["id"],
        amount=price["unit_amount"],
        currency=price["currency"],
    )


def top_up_purchase(session: dict[str, Any]) -> Optional[TopUpPurchase]:
    """A Checkout as a paid Top-up, or None when it buys something else or isn't paid yet."""
    metadata = session.get("metadata") or {}
    if (
        session.get("mode") != "payment"
        or metadata.get("pumpkit_purchase") != TOP_UP_METADATA["pumpkit_purchase"]
        or session.get("payment_status") != "paid"
    ):
        return None
    intent = session.get("payment_intent")
    charge = intent.get("latest_charge") if isinstance(intent, dict) else None
    if not isinstance(charge, dict):
        charge = {}
    return TopUpPurchase(
        checkout_session_id=session["id"],
        paid_at=_timestamp(charge.get("created") or session["created"]),
        reversed=bool(charge.get("amount_refunded") or charge.get("disputed")),
        charge_id=charge.get("id"),
    )


def webhook_event(event: dict[str, Any]) -> WebhookEvent:
    try:
        data_object = event["data"]["object"]
        charge = data_object.get("charge")
        return WebhookEvent(
            id=event["id"],
            type=event["type"],
            customer_id=object_id(data_object.get("customer")),
            charge_id=charge if isinstance(charge, str) else None,
        )
    except (KeyError, TypeError, AttributeError) as error:
        raise WebhookSignatureError("Webhook payload is not an event") from error
