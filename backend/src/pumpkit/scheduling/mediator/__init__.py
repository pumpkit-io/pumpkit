import asyncio
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
import pumpkit.billing.service as billing_service
import pumpkit.connected_apps.service.connections as app_connections_service
import pumpkit.posts.media as media_service
import pumpkit.posts.media_files as media_files
import pumpkit.posts.media_upload_links as media_upload_links
import pumpkit.posts.version_writing as version_writing
import pumpkit.x_connection.service as x_connections_service
from pumpkit.auth.models import User
from pumpkit.auth.service.sessions import may_hold_session
from pumpkit.billing.dependencies import SUBSCRIPTION_NEEDED
from pumpkit.core.errors import ConflictError, ForbiddenError, NotFoundError
from pumpkit.core.rate_limit import hit_user_limit
from pumpkit.core.storage import FileStorage
from pumpkit.posts.media_fetcher import MediaUrlFetcher
from pumpkit.posts.media_upload import ReceivedMedia
from pumpkit.posts.media_upload_links import NewUploadLink
from pumpkit.posts.models import Media, Post
from pumpkit.posts.schemas import MEDIA_RATE, MediaResponse
from pumpkit.scheduling import service
from pumpkit.scheduling.mediator.community_lookups import list_past_communities, look_up_community
from pumpkit.scheduling.mediator.feedback import give_feedback
from pumpkit.scheduling.mediator.post_reading import (
    get_brief,
    get_post,
    get_reach_warnings,
    list_posts,
)
from pumpkit.scheduling.mediator.post_text import (
    check_not_live,
    discard_post,
    edit_text,
    restore_version,
)
from pumpkit.scheduling.mediator.responses import (
    BRIEFS_PAGE,
    POSTS_PAGE,
    brief_url,
    post_url,
    saved_response,
    scheduled_post_response,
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
from pumpkit.scheduling.models import FAILED, PUBLISHED, SCHEDULED, ScheduledPost
from pumpkit.scheduling.post_status import check_text_changes, post_status
from pumpkit.scheduling.schemas import PlacedMediaResponse, UploadedMediaResponse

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
    check_not_live(scheduled_post, part_index=placed.part_index)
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
    check_not_live(scheduled_post, part_index=placed.part_index)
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
    check_not_live(scheduled_post, part_index=part_index)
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
    check_not_live(scheduled_post, part_index=part_index)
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
    check_not_live(scheduled_post, part_index=part_index)
    media_service.check_text_part_room(post, part_index=part_index)


def _check_scheduled_post_part_takes_media(
    scheduled_post: ScheduledPost, media: list[list[Media]], *, part_index: int
) -> None:
    if not 0 <= part_index < len(media):
        raise NotFoundError(f"This scheduled post has no part {part_index + 1}.")
    check_not_live(scheduled_post, part_index=part_index)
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
