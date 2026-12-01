"""
The steps of publishing a Scheduled post on X (ADR 0007), sequenced by `publishing`.
Flushes and never commits: `publishing` commits the claim and any rotated tokens before X.
"""

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, Optional

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
import pumpkit.billing.service as subscriptions_service
import pumpkit.posts.media as media_service
import pumpkit.x_connection.service as x_connections_service
from pumpkit.billing.entitlement import Entitlement
from pumpkit.core.analytics import posthog_client
from pumpkit.core.logging import logger
from pumpkit.core.photos import PhotoFetcher
from pumpkit.core.storage import FileStorage, StoredFileNotFoundError
from pumpkit.core.time import as_utc
from pumpkit.posts.formats import format_of, part_name
from pumpkit.posts.models import MEDIA_GIF, MEDIA_IMAGE, MEDIA_VIDEO, Media, MediaKind
from pumpkit.scheduling import service
from pumpkit.scheduling.models import ScheduledPost, ScheduledPostPart
from pumpkit.x_connection.models import XConnection
from pumpkit.x_connection.profile_photo import sync_photo
from pumpkit.x_connection.x_publisher import (
    MediaCategory,
    TokenForCall,
    XMediaRefusedError,
    XNotReceivedError,
    XPostRejectedError,
    XPublisher,
    XPublisherError,
    XPublisherNotConfiguredError,
    XRateLimitedError,
    XReconnectNeededError,
)

# Refresh an access token this close to expiry, so it can't lapse during the call to X.
REFRESH_MARGIN = timedelta(minutes=5)

# A Scheduled post X never took (429, refused connection) is retried until it has waited this long
# between attempts, then Failed. Calling X again is safe only because X surely didn't publish it.
RETRY_WINDOW = timedelta(minutes=15)
FIRST_BACKOFF = timedelta(minutes=1)

# The analytics reason category of a Failed Scheduled post.
FailureCategory = Literal[
    "not_subscribed",
    "x_account_changed",
    "reconnect_needed",
    "x_unavailable",
    "refused_by_x",
    "outcome_unknown",
    "media_missing",
    "media_not_sent",
]

# What X calls each kind of Media on upload.
_CATEGORIES: dict[MediaKind, MediaCategory] = {
    MEDIA_IMAGE: "tweet_image",
    MEDIA_GIF: "tweet_gif",
    MEDIA_VIDEO: "tweet_video",
}

NOT_SUBSCRIBED_REASON = "Not published: your subscription had ended. Subscribe, then reschedule it."
X_ACCOUNT_CHANGED_REASON = (
    "Not published: the X account it was for is no longer connected to Pumpkit."
)
RECONNECT_NEEDED = (
    "X no longer accepts Pumpkit's access to your account. Reconnect X, then reschedule it."
)
RECONNECT_NEEDED_REASON = f"Not published: {RECONNECT_NEEDED}"
X_UNAVAILABLE = "X was busy or unreachable. Try again in a few minutes."
X_UNAVAILABLE_REASON = f"Not published: {X_UNAVAILABLE}"
OUTCOME_UNKNOWN_REASON = (
    "X didn't confirm this post. It may have been published. Check your X profile."
)
MEDIA_MISSING = "its media is no longer stored. Remove the media, attach it again, then reschedule."
MEDIA_NOT_SENT = "Pumpkit couldn't send its media to X. Reschedule it to try again."
# X answers a Community post from a non-member with a 403, and can't be asked about membership.
COMMUNITY_MEMBERSHIP_HINT = (
    "Check that your X account is a member of this community and allowed to post in it."
)

# A publish renews its claim before each call to X, and each call is bounded well under this, so
# a Scheduled post publishing this long since its last renewal lost its publisher.
STUCK_AFTER = timedelta(minutes=10)
# One Media's chunked upload and X's processing of it; the adapter's own processing cap is lower.
UPLOAD_LIMIT = timedelta(minutes=5)
# A video's, up to 512 MB: the claim is renewed before each of its calls to X, each far shorter.
VIDEO_UPLOAD_LIMIT = timedelta(hours=2)
X_CALL_LIMIT = timedelta(minutes=2)


@dataclass
class Failed(Exception):
    category: FailureCategory
    reason: str


@dataclass
class Recovered:
    published: list[ScheduledPost]
    failed: list[ScheduledPost]


