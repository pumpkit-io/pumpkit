"""Previews, redeems and recovers Coupons."""

import hashlib
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
from pumpkit.auth.models import User
from pumpkit.billing import (
    coupon_operations,
    coupon_preview,
    coupon_redemption,
    coupon_service,
    service,
)
from pumpkit.billing.gateway import BillingGateway, SubscriptionState
from pumpkit.billing.models import Coupon, CouponOperation
from pumpkit.billing.schemas import (
    CouponPreviewResponse,
    CouponRedemptionRequest,
    CouponRedemptionResponse,
)
from pumpkit.core.config import settings
from pumpkit.core.errors import ConflictError, RefusedError
from pumpkit.core.rate_limit import hit_user_limit
from pumpkit.core.time import Clock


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
