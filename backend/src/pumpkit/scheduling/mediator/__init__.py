import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import pumpkit.auth.service.users as users_service
import pumpkit.billing.service as billing_service
import pumpkit.connected_apps.service.connections as app_connections_service
import pumpkit.posts.brief_reading as brief_reading
import pumpkit.posts.media as media_service
import pumpkit.posts.media_files as media_files
import pumpkit.posts.media_upload_links as media_upload_links
import pumpkit.posts.service as posts_service
import pumpkit.posts.version_writing as version_writing
import pumpkit.x_connection.service as x_connections_service
from pumpkit.auth.models import User
from pumpkit.auth.service.sessions import may_hold_session
from pumpkit.billing.dependencies import SUBSCRIPTION_NEEDED
from pumpkit.core.background import TaskRegistry
from pumpkit.core.errors import (
    AppError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    report_background_exception,
)
from pumpkit.core.llm import LLM
from pumpkit.core.logging import logger
from pumpkit.core.rate_limit import hit_user_limit
from pumpkit.core.storage import FileStorage
from pumpkit.core.time import Clock, as_utc
from pumpkit.posts.formats import Format, format_of
from pumpkit.posts.media_fetcher import MediaUrlFetcher
from pumpkit.posts.media_upload import ReceivedMedia
from pumpkit.posts.media_upload_links import NewUploadLink
from pumpkit.posts.models import Media, Post
from pumpkit.posts.schemas import MEDIA_RATE, IdeaResponse, MediaResponse, TextResponse
from pumpkit.posts.writing.post_writing import revise_version
from pumpkit.posts.writing.versions import WrittenVersion
from pumpkit.posts.writing_state import is_writing, writing_state
from pumpkit.scheduling import reach_warnings, rules, service
from pumpkit.scheduling.mediator.community_lookups import list_past_communities, look_up_community
from pumpkit.scheduling.mediator.responses import (
    BRIEFS_PAGE,
    POSTS_PAGE,
    brief_url,
    community_response,
    own_timing_warnings,
    post_url,
    posting,
    saved_response,
    scheduled_post_response,
    timing_warnings,
    warning_responses,
    x_post_url,
)
from pumpkit.scheduling.mediator.scheduled_posts import (
    cancel_scheduled_post,
    create_scheduled_post,
    edit_scheduled_post,
    media_ids,
    owned_scheduled_post,
    publishing_started,
)
from pumpkit.scheduling.mediator.usage import check_x_posts_room, get_usage
from pumpkit.scheduling.mediator.x_connection import (
    X_CONNECTION_PAGE,
    complete_x_authorization,
    connection_to_publish_on,
    get_x_connection,
)
from pumpkit.scheduling.models import FAILED, PUBLISHED, PUBLISHING, SCHEDULED, ScheduledPost
from pumpkit.scheduling.post_status import (
    PostStatus,
    check_discardable,
    check_takes_feedback,
    check_text_changes,
    post_status,
)
from pumpkit.scheduling.schemas import (
    BriefDetailResponse,
    BriefPostDetailResponse,
    IdeaDetailResponse,
    PlacedMediaResponse,
    PostCountsResponse,
    PostDetailResponse,
    PostListItemResponse,
    PostsPageResponse,
    ReachWarningsResponse,
    ScheduledPostSummaryResponse,
    UploadedMediaResponse,
)

