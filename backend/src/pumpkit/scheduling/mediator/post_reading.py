"""Reads Posts and Briefs with the status their Scheduled posts give them."""

from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.posts.brief_reading as brief_reading
import pumpkit.posts.service as posts_service
import pumpkit.posts.version_writing as version_writing
from pumpkit.auth.models import User
from pumpkit.core.time import as_utc
from pumpkit.posts.formats import format_of
from pumpkit.posts.schemas import IdeaResponse
from pumpkit.posts.writing_state import writing_state
from pumpkit.scheduling import reach_warnings, service
from pumpkit.scheduling.mediator.responses import (
    community_response,
    is_scheduled_post_posting,
    own_timing_warnings,
    scheduled_post_response,
    timing_warnings,
    warning_responses,
    x_post_url,
)
from pumpkit.scheduling.models import PUBLISHING, ScheduledPost
from pumpkit.scheduling.post_status import PostStatus, post_status
from pumpkit.scheduling.schemas import (
    BriefDetailResponse,
    BriefPostDetailResponse,
    IdeaDetailResponse,
    PostCountsResponse,
    PostDetailResponse,
    PostListItemResponse,
    PostsPageResponse,
    ReachWarningsResponse,
    ScheduledPostSummaryResponse,
)


async def get_brief(
    db: AsyncSession, *, user: User, brief_id: str, now: datetime
) -> BriefDetailResponse:
    """The Brief with its Ideas and Posts as they are now, each written Post with its status."""
    brief = await brief_reading.read_brief(db, user=user, brief_id=brief_id, now=now)
    written = [idea.post.id for idea in brief.ideas if idea.post and idea.post.text]
    states = await service.states_of_posts(db, post_ids=written)
    one_idea_a_day = {
        post_id: await _one_idea_a_day(db, brief_id=brief_id, post_id=post_id)
        for post_id in written
    }

    def idea_detail(idea: IdeaResponse) -> IdeaDetailResponse:
        post = idea.post
        return IdeaDetailResponse(
            **idea.model_dump(exclude={"post"}),
            post=BriefPostDetailResponse(
                **post.model_dump(),
                status=post_status(states.get(post.id)) if post.text else None,
                publishing=states.get(post.id) == PUBLISHING,
                one_idea_a_day=one_idea_a_day.get(post.id),
            )
            if post
            else None,
        )

    return BriefDetailResponse(
        **brief.model_dump(exclude={"ideas"}), ideas=[idea_detail(idea) for idea in brief.ideas]
    )


async def get_post(
    db: AsyncSession, user: User, post_id: str, *, now: datetime, zone: ZoneInfo
) -> PostDetailResponse:
    """
    The User's Post with its Text, every Version in order, its writing state, and its status and
    Scheduled post once it has a Text. Its Reach warnings are its Scheduled post's, time included,
    once it has one; same-day warnings go by `zone`.
    """
    post = await version_writing.user_post(db, user=user, post_id=post_id)
    char_limit = await version_writing.char_limit_for(db, user_id=user.id)
    scheduled_post = await service.get_for_post(db, post_id=post_id)
    written = post.text_version_number is not None
    return PostDetailResponse(
        id=post.id,
        brief=post.brief,
        brief_id=post.idea.brief_id,
        place_in_brief=await version_writing.place_in_brief_of(db, post),
        plan=version_writing.plan_response(post.idea.plan),
        text=version_writing.text_response(post, char_limit),
        versions=[
            version_writing.version_response(v, char_limit)
            for v in version_writing.versions_of(post)
        ],
        writing_state=writing_state(post, now=now),
        failed_feedback=version_writing.failed_feedback_response(post, now=now),
        status=post_status(scheduled_post.state if scheduled_post else None) if written else None,
        scheduled_post=scheduled_post_response(scheduled_post, now=now) if scheduled_post else None,
        reach_warnings=warning_responses(
            reach_warnings.post_warnings(post, scheduled_post)
            + (await own_timing_warnings(db, scheduled_post, zone=zone) if scheduled_post else [])
        ),
        one_idea_a_day=await _one_idea_a_day(db, brief_id=post.idea.brief_id, post_id=post.id),
    )


