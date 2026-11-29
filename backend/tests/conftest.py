"""Shared pytest configuration for backend tests.

`pumpkit.core.config.settings` is instantiated at import time, so a deterministic
test environment is injected into `os.environ` *before* any `pumpkit.*` import.
Real env vars win (setdefault), which lets CI override individual values.
"""

import os

_TEST_ENV = {
    "ENV": "local",
    "APP_NAME": "TestApp",
    "PUBLIC_URL": "http://localhost:5173",
    "POSTGRES_USER": "postgres",
    "POSTGRES_PASSWORD": "postgres",
    "POSTGRES_HOST": "localhost",
    "POSTGRES_PORT": "5432",
    "POSTGRES_DB": "postgres",
    "JWT_SECRET_KEY": "test-secret-key-test-secret-key-0123456789",
    "JWT_ALGORITHM": "HS256",
    "JWT_ACCESS_TOKEN_EXPIRE_MINUTES": "30",
    "JWT_REFRESH_TOKEN_EXPIRE_DAYS": "30",
    "JWT_ISSUER": "testapp",
    "JWT_AUDIENCE": "testapp-api",
    "COOKIE_MAX_AGE_SECONDS": "2592000",
    "FERNET_ENCRYPTION_KEY": "MDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDAwMDA=",
    "MAGIC_LINK_TOKEN_DURATION_MINUTES": "15",
    "MAGIC_LINK_TOKEN_NUM_BYTES": "32",
    "X_CLIENT_ID": "test-x-client",
    "X_CLIENT_SECRET": "test-x-secret",
    "GOOGLE_CLIENT_ID": "test-client-id",
    "GOOGLE_CLIENT_SECRET": "test-client-secret",
    "GOOGLE_NONCE_TOKEN_NUM_BYTES": "64",
    "GOOGLE_CODE_VERIFIER_TOKEN_NUM_BYTES": "64",
    "GOOGLE_COOKIE_MAX_AGE_SECONDS": "600",
    "GOOGLE_TOKEN_ENDPOINT_TIMEOUT_SECONDS": "30",
    "OPERATOR_NAME": "Example S.R.L.",
    "SUPPORT_EMAIL": "support@example.com",
    "STRIPE_SECRET_KEY": "sk_test_dummy",
    "STRIPE_PUBLISHABLE_KEY": "pk_test_dummy",
    "STRIPE_WEBHOOK_SECRET": "whsec_dummy",
    "BILLING_PLAN_KEYS": '["pumpkit_pro_monthly"]',
    "BILLING_TRIAL_PERIOD_DAYS": "7",
    "LLM_API_KEY": "sk-test",
    "TRIAL_IDENTITY_KEYS": '{"active":"test","keys":{"test":"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="}}',
    "POSTHOG_ENABLED": "false",
}
for _key, _value in _TEST_ENV.items():
    os.environ.setdefault(_key, _value)

import hashlib  # noqa: E402
import re  # noqa: E402
from dataclasses import dataclass  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402
from typing import Awaitable, Callable, Iterator, Optional  # noqa: E402
from urllib.parse import parse_qs, urlsplit  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from fastapi import Depends, FastAPI  # noqa: E402
from httpx import ASGITransport, AsyncClient, Response  # noqa: E402
from httpx import Request as HttpxRequest  # noqa: E402
from posthog import Posthog  # noqa: E402
from slowapi.errors import RateLimitExceeded  # noqa: E402
from sqlalchemy import event, select  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import selectinload  # noqa: E402
from sqlalchemy.pool import NullPool  # noqa: E402
from starlette.routing import Route  # noqa: E402

