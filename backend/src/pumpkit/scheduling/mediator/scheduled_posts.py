"""Creates, edits and cancels Scheduled posts."""

from datetime import datetime
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
import pumpkit.billing.service as billing_service
import pumpkit.posts.media as media_service
import pumpkit.posts.service as posts_service
import pumpkit.posts.version_writing as version_writing
import pumpkit.x_connection.service as x_connections_service
from pumpkit.auth.models import User
from pumpkit.authors.x_reader import XReader
from pumpkit.core.errors import ConflictError, NotFoundError
from pumpkit.core.photos import PhotoFetcher
from pumpkit.core.storage import FileStorage
from pumpkit.core.time import Clock, as_utc
from pumpkit.posts.models import Media, Post
from pumpkit.scheduling import publish, rules, service, top_up_charges
from pumpkit.scheduling.communities import Community, Destination
from pumpkit.scheduling.mediator.community_lookups import resolve_community
from pumpkit.scheduling.mediator.responses import saved_response
from pumpkit.scheduling.mediator.usage import check_x_posts_room
from pumpkit.scheduling.mediator.x_connection import connection_to_publish_on
from pumpkit.scheduling.models import FAILED, SCHEDULED, ScheduledPost
from pumpkit.scheduling.publishing import publish_scheduled_post
from pumpkit.scheduling.rules import (
    KeepDestination,
    NewScheduledPost,
    ScheduledPostEdit,
    ToCommunity,
    ToProfile,
)
from pumpkit.scheduling.schemas import ScheduledPostSavedResponse
from pumpkit.scheduling.top_up_charges import rebalance_top_ups
from pumpkit.x_connection.x_length import x_post_max_chars
from pumpkit.x_connection.x_publisher import XPublisher


async def create_scheduled_post(
    db: AsyncSession,
    publisher: XPublisher,
    storage: FileStorage,
    reader: XReader,
    user: User,
    new: NewScheduledPost,
    clock: Clock,
    zone: ZoneInfo,
    photo_fetcher: Optional[PhotoFetcher] = None,
) -> ScheduledPostSavedResponse:
    """
    With `publish_now`, published within the request: Published, Failed, or back in scheduled.
    With a GIF or a video it comes back scheduled and `posting`, due now, for the publisher.
    Every check that needs no twitterapi.io call runs before the Community lookup.
    """
    now = clock()
    connection = await connection_to_publish_on(db, user=user)
    # Serializes the User's checks and charges of X posts until the commit.
    await users_service.lock_user_id(db, user_id=user.id)
    post = await version_writing.user_post(db, user=user, post_id=new.post_id)
    # A failed Feedback goes too: a Scheduled post's Text takes no Feedback, so Resend would fail.
    posts_service.take_text(post, now=now)
    if await service.get_for_post(db, post_id=post.id) is not None:
        raise _already_scheduled()
    parts = _text_of(post)
    rules.check_no_link_placeholder(parts)
    rules.check_length(
        parts,
        limit=x_post_max_chars(connection.subscription_type),
        first_reply=post.text_first_reply,
    )
    media = media_service.text_media_by_part(post)
    await _check_media(db, media, user_id=user.id, first_reply=post.text_first_reply)
    publish_at = now if new.publish_now else rules.check_publish_at(new.publish_at, now=now)
    await check_x_posts_room(db, user_id=user.id, publish_at=publish_at, parts=parts, now=now)
    community = (
        await resolve_community(reader, new.community) if new.community is not None else None
    )
    try:
        scheduled_post = await service.create(
            db,
            user_id=user.id,
            x_user_id=connection.x_user_id,
            post_id=post.id,
            parts=parts,
            publish_at=publish_at.replace(second=0, microsecond=0)
            if new.publish_now
            else publish_at,
            now=now,
            destination=Destination(
                community=community, share_with_followers=new.share_with_followers
            ),
            media=media_ids(media),
            first_reply=post.text_first_reply,
        )
    except IntegrityError:
        # Another request scheduled the same Post between the check and the insert.
        raise _already_scheduled()
    await rebalance_top_ups(
        db, user_id=user.id, moments=[as_utc(scheduled_post.publish_at)], now=now
    )
    hand_off = new.publish_now and rules.hands_post_now_to_publisher(
        media_service.kinds_by_part(media), live_count=0
    )
    if new.publish_now and not hand_off:
        return await _post_now(
            db,
            publisher,
            storage,
            scheduled_post_id=scheduled_post.id,
            now=now,
            clock=clock,
            zone=zone,
            photo_fetcher=photo_fetcher,
            # Captured before X is called, so PostHog sees it before the publish's outcome.
            on_committed=lambda: publish.capture_created(scheduled_post, post_now=True),
        )
    await db.commit()
    # Also a Post now handed to the publisher, which publishes it on its next pass.
    publish.capture_created(scheduled_post, post_now=new.publish_now)
    return await saved_response(db, scheduled_post, now=now, zone=zone)


