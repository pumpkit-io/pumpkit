import hashlib
from datetime import datetime
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
from pumpkit.auth.models import User
from pumpkit.billing import (
    coupon_operations,
    coupon_preview,
    coupon_redemption,
    coupon_service,
    paid_signups,
    plan_changes,
    purchase_availability,
    service,
)
from pumpkit.billing.gateway import (
    BillingGateway,
    BillingProviderError,
    SubscriptionState,
    WebhookEvent,
    WebhookSignatureError,
)
from pumpkit.billing.mediator.checkout import (
    create_checkout_session,
    create_top_up_checkout,
    dispatch_paid_signup,
    ensure_stripe_customer,
)
from pumpkit.billing.mediator.plan_catalog import list_plans
from pumpkit.billing.models import Coupon, CouponOperation, PaidSignup, PlanChange, TopUp
from pumpkit.billing.schemas import (
    BillingMeResponse,
    BillingPortalResponse,
    BillingSubscriptionResponse,
    CouponPreviewResponse,
    CouponRedemptionRequest,
    CouponRedemptionResponse,
    FreeAccessCoverageResponse,
    PaidSignupPreviewResponse,
    PaidSignupRequest,
    PaidSignupResponse,
    PlanChangePreviewResponse,
    PlanChangeRequest,
    PlanChangeResponse,
)
from pumpkit.core.analytics import posthog_client
from pumpkit.core.config import BILLING_PAGE, settings
from pumpkit.core.errors import (
    BadRequestError,
    ConflictError,
    NotFoundError,
    RefusalError,
    RefusedError,
)
from pumpkit.core.logging import logger
from pumpkit.core.rate_limit import hit_user_limit
from pumpkit.core.schemas import LinkToolResponse
from pumpkit.core.time import Clock, as_utc, system_clock

__all__ = [
    "FirstChargeFailed",
    "FirstChargeNeedsAuthentication",
    "cancel_renewal",
    "create_billing_portal_session",
    "create_checkout_session",
    "create_paid_signup",
    "create_plan_change",
    "create_top_up_checkout",
    "get_billing_me",
    "handle_webhook",
    "list_plans",
    "lookup_coupon_redemption",
    "lookup_paid_signup",
    "lookup_plan_change",
    "preview_coupon",
    "preview_paid_signup",
    "preview_plan_change",
    "redeem_coupon",
    "subscribe_now",
    "subscription_link",
]


async def get_billing_me(
    db: AsyncSession, user: User, now: Optional[datetime] = None
) -> BillingMeResponse:
    """
    What the User holds and may do, from Pumpkit's copy only: never a call to
    the billing provider, so it reflects the last sync (ADR 0004).
    """
    moment = now or system_clock()
    entitlement = await service.get_entitlement(db, user_id=user.id, now=moment)
    subscription = entitlement.subscription
    offer = await service.get_subscription_offer(db, user_id=user.id, now=moment)
    free = entitlement.free_access
    if free and free.ends_at <= moment:
        free = None
    current = free.grant_at(moment) if free and free.starts_at <= moment else None
    pending_operations = await coupon_operations.pending(db, user_id=user.id)
    signup_operations = await paid_signups.pending(db, user_id=user.id)
    changes = await plan_changes.pending(db, user_id=user.id)
    return BillingMeResponse(
        pending_plan_change_id=changes[0].operation_id if changes else None,
        may_change_plan=bool(
            coupon_service.coupons_available(settings)
            and free
            and subscription
            and subscription.cancel_at is None
            and not pending_operations
            and not signup_operations
            and not changes
        ),
        future_plan=await plan_changes.future_plan(
            db, subscription=subscription, ends_at=free.ends_at
        )
        if free and subscription and subscription.cancel_at is None
        else None,
        pending_paid_signup_id=signup_operations[0].operation_id if signup_operations else None,
        may_arrange_paid_signup=bool(
            coupon_service.coupons_available(settings)
            and free
            and paid_signups.arrangeable(free.ends_at, now=moment)
            and not subscription
            and not pending_operations
            and not signup_operations
            and not changes
        ),
        pending_coupon_operation=bool(pending_operations),
        pending_coupon_operation_id=pending_operations[0].operation_id
        if pending_operations
        else None,
        coupon_deferral=bool(free and subscription),
        free_access=FreeAccessCoverageResponse(
            months=free.months,
            starts_at=free.starts_at,
            ends_at=free.ends_at,
            current_starts_at=as_utc(current.starts_at) if current else None,
            current_ends_at=as_utc(current.ends_at) if current else None,
            queued_starts_at=free.starts_at
            if current is None
            else as_utc(current.ends_at)
            if as_utc(current.ends_at) < free.ends_at
            else None,
        )
        if free
        else None,
        subscription=(
            None
            if subscription is None
            else BillingSubscriptionResponse(
                status=subscription.status,
                plan_key=subscription.plan_key,
                current_period_end=as_utc(subscription.current_period_end)
                if subscription.current_period_end
                else None,
                cancel_at=as_utc(subscription.cancel_at) if subscription.cancel_at else None,
                introductory_trial_end=as_utc(subscription.paid_end)
                if subscription.preserved_trial
                and subscription.paid_end
                and as_utc(subscription.paid_end) > moment
                else None,
                paid_through=as_utc(subscription.paid_end)
                if not subscription.preserved_trial
                and subscription.paid_end
                and as_utc(subscription.paid_end) > moment
                else None,
            )
        ),
        purchases_available=purchase_availability.purchases_available(user),
        subscribed=entitlement.subscribed,
        may_subscribe=offer.may_subscribe,
        trial_days=offer.trial_days,
    )


