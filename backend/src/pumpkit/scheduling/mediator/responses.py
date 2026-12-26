"""Scheduled posts, their Reach warnings and page links as responses."""

from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.posts.media as media_service
from pumpkit.core.config import settings
from pumpkit.core.time import as_utc
from pumpkit.scheduling import communities, reach_warnings, service
from pumpkit.scheduling.models import FAILED, PUBLISHED, ScheduledPost
from pumpkit.scheduling.post_status import is_posting
from pumpkit.scheduling.schemas import (
    CommunityResponse,
    ReachWarningResponse,
    ScheduledPostPartResponse,
    ScheduledPostResponse,
    ScheduledPostSavedResponse,
)

# Where the User sees their Posts; one Post's page is under it.
POSTS_PAGE = "/posts"
BRIEFS_PAGE = "/briefs"


def community_response(community_id: str, name: Optional[str]) -> CommunityResponse:
    return CommunityResponse(
        id=community_id, name=name, url=communities.community_url(community_id)
    )


def x_post_url(x_post_id: Optional[str]) -> Optional[str]:
    # X redirects this to the post under the account's current handle.
    return f"https://x.com/i/web/status/{x_post_id}" if x_post_id else None


def is_scheduled_post_posting(scheduled_post: ScheduledPost, *, now: datetime) -> bool:
    return is_posting(
        scheduled_post.state,
        publish_at=scheduled_post.publish_at,
        next_attempt_at=scheduled_post.next_attempt_at,
        now=now,
    )


def scheduled_post_response(
    scheduled_post: ScheduledPost, *, now: datetime
) -> ScheduledPostResponse:
    published_at = scheduled_post.published_at
    community_id = scheduled_post.community_id
    return ScheduledPostResponse(
        id=scheduled_post.id,
        parts=[
            ScheduledPostPartResponse(
                text=part.text,
                live=part.x_post_id is not None,
                x_post_url=x_post_url(part.x_post_id),
                media=[media_service.media_response(m) for m in media],
            )
            for part, media in zip(scheduled_post.parts, service.media_by_part(scheduled_post))
        ],
        first_reply=scheduled_post.first_reply,
        state=scheduled_post.state,
        publish_at=as_utc(scheduled_post.publish_at),
        published_at=as_utc(published_at) if published_at else None,
        x_post_url=x_post_url(scheduled_post.parts[0].x_post_id)
        if scheduled_post.state == PUBLISHED
        else None,
        failed_reason=scheduled_post.failed_reason,
        post_id=scheduled_post.post_id,
        community=community_response(community_id, scheduled_post.community_name)
        if community_id
        else None,
        share_with_followers=scheduled_post.share_with_followers,
        created_at=as_utc(scheduled_post.created_at),
        posting=is_scheduled_post_posting(scheduled_post, now=now),
    )


async def saved_response(
    db: AsyncSession, scheduled_post: ScheduledPost, *, now: datetime, zone: ZoneInfo
) -> ScheduledPostSavedResponse:
    """
    The Scheduled post with the Reach warnings for its own text and time, as created or edited.
    """
    warnings = reach_warnings.text_warnings(
        [part.text for part in scheduled_post.parts], first_reply=scheduled_post.first_reply
    )
    return ScheduledPostSavedResponse(
        **scheduled_post_response(scheduled_post, now=now).model_dump(),
        reach_warnings=warning_responses(
            warnings + await own_timing_warnings(db, scheduled_post, zone=zone)
        ),
    )


async def own_timing_warnings(
    db: AsyncSession, scheduled_post: ScheduledPost, *, zone: ZoneInfo
) -> list[reach_warnings.ReachWarning]:
    """For the time it goes or went out; a Failed one has none until it is rescheduled."""
    if scheduled_post.state == FAILED:
        return []
    return await timing_warnings(
        db,
        user_id=scheduled_post.user_id,
        post_id=scheduled_post.post_id,
        at=as_utc(scheduled_post.published_at or scheduled_post.publish_at),
        zone=zone,
    )


async def timing_warnings(
    db: AsyncSession, *, user_id: str, post_id: str, at: datetime, zone: ZoneInfo
) -> list[reach_warnings.ReachWarning]:
    others = await service.others_around(db, user_id=user_id, post_id=post_id, at=at)
    return reach_warnings.timing_warnings(at, others, zone=zone)


def warning_responses(warnings: list[reach_warnings.ReachWarning]) -> list[ReachWarningResponse]:
    return [ReachWarningResponse(code=w.code, part=w.part, message=w.message) for w in warnings]


def post_url(post_id: str) -> str:
    """The Post's page in the web app."""
    return f"{settings.frontend_url()}{POSTS_PAGE}/{post_id}"


def brief_url(brief_id: str) -> str:
    """The Brief's page in the web app."""
    return f"{settings.frontend_url()}{BRIEFS_PAGE}/{brief_id}"