__all__ = [
    "BRIEFS_PAGE",
    "LinkUpload",
    "POSTS_PAGE",
    "UPLOAD_LINKS_PATH",
    "X_CONNECTION_PAGE",
    "attach_media_from_url",
    "attach_scheduled_post_media",
    "attach_text_media",
    "attach_through_link",
    "attached_message",
    "brief_url",
    "cancel_scheduled_post",
    "check_x_posts_room",
    "complete_x_authorization",
    "connection_to_publish_on",
    "create_media_upload_link",
    "create_scheduled_post",
    "discard_post",
    "edit_scheduled_post",
    "edit_text",
    "get_brief",
    "get_post",
    "get_reach_warnings",
    "get_usage",
    "get_x_connection",
    "give_feedback",
    "list_past_communities",
    "list_posts",
    "look_up_community",
    "media_holder",
    "post_url",
    "remove_media",
    "remove_scheduled_post_media",
    "remove_text_media",
    "restore_version",
    "saved_response",
    "scheduled_post_response",
    "set_scheduled_post_media_alt_text",
    "set_text_media_alt_text",
    "start_link_upload",
    "start_media_upload",
]


# Under the API URL; what follows it is a one-time upload link's token.
UPLOAD_LINKS_PATH = "/media-uploads"


async def discard_post(
    db: AsyncSession, storage: FileStorage, user: User, post_id: str, now: datetime
) -> str:
    """
    Delete the User's Draft and its Versions for good, leaving its Idea on its Brief not written;
    its Media files go once that commits. One being written is refused, since the write would land
    on it, and one with no Version yet too: Retry is its way forward, and it was charged nothing.
    The Generations it used stay used. Returns the Brief's id.
    """
    # User before Post, as every path that takes both locks them.
    await users_service.lock_user_id(db, user_id=user.id)
    post = await version_writing.user_post(db, user=user, post_id=post_id, for_update=True)
    scheduled_post = await service.get_for_post(db, post_id=post_id)
    check_discardable(post_status(scheduled_post.state if scheduled_post else None))
    if is_writing(post, now=now):
        raise ConflictError("This post is still being written, so it can't be discarded yet.")
    if post.text_version_number is None:
        raise ConflictError(
            "This post has no version yet, so it can't be discarded. Retry writing it instead."
        )
    brief_id = post.idea.brief_id
    file_keys = await posts_service.discard(db, post=post)
    await db.commit()
    await media_service.delete_files(storage, file_keys)
    return brief_id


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
        posting=posting(scheduled_post, now=now),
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


async def give_feedback(
    db: AsyncSession,
    llm: LLM,
    tasks: TaskRegistry,
    sessions: async_sessionmaker[AsyncSession],
    user: User,
    post_id: str,
    feedback: str,
    format: Optional[Format],
    clock: Clock,
    sent_text: Optional[list[str]] = None,
) -> PostDetailResponse:
    """
    Start writing the Post's next Version from Feedback on its Text in the background, and answer
    with the Post being written; `sent_text` must be the saved Text. The Text stays as it is until
    the Version replaces it, and a write that fails leaves it so.
    """
    now = clock()
    # User then Post, as every write does, so two writes can't both take the last Generation.
    await users_service.lock_user_id(db, user_id=user.id)
    post = await version_writing.user_post(db, user=user, post_id=post_id, for_update=True)
    await _check_takes_feedback(db, post_id=post_id)
    next_version = await version_writing.prepare_next_version(
        db, user=user, post=post, feedback=feedback, format=format, sent_text=sent_text, now=now
    )
    # Only a Draft or a Failed post takes Feedback, and neither has timing warnings to zone.
    response = await get_post(db, user, post_id, now=now, zone=reach_warnings.time_zone(None))
    write = _FeedbackWrite(
        user_id=user.id,
        post_id=post_id,
        started_at=now,
        feedback=feedback,
        next_version=next_version,
    )
    await db.commit()
    await tasks.start(
        _feedback_task_name(post_id), _write_feedback_version(write, llm, sessions, clock)
    )
    return response


def _feedback_task_name(post_id: str) -> str:
    return f"write a version of {post_id} from feedback"


@dataclass(frozen=True)
class _FeedbackWrite:
    """What writing a Version from Feedback needs, read before the request answers."""

    user_id: str
    post_id: str
    # The Post's `writing_since` for this write: a later change to the Text drops this write.
    started_at: datetime
    feedback: str
    next_version: version_writing.NextVersion


