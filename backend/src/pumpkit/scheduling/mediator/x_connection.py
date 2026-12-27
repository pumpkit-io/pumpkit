"""The User's X connection: reading it, completing its authorization and publishing on it."""

from datetime import datetime

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
import pumpkit.x_connection.service as x_connections_service
from pumpkit.auth.models import User
from pumpkit.core.errors import BadRequestError, ConflictError
from pumpkit.core.photos import PhotoFetcher
from pumpkit.scheduling import service
from pumpkit.scheduling.schemas import XConnectionResponse
from pumpkit.x_connection.models import XConnection
from pumpkit.x_connection.profile_photo import sync_photo
from pumpkit.x_connection.x_length import has_premium, x_post_max_chars
from pumpkit.x_connection.x_publisher import X_SCOPES, XPublisher, XReconnectNeededError

X_CONNECTION_PAGE = x_connections_service.X_CONNECTION_PAGE


async def connection_to_publish_on(db: AsyncSession, *, user: User) -> XConnection:
    """The X connection a new or rescheduled Scheduled post targets, or a 409."""
    connection = await x_connections_service.get_connection(db, user_id=user.id)
    if connection is None:
        raise ConflictError("Connect your X account first.", fix_page=X_CONNECTION_PAGE)
    if x_connections_service.needs_reconnect(connection, user):
        raise ConflictError(
            "X no longer accepts Pumpkit's access to your account. Reconnect X first.",
            fix_page=X_CONNECTION_PAGE,
        )
    return connection


async def _x_connection_response(
    db: AsyncSession, connection: XConnection, user: User
) -> XConnectionResponse:
    return XConnectionResponse(
        handle=connection.handle,
        char_limit=x_post_max_chars(connection.subscription_type),
        premium=has_premium(connection.subscription_type),
        needs_reconnect=x_connections_service.needs_reconnect(connection, user),
        needs_reconnect_for_media=x_connections_service.needs_reconnect_for_media(connection),
        scheduled_posts_waiting=await service.count_waiting(
            db, user_id=connection.user_id, x_user_id=connection.x_user_id
        ),
        photo_url=connection.photo_url,
        offer_photo=False,
    )


def _owned_elsewhere(handle: str) -> ConflictError:
    return ConflictError(f"@{handle} is already connected to another Pumpkit account.")


async def get_x_connection(db: AsyncSession, user: User) -> XConnectionResponse:
    connection = await x_connections_service.get_connection(db, user_id=user.id)
    if connection is None:
        raise x_connections_service.XConnectionNotFoundError()
    return await _x_connection_response(db, connection, user)


async def complete_x_authorization(
    db: AsyncSession,
    publisher: XPublisher,
    photo_fetcher: PhotoFetcher,
    user: User,
    code: str,
    state: str,
    now: datetime,
) -> XConnectionResponse:
    """Restore publishing access only for the signed-in X identity."""
    user_id = user.id
    code_verifier = await x_connections_service.consume(db, user_id=user_id, state=state, now=now)
    # Commit the delete before calling X: the state is then spent even if X fails, and no
    # transaction stays open across X's calls.
    await db.commit()
    if code_verifier is None:
        raise BadRequestError("This X authorization expired or was already used. Connect X again.")

    try:
        tokens = await publisher.exchange_code(
            code=code,
            code_verifier=code_verifier,
            now=now,
            required_scopes=X_SCOPES,
        )
        account = await publisher.fetch_account(access_token=tokens.access_token)
    except XReconnectNeededError:
        raise BadRequestError("X didn't give Pumpkit access to your account. Connect X again.")

    user = await users_service.require_locked_user(db, user_id=user_id, clock=lambda: now)
    if user.x_user_id != account.user_id:
        expected = f"@{user.x_handle}" if user.x_handle else "the X account you signed in with"
        raise ConflictError(
            f"Reconnect the same X account, {expected}. Sign out of X and retry with that account.",
            code="X_ACCOUNT_MISMATCH",
        )

    # The grant isn't revoked here: X may scope revocation to the account, cutting off its owner.
    owner = await x_connections_service.get_connection_by_x_user_id(db, x_user_id=account.user_id)
    if owner is not None and owner.user_id != user_id:
        raise _owned_elsewhere(account.handle)
    try:
        if user.x_user_id is not None:
            user.x_handle = account.handle
        connection = await x_connections_service.save_connection(
            db, user_id=user_id, account=account, tokens=tokens, now=now
        )
        await sync_photo(db, user, photo_url=account.photo_url, photo_fetcher=photo_fetcher)
        await db.commit()
    except IntegrityError:
        # Another User connected the same X account between the check and the save.
        raise _owned_elsewhere(account.handle)
    return await _x_connection_response(db, connection, user)