async def _check_media(
    db: AsyncSession,
    media: list[list[Media]],
    *,
    user_id: str,
    live_count: int = 0,
    first_reply: bool,
) -> None:
    """The Media the Parts not live will go out with fits X, is still stored, and can go out."""
    rules.check_media(media_service.kinds_by_part(media), first_reply=first_reply)
    rules.check_media_kept(
        [[m.file_key is not None for m in part] for part in media],
        live_count=live_count,
        first_reply=first_reply,
    )
    rules.check_media_once(media_ids(media), first_reply=first_reply)
    if any(media[live_count:]):
        await x_connections_service.check_takes_media(db, user_id=user_id)


def media_ids(media: list[list[Media]]) -> list[list[str]]:
    return [[m.id for m in part] for part in media]


def _media_after_edit(
    scheduled_post: ScheduledPost, post: Optional[Post], part_count: int
) -> list[list[Media]]:
    """
    Each Part's Media once the edit's Parts replace the ones not live: the Text's from the Post
    `post` copied, else the Scheduled post's own, each staying with the Part in its place.
    """
    current = service.media_by_part(scheduled_post)
    live_count = sum(1 for part in scheduled_post.parts if part.x_post_id is not None)
    if post is not None:
        text = media_service.text_media_by_part(post)
        return current[:live_count] + text[live_count:part_count]
    rules.check_part_count_kept_with_media(
        [bool(part) for part in current],
        live_count=live_count,
        part_count=part_count,
        first_reply=scheduled_post.first_reply,
    )
    return current[:part_count] + [[] for _ in range(part_count - len(current))]


def _already_scheduled() -> ConflictError:
    return ConflictError("This post already has a scheduled post. Edit it, or unschedule it first.")


def _text_of(post: Post) -> list[str]:
    """
    The Parts of the Post's Text, which a Scheduled post copies (ADR 0016), trimmed as typed
    Parts are. The User may have left a Part blank mid-edit.
    """
    if not post.text_parts:
        raise ConflictError("This post has no text to post. Start a new post.")
    parts = [part.strip() for part in post.text_parts]
    rules.check_parts_written(parts, first_reply=post.text_first_reply)
    return parts


async def _post_now(
    db: AsyncSession,
    publisher: XPublisher,
    storage: FileStorage,
    *,
    scheduled_post_id: str,
    now: datetime,
    clock: Clock,
    zone: ZoneInfo,
    photo_fetcher: Optional[PhotoFetcher] = None,
    on_committed: Optional[Callable[[], None]] = None,
) -> ScheduledPostSavedResponse:
    # No commit here: publishing commits the new row along with its claim.
    await publish_scheduled_post(
        db,
        publisher,
        storage,
        scheduled_post_id=scheduled_post_id,
        now=now,
        clock=clock,
        photo_fetcher=photo_fetcher,
        on_committed=on_committed,
    )
    published = await service.get_existing(db, scheduled_post_id=scheduled_post_id)
    return await saved_response(db, published, now=clock(), zone=zone)


