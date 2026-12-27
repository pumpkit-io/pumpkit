"""Previews, creates and recovers Plan changes."""

import hashlib

from sqlalchemy.ext.asyncio import AsyncSession

import pumpkit.auth.service.users as users_service
from pumpkit.auth.models import User
from pumpkit.billing import plan_changes
from pumpkit.billing.gateway import BillingGateway
from pumpkit.billing.models import PlanChange
from pumpkit.billing.schemas import PlanChangePreviewResponse, PlanChangeRequest, PlanChangeResponse
from pumpkit.core.errors import ConflictError, NotFoundError
from pumpkit.core.time import Clock


async def preview_plan_change(
    db: AsyncSession, gateway: BillingGateway, user: User, *, plan_key: str, clock: Clock
) -> PlanChangePreviewResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    return await plan_changes.preview(db, gateway, user=user, plan_key=plan_key, now=clock())


async def create_plan_change(
    db: AsyncSession,
    gateway: BillingGateway,
    user: User,
    *,
    request: PlanChangeRequest,
    clock: Clock,
) -> PlanChangeResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    try:
        operation = await plan_changes.find(db, user_id=user.id, operation_id=request.operation_id)
    except NotFoundError:
        operation = await plan_changes.prepare(db, gateway, user=user, request=request, now=clock())
        # Accepted future price and exact date must survive any provider mutation.
        await db.commit()
    if (
        operation.revision_digest
        != hashlib.sha256(request.revision.get_secret_value().encode()).hexdigest()
    ):
        raise ConflictError("This operation belongs to another plan offer. Check its status.")
    return await _recover_plan_change(db, gateway, user=user, operation=operation, clock=clock)


async def lookup_plan_change(
    db: AsyncSession, gateway: BillingGateway, user: User, *, operation_id: str, clock: Clock
) -> PlanChangeResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    operation = await plan_changes.find(db, user_id=user.id, operation_id=operation_id)
    return await _recover_plan_change(db, gateway, user=user, operation=operation, clock=clock)


async def _recover_plan_change(
    db: AsyncSession, gateway: BillingGateway, *, user: User, operation: PlanChange, clock: Clock
) -> PlanChangeResponse:
    user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
    operation = await plan_changes.find(db, user_id=user.id, operation_id=operation.operation_id)
    answer = await plan_changes.reconcile(
        db, gateway, user=user, operation=operation, clock=clock, mutate=False
    )
    if operation.status == "pending":
        prior_unknown = operation.attempted_at is not None
        operation.attempted_at = operation.attempted_at or clock()
        operation.dispatch_count += 1
        dispatch_count = operation.dispatch_count
        # Keep uncertainty before dispatch; a newer claim makes this owner stale even if it never sent.
        await db.commit()
        user = await users_service.require_locked_user(db, user_id=user.id, clock=clock)
        operation = await plan_changes.find(
            db, user_id=user.id, operation_id=operation.operation_id
        )
        if operation.status != "pending" or operation.dispatch_count != dispatch_count:
            return plan_changes.response(operation)
        answer = await plan_changes.reconcile(
            db,
            gateway,
            user=user,
            operation=operation,
            clock=clock,
            dispatch=True,
            prior_unknown=prior_unknown,
        )
    await db.commit()
    return answer
