"""
Pumpkit's copy of each Subscription and Top-up, synced from the billing provider (ADR 0004),
the Stripe event log that makes webhooks idempotent, and Users' acceptances of the Terms.
"""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from pumpkit.billing import subscription_events, trial_eligibility
from pumpkit.billing.allowance import (
    Allowance,
    AllowanceUsedUp,
    Draw,
    months_after,
    top_up_pack,
)
from pumpkit.billing.entitlement import Entitlement
from pumpkit.billing.free_access import FreeAccessCoverage
from pumpkit.billing.gateway import BillingGateway, SubscriptionState
from pumpkit.billing.models import (
    AllowanceCount,
    CouponHistory,
    FreeAccess,
    StripeEvent,
    Subscription,
    TermsAcceptance,
    TopUp,
    TopUpCharge,
)
from pumpkit.billing.subscription_status import ENDED_STATUSES, SubscriptionStatus
from pumpkit.billing.top_ups import TopUpBalance, allocate, shortfall
from pumpkit.core.config import settings
from pumpkit.core.time import as_utc, system_clock

# How long a Top-up lasts from its purchase.
TOP_UP_MONTHS = 12

# A Running Subscription has started and not Ended. `incomplete` is neither.
_RUNNING_STATUSES: set[SubscriptionStatus] = {
    "trialing",
    "active",
    "past_due",
    "unpaid",
    "paused",
}
_INCOMPLETE_STATUSES: set[SubscriptionStatus] = {"incomplete"}


@dataclass(frozen=True)
class SubscriptionOffer:
    """
    Whether a User may subscribe, and the Trial a Checkout for them starts with
    (None when they get no Trial, and always None when they may not subscribe).
    """

    may_subscribe: bool
    trial_days: Optional[int]


async def get_subscription_offer(
    db: AsyncSession, *, user_id: str, now: Optional[datetime] = None
) -> SubscriptionOffer:
    """
    A User may subscribe only with no Running Subscription; only one who never had any gets a Trial.
    A Trial Checkout starts trialing, never `incomplete`, so cancelling `incomplete` costs no Trial.
    Reads only Pumpkit's copy: sync the customer first to match the provider.
    """
    if await get_free_access(
        db, user_id=user_id, now=now or system_clock()
    ) or await _newest_subscription(db, user_id=user_id, statuses=_RUNNING_STATUSES):
        return SubscriptionOffer(may_subscribe=False, trial_days=None)
    days = settings.BILLING_TRIAL_PERIOD_DAYS
    if (
        days == 0
        or await db.get(CouponHistory, user_id) is not None
        or await has_had_subscription(db, user_id=user_id)
        or not await trial_eligibility.may_start_trial(db, user_id=user_id)
    ):
        # A zero length turns Trials off; Stripe rejects a zero-day Trial.
        return SubscriptionOffer(may_subscribe=True, trial_days=None)
    return SubscriptionOffer(may_subscribe=True, trial_days=days)


async def list_incomplete_subscriptions(db: AsyncSession, *, user_id: str) -> list[Subscription]:
    """The User's `incomplete` Subscriptions: started, but their first payment is still pending."""
    result = await db.execute(
        select(Subscription).where(
            Subscription.user_id == user_id, Subscription.status.in_(_INCOMPLETE_STATUSES)
        )
    )
    return list(result.scalars())


async def has_had_subscription(db: AsyncSession, *, user_id: str) -> bool:
    """Whether the User ever had a Subscription in any status, which uses up their Trial."""
    result = await db.execute(select(exists().where(Subscription.user_id == user_id)))
    return bool(result.scalar())


async def preserve_trial_eligibility(db: AsyncSession, *, user_id: str) -> None:
    if await has_had_subscription(db, user_id=user_id) or await db.get(CouponHistory, user_id):
        await trial_eligibility.exclude(db, user_id=user_id)