import pumpkit.authors.tools as authors_tools  # noqa: E402
import pumpkit.core.errors as errors_module  # noqa: E402
import pumpkit.mcp_server as mcp_server  # noqa: E402
import pumpkit.models  # noqa: E402,F401  (registers every table on Base.metadata)
from pumpkit.auth.dependencies import get_current_user  # noqa: E402
from pumpkit.auth.google_sign_in import (  # noqa: E402
    FakeGoogleSignIn,
    GoogleClaims,
    get_google_sign_in,
)
from pumpkit.auth.mailer import OutboxAuthMailer, get_auth_mailer  # noqa: E402
from pumpkit.auth.models import MagicLink, User  # noqa: E402
from pumpkit.auth.router import legacy_router  # noqa: E402
from pumpkit.auth.router import router as auth_router  # noqa: E402
from pumpkit.auth.service import sessions as auth_sessions  # noqa: E402
from pumpkit.authors.router import router as authors_router  # noqa: E402
from pumpkit.authors.x_reader import FakeXReader, get_x_reader  # noqa: E402
from pumpkit.billing.gateway import FakeBillingGateway, get_billing_gateway  # noqa: E402
from pumpkit.billing.models import Subscription  # noqa: E402
from pumpkit.connected_apps.router import rate_limit_exceeded_handler  # noqa: E402
from pumpkit.connected_apps.service.client_metadata import (  # noqa: E402
    FakeClientMetadataFetcher,
    get_client_metadata_fetcher,
)
from pumpkit.core.analytics import RecordingPostHog, posthog_client  # noqa: E402
from pumpkit.core.background import TaskRegistry, get_background_tasks  # noqa: E402
from pumpkit.core.classifier import FakeClassifier, get_classifier  # noqa: E402
from pumpkit.core.config import settings  # noqa: E402
from pumpkit.core.db.base import Base  # noqa: E402
from pumpkit.core.db.session import get_async_db, get_session_maker  # noqa: E402
from pumpkit.core.errors import report_background_exception  # noqa: E402
from pumpkit.core.llm import FakeLLM, get_llm  # noqa: E402
from pumpkit.core.photos import FakePhotoFetcher, get_photo_fetcher  # noqa: E402
from pumpkit.core.rate_limit import limiter  # noqa: E402
from pumpkit.core.storage import LocalDirectoryStorage, get_file_storage  # noqa: E402
from pumpkit.core.time import get_clock  # noqa: E402
from pumpkit.main import app  # noqa: E402
from pumpkit.posts.formats import format_of  # noqa: E402
from pumpkit.posts.media_fetcher import FakeMediaUrlFetcher, get_media_url_fetcher  # noqa: E402
from pumpkit.posts.models import ATTEMPT_SUCCEEDED, Post, VersionAttempt  # noqa: E402
from pumpkit.posts.service import set_text_from_version  # noqa: E402
from pumpkit.x_connection.service import save_connection  # noqa: E402
from pumpkit.x_connection.x_publisher import FakeXPublisher, get_x_publisher  # noqa: E402
from tests.mcp_client import MCP as MCP_PATH  # noqa: E402
from tests.mcp_client import McpClient  # noqa: E402
from tests.oauth_app import (  # noqa: E402
    REDIRECT,
    approved_code,
    exchange,
    register,
)
from tests.posts.writing_replies import (  # noqa: E402
    MERGED_SKETCH,
    MERGED_THREAD,
    POST_IDEAS,
    REVISED_POST,
    REVISED_THREAD,
    SKETCHED_POST,
    SKETCHED_THREAD,
    ideas,
    merged,
    merged_thread,
    revised,
    revised_thread,
    sketched,
    sketched_thread,
)


@pytest.fixture(autouse=True)
def auth_outbox():
    """
    Every test sends auth email to an in-memory outbox instead of an SMTP server or the log.
    Request it by name to read `auth_outbox.messages` or set `auth_outbox.fail = True`.
    """
    outbox = OutboxAuthMailer()
    app.dependency_overrides[get_auth_mailer] = lambda: outbox
    yield outbox
    app.dependency_overrides.pop(get_auth_mailer, None)