async def owned_scheduled_post(
    db: AsyncSession, *, user: User, scheduled_post_id: str
) -> ScheduledPost:
    scheduled_post = await service.get(db, scheduled_post_id=scheduled_post_id)
    if scheduled_post is None or scheduled_post.user_id != user.id:
        raise NotFoundError("Scheduled post not found.")
    return scheduled_post


def publishing_started() -> ConflictError:
    return ConflictError("Publishing has started, so this scheduled post can no longer change.")


async def edit_scheduled_post(
    db: AsyncSession,
    publisher: XPublisher,
    storage: FileStorage,
    reader: XReader,
    user: User,
    scheduled_post_id: str,
    edit: ScheduledPostEdit,
    clock: Clock,
    zone: ZoneInfo,
    photo_fetcher: Optional[PhotoFetcher] = None,
) -> ScheduledPostSavedResponse:
    """
    New Parts or the Post's Text, time, Community or share with followers for a scheduled or Failed
    Scheduled post. A new time, or publish now, reschedules it on the X account connected now,
    so a Failed one gets another try. With publish now it answers like Post now.
    """
    now = clock()
    await users_service.lock_user_id(db, user_id=user.id)
    scheduled_post = await owned_scheduled_post(db, user=user, scheduled_post_id=scheduled_post_id)
    if scheduled_post.state not in (SCHEDULED, FAILED):
        raise publishing_started()
    publish_at_before = as_utc(scheduled_post.publish_at)
    live = [part.text for part in scheduled_post.parts if part.x_post_id is not None]
    parts = edit.parts
    post = None
    first_reply = scheduled_post.first_reply
    if edit.copy_text or edit.reschedules:
        text_post = await version_writing.user_post(db, user=user, post_id=scheduled_post.post_id)
        # A Failed Post may be taking Feedback, whose Version replaces the Text.
        posts_service.check_not_writing(text_post, now=now)
        if edit.copy_text:
            post = text_post
    if post is not None:
        # The Text's Parts in the places of the live ones are already on X as they were.
        parts = live + _text_of(post)[len(live) :]
        first_reply = post.text_first_reply
    elif parts is not None:
        # Typed Parts say nothing of a first reply: it stays only while they keep their number.
        first_reply = first_reply and len(parts) == len(scheduled_post.parts)
        rules.check_parts_written(parts, first_reply=first_reply)
    media = None
    if parts is not None or edit.reschedules:
        # Only what goes out next: a live Part is on X already, whatever it holds.
        going_out = parts if parts is not None else [part.text for part in scheduled_post.parts]
        rules.check_no_link_placeholder(going_out[len(live) :])
    if parts is not None:
        rules.check_live_parts_kept(live, parts)
        media = _media_after_edit(scheduled_post, post, len(parts))
        await _check_media(
            db, media, user_id=user.id, live_count=len(live), first_reply=first_reply
        )
    elif edit.reschedules:
        await _check_media(
            db,
            service.media_by_part(scheduled_post),
            user_id=user.id,
            live_count=len(live),
            first_reply=scheduled_post.first_reply,
        )
    hand_off = edit.publish_now and rules.hands_post_now_to_publisher(
        media_service.kinds_by_part(
            media if media is not None else service.media_by_part(scheduled_post)
        ),
        live_count=len(live),
    )
    reschedule = None
    connection = (
        await connection_to_publish_on(db, user=user)
        if edit.reschedules
        else await x_connections_service.get_connection(db, user_id=user.id)
    )
    if parts is not None:
        subscription_type = connection.subscription_type if connection else None
        rules.check_length(
            parts, limit=x_post_max_chars(subscription_type), first_reply=first_reply
        )
    current = [part.text for part in scheduled_post.parts]
    if connection is not None and edit.reschedules:
        new_publish_at = (
            now.replace(second=0, microsecond=0)
            if edit.publish_now
            else rules.check_publish_at(edit.publish_at, now=now)
        )
        await check_x_posts_room(
            db,
            user_id=user.id,
            publish_at=new_publish_at,
            now=now,
            parts=parts if parts is not None else current,
            excluding_id=scheduled_post_id,
        )
        reschedule = service.Reschedule(publish_at=new_publish_at, x_user_id=connection.x_user_id)
    elif parts is not None and scheduled_post.state == SCHEDULED:
        # A Failed one left in place publishes nothing more, so its new Parts cost nothing yet.
        await check_x_posts_room(
            db,
            user_id=user.id,
            publish_at=as_utc(scheduled_post.publish_at),
            now=now,
            parts=parts,
            excluding_id=scheduled_post_id,
            before=rules.x_posts_in(current),
        )
    destination = await _destination_after_edit(reader, scheduled_post, edit)
    if not await service.edit(
        db,
        scheduled_post_id=scheduled_post_id,
        parts=parts,
        reschedule=reschedule,
        destination=destination,
        now=now,
        media=media_ids(media) if media is not None else None,
        first_reply=first_reply,
    ):
        raise publishing_started()
    moments = [publish_at_before, reschedule.publish_at] if reschedule else [publish_at_before]
    await rebalance_top_ups(db, user_id=user.id, moments=moments, now=now)
    if edit.publish_now and not hand_off:
        return await _post_now(
            db,
            publisher,
            storage,
            scheduled_post_id=scheduled_post_id,
            now=now,
            clock=clock,
            zone=zone,
            photo_fetcher=photo_fetcher,
        )
    await db.commit()
    return await saved_response(
        db,
        await owned_scheduled_post(db, user=user, scheduled_post_id=scheduled_post_id),
        now=now,
        zone=zone,
    )


