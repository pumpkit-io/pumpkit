"""Changes a Post's Text by hand, and discards Drafts."""

from datetime import datetime
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
import pumpkit.posts.media as media_service
import pumpkit.posts.service as posts_service
import pumpkit.posts.version_writing as version_writing
from pumpkit.auth.models import User
from pumpkit.core.errors import ConflictError, NotFoundError
from pumpkit.core.storage import FileStorage
from pumpkit.posts.models import Post
from pumpkit.posts.schemas import TextResponse
from pumpkit.posts.writing_state import is_writing
from pumpkit.scheduling import rules, service
from pumpkit.scheduling.models import ScheduledPost
from pumpkit.scheduling.post_status import check_discardable, check_text_changes, post_status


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
        live_count=live_part_count(scheduled_post),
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


def check_not_live(scheduled_post: Optional[ScheduledPost], *, part_index: int) -> None:
    """On a Failed Post, the Parts already on X went out with the Media they had."""
    if part_index < live_part_count(scheduled_post):
        raise ConflictError(f"Part {part_index + 1} is already on X, so its media is set.")


def live_part_count(scheduled_post: Optional[ScheduledPost]) -> int:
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