async def get_user_subscription(db: AsyncSession, *, user_id: str) -> Optional[Subscription]:
    """
    The User's Subscription: their Running one, else their newest `incomplete`
    one, else None. Never an Ended one. Reads only Pumpkit's copy.
    """
    return await _newest_subscription(
        db, user_id=user_id, statuses=_RUNNING_STATUSES
    ) or await _newest_subscription(db, user_id=user_id, statuses=_INCOMPLETE_STATUSES)


async def _newest_subscription(
    db: AsyncSession, *, user_id: str, statuses: set[SubscriptionStatus]
) -> Optional[Subscription]:
    """
    Ordered by Stripe's creation time, not the row's: rows synced in one transaction share it.
    Ties go to the greater provider ID so the answer is stable.
    """
    result = await db.execute(
        select(Subscription)
        .where(Subscription.user_id == user_id, Subscription.status.in_(statuses))
        .order_by(Subscription.stripe_created_at.desc(), Subscription.stripe_subscription_id.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


def sells_plans() -> bool:
    """Whether this Instance sells Plans: only with the Stripe settings group (ADR 0011)."""
    return settings.is_stripe_billing_configured()


def requires_terms_acceptance() -> bool:
    """Whether a checkout must accept the Terms: only with Plans and Operator details (ADR 0011)."""
    return sells_plans() and settings.is_operator_configured()


async def get_entitlement(
    db: AsyncSession, *, user_id: str, now: Optional[datetime] = None
) -> Entitlement:
    moment = now or system_clock()
    subscription = await get_user_subscription(db, user_id=user_id)
    if subscription is None:
        subscription = await db.scalar(
            select(Subscription)
            .where(Subscription.user_id == user_id, Subscription.paid_end > moment)
            .order_by(Subscription.paid_end.desc())
            .limit(1)
        )
    return Entitlement(
        subscription=subscription,
        plans_sold=sells_plans(),
        free_access=await get_free_access_coverage(db, user_id=user_id),
        now=now or system_clock(),
    )


async def has_access(db: AsyncSession, *, user_id: str, now: Optional[datetime] = None) -> bool:
    """Whether a User may use Pumpkit: always where no Plans are sold, else only when Subscribed."""
    return (await get_entitlement(db, user_id=user_id, now=now)).has_access


async def get_allowance(
    db: AsyncSession, *, user_id: str, moment: datetime, now: Optional[datetime] = None
) -> Optional[Allowance]:
    """
    The limits that apply to the User at `moment`: None where the Instance sells no Plans or the
    User isn't Subscribed, who may then do nothing an Allowance counts.
    """
    return (await get_entitlement(db, user_id=user_id, now=now)).allowance_at(moment)


def is_subscribed(subscription: Optional[Subscription]) -> bool:
    """
    Whether a User holding `subscription` is Subscribed: it is in its Trial,
    paid up, or behind on payment while the provider still retries the charge.
    """
    return Entitlement(subscription=subscription, plans_sold=sells_plans()).subscribed


async def get_allocation_allowance(
    db: AsyncSession, *, user_id: str, moment: datetime, now: Optional[datetime] = None
) -> Optional[Allowance]:
    """Rebalance existing reservations from historical coverage; never authorizes access."""
    subscription = await db.scalar(
        select(Subscription)
        .where(
            Subscription.user_id == user_id,
            Subscription.stripe_created_at <= moment,
            Subscription.status.not_in(["incomplete", "incomplete_expired"]),
        )
        .order_by(Subscription.stripe_created_at.desc())
        .limit(1)
    )
    grant = await db.scalar(
        select(FreeAccess)
        .where(
            FreeAccess.user_id == user_id,
            FreeAccess.starts_at <= moment,
            FreeAccess.ends_at > moment,
        )
        .order_by(FreeAccess.ends_at.desc())
        .limit(1)
    )
    if (
        subscription is not None
        and subscription.trial_end is not None
        and moment < as_utc(subscription.trial_end)
        and grant is None
        and await db.get(CouponHistory, user_id) is not None
        and not (
            subscription.paid_start is not None
            and subscription.paid_end is not None
            and as_utc(subscription.paid_start) <= moment < as_utc(subscription.paid_end)
        )
    ):
        # A provider deferral is not an introductory Trial; purged Coupon caps cannot be reconstructed from it.
        subscription = None
    free = (
        FreeAccessCoverage(
            starts_at=as_utc(grant.starts_at),
            ends_at=as_utc(grant.ends_at),
            months=grant.months,
            grants=(grant,),
        )
        if grant
        else None
    )
    return Entitlement(
        subscription=subscription,
        plans_sold=sells_plans(),
        free_access=free,
        now=now or system_clock(),
    ).allocation_at(moment)


async def get_subscription_by_stripe_id(
    db: AsyncSession,
    stripe_subscription_id: str,
) -> Optional[Subscription]:
    query = select(Subscription).where(
        Subscription.stripe_subscription_id == stripe_subscription_id
    )
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def _load_stored_subscription(
    db: AsyncSession, stripe_subscription_id: str
) -> Optional[Subscription]:
    # Sessions keep objects across commits, and another session may have changed the row since.
    query = (
        select(Subscription)
        .where(Subscription.stripe_subscription_id == stripe_subscription_id)
        .execution_options(populate_existing=True)
    )
    return (await db.execute(query)).scalar_one_or_none()


async def sync_customer(
    db: AsyncSession, gateway: BillingGateway, *, user_id: str, customer_id: str
) -> list[SubscriptionState]:
    """
    Make Pumpkit's copy of the customer's Subscriptions match the provider's now (ADR 0004).
    Never overwrites an Ended one: a guard against bugs, not event ordering. Flushes, never commits.
    The funnel events the changes show are captured when the caller's transaction commits. Callers
    lock the User and each row is read afresh from the database, never from an older copy the
    session holds, so a sync that follows sees these rows and finds no transition again.
    """
    states = await gateway.list_subscriptions(customer_id=customer_id)
    events: list[subscription_events.SubscriptionEvent] = []
    for state in states:
        subscription = await _load_stored_subscription(db, state.id)
        if subscription is None:
            subscription = Subscription(user_id=user_id, stripe_subscription_id=state.id)
            db.add(subscription)
            events += subscription_events.found(None, state, user_id=user_id)
        elif subscription.status in ENDED_STATUSES:
            continue
        else:
            before = subscription_events.StoredSubscription(
                status=subscription.status,
                trial_start=subscription.trial_start,
                preserved_trial=subscription.preserved_trial,
            )
            events += subscription_events.found(before, state, user_id=subscription.user_id)
        subscription.stripe_customer_id = customer_id
        subscription.stripe_price_id = state.price_id
        subscription.plan_key = state.plan_key
        subscription.status = state.status
        subscription.current_period_end = state.current_period_end
        subscription.cancel_at = state.cancel_at
        subscription.stripe_created_at = state.created_at
        subscription.trial_start = state.trial_start
        subscription.trial_end = state.trial_end
        subscription.billing_cycle_anchor = state.billing_cycle_anchor
    await db.flush()
    if states:
        await trial_eligibility.exclude(db, user_id=user_id)
    subscription_events.send_after_commit(db, events)
    return states


async def record_terms_acceptance(
    db: AsyncSession,
    *,
    user_id: str,
    terms_version: str,
    accepted_terms: bool,
    requested_immediate_start: bool,
    approved_specific_clauses: bool,
    paid_offer: Optional[dict] = None,
) -> TermsAcceptance:
    """Record that the User accepted `terms_version` with these boxes ticked. Flushes, never commits."""
    acceptance = TermsAcceptance(
        user_id=user_id,
        terms_version=terms_version,
        accepted_terms=accepted_terms,
        requested_immediate_start=requested_immediate_start,
        approved_specific_clauses=approved_specific_clauses,
        paid_offer=paid_offer,
    )
    db.add(acceptance)
    await db.flush()
    return acceptance


async def try_record_event(
    db: AsyncSession,
    *,
    event_id: str,
    event_type: str,
) -> bool:
    """
    Record `event_id`, returning True only the first time it is seen.

    The existence check keeps the common path cheap; the savepoint catches two
    concurrent handlers that both pass it and race on the insert.
    """
    existing = await db.execute(select(StripeEvent.id).where(StripeEvent.id == event_id))
    if existing.scalar_one_or_none() is not None:
        return False

    try:
        async with db.begin_nested():
            db.add(StripeEvent(id=event_id, type=event_type))
            await db.flush()
    except IntegrityError:
        return False
    return True


async def top_up_balances(
    db: AsyncSession,
    *,
    user_id: str,
    moment: datetime,
    giving_back: Collection[str] = (),
) -> list[TopUpBalance]:
    """
    What each of the User's Top-ups unexpired at `moment` has left, first to expire first, with
    the charges of the Scheduled posts `giving_back` given back.
    """
    top_ups = list(
        (
            await db.execute(
                select(TopUp)
                .where(
                    TopUp.user_id == user_id,
                    TopUp.removed.is_(False),
                    TopUp.expires_at > moment,
                )
                .order_by(TopUp.expires_at, TopUp.id)
            )
        ).scalars()
    )
    if not top_ups:
        return []
    charged: dict[tuple[str, str], int] = {
        (top_up_id, count): quantity
        for top_up_id, count, quantity in (
            await db.execute(
                select(TopUpCharge.top_up_id, TopUpCharge.count, func.sum(TopUpCharge.quantity))
                .where(
                    TopUpCharge.top_up_id.in_([t.id for t in top_ups]),
                    or_(
                        TopUpCharge.scheduled_post_id.is_(None),
                        TopUpCharge.scheduled_post_id.not_in(giving_back),
                    ),
                )
                .group_by(TopUpCharge.top_up_id, TopUpCharge.count)
            )
        ).tuples()
    }
    return [
        TopUpBalance(
            id=t.id,
            purchased_at=as_utc(t.purchased_at),
            expires_at=as_utc(t.expires_at),
            generations=_pack_left(t.generations, charged.get((t.id, "generations"), 0)),
            x_posts=_pack_left(t.x_posts, charged.get((t.id, "x_posts"), 0)),
            link_x_posts=_pack_left(t.link_x_posts, charged.get((t.id, "link_x_posts"), 0)),
        )
        for t in top_ups
    ]


def _pack_left(pack: Optional[int], charged: int) -> Optional[int]:
    return None if pack is None else pack - charged


async def left_with_top_ups(db: AsyncSession, *, user_id: str, draw: Draw) -> Optional[int]:
    """
    The most `check_room_with_top_ups` lets the draw's action need, from the Allowance and the
    User's Top-ups unexpired at its moment; None with no cap.
    """
    if draw.limit is None:
        return None
    in_top_ups = sum(
        b.left(draw.count) for b in await top_up_balances(db, user_id=user_id, moment=draw.moment)
    )
    # Use over the limit that no Top-up covered takes room from the Top-ups too.
    return max(0, draw.limit - draw.used + in_top_ups)


async def check_room_with_top_ups(db: AsyncSession, *, user_id: str, draw: Draw) -> None:
    """
    Raise `AllowanceUsedUp` unless the Allowance and the User's Top-ups unexpired at the draw's
    moment together have room for what it needs.
    """
    limit = draw.limit
    short = shortfall(limit=limit, used=draw.used, needed=draw.needed)
    if limit is None or short == 0:
        return
    in_top_ups = sum(
        b.left(draw.count) for b in await top_up_balances(db, user_id=user_id, moment=draw.moment)
    )
    if in_top_ups >= short:
        return
    raise AllowanceUsedUp(
        ran_out=draw.count,
        needed=draw.needed,
        left=max(0, limit - draw.used) + in_top_ups,
        limit=limit,
        allowance=draw.allowance,
    )


async def charge_shortfall(
    db: AsyncSession,
    *,
    user_id: str,
    draw: Draw,
    version_attempt_id: Optional[str] = None,
    reply_call_id: Optional[str] = None,
) -> int:
    """
    Charge what the Allowance can't cover of the draw to the Top-ups unexpired at its moment,
    first to expire first, and return how many were charged. What they can't cover either stays
    on the Allowance, over its limit. Flushes.
    """
    if reply_call_id is not None:
        already_charged = await db.scalar(
            select(func.sum(TopUpCharge.quantity)).where(TopUpCharge.reply_call_id == reply_call_id)
        )
        if already_charged is not None:
            return already_charged
    short = shortfall(limit=draw.limit, used=draw.used, needed=draw.needed)
    if short == 0:
        return 0
    balances = await top_up_balances(db, user_id=user_id, moment=draw.moment)
    charges = allocate(balances, count=draw.count, quantity=short)
    for top_up_id, quantity in charges:
        db.add(
            TopUpCharge(
                top_up_id=top_up_id,
                count=draw.count,
                quantity=quantity,
                version_attempt_id=version_attempt_id,
                reply_call_id=reply_call_id,
            )
        )
    await db.flush()
    return sum(quantity for _, quantity in charges)


async def record_charges(
    db: AsyncSession,
    *,
    scheduled_post_id: str,
    count: AllowanceCount,
    charges: list[tuple[str, int]],
) -> None:
    """Record what the Scheduled post takes from each Top-up, as (Top-up, quantity). Flushes."""
    db.add_all(
        TopUpCharge(
            top_up_id=top_up_id, count=count, quantity=quantity, scheduled_post_id=scheduled_post_id
        )
        for top_up_id, quantity in charges
    )
    await db.flush()


async def give_back_charges(
    db: AsyncSession, *, scheduled_post_id: str, keeping_removed: bool = False
) -> None:
    """
    Delete what the Scheduled post took from Top-ups, so they have it again. With
    `keeping_removed`, what it took from a removed Top-up stays: it was paid for. Flushes.
    """
    query = delete(TopUpCharge).where(TopUpCharge.scheduled_post_id == scheduled_post_id)
    if keeping_removed:
        query = query.where(
            TopUpCharge.top_up_id.in_(select(TopUp.id).where(TopUp.removed.is_(False)))
        )
    await db.execute(query.execution_options(synchronize_session=False))
    await db.flush()


async def give_back_unpublished_charges(
    db: AsyncSession,
    *,
    scheduled_post_id: str,
    unpublished: dict[AllowanceCount, int],
    live: dict[AllowanceCount, int],
) -> None:
    """Settle a newly failed reservation once when its historical Allowance is gone."""
    rows = (
        await db.execute(
            select(TopUpCharge, TopUp.removed)
            .join(TopUp, TopUpCharge.top_up_id == TopUp.id)
            .where(TopUpCharge.scheduled_post_id == scheduled_post_id)
            .order_by(TopUp.removed.desc(), TopUpCharge.id)
        )
    ).all()
    for count, unaccepted in unpublished.items():
        charges = [(charge, removed) for charge, removed in rows if charge.count == count]
        total = sum(charge.quantity for charge, _ in charges)
        protected = min(live[count], sum(charge.quantity for charge, removed in charges if removed))
        # Allowance pays first, so unpublished units release the paid suffix; removed packs protect live units.
        keep = max(protected, total - unaccepted)
        for charge, _ in charges:
            retained = min(charge.quantity, keep)
            keep -= retained
            if retained:
                charge.quantity = retained
            else:
                await db.delete(charge)
    await db.flush()


async def keep_charges_after_delete(
    db: AsyncSession, *, scheduled_post_id: str
) -> dict[AllowanceCount, int]:
    """
    Detach the Scheduled post's charges from it, by count, so they stay spent once it is deleted.
    Flushes.
    """
    charged = await db.execute(
        select(TopUpCharge.count, func.sum(TopUpCharge.quantity))
        .where(TopUpCharge.scheduled_post_id == scheduled_post_id)
        .group_by(TopUpCharge.count)
    )
    paid: dict[AllowanceCount, int] = {count: quantity for count, quantity in charged.tuples()}
    await db.execute(
        update(TopUpCharge)
        .where(TopUpCharge.scheduled_post_id == scheduled_post_id)
        .values(scheduled_post_id=None)
        .execution_options(synchronize_session=False)
    )
    await db.flush()
    return paid


async def charges_on_removed(
    db: AsyncSession, *, scheduled_post_id: str
) -> dict[AllowanceCount, int]:
    """What the Scheduled post took from Top-ups since removed, by count."""
    result = await db.execute(
        select(TopUpCharge.count, func.sum(TopUpCharge.quantity))
        .join(TopUp, TopUpCharge.top_up_id == TopUp.id)
        .where(TopUpCharge.scheduled_post_id == scheduled_post_id, TopUp.removed.is_(True))
        .group_by(TopUpCharge.count)
    )
    return {count: quantity for count, quantity in result.tuples()}


async def trim_charges_on_removed(
    db: AsyncSession, *, scheduled_post_id: str, count: AllowanceCount, keep: int
) -> None:
    """Cut what the Scheduled post took of `count` from removed Top-ups down to `keep`. Flushes."""
    charges = (
        await db.execute(
            select(TopUpCharge)
            .join(TopUp, TopUpCharge.top_up_id == TopUp.id)
            .where(
                TopUpCharge.scheduled_post_id == scheduled_post_id,
                TopUpCharge.count == count,
                TopUp.removed.is_(True),
            )
            .order_by(TopUpCharge.id)
        )
    ).scalars()
    for charge in charges:
        kept = min(charge.quantity, keep)
        keep -= kept
        if kept == 0:
            await db.delete(charge)
        else:
            charge.quantity = kept
    await db.flush()


async def sync_top_ups(
    db: AsyncSession, gateway: BillingGateway, *, user_id: str, customer_id: str
) -> list[TopUp]:
    """
    Make Pumpkit's copy of the customer's Top-ups match the provider's now: add the paid ones it
    lacks, and remove refunded or disputed ones, for good. Returns the added ones not already
    removed. Flushes.
    """
    added: list[TopUp] = []
    for purchase in await gateway.list_top_ups(customer_id=customer_id):
        top_up = (
            await db.execute(
                select(TopUp).where(
                    TopUp.stripe_checkout_session_id == purchase.checkout_session_id
                )
            )
        ).scalar_one_or_none()
        if top_up is not None:
            top_up.removed = top_up.removed or purchase.reversed
            continue
        pack = top_up_pack()
        top_up = TopUp(
            user_id=user_id,
            stripe_checkout_session_id=purchase.checkout_session_id,
            generations=pack.generations,
            x_posts=pack.x_posts,
            link_x_posts=pack.link_x_posts,
            purchased_at=purchase.paid_at,
            expires_at=months_after(purchase.paid_at, TOP_UP_MONTHS),
            removed=purchase.reversed,
        )
        db.add(top_up)
        if not top_up.removed:
            added.append(top_up)
    await db.flush()
    return added


async def get_free_access(db: AsyncSession, *, user_id: str, now: datetime) -> Optional[FreeAccess]:
    return await db.scalar(
        select(FreeAccess)
        .where(FreeAccess.user_id == user_id, FreeAccess.ends_at > now)
        .order_by(FreeAccess.ends_at.desc())
        .limit(1)
    )


async def get_free_access_coverage(
    db: AsyncSession, *, user_id: str
) -> Optional[FreeAccessCoverage]:
    grants = list(
        (
            await db.scalars(
                select(FreeAccess).where(FreeAccess.user_id == user_id).order_by(FreeAccess.ends_at)
            )
        ).all()
    )
    if not grants:
        return None
    latest = grants[-1]
    anchor = as_utc(latest.calendar_anchor or latest.starts_at)
    return FreeAccessCoverage(
        starts_at=as_utc(latest.coverage_starts_at or anchor),
        ends_at=as_utc(latest.ends_at),
        months=latest.month_offset
        + latest.months
        - (
            (as_utc(latest.coverage_starts_at).year - anchor.year) * 12
            + as_utc(latest.coverage_starts_at).month
            - anchor.month
        )
        if latest.coverage_starts_at
        else latest.month_offset + latest.months,
        grants=tuple(grant for grant in grants if as_utc(grant.ends_at) > anchor),
    )