async def _one_idea_a_day(db: AsyncSession, *, brief_id: str, post_id: str) -> Optional[datetime]:
    latest = await service.latest_publish_at_of_brief(
        db, brief_id=brief_id, excluding_post_id=post_id
    )
    return as_utc(latest) if latest else None


async def get_reach_warnings(
    db: AsyncSession,
    user: User,
    post_id: str,
    *,
    publish_at: Optional[datetime],
    now: datetime,
    zone: ZoneInfo,
) -> ReachWarningsResponse:
    """
    Every Reach warning for the Post's Text were it to go out at `publish_at`, or `now` for Post
    now, as "Post to…" shows them while the User picks a time; same-day warnings go by `zone`.
    """
    post = await version_writing.user_post(db, user=user, post_id=post_id)
    warnings = reach_warnings.text_warnings(
        list(post.text_parts or []), first_reply=post.text_first_reply
    )
    timing = await timing_warnings(
        db, user_id=user.id, post_id=post.id, at=as_utc(publish_at or now), zone=zone
    )
    return ReachWarningsResponse(reach_warnings=warning_responses(warnings + timing))


def _scheduled_post_summary(
    scheduled_post: ScheduledPost, *, now: datetime
) -> ScheduledPostSummaryResponse:
    published_at = scheduled_post.published_at
    community_id = scheduled_post.community_id
    return ScheduledPostSummaryResponse(
        id=scheduled_post.id,
        state=scheduled_post.state,
        publish_at=as_utc(scheduled_post.publish_at),
        published_at=as_utc(published_at) if published_at else None,
        community=community_response(community_id, scheduled_post.community_name)
        if community_id
        else None,
        share_with_followers=scheduled_post.share_with_followers,
        failed_reason=scheduled_post.failed_reason,
        x_post_url=x_post_url(scheduled_post.parts[0].x_post_id),
        posting=is_scheduled_post_posting(scheduled_post, now=now),
    )


def _post_list_item(
    listed: service.ListedPost, brief_post_ids: dict[str, list[str]], *, now: datetime
) -> PostListItemResponse:
    post, scheduled_post = listed.post, listed.scheduled_post
    versions = version_writing.versions_of(post)
    latest = versions[-1]
    if scheduled_post is not None:
        parts = [part.text for part in scheduled_post.parts]
        first_reply = scheduled_post.first_reply
        format = format_of(parts, first_reply=first_reply)
    else:
        parts = list(latest.parts or [])
        first_reply = latest.first_reply
        format = latest.format
    return PostListItemResponse(
        id=post.id,
        brief=post.brief,
        brief_id=post.idea.brief_id,
        place_in_brief=version_writing.place_in_brief(brief_post_ids[post.idea.brief_id], post.id),
        status=post_status(scheduled_post.state if scheduled_post else None),
        parts=parts,
        format=format,
        first_reply=first_reply,
        version_count=len(versions),
        latest_version_at=as_utc(latest.created_at),
        scheduled_post=_scheduled_post_summary(scheduled_post, now=now) if scheduled_post else None,
    )


async def list_posts(
    db: AsyncSession,
    user: User,
    status: Optional[PostStatus],
    limit: int,
    offset: int,
    *,
    now: datetime,
) -> PostsPageResponse:
    """A page of the User's Posts in `status`, or every one, with how many each status holds."""
    # One past the page tells whether another page follows.
    listed = await service.list_posts(
        db, user_id=user.id, status=status, limit=limit + 1, offset=offset
    )
    page = listed[:limit]
    brief_post_ids = await posts_service.post_ids_of_briefs(
        db, brief_ids={item.post.idea.brief_id for item in page}
    )
    counts = await service.count_posts(db, user_id=user.id)
    return PostsPageResponse(
        data=[_post_list_item(item, brief_post_ids, now=now) for item in page],
        counts=PostCountsResponse(**counts),
        next_offset=offset + limit if len(listed) > limit else None,
    )
