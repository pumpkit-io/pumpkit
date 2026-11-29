from dataclasses import replace
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest

from pumpkit.core.analytics import Merge, posthog_client
from pumpkit.x_connection.service import save_connection
from pumpkit.x_connection.x_publisher import X_SIGN_IN_SCOPES, XPublisherError

ANONYMOUS_ID = "019ac1f2-3b4c-7d5e-8f60-123456789abc"


async def begin(browser, analytics_id=None):
    params = {"analytics_id": analytics_id} if analytics_id is not None else {}
    response = await browser.get("/api/v1/login/x", params=params)
    assert response.status_code == 200, response.text
    return parse_qs(urlsplit(response.json()["url"]).query)["state"][0]


async def complete(browser, state, **body):
    return await browser.post(
        "/api/v1/login/x/complete", json={"state": state, "code": "valid-code", **body}
    )


async def user_id(browser, response):
    assert response.status_code == 200, response.text
    me = await browser.get(
        "/api/v1/users/me", headers={"Authorization": f"Bearer {response.json()['access_token']}"}
    )
    return me.json()["id"]


@pytest.fixture(autouse=True)
def x_grants_sign_in(fake_x_publisher):
    fake_x_publisher.exchange_scope = X_SIGN_IN_SCOPES


async def test_a_new_user_sends_signed_up_once_and_joins_the_visitor(sign_in_browser, fake_posthog):
    response = await complete(sign_in_browser, await begin(sign_in_browser, ANONYMOUS_ID))

    created = await user_id(sign_in_browser, response)
    [signed_up] = fake_posthog.events("signed_up")
    assert signed_up.distinct_id == created
    assert signed_up.properties == {"method": "x"}
    assert fake_posthog.merges == [Merge(anonymous_id=ANONYMOUS_ID, user_id=created)]


async def test_a_returning_user_joins_the_visitor_without_signing_up_again(
    sign_in_browser, fake_posthog
):
    first = await user_id(
        sign_in_browser, await complete(sign_in_browser, await begin(sign_in_browser))
    )
    other_visit = "019ac1f2-aaaa-7bbb-8ccc-0123456789ab"

    again = await complete(sign_in_browser, await begin(sign_in_browser, other_visit))

    assert await user_id(sign_in_browser, again) == first
    assert len(fake_posthog.events("signed_up")) == 1
    assert fake_posthog.merges == [Merge(anonymous_id=other_visit, user_id=first)]


async def test_a_sign_in_started_without_an_analytics_id_merges_nothing(
    sign_in_browser, fake_posthog
):
    await user_id(sign_in_browser, await complete(sign_in_browser, await begin(sign_in_browser)))

    assert fake_posthog.merges == []
    assert len(fake_posthog.events("signed_up")) == 1


@pytest.mark.parametrize(
    "analytics_id",
    [
        "",
        "not-an-id",
        ANONYMOUS_ID.upper(),
        ANONYMOUS_ID + "0",
        ANONYMOUS_ID[:-1],
        "019ac1f2-3b4c-7d5e-8f60-12345678<bc",
        "019ac1f2-3b4c-7d5e-8f60-123456789abc\n",
        "x" * 5000,
    ],
    ids=lambda analytics_id: repr(analytics_id[:40]),
)
async def test_an_invalid_analytics_id_is_ignored_without_blocking_sign_in(
    sign_in_browser, fake_posthog, analytics_id
):
    response = await complete(sign_in_browser, await begin(sign_in_browser, analytics_id))

    await user_id(sign_in_browser, response)
    assert fake_posthog.merges == []
    assert len(fake_posthog.events("signed_up")) == 1


async def test_an_invalid_state_sends_nothing(sign_in_browser, fake_posthog):
    await begin(sign_in_browser, ANONYMOUS_ID)

    response = await complete(sign_in_browser, "signin.forged")

    assert response.status_code == 400
    assert fake_posthog.captures == []
    assert fake_posthog.merges == []


@pytest.mark.parametrize("error", ["access_denied", "temporarily_unavailable"])
async def test_a_cancelled_or_refused_authorization_sends_nothing(
    sign_in_browser, fake_posthog, error
):
    state = await begin(sign_in_browser, ANONYMOUS_ID)

    response = await sign_in_browser.post(
        "/api/v1/login/x/complete", json={"state": state, "error": error}
    )

    assert response.status_code == 400
    assert fake_posthog.captures == []
    assert fake_posthog.merges == []


async def test_an_x_error_sends_nothing(sign_in_browser, fake_x_publisher, fake_posthog):
    fake_x_publisher.fail_exchange = XPublisherError("X is down")

    response = await complete(sign_in_browser, await begin(sign_in_browser, ANONYMOUS_ID))

    assert response.status_code == 502
    assert fake_posthog.captures == []
    assert fake_posthog.merges == []


async def test_no_confirmed_email_sends_nothing(sign_in_browser, fake_x_publisher, fake_posthog):
    fake_x_publisher.account = replace(fake_x_publisher.account, confirmed_email=None)

    response = await complete(sign_in_browser, await begin(sign_in_browser, ANONYMOUS_ID))

    assert response.json()["detail"] == "x_email_required"
    assert fake_posthog.captures == []
    assert fake_posthog.merges == []


async def test_an_unavailable_x_account_sends_nothing(
    sign_in_browser, fake_x_publisher, fake_posthog, db, legacy_user, fixed_clock
):
    tokens = await fake_x_publisher.exchange_code(
        code="legacy", code_verifier="verifier", now=fixed_clock()
    )
    await save_connection(
        db,
        user_id=legacy_user.id,
        account=fake_x_publisher.account,
        tokens=tokens,
        now=fixed_clock(),
    )
    await db.commit()

    response = await complete(sign_in_browser, await begin(sign_in_browser, ANONYMOUS_ID))

    assert response.json()["detail"] == "x_account_unavailable"
    assert fake_posthog.captures == []
    assert fake_posthog.merges == []


async def test_analytics_that_fail_do_not_block_sign_in(sign_in_browser, monkeypatch):
    sdk = MagicMock()
    sdk.capture.side_effect = RuntimeError("PostHog is unreachable")
    sdk.alias.side_effect = RuntimeError("PostHog is unreachable")
    monkeypatch.setattr(posthog_client, "_client", sdk)

    response = await complete(sign_in_browser, await begin(sign_in_browser, ANONYMOUS_ID))

    await user_id(sign_in_browser, response)
    sdk.capture.assert_called_once()
    sdk.alias.assert_called_once()


async def test_with_posthog_disabled_sign_in_hands_nothing_to_posthog(
    sign_in_browser, posthog_sdk_calls
):
    await user_id(
        sign_in_browser, await complete(sign_in_browser, await begin(sign_in_browser, ANONYMOUS_ID))
    )

    assert posthog_sdk_calls == []