async def _destination_after_edit(
    reader: XReader, scheduled_post: ScheduledPost, edit: ScheduledPostEdit
) -> Optional[Destination]:
    """Where the Scheduled post goes after the edit, keeping what it leaves unsaid; None if unchanged."""
    change = edit.destination
    if isinstance(change, KeepDestination) and edit.share_with_followers is None:
        return None
    community: Optional[Community]
    match change:
        case ToCommunity(pasted=pasted):
            community = await resolve_community(reader, pasted)
        case ToProfile():
            community = None
        case KeepDestination():
            community = (
                Community(id=scheduled_post.community_id, name=scheduled_post.community_name)
                if scheduled_post.community_id is not None
                else None
            )
    share_with_followers = edit.share_with_followers
    if share_with_followers is None:
        share_with_followers = scheduled_post.share_with_followers
    return Destination(community=community, share_with_followers=share_with_followers)


async def cancel_scheduled_post(
    db: AsyncSession, user: User, scheduled_post_id: str, now: datetime
) -> str:
    """
    Delete a scheduled or Failed Scheduled post, which makes its Post a Draft again. Its live
    Parts keep counting as X posts, with what they took from Top-ups. Returns the Post's id.
    """
    await users_service.lock_user_id(db, user_id=user.id)
    scheduled_post = await owned_scheduled_post(db, user=user, scheduled_post_id=scheduled_post_id)
    post_id = scheduled_post.post_id
    publish_at = as_utc(scheduled_post.publish_at)
    if any(part.x_post_id for part in scheduled_post.parts):
        if not await top_up_charges.keep_live_parts_counted(
            db, user_id=user.id, scheduled_post_id=scheduled_post_id, publish_at=publish_at, now=now
        ):
            raise publishing_started()
    # Postgres cascades this from the delete; SQLite skips foreign keys without a pragma.
    await billing_service.give_back_charges(db, scheduled_post_id=scheduled_post_id)
    if not await service.cancel(db, scheduled_post_id=scheduled_post_id):
        raise publishing_started()
    await rebalance_top_ups(db, user_id=user.id, moments=[publish_at], now=now)
    await db.commit()
    return post_id
