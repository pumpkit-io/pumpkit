"""Writes the Version a piece of Feedback asks for, in the background."""

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import pumpkit.auth.service.users as users_service
import pumpkit.posts.media as media_service
import pumpkit.posts.service as posts_service
import pumpkit.posts.version_writing as version_writing
from pumpkit.auth.models import User
from pumpkit.core.background import TaskRegistry
from pumpkit.core.errors import AppError, report_background_exception
from pumpkit.core.llm import LLM
from pumpkit.core.logging import logger
from pumpkit.core.time import Clock
from pumpkit.posts.formats import Format
from pumpkit.posts.writing.post_writing import revise_version
from pumpkit.posts.writing.versions import WrittenVersion
from pumpkit.scheduling import reach_warnings, service
from pumpkit.scheduling.mediator.post_reading import get_post
from pumpkit.scheduling.mediator.post_text import live_part_count
from pumpkit.scheduling.models import ScheduledPost
from pumpkit.scheduling.post_status import check_takes_feedback, post_status
from pumpkit.scheduling.schemas import PostDetailResponse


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
            live_count=live_part_count(scheduled_post),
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


async def _check_takes_feedback(db: AsyncSession, *, post_id: str) -> Optional[ScheduledPost]:
    scheduled_post = await service.get_for_post(db, post_id=post_id)
    check_takes_feedback(post_status(scheduled_post.state if scheduled_post else None))
    return scheduled_post