def subscription_link() -> LinkToolResponse:
    """Where the User manages their Subscription, unless the Instance sells no Plans."""
    if not service.sells_plans():
        return LinkToolResponse(
            message="This instance sells no plans: you can use all of Pumpkit without a "
            "subscription.",
            url=None,
        )
    url = settings.billing_page_url()
    return LinkToolResponse(
        message=f"Manage your subscription on the Settings page: {url}", url=url
    )


class FirstChargeFailed(RefusalError):
    """Subscribing now ended the Trial, but the provider couldn't charge the first period."""

    status_code = 402


class FirstChargeNeedsAuthentication(FirstChargeFailed):
    """The first charge waits for the User to authenticate it on the provider's page, `url`."""

    def __init__(self, detail: str, *, url: str) -> None:
        super().__init__(detail)
        self.url = url

    def response_body(self) -> dict[str, Any]:
        return {**super().response_body(), "code": "PAYMENT_NEEDS_AUTHENTICATION", "url": self.url}


async def subscribe_now(
    db: AsyncSession, gateway: BillingGateway, user: User, clock: Clock = system_clock
) -> BillingMeResponse:
    """Hold the User lock through immediate payment so accepted coupon intent cannot race it."""
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    if not user.stripe_customer_id:
        raise _not_trialing()
    customer_id = user.stripe_customer_id
    await service.sync_customer(db, gateway, user_id=user.id, customer_id=customer_id)
    subscription = await service.get_user_subscription(db, user_id=user.id)
    await coupon_operations.require_settled(db, user_id=user.id)
    if await service.get_free_access(db, user_id=user.id, now=clock()):
        raise ConflictError("Your coupon free access must finish before any immediate payment.")
    if (
        subscription is None
        or subscription.status != "trialing"
        or subscription.cancel_at is not None
        and as_utc(subscription.cancel_at) <= clock()
    ):
        # Keep the provider sync when refusing without releasing a lock before a mutation.
        await db.commit()
        raise _not_trialing()

    authentication_url = None
    provider_error = None
    try:
        authentication_url = await gateway.end_trial(
            subscription_id=subscription.stripe_subscription_id
        )
    except BillingProviderError as error:
        provider_error = error
    await users_service.lock_user(db, user)
    await service.sync_customer(db, gateway, user_id=user.id, customer_id=customer_id)
    await db.commit()
    if subscription.status == "active":
        return await get_billing_me(db, user)
    if provider_error is not None and subscription.status != "past_due":
        raise provider_error
    if authentication_url is not None:
        raise FirstChargeNeedsAuthentication(
            "Your trial has ended, but your bank needs you to confirm the first payment. "
            "Confirm it on Stripe's invoice page.",
            url=authentication_url,
        )
    raise FirstChargeFailed(
        "Your trial has ended, but the first payment didn't go through. "
        "Open billing to complete or update your payment.",
        fix_page=BILLING_PAGE,
    )


