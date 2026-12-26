"""
The `BillingGateway` port: every call Pumpkit makes to its billing provider.

Only the billing mediator (via `get_billing_gateway`) and the Subscriptions
module (to sync a customer) call it. It takes and returns plain data and never
touches the database: persisting results is the callers' job.

A provider failure is a `BillingProviderError` (a 502 with an `error_id`); a
webhook that fails verification is a `WebhookSignatureError`, the sender's fault.

`StripeBillingGateway` is the only Stripe SDK user; tests swap in `FakeBillingGateway`.
"""

import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Optional, Sequence

from pumpkit.billing.allowance import months_after
from pumpkit.billing.gateway.checkout_parameters import (
    checkout_parameters,
    legacy_paid_signup_parameters_match,
)
from pumpkit.billing.gateway.errors import (
    BillingProviderError,
    CheckoutNotCreated,
    CheckoutOutcomeUnknown,
    DeferralRefused,
    WebhookSignatureError,
)
from pumpkit.billing.gateway.port import BillingGateway
from pumpkit.billing.gateway.stripe_gateway import StripeBillingGateway, stripe_client
from pumpkit.billing.gateway.stripe_payloads import webhook_event
from pumpkit.billing.gateway.types import (
    TRIAL_END_FLOOR,
    CheckoutSession,
    HostedCheckout,
    OneOffPrice,
    PaidSignupCheckout,
    Plan,
    SubscriptionState,
    TopUpPurchase,
    WebhookEvent,
)
from pumpkit.core.time import Clock, system_clock

__all__ = [
    "BillingGateway",
    "BillingProviderError",
    "CheckoutCall",
    "CheckoutNotCreated",
    "CheckoutOutcomeUnknown",
    "CheckoutSession",
    "CustomerCall",
    "DeferralRefused",
    "FakeBillingGateway",
    "HostedCheckout",
    "OneOffPrice",
    "PaidSignupCheckout",
    "Plan",
    "StripeBillingGateway",
    "SubscriptionState",
    "TRIAL_END_FLOOR",
    "TopUpCheckoutCall",
    "TopUpPurchase",
    "WebhookEvent",
    "WebhookSignatureError",
    "checkout_parameters",
    "get_billing_gateway",
    "legacy_paid_signup_parameters_match",
    "stripe_client",
]


@dataclass(frozen=True)
class CustomerCall:
    email: str
    name: str
    user_id: str
    idempotency_key: str


@dataclass(frozen=True)
class CheckoutCall:
    customer_id: str
    price_id: str
    quantity: int
    user_id: str
    trial_period_days: Optional[int]


@dataclass(frozen=True)
class TopUpCheckoutCall:
    customer_id: str
    price_id: str
    user_id: str


@dataclass(frozen=True)
class _PaidSignupTerms:
    price_id: str
    first_payment_at: datetime
    expires_at: datetime