async def _write_feedback_version(
    write: _FeedbackWrite,
    llm: LLM,
    sessions: async_sessionmaker[AsyncSession],
    clock: Clock,
) -> None:
    """
    The background task: the model calls with no session open, then the Version and its charge in
    a session of its own, or else the failed attempt in a fresh one.
    """
    next_version = write.next_version
    try:
        written = await revise_version(
            llm,
            next_version.inputs,
            next_version.earlier,
            next_version.starting_text,
            write.feedback,
        )
        await _record_feedback_version(write, written, sessions, clock)
    except Exception as error:
        try:
            await _record_failed_feedback(write, sessions, clock, error)
        finally:
            if not isinstance(error, AppError) or error.reported:
                report_background_exception(_feedback_task_name(write.post_id), error)
            else:
                logger.info("Feedback on post %s recorded as failed: %s", write.post_id, error)


async def _record_feedback_version(
    write: _FeedbackWrite,
    written: WrittenVersion,
    sessions: async_sessionmaker[AsyncSession],
    clock: Clock,
) -> None:
    """
    Takes-Feedback and Media checks run again, since the Post may have been scheduled or its Media
    changed during the calls; a refusal raises, and nothing here is committed.
    """
    next_version = write.next_version
    async with sessions() as db:
        # User before Post, as every path that takes both locks them, since the charge locks the User.
        await users_service.lock_user_id(db, user_id=write.user_id)
        now = clock()
        post = await version_writing.post_still_writing(
            db, user_id=write.user_id, post_id=write.post_id, started_at=write.started_at, now=now
        )
        if post is None:
            return
        scheduled_post = await _check_takes_feedback(db, post_id=write.post_id)
        media_service.check_dropped_parts_media_movable(
            post,
            part_count=len(written.parts),
            first_reply=written.first_reply,
            live_count=_live_count(scheduled_post),
        )
        version = await posts_service.record_version(
            db,
            post=post,
            sequence=next_version.sequence,
            version_number=next_version.number,
            feedback=write.feedback,
            written=written,
            now=now,
            starting_text=next_version.starting_text,
        )
        await version_writing.charge_generation(db, user_id=write.user_id, version=version, now=now)
        await db.commit()


async def _record_failed_feedback(
    write: _FeedbackWrite,
    sessions: async_sessionmaker[AsyncSession],
    clock: Clock,
    error: Exception,
) -> None:
    async with sessions() as db:
        # User before Post, as every path that takes both locks them: the attempt names the User.
        await users_service.lock_user_id(db, user_id=write.user_id)
        now = clock()
        post = await version_writing.post_still_writing(
            db, user_id=write.user_id, post_id=write.post_id, started_at=write.started_at, now=now
        )
        if post is None:
            return
        await version_writing.record_failed_attempt(
            db,
            post=post,
            sequence=write.next_version.sequence,
            feedback=write.feedback,
            format=write.next_version.format,
            error=error,
            now=now,
        )
        await db.commit()


async def restore_version(
    db: AsyncSession, user: User, post_id: str, version_number: int, now: datetime
) -> TextResponse:
    """
    Make one of the Post's Versions its Text, as written. Only a Draft or a Failed Post's, and not
    while a Version is being written.
    """
    post, scheduled_post = await _post_whose_text_changes(db, user=user, post_id=post_id, now=now)
    version = next(
        (v for v in version_writing.versions_of(post) if v.version_number == version_number), None
    )
    if version is None:
        raise NotFoundError(f"This post has no version {version_number}.")
    media_service.check_dropped_parts_media_movable(
        post,
        part_count=len(version.parts or []),
        first_reply=version.first_reply,
        live_count=_live_count(scheduled_post),
    )
    posts_service.set_text_from_version(post, version)
    return await _commit_text(db, user=user, post=post)