def _not_trialing() -> ConflictError:
    return ConflictError("You're not in a trial, so there's no trial to end.")


async def create_billing_portal_session(
    db: AsyncSession,
    gateway: BillingGateway,
    user: User,
    clock: Clock = system_clock,
) -> BillingPortalResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    await coupon_operations.require_settled(db, user_id=user.id)
    customer_id = await ensure_stripe_customer(db, gateway, user)
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    await coupon_operations.require_settled(db, user_id=user.id)
    free = await service.get_free_access(db, user_id=user.id, now=clock())
    if free and not coupon_service.coupons_available(settings):
        raise ConflictError("Use Cancel renewal to keep your paid and free time.")
    url = await gateway.create_portal_url(
        customer_id=customer_id, restricted=bool(free or coupon_service.coupons_available(settings))
    )
    return BillingPortalResponse(url=url)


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
                await _recover_paid_signup(db, gateway, user=user, operation=signup, clock=clock)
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


async def preview_coupon(
    db: AsyncSession, gateway: BillingGateway, user: User, *, code: str, now: datetime
) -> CouponPreviewResponse:
    if not coupon_service.coupons_available(settings):
        raise RefusedError("Coupons are unavailable on this instance.")
    hit_user_limit("check coupon", user.id, "10/minute")
    try:
        coupon_service.validate_offers(
            await gateway.list_plans(settings.BILLING_PLAN_KEYS), config=settings
        )
    except coupon_service.CouponCommandError as exc:
        raise ConflictError(
            "The coupon offer is unavailable. Try again later or contact its sender."
        ) from exc
    if user.stripe_customer_id and await gateway.has_pending_checkout(
        customer_id=user.stripe_customer_id
    ):
        raise ConflictError(
            "You have a pending paid checkout. Finish it, let it expire, or contact support to cancel it before using a coupon."
        )
    if user.stripe_customer_id and await gateway.has_unsettled_invoices(
        customer_id=user.stripe_customer_id
    ):
        raise ConflictError(
            "Resolve your outstanding or processing payment in the billing portal before using a coupon."
        )
    subscriptions = (
        await gateway.list_subscriptions(customer_id=user.stripe_customer_id)
        if user.stripe_customer_id
        else []
    )
    return await coupon_preview.preview(
        db, user=user, subscriptions=subscriptions, now=now, code=code
    )


async def redeem_coupon(
    db: AsyncSession,
    gateway: BillingGateway,
    user: User,
    *,
    request: CouponRedemptionRequest,
    clock: Clock,
) -> CouponRedemptionResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    operation = await coupon_operations.find(db, user_id=user.id, operation_id=request.operation_id)
    if operation is not None:
        if (
            operation.revision_digest
            != hashlib.sha256(request.revision.get_secret_value().encode()).hexdigest()
        ):
            raise ConflictError(
                "This operation was used for another coupon offer. Check its result."
            )
        return await _recover_coupon_operation(
            db, gateway, user=user, operation=operation, clock=clock
        )
    await coupon_operations.require_settled(db, user_id=user.id)
    existing = await coupon_redemption.find_result(
        db, user_id=user.id, operation_id=request.operation_id
    )
    if existing is not None:
        if (
            existing.revision_digest
            != hashlib.sha256(request.revision.get_secret_value().encode()).hexdigest()
        ):
            raise ConflictError(
                "This operation was used for another coupon offer. Check its result."
            )
        return coupon_redemption.result(existing)
    signed = coupon_redemption.decode(
        request.revision.get_secret_value(), user_id=user.id, now=clock()
    )
    coupon = await coupon_redemption.lock_coupon(db, signed.coupon_id)
    current, subscriptions = await _preview_locked_coupon(
        db, gateway, user, coupon=coupon, clock=clock
    )
    signed = coupon_redemption.decode(
        request.revision.get_secret_value(), user_id=user.id, now=clock()
    )
    current_signed = coupon_redemption.decode(current.revision, user_id=user.id, now=clock())
    if signed.state != current_signed.state:
        raise ConflictError("The coupon offer has changed. Check the code and review it again.")
    coupon_redemption.require_same_offer(signed, current, request)
    state = await coupon_operations.deferrable_state(
        db, user_id=user.id, subscriptions=subscriptions, now=clock()
    )
    if state is not None:
        assert user.stripe_customer_id is not None
        operation = await coupon_operations.prepare(
            db,
            user=user,
            coupon=coupon,
            offer=current,
            request=request,
            state=state,
            now=current_signed.issued_at,
        )
        if current.next_payment_at is not None:
            # Accepted intent must survive a lost provider response before any deferral is attempted.
            await db.commit()
            user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
        return await _recover_coupon_operation(
            db, gateway, user=user, operation=operation, clock=clock
        )
    access = await coupon_redemption.grant(
        db, user=user, coupon=coupon, offer=current, request=request, now=current_signed.issued_at
    )
    response = coupon_redemption.result(access)
    await db.commit()
    return response


