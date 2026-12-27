"""Previews, creates and recovers paid signups."""

import hashlib

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
from pumpkit.auth.models import User
from pumpkit.billing import paid_signups, purchase_availability
from pumpkit.billing.gateway import BillingGateway, BillingProviderError
from pumpkit.billing.mediator.checkout import dispatch_paid_signup, ensure_stripe_customer
from pumpkit.billing.models import PaidSignup
from pumpkit.billing.schemas import PaidSignupPreviewResponse, PaidSignupRequest, PaidSignupResponse
from pumpkit.core.errors import ConflictError, NotFoundError
from pumpkit.core.time import Clock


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
    return await recover_paid_signup(db, gateway, user=user, operation=operation, clock=clock)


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
    return await recover_paid_signup(
        db, gateway, user=user, operation=operation, clock=clock, cancel=cancel
    )


async def recover_paid_signup(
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