class FrozenClock:
    """A clock that stands still until a test moves it."""

    def __init__(self, now: datetime) -> None:
        self._now = now

    def __call__(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        self._now += delta


@pytest.fixture
def clock() -> Iterator[FrozenClock]:
    """
    Freeze the time endpoints read through `get_clock` (Magic link cool-down and
    expiry) at the real current time. Move it with `clock.advance(timedelta(...))`.
    """
    frozen = FrozenClock(datetime.now(timezone.utc))
    app.dependency_overrides[get_clock] = lambda: frozen
    yield frozen
    app.dependency_overrides.pop(get_clock, None)


# Half a minute past a whole minute, so whole-minute and one-minute-ahead rules both bite.
FIXED_NOW = datetime(2026, 10, 10, 12, 0, 30, tzinfo=timezone.utc)


@pytest.fixture
def fixed_clock() -> Iterator[FrozenClock]:
    """Like `clock`, frozen at `FIXED_NOW` for tests that write out dates."""
    frozen = FrozenClock(FIXED_NOW)
    app.dependency_overrides[get_clock] = lambda: frozen
    yield frozen
    app.dependency_overrides.pop(get_clock, None)


@pytest.fixture(autouse=True)
def fake_google():
    """
    Every test exchanges Google authorization codes with a fake instead of Google.
    Request it by name to set `fake_google.claims` or `fake_google.fail = True`.
    """
    fake = FakeGoogleSignIn()
    app.dependency_overrides[get_google_sign_in] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_google_sign_in, None)


@pytest.fixture(autouse=True)
def fake_photo_fetcher():
    """
    Every test copies photos with a fake instead of downloading them. Request it by name to map
    URLs to data URLs in `fake_photo_fetcher.photos`; any other URL fails to download.
    """
    fake = FakePhotoFetcher()
    app.dependency_overrides[get_photo_fetcher] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_photo_fetcher, None)


@pytest.fixture(autouse=True)
def fake_media_url_fetcher():
    """
    Every test downloads Media from URLs through a fake. Request it by name to `serve(url, data)`
    and read `fetched`; any other URL is unreachable.
    """
    fake = FakeMediaUrlFetcher()
    app.dependency_overrides[get_media_url_fetcher] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_media_url_fetcher, None)


@pytest.fixture(autouse=True)
def fake_billing():
    """
    Every test bills through a fake `BillingGateway` instead of Stripe. Request it
    by name to configure results, read its recorded calls, set `fail_on`, or sign
    webhook events with `fake_billing.signed_event(...)`.
    """
    fake = FakeBillingGateway()
    app.dependency_overrides[get_billing_gateway] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_billing_gateway, None)


@pytest.fixture(autouse=True)
def fake_x_reader():
    """
    Every test reads X through a fake instead of twitterapi.io. Request it by name to set
    `posts[handle]`, `names[handle]`, `profiles[handle]`, `suspended` or `communities[id]`, read
    `calls`, `profile_calls` or `community_calls`, or set `fail` or `not_configured`.
    """
    fake = FakeXReader()
    app.dependency_overrides[get_x_reader] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_x_reader, None)


@pytest.fixture(autouse=True)
def fake_client_metadata_fetcher():
    """
    Every test fetches Client ID Metadata Documents through a fake. Request it by name to
    `serve(document)` at its `client_id` and read `fetched`; any other URL fails to fetch.
    """
    fake = FakeClientMetadataFetcher()
    app.dependency_overrides[get_client_metadata_fetcher] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_client_metadata_fetcher, None)


@pytest.fixture(autouse=True)
def fake_x_publisher():
    """
    Every test calls the X API through a fake. Request it by name to set
    `fake_x_publisher.account`, read `exchanges`, `refreshes`, `published` and `revoked`,
    or set a failure.
    """
    fake = FakeXPublisher()
    app.dependency_overrides[get_x_publisher] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_x_publisher, None)


@pytest.fixture(autouse=True)
def fake_llm():
    """
    Every test calls a scripted fake model: queue `fake_llm.replies`, read `fake_llm.calls`.
    The plan, sketch, merge and revise calls have standing answers, so a single post or a Thread
    needs only its humanizer's reply queued; set `fake_llm.standing[...]` to answer them otherwise.
    """
    fake = FakeLLM(
        standing={
            POST_IDEAS: ideas(),
            SKETCHED_POST: sketched(),
            MERGED_SKETCH: merged(),
            REVISED_POST: revised(),
            REVISED_THREAD: revised_thread(),
            SKETCHED_THREAD: sketched_thread(),
            MERGED_THREAD: merged_thread(),
        }
    )
    app.dependency_overrides[get_llm] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_llm, None)


