"""
`trial_started` and `subscription_paid` come from the billing sync (ADR 0004, ADR 0034): each
fires once per Subscription, whatever order Stripe's webhooks arrive in and however often.
"""

from dataclasses import replace
from datetime import datetime, timezone
from itertools import count
from typing import Optional
from unittest.mock import MagicMock

import pytest

from pumpkit.billing import service
from pumpkit.billing.gateway import Plan, SubscriptionState
from pumpkit.billing.terms import TERMS_VERSION
from pumpkit.core.analytics import Capture, posthog_client

WEBHOOK = "/api/v1/stripe/webhook"
CHECKOUT = "/api/v1/billing/checkout"
SUBSCRIBE_NOW = "/api/v1/billing/subscribe-now"
CUSTOMER = "cus_1"
EVENTS = ("trial_started", "subscription_paid")

CREATED = datetime(2030, 2, 17, tzinfo=timezone.utc)
TRIAL_END = datetime(2030, 2, 24, tzinfo=timezone.utc)

TRIALING = SubscriptionState(
    id="sub_1",
    status="trialing",
    price_id="price_monthly",
    plan_key="pumpkit_pro_monthly",
    current_period_end=TRIAL_END,
    created_at=CREATED,
    trial_start=CREATED,
    trial_end=TRIAL_END,
    billing_cycle_anchor=TRIAL_END,
)
DIRECT = SubscriptionState(
    id="sub_1",
    status="incomplete",
    price_id="price_monthly",
    plan_key="pumpkit_pro_monthly",
    current_period_end=datetime(2030, 3, 17, tzinfo=timezone.utc),
    created_at=CREATED,
    billing_cycle_anchor=CREATED,
)
MONTHLY = Plan(
    key="pumpkit_pro_monthly",
    price_id="price_monthly",
    product_name="Pumpkit Pro",
    amount=900,
    currency="eur",
    interval="month",
    interval_count=1,
)
ACCEPTANCE = {
    "plan_key": "pumpkit_pro_monthly",
    "terms_version": TERMS_VERSION,
    "accepted_terms": True,
    "requested_immediate_start": True,
    "approved_specific_clauses": True,
}


@pytest.fixture
async def stripe_customer(db, user, fake_billing) -> str:
    user.stripe_customer_id = CUSTOMER
    await db.commit()
    fake_billing.plans = [MONTHLY]
    return CUSTOMER


_event_ids = count(1)


async def _nudge(client, fake_billing, event_id: Optional[str] = None):
    """Send a Subscription webhook about the customer; each call is a new event unless named."""
    payload, signature = fake_billing.signed_event(
        event_id=event_id or f"evt_{next(_event_ids)}",
        event_type="customer.subscription.updated",
        data_object={"customer": CUSTOMER},
    )
    return await client.post(WEBHOOK, content=payload, headers={"stripe-signature": signature})


def _trial_started() -> Capture:
    return Capture("trial_started", "", {"plan_key": "pumpkit_pro_monthly"})


def _paid(*, after_trial: bool) -> Capture:
    return Capture(
        "subscription_paid", "", {"plan_key": "pumpkit_pro_monthly", "after_trial": after_trial}
    )


def _for(user, *captures: Capture) -> list[Capture]:
    return [replace(capture, distinct_id=user.id) for capture in captures]


async def test_a_new_trialling_subscription_sends_trial_started_once(
    client, fake_billing, fake_posthog, stripe_customer, user
):
    fake_billing.set_subscription(CUSTOMER, TRIALING)

    first = await _nudge(client, fake_billing, "evt_created")
    replayed = await _nudge(client, fake_billing, "evt_created")
    another = await _nudge(client, fake_billing)

    assert (first.status_code, replayed.status_code, another.status_code) == (200, 200, 200)
    assert fake_posthog.events(*EVENTS) == _for(user, _trial_started())


async def test_a_trial_converting_sends_subscription_paid_after_trial(
    client, fake_billing, fake_posthog, stripe_customer, user
):
    fake_billing.set_subscription(CUSTOMER, TRIALING)
    await _nudge(client, fake_billing)

    fake_billing.set_subscription(CUSTOMER, replace(TRIALING, status="active"))
    await _nudge(client, fake_billing)
    await _nudge(client, fake_billing)

    assert fake_posthog.events(*EVENTS) == _for(user, _trial_started(), _paid(after_trial=True))


