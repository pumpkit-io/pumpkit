"""Opens Checkouts for Subscriptions and Top-ups."""

import asyncio
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
from pumpkit.auth.models import User
from pumpkit.billing import (
    checkout_coordination,
    coupon_operations,
    paid_signups,
    purchase_availability,
    service,
)
from pumpkit.billing.allowance import SETTINGS_PAGE
from pumpkit.billing.gateway import (
    BillingGateway,
    BillingProviderError,
    CheckoutNotCreated,
    CheckoutOutcomeUnknown,
    CheckoutSession,
    PaidSignupCheckout,
    checkout_parameters,
)
from pumpkit.billing.mediator.plan_catalog import top_up_price
from pumpkit.billing.models import PaidSignup
from pumpkit.billing.schemas import (
    CheckoutRequest,
    CheckoutResponse,
    TermsAcceptanceRequest,
    TopUpCheckoutRequest,
)
from pumpkit.billing.terms import TERMS_VERSION
from pumpkit.core.config import BILLING_PAGE, settings
from pumpkit.core.errors import AppError, BadRequestError, ConflictError, RefusedError
from pumpkit.core.time import Clock, as_utc, system_clock


async def ensure_stripe_customer(db: AsyncSession, gateway: BillingGateway, user: User) -> str:
    """
    Return the User's Stripe customer ID, creating the customer the first time; commits then.

    The User's row is locked across the provider call, so concurrent first calls create one
    customer. A per-User idempotency key covers what the lock can't (a failed commit, SQLite
    without row locks) for as long as Stripe keeps the key (24 hours).
    """
    await users_service.lock_user(db, user)
    if user.stripe_customer_id:
        return user.stripe_customer_id

    customer_id = await gateway.create_customer(
        email=user.email,
        name=user.display_name,
        user_id=user.id,
        idempotency_key=f"pumpkit-user-{user.id}-customer",
    )
    await users_service.set_stripe_customer_id(db, user, customer_id)
    # Sanctioned early commit: persist the customer before the next Stripe call can fail.
    await db.commit()
    return customer_id


def _require_terms_acceptance(
    acceptance: TermsAcceptanceRequest, refusal: str = "Accept the Terms to subscribe."
) -> None:
    """Raise unless the request ticks every box for the current Terms version."""
    if not (
        acceptance.accepted_terms
        and acceptance.requested_immediate_start
        and acceptance.approved_specific_clauses
        and acceptance.terms_version
    ):
        raise RefusedError(refusal)
    if acceptance.terms_version != TERMS_VERSION:
        raise ConflictError(
            "The Terms have changed. Please review the current Terms and accept them again."
        )


async def create_checkout_session(
    db: AsyncSession,
    gateway: BillingGateway,
    user: User,
    checkout_request: CheckoutRequest,
    clock: Clock = system_clock,
) -> CheckoutResponse:
    """
    Create a Stripe Checkout for one unit of a configured Plan, with a Trial if the User is eligible.

    Where the Instance has Terms (ADR 0011), a missing acceptance is a 422 and a Terms version
    other than the current one a 409; an unknown Plan key is a 400; all before any Stripe call.
    Otherwise the User's acceptance of the Terms, if any, is recorded and committed first, so
    it stands whatever Stripe does next (ADR 0010). A Plan Stripe can't resolve, or any
    gateway failure, is a 502. A User has at most one Running Subscription, so one who holds
    it gets a 409. The sync from Stripe runs first (ADR 0004), so a Subscription no webhook has
    reported still blocks the Checkout and uses up the Trial. Otherwise `incomplete`
    Subscriptions are cancelled and open Checkouts expired, so only the newest attempt can
    start a Subscription. The User's row stays locked from the sync to the new Checkout, so
    concurrent Checkouts for one User run one at a time.
    """
    purchase_availability.require_purchases_available(user)
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    await checkout_coordination.require_settled(db, user_id=user.id)
    await coupon_operations.require_settled(db, user_id=user.id)
    if await service.get_free_access(db, user_id=user.id, now=clock()):
        raise ConflictError(
            "Your free access is still running. Paid signup after free time is not available yet."
        )
    terms_apply = service.requires_terms_acceptance()
    if terms_apply:
        _require_terms_acceptance(checkout_request)
    plan_key = checkout_request.plan_key
    if plan_key not in settings.BILLING_PLAN_KEYS:
        raise BadRequestError("Unknown plan.")

    if terms_apply:
        await _record_terms_acceptance(db, user)

    plan = next((p for p in await gateway.list_plans([plan_key]) if p.key == plan_key), None)
    if plan is None:
        raise BillingProviderError(f"Configured Plan {plan_key} has no active recurring price")

    customer_id = await ensure_stripe_customer(db, gateway, user)
    # Take the User's lock again: creating the customer committed and released it.
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    await checkout_coordination.require_settled(db, user_id=user.id)
    await coupon_operations.require_settled(db, user_id=user.id)
    await service.sync_customer(db, gateway, user_id=user.id, customer_id=customer_id)
    offer = await service.get_subscription_offer(db, user_id=user.id, now=clock())
    if not offer.may_subscribe:
        # Commit before raising, or the 409 rolls back the sync of what Stripe just said.
        await db.commit()
        raise ConflictError(
            "You already have a subscription. Manage it in the billing portal.",
            fix_page=BILLING_PAGE,
        )
    for incomplete in await service.list_incomplete_subscriptions(db, user_id=user.id):
        await gateway.cancel_subscription(subscription_id=incomplete.stripe_subscription_id)
    await gateway.expire_open_checkouts(customer_id=customer_id)
    session = await _dispatch_checkout(
        db,
        gateway,
        user=user,
        kind="subscription",
        clock=clock,
        validate=lambda: _revalidate_subscription_checkout(
            db, gateway, user=user, trial_days=offer.trial_days, clock=clock
        ),
        parameters=checkout_parameters(
            kind="subscription",
            customer_id=customer_id,
            price_id=plan.price_id,
            user_id=user.id,
            trial_days=offer.trial_days,
        ),
    )
    await db.commit()
    return CheckoutResponse(url=session.url, session_id=session.id)