class InlineTasks(TaskRegistry):
    """Runs each task to its end before the request goes on, so the next step reads its outcome."""

    async def start(self, name, work) -> None:
        try:
            await work
        except Exception as error:
            report_background_exception(name, error)


@pytest.fixture(autouse=True)
def inline_tasks():
    """
    Every test runs the work a request starts in the background inside that request. Request
    `background_tasks` to run it apart from the request, as the app does.
    """
    app.dependency_overrides[get_background_tasks] = InlineTasks
    yield
    app.dependency_overrides.pop(get_background_tasks, None)


@pytest_asyncio.fixture
async def background_tasks(db_session_maker):
    """
    The app's own registry of background tasks, which a test awaits with `wait()`. Tasks still
    running when the test ends are cancelled, as a restart would stop them.
    """
    tasks = TaskRegistry()
    app.dependency_overrides[get_background_tasks] = lambda: tasks
    yield tasks
    await tasks.cancel()


@pytest.fixture(autouse=True)
def fake_classifier():
    """
    Every test asks Jev through a scripted fake instead of TypeSafe. Request it by name to queue
    `fake_classifier.replies` (answers by question name, or exceptions) and read its `calls`.
    """
    fake = FakeClassifier()
    app.dependency_overrides[get_classifier] = lambda: fake
    yield fake
    app.dependency_overrides.pop(get_classifier, None)


@pytest.fixture(autouse=True)
def file_storage(tmp_path):
    """
    Every test stores files with the real local-directory adapter, on its own temporary
    directory. Request it by name to put, open or delete files the app stores.
    """
    storage = LocalDirectoryStorage(tmp_path / "storage")
    app.dependency_overrides[get_file_storage] = lambda: storage
    yield storage
    app.dependency_overrides.pop(get_file_storage, None)


@pytest.fixture(autouse=True)
def reset_rate_limits():
    """The slowapi limiter is a process-wide in-memory store; start each test with empty counters."""
    limiter.reset()
    yield