async def edit_text(
    db: AsyncSession,
    user: User,
    post_id: str,
    parts: list[str],
    now: datetime,
    first_reply: Optional[bool] = None,
) -> TextResponse:
    """
    Store the User's Parts as the Post's Text. Only a Draft or a Failed Post's, and not while a
    Version is being written. Saving the same Parts again changes nothing, so the web app can
    retry a save.
    """
    post, scheduled_post = await _post_whose_text_changes(db, user=user, post_id=post_id, now=now)
    if scheduled_post is not None:
        live_count = sum(1 for part in scheduled_post.parts if part.x_post_id is not None)
        rules.check_text_keeps_live_parts(live_count, post.text_parts or [], parts)
    posts_service.edit_text(post, parts, first_reply=first_reply)
    return await _commit_text(db, user=user, post=post)


async def attach_text_media(
    db: AsyncSession,
    storage: FileStorage,
    user: User,
    post_id: str,
    part_number: int,
    received: ReceivedMedia,
    now: datetime,
    alt_text: Optional[str] = None,
    link_used: bool = False,
) -> MediaResponse:
    """
    Attach the file to Part `part_number` of the Post's Text, last among its Media, once it is
    media Pumpkit takes and the Part has room. Only a Draft or a Failed Post's, on a Part not
    live on X. Allowed while Feedback writes a Version, which leaves the Text's Media as it is.
    """
    post, scheduled_post = await _post_whose_media_changes(db, user=user, post_id=post_id)
    part_index = part_number - 1
    _check_text_part_takes_media(post, scheduled_post, part_index=part_index)
    checked = await _checked(received)
    media_service.check_text_part_room(post, part_index=part_index, kind=checked.kind)
    media = await media_service.attach_to_text(
        db,
        storage,
        post=post,
        part_index=part_index,
        checked=checked,
        file=received.file,
        now=now,
        alt_text=alt_text,
        link_used=link_used,
    )
    await db.commit()
    return media_service.media_response(media)


async def _checked(received: ReceivedMedia) -> media_files.CheckedMedia:
    return await asyncio.to_thread(
        media_files.check_media,
        received.file,
        received.byte_size,
        duration_ms=received.duration_ms,
        poster=received.poster,
    )


async def start_media_upload(db: AsyncSession, user: User) -> None:
    """
    Before an upload's body arrives: refuse it, uncounted, if X must be reconnected for Media, then
    count it against the rate and commit, so no connection stays held while the upload streams.
    """
    await x_connections_service.check_takes_media(db, user_id=user.id)
    hit_user_limit("attach_text_media", user.id, MEDIA_RATE)
    await db.commit()


async def remove_text_media(db: AsyncSession, user: User, post_id: str, media_id: str) -> None:
    """Take the Media off the Post's Text. Only a Draft or a Failed Post's, on a Part not live."""
    post, scheduled_post = await _post_whose_media_changes(db, user=user, post_id=post_id)
    placed = media_service.text_media_on(post, media_id=media_id)
    _check_not_live(scheduled_post, part_index=placed.part_index)
    media_service.remove_from_text(post, placed)
    await db.commit()


async def set_text_media_alt_text(
    db: AsyncSession, user: User, post_id: str, media_id: str, alt_text: Optional[str]
) -> MediaResponse:
    """
    Describe an image or GIF on the Post's Text, or clear it with None. Only a Draft or a Failed
    Post's, on a Part not live. The Scheduled post the Text becomes carries it with the Media.
    """
    post, scheduled_post = await _post_whose_media_changes(db, user=user, post_id=post_id)
    placed = media_service.text_media_on(post, media_id=media_id)
    _check_not_live(scheduled_post, part_index=placed.part_index)
    media_service.set_alt_text(placed.media, alt_text)
    await db.commit()
    return media_service.media_response(placed.media)


