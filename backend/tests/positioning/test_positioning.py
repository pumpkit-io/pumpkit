"""`GET /positioning` and `PUT /positioning`: the signed-in User's Positioning."""

from datetime import timedelta

import pytest
from sqlalchemy import delete, func, select

from pumpkit.auth.dependencies import get_current_user
from pumpkit.auth.models import User
from pumpkit.billing.dependencies import require_subscribed_user
from pumpkit.main import app
from pumpkit.positioning.models import Positioning, PositioningDraftRecord
from tests.positioning.positioning import POSITIONING, START_DRAFT, TEXT


async def test_a_user_who_saved_nothing_reads_no_positioning(client, subscribed):
    response = await client.get(POSITIONING)

    assert response.status_code == 200
    assert response.json() == {"text": None, "saved_at": None, "draft": None}


async def test_saving_a_positioning_stores_it_with_when_it_was_saved(
    client, subscribed, fixed_clock
):
    response = await client.put(POSITIONING, json={"text": TEXT})

    assert response.status_code == 200
    assert response.json() == {"text": TEXT, "saved_at": "2026-10-10T12:00:30Z"}
    assert (await client.get(POSITIONING)).json() == {**response.json(), "draft": None}


async def test_saving_a_positioning_sends_positioning_saved_for_the_user(
    client, user, subscribed, fake_posthog
):
    await client.put(POSITIONING, json={"text": TEXT})

    [saved] = fake_posthog.events("positioning_saved")
    assert (saved.distinct_id, saved.properties) == (user.id, {})


async def test_a_refused_positioning_sends_nothing(client, subscribed, fake_posthog):
    response = await client.put(POSITIONING, json={"text": "   "})

    assert response.status_code == 422
    assert fake_posthog.events("positioning_saved") == []


async def test_saving_again_replaces_the_positioning_and_its_time(client, subscribed, fixed_clock):
    await client.put(POSITIONING, json={"text": TEXT})
    fixed_clock.advance(timedelta(hours=1))

    response = await client.put(POSITIONING, json={"text": "I post about pricing now."})

    assert response.json() == {
        "text": "I post about pricing now.",
        "saved_at": "2026-10-10T13:00:30Z",
    }
    assert (await client.get(POSITIONING)).json() == {**response.json(), "draft": None}


async def test_the_text_is_saved_without_the_space_around_it(client, subscribed):
    response = await client.put(POSITIONING, json={"text": f"\n  {TEXT}  \n"})

    assert response.json()["text"] == TEXT


async def test_a_nul_character_is_left_out_of_the_saved_text(client, subscribed):
    response = await client.put(POSITIONING, json={"text": "I post about\x00 pricing.\x00"})

    assert response.status_code == 200
    assert response.json()["text"] == "I post about pricing."
    assert (await client.get(POSITIONING)).json()["text"] == "I post about pricing."


async def test_an_unpaired_surrogate_is_left_out_of_the_saved_text(client, subscribed):
    response = await client.put(
        POSITIONING,
        content=rb'{"text": "I post about\ud800 pricing.\udfff"}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 200
    assert response.json()["text"] == "I post about pricing."
    assert (await client.get(POSITIONING)).json()["text"] == "I post about pricing."


async def test_a_positioning_of_only_an_unpaired_surrogate_is_refused(client, subscribed):
    response = await client.put(
        POSITIONING,
        content=rb'{"text": " \ud800 "}',
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 422


@pytest.mark.parametrize("text", ["", "   \n\t ", "\x00", " \x00 "])
async def test_a_blank_positioning_is_refused_and_the_saved_one_kept(client, subscribed, text):
    await client.put(POSITIONING, json={"text": TEXT})

    response = await client.put(POSITIONING, json={"text": text})

    assert response.status_code == 422
    assert (await client.get(POSITIONING)).json()["text"] == TEXT


async def test_a_positioning_holds_up_to_4000_characters(client, subscribed):
    longest = "a" * 4000

    assert (await client.put(POSITIONING, json={"text": longest})).status_code == 200
    response = await client.put(POSITIONING, json={"text": longest + "a"})

    assert response.status_code == 422
    assert (await client.get(POSITIONING)).json()["text"] == longest


async def test_the_space_around_a_positioning_does_not_count_towards_its_length(client, subscribed):
    longest = "a" * 4000

    response = await client.put(POSITIONING, json={"text": f"  {longest}\n"})

    assert response.status_code == 200
    assert response.json()["text"] == longest


async def test_each_user_reads_and_saves_only_their_own_positioning(
    client, subscribed, sign_in_as_another_subscribed_user
):
    await client.put(POSITIONING, json={"text": TEXT})

    await sign_in_as_another_subscribed_user()

    assert (await client.get(POSITIONING)).json() == {
        "text": None,
        "saved_at": None,
        "draft": None,
    }
    await client.put(POSITIONING, json={"text": "I'm Bob."})
    assert (await client.get(POSITIONING)).json()["text"] == "I'm Bob."


@pytest.fixture
def deleted_while_waiting(db_session_maker, user):
    """The request's User is deleted once the request has loaded them, as if while it waited."""

    async def _deleted() -> User:
        async with db_session_maker() as other:
            loaded = await other.get(User, user.id)
            assert loaded is not None
            await other.execute(delete(User).where(User.id == user.id))
            await other.commit()
        return loaded

    app.dependency_overrides[get_current_user] = _deleted
    app.dependency_overrides[require_subscribed_user] = _deleted


async def test_a_user_deleted_while_saving_is_refused_and_nothing_is_saved(
    client, db, deleted_while_waiting
):
    response = await client.put(POSITIONING, json={"text": TEXT})

    assert response.status_code == 403
    assert (await db.scalar(select(func.count()).select_from(Positioning))) == 0


async def test_a_draft_started_for_a_user_deleted_while_waiting_starts_nothing(
    client, db, deleted_while_waiting
):
    response = await client.post(START_DRAFT)

    assert response.status_code == 202
    assert (await db.scalar(select(func.count()).select_from(PositioningDraftRecord))) == 0


async def test_with_posthog_disabled_saving_a_positioning_hands_nothing_to_posthog(
    client, subscribed, posthog_sdk_calls
):
    response = await client.put(POSITIONING, json={"text": TEXT})

    assert response.status_code == 200
    assert posthog_sdk_calls == []
