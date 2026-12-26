"""The Stripe adapter, and the only module that calls Stripe."""

import asyncio
from datetime import datetime
from typing import Any, Callable, Optional, Sequence, TypeVar, cast

import stripe
from starlette.concurrency import run_in_threadpool
from stripe.params import SubscriptionUpdateParams
from stripe.params.billing_portal import SessionCreateParams as PortalSessionCreateParams
from stripe.params.checkout import SessionCreateParams as CheckoutSessionCreateParams

from pumpkit.billing.gateway.checkout_parameters import TOP_UP_METADATA, seller_params
from pumpkit.billing.gateway.errors import (
    BillingProviderError,
    CheckoutNotCreated,
    CheckoutOutcomeUnknown,
    DeferralRefused,
    WebhookSignatureError,
)
from pumpkit.billing.gateway.stripe_payloads import (
    hosted_checkout,
    object_id,
    one_off_price,
    paid_signup_checkout,
    plan_from_price,
    subscription_state,
    top_up_purchase,
    webhook_event,
)
from pumpkit.billing.gateway.types import (
    CheckoutSession,
    HostedCheckout,
    OneOffPrice,
    PaidSignupCheckout,
    Plan,
    SubscriptionState,
    TopUpPurchase,
    WebhookEvent,
)
from pumpkit.core.config import settings
from pumpkit.core.logging import logger

_T = TypeVar("_T")


def stripe_client(**options: Any) -> stripe.StripeClient:
    """A Stripe client with this Instance's API key, calling `STRIPE_API_URL` when one is set."""
    if settings.STRIPE_API_URL:
        options["base_addresses"] = {"api": settings.STRIPE_API_URL}
    # Without Stripe billing configured, Stripe rejects every call made with the empty key.
    return stripe.StripeClient(settings.STRIPE_SECRET_KEY or "", **options)


def _checkout_rejected_before_execution(error: stripe.StripeError) -> bool:
    headers = {key.lower(): value for key, value in (error.headers or {}).items()}
    if str(headers.get("idempotent-replayed", "")).lower() == "true":
        return False
    if isinstance(error, stripe.AuthenticationError) and error.http_status == 401:
        return True
    if isinstance(error, stripe.InvalidRequestError) and error.http_status == 400:
        return error.code in {"parameter_missing", "parameter_unknown"}
    return (
        isinstance(error, stripe.RateLimitError)
        and error.http_status == 429
        and headers.get("stripe-rate-limited-reason")
        in {
            "global-rate",
            "endpoint-rate",
            "global-concurrency",
            "endpoint-concurrency",
            "resource-specific",
        }
    )


