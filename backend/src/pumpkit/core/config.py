import base64
import binascii
import json
import re
from enum import StrEnum
from typing import Annotated, Literal, Optional, Self
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from pumpkit.core.db.urls import PostgresSsl

Environment = Literal["local", "prod"]
LoggingLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
SmtpSecurity = Literal["starttls", "tls", "none"]

_SMTP_DEFAULT_PORTS: dict[SmtpSecurity, int] = {"starttls": 587, "tls": 465, "none": 25}

BILLING_PAGE = "/billing"
PAYWALL_PAGE = "/subscribe"

_PROVIDER_URL_OVERRIDES = (
    "GOOGLE_ISSUER",
    "GOOGLE_API_URL",
    "STRIPE_API_URL",
    "X_AUTHORIZE_URL",
    "X_API_URL",
)


class ProviderGroup(StrEnum):
    """An optional provider's settings group (ADR 0011); the value names it in startup errors."""

    STRIPE_BILLING = "Stripe billing"
    GOOGLE_SIGN_IN = "Google sign-in"
    POSTHOG = "PostHog"
    SMTP = "SMTP"
    OPERATOR_DETAILS = "Operator details"


def _identity_keys(secret: SecretStr, setting: str) -> tuple[str, dict[str, bytes]]:
    try:
        value = json.loads(secret.get_secret_value())
        if not isinstance(value, dict) or set(value) != {"active", "keys"}:
            raise ValueError
        active, encoded = value["active"], value["keys"]
        if not isinstance(active, str) or not isinstance(encoded, dict) or active not in encoded:
            raise ValueError
        keys = {}
        for key_id, key in encoded.items():
            if (
                not isinstance(key_id, str)
                or not key_id
                or len(key_id) > 64
                or not isinstance(key, str)
            ):
                raise ValueError
            decoded = base64.b64decode(key, validate=True)
            if len(decoded) != 32:
                raise ValueError
            keys[key_id] = decoded
        return active, keys
    except (ValueError, TypeError, binascii.Error):
        raise ValueError(f"{setting} needs an active key and base64-encoded 32-byte keys") from None