async def attach_scheduled_post_media(
    db: AsyncSession,
    storage: FileStorage,
    user: User,
    scheduled_post_id: str,
    part_number: int,
    received: ReceivedMedia,
    now: datetime,
    alt_text: Optional[str] = None,
    link_used: bool = False,
) -> MediaResponse:
    """
    Attach the file to Part `part_number` of a scheduled or Failed Scheduled post's own copy, last
    among its Media, once it is media Pumpkit takes and the Part has room. The Text keeps its own.
    """
    scheduled_post, media = await _scheduled_post_whose_media_changes(
        db, user=user, scheduled_post_id=scheduled_post_id
    )
    part_index = part_number - 1
    _check_scheduled_post_part_takes_media(scheduled_post, media, part_index=part_index)
    checked = await _checked(received)
    media_service.check_part_room(
        media, part_index=part_index, kind=checked.kind, first_reply=scheduled_post.first_reply
    )
    attached = await media_service.store(
        db,
        storage,
        user_id=user.id,
        checked=checked,
        file=received.file,
        now=now,
        alt_text=alt_text,
        link_used=link_used,
    )
    async with media_service.files_deleted_on_failure(storage, attached):
        media[part_index].append(attached)
        await _save_scheduled_post_media(
            db, scheduled_post_id=scheduled_post_id, media=media, now=now
        )
    await db.commit()
    return media_service.media_response(attached)


async def remove_scheduled_post_media(
    db: AsyncSession, user: User, scheduled_post_id: str, media_id: str, now: datetime
) -> None:
    """Take the Media off a scheduled or Failed Scheduled post's Part not live; the Text keeps its."""
    scheduled_post, media = await _scheduled_post_whose_media_changes(
        db, user=user, scheduled_post_id=scheduled_post_id
    )
    part_index = next(
        (i for i, on_part in enumerate(media) if any(m.id == media_id for m in on_part)), None
    )
    if part_index is None:
        raise NotFoundError("This scheduled post has no such media.")
    _check_not_live(scheduled_post, part_index=part_index)
    media[part_index] = [m for m in media[part_index] if m.id != media_id]
    await _save_scheduled_post_media(db, scheduled_post_id=scheduled_post_id, media=media, now=now)
    await db.commit()


async def set_scheduled_post_media_alt_text(
    db: AsyncSession,
    user: User,
    scheduled_post_id: str,
    media_id: str,
    alt_text: Optional[str],
    now: datetime,
) -> MediaResponse:
    """
    Describe an image or GIF on a waiting Scheduled post's Part not live, or clear it. A Failed
    Post's alt text changes on its Text, which the Scheduled post shares its Media with.
    """
    scheduled_post, media = await _scheduled_post_whose_media_changes(
        db, user=user, scheduled_post_id=scheduled_post_id
    )
    if scheduled_post.state == FAILED:
        raise ConflictError(
            "This scheduled post failed, so its alt text changes on the post's text."
        )
    found = [(i, m) for i, on_part in enumerate(media) for m in on_part if m.id == media_id]
    if not found:
        raise NotFoundError("This scheduled post has no such media.")
    part_index, described = found[0]
    _check_not_live(scheduled_post, part_index=part_index)
    media_service.set_alt_text(described, alt_text)
    await _check_not_claimed(db, scheduled_post_id=scheduled_post_id, now=now)
    await db.commit()
    return media_service.media_response(described)


async def attach_media_from_url(
    db: AsyncSession,
    storage: FileStorage,
    fetcher: MediaUrlFetcher,
    user: User,
    post_id: str,
    part_number: int,
    url: str,
    alt_text: Optional[str],
    now: datetime,
) -> PlacedMediaResponse:
    """
    For AI apps: download the file at `url` and attach it to Part `part_number` where the Post's
    Media changes now: its waiting Scheduled post's own copy, else its Text, with the upload's
    checks. Refused on a Published Post and on a live Part.
    """
    await x_connections_service.check_takes_media(db, user_id=user.id)
    await _check_part_takes_media(db, user=user, post_id=post_id, part_number=part_number)
    # No transaction stays open while the file downloads.
    await db.commit()
    async with fetcher.fetch(url) as received:
        return await _attach_received(
            db,
            storage,
            user=user,
            post_id=post_id,
            part_number=part_number,
            received=received,
            alt_text=alt_text,
            now=now,
        )