async def recover_stuck(
    db: AsyncSession, *, publishing_since: datetime, user_ids: list[str], now: datetime
) -> Recovered:
    """
    Settle the Scheduled posts of `user_ids` a crashed publisher left in publishing since before
    `publishing_since`. One with every Part live is Published; any other is Failed, since X may
    have taken the Part in flight, and a Thread's reason names its first Part not live.
    """
    published_ids = await service.publish_stuck(
        db, publishing_since=publishing_since, user_ids=user_ids, now=now
    )
    failed_ids = await service.fail_stuck(
        db,
        publishing_since=publishing_since,
        user_ids=user_ids,
        reason=OUTCOME_UNKNOWN_REASON,
        now=now,
    )
    published = [
        await service.get_existing(db, scheduled_post_id=scheduled_post_id)
        for scheduled_post_id in published_ids
    ]
    failed = [
        await service.get_existing(db, scheduled_post_id=scheduled_post_id)
        for scheduled_post_id in failed_ids
    ]
    for scheduled_post in failed:
        not_live = next(part for part in scheduled_post.parts if part.x_post_id is None)
        subject = _subject(scheduled_post, not_live)
        if subject is not None:
            await service.record_failed(
                db, scheduled_post, reason=_outcome_unknown(subject), now=now
            )
    return Recovered(published=published, failed=failed)


async def connection_to_publish_on(
    db: AsyncSession, scheduled_post: ScheduledPost, *, now: Optional[datetime] = None
) -> XConnection:
    """The X connection, row-locked until the next commit, or `Failed`."""
    await require_access(db, user_id=scheduled_post.user_id, now=now)
    return await connection_still_publishing_on(db, scheduled_post)


async def connection_still_publishing_on(
    db: AsyncSession, scheduled_post: ScheduledPost
) -> XConnection:
    """The X connection a publish under way goes on with, row-locked until the next commit."""
    connection = await x_connections_service.lock_connection(db, user_id=scheduled_post.user_id)
    if connection is None or connection.x_user_id != scheduled_post.x_user_id:
        raise Failed("x_account_changed", X_ACCOUNT_CHANGED_REASON)
    user = await users_service.get_user_by_id(db, scheduled_post.user_id)
    if user is None or x_connections_service.needs_reconnect(connection, user):
        raise Failed("reconnect_needed", RECONNECT_NEEDED_REASON)
    return connection


async def fresh_access_token(
    db: AsyncSession,
    publisher: XPublisher,
    connection: XConnection,
    photo_fetcher: PhotoFetcher,
    *,
    now: datetime,
) -> str:
    """
    Refreshed when near expiry. Flushes the rotated tokens, or the needs-reconnect flag before
    raising `Failed`; call it under the X connection's row lock.
    """
    if as_utc(connection.access_token_expires_at) - now > REFRESH_MARGIN:
        access_token = x_connections_service.access_token(connection)
        if not access_token:
            await x_connections_service.flag_needs_reconnect(db, connection, now=now)
            raise Failed("reconnect_needed", RECONNECT_NEEDED_REASON)
        return access_token

    refresh_token = x_connections_service.refresh_token(connection)
    if not refresh_token:
        await x_connections_service.flag_needs_reconnect(db, connection, now=now)
        raise Failed("reconnect_needed", RECONNECT_NEEDED_REASON)
    try:
        tokens = await publisher.refresh(refresh_token=refresh_token, now=now)
    except XReconnectNeededError:
        await x_connections_service.flag_needs_reconnect(db, connection, now=now)
        raise Failed("reconnect_needed", RECONNECT_NEEDED_REASON)
    except XPublisherError:
        raise Failed("x_unavailable", X_UNAVAILABLE_REASON)
    await x_connections_service.save_tokens(db, connection, tokens=tokens, now=now)
    user = await users_service.get_user_by_id(db, connection.user_id)
    if user is None or x_connections_service.needs_reconnect(connection, user):
        await x_connections_service.flag_needs_reconnect(db, connection, now=now)
        raise Failed("reconnect_needed", RECONNECT_NEEDED_REASON)
    try:
        account = await publisher.fetch_account(access_token=tokens.access_token)
    except XPublisherError:
        # What users/me last said stands until the next refresh; the publish goes on.
        return tokens.access_token
    await x_connections_service.save_account(db, connection, account=account, now=now)
    await sync_photo(db, user, photo_url=account.photo_url, photo_fetcher=photo_fetcher)
    return tokens.access_token


async def call_x(
    publisher: XPublisher,
    scheduled_post: ScheduledPost,
    part: ScheduledPostPart,
    *,
    reply_to: Optional[str],
    access_token: str,
    media_ids: list[str],
) -> str:
    """
    X's post id for `part`, or `Failed`, whose reason names the Part in a Thread. Outlasting
    `X_CALL_LIMIT` is "outcome_unknown": X may have taken it.
    """
    subject = _subject(scheduled_post, part)
    try:
        async with asyncio.timeout(X_CALL_LIMIT.total_seconds()):
            return await publisher.publish(
                access_token=access_token,
                text=part.text,
                community_id=scheduled_post.community_id,
                share_with_followers=scheduled_post.share_with_followers,
                reply_to=reply_to,
                media_ids=media_ids,
            )
    except XReconnectNeededError:
        raise Failed("reconnect_needed", _not_published(subject, RECONNECT_NEEDED))
    except (XRateLimitedError, XNotReceivedError, XPublisherNotConfiguredError):
        raise Failed("x_unavailable", _not_published(subject, X_UNAVAILABLE))
    except XPostRejectedError as rejected:
        reason = f"X refused {subject or 'the post'}: {rejected.message}"
        if scheduled_post.community_id and rejected.x_status == 403:
            reason = f"{reason} {COMMUNITY_MEMBERSHIP_HINT}"
        raise Failed("refused_by_x", reason)
    except (XPublisherError, TimeoutError):
        raise Failed("outcome_unknown", _outcome_unknown(subject))