class StripeBillingGateway:
    """Calls Stripe with its own client and API key, off the event loop, and returns plain data."""

    def __init__(self, client: Optional[stripe.StripeClient] = None) -> None:
        self._client = client or stripe_client()

    async def _call(self, what: str, call: Callable[[], _T]) -> _T:
        task = asyncio.create_task(run_in_threadpool(call))
        cancelled = False
        try:
            while True:
                try:
                    result = await asyncio.shield(task)
                    break
                except asyncio.CancelledError:
                    cancelled = True
                    if task.cancelled():
                        raise
            if cancelled:
                raise asyncio.CancelledError
            return result
        except stripe.StripeError as error:
            raise BillingProviderError(f"Stripe failed to {what}") from error

    async def dispatch_checkout(
        self, *, parameters: dict[str, Any], idempotency_key: str
    ) -> CheckoutSession:
        try:
            session = await self._call(
                "create a journaled Checkout",
                lambda: self._client.v1.checkout.sessions.create(
                    cast(CheckoutSessionCreateParams, parameters),
                    {"idempotency_key": idempotency_key, "max_network_retries": 0},
                ),
            )
        except BillingProviderError as error:
            cause = error.__cause__
            if isinstance(cause, stripe.StripeError) and _checkout_rejected_before_execution(cause):
                raise CheckoutNotCreated("Checkout was rejected before execution") from error
            raise CheckoutOutcomeUnknown(
                "Checkout execution needs provider-supported resolution"
            ) from error
        if not session.url:
            raise BillingProviderError("Checkout has no usable URL")
        return CheckoutSession(id=session.id, url=session.url)

    async def list_open_checkouts(self) -> list[HostedCheckout]:
        def read() -> list[HostedCheckout]:
            sessions = self._client.v1.checkout.sessions.list({"status": "open", "limit": 100})
            return [hosted_checkout(s.to_dict()) for s in sessions.auto_paging_iter()]

        return await self._call("inventory open Checkouts", read)

    async def read_checkout(self, *, session_id: str) -> HostedCheckout:
        session = await self._call(
            "read a Checkout", lambda: self._client.v1.checkout.sessions.retrieve(session_id)
        )
        return hosted_checkout(session.to_dict())

    async def expire_checkout(self, *, session_id: str) -> None:
        await self._call(
            "expire a Checkout", lambda: self._client.v1.checkout.sessions.expire(session_id)
        )

    async def account_identity(self) -> tuple[str, bool]:
        account = await self._call(
            "identify the billing account", lambda: self._client.v1.accounts.retrieve_current()
        )
        key = settings.STRIPE_SECRET_KEY or ""
        if key.startswith(("sk_test_", "rk_test_")):
            return account.id, False
        if key.startswith(("sk_live_", "rk_live_")):
            return account.id, True
        raise BillingProviderError("Billing account mode cannot be established")

    async def create_customer(
        self, *, email: str, name: str, user_id: str, idempotency_key: str
    ) -> str:
        # Stripe replays the first response for a repeated key (for 24 hours).
        customer = await self._call(
            "create a customer",
            lambda: self._client.v1.customers.create(
                {"email": email, "name": name, "metadata": {"user_id": user_id}},
                {"idempotency_key": idempotency_key},
            ),
        )
        return customer.id

    async def find_user_customers(self, *, user_id: str) -> list[str]:
        def read() -> list[str]:
            customers = self._client.v1.customers.list({"limit": 100})
            return [
                c.id
                for c in customers.auto_paging_iter()
                if c.to_dict().get("metadata", {}).get("user_id") == user_id
            ]

        return await self._call("find the signup customer", read)

    async def create_subscription_checkout(
        self,
        *,
        customer_id: str,
        price_id: str,
        quantity: int,
        user_id: str,
        trial_period_days: Optional[int] = None,
    ) -> CheckoutSession:
        params: CheckoutSessionCreateParams = {
            "mode": "subscription",
            "customer": customer_id,
            "client_reference_id": user_id,
            "line_items": [{"price": price_id, "quantity": quantity}],
            "success_url": settings.stripe_checkout_success_url(),
            "cancel_url": settings.stripe_checkout_cancel_url(),
            "allow_promotion_codes": True,
            **seller_params(),
        }
        if trial_period_days is not None:
            params["subscription_data"] = {"trial_period_days": trial_period_days}
        session = await self._call(
            "create a Checkout", lambda: self._client.v1.checkout.sessions.create(params)
        )
        if not session.url:
            raise BillingProviderError(f"Stripe Checkout {session.id} has no URL")
        return CheckoutSession(id=session.id, url=session.url)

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
        metadata = {"pumpkit_paid_signup": operation_id}
        params: CheckoutSessionCreateParams = {
            "mode": "subscription",
            "customer": customer_id,
            "client_reference_id": user_id,
            "line_items": [{"price": price_id, "quantity": 1}],
            "subscription_data": {
                "trial_end": int(first_payment_at.timestamp()),
                "metadata": metadata,
            },
            "metadata": metadata,
            "expires_at": int(expires_at.timestamp()),
            "success_url": settings.billing_page_url(),
            "cancel_url": settings.billing_page_url(),
            **seller_params(),
        }
        session = await self._call(
            "create the paid signup Checkout",
            lambda: self._client.v1.checkout.sessions.create(
                params, {"idempotency_key": f"{operation_id}:checkout"}
            ),
        )
        return paid_signup_checkout(session.to_dict())

    async def list_paid_signup_checkouts(self, *, customer_id: str) -> list[PaidSignupCheckout]:
        def read() -> list[PaidSignupCheckout]:
            sessions = self._client.v1.checkout.sessions.list(
                {"customer": customer_id, "limit": 100}
            )
            return [
                paid_signup_checkout(data)
                for data in (session.to_dict() for session in sessions.auto_paging_iter())
                if data.get("mode") == "subscription"
                and data.get("metadata", {}).get("pumpkit_paid_signup")
            ]

        return await self._call("read paid signup Checkouts", read)

    async def expire_paid_signup_checkout(self, *, session_id: str) -> None:
        await self._call(
            "expire the paid signup Checkout",
            lambda: self._client.v1.checkout.sessions.expire(session_id),
        )

    async def has_open_subscription_checkout(self, *, customer_id: str) -> bool:
        def has_open() -> bool:
            sessions = self._client.v1.checkout.sessions.list(
                {"customer": customer_id, "status": "open", "limit": 100}
            )
            return any(
                session.to_dict().get("mode") == "subscription"
                for session in sessions.auto_paging_iter()
            )

        return await self._call("check pending subscription Checkout", has_open)

    async def has_pending_checkout(self, *, customer_id: str) -> bool:
        def pending() -> bool:
            sessions = self._client.v1.checkout.sessions.list(
                {
                    "customer": customer_id,
                    "expand": ["data.payment_intent"],
                    "limit": 100,
                }
            )
            for session in sessions.auto_paging_iter():
                state = session.to_dict()
                if state.get("status") == "expired":
                    continue
                intent = state.get("payment_intent")
                if (
                    state.get("status") == "complete"
                    and state.get("mode") in {"payment", "subscription"}
                    and state.get("payment_status") == "unpaid"
                    and isinstance(intent, dict)
                    and intent.get("status") == "canceled"
                ):
                    continue
                if (
                    state.get("status") != "complete"
                    or state.get("mode") not in {"payment", "subscription"}
                    or state.get("payment_status") not in {"paid", "no_payment_required"}
                ):
                    return True
            return False

        return await self._call("check pending Checkout", pending)

    async def expire_open_checkouts(self, *, customer_id: str) -> list[str]:
        def expire_all() -> list[str]:
            sessions = self._client.v1.checkout.sessions.list(
                {"customer": customer_id, "status": "open", "limit": 100}
            )
            expired: list[str] = []
            for session in sessions.auto_paging_iter():
                self._client.v1.checkout.sessions.expire(session.id)
                expired.append(session.id)
            return expired

        # A session completed between the list and its expiry makes Stripe
        # refuse the expiry: that surfaces as a provider error too.
        return await self._call("expire open Checkouts", expire_all)

    async def create_portal_url(self, *, customer_id: str, restricted: bool = False) -> str:
        configuration = settings.STRIPE_COUPON_PORTAL_CONFIGURATION_ID if restricted else None
        if restricted:
            if not configuration:
                raise BillingProviderError("Coupon-safe portal configuration is required")
            config = await self._call(
                "validate the billing portal",
                lambda: self._client.v1.billing_portal.configurations.retrieve(configuration),
            )
            data = config.to_dict()
            features = data.get("features", {})
            if (
                not data.get("active")
                or any(
                    features.get(name, {}).get("enabled") is not False
                    for name in ("subscription_update", "subscription_cancel")
                )
                or data.get("login_page", {}).get("enabled") is not False
            ):
                raise BillingProviderError(
                    "The portal configuration allows unsafe subscription changes"
                )
        params: PortalSessionCreateParams = {
            "customer": customer_id,
            "return_url": settings.stripe_billing_portal_return_url(),
        }
        if configuration:
            params["configuration"] = configuration
        portal = await self._call(
            "create a billing-portal session",
            lambda: self._client.v1.billing_portal.sessions.create(params),
        )
        return portal.url

    async def list_plans(self, keys: Sequence[str]) -> list[Plan]:
        plans: list[Plan] = []
        # Stripe accepts at most 10 lookup keys per request.
        for start in range(0, len(keys), 10):
            batch = list(keys[start : start + 10])
            prices = await self._call(
                "list Plans",
                lambda: self._client.v1.prices.list(
                    {
                        "active": True,
                        "lookup_keys": batch,
                        "expand": ["data.product"],
                        "limit": 100,
                    }
                ),
            )
            plans.extend(
                plan for price in prices.data if (plan := plan_from_price(price.to_dict()))
            )
        return plans

    async def list_subscriptions(self, *, customer_id: str) -> list[SubscriptionState]:
        def list_all() -> list[dict[str, Any]]:
            # Stripe leaves cancelled Subscriptions out unless asked for all of them.
            subscriptions = self._client.v1.subscriptions.list(
                {
                    "customer": customer_id,
                    "status": "all",
                    "limit": 100,
                    "expand": ["data.latest_invoice"],
                }
            )
            return [subscription.to_dict() for subscription in subscriptions.auto_paging_iter()]

        return [
            subscription_state(subscription)
            for subscription in await self._call("list Subscriptions", list_all)
        ]

    async def has_unsettled_invoices(self, *, customer_id: str) -> bool:
        def unsettled() -> bool:
            invoices = self._client.v1.invoices.list({"customer": customer_id, "limit": 100})
            for invoice in invoices.auto_paging_iter():
                state = invoice.to_dict()
                if state.get("status") not in {"paid", "void"}:
                    return True
            return False

        return await self._call("check invoice settlement", unsettled)

    async def has_owed_invoices(self, *, customer_id: str) -> bool:
        def owed() -> bool:
            invoices = self._client.v1.invoices.list({"customer": customer_id, "limit": 100})
            return any(
                invoice.to_dict().get("status") in {"open", "uncollectible"}
                for invoice in invoices.auto_paging_iter()
            )

        return await self._call("check owed invoices", owed)

    async def cancel_subscription(self, *, subscription_id: str) -> None:
        await self._call(
            "cancel a Subscription",
            lambda: self._client.v1.subscriptions.cancel(subscription_id),
        )

    async def defer_renewal(
        self, *, subscription_id: str, target: datetime, operation_id: str
    ) -> None:
        try:
            await run_in_threadpool(
                self._client.v1.subscriptions.update,
                subscription_id,
                {
                    "trial_end": int(target.timestamp()),
                    "proration_behavior": "none",
                    "metadata": {"pumpkit_coupon_operation": operation_id},
                },
                {"idempotency_key": "coupon-deferral-" + operation_id},
            )
        except stripe.InvalidRequestError as exc:
            if exc.code == "idempotency_key_in_use":
                raise BillingProviderError("Stripe coupon deferral is still executing") from exc
            raise DeferralRefused("Stripe refused the coupon deferral") from exc
        except stripe.StripeError as exc:
            raise BillingProviderError("Stripe coupon deferral outcome is uncertain") from exc

    async def change_plan(
        self,
        *,
        subscription_id: str,
        item_id: str,
        price_id: str,
        operation_id: str,
        first_payment_at: Optional[datetime] = None,
    ) -> None:
        params: SubscriptionUpdateParams = {
            "items": [{"id": item_id, "price": price_id}],
            "proration_behavior": "none",
            "metadata": {"pumpkit_plan_change": operation_id},
        }
        if first_payment_at is None:
            params["billing_cycle_anchor"] = "unchanged"
        else:
            params["trial_end"] = int(first_payment_at.timestamp())
        try:
            await run_in_threadpool(
                self._client.v1.subscriptions.update,
                subscription_id,
                params,
                {"idempotency_key": "plan-change-" + operation_id},
            )
        except stripe.InvalidRequestError as exc:
            if exc.code == "idempotency_key_in_use":
                raise BillingProviderError("Stripe interval change is still executing") from exc
            raise DeferralRefused("Stripe refused the interval change") from exc
        except stripe.StripeError as exc:
            raise BillingProviderError("Stripe interval change outcome is uncertain") from exc

    async def cancel_renewal(self, *, subscription_id: str, ends_at: datetime) -> None:
        await self._call(
            "cancel future renewal",
            lambda: self._client.v1.subscriptions.update(
                subscription_id,
                {"cancel_at": int(ends_at.timestamp()), "proration_behavior": "none"},
            ),
        )

    async def end_trial(self, *, subscription_id: str) -> Optional[str]:
        subscription = await self._call(
            "end a Trial",
            lambda: self._client.v1.subscriptions.update(
                subscription_id,
                # `allow_incomplete` keeps the update when the charge fails: Stripe makes the
                # Subscription past due instead of refusing the change.
                {
                    "trial_end": "now",
                    "payment_behavior": "allow_incomplete",
                    "expand": ["latest_invoice"],
                },
            ),
        )
        invoice = subscription.to_dict().get("latest_invoice")
        if not isinstance(invoice, dict) or invoice.get("status") != "open":
            return None
        try:
            payments = await self._call(
                "list a first charge's payments",
                lambda: self._client.v1.invoice_payments.list(
                    {
                        "invoice": invoice["id"],
                        "status": "open",
                        "expand": ["data.payment.payment_intent"],
                    }
                ),
            )
        except BillingProviderError:
            # The Trial has ended either way, so the caller still syncs; it only loses the link.
            logger.warning("Couldn't tell why invoice %s is unpaid", invoice["id"], exc_info=True)
            return None
        for payment in payments.data:
            intent = payment.to_dict().get("payment", {}).get("payment_intent")
            if isinstance(intent, dict) and intent.get("status") == "requires_action":
                return invoice.get("hosted_invoice_url")
        return None

    def verify_webhook(self, *, payload: bytes, signature: str) -> WebhookEvent:
        # Pure HMAC work, no network: no need to leave the event loop.
        try:
            event = self._client.construct_event(
                payload=payload, sig_header=signature, secret=settings.STRIPE_WEBHOOK_SECRET or ""
            )
        except (ValueError, stripe.SignatureVerificationError) as error:
            raise WebhookSignatureError("Invalid Stripe webhook") from error
        return webhook_event(event.to_dict())

    async def get_one_off_price(self, key: str) -> Optional[OneOffPrice]:
        prices = await self._call(
            "look up the Top-up price",
            lambda: self._client.v1.prices.list({"active": True, "lookup_keys": [key], "limit": 1}),
        )
        return next((price for p in prices.data if (price := one_off_price(p.to_dict()))), None)

    async def create_top_up_checkout(
        self, *, customer_id: str, price_id: str, user_id: str
    ) -> CheckoutSession:
        params: CheckoutSessionCreateParams = {
            "mode": "payment",
            "customer": customer_id,
            "client_reference_id": user_id,
            "line_items": [{"price": price_id, "quantity": 1}],
            "metadata": TOP_UP_METADATA,
            "success_url": settings.stripe_top_up_success_url(),
            "cancel_url": settings.billing_page_url(),
            **seller_params(),
        }
        session = await self._call(
            "create a Top-up Checkout", lambda: self._client.v1.checkout.sessions.create(params)
        )
        if not session.url:
            raise BillingProviderError(f"Stripe Checkout {session.id} has no URL")
        return CheckoutSession(id=session.id, url=session.url)

    async def list_top_ups(self, *, customer_id: str) -> list[TopUpPurchase]:
        # Checkouts expanded to their charge carry refunds and disputes: one call per 100,
        # where listing charges would take another call per charge to find its Checkout.
        def list_all() -> list[dict[str, Any]]:
            sessions = self._client.v1.checkout.sessions.list(
                {
                    "customer": customer_id,
                    "status": "complete",
                    "expand": ["data.payment_intent.latest_charge"],
                    "limit": 100,
                }
            )
            return [session.to_dict() for session in sessions.auto_paging_iter()]

        sessions = await self._call("list Top-ups", list_all)
        return [purchase for s in sessions if (purchase := top_up_purchase(s))]

    async def get_charge_customer(self, *, charge_id: str) -> Optional[str]:
        charge = await self._call(
            "look up a charge", lambda: self._client.v1.charges.retrieve(charge_id)
        )
        return object_id(charge.to_dict().get("customer"))