async def _attach_received(
    db: AsyncSession,
    storage: FileStorage,
    *,
    user: User,
    post_id: str,
    part_number: int,
    received: ReceivedMedia,
    alt_text: Optional[str],
    now: datetime,
    link_used: bool = False,
) -> PlacedMediaResponse:
    """Attach a file an AI app sent where the Post's Media changes now, with the upload's checks."""
    _, scheduled_post = await _post_with_scheduled_post(db, user=user, post_id=post_id)
    taking = _scheduled_post_taking_media(scheduled_post)
    if taking is None:
        media = await attach_text_media(
            db,
            storage,
            user,
            post_id,
            part_number,
            received,
            now,
            alt_text=alt_text,
            link_used=link_used,
        )
        return PlacedMediaResponse(media=media, on_scheduled_post=False)
    media = await attach_scheduled_post_media(
        db,
        storage,
        user,
        taking.id,
        part_number,
        received,
        now,
        alt_text=alt_text,
        link_used=link_used,
    )
    return PlacedMediaResponse(media=media, on_scheduled_post=True)


def attached_message(part_number: int, *, on_scheduled_post: bool) -> str:
    return f"Attached to part {part_number} of {media_holder(on_scheduled_post)}."


def media_holder(on_scheduled_post: bool) -> str:
    return "the post's scheduled post" if on_scheduled_post else "the post's text"


async def create_media_upload_link(
    db: AsyncSession,
    user: User,
    post_id: str,
    part_number: int,
    alt_text: Optional[str],
    app_connection_id: str,
    now: datetime,
) -> NewUploadLink:
    """
    For AI apps with a shell: a one-time link that attaches the file sent to it to Part
    `part_number`, as `attach_media_from_url` would, refused now for what attaching would refuse.
    It works only while the app connection that asked for it stays connected.
    """
    await x_connections_service.check_takes_media(db, user_id=user.id)
    await _check_part_takes_media(db, user=user, post_id=post_id, part_number=part_number)
    link = await media_upload_links.create(
        db,
        user_id=user.id,
        post_id=post_id,
        part_index=part_number - 1,
        alt_text=alt_text,
        app_connection_id=app_connection_id,
        now=now,
    )
    await db.commit()
    return link


@dataclass(frozen=True)
class LinkUpload:
    """An upload a one-time link let start: whose it is and where its file goes."""

    user: User
    post_id: str
    part_number: int
    alt_text: Optional[str]


async def start_link_upload(db: AsyncSession, token: str, now: datetime) -> LinkUpload:
    """
    Before a link upload's body arrives, with the link as its only credential: refuse what the
    User couldn't do signed in, and what attaching would refuse, then count it against the media
    rate, spend the link and commit, so no connection stays held while the file streams.
    """
    link = await media_upload_links.find_usable(db, token=token, now=now)
    user = await users_service.get_user_by_id(db=db, user_id=link.user_id)
    app_connection = await app_connections_service.get_unrevoked(
        db, user_id=link.user_id, connection_id=link.app_connection_id
    )
    if user is None or not may_hold_session(user) or app_connection is None:
        raise ForbiddenError("This upload link no longer works.", code="UPLOAD_LINK_REFUSED")
    if not await billing_service.has_access(db, user_id=user.id, now=now):
        raise ForbiddenError(SUBSCRIPTION_NEEDED)
    upload = LinkUpload(
        user=user,
        post_id=link.post_id,
        part_number=link.part_index + 1,
        alt_text=link.alt_text,
    )
    await x_connections_service.check_takes_media(db, user_id=user.id)
    await _check_part_takes_media(
        db, user=user, post_id=upload.post_id, part_number=upload.part_number
    )
    hit_user_limit("attach_text_media", user.id, MEDIA_RATE)
    await media_upload_links.spend(db, link=link, now=now)
    await db.commit()
    return upload