async def test_a_trial_first_seen_once_paid_sends_both(
    client, fake_billing, fake_posthog, stripe_customer, user
):
    fake_billing.set_subscription(CUSTOMER, replace(TRIALING, status="active"))

    await _nudge(client, fake_billing)

    assert fake_posthog.events(*EVENTS) == _for(user, _trial_started(), _paid(after_trial=True))


async def test_a_direct_subscription_reaching_active_sends_only_subscription_paid(
    client, fake_billing, fake_posthog, stripe_customer, user
):
    fake_billing.set_subscription(CUSTOMER, DIRECT)
    await _nudge(client, fake_billing)
    assert fake_posthog.events(*EVENTS) == []

    fake_billing.set_subscription(CUSTOMER, replace(DIRECT, status="active"))
    await _nudge(client, fake_billing)

    assert fake_posthog.events(*EVENTS) == _for(user, _paid(after_trial=False))


@pytest.mark.parametrize("before", ["active", "past_due", "paused"])
async def test_a_subscription_already_running_on_payment_sends_nothing_on_reaching_active(
    client, fake_billing, fake_posthog, stripe_customer, before
):
    fake_billing.set_subscription(CUSTOMER, replace(DIRECT, status=before))
    await _nudge(client, fake_billing)
    fake_posthog.captures.clear()

    renewed = replace(
        DIRECT, status="active", current_period_end=datetime(2030, 4, 17, tzinfo=timezone.utc)
    )
    fake_billing.set_subscription(CUSTOMER, renewed)
    await _nudge(client, fake_billing)

    assert fake_posthog.events(*EVENTS) == []


async def test_a_webhook_that_rolls_back_sends_nothing(
    client, fake_billing, fake_posthog, stripe_customer, user, assert_reported_502
):
    fake_billing.set_subscription(CUSTOMER, TRIALING)
    # The sync succeeds, then reconciling Top-ups fails and rolls the whole event back.
    fake_billing.fail_on = {"list_top_ups"}
    payload, signature = fake_billing.signed_event(
        event_id="evt_rolled_back",
        event_type="checkout.session.completed",
        data_object={"customer": CUSTOMER},
    )

    failed = await client.post(WEBHOOK, content=payload, headers={"stripe-signature": signature})

    assert_reported_502(failed)
    assert fake_posthog.events(*EVENTS) == []
    fake_billing.fail_on = set()
    await _nudge(client, fake_billing)
    assert fake_posthog.events(*EVENTS) == _for(user, _trial_started())


async def test_checkout_and_a_webhook_seeing_the_same_trial_send_it_once(
    client, fake_billing, fake_posthog, stripe_customer, user
):
    # Stripe holds the Trial before any webhook reached Pumpkit, so Checkout's own sync finds it.
    fake_billing.set_subscription(CUSTOMER, TRIALING)

    refused = await client.post(CHECKOUT, json=ACCEPTANCE)
    await _nudge(client, fake_billing)

    assert refused.status_code == 409
    assert fake_posthog.events(*EVENTS) == _for(user, _trial_started())


async def test_subscribing_now_sends_subscription_paid_once_with_the_webhook(
    client, fake_billing, fake_posthog, stripe_customer, user
):
    fake_billing.set_subscription(CUSTOMER, TRIALING)
    await _nudge(client, fake_billing)

    subscribed = await client.post(SUBSCRIBE_NOW)
    await _nudge(client, fake_billing)

    assert subscribed.status_code == 200
    assert fake_posthog.events(*EVENTS) == _for(user, _trial_started(), _paid(after_trial=True))


async def test_a_coupon_deferral_of_a_paid_subscription_sends_nothing_more(
    client, db, fake_billing, fake_posthog, stripe_customer, user
):
    paid = replace(DIRECT, status="active")
    fake_billing.set_subscription(CUSTOMER, paid)
    await _nudge(client, fake_billing)
    fake_posthog.captures.clear()

    # A Coupon defers the next payment with a Trial on the provider, then the payment resumes.
    deferred = replace(
        paid,
        status="trialing",
        trial_start=datetime(2030, 3, 1, tzinfo=timezone.utc),
        trial_end=datetime(2030, 5, 1, tzinfo=timezone.utc),
        coupon_operation="coupon_operation_1",
    )
    fake_billing.set_subscription(CUSTOMER, deferred)
    await _nudge(client, fake_billing)
    fake_billing.set_subscription(CUSTOMER, replace(deferred, status="active"))
    await _nudge(client, fake_billing)

    assert fake_posthog.events(*EVENTS) == []


