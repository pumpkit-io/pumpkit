"""The User's allowance: what is used and whether an X post still fits."""

from datetime import datetime
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.billing.service as billing_service
import pumpkit.posts.service as posts_service
from pumpkit.auth.models import User
from pumpkit.billing.allowance import COUNT_NOUNS, check_publishes_before_end
from pumpkit.billing.models import AllowanceCount
from pumpkit.core.config import settings
from pumpkit.core.time import as_utc
from pumpkit.scheduling import rules, service, top_up_charges
from pumpkit.scheduling.schemas import (
    AllowanceUsageResponse,
    TopUpUsageResponse,
    UsageCountResponse,
    UsageResponse,
)


def _growing(
    needed: rules.XPosts, before: Optional[rules.XPosts], caps: dict[AllowanceCount, Optional[int]]
) -> dict[AllowanceCount, int]:
    """The capped counts the change adds to: all it needs when new or moving, else what grows."""
    return {
        count: cap
        for count, cap in caps.items()
        if cap is not None and (before is None or getattr(needed, count) > getattr(before, count))
    }


async def check_x_posts_room(
    db: AsyncSession,
    *,
    user_id: str,
    publish_at: datetime,
    parts: list[str],
    now: Optional[datetime] = None,
    excluding_id: Optional[str] = None,
    before: Optional[rules.XPosts] = None,
) -> None:
    """
    Room for `parts` as X posts and link posts publishing at `publish_at`: where Plans are sold,
    in its Allowance period, then the Top-ups, with every post in the period charged afresh; else
    in its UTC calendar month. Pass `excluding_id` when changing an existing one, so it doesn't
    count itself, and `before`, what it used, when it stays in place, so only what grows is
    checked. A new or moved one must publish before a cancelled Subscription ends.
    """
    needed = rules.x_posts_in(parts)
    if billing_service.sells_plans():
        allowance = await billing_service.get_allowance(
            db, user_id=user_id, moment=publish_at, now=now
        )
        if allowance is None:
            return
        if before is None:
            check_publishes_before_end(allowance, publish_at)
        growing = _growing(
            needed,
            before,
            {"x_posts": allowance.limits.x_posts, "link_x_posts": allowance.limits.link_x_posts},
        )
        if growing:
            await top_up_charges.check_room(
                db,
                user_id=user_id,
                allowance=allowance,
                publish_at=publish_at,
                needed=needed,
                limits=growing,
                changing_id=excluding_id,
                now=now,
            )
        return
    caps: dict[AllowanceCount, Optional[int]] = {
        "x_posts": settings.X_POSTS_MONTHLY_CAP,
        "link_x_posts": settings.X_LINK_POSTS_MONTHLY_CAP,
    }
    start, end = rules.month_bounds(publish_at)
    used = await service.x_posts_used_between(
        db,
        user_id=user_id,
        start=start,
        end=end,
        excluding=[excluding_id] if excluding_id is not None else (),
    )
    for count, cap in _growing(needed, before, caps).items():
        rules.check_month_has_room(
            getattr(used, count),
            adding=getattr(needed, count),
            cap=cap,
            moment=publish_at,
            noun=COUNT_NOUNS[count],
        )


def _usage_count(limit: Optional[int], used: int) -> UsageCountResponse:
    return UsageCountResponse(
        limit=limit, used=used, left=None if limit is None else max(0, limit - used)
    )


async def get_usage(
    db: AsyncSession, user: User, at: datetime, now: Optional[datetime] = None
) -> UsageResponse:
    """The User's usage in the Allowance period holding `at`, with the Top-ups unexpired then."""
    at = as_utc(at)
    allowance = await billing_service.get_allowance(db, user_id=user.id, moment=at, now=now)
    if allowance is None:
        return UsageResponse(allowance=None)
    period = allowance.period
    used = await service.x_posts_used_between(
        db, user_id=user.id, start=period.start, end=period.end
    )
    generations = await posts_service.count_versions_between(
        db, user_id=user.id, start=period.start, end=period.end
    )
    return UsageResponse(
        allowance=AllowanceUsageResponse(
            trial=period.trial,
            resets_at=period.end,
            resets_on_day=period.reset_day,
            generations=_usage_count(allowance.limits.generations, generations),
            x_posts=_usage_count(allowance.limits.x_posts, used.x_posts),
            link_x_posts=_usage_count(allowance.limits.link_x_posts, used.link_x_posts),
            way_out=allowance.way_out,
            top_ups=[
                TopUpUsageResponse(
                    generations_left=top_up.left_or_none("generations"),
                    x_posts_left=top_up.left_or_none("x_posts"),
                    link_x_posts_left=top_up.left_or_none("link_x_posts"),
                    expires_at=top_up.expires_at,
                )
                for top_up in await billing_service.top_up_balances(db, user_id=user.id, moment=at)
                if top_up.has_left()
            ],
            may_buy_top_up=allowance.way_out == "top_up",
        )
    )