async def _preview_locked_coupon(
    db: AsyncSession, gateway: BillingGateway, user: User, *, coupon: Coupon, clock: Clock
) -> tuple[CouponPreviewResponse, list[SubscriptionState]]:
    if not coupon_service.coupons_available(settings):
        raise RefusedError("Coupons are unavailable on this instance.")
    try:
        coupon_service.validate_offers(
            await gateway.list_plans(settings.BILLING_PLAN_KEYS), config=settings
        )
    except coupon_service.CouponCommandError as exc:
        raise ConflictError("The coupon offer is unavailable. Try again later.") from exc
    if user.stripe_customer_id and await gateway.has_pending_checkout(
        customer_id=user.stripe_customer_id
    ):
        raise ConflictError(
            "You have a pending paid checkout. Finish it, let it expire, or contact support to cancel it before using a coupon."
        )
    if user.stripe_customer_id and await gateway.has_unsettled_invoices(
        customer_id=user.stripe_customer_id
    ):
        raise ConflictError("Resolve your outstanding or processing payment before using a coupon.")
    subscriptions = (
        await gateway.list_subscriptions(customer_id=user.stripe_customer_id)
        if user.stripe_customer_id
        else []
    )
    if user.stripe_customer_id:
        await service.sync_customer(
            db, gateway, user_id=user.id, customer_id=user.stripe_customer_id
        )
    return await coupon_preview.preview(
        db, user=user, subscriptions=subscriptions, now=clock(), coupon=coupon
    ), subscriptions


async def lookup_coupon_redemption(
    db: AsyncSession, gateway: BillingGateway, user: User, *, operation_id: str, clock: Clock
) -> CouponRedemptionResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    operation = await coupon_operations.find(db, user_id=user.id, operation_id=operation_id)
    if operation is None:
        return await coupon_redemption.lookup(db, user_id=user.id, operation_id=operation_id)
    return await _recover_coupon_operation(db, gateway, user=user, operation=operation, clock=clock)


async def _recover_coupon_operation(
    db: AsyncSession,
    gateway: BillingGateway,
    *,
    user: User,
    operation: CouponOperation,
    clock: Clock,
) -> CouponRedemptionResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    refreshed = await coupon_operations.find(
        db, user_id=user.id, operation_id=operation.operation_id
    )
    assert refreshed is not None
    operation = refreshed
    answer = await coupon_operations.reconcile(
        db, gateway, user=user, operation=operation, clock=clock, mutate=False
    )
    if operation.status == "pending" and operation.claim_id is not None:
        prior_unknown = operation.attempted_at is not None
        operation.attempted_at = operation.attempted_at or clock()
        operation.dispatch_count += 1
        dispatch_count = operation.dispatch_count
        # Dispatch uncertainty must survive process loss; a newer owner invalidates this generation.
        await db.commit()
        user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
        refreshed = await coupon_operations.find(
            db, user_id=user.id, operation_id=operation.operation_id
        )
        assert refreshed is not None
        operation = refreshed
        if operation.status != "pending" or operation.dispatch_count != dispatch_count:
            return coupon_operations.response(operation)
        answer = await coupon_operations.reconcile(
            db,
            gateway,
            user=user,
            operation=operation,
            clock=clock,
            dispatch=True,
            prior_unknown=prior_unknown,
        )
    await db.commit()
    return answer


