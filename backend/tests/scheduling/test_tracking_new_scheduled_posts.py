"""`scheduled_post_created` reaches PostHog once a Scheduled post is created, over HTTP or MCP."""

from pumpkit.core.analytics import Capture
from pumpkit.x_connection.x_publisher import XPostRejectedError
from tests.media_files import mp4

SCHEDULED_POSTS = "/api/v1/scheduled-posts"
COMMUNITY_ID = "1493446837214187523"
PUBLISH_AT = "2026-10-10T16:00:00Z"


async def test_scheduling_over_http_is_tracked_with_its_shape(
    client, subscribed, fixed_clock, fake_posthog, connect_x, post_with
):
    await connect_x()

    response = await client.post(
        SCHEDULED_POSTS,
        json={"post_id": await post_with("Shipping on Monday."), "publish_at": PUBLISH_AT},
    )

    assert response.status_code == 201, response.text
    assert fake_posthog.events("scheduled_post_created") == [
        Capture(
            "scheduled_post_created",
            distinct_id=subscribed.user_id,
            properties={
                "format": "post",
                "part_count": 1,
                "source": "final",
                "post_now": False,
                "destination": "profile",
            },
        )
    ]


async def test_post_now_of_a_thread_into_a_community_is_tracked_with_where_it_went(
    client, subscribed, fixed_clock, fake_posthog, fake_x_reader, connect_x, post_with
):
    fake_x_reader.communities[COMMUNITY_ID] = "Build in Public"
    await connect_x()

    response = await client.post(
        SCHEDULED_POSTS,
        json={
            "post_id": await post_with("First.", "Second."),
            "publish_now": True,
            "community": COMMUNITY_ID,
            "share_with_followers": True,
        },
    )

    assert response.json()["state"] == "published"
    assert [capture.properties for capture in fake_posthog.events("scheduled_post_created")] == [
        {
            "format": "thread",
            "part_count": 2,
            "source": "final",
            "post_now": True,
            "destination": "community",
            "share_with_followers": True,
        }
    ]


async def test_post_now_that_x_refuses_is_still_tracked_as_created(
    client, subscribed, fixed_clock, fake_posthog, fake_x_publisher, connect_x, post_with
):
    await connect_x()
    fake_x_publisher.fail_publish = XPostRejectedError(400, "Duplicate content.")

    response = await client.post(
        SCHEDULED_POSTS, json={"post_id": await post_with("Again."), "publish_now": True}
    )

    assert response.json()["state"] == "failed"
    assert len(fake_posthog.events("scheduled_post_created")) == 1


async def test_a_post_with_a_first_reply_is_tracked_as_a_post(
    client, subscribed, fixed_clock, fake_posthog, connect_x, post_with
):
    await connect_x()

    await client.post(
        SCHEDULED_POSTS,
        json={
            "post_id": await post_with("The post.", "https://pumpkit.io", first_reply=True),
            "publish_at": PUBLISH_AT,
        },
    )

    [created] = fake_posthog.events("scheduled_post_created")
    assert (created.properties["format"], created.properties["part_count"]) == ("post", 2)


async def test_scheduling_and_post_now_through_the_tools_are_tracked(
    subscribed, fixed_clock, fake_posthog, connect_x, mcp, post_with
):
    await connect_x()

    scheduled = await mcp.call_tool(
        "schedule_post", post_id=await post_with("Later."), publish_at=PUBLISH_AT
    )
    posted = await mcp.call_tool("post_now", post_id=await post_with("Now."))

    assert scheduled["isError"] is False, scheduled
    assert posted["isError"] is False, posted
    assert [
        (capture.distinct_id, capture.properties["post_now"])
        for capture in fake_posthog.events("scheduled_post_created")
    ] == [(subscribed.user_id, False), (subscribed.user_id, True)]


async def test_a_refused_schedule_sends_nothing(
    client, subscribed, fixed_clock, fake_posthog, connect_x, post_with
):
    await connect_x()

    response = await client.post(
        SCHEDULED_POSTS,
        json={"post_id": await post_with("Read more: [link]"), "publish_at": PUBLISH_AT},
    )

    assert response.status_code == 422, response.text
    assert fake_posthog.events("scheduled_post_created") == []


async def test_scheduling_without_an_x_connection_sends_nothing(
    client, subscribed, fixed_clock, fake_posthog, post_with
):
    response = await client.post(
        SCHEDULED_POSTS, json={"post_id": await post_with("No X."), "publish_now": True}
    )

    assert response.status_code == 409, response.text
    assert fake_posthog.events("scheduled_post_created") == []


async def test_post_now_handed_to_the_publisher_is_tracked_as_post_now(
    client, subscribed, file_storage, fixed_clock, fake_posthog, connect_x, post_with
):
    await connect_x()
    post_id = await post_with("With a demo.")
    attached = await client.post(
        f"/api/v1/posts/{post_id}/text/parts/1/media", files={"file": ("demo.mp4", mp4(), "")}
    )
    assert attached.status_code == 201, attached.text

    response = await client.post(SCHEDULED_POSTS, json={"post_id": post_id, "publish_now": True})

    assert response.json()["posting"] is True
    [created] = fake_posthog.events("scheduled_post_created")
    assert created.properties["post_now"] is True


async def test_post_now_is_tracked_as_created_before_it_is_published(
    client, subscribed, fixed_clock, fake_posthog, connect_x, post_with
):
    await connect_x()

    await client.post(
        SCHEDULED_POSTS, json={"post_id": await post_with("Now."), "publish_now": True}
    )

    assert [
        capture.event for capture in fake_posthog.captures if "scheduled_post" in capture.event
    ] == [
        "scheduled_post_created",
        "scheduled_post_published",
    ]


async def test_post_now_is_tracked_as_created_before_it_fails(
    client, subscribed, fixed_clock, fake_posthog, fake_x_publisher, connect_x, post_with
):
    await connect_x()
    fake_x_publisher.fail_publish = XPostRejectedError(400, "Duplicate content.")

    await client.post(
        SCHEDULED_POSTS, json={"post_id": await post_with("Again."), "publish_now": True}
    )

    assert [
        capture.event for capture in fake_posthog.captures if "scheduled_post" in capture.event
    ] == [
        "scheduled_post_created",
        "scheduled_post_failed",
    ]


async def test_post_now_that_breaks_while_publishing_is_still_tracked_as_created(
    client, subscribed, fixed_clock, fake_posthog, fake_x_publisher, connect_x, post_with
):
    await connect_x()
    fake_x_publisher.fail_publish = RuntimeError("Unexpected.")

    response = await client.post(
        SCHEDULED_POSTS, json={"post_id": await post_with("Broken."), "publish_now": True}
    )

    assert response.status_code == 500
    assert len(fake_posthog.events("scheduled_post_created")) == 1


async def test_with_posthog_disabled_scheduling_hands_nothing_to_posthog(
    client, subscribed, fixed_clock, posthog_sdk_calls, connect_x, post_with
):
    await connect_x()

    response = await client.post(
        SCHEDULED_POSTS,
        json={"post_id": await post_with("Shipping on Monday."), "publish_at": PUBLISH_AT},
    )

    assert response.status_code == 201, response.text
    assert posthog_sdk_calls == []
