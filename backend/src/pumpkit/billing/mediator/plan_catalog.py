"""The Plans, Top-up and Trial on offer."""

from dataclasses import asdict
from typing import Optional

from pumpkit.billing import coupon_service, service
from pumpkit.billing.allowance import limits, sells_top_ups, top_up_pack
from pumpkit.billing.gateway import BillingGateway, OneOffPrice
from pumpkit.billing.schemas import (
    OfferedAllowanceResponse,
    OfferedTrialResponse,
    PlanResponse,
    PlansListResponse,
    TopUpOfferResponse,
)
from pumpkit.billing.terms import TERMS_VERSION
from pumpkit.core.config import settings
from pumpkit.core.logging import logger


async def list_plans(gateway: BillingGateway) -> PlansListResponse:
    """
    Return the configured Plans, in settings order, with their current prices.
    A configured Plan the provider can't resolve is left out and logged, so one
    misconfigured key doesn't hide the others.
    """
    keys = settings.BILLING_PLAN_KEYS
    resolved = {plan.key: plan for plan in await gateway.list_plans(keys)}
    for key in keys:
        if key not in resolved:
            logger.error("Configured Plan %s has no active recurring price in Stripe", key)
    return PlansListResponse(
        coupons_enabled=coupon_service.coupons_available(settings),
        data=[
            PlanResponse(
                key=plan.key,
                product_name=plan.product_name,
                amount=plan.amount,
                currency=plan.currency,
                interval=plan.interval,
                interval_count=plan.interval_count,
            )
            for key in keys
            if (plan := resolved.get(key))
        ],
        terms_version=TERMS_VERSION if service.requires_terms_acceptance() else None,
        allowance=OfferedAllowanceResponse(**asdict(limits(trial=False))),
        trial=_offered_trial(),
        top_up=await _offered_top_up(gateway),
    )


async def top_up_price(gateway: BillingGateway) -> Optional[OneOffPrice]:
    """The Top-up's price, or None where the Instance sells no Top-ups."""
    key = settings.BILLING_TOP_UP_KEY if sells_top_ups() else None
    if key is None:
        return None
    price = await gateway.get_one_off_price(key)
    if price is None:
        logger.error("Configured Top-up %s has no active one-off price in Stripe", key)
    return price


async def _offered_top_up(gateway: BillingGateway) -> Optional[TopUpOfferResponse]:
    price = await top_up_price(gateway)
    if price is None:
        return None
    return TopUpOfferResponse(amount=price.amount, currency=price.currency, **asdict(top_up_pack()))


def _offered_trial() -> Optional[OfferedTrialResponse]:
    days = settings.BILLING_TRIAL_PERIOD_DAYS
    if days == 0:
        return None
    return OfferedTrialResponse(days=days, **asdict(limits(trial=True)))