async def cancel_renewal(
    db: AsyncSession, gateway: BillingGateway, user: User, *, clock: Clock
) -> BillingMeResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    await coupon_operations.require_settled(db, user_id=user.id)
    free = await service.get_free_access(db, user_id=user.id, now=clock())
    if not user.stripe_customer_id or (not free and not coupon_service.coupons_available(settings)):
        raise ConflictError("Manage your subscription in billing.")
    await service.sync_customer(db, gateway, user_id=user.id, customer_id=user.stripe_customer_id)
    subscription = await service.get_user_subscription(db, user_id=user.id)
    if subscription is None:
        raise ConflictError("Your subscription has already ended.")
    if not subscription.cancel_at:
        ends_at = free.ends_at if free else subscription.current_period_end
        if ends_at is None or as_utc(ends_at) <= clock():
            raise ConflictError("Your subscription has no remaining renewable coverage.")
        await gateway.cancel_renewal(
            subscription_id=subscription.stripe_subscription_id, ends_at=as_utc(ends_at)
        )
        await service.sync_customer(
            db, gateway, user_id=user.id, customer_id=user.stripe_customer_id
        )
    await db.commit()
    return await get_billing_me(db, user, now=clock())


async def preview_paid_signup(
    db: AsyncSession, gateway: BillingGateway, user: User, *, plan_key: str, clock: Clock
) -> PaidSignupPreviewResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    return await paid_signups.preview(db, gateway, user=user, plan_key=plan_key, now=clock())


async def create_paid_signup(
    db: AsyncSession,
    gateway: BillingGateway,
    user: User,
    *,
    request: PaidSignupRequest,
    clock: Clock,
) -> PaidSignupResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    try:
        operation = await paid_signups.find(db, user_id=user.id, operation_id=request.operation_id)
    except NotFoundError:
        purchase_availability.require_purchases_available(user)
        operation = await paid_signups.prepare(db, gateway, user=user, request=request, now=clock())
        # Accepted plan, date and paid consent must survive every subsequent provider write.
        await db.commit()
    if (
        operation.revision_digest
        != hashlib.sha256(request.revision.get_secret_value().encode()).hexdigest()
    ):
        raise ConflictError("This signup identifier belongs to another offer. Check its status.")
    return await _recover_paid_signup(db, gateway, user=user, operation=operation, clock=clock)


async def lookup_paid_signup(
    db: AsyncSession,
    gateway: BillingGateway,
    user: User,
    *,
    operation_id: str,
    clock: Clock,
    cancel: bool = False,
) -> PaidSignupResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    operation = await paid_signups.find(db, user_id=user.id, operation_id=operation_id)
    return await _recover_paid_signup(
        db, gateway, user=user, operation=operation, clock=clock, cancel=cancel
    )