class Settings(BaseSettings):
    # A settings error is logged at startup; its input values would include every secret.
    model_config = SettingsConfigDict(hide_input_in_errors=True)

    ENV: Environment = "prod"
    LOG_LEVEL: LoggingLevel = "INFO"
    APP_NAME: str = "Pumpkit"

    # The origin Users open, serving the frontend and the API under /api: every URL derives from it.
    PUBLIC_URL: str

    # Defaults reach the compose stack's bundled Postgres.
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str
    POSTGRES_HOST: str = "db"
    POSTGRES_PORT: str = "5432"
    POSTGRES_DB: str = "postgres"
    POSTGRES_SSL: PostgresSsl = "disable"

    # Authentication
    JWT_SECRET_KEY: str
    JWT_ALGORITHM: str = "HS256"
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = 30
    JWT_ISSUER: str = "pumpkit"
    JWT_AUDIENCE: str = "pumpkit-api"
    COOKIE_MAX_AGE_SECONDS: int = 2592000
    FERNET_ENCRYPTION_KEY: str
    MAGIC_LINK_TOKEN_DURATION_MINUTES: int = 15
    MAGIC_LINK_TOKEN_NUM_BYTES: int = 32
    # Comma-separated addresses and `@domain` entries that may sign in; empty lets anyone in.
    SIGN_UP_ALLOWLIST: str = ""

    # Inactive Google flow settings, retained for deliberate adaptations.
    GOOGLE_CLIENT_ID: Optional[str] = None
    GOOGLE_CLIENT_SECRET: Optional[str] = None
    GOOGLE_NONCE_TOKEN_NUM_BYTES: int = 64
    GOOGLE_CODE_VERIFIER_TOKEN_NUM_BYTES: int = 64
    GOOGLE_COOKIE_MAX_AGE_SECONDS: int = 600
    GOOGLE_TOKEN_ENDPOINT_TIMEOUT_SECONDS: int = 30
    # Dev only, set together: point Google sign-in at an Emulator; unset reaches Google itself.
    # The issuer is browser-facing and names the ID tokens' issuer; the API URL is server-to-server.
    GOOGLE_ISSUER: Optional[str] = None
    GOOGLE_API_URL: Optional[str] = None

    # Optional: Magic link sign-in fills an empty Photo from Gravatar, which receives a hash of the email.
    GRAVATAR_ENABLED: bool = False

    # Optional group: the company running this Instance, shown with its legal pages (ADR 0011).
    OPERATOR_NAME: Optional[str] = None
    OPERATOR_VAT_ID: Optional[str] = None

    # Optional: where the support link sends Users' email; unset hides the link.
    # Required with Operator details, since their company footer gives it as the contact address.
    SUPPORT_EMAIL: Optional[str] = None

    # Inactive Magic link delivery settings, retained for deliberate adaptations.
    SMTP_HOST: Optional[str] = None
    EMAIL_FROM: Optional[str] = None
    # None means the security mode's standard port.
    SMTP_PORT: Optional[int] = None
    SMTP_USERNAME: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None
    SMTP_SECURITY: SmtpSecurity = "starttls"

    # Optional group: Stripe billing is on only with both keys, the webhook secret and Plan keys.
    STRIPE_SECRET_KEY: Optional[str] = None
    STRIPE_PUBLISHABLE_KEY: Optional[str] = None
    STRIPE_WEBHOOK_SECRET: Optional[str] = None
    # Dev only: points the Stripe SDK at an Emulator; unset reaches Stripe itself.
    STRIPE_API_URL: Optional[str] = None
    # On, Stripe is the seller of every Checkout (Managed Payments); off, the Instance is.
    STRIPE_MANAGED_PAYMENTS: bool = False
    BILLING_PURCHASES_PAUSED: bool = False
    BILLING_VERIFICATION_USER_ID: Optional[str] = None

    # The Plans Pumpkit sells, as Stripe price lookup keys, in display order.
    # Nothing else can be listed or bought.
    BILLING_PLAN_KEYS: Annotated[list[str], NoDecode] = []
    # Days of Trial a User's first Subscription starts with; 0 turns Trials off.
    BILLING_TRIAL_PERIOD_DAYS: int = Field(default=7, ge=0)
    # Generations per Allowance period, only where Plans are sold; a Trial gets a quarter. None is no cap.
    GENERATIONS_MONTHLY_CAP: Optional[int] = Field(default=500, ge=0)
    # The Top-up's one-off price, as a Stripe price lookup key; unset or empty sells no Top-ups.
    BILLING_TOP_UP_KEY: Optional[str] = None

    TRIAL_IDENTITY_KEYS: SecretStr = SecretStr("")

    COUPONS_ENABLED: bool = False
    STRIPE_COUPON_PORTAL_CONFIGURATION_ID: Optional[str] = None
    COUPON_IDENTITY_KEYS: SecretStr = SecretStr("")

    # Any OpenAI-compatible chat completions endpoint; OpenRouter by default.
    LLM_BASE_URL: str = "https://openrouter.ai/api/v1"
    # Optional: when unset, pumpkit.core.llm_client raises LLMNotConfiguredError on use, not at boot.
    LLM_API_KEY: Optional[str] = None
    # The models the writing prompts were tuned against; each call can be re-pointed on its own.
    LLM_SKETCHING_MODEL: str = "openai/gpt-6.1-terra"
    LLM_REPLYING_MODEL: str = "openai/gpt-6.1-terra"
    LLM_REPLY_SELECTING_MODEL: str = "openai/gpt-6.1-terra"
    LLM_MERGING_MODEL: str = "openai/gpt-6.1-terra"
    LLM_HUMANIZING_MODEL: str = "openai/gpt-6.1-terra"
    LLM_REVISING_MODEL: str = "openai/gpt-6.1-terra"
    # The model that plans a Brief into its Ideas before any Post is written.
    LLM_PLANNING_MODEL: str = "openai/gpt-6-luna"
    # The model that drafts a Positioning from the User's X profile and posts.
    LLM_POSITIONING_MODEL: str = "openai/gpt-6-luna"
    # Model calls the Instance runs at once, so a burst of writing stays under the provider's rate limits.
    LLM_CALLS_IN_FLIGHT: int = Field(default=8, ge=1)

    # Optional: when unset, pumpkit.authors.x_reader raises XReaderNotConfiguredError on use, not at boot.
    TWITTERAPI_IO_API_KEY: Optional[str] = None
    # Lookups on X of handles not in the Author directory, per User and per Instance (ADR 0019).
    AUTHOR_LOOKUP_HOURLY_LIMIT: int = Field(default=10, ge=0)
    AUTHOR_LOOKUP_DAILY_LIMIT: int = Field(default=30, ge=0)
    AUTHOR_LOOKUP_INSTANCE_DAILY_LIMIT: int = Field(default=500, ge=0)
    # How long a lookup that found nothing answers for every User without asking X again.
    AUTHOR_MISS_DAYS: int = Field(default=7, ge=0)
    AUTHOR_PRIVATE_MISS_DAYS: int = Field(default=1, ge=0)
    # Adding an author reuses posts any User fetched this recently instead of fetching them again.
    AUTHOR_POSTS_REUSE_DAYS: int = Field(default=7, ge=0)

    # Optional: when unset, pumpkit.core.classifier raises ClassifierNotConfiguredError on use.
    TYPESAFE_API_KEY: Optional[str] = None
    # Pinned, so a new Jev release changes no answer without a config change (ADR 0013).
    TYPESAFE_MODEL: str = "jev-1.13.0"

    # Required by X sign-in and publishing on every Instance.
    X_CLIENT_ID: Optional[str] = None
    X_CLIENT_SECRET: Optional[str] = None
    X_LOCAL_CALLBACK_RELAY: bool = False
    X_AUTHORIZE_URL: Optional[str] = None
    X_API_URL: Optional[str] = None

    # Where Media files are kept until published; the compose files mount the `media` volume here.
    MEDIA_STORAGE_DIR: str = "/var/lib/pumpkit/media"

    # False keeps the publisher process running without publishing, for dev stacks that share X credentials.
    PUBLISHER_ENABLED: bool = True
    # How often the publisher process looks for due Scheduled posts.
    PUBLISHER_POLL_INTERVAL_SECONDS: int = Field(default=30, ge=1)
    # Each User's X posts (Parts) per Allowance period of publish time where Plans are sold, else
    # per UTC calendar month (ADR 0006); a Trial gets a quarter. None is no cap.
    X_POSTS_MONTHLY_CAP: Optional[int] = Field(default=100, ge=0)
    # How many of those X posts may contain a link, which X charges far more for; counted the same way.
    X_LINK_POSTS_MONTHLY_CAP: Optional[int] = Field(default=10, ge=0)

    # Optional group: the project key turns on browser analytics behind the consent banner.
    # Backend events also need POSTHOG_ENABLED=true, so dev and test Instances send none.
    POSTHOG_ENABLED: bool = False
    POSTHOG_PROJECT_API_KEY: Optional[str] = None
    POSTHOG_PERSONAL_API_KEY: Optional[str] = None
    POSTHOG_HOST: str = "https://eu.i.posthog.com"
    # Where the browser's PostHog links point, when POSTHOG_HOST is a relay rather than PostHog.
    POSTHOG_UI_HOST: str = "https://eu.posthog.com"

    @field_validator("PUBLIC_URL")
    @classmethod
    def _bare_origin(cls, value: str) -> str:
        origin = value.rstrip("/")
        parts = urlsplit(origin)
        if (
            parts.scheme not in ("http", "https")
            or not parts.netloc
            or parts.path
            or parts.query
            or parts.fragment
            or parts.username
            or parts.password
        ):
            raise ValueError(
                "PUBLIC_URL must be an http or https origin with no path, "
                "like https://pumpkit.example.org"
            )
        return origin

    @field_validator(*_PROVIDER_URL_OVERRIDES)
    @classmethod
    def _no_trailing_slash(cls, value: Optional[str]) -> Optional[str]:
        return value.rstrip("/") if value else None

    @model_validator(mode="after")
    def _no_provider_overrides_in_production(self) -> Self:
        # Decided by the environment, not by the URL: production only ever reaches the real providers.
        overrides = [key for key in _PROVIDER_URL_OVERRIDES if getattr(self, key)]
        if overrides and self.ENV == "prod":
            raise ValueError(
                f"Production refuses emulator URLs; unset {', '.join(overrides)} or set ENV=local"
            )
        if bool(self.GOOGLE_ISSUER) != bool(self.GOOGLE_API_URL):
            missing = "GOOGLE_API_URL" if self.GOOGLE_ISSUER else "GOOGLE_ISSUER"
            raise ValueError(
                f"GOOGLE_ISSUER and GOOGLE_API_URL must be set together; missing: {missing}"
            )
        if bool(self.X_AUTHORIZE_URL) != bool(self.X_API_URL):
            missing = "X_API_URL" if self.X_AUTHORIZE_URL else "X_AUTHORIZE_URL"
            raise ValueError(
                f"X_AUTHORIZE_URL and X_API_URL must be set together; missing: {missing}"
            )
        return self

    @model_validator(mode="after")
    def _providers_all_or_nothing(self) -> Self:
        # A partly configured provider stops startup instead of failing when a User reaches it.
        for name, group in self._provider_groups().items():
            missing = [key for key, value in group.items() if not value]
            if missing and len(missing) < len(group):
                raise ValueError(f"{name} is partly configured; missing: {', '.join(missing)}")
        if self.is_operator_configured() and not self.has_support_email():
            raise ValueError(
                f"{ProviderGroup.OPERATOR_DETAILS} are set without SUPPORT_EMAIL, the contact "
                "address their company footer shows; missing: SUPPORT_EMAIL"
            )
        return self

    @model_validator(mode="after")
    def _managed_payments_needs_stripe_billing(self) -> Self:
        if self.STRIPE_MANAGED_PAYMENTS and not self.is_stripe_billing_configured():
            missing = [
                key
                for key, value in self._provider_groups()[ProviderGroup.STRIPE_BILLING].items()
                if not value
            ]
            raise ValueError(
                f"STRIPE_MANAGED_PAYMENTS needs {ProviderGroup.STRIPE_BILLING}; "
                f"missing: {', '.join(missing)}"
            )
        return self

    @model_validator(mode="after")
    def _purchase_pause_needs_stripe_billing(self) -> Self:
        if self.BILLING_PURCHASES_PAUSED and not self.is_stripe_billing_configured():
            raise ValueError("BILLING_PURCHASES_PAUSED needs configured Stripe billing")
        return self

    @field_validator("BILLING_VERIFICATION_USER_ID", mode="before")
    @classmethod
    def _verification_user_id(cls, value: object) -> object:
        if value is None or (isinstance(value, str) and not value.strip()):
            return None
        if not isinstance(value, str) or not re.fullmatch(
            r"user_[0-7][0-9A-HJKMNP-TV-Z]{25}", value
        ):
            raise ValueError("BILLING_VERIFICATION_USER_ID needs an exact User ID")
        return value

    @model_validator(mode="after")
    def _verification_user_needs_purchase_pause(self) -> Self:
        if self.BILLING_VERIFICATION_USER_ID and (
            not self.BILLING_PURCHASES_PAUSED or not self.is_stripe_billing_configured()
        ):
            raise ValueError(
                "BILLING_VERIFICATION_USER_ID needs a purchase pause and configured billing"
            )
        return self

    @model_validator(mode="after")
    def _coupon_keys_when_enabled(self) -> Self:
        if self.COUPONS_ENABLED:
            self.coupon_identity_keys()
        return self

    @model_validator(mode="after")
    def _local_x_callback_relay(self) -> Self:
        if self.X_LOCAL_CALLBACK_RELAY:
            origin = urlsplit(self.PUBLIC_URL)
            if (
                self.ENV != "local"
                or origin.scheme != "http"
                or origin.hostname != "localhost"
                or origin.port is None
            ):
                raise ValueError(
                    "X_LOCAL_CALLBACK_RELAY requires ENV=local and http://localhost:PORT"
                )
        return self

    @model_validator(mode="after")
    def _personal_development_providers(self) -> Self:
        if not self.X_LOCAL_CALLBACK_RELAY:
            return self
        overrides = [key for key in _PROVIDER_URL_OVERRIDES if getattr(self, key)]
        if overrides:
            raise ValueError(
                f"Personal development refuses provider override: {', '.join(overrides)}"
            )
        if self.is_stripe_billing_configured() and (
            not (self.STRIPE_SECRET_KEY or "").startswith("sk_test_")
            or not (self.STRIPE_PUBLISHABLE_KEY or "").startswith("pk_test_")
        ):
            raise ValueError("Personal development requires Stripe sandbox credentials")
        return self

    @model_validator(mode="after")
    def _x_sign_in_prerequisites(self) -> Self:
        missing = [
            key
            for key in ("X_CLIENT_ID", "X_CLIENT_SECRET")
            if not (getattr(self, key) or "").strip()
        ]
        if missing:
            raise ValueError(f"X sign-in requires: {', '.join(missing)}")
        try:
            Fernet(self.FERNET_ENCRYPTION_KEY.encode())
        except (ValueError, TypeError):
            raise ValueError("FERNET_ENCRYPTION_KEY must be a valid Fernet key") from None
        self.trial_identity_keys()
        return self

    def coupon_identity_keys(self) -> tuple[str, dict[str, bytes]]:
        return _identity_keys(self.COUPON_IDENTITY_KEYS, "COUPON_IDENTITY_KEYS")

    def trial_identity_keys(self) -> tuple[str, dict[str, bytes]]:
        return _identity_keys(self.TRIAL_IDENTITY_KEYS, "TRIAL_IDENTITY_KEYS")

    def _provider_groups(self) -> dict[ProviderGroup, dict[str, object]]:
        """Each optional provider's required settings; empty values count as unset."""
        return {
            ProviderGroup.STRIPE_BILLING: {
                "STRIPE_SECRET_KEY": self.STRIPE_SECRET_KEY,
                "STRIPE_PUBLISHABLE_KEY": self.STRIPE_PUBLISHABLE_KEY,
                "STRIPE_WEBHOOK_SECRET": self.STRIPE_WEBHOOK_SECRET,
                "BILLING_PLAN_KEYS": self.BILLING_PLAN_KEYS,
            },
            ProviderGroup.GOOGLE_SIGN_IN: {
                "GOOGLE_CLIENT_ID": self.GOOGLE_CLIENT_ID,
                "GOOGLE_CLIENT_SECRET": self.GOOGLE_CLIENT_SECRET,
            },
            ProviderGroup.POSTHOG: {"POSTHOG_PROJECT_API_KEY": self.POSTHOG_PROJECT_API_KEY},
            ProviderGroup.SMTP: {"SMTP_HOST": self.SMTP_HOST, "EMAIL_FROM": self.EMAIL_FROM},
            ProviderGroup.OPERATOR_DETAILS: {
                "OPERATOR_NAME": self.OPERATOR_NAME,
            },
        }

    def _is_configured(self, group: ProviderGroup) -> bool:
        return all(self._provider_groups()[group].values())

    def is_stripe_billing_configured(self) -> bool:
        return self._is_configured(ProviderGroup.STRIPE_BILLING)

    def is_google_configured(self) -> bool:
        return self._is_configured(ProviderGroup.GOOGLE_SIGN_IN)

    def is_posthog_configured(self) -> bool:
        return self._is_configured(ProviderGroup.POSTHOG)

    def is_smtp_configured(self) -> bool:
        return self._is_configured(ProviderGroup.SMTP)

    def is_operator_configured(self) -> bool:
        return self._is_configured(ProviderGroup.OPERATOR_DETAILS)

    def is_x_configured(self) -> bool:
        """Whether Users can connect X accounts, which publishing on X needs (ADR 0006)."""
        return bool(self.X_CLIENT_ID and self.X_CLIENT_SECRET)

    def has_support_email(self) -> bool:
        return bool(self.SUPPORT_EMAIL)

    def smtp_port(self) -> int:
        return self.SMTP_PORT or _SMTP_DEFAULT_PORTS[self.SMTP_SECURITY]

    def serves_https(self) -> bool:
        """Whether Users reach the Instance over HTTPS, which decides if cookies are `Secure`."""
        return urlsplit(self.PUBLIC_URL).scheme == "https"

    def frontend_url(self) -> str:
        return self.PUBLIC_URL

    def api_url(self) -> str:
        return f"{self.PUBLIC_URL}/api/v1"

    def oauth_issuer(self) -> str:
        return self.PUBLIC_URL

    def mcp_url(self) -> str:
        return f"{self.api_url()}/mcp"

    def oauth_protected_resource_metadata_url(self) -> str:
        return f"{self.PUBLIC_URL}/.well-known/oauth-protected-resource/api/v1/mcp"

    def oauth_endpoint(self, name: str) -> str:
        return f"{self.api_url()}/oauth/{name}"

    def oauth_consent_page_url(self) -> str:
        return f"{self.frontend_url()}/oauth/consent"

    def cors_origins(self) -> list[str]:
        return [self.PUBLIC_URL]

    def google_oauth_redirect_uri(self) -> str:
        """The backend's callback route, registered on the Google OAuth client."""
        return f"{self.api_url()}/oauth/google/callback"

    def x_redirect_uri(self) -> str:
        """The frontend's callback route, registered on the X developer app."""
        origin = self.frontend_url()
        if self.X_LOCAL_CALLBACK_RELAY:
            origin = f"http://127.0.0.1:{urlsplit(origin).port}"
        return f"{origin}/oauth/x/callback"

    def stripe_checkout_success_url(self) -> str:
        return f"{self.frontend_url()}/billing/success"

    def stripe_top_up_success_url(self) -> str:
        return f"{self.frontend_url()}/billing/top-up/success"

    def stripe_checkout_cancel_url(self) -> str:
        return f"{self.frontend_url()}/billing/cancelled"

    def billing_page_url(self) -> str:
        """The web app page where a Subscribed User manages their Subscription."""
        return f"{self.frontend_url()}{BILLING_PAGE}"

    def paywall_url(self) -> str:
        """The web app page where a User who isn't Subscribed subscribes (ADR 0018)."""
        return f"{self.frontend_url()}{PAYWALL_PAGE}"

    def stripe_billing_portal_return_url(self) -> str:
        return self.billing_page_url()

    @field_validator("BILLING_PLAN_KEYS", mode="before")
    @classmethod
    def _parse_plan_keys(cls, value: object) -> object:
        # Decoded here, not by pydantic-settings, so an empty `.env` line means no Plans.
        if isinstance(value, str):
            return json.loads(value) if value.strip() else []
        return value

    @field_validator(
        "X_POSTS_MONTHLY_CAP",
        "X_LINK_POSTS_MONTHLY_CAP",
        "GENERATIONS_MONTHLY_CAP",
        "SMTP_PORT",
        mode="before",
    )
    @classmethod
    def _empty_int_is_none(cls, value: object) -> object:
        # Pydantic would reject the empty string an `.env` line leaves for an int.
        return None if value == "" else value


settings: Settings = Settings()  # pyright: ignore[reportCallIssue]