@pytest_asyncio.fixture
async def db_engine(tmp_path):
    # A SQLite file, not :memory:, so the test's session and request sessions run
    # independent transactions, like separate Postgres connections would.
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.db'}", poolclass=NullPool)

    # Emit BEGIN ourselves: the driver's own transactions break SAVEPOINT rollback.
    # WAL lets one session write while another holds a read.
    @event.listens_for(engine.sync_engine, "connect")
    def _configure_connection(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()

    @event.listens_for(engine.sync_engine, "begin")
    def _emit_begin(conn):
        conn.exec_driver_sql("BEGIN")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session_maker(db_engine):
    return async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture
async def writing_session_maker(db_engine):
    """
    Sessions on the test database whose transactions start as writes. A SQLite read can't turn
    into a write once another connection committed, where Postgres's row locks just wait.
    """
    engine = create_async_engine(db_engine.url, poolclass=NullPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _configure_connection(dbapi_connection, connection_record):
        dbapi_connection.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _emit_begin(conn):
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest_asyncio.fixture
async def db(db_session_maker):
    async with db_session_maker() as session:
        yield session


@pytest_asyncio.fixture
async def legacy_user(db) -> User:
    user = User(email="alice@example.com", display_name="Alice")
    db.add(user)
    await db.commit()
    return user


@pytest_asyncio.fixture
async def user(db, request, legacy_user) -> User:
    if "legacy_auth_app" not in request.fixturenames:
        legacy_user.x_user_id = "1001"
        legacy_user.x_handle = "ada"
        await db.commit()
    return legacy_user


@pytest_asyncio.fixture
async def subscribed(db, user) -> Subscription:
    """Make `user` Subscribed by giving them an active Subscription in Pumpkit's copy."""
    subscription = Subscription(
        user_id=user.id,
        stripe_subscription_id="sub_subscribed",
        stripe_customer_id="cus_subscribed",
        status="active",
        stripe_created_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
    )
    db.add(subscription)
    await db.commit()
    return subscription


@pytest.fixture
def sign_in_as_another_subscribed_user(db) -> Callable[..., Awaitable[User]]:
    """
    Make the `client` fixture's requests come from a new Subscribed User, by this email, until the
    next call. Returns the User.
    """

    async def _sign_in(email: str = "bob@example.com") -> User:
        other = User(email=email, display_name=email.split("@")[0])
        db.add(other)
        await db.flush()
        db.add(
            Subscription(
                user_id=other.id,
                stripe_subscription_id=f"sub_{other.id}",
                stripe_customer_id=f"cus_{other.id}",
                status="active",
                stripe_created_at=datetime(2026, 10, 1, tzinfo=timezone.utc),
            )
        )
        await db.commit()
        other_id = other.id

        async def _other(request_db: AsyncSession = Depends(get_async_db)) -> User:
            loaded = await request_db.get(User, other_id)
            assert loaded is not None
            return loaded

        app.dependency_overrides[get_current_user] = _other
        return other

    return _sign_in


@pytest.fixture
def sells_no_plans(monkeypatch) -> None:
    """Unset the Stripe settings group, so the Instance sells no Plans."""
    for key in ("STRIPE_SECRET_KEY", "STRIPE_PUBLISHABLE_KEY", "STRIPE_WEBHOOK_SECRET"):
        monkeypatch.setattr(settings, key, None)
    monkeypatch.setattr(settings, "BILLING_PLAN_KEYS", [])


@pytest.fixture
def x_configured(monkeypatch) -> None:
    """Set X's app keys, which the test environment leaves unset, so Users can connect X."""
    monkeypatch.setattr(settings, "X_CLIENT_ID", "x-client-id")
    monkeypatch.setattr(settings, "X_CLIENT_SECRET", "x-client-secret")


@pytest.fixture
def no_operator_details(monkeypatch) -> None:
    """Unset the Operator details group, so the Instance has no legal pages or Terms."""
    monkeypatch.setattr(settings, "OPERATOR_NAME", None)


@pytest.fixture
def no_support_email(monkeypatch) -> None:
    """Unset SUPPORT_EMAIL, so the Instance offers no support link."""
    monkeypatch.setattr(settings, "SUPPORT_EMAIL", None)


@pytest.fixture
def legacy_auth_app():
    """Test-owned assembly for the retained inactive sign-in implementations."""
    isolated = FastAPI()
    isolated.include_router(auth_router, prefix="/api/v1")
    isolated.include_router(legacy_router, prefix="/api/v1")
    isolated.state.limiter = limiter
    isolated.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)  # pyright: ignore[reportArgumentType]
    errors_module.register_exception_handlers(isolated)
    isolated.dependency_overrides = app.dependency_overrides
    return isolated


@pytest.fixture
def authors_app():
    """
    Test-owned assembly for the inactive Inspiration authors: the application's routes, plus the
    author routes, and an MCP endpoint whose tools include the author tools.
    """
    isolated = FastAPI()
    for route in app.router.routes:
        if getattr(route, "path", None) != MCP_PATH:
            isolated.router.routes.append(route)
    isolated.include_router(authors_router, prefix="/api/v1")
    endpoint = mcp_server.McpEndpoint(
        mcp_server.build_server([*authors_tools.TOOLS, *mcp_server.TOOLS])
    )
    isolated.router.routes.append(
        Route(MCP_PATH, endpoint=endpoint, methods=["POST", "GET", "DELETE"])
    )
    isolated.state.limiter = limiter
    isolated.add_exception_handler(RateLimitExceeded, rate_limit_exceeded_handler)  # pyright: ignore[reportArgumentType]
    errors_module.register_exception_handlers(isolated)
    isolated.dependency_overrides = app.dependency_overrides
    return isolated


# Each test-owned assembly a test can request in place of the application.
_ASSEMBLIES = ("legacy_auth_app", "authors_app")


@pytest.fixture
def http_app(request):
    for assembly in _ASSEMBLIES:
        if assembly in request.fixturenames:
            return request.getfixturevalue(assembly)
    return app


@pytest_asyncio.fixture
async def client(db_session_maker, user, http_app):
    async def _get_db():
        async with db_session_maker() as session:
            yield session

    # Load the user in the request's session so changes to `current_user` persist.
    async def _get_user(db: AsyncSession = Depends(get_async_db)) -> User:
        db_user = await db.get(User, user.id)
        assert db_user is not None
        return db_user

    app.dependency_overrides[get_async_db] = _get_db
    app.dependency_overrides[get_session_maker] = lambda: db_session_maker
    app.dependency_overrides[get_current_user] = _get_user
    transport = ASGITransport(app=http_app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def new_browser(db_session_maker, http_app):
    """
    Factory for ASGI clients that each act as one browser with its own cookie jar.
    Only the database is overridden: real access-token verification runs.
    """

    async def _get_db():
        async with db_session_maker() as session:
            yield session

    app.dependency_overrides[get_async_db] = _get_db
    app.dependency_overrides[get_session_maker] = lambda: db_session_maker
    browsers: list[AsyncClient] = []

    def _new() -> AsyncClient:
        transport = ASGITransport(app=http_app, raise_app_exceptions=False)
        browser = AsyncClient(transport=transport, base_url="http://test")
        browsers.append(browser)
        return browser

    yield _new
    for browser in browsers:
        await browser.aclose()
    app.dependency_overrides.pop(get_async_db, None)
    app.dependency_overrides.pop(get_session_maker, None)


@dataclass(frozen=True)
class SignedIn:
    """The access token and expiry held by an authenticated test browser."""

    access_token: str
    expires_at: str


def magic_link_token(link_url: str) -> str:
    """The token query parameter of an emailed Magic link."""
    return parse_qs(urlsplit(link_url).query)["token"][0]


def callback_fragment(location: str) -> dict[str, str]:
    """The parameters in the fragment of a frontend callback redirect."""
    return {key: values[0] for key, values in parse_qs(urlsplit(location).fragment).items()}


@pytest.fixture
def sign_in_by_magic_link(db, auth_outbox) -> Callable[[AsyncClient, str], Awaitable[SignedIn]]:
    """
    Sign a browser in over HTTP: request a Magic link, open it from the outbox,
    and keep the refresh cookie in the browser. Each call starts a new Session.
    """

    async def _sign_in(browser: AsyncClient, email: str) -> SignedIn:
        # Earlier links for this email would hold the request cool-down: age them past it.
        links = (await db.execute(select(MagicLink).where(MagicLink.email == email))).scalars()
        for link in links:
            link.sent_at = link.sent_at - timedelta(minutes=2)
        await db.commit()

        sent_before = len(auth_outbox.messages)
        requested = await browser.post("/api/v1/login/magic-link/request", json={"email": email})
        assert requested.status_code == 200
        assert len(auth_outbox.messages) == sent_before + 1
        link_url = auth_outbox.messages[-1].link_url

        opened = await browser.get(
            "/api/v1/login/magic-link", params={"token": magic_link_token(link_url)}
        )
        assert opened.status_code == 303, opened.text
        fragment = callback_fragment(opened.headers["location"])
        assert "refresh_token" in browser.cookies
        return SignedIn(access_token=fragment["access_token"], expires_at=fragment["expires_at"])

    return _sign_in


@pytest.fixture
def sign_in_with_google(fake_google) -> Callable[[AsyncClient, GoogleClaims], Awaitable[Response]]:
    """
    Run a browser through Google sign-in, the fake answering the code exchange with
    these claims. Returns the callback response, not followed.
    """

    async def _sign_in(browser: AsyncClient, claims: GoogleClaims) -> Response:
        fake_google.claims = claims
        started = await browser.get("/api/v1/login/google")
        assert started.status_code == 200
        state = parse_qs(urlsplit(started.json()["url"]).query)["state"][0]
        return await browser.get(
            "/api/v1/oauth/google/callback", params={"code": "auth-code", "state": state}
        )

    return _sign_in


@pytest.fixture
def connect_x(db, user, fake_x_publisher) -> Callable[[], Awaitable[None]]:
    """
    Connect `user` to `fake_x_publisher.account` as completing an authorization would, at the
    time `get_clock` reads, without the authorization's requests. Call it after setting the clock.
    """

    async def _connect() -> None:
        now = app.dependency_overrides.get(get_clock, get_clock)()()
        tokens = await fake_x_publisher.exchange_code(code="c", code_verifier="v", now=now)
        await save_connection(
            db, user_id=user.id, account=fake_x_publisher.account, tokens=tokens, now=now
        )
        await db.commit()

    return _connect


@pytest.fixture
def post_with(db, user) -> Callable[..., Awaitable[str]]:
    """
    Store a new Post of `user` whose one Version, and so its Text, is the given Parts, as writing
    it would, and return the Post's id: what a Scheduled post is copied from. Several Parts make a
    Thread, or with `first_reply` a single post and its first reply.
    """

    async def _post_with(*parts: str, first_reply: bool = False) -> str:
        now = datetime.now(timezone.utc)
        post = Post(
            user_id=user.id, brief="Seeded", corpus_post_ids=[], created_at=now, text_media=[]
        )
        version = VersionAttempt(
            user_id=post.user_id,
            post=post,
            sequence=1,
            format=format_of(parts, first_reply=first_reply),
            status=ATTEMPT_SUCCEEDED,
            version_number=1,
            sketch_parts=list(parts),
            parts=list(parts),
            first_reply=first_reply,
            created_at=now,
        )
        set_text_from_version(post, version)
        db.add_all([post, version])
        await db.commit()
        return post.id

    return _post_with


@pytest.fixture
def next_version(db) -> Callable[..., Awaitable[None]]:
    """Store the next Version of the Post, as Feedback would, with the given Parts as its Text."""

    async def _next_version(post_id: str, *parts: str, first_reply: bool = False) -> None:
        now = datetime.now(timezone.utc)
        post = await db.get(Post, post_id, options=[selectinload(Post.attempts)])
        assert post is not None
        previous = post.attempts[-1]
        version = VersionAttempt(
            user_id=post.user_id,
            post_id=post_id,
            sequence=previous.sequence + 1,
            format=format_of(parts, first_reply=first_reply),
            status=ATTEMPT_SUCCEEDED,
            version_number=(previous.version_number or 0) + 1,
            feedback="Try again",
            sketch_parts=list(parts),
            parts=list(parts),
            first_reply=first_reply,
            created_at=now,
        )
        set_text_from_version(post, version)
        db.add(version)
        await db.commit()

    return _next_version


@pytest.fixture
async def sign_in_for_test(db_session_maker):
    """Internal session setup for API tests; retained login flows have their own fixtures."""

    async def start(browser: AsyncClient, email: str) -> SignedIn:
        async with db_session_maker() as db:
            user = await db.scalar(select(User).where(User.email == email))
            if user is None:
                user = User(
                    email=email,
                    display_name=email.split("@", 1)[0],
                    x_user_id=str(
                        int.from_bytes(hashlib.sha256(email.encode()).digest()[:8], "big")
                    ),
                    x_handle=email.split("@", 1)[0],
                )
                db.add(user)
                await db.flush()
            issued = await auth_sessions.start(
                db,
                user=user,
                sign_in_method="x" if user.x_user_id is not None else "magic_link",
                client=auth_sessions.ClientInfo(ip="127.0.0.1", user_agent="test"),
            )
            assert isinstance(issued, auth_sessions.IssuedSession)
            await db.commit()
        browser.cookies.extract_cookies(
            Response(
                200,
                headers=dict(issued.as_json_response().headers),
                request=HttpxRequest("GET", browser.base_url),
            )
        )
        return SignedIn(issued.access_token, issued.access_token_expires_at.isoformat())

    return start


@pytest_asyncio.fixture
async def authed_client(new_browser, sign_in_for_test, user) -> AsyncClient:
    """A real session and bearer token, without a production login entry point."""
    browser = new_browser()
    signed_in = await sign_in_for_test(browser, user.email)
    browser.headers["Authorization"] = f"Bearer {signed_in.access_token}"
    return browser


@pytest_asyncio.fixture
async def mcp_access_token(new_browser, authed_client) -> str:
    """
    The access token an app gets once `user`, signed in for real, allows it: it registers,
    authorizes and redeems the code. Approving needs access: request `subscribed` or
    `sells_no_plans` first.
    """
    app_browser = new_browser()
    client_id = await register(app_browser, REDIRECT, client_name="Claude Code")
    code = await approved_code(authed_client, app_browser, client_id)
    response = await exchange(app_browser, client_id, code)
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


@pytest_asyncio.fixture
async def mcp(new_browser, mcp_access_token) -> McpClient:
    """
    Claude Code connected to the MCP endpoint with `mcp_access_token`, on a client without the
    `get_current_user` override, so only the access token authenticates it.
    """
    return McpClient(new_browser(), mcp_access_token)


async def _set_suspended_until(db: AsyncSession, email: str, until: Optional[datetime]) -> None:
    # Operators suspend a User by setting `suspended_until` directly (no endpoint yet).
    found = (await db.execute(select(User).where(User.email == email))).scalar_one()
    found.suspended_until = until
    await db.commit()


@pytest.fixture
def suspend_user(db) -> Callable[[str], Awaitable[None]]:
    """Suspend the User with this email until a day from now."""

    async def _suspend(email: str) -> None:
        await _set_suspended_until(db, email, datetime.now(timezone.utc) + timedelta(days=1))

    return _suspend


@pytest.fixture
def lift_suspension(db) -> Callable[[str], Awaitable[None]]:
    """End the suspension of the User with this email."""

    async def _lift(email: str) -> None:
        await _set_suspended_until(db, email, None)

    return _lift


@pytest.fixture
def fake_posthog(monkeypatch) -> RecordingPostHog:
    """Record what every module would send to PostHog."""
    fake = RecordingPostHog()
    # Every module imports the one `posthog_client`, so swapping its methods reaches them all.
    for method in ("capture", "merge", "identify", "capture_exception"):
        monkeypatch.setattr(posthog_client, method, getattr(fake, method))
    return fake


@pytest.fixture
def posthog_sdk_calls(monkeypatch) -> list[str]:
    """Leave the real, disabled `posthog_client` in place and record any call reaching the SDK."""
    assert posthog_client.enabled is False and posthog_client.client is None
    calls: list[str] = []
    for method in ("capture", "alias", "set"):
        monkeypatch.setattr(
            Posthog, method, lambda self, *args, _name=method, **kwargs: calls.append(_name)
        )
    return calls


def _assert_reported(fake_posthog: RecordingPostHog, response: Response, status_code: int) -> None:
    assert response.status_code == status_code
    error_id = response.json()["error_id"]
    assert re.fullmatch(r"[0-9a-f]{8}", error_id)
    [reported] = fake_posthog.exceptions
    assert reported.properties["error_id"] == error_id


@pytest.fixture
def assert_reported_500(fake_posthog) -> Callable[[Response], None]:
    """
    Assert the global handler's contract: a 500 whose body carries an
    `error_id`, captured in PostHog exactly once under that same ID.
    """
    return lambda response: _assert_reported(fake_posthog, response, 500)


@pytest.fixture
def assert_reported_502(fake_posthog) -> Callable[[Response], None]:
    """
    Assert the billing-provider failure contract: a 502 whose body carries an
    `error_id`, captured in PostHog exactly once under that same ID.
    """
    return lambda response: _assert_reported(fake_posthog, response, 502)