async def _recover_paid_signup(
    db: AsyncSession,
    gateway: BillingGateway,
    *,
    user: User,
    operation: PaidSignup,
    clock: Clock,
    cancel: bool = False,
) -> PaidSignupResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    operation = await paid_signups.find(db, user_id=user.id, operation_id=operation.operation_id)
    if cancel and operation.cancel_requested_at is None:
        operation.cancel_requested_at = clock()
        # Cancellation intent must outlive provider reads and any still-running remote creation.
        await db.commit()
        user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
        operation = await paid_signups.find(
            db, user_id=user.id, operation_id=operation.operation_id
        )
    if operation.status == "pending" and not operation.customer_id:
        if cancel:
            answer = paid_signups.refuse(
                operation,
                now=clock(),
                detail="Paid signup cancelled. Your free access is unchanged.",
            )
            await db.commit()
            return answer
        try:
            if not user.stripe_customer_id:
                customers = await gateway.find_user_customers(user_id=user.id)
                if len(customers) > 1:
                    raise BillingProviderError("Multiple attributed signup customers need review")
                if customers:
                    await users_service.set_stripe_customer_id(db, user, customers[0])
            customer_id = await ensure_stripe_customer(db, gateway, user)
        except BillingProviderError:
            operation.detail = "Your billing customer is being confirmed. Retry your signup status."
            await db.commit()
            return paid_signups.response(operation)
        user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
        operation = await paid_signups.find(
            db, user_id=user.id, operation_id=operation.operation_id
        )
        if operation.status != "pending":
            return paid_signups.response(operation)
        operation.customer_id = customer_id
        # Recovery must retain the customer before its Checkout can start a Subscription independently.
        await db.commit()
        user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    operation = await paid_signups.find(db, user_id=user.id, operation_id=operation.operation_id)
    answer = await paid_signups.reconcile(
        db,
        gateway,
        user=user,
        operation=operation,
        clock=clock,
        cancel=cancel,
        create_checkout=lambda: dispatch_paid_signup(
            db, gateway, user=user, operation=operation, clock=clock
        ),
    )
    if (
        operation.status == "pending"
        and operation.cancel_requested_at is not None
        and operation.subscription_id is not None
    ):
        # Retain earned coverage and recoverable cancellation before a provider mutation can outlive its response.
        await db.commit()
        user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
        operation = await paid_signups.find(
            db, user_id=user.id, operation_id=operation.operation_id
        )
        answer = await paid_signups.reconcile(
            db, gateway, user=user, operation=operation, clock=clock, cancel_dispatch=True
        )
    await db.commit()
    return answer


async def preview_plan_change(
    db: AsyncSession, gateway: BillingGateway, user: User, *, plan_key: str, clock: Clock
) -> PlanChangePreviewResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    return await plan_changes.preview(db, gateway, user=user, plan_key=plan_key, now=clock())


async def create_plan_change(
    db: AsyncSession,
    gateway: BillingGateway,
    user: User,
    *,
    request: PlanChangeRequest,
    clock: Clock,
) -> PlanChangeResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    try:
        operation = await plan_changes.find(db, user_id=user.id, operation_id=request.operation_id)
    except NotFoundError:
        operation = await plan_changes.prepare(db, gateway, user=user, request=request, now=clock())
        # Accepted future price and exact date must survive any provider mutation.
        await db.commit()
    if (
        operation.revision_digest
        != hashlib.sha256(request.revision.get_secret_value().encode()).hexdigest()
    ):
        raise ConflictError("This operation belongs to another plan offer. Check its status.")
    return await _recover_plan_change(db, gateway, user=user, operation=operation, clock=clock)


async def lookup_plan_change(
    db: AsyncSession, gateway: BillingGateway, user: User, *, operation_id: str, clock: Clock
) -> PlanChangeResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    operation = await plan_changes.find(db, user_id=user.id, operation_id=operation_id)
    return await _recover_plan_change(db, gateway, user=user, operation=operation, clock=clock)


async def _recover_plan_change(
    db: AsyncSession, gateway: BillingGateway, *, user: User, operation: PlanChange, clock: Clock
) -> PlanChangeResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    operation = await plan_changes.find(db, user_id=user.id, operation_id=operation.operation_id)
    answer = await plan_changes.reconcile(
        db, gateway, user=user, operation=operation, clock=clock, mutate=False
    )
    if operation.status == "pending":
        prior_unknown = operation.attempted_at is not None
        operation.attempted_at = operation.attempted_at or clock()
        operation.dispatch_count += 1
        dispatch_count = operation.dispatch_count
        # Keep uncertainty before dispatch; a newer claim makes this owner stale even if it never sent.
        await db.commit()
        user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
        operation = await plan_changes.find(
            db, user_id=user.id, operation_id=operation.operation_id
        )
        if operation.status != "pending" or operation.dispatch_count != dispatch_count:
            return plan_changes.response(operation)
        answer = await plan_changes.reconcile(
            db,
            gateway,
            user=user,
            operation=operation,
            clock=clock,
            dispatch=True,
            prior_unknown=prior_unknown,
        )
    await db.commit()
    return answer