async def upload_media(
    publisher: XPublisher,
    storage: FileStorage,
    scheduled_post: ScheduledPost,
    part: ScheduledPostPart,
    media: Media,
    *,
    token_for_call: TokenForCall,
) -> str:
    """
    X's media id for one of the Part's `media`, or `Failed`, which `token_for_call` may raise too.
    X has published nothing for the Part yet, so one X didn't take may be tried again.
    """
    subject = _subject(scheduled_post, part)
    if media.file_key is None:
        raise Failed("media_missing", _not_published(subject, MEDIA_MISSING))
    try:
        source = await storage.open(media.file_key)
    except StoredFileNotFoundError:
        raise Failed("media_missing", _not_published(subject, MEDIA_MISSING))
    except (OSError, ValueError):
        logger.exception("Reading the stored file of media %s failed", media.id)
        raise Failed("media_not_sent", _not_published(subject, MEDIA_NOT_SENT))
    try:
        with source:
            limit = VIDEO_UPLOAD_LIMIT if media.kind == MEDIA_VIDEO else UPLOAD_LIMIT
            async with asyncio.timeout(limit.total_seconds()) as upload_timeout:

                async def token_outside_the_limit() -> str:
                    # Never cancel a refresh or commit midway; a passed limit fires at the next call.
                    deadline = upload_timeout.when()
                    upload_timeout.reschedule(None)
                    try:
                        return await token_for_call()
                    finally:
                        upload_timeout.reschedule(deadline)

                return await publisher.upload_media(
                    token_for_call=token_outside_the_limit,
                    source=source,
                    byte_size=media.byte_size,
                    content_type=media.content_type,
                    category=_CATEGORIES[media.kind],
                )
    except XReconnectNeededError:
        raise Failed("reconnect_needed", _not_published(subject, RECONNECT_NEEDED))
    except XMediaRefusedError as refused:
        where = f"the media on {subject}" if subject else "the post's media"
        raise Failed("refused_by_x", f"X refused {where}: {refused.message}")
    except (XPublisherError, TimeoutError):
        raise Failed("x_unavailable", _not_published(subject, X_UNAVAILABLE))
    except OSError:
        # Reading the file between chunks; X was sent no post.
        logger.exception("Reading the stored file of media %s failed", media.id)
        raise Failed("media_not_sent", _not_published(subject, MEDIA_NOT_SENT))


async def set_alt_text(
    publisher: XPublisher,
    scheduled_post: ScheduledPost,
    part: ScheduledPostPart,
    alt_text: str,
    *,
    x_media_id: str,
    access_token: str,
) -> None:
    """Set alt text on X's upload `x_media_id`, or `Failed` as an upload would be."""
    subject = _subject(scheduled_post, part)
    try:
        async with asyncio.timeout(X_CALL_LIMIT.total_seconds()):
            await publisher.set_alt_text(
                access_token=access_token, media_id=x_media_id, alt_text=alt_text
            )
    except XReconnectNeededError:
        raise Failed("reconnect_needed", _not_published(subject, RECONNECT_NEEDED))
    except XMediaRefusedError as refused:
        where = f"the media on {subject}" if subject else "the post's media"
        raise Failed("refused_by_x", f"X refused the alt text of {where}: {refused.message}")
    except (XPublisherError, TimeoutError):
        raise Failed("x_unavailable", _not_published(subject, X_UNAVAILABLE))


async def drop_unpublished_text_media(db: AsyncSession, scheduled_post: ScheduledPost) -> None:
    """
    Drop from the Post's Text the Media the Scheduled post's live Parts didn't publish there, and
    once every Part is live, past its last Part too, so the sweep deletes it. Flushes.
    """
    by_part = service.media_by_part(scheduled_post)
    live = [media for part, media in zip(scheduled_post.parts, by_part) if part.x_post_id]
    await media_service.keep_only_published_text_media(
        db,
        post_id=scheduled_post.post_id,
        published=[[one.id for one in media] for media in live],
        complete=len(live) == len(scheduled_post.parts),
    )


