"""
The funnel events a sync finds by comparing a Subscription's stored state with the provider's
(ADR 0004, ADR 0034), and their capture once the transaction that stored the change commits.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Optional

from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from pumpkit.billing.gateway import SubscriptionState
from pumpkit.billing.subscription_status import SubscriptionStatus
from pumpkit.core.analytics import posthog_client
from pumpkit.core.logging import logger

# Before these, no payment has gone through, so reaching `active` is the first payment.
_UNPAID_STATUSES: set[Optional[SubscriptionStatus]] = {None, "incomplete", "trialing"}

_PENDING = "pumpkit_subscription_events"


@dataclass(frozen=True)
class StoredSubscription:
    """What Pumpkit's copy held before the sync; the comparison needs nothing else."""

    status: SubscriptionStatus
    trial_start: Optional[datetime]
    preserved_trial: Optional[bool]


@dataclass(frozen=True)
class SubscriptionEvent:
    name: Literal["trial_started", "subscription_paid"]
    user_id: str
    properties: dict[str, Any]


def found(
    before: Optional[StoredSubscription], state: SubscriptionState, *, user_id: str
) -> list[SubscriptionEvent]:
    """The events `state` shows over `before`, None for a Subscription seen for the first time."""
    events: list[SubscriptionEvent] = []
    # A paid signup or Coupon also puts a provider Trial in place, to defer payment, not as a Trial.
    trial = (
        state.trial_start is not None
        and state.paid_signup_operation is None
        and state.coupon_operation is None
    )
    if trial and (before is None or before.trial_start is None):
        events.append(_event("trial_started", user_id, state))
    if (
        state.status == "active"
        and (before.status if before else None) in _UNPAID_STATUSES
        and not _ends_coupon_deferral_of_a_paid_subscription(before, state)
    ):
        after_trial = state.trial_start is not None and state.paid_signup_operation is None
        events.append(_event("subscription_paid", user_id, state, after_trial=after_trial))
    return events


def _ends_coupon_deferral_of_a_paid_subscription(
    before: Optional[StoredSubscription], state: SubscriptionState
) -> bool:
    # Applying a Coupon records whether the coverage it saved was an introductory Trial.
    return (
        before is not None
        and before.status == "trialing"
        and state.coupon_operation is not None
        and before.preserved_trial is not True
    )


def _event(
    name: Literal["trial_started", "subscription_paid"],
    user_id: str,
    state: SubscriptionState,
    **properties: Any,
) -> SubscriptionEvent:
    return SubscriptionEvent(name, user_id, {"plan_key": state.plan_key, **properties})


def send_after_commit(db: AsyncSession, events: list[SubscriptionEvent]) -> None:
    """
    Capture `events` once the session's outermost transaction commits; its rollback drops them,
    and a savepoint committing or rolling back changes neither. The commit is what makes them true,
    and the next sync finds no transition, so each is sent once. A capture that fails is logged and
    the others still go, since the commit has already stored the change.
    """
    if not events:
        return
    session = db.sync_session
    session.info.setdefault(_PENDING, []).extend(events)
    if not event.contains(session, "after_commit", _capture_pending):
        event.listen(session, "after_commit", _capture_pending)
        event.listen(session, "after_transaction_end", _drop_pending)


def _capture_pending(session: Session) -> None:
    # SQLAlchemy dispatches `after_commit` for a released savepoint too.
    if session.get_nested_transaction() is not None:
        return
    for pending in session.info.pop(_PENDING, []):
        try:
            posthog_client.capture(
                pending.name, distinct_id=pending.user_id, properties=pending.properties
            )
        except Exception:
            logger.exception("Sending %s failed", pending.name)


def _drop_pending(session: Session, transaction: SessionTransaction) -> None:
    # A commit has taken its events already, so any left when the outermost ends were rolled back.
    if transaction.parent is None:
        session.info.pop(_PENDING, None)
