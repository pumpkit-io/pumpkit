"""
Reach warnings (ADR 0032) through `GET /posts/{id}`, its reach-warnings read, scheduling's answers
and the MCP tools: what in the Text, or in a Scheduled post's own text, may cost it reach.
"""

from pumpkit.x_connection.x_publisher import XPostRejectedError

POSTS = "/api/v1/posts"
SCHEDULED_POSTS = "/api/v1/scheduled-posts"
LATER = "2026-10-10T14:00:00Z"


async def _warnings(client, post_id: str) -> list[dict]:
    response = await client.get(f"{POSTS}/{post_id}")
    assert response.status_code == 200, response.text
    return response.json()["reach_warnings"]


async def test_a_share_ask_warns_with_its_part_and_message(client, subscribed, post_with):
    post_id = await post_with("Ship small things. Share this with a founder who ships big.")

    assert await _warnings(client, post_id) == [
        {
            "code": "share_ask",
            "part": 1,
            "message": "This post asks readers to share it, and X hides posts that ask for "
            "shares from people who don't follow you.",
        }
    ]


async def test_a_message_names_the_part_and_a_shortener_says_what_to_link(
    client, subscribed, post_with
):
    post_id = await post_with("Opening.", "The guide: https://bit.ly/3abc", "Closing.")

    assert await _warnings(client, post_id) == [
        {
            "code": "shortened_link",
            "part": 2,
            "message": "Part 2 uses a link shortener, and X checks every hop a link redirects "
            "through. Link the final page instead.",
        }
    ]


async def test_the_warnings_follow_a_hand_edit_of_the_text(client, subscribed, post_with):
    post_id = await post_with("Ship small things.")

    saved = await client.put(
        f"{POSTS}/{post_id}/text", json={"parts": ["Ship small things. Tag a friend who doesn't."]}
    )
    assert saved.status_code == 200, saved.text

    assert [w["code"] for w in await _warnings(client, post_id)] == ["tag_ask"]


async def test_a_scheduled_post_warns_from_its_own_text(
    client, subscribed, connect_x, fixed_clock, post_with
):
    await connect_x()
    post_id = await post_with("Ship small things.")
    scheduled = await client.post(SCHEDULED_POSTS, json={"post_id": post_id, "publish_at": LATER})
    assert scheduled.status_code == 201, scheduled.text

    edited = await client.patch(
        f"{SCHEDULED_POSTS}/{scheduled.json()['id']}",
        json={"parts": ["Ship small things. #shipping #small"]},
    )
    assert edited.status_code == 200, edited.text

    assert [w["code"] for w in await _warnings(client, post_id)] == ["many_hashtags"]


async def test_a_warning_stops_nothing(client, subscribed, connect_x, fixed_clock, post_with):
    await connect_x()
    post_id = await post_with("Like and repost if you agree.")

    scheduled = await client.post(SCHEDULED_POSTS, json={"post_id": post_id, "publish_at": LATER})

    assert scheduled.status_code == 201, scheduled.text


async def test_the_get_post_tool_gives_the_warnings(subscribed, mcp, post_with):
    post_id = await post_with("Built with @alice and @bob.")

    read = (await mcp.call_tool("get_post", post_id=post_id))["structuredContent"]

    assert [(w["code"], w["part"]) for w in read["reach_warnings"]] == [("many_mentions", 1)]


async def test_a_failed_post_warns_from_its_text_which_a_retry_copies(
    client, subscribed, connect_x, fixed_clock, fake_x_publisher, post_with
):
    await connect_x()
    fake_x_publisher.fail_publish = XPostRejectedError(403, "Nope")
    post_id = await post_with("Ship small things.")
    failed = await client.post(SCHEDULED_POSTS, json={"post_id": post_id, "publish_now": True})
    assert failed.json()["state"] == "failed", failed.text

    saved = await client.put(
        f"{POSTS}/{post_id}/text", json={"parts": ["Ship small things. Follow me for more."]}
    )
    assert saved.status_code == 200, saved.text

    assert [w["code"] for w in await _warnings(client, post_id)] == ["engagement_ask"]


