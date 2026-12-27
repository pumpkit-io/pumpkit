"""What a billing provider failure looks like to the rest of the backend."""

from pumpkit.core.errors import AppError


class BillingProviderError(AppError):
    """The billing provider failed or answered with something unusable."""

    status_code = 502
    public_detail = "Billing is unavailable right now. Please try again later."
    reported = True


class CheckoutNotCreated(BillingProviderError):
    """This CREATE invocation was rejected before endpoint execution."""


class CheckoutOutcomeUnknown(BillingProviderError):
    """A provider incident requires positive request resolution, not another CREATE."""


class DeferralRefused(BillingProviderError):
    """The provider definitely rejected the change without applying it."""


class WebhookSignatureError(Exception):
    """A webhook payload is malformed or its signature doesn't verify."""