async def test_a_paid_signup_deferral_sends_only_subscription_paid_without_trial(
    client, fake_billing, fake_posthog, stripe_customer, user
):
    # Paid signup after free access by Coupon starts on the provider with a deferral, not a Trial.
    signup = replace(TRIALING, paid_signup_operation="paid_signup_1")
    fake_billing.set_subscription(CUSTOMER, signup)
    await _nudge(client, fake_billing)
    fake_billing.set_subscription(CUSTOMER, replace(signup, status="active"))
    await _nudge(client, fake_billing)

    assert fake_posthog.events(*EVENTS) == _for(user, _paid(after_trial=False))


async def test_a_customer_with_no_subscription_sends_neither(
    client, fake_billing, fake_posthog, stripe_customer
):
    # Free access by Coupon creates no Subscription on the provider.
    response = await _nudge(client, fake_billing)

    assert response.status_code == 200
    assert fake_posthog.events(*EVENTS) == []


async def test_a_session_holding_an_older_copy_of_the_subscription_sends_nothing_again(
    db, db_session_maker, fake_billing, fake_posthog, stripe_customer, user
):
    # The Checkout drain keeps its session across passes while a webhook commits on another.
    fake_billing.set_subscription(CUSTOMER, TRIALING)
    await service.sync_customer(db, fake_billing, user_id=user.id, customer_id=CUSTOMER)
    await db.commit()
    # Anything still referring to the row keeps it in the session's identity map.
    held = await service.get_subscription_by_stripe_id(db, TRIALING.id)
    await db.commit()

    fake_billing.set_subscription(CUSTOMER, replace(TRIALING, status="active"))
    async with db_session_maker() as webhook:
        await service.sync_customer(webhook, fake_billing, user_id=user.id, customer_id=CUSTOMER)
        await webhook.commit()
    await service.sync_customer(db, fake_billing, user_id=user.id, customer_id=CUSTOMER)
    await db.commit()

    assert held is not None
    assert fake_posthog.events(*EVENTS) == _for(user, _trial_started(), _paid(after_trial=True))


async def test_a_released_savepoint_holds_the_events_until_the_commit(
    db, fake_billing, fake_posthog, stripe_customer, user
):
    fake_billing.set_subscription(CUSTOMER, TRIALING)
    await service.sync_customer(db, fake_billing, user_id=user.id, customer_id=CUSTOMER)

    async with db.begin_nested():
        pass
    assert fake_posthog.events(*EVENTS) == []

    await db.commit()
    assert fake_posthog.events(*EVENTS) == _for(user, _trial_started())


async def test_a_rolled_back_savepoint_keeps_the_events_of_the_outer_transaction(
    db, fake_billing, fake_posthog, stripe_customer, user
):
    fake_billing.set_subscription(CUSTOMER, TRIALING)
    await service.sync_customer(db, fake_billing, user_id=user.id, customer_id=CUSTOMER)

    savepoint = await db.begin_nested()
    await savepoint.rollback()
    await db.commit()

    assert fake_posthog.events(*EVENTS) == _for(user, _trial_started())


async def test_a_failed_capture_is_logged_and_the_other_events_still_go(
    db, fake_billing, stripe_customer, user, monkeypatch, caplog
):
    sent: list[str] = []

    def capture(*, distinct_id, event, properties):
        if event == "trial_started":
            raise RuntimeError("PostHog is down")
        sent.append(event)

    sdk = MagicMock()
    sdk.capture.side_effect = capture
    monkeypatch.setattr(posthog_client, "_client", sdk)
    fake_billing.set_subscription(CUSTOMER, replace(TRIALING, status="active"))
    await service.sync_customer(db, fake_billing, user_id=user.id, customer_id=CUSTOMER)

    await db.commit()

    assert sent == ["subscription_paid"]
    assert "PostHog capture of trial_started failed" in caplog.text


async def test_with_posthog_disabled_a_paid_trial_hands_nothing_to_posthog(
    client, fake_billing, posthog_sdk_calls, stripe_customer
):
    fake_billing.set_subscription(CUSTOMER, replace(TRIALING, status="active"))

    response = await _nudge(client, fake_billing)

    assert response.status_code == 200
    assert posthog_sdk_calls == []