async def test_the_reach_warnings_read_gives_the_texts_warnings_at_a_time(
    client, subscribed, post_with
):
    post_id = await post_with("Ship small things. Tag a friend who doesn't.")

    at_a_time = await client.get(f"{POSTS}/{post_id}/reach-warnings", params={"publish_at": LATER})
    now = await client.get(f"{POSTS}/{post_id}/reach-warnings")

    assert at_a_time.status_code == 200, at_a_time.text
    assert [(w["code"], w["part"]) for w in at_a_time.json()["reach_warnings"]] == [("tag_ask", 1)]
    assert now.json() == at_a_time.json()


async def test_the_reach_warnings_read_is_the_users_own(
    client, subscribed, post_with, sign_in_as_another_subscribed_user
):
    post_id = await post_with("Tag a friend.")
    await sign_in_as_another_subscribed_user()

    read = await client.get(f"{POSTS}/{post_id}/reach-warnings")

    assert read.status_code == 404


def _found(answer: dict) -> list[tuple[str, int]]:
    return [(w["code"], w["part"]) for w in answer["reach_warnings"]]


async def test_scheduling_answers_with_the_scheduled_posts_warnings(
    client, subscribed, connect_x, fixed_clock, post_with
):
    await connect_x()
    post_id = await post_with("Ship small things. Tag a friend who doesn't.")

    scheduled = await client.post(SCHEDULED_POSTS, json={"post_id": post_id, "publish_at": LATER})

    assert scheduled.status_code == 201, scheduled.text
    assert _found(scheduled.json()) == [("tag_ask", 1)]


async def test_post_now_answers_with_the_warnings_of_what_went_out(
    client, subscribed, connect_x, fixed_clock, post_with
):
    await connect_x()
    post_id = await post_with("Like and repost if you agree.")

    posted = await client.post(SCHEDULED_POSTS, json={"post_id": post_id, "publish_now": True})

    assert posted.status_code == 201, posted.text
    assert posted.json()["state"] == "published"
    assert _found(posted.json()) == [("engagement_ask", 1)]


async def test_an_edit_answers_with_the_warnings_of_the_edited_text(
    client, subscribed, connect_x, fixed_clock, post_with
):
    await connect_x()
    post_id = await post_with("Ship small things. Tag a friend who doesn't.")
    scheduled = await client.post(SCHEDULED_POSTS, json={"post_id": post_id, "publish_at": LATER})

    edited = await client.patch(
        f"{SCHEDULED_POSTS}/{scheduled.json()['id']}",
        json={"parts": ["Ship small things. #shipping #small"]},
    )

    assert edited.status_code == 200, edited.text
    assert _found(edited.json()) == [("many_hashtags", 1)]


async def test_a_link_placeholder_is_still_refused_beside_a_warning(
    client, subscribed, connect_x, fixed_clock, post_with
):
    await connect_x()
    post_id = await post_with("Share this with a founder.", "Read it: [link]", first_reply=True)

    refused = await client.post(SCHEDULED_POSTS, json={"post_id": post_id, "publish_at": LATER})

    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "LINK_PLACEHOLDER"


async def test_the_scheduling_tools_give_the_warnings(
    subscribed, connect_x, fixed_clock, mcp, post_with
):
    await connect_x()
    # Hours from the post published now, so no spacing warning joins the text's.
    scheduled = await mcp.call_tool(
        "schedule_post",
        post_id=await post_with("Tag a friend who ships."),
        publish_at="2026-10-10T18:00:00Z",
    )
    edited = await mcp.call_tool(
        "edit_scheduled_post",
        scheduled_post_id=scheduled["structuredContent"]["id"],
        parts=["Built with @alice and @bob."],
    )
    posted = await mcp.call_tool("post_now", post_id=await post_with("Follow me for more."))

    assert _found(scheduled["structuredContent"]) == [("tag_ask", 1)]
    assert _found(edited["structuredContent"]) == [("many_mentions", 1)]
    assert _found(posted["structuredContent"]) == [("engagement_ask", 1)]