# Media whose failed file delete was logged as an error, so the sweep's retries log it once.
_FAILED_DELETES_LOGGED: set[str] = set()


async def delete_published_files(storage: FileStorage, media: list[Media]) -> None:
    """
    Delete the files of a live Part's Media, keeping their previews. A failed delete is logged,
    as an error once per Media, and left for the sweep. Flushes nothing.
    """
    for one in media:
        if one.file_key is None:
            continue
        try:
            await storage.delete(one.file_key)
        except (OSError, ValueError):
            # Left on disk: the Part is live, so its file is never read again.
            level = logging.DEBUG if one.id in _FAILED_DELETES_LOGGED else logging.ERROR
            logger.log(level, "Deleting the published file of %s failed", one.id, exc_info=True)
            _FAILED_DELETES_LOGGED.add(one.id)
            continue
        _FAILED_DELETES_LOGGED.discard(one.id)
        one.file_key = None


def _subject(scheduled_post: ScheduledPost, part: ScheduledPostPart) -> Optional[str]:
    return part_name(
        part.position + 1, len(scheduled_post.parts), first_reply=scheduled_post.first_reply
    )


def _not_published(subject: Optional[str], why: str) -> str:
    return f"{subject.capitalize()} not published: {why}" if subject else f"Not published: {why}"


def _outcome_unknown(subject: Optional[str]) -> str:
    if subject is None:
        return OUTCOME_UNKNOWN_REASON
    return f"X didn't confirm {subject}. It may have been published. Check your X profile."


async def record_failure(
    db: AsyncSession, scheduled_post: ScheduledPost, failed: Failed, *, now: datetime
) -> bool:
    """
    Flushes Failed, or, for one X never took, back to scheduled with a backoff until its waits
    fill `RETRY_WINDOW`. True when it became Failed.
    """
    next_attempt_at = _next_attempt_at(scheduled_post, now=now)
    if failed.category == "x_unavailable" and next_attempt_at:
        await service.release_for_retry(
            db, scheduled_post, next_attempt_at=next_attempt_at, now=now
        )
        return False
    await service.record_failed(db, scheduled_post, reason=failed.reason, now=now)
    return True


def _next_attempt_at(scheduled_post: ScheduledPost, *, now: datetime) -> Optional[datetime]:
    """
    Doubling from `FIRST_BACKOFF` until the waits fill `RETRY_WINDOW`, then None. Time spent in
    attempts doesn't count, so an upload X refuses an hour in still gets its retries.
    """
    waited = FIRST_BACKOFF * (2**scheduled_post.retry_count - 1)
    wait = min(FIRST_BACKOFF * 2**scheduled_post.retry_count, RETRY_WINDOW - waited)
    if wait <= timedelta(0):
        return None
    return now + wait


def _shape(scheduled_post: ScheduledPost) -> dict[str, object]:
    return {
        "format": format_of(scheduled_post.parts, first_reply=scheduled_post.first_reply),
        "part_count": len(scheduled_post.parts),
        "has_media": bool(scheduled_post.media),
    }


def _where(scheduled_post: ScheduledPost) -> dict[str, object]:
    properties: dict[str, object] = {
        # Kept as "final" for the event's history: every Scheduled post is copied from a Version.
        "source": "final",
        "destination": "community" if scheduled_post.community_id else "profile",
    }
    if scheduled_post.community_id:
        properties["share_with_followers"] = scheduled_post.share_with_followers
    return properties


def capture_created(scheduled_post: ScheduledPost, *, post_now: bool) -> None:
    posthog_client.capture(
        "scheduled_post_created",
        distinct_id=scheduled_post.user_id,
        properties={
            "format": format_of(scheduled_post.parts, first_reply=scheduled_post.first_reply),
            "part_count": len(scheduled_post.parts),
            "post_now": post_now,
            **_where(scheduled_post),
        },
    )


def capture_published(scheduled_post: ScheduledPost) -> None:
    posthog_client.capture(
        "scheduled_post_published",
        distinct_id=scheduled_post.user_id,
        properties={**_where(scheduled_post), **_shape(scheduled_post)},
    )


def capture_failed(scheduled_post: ScheduledPost, category: FailureCategory) -> None:
    posthog_client.capture(
        "scheduled_post_failed",
        distinct_id=scheduled_post.user_id,
        properties={"reason": category, **_shape(scheduled_post)},
    )


def check_access(entitlement: Entitlement, *, now: datetime) -> None:
    if not replace(entitlement, now=now).has_access:
        raise Failed("not_subscribed", NOT_SUBSCRIBED_REASON)


async def require_access(db: AsyncSession, *, user_id: str, now: Optional[datetime] = None) -> None:
    entitlement = await subscriptions_service.get_entitlement(db, user_id=user_id, now=now)
    check_access(entitlement, now=entitlement.now)