async def attach_through_link(
    db: AsyncSession,
    storage: FileStorage,
    upload: LinkUpload,
    received: ReceivedMedia,
    now: datetime,
) -> UploadedMediaResponse:
    """Attach the file a one-time link took where `attach_media_from_url` would."""
    placed = await _attach_received(
        db,
        storage,
        user=upload.user,
        post_id=upload.post_id,
        part_number=upload.part_number,
        received=received,
        alt_text=upload.alt_text,
        now=now,
        link_used=True,
    )
    return UploadedMediaResponse(
        message=attached_message(upload.part_number, on_scheduled_post=placed.on_scheduled_post),
        post_url=post_url(upload.post_id),
        media=placed.media,
    )


async def remove_media(
    db: AsyncSession, user: User, post_id: str, media_id: str, now: datetime
) -> bool:
    """
    For AI apps: take the Media off where the Post's Media changes now, as `attach_media_from_url`
    picks it. Answers whether that was its Scheduled post.
    """
    _, scheduled_post = await _post_with_scheduled_post(db, user=user, post_id=post_id)
    taking = _scheduled_post_taking_media(scheduled_post)
    if taking is None:
        await remove_text_media(db, user, post_id, media_id)
        return False
    await remove_scheduled_post_media(db, user, taking.id, media_id, now)
    return True


async def _post_with_scheduled_post(
    db: AsyncSession, *, user: User, post_id: str
) -> tuple[Post, Optional[ScheduledPost]]:
    post = await version_writing.user_post(db, user=user, post_id=post_id)
    return post, await service.get_for_post(db, post_id=post_id)


def _scheduled_post_taking_media(
    scheduled_post: Optional[ScheduledPost],
) -> Optional[ScheduledPost]:
    """
    The Scheduled post to attach to or remove from while it is waiting or publishing (publishing
    then refuses). None once it failed or published, or with none: the Text takes the change.
    """
    if scheduled_post is None or scheduled_post.state in (FAILED, PUBLISHED):
        return None
    return scheduled_post


async def _check_part_takes_media(
    db: AsyncSession, *, user: User, post_id: str, part_number: int
) -> None:
    """
    Refuses, without locking, what attaching to Part `part_number` would refuse before checking
    the file, so a refusal doesn't wait on a download. Attaching checks again under its locks.
    """
    post, scheduled_post = await _post_with_scheduled_post(db, user=user, post_id=post_id)
    part_index = part_number - 1
    taking = _scheduled_post_taking_media(scheduled_post)
    if taking is not None:
        if taking.state != SCHEDULED:
            raise publishing_started()
        _check_scheduled_post_part_takes_media(
            taking, service.media_by_part(taking), part_index=part_index
        )
        return
    check_text_changes(post_status(scheduled_post.state if scheduled_post else None))
    _check_text_part_takes_media(post, scheduled_post, part_index=part_index)


def _check_text_part_takes_media(
    post: Post, scheduled_post: Optional[ScheduledPost], *, part_index: int
) -> None:
    _check_not_live(scheduled_post, part_index=part_index)
    media_service.check_text_part_room(post, part_index=part_index)


def _check_scheduled_post_part_takes_media(
    scheduled_post: ScheduledPost, media: list[list[Media]], *, part_index: int
) -> None:
    if not 0 <= part_index < len(media):
        raise NotFoundError(f"This scheduled post has no part {part_index + 1}.")
    _check_not_live(scheduled_post, part_index=part_index)
    media_service.check_part_room(
        media, part_index=part_index, first_reply=scheduled_post.first_reply
    )


