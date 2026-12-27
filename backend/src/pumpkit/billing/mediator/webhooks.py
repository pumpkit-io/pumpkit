"""Handles Stripe webhooks in one transaction per event."""

from datetime import datetime
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
from pumpkit.auth.models import User
from pumpkit.billing import coupon_operations, paid_signups, plan_changes, service
from pumpkit.billing.gateway import BillingGateway, WebhookEvent, WebhookSignatureError
from pumpkit.billing.mediator.paid_signup_requests import recover_paid_signup
from pumpkit.billing.models import TopUp
from pumpkit.core.analytics import posthog_client
from pumpkit.core.errors import BadRequestError
from pumpkit.core.logging import logger
from pumpkit.core.time import Clock, as_utc


async def handle_webhook(
    db: AsyncSession,
    gateway: BillingGateway,
    payload: bytes,
    signature: Optional[str],
    clock: Clock,
) -> None:
    """Deduplicate and sync a nudge before recovering paid signups from durable checkpoints.

    Replays skip ordinary sync but still recover signups after an interrupted checkpoint.
    """
    now = clock()
    if not signature:
        raise BadRequestError("Missing Stripe signature header.")

    try:
        event = gateway.verify_webhook(payload=payload, signature=signature)
    except WebhookSignatureError:
        logger.warning("Rejected a Stripe webhook that failed verification", exc_info=True)
        raise BadRequestError("Invalid signature.")

    try:
        is_new = await service.try_record_event(db, event_id=event.id, event_type=event.type)
        if not is_new:
            logger.info("Ignoring replayed Stripe event %s (%s)", event.id, event.type)
            await db.rollback()
            added = []
        else:
            added = await _dispatch_event(db, gateway, event, now=now)
            await db.commit()
    except Exception:
        await db.rollback()
        raise
    if _is_subscription_nudge(event) and event.customer_id:
        user = await users_service.get_user_by_stripe_customer_id(db, event.customer_id)
        if user:
            operations = await paid_signups.pending(db, user_id=user.id)
            for signup in operations:
                await recover_paid_signup(db, gateway, user=user, operation=signup, clock=clock)
    for top_up in added:
        if as_utc(top_up.expires_at) > now:
            posthog_client.capture("top_up_added", distinct_id=top_up.user_id)


# The events that say a customer's Top-ups may have changed: one paid, refunded or disputed.
_TOP_UP_NUDGES = {
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
    "charge.refunded",
    "charge.dispute.created",
}


def _is_subscription_nudge(event: WebhookEvent) -> bool:
    """Whether the event says a customer's Subscriptions may have changed."""
    return (
        event.type.startswith("customer.subscription.")
        or event.type == "checkout.session.completed"
    )


async def _dispatch_event(
    db: AsyncSession, gateway: BillingGateway, event: WebhookEvent, *, now: datetime
) -> list[TopUp]:
    """
    Act on a verified, first-seen Stripe event; returns the Top-ups it added not already removed.
    Must not commit.
    """
    syncs_subscriptions = _is_subscription_nudge(event)
    syncs_top_ups = event.type in _TOP_UP_NUDGES
    if not (syncs_subscriptions or syncs_top_ups):
        logger.info("Unhandled Stripe webhook event type: %s (event_id=%s)", event.type, event.id)
        return []
    customer_id = event.customer_id
    if customer_id is None and event.charge_id is not None:
        customer_id = await gateway.get_charge_customer(charge_id=event.charge_id)
    if customer_id is None:
        logger.error("Stripe %s event names no customer (event_id=%s)", event.type, event.id)
        return []
    user = await _locked_customer(db, customer_id=customer_id, event_id=event.id)
    if user is None:
        return []
    if syncs_subscriptions:
        await service.sync_customer(db, gateway, user_id=user.id, customer_id=customer_id)
        for change in await plan_changes.pending(db, user_id=user.id):
            await plan_changes.reconcile(
                db, gateway, user=user, operation=change, clock=lambda: now, mutate=False
            )
        for operation in await coupon_operations.pending(db, user_id=user.id):
            await coupon_operations.reconcile(
                db, gateway, user=user, operation=operation, clock=lambda: now, mutate=False
            )
    if syncs_top_ups:
        return await service.sync_top_ups(db, gateway, user_id=user.id, customer_id=customer_id)
    return []


async def _locked_customer(db: AsyncSession, *, customer_id: str, event_id: str) -> Optional[User]:
    """
    The customer's User, locked across the Stripe calls that follow, so webhooks for one
    customer run one after another and none can write an older state last.
    """
    user = await users_service.get_user_by_stripe_customer_id(db, customer_id)
    if user is None:
        logger.error(
            "Stripe webhook for unknown customer (event_id=%s, customer_id=%s)",
            event_id,
            customer_id,
        )
        return None
    await users_service.lock_user(db, user)
    return user