@dataclass
class FakeBillingGateway:
    """
    A billing provider in memory that records every call and raises `BillingProviderError`
    from any method in `fail_on`. It verifies only payloads signed with its own secret.
    """

    webhook_secret: str = "whsec_fake"
    fail_on: set[str] = field(default_factory=set)
    checkout_url: str = "https://checkout.test/session"
    portal_url: str = "https://billing.test/portal"
    plans: list[Plan] = field(default_factory=list)
    # The provider's "now", for what ending a Trial stamps on the Subscription.
    clock: Clock = system_clock
    # Whether the charge that ends a Trial fails, leaving the Subscription past due.
    first_charge_fails: bool = False
    # Where the charge that ends a Trial waits for the User to authenticate it, past due till then.
    first_charge_authentication_url: Optional[str] = None

    customers_created: list[CustomerCall] = field(default_factory=list)
    checkouts: list[CheckoutCall] = field(default_factory=list)
    portals: list[str] = field(default_factory=list)
    plan_lookups: list[list[str]] = field(default_factory=list)
    expired_checkouts: list[str] = field(default_factory=list)
    cancelled_subscriptions: list[str] = field(default_factory=list)
    unsettled_invoice_customers: set[str] = field(default_factory=set)
    # Customers holding only a draft invoice, which Stripe hasn't finalized into a debt yet.
    draft_invoice_customers: set[str] = field(default_factory=set)
    prices: list[OneOffPrice] = field(default_factory=list)
    top_up_checkouts: list[TopUpCheckoutCall] = field(default_factory=list)
    ended_trials: list[str] = field(default_factory=list)
    deferrals: list[tuple[str, datetime, str]] = field(default_factory=list)
    plan_changes: list[str] = field(default_factory=list)
    restricted_portals: list[str] = field(default_factory=list)
    _changed_operations: set[str] = field(default_factory=set)
    delay_deferrals: bool = False
    pending_deferrals: dict[str, tuple[str, datetime]] = field(default_factory=dict)
    delay_plan_changes: bool = False
    pending_plan_changes: dict[str, tuple[str, str]] = field(default_factory=dict)

    _open_checkouts: dict[str, str] = field(default_factory=dict, init=False)
    _payment_checkouts: dict[str, tuple[str, str]] = field(default_factory=dict, init=False)
    _subscriptions: dict[str, dict[str, SubscriptionState]] = field(
        default_factory=dict, init=False
    )
    _customers_by_idempotency_key: dict[str, str] = field(default_factory=dict, init=False)
    _top_ups: dict[str, dict[str, TopUpPurchase]] = field(default_factory=dict, init=False)

    hosted_checkouts: dict[str, HostedCheckout] = field(default_factory=dict)
    checkout_dispatches: dict[str, dict[str, Any]] = field(default_factory=dict)
    expired_hosted_checkouts: list[str] = field(default_factory=list)
    _dispatch_results: dict[str, CheckoutSession] = field(default_factory=dict, init=False)

    async def account_identity(self) -> tuple[str, bool]:
        return "acct_fake", False

    async def dispatch_checkout(
        self, *, parameters: dict[str, Any], idempotency_key: str
    ) -> CheckoutSession:
        self.checkout_dispatches[idempotency_key] = parameters
        if idempotency_key in self._dispatch_results:
            return self._dispatch_results[idempotency_key]
        user_id, customer_id = parameters["client_reference_id"], parameters["customer"]
        price_id = parameters["line_items"][0]["price"]
        kind = parameters["metadata"]["pumpkit_kind"]
        if kind == "subscription":
            result = await self.create_subscription_checkout(
                customer_id=customer_id,
                user_id=user_id,
                price_id=price_id,
                quantity=1,
                trial_period_days=parameters.get("subscription_data", {}).get("trial_period_days"),
            )
        elif kind == "top_up":
            result = await self.create_top_up_checkout(
                customer_id=customer_id, user_id=user_id, price_id=price_id
            )
        else:
            checkout = await self.create_paid_signup_checkout(
                customer_id=customer_id,
                user_id=user_id,
                operation_id=parameters["metadata"]["pumpkit_paid_signup"],
                price_id=price_id,
                first_payment_at=datetime.fromtimestamp(
                    parameters["subscription_data"]["trial_end"], timezone.utc
                ),
                expires_at=datetime.fromtimestamp(parameters["expires_at"], timezone.utc),
            )
            result = CheckoutSession(id=checkout.id, url=checkout.url or self.checkout_url)
        self._dispatch_results[idempotency_key] = result
        self.hosted_checkouts[result.id] = HostedCheckout(
            id=result.id,
            status="open",
            customer_id=customer_id,
            user_id=user_id,
            mode=parameters["mode"],
            payment_status="unpaid",
            success_url=parameters["success_url"],
            cancel_url=parameters["cancel_url"],
            metadata=parameters["metadata"],
            managed_payments=parameters["managed_payments"]["enabled"],
            url=result.url,
        )
        self._maybe_fail("after_dispatch_checkout")
        return result

    async def read_checkout(self, *, session_id: str) -> HostedCheckout:
        self._maybe_fail("read_checkout")
        result = self.hosted_checkouts[session_id]
        if signup := self.paid_signup_checkouts.get(session_id):
            result = replace(
                result,
                status=signup.status,
                subscription_id=signup.subscription_id,
                payment_status="no_payment_required" if signup.status == "complete" else "unpaid",
            )
        elif session_id in self._top_ups.get(result.customer_id or "", {}):
            result = replace(result, status="complete", payment_status="paid")
        self.hosted_checkouts[session_id] = result
        return result

    async def list_open_checkouts(self) -> list[HostedCheckout]:
        self._maybe_fail("list_open_checkouts")
        results = [await self.read_checkout(session_id=id) for id in self.hosted_checkouts]
        return [s for s in results if s.status == "open"]

    async def expire_checkout(self, *, session_id: str) -> None:
        self._maybe_fail("expire_checkout")
        session = await self.read_checkout(session_id=session_id)
        if session.status != "open":
            raise BillingProviderError("Only open Checkouts can expire")
        self.hosted_checkouts[session_id] = replace(session, status="expired", url=None)
        self.expired_hosted_checkouts.append(session_id)
        self._open_checkouts.pop(session_id, None)
        self._payment_checkouts.pop(session_id, None)
        if session_id in self.paid_signup_checkouts:
            await self.expire_paid_signup_checkout(session_id=session_id)

    def _maybe_fail(self, method: str) -> None:
        if method in self.fail_on:
            raise BillingProviderError(f"Fake billing gateway is set to fail {method}")

    async def create_customer(
        self, *, email: str, name: str, user_id: str, idempotency_key: str
    ) -> str:
        self._maybe_fail("create_customer")
        self.customers_created.append(
            CustomerCall(email=email, name=name, user_id=user_id, idempotency_key=idempotency_key)
        )
        # Like Stripe, a repeated idempotency key returns the first customer.
        result = self._customers_by_idempotency_key.setdefault(
            idempotency_key, f"cus_fake_{len(self._customers_by_idempotency_key) + 1}"
        )
        self._maybe_fail("after_create_customer")
        return result

    async def find_user_customers(self, *, user_id: str) -> list[str]:
        self._maybe_fail("find_user_customers")
        return list(
            dict.fromkeys(
                self._customers_by_idempotency_key[c.idempotency_key]
                for c in self.customers_created
                if c.user_id == user_id
            )
        )

    async def create_subscription_checkout(
        self,
        *,
        customer_id: str,
        price_id: str,
        quantity: int,
        user_id: str,
        trial_period_days: Optional[int] = None,
    ) -> CheckoutSession:
        self._maybe_fail("create_subscription_checkout")
        self.checkouts.append(
            CheckoutCall(
                customer_id=customer_id,
                price_id=price_id,
                quantity=quantity,
                user_id=user_id,
                trial_period_days=trial_period_days,
            )
        )
        session_id = f"cs_fake_{len(self.checkouts)}"
        self._open_checkouts[session_id] = customer_id
        return CheckoutSession(id=session_id, url=self.checkout_url)

    paid_signup_checkouts: dict[str, PaidSignupCheckout] = field(default_factory=dict)
    _paid_signup_terms: dict[str, _PaidSignupTerms] = field(default_factory=dict, init=False)
    # Completed paid signup Checkouts whose Subscription reads don't list yet, with when they completed.
    _unlisted_paid_signups: dict[str, datetime] = field(default_factory=dict, init=False)
    paid_signups_created: list[str] = field(default_factory=list)

    async def create_paid_signup_checkout(
        self,
        *,
        customer_id: str,
        user_id: str,
        operation_id: str,
        price_id: str,
        first_payment_at: datetime,
        expires_at: datetime,
    ) -> PaidSignupCheckout:
        self._maybe_fail("create_paid_signup_checkout")
        previous = [
            c for c in self.paid_signup_checkouts.values() if c.operation_id == operation_id
        ]
        if previous:
            return previous[0]
        if first_payment_at < self.clock() + TRIAL_END_FLOOR:
            raise BillingProviderError("Stripe refuses a trial end less than 48 hours away")
        checkout = PaidSignupCheckout(
            id=f"cs_signup_{len(self.paid_signup_checkouts) + 1}",
            customer_id=customer_id,
            operation_id=operation_id,
            status="open",
            url=self.checkout_url,
        )
        self.paid_signup_checkouts[checkout.id] = checkout
        self._paid_signup_terms[checkout.id] = _PaidSignupTerms(
            price_id, first_payment_at, expires_at
        )
        self._maybe_fail("after_create_paid_signup_checkout")
        return checkout

    async def list_paid_signup_checkouts(self, *, customer_id: str) -> list[PaidSignupCheckout]:
        self._maybe_fail("list_paid_signup_checkouts")
        self._expire_lapsed_paid_signup_checkouts()
        return [c for c in self.paid_signup_checkouts.values() if c.customer_id == customer_id]

    def _expire_lapsed_paid_signup_checkouts(self) -> None:
        for checkout in list(self.paid_signup_checkouts.values()):
            if (
                checkout.status == "open"
                and self._paid_signup_terms[checkout.id].expires_at <= self.clock()
            ):
                self.paid_signup_checkouts[checkout.id] = replace(
                    checkout, status="expired", url=None
                )

    async def expire_paid_signup_checkout(self, *, session_id: str) -> None:
        self._maybe_fail("expire_paid_signup_checkout")
        self._expire_lapsed_paid_signup_checkouts()
        checkout = self.paid_signup_checkouts[session_id]
        if checkout.status != "open":
            raise BillingProviderError(f"Stripe expires only open Checkouts: {session_id}")
        self.paid_signup_checkouts[session_id] = replace(checkout, status="expired", url=None)

    def complete_paid_signup_checkout(self, session_id: str, *, listed: bool = True) -> None:
        """
        The User completes the Checkout, starting the Subscription trialing until the agreed date.
        With `listed` False, provider reads miss that Subscription until `list_paid_signup_subscription`.
        """
        self._expire_lapsed_paid_signup_checkouts()
        checkout = self.paid_signup_checkouts[session_id]
        if checkout.status != "open":
            raise BillingProviderError(f"Checkout {session_id} is {checkout.status}")
        self.paid_signup_checkouts[session_id] = replace(checkout, status="complete", url=None)
        self._unlisted_paid_signups[session_id] = self.clock()
        if listed:
            self.list_paid_signup_subscription(session_id)

    def list_paid_signup_subscription(self, session_id: str) -> None:
        checkout = self.paid_signup_checkouts[session_id]
        terms = self._paid_signup_terms[session_id]
        subscription_id = self._complete_paid_signup_creation(
            checkout.customer_id,
            terms.price_id,
            checkout.operation_id,
            terms.first_payment_at,
            accepted_at=self._unlisted_paid_signups.pop(session_id),
        )
        self.paid_signup_checkouts[session_id] = replace(checkout, subscription_id=subscription_id)

    def _complete_paid_signup_creation(
        self,
        customer_id: str,
        price_id: str,
        operation_id: str,
        first_payment_at: datetime,
        accepted_at: datetime,
    ) -> str:
        started_paying = self.clock() >= first_payment_at
        plan = next(p for p in self.plans if p.price_id == price_id)
        self.paid_signups_created.append(operation_id)
        subscription_id = f"sub_signup_{len(self.paid_signups_created)}"
        self.set_subscription(
            customer_id,
            SubscriptionState(
                id=subscription_id,
                status="active" if started_paying else "trialing",
                price_id=price_id,
                plan_key=plan.key,
                current_period_start=first_payment_at if started_paying else accepted_at,
                current_period_end=months_after(
                    first_payment_at, 12 if plan.interval == "year" else 1
                )
                if started_paying
                else first_payment_at,
                created_at=accepted_at,
                trial_start=accepted_at,
                trial_end=first_payment_at,
                billing_cycle_anchor=first_payment_at,
                item_id=f"si_{operation_id}",
                item_count=1,
                interval=plan.interval,
                interval_count=plan.interval_count,
                billing_mode="classic",
                latest_invoice_status="paid",
                paid_signup_operation=operation_id,
                paid_current_period=started_paying,
            ),
        )
        return subscription_id

    async def has_open_subscription_checkout(self, *, customer_id: str) -> bool:
        self._maybe_fail("has_open_subscription_checkout")
        return customer_id in self._open_checkouts.values()

    async def has_pending_checkout(self, *, customer_id: str) -> bool:
        self._maybe_fail("has_pending_checkout")
        self._expire_lapsed_paid_signup_checkouts()
        return (
            any(
                s.customer_id == customer_id and s.status == "open"
                for s in self.paid_signup_checkouts.values()
            )
            or customer_id in self._open_checkouts.values()
            or any(customer == customer_id for customer, _ in self._payment_checkouts.values())
        )

    async def expire_open_checkouts(self, *, customer_id: str) -> list[str]:
        self._maybe_fail("expire_open_checkouts")
        expired = [s for s, c in self._open_checkouts.items() if c == customer_id]
        expired.extend(
            s
            for s, (c, status) in self._payment_checkouts.items()
            if c == customer_id and status == "open"
        )
        for session_id in expired:
            self._open_checkouts.pop(session_id, None)
            self._payment_checkouts.pop(session_id, None)
        self._expire_lapsed_paid_signup_checkouts()
        for checkout in list(self.paid_signup_checkouts.values()):
            if checkout.customer_id == customer_id and checkout.status == "open":
                self.paid_signup_checkouts[checkout.id] = replace(
                    checkout, status="expired", url=None
                )
                expired.append(checkout.id)
        self.expired_checkouts.extend(expired)
        return expired

    async def create_portal_url(self, *, customer_id: str, restricted: bool = False) -> str:
        self._maybe_fail("create_portal_url")
        if restricted:
            self._maybe_fail("validate_portal")
            self.restricted_portals.append(customer_id)
        self.portals.append(customer_id)
        return self.portal_url

    async def list_plans(self, keys: Sequence[str]) -> list[Plan]:
        self._maybe_fail("list_plans")
        self.plan_lookups.append(list(keys))
        return [plan for plan in self.plans if plan.key in keys]

    def set_subscription(self, customer_id: str, subscription: SubscriptionState) -> None:
        """Make `subscription` what the provider holds now, replacing any with its ID."""
        self._subscriptions.setdefault(customer_id, {})[subscription.id] = subscription

    async def list_subscriptions(self, *, customer_id: str) -> list[SubscriptionState]:
        self._maybe_fail("list_subscriptions")
        return list(self._subscriptions.get(customer_id, {}).values())

    async def has_unsettled_invoices(self, *, customer_id: str) -> bool:
        self._maybe_fail("has_unsettled_invoices")
        return (
            customer_id in self.unsettled_invoice_customers
            or customer_id in self.draft_invoice_customers
        )

    async def has_owed_invoices(self, *, customer_id: str) -> bool:
        self._maybe_fail("has_owed_invoices")
        return customer_id in self.unsettled_invoice_customers

    async def cancel_subscription(self, *, subscription_id: str) -> None:
        self._maybe_fail("cancel_subscription")
        self.cancelled_subscriptions.append(subscription_id)
        for subscriptions in self._subscriptions.values():
            if subscription := subscriptions.get(subscription_id):
                subscriptions[subscription_id] = replace(subscription, status="canceled")

    async def defer_renewal(
        self, *, subscription_id: str, target: datetime, operation_id: str
    ) -> None:
        self._maybe_fail("defer_renewal")
        self._maybe_fail("deferral_in_progress")
        if "refuse_deferral" in self.fail_on:
            raise DeferralRefused("The deferral was refused")
        if self.delay_deferrals:
            self.pending_deferrals.setdefault(operation_id, (subscription_id, target))
            raise BillingProviderError("Remote deferral continues after the client timed out")
        self._complete_deferral(subscription_id, target, operation_id)
        self._maybe_fail("after_defer_renewal")

    def complete_pending_deferral(self, operation_id: str) -> None:
        subscription_id, target = self.pending_deferrals.pop(operation_id)
        self._complete_deferral(subscription_id, target, operation_id)

    def _complete_deferral(self, subscription_id: str, target: datetime, operation_id: str) -> None:
        if any(call[2] == operation_id for call in self.deferrals):
            return
        self.deferrals.append((subscription_id, target, operation_id))
        for subscriptions in self._subscriptions.values():
            if subscription := subscriptions.get(subscription_id):
                subscriptions[subscription_id] = replace(
                    subscription,
                    status="trialing",
                    trial_start=self.clock(),
                    trial_end=target,
                    billing_cycle_anchor=target,
                    current_period_end=target,
                    coupon_operation=operation_id,
                    paid_current_period=False,
                )

    async def change_plan(
        self,
        *,
        subscription_id: str,
        item_id: str,
        price_id: str,
        operation_id: str,
        first_payment_at: Optional[datetime] = None,
    ) -> None:
        self._maybe_fail("change_plan")
        self._maybe_fail("plan_change_in_progress")
        if operation_id in self._changed_operations:
            return
        if "refuse_plan_change" in self.fail_on:
            raise DeferralRefused("The interval change was refused")
        if self.delay_plan_changes:
            self.pending_plan_changes.setdefault(operation_id, (subscription_id, price_id))
            raise BillingProviderError("Remote price update continues after the client timed out")
        self._complete_plan_change(subscription_id, price_id, operation_id)
        self._maybe_fail("after_change_plan")

    def complete_pending_plan_change(self, operation_id: str) -> None:
        subscription_id, price_id = self.pending_plan_changes.pop(operation_id)
        self._complete_plan_change(subscription_id, price_id, operation_id)

    def _complete_plan_change(self, subscription_id: str, price_id: str, operation_id: str) -> None:
        if operation_id in self._changed_operations:
            return
        plan = next(p for p in self.plans if p.price_id == price_id)
        for subscriptions in self._subscriptions.values():
            if subscription := subscriptions.get(subscription_id):
                subscriptions[subscription_id] = replace(
                    subscription,
                    price_id=price_id,
                    plan_key=plan.key,
                    interval=plan.interval,
                    interval_count=plan.interval_count,
                    plan_change_operation=operation_id,
                )
        self._changed_operations.add(operation_id)
        self.plan_changes.append(operation_id)

    async def cancel_renewal(self, *, subscription_id: str, ends_at: datetime) -> None:
        self._maybe_fail("cancel_renewal")
        for subscriptions in self._subscriptions.values():
            if subscription := subscriptions.get(subscription_id):
                subscriptions[subscription_id] = replace(subscription, cancel_at=ends_at)

    async def end_trial(self, *, subscription_id: str) -> Optional[str]:
        self._maybe_fail("end_trial")
        charged = not self.first_charge_fails and self.first_charge_authentication_url is None
        now = self.clock()
        for subscriptions in self._subscriptions.values():
            if subscription := subscriptions.get(subscription_id):
                if subscription.status != "trialing":
                    return self.first_charge_authentication_url
                self.ended_trials.append(subscription_id)
                subscriptions[subscription_id] = replace(
                    subscription,
                    status="active" if charged else "past_due",
                    trial_end=now,
                    billing_cycle_anchor=now,
                    current_period_end=months_after(now, 1),
                )
        self._maybe_fail("after_end_trial")
        return self.first_charge_authentication_url

    def signed_event(
        self, *, event_id: str, event_type: str, data_object: dict[str, Any]
    ) -> tuple[bytes, str]:
        """
        A webhook payload and signature header in Stripe's shape and signing scheme,
        so `StripeBillingGateway` verifies it too when given the same secret.
        """
        event = {"id": event_id, "object": "event", "type": event_type}
        payload = json.dumps({**event, "data": {"object": data_object}}).encode()
        timestamp = str(int(time.time()))
        return payload, f"t={timestamp},v1={self._sign(timestamp, payload)}"

    def verify_webhook(self, *, payload: bytes, signature: str) -> WebhookEvent:
        parts = dict(part.split("=", 1) for part in signature.split(",") if "=" in part)
        timestamp, received = parts.get("t"), parts.get("v1")
        if not timestamp or not received:
            raise WebhookSignatureError("Signature header is incomplete")
        if not hmac.compare_digest(received, self._sign(timestamp, payload)):
            raise WebhookSignatureError("Signature doesn't match the payload")
        try:
            event = json.loads(payload)
        except ValueError as error:
            raise WebhookSignatureError("Payload is not JSON") from error
        return webhook_event(event)

    async def get_one_off_price(self, key: str) -> Optional[OneOffPrice]:
        self._maybe_fail("get_one_off_price")
        return next((price for price in self.prices if price.key == key), None)

    async def create_top_up_checkout(
        self, *, customer_id: str, price_id: str, user_id: str
    ) -> CheckoutSession:
        self._maybe_fail("create_top_up_checkout")
        self.top_up_checkouts.append(
            TopUpCheckoutCall(customer_id=customer_id, price_id=price_id, user_id=user_id)
        )
        session_id = f"cs_top_up_fake_{len(self.top_up_checkouts)}"
        self._payment_checkouts[session_id] = (customer_id, "open")
        return CheckoutSession(id=session_id, url=self.checkout_url)

    def set_top_up_payment_pending(self, *, customer_id: str, checkout_session_id: str) -> None:
        self._payment_checkouts[checkout_session_id] = (customer_id, "unpaid")

    def set_top_up_payment_canceled(self, *, checkout_session_id: str) -> None:
        self._payment_checkouts.pop(checkout_session_id, None)

    def set_top_up(self, customer_id: str, purchase: TopUpPurchase) -> None:
        """Make `purchase` what the provider holds now, replacing any for its Checkout."""
        self._top_ups.setdefault(customer_id, {})[purchase.checkout_session_id] = purchase
        self._payment_checkouts.pop(purchase.checkout_session_id, None)

    async def list_top_ups(self, *, customer_id: str) -> list[TopUpPurchase]:
        self._maybe_fail("list_top_ups")
        return list(self._top_ups.get(customer_id, {}).values())

    async def get_charge_customer(self, *, charge_id: str) -> Optional[str]:
        self._maybe_fail("get_charge_customer")
        return next(
            (
                customer_id
                for customer_id, purchases in self._top_ups.items()
                if any(p.charge_id == charge_id for p in purchases.values())
            ),
            None,
        )

    def _sign(self, timestamp: str, payload: bytes) -> str:
        signed = f"{timestamp}.".encode() + payload
        return hmac.new(self.webhook_secret.encode(), signed, hashlib.sha256).hexdigest()


@lru_cache
def get_billing_gateway() -> BillingGateway:
    """FastAPI dependency for the `BillingGateway` port."""
    return StripeBillingGateway()