async def _scheduled_post_whose_media_changes(
    db: AsyncSession, *, user: User, scheduled_post_id: str
) -> tuple[ScheduledPost, list[list[Media]]]:
    """The User's Scheduled post with each Part's Media, once its Media may change."""
    # Serializes with the User's edits, which carry the Media they read over to the new Parts.
    await users_service.lock_user_id(db, user_id=user.id)
    scheduled_post = await owned_scheduled_post(db, user=user, scheduled_post_id=scheduled_post_id)
    if scheduled_post.state not in (SCHEDULED, FAILED):
        raise publishing_started()
    return scheduled_post, service.media_by_part(scheduled_post)


async def _save_scheduled_post_media(
    db: AsyncSession, *, scheduled_post_id: str, media: list[list[Media]], now: datetime
) -> None:
    # The edit only applies while the publisher hasn't claimed it since it was read.
    if not await service.edit(
        db,
        scheduled_post_id=scheduled_post_id,
        parts=None,
        reschedule=None,
        now=now,
        media=media_ids(media),
    ):
        raise publishing_started()


async def _check_not_claimed(db: AsyncSession, *, scheduled_post_id: str, now: datetime) -> None:
    """Refuses a change to the Scheduled post once the publisher has claimed it since it was read."""
    if not await service.edit(
        db, scheduled_post_id=scheduled_post_id, parts=None, reschedule=None, now=now, media=None
    ):
        raise publishing_started()


async def _post_whose_media_changes(
    db: AsyncSession, *, user: User, post_id: str
) -> tuple[Post, Optional[ScheduledPost]]:
    """The User's Post, locked, with its Scheduled post, once its Text's Media may change."""
    # User before Post, as scheduling locks them: a new Media row's key share on the User would
    # otherwise deadlock with a Scheduled post's insert waiting on the Post.
    await users_service.lock_user_id(db, user_id=user.id)
    post = await version_writing.user_post(db, user=user, post_id=post_id, for_update=True)
    scheduled_post = await service.get_for_post(db, post_id=post_id)
    check_text_changes(post_status(scheduled_post.state if scheduled_post else None))
    return post, scheduled_post


def _check_not_live(scheduled_post: Optional[ScheduledPost], *, part_index: int) -> None:
    """On a Failed Post, the Parts already on X went out with the Media they had."""
    if part_index < _live_count(scheduled_post):
        raise ConflictError(f"Part {part_index + 1} is already on X, so its media is set.")


def _live_count(scheduled_post: Optional[ScheduledPost]) -> int:
    if scheduled_post is None:
        return 0
    return sum(1 for part in scheduled_post.parts if part.x_post_id is not None)


async def _post_whose_text_changes(
    db: AsyncSession, *, user: User, post_id: str, now: datetime
) -> tuple[Post, Optional[ScheduledPost]]:
    """The User's Post, locked, with its Scheduled post, once its Text may change."""
    post = await version_writing.user_post(db, user=user, post_id=post_id, for_update=True)
    scheduled_post = await service.get_for_post(db, post_id=post_id)
    check_text_changes(post_status(scheduled_post.state if scheduled_post else None))
    posts_service.take_text(post, now=now)
    return post, scheduled_post


async def _commit_text(db: AsyncSession, *, user: User, post: Post) -> TextResponse:
    char_limit = await version_writing.char_limit_for(db, user_id=user.id)
    text = version_writing.text_response(post, char_limit)
    # Only a Post with a Version has a Text to change.
    if text is None:
        raise RuntimeError(f"Post {post.id} has a changed Text but no Version.")
    await db.commit()
    return text


async def _check_takes_feedback(db: AsyncSession, *, post_id: str) -> Optional[ScheduledPost]:
    scheduled_post = await service.get_for_post(db, post_id=post_id)
    check_takes_feedback(post_status(scheduled_post.state if scheduled_post else None))
    return scheduled_post