async def _revalidate_subscription_checkout(
    db: AsyncSession,
    gateway: BillingGateway,
    *,
    user: User,
    trial_days: Optional[int],
    clock: Clock,
) -> None:
    await service.sync_customer(
        db, gateway, user_id=user.id, customer_id=user.stripe_customer_id or ""
    )
    offer = await service.get_subscription_offer(db, user_id=user.id, now=clock())
    if not offer.may_subscribe or offer.trial_days != trial_days:
        raise ConflictError(
            "Your subscription offer changed. Review your current plan before subscribing."
        )


async def _revalidate_top_up_checkout(
    db: AsyncSession, gateway: BillingGateway, *, user: User, clock: Clock
) -> None:
    await service.sync_customer(
        db, gateway, user_id=user.id, customer_id=user.stripe_customer_id or ""
    )
    await _check_may_buy_top_up(db, user, clock())


async def _dispatch_checkout(
    db: AsyncSession,
    gateway: BillingGateway,
    *,
    user: User,
    kind: str,
    parameters: dict[str, Any],
    clock: Clock,
    operation_id: Optional[str] = None,
    validate: Optional[Callable[[], Awaitable[None]]] = None,
) -> CheckoutSession:
    await checkout_coordination.require_settled(db, user_id=user.id)
    purchase_availability.require_purchases_available(user)
    dispatch = await checkout_coordination.register(
        db,
        user_id=user.id,
        kind=kind,
        parameters=parameters,
        now=clock(),
        operation_id=operation_id,
    )
    dispatch_id = dispatch.id
    user_id = user.id
    # The provider may finish after this request fails; retain its exact intent before sending.
    await db.commit()
    try:
        user = await users_service.require_locked_user(db, user_id=user_id, clock=clock)
        dispatch = await checkout_coordination.get_dispatch(db, dispatch_id)
        if dispatch.settled:
            raise BillingProviderError("This Checkout dispatch has already been resolved")
        purchase_availability.require_purchases_available(user)
        if validate:
            await validate()
    except Exception as error:
        if not isinstance(error, AppError):
            await db.rollback()
            await users_service.require_locked_user(db, user_id=user_id, clock=clock)
            dispatch = await checkout_coordination.get_dispatch(db, dispatch_id)
        if not dispatch.settled:
            await checkout_coordination.acknowledge_no_checkout(db, dispatch, now=clock())
        # This invocation never entered CREATE; persist its acknowledgement after any failed transaction.
        await db.commit()
        raise
    task = asyncio.create_task(
        gateway.dispatch_checkout(
            parameters=dispatch.parameters, idempotency_key=dispatch.idempotency_key
        )
    )
    cancelled = False
    try:
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                cancelled = True
                if task.cancelled():
                    raise
    except Exception as error:
        dispatch.provider_finished = True
        dispatch.provider_resolution_required = isinstance(error, CheckoutOutcomeUnknown)
        if isinstance(error, CheckoutNotCreated):
            await checkout_coordination.acknowledge_no_checkout(db, dispatch, now=clock())
        # A finished invocation may still have an unknown remote result; keep its pinned intent.
        await db.commit()
        raise
    dispatch.provider_finished = True
    dispatch.session_id = result.id
    dispatch.settled = True
    if cancelled:
        # A cancelled request cannot release its User lock while the SDK thread can still dispatch.
        await db.commit()
        raise asyncio.CancelledError
    return result


