from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
import pumpkit.billing.service as billing_service
import pumpkit.connected_apps.service.connections as app_connections_service
import pumpkit.posts.media_upload_links as media_upload_links
import pumpkit.x_connection.service as x_connections_service
from pumpkit.auth.models import User
from pumpkit.auth.service.sessions import may_hold_session
from pumpkit.billing.dependencies import SUBSCRIPTION_NEEDED
from pumpkit.core.errors import ForbiddenError
from pumpkit.core.rate_limit import hit_user_limit
from pumpkit.core.storage import FileStorage
from pumpkit.posts.media_upload import ReceivedMedia
from pumpkit.posts.media_upload_links import NewUploadLink
from pumpkit.posts.schemas import MEDIA_RATE
from pumpkit.scheduling.mediator.community_lookups import list_past_communities, look_up_community
from pumpkit.scheduling.mediator.feedback import give_feedback
from pumpkit.scheduling.mediator.post_media import (
    attach_media_from_url,
    attach_received,
    attach_scheduled_post_media,
    attach_text_media,
    attached_message,
    check_part_takes_media,
    media_holder,
    remove_media,
    remove_scheduled_post_media,
    remove_text_media,
    set_scheduled_post_media_alt_text,
    set_text_media_alt_text,
    start_media_upload,
)
from pumpkit.scheduling.mediator.post_reading import (
    get_brief,
    get_post,
    get_reach_warnings,
    list_posts,
)
from pumpkit.scheduling.mediator.post_text import discard_post, edit_text, restore_version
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
)
from pumpkit.scheduling.mediator.usage import check_x_posts_room, get_usage
from pumpkit.scheduling.mediator.x_connection import (
    X_CONNECTION_PAGE,
    complete_x_authorization,
    connection_to_publish_on,
    get_x_connection,
)
from pumpkit.scheduling.schemas import UploadedMediaResponse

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
    await check_part_takes_media(db, user=user, post_id=post_id, part_number=part_number)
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
    await check_part_takes_media(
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
    placed = await attach_received(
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