async def dispatch_paid_signup(
    db: AsyncSession,
    gateway: BillingGateway,
    *,
    user: User,
    operation: PaidSignup,
    clock: Clock,
) -> PaidSignupCheckout:
    target = as_utc(datetime.fromisoformat(operation.offer["first_payment_at"]))
    expiry = as_utc(datetime.fromisoformat(operation.offer["checkout_expires_at"]))
    result = await _dispatch_checkout(
        db,
        gateway,
        user=user,
        kind="arranged_paid_signup",
        clock=clock,
        operation_id=operation.id,
        validate=lambda: paid_signups.require_provider_ready(gateway, user=user),
        parameters=checkout_parameters(
            kind="arranged_paid_signup",
            customer_id=operation.customer_id or "",
            user_id=user.id,
            price_id=operation.offer["price_id"],
            operation_id=operation.id,
            first_payment_at=target,
            expires_at=expiry,
        ),
    )
    return PaidSignupCheckout(
        id=result.id,
        customer_id=operation.customer_id or "",
        operation_id=operation.id,
        status="open",
        url=result.url,
    )


async def _record_terms_acceptance(db: AsyncSession, user: User) -> None:
    await service.record_terms_acceptance(
        db,
        user_id=user.id,
        terms_version=TERMS_VERSION,
        accepted_terms=True,
        requested_immediate_start=True,
        approved_specific_clauses=True,
    )
    # Sanctioned early commit: the acceptance is evidence and must outlive a failed Stripe call.
    await db.commit()


async def _check_may_buy_top_up(db: AsyncSession, user: User, now: datetime) -> None:
    entitlement = await service.get_entitlement(db, user_id=user.id, now=now)
    if entitlement.may_buy_top_up:
        return
    subscription = entitlement.subscription
    status = subscription.status if subscription and entitlement.subscribed else None
    if status == "trialing":
        message = "You can buy a top-up once your trial ends."
    elif status == "past_due":
        message = "Update your payment method to buy a top-up."
    else:
        message = "Top-ups are for paid subscriptions. Subscribe to buy one."
    raise ConflictError(message, fix_page=SETTINGS_PAGE)


async def create_top_up_checkout(
    db: AsyncSession,
    gateway: BillingGateway,
    user: User,
    checkout_request: TopUpCheckoutRequest,
    clock: Clock = system_clock,
) -> CheckoutResponse:
    """Current Free access or a paid-up Subscription qualifies; paid Terms precede Stripe.

    The normal webhook sync adds the pack only once paid.
    """
    purchase_availability.require_purchases_available(user)
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    await checkout_coordination.require_settled(db, user_id=user.id)
    await coupon_operations.require_settled(db, user_id=user.id)
    terms_apply = service.requires_terms_acceptance()
    if terms_apply:
        _require_terms_acceptance(checkout_request, "Accept the Terms to buy a top-up.")
    await _check_may_buy_top_up(db, user, clock())
    if terms_apply:
        await _record_terms_acceptance(db, user)

    price = await top_up_price(gateway)
    if price is None:
        raise BillingProviderError("The configured Top-up has no active one-off price")
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    await checkout_coordination.require_settled(db, user_id=user.id)
    await coupon_operations.require_settled(db, user_id=user.id)
    customer_id = await ensure_stripe_customer(db, gateway, user)
    # First-customer creation commits, so deletion may have won the released User lock.
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    await checkout_coordination.require_settled(db, user_id=user.id)
    await coupon_operations.require_settled(db, user_id=user.id)
    await _check_may_buy_top_up(db, user, clock())
    session = await _dispatch_checkout(
        db,
        gateway,
        user=user,
        kind="top_up",
        clock=clock,
        validate=lambda: _revalidate_top_up_checkout(db, gateway, user=user, clock=clock),
        parameters=checkout_parameters(
            kind="top_up", customer_id=customer_id, price_id=price.price_id, user_id=user.id
        ),
    )
    await db.commit()
    return CheckoutResponse(url=session.url, session_id=session.id)
