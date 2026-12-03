import asyncio
import json
from datetime import timedelta

import pytest
from sqlalchemy import select

from pumpkit.core.config import Settings, settings
from pumpkit.core.llm import LLMError
from pumpkit.posts.models import ReplyCall
from pumpkit.posts.writing.reply_writing import ReplySet
from pumpkit.x_connection.x_publisher import XAccount
from tests.mcp_client import error_text
from tests.posts.test_generations_top_ups import _buy_top_up


async def test_reply_tool_tells_ai_apps_what_to_gather(subscribed, mcp):
    tool = (await mcp.list_tools())["write_replies"]
    schema = tool["inputSchema"]
    assert schema["required"] == ["original_post_text", "original_post_author"]
    assert set(schema["properties"]) == {
        "original_post_text",
        "original_post_author",
        "original_post_media",
        "quoted_post",
        "thread_above",
        "replies_seen",
        "user_take",
    }
    for field in schema["properties"].values():
        assert field["description"]
    assert "never fetches" in tool["description"]


CONTEXT = {
    "original_post_text": "We shipped a simpler editor.",
    "original_post_author": "@ada (Ada)",
    "original_post_media": "A screenshot of the editor with three controls.",
    "quoted_post": "@grace: Our earlier editor had twelve controls.",
    "thread_above": "@ada: We watched new users struggle.",
    "replies_seen": "@reader: This looks cleaner.",
    "user_take": "We tried this too; fewer controls made onboarding easier.",
}
APPROACHES = ["add an insight", "share an experience", "push back", "ask a question", "reframe"]


def _answer(texts=None):
    return {
        "reasoning": "Choose five useful approaches grounded in the context.",
        "replies": [
            {"approach": approach, "text": text}
            for approach, text in zip(
                APPROACHES, texts or [f"A useful reply {i}." for i in range(5)], strict=True
            )
        ],
    }


@pytest.fixture
async def ready(subscribed, mcp, fixed_clock):
    result = await mcp.call_tool("set_positioning", text="I build small products for founders.")
    assert result["isError"] is False


async def test_reply_call_returns_five_scrubbed_replies_and_spends_one_generation(
    ready, mcp, fake_llm, monkeypatch, fake_posthog
):
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", 4)
    fake_llm.replies = [
        _answer(),
        _answer(
            ["Share this post.", "A “clear” idea…", "Third reply.", "Fourth reply.", "Fifth reply."]
        ),
    ]

    result = await mcp.call_tool("write_replies", **CONTEXT)

    assert result["isError"] is False, result
    written = result["structuredContent"]
    assert len(written["replies"]) == 5
    assert [reply["approach"] for reply in written["replies"]] == APPROACHES
    assert written["replies"][1]["text"] == 'A "clear" idea...'
    assert written["replies"][0]["reach_warnings"][0]["code"] == "share_ask"
    assert written["replies"][2]["reach_warnings"] == []
    assert written["generations_left"] == 3
    usage = (await mcp.call_tool("get_usage"))["structuredContent"]
    assert usage["allowance"]["generations"]["used"] == 1
    assert len(fake_llm.calls) == 2
    messages = str(fake_llm.calls[0].messages)
    for value in CONTEXT.values():
        assert value in messages
    assert "I build small products for founders." in messages
    assert "280" in messages
    assert fake_posthog.events("replies_written")


@pytest.mark.parametrize("field", ["original_post_text", "original_post_author"])
async def test_blank_reply_context_names_the_missing_field(ready, mcp, fake_llm, field):
    result = await mcp.call_tool("write_replies", **{**CONTEXT, field: " \n\t"})
    assert field in error_text(result)
    assert fake_llm.calls == []


async def test_reply_call_requires_positioning(subscribed, mcp, fake_llm):
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert (
        error_text(result)
        == "Set up your persona before writing a post. http://localhost:5173/persona"
    )
    assert fake_llm.calls == []


async def test_reply_call_requires_a_subscription(subscribed, mcp, fake_llm, db):
    subscribed.status = "canceled"
    await db.commit()
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert "/subscribe" in error_text(result)
    assert fake_llm.calls == []


async def test_reply_call_checks_generation_room_before_writing(ready, mcp, fake_llm, monkeypatch):
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", 0)
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert result["isError"] is True
    assert fake_llm.calls == []


@pytest.mark.parametrize("failure", ["provider", "short", "humanizer", "long"])
async def test_failed_reply_call_uses_no_generation_and_retains_no_text(
    ready, mcp, fake_llm, db, failure, monkeypatch
):
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", 4)
    bad = _answer()
    bad["replies"] = bad["replies"][:4]
    if failure == "provider":
        fake_llm.replies = [LLMError("private original post text from provider")]
    elif failure == "short":
        fake_llm.replies = [bad]
    elif failure == "humanizer":
        fake_llm.replies = [_answer(), LLMError("private humanizer text")]
    else:
        fake_llm.replies = [_answer(["x" * 281] * 5)]

    result = await mcp.call_tool("write_replies", **CONTEXT)

    assert result["isError"] is True
    usage = (await mcp.call_tool("get_usage"))["structuredContent"]
    assert usage["allowance"]["generations"]["used"] == 0
    calls = (await db.scalars(select(ReplyCall))).all()
    assert len(calls) == 1
    assert calls[0].succeeded is False
    assert calls[0].error == "Writing replies failed."
    assert len(calls[0].model_calls) == (2 if failure == "humanizer" else 1)
    for value in CONTEXT.values():
        assert value not in str(calls[0].__dict__)
    fake_llm.replies = [_answer(), _answer()]
    retried = await mcp.call_tool("write_replies", **CONTEXT)
    assert retried["isError"] is False, retried


async def test_reply_success_records_usage_but_neither_context_nor_text(ready, mcp, fake_llm, db):
    fake_llm.replies = [_answer(), _answer()]
    assert (await mcp.call_tool("write_replies", **CONTEXT))["isError"] is False
    [call] = (await db.scalars(select(ReplyCall))).all()
    assert call.succeeded is True
    assert len(call.model_calls) == 2
    for model_call in call.model_calls:
        assert set(model_call) == {"model", "usage"}
        assert model_call["usage"]["total_tokens"] == 120
    persisted = str(call.__dict__)
    assert all(value not in persisted for value in CONTEXT.values())
    assert "A useful reply" not in persisted


async def test_reply_calls_share_the_hourly_attempt_limit(ready, mcp, fake_llm, monkeypatch):
    monkeypatch.setattr("pumpkit.posts.version_writing.VERSION_ATTEMPTS_PER_WINDOW", 1)
    fake_llm.replies = [LLMError("provider unavailable")]
    assert (await mcp.call_tool("write_replies", **CONTEXT))["isError"] is True
    fake_llm.calls.clear()
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert result["isError"] is True
    assert result["structuredContent"]["retry_at"] == "2026-10-10T13:00:30Z"
    assert fake_llm.calls == []


async def test_reply_success_spends_a_top_up_after_the_allowance(
    ready, mcp, fake_llm, monkeypatch, user, db, client, fake_billing, fixed_clock
):
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", 4)
    monkeypatch.setattr(settings, "BILLING_TOP_UP_KEY", "pumpkit_top_up")
    user.stripe_customer_id = "cus_1"
    await db.commit()
    await _buy_top_up(client, fake_billing, "cs_reply_tool", fixed_clock())
    for _ in range(5):
        fake_llm.replies = [_answer(), _answer()]
        assert (await mcp.call_tool("write_replies", **CONTEXT))["isError"] is False
    usage = (await mcp.call_tool("get_usage"))["structuredContent"]["allowance"]
    assert usage["generations"] == {"limit": 4, "used": 4, "left": 0}
    assert usage["top_ups"][0]["generations_left"] == 1


async def test_an_in_flight_reply_holds_room_for_replies_and_posts(
    ready, mcp, fake_llm, monkeypatch
):
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", 1)
    planned = (await mcp.call_tool("plan_posts", brief="Ship smaller editors"))["structuredContent"]
    fake_llm.calls.clear()
    held = asyncio.Event()
    fake_llm.held[ReplySet] = held
    fake_llm.replies = [_answer(), _answer()]
    first = asyncio.create_task(mcp.call_tool("write_replies", **CONTEXT))
    try:
        async with asyncio.timeout(3):
            while not fake_llm.calls:
                await asyncio.sleep(0.01)
        usage = (await mcp.call_tool("get_usage"))["structuredContent"]
        assert usage["allowance"]["generations"]["used"] == 0
        second = await mcp.call_tool("write_replies", **CONTEXT)
        assert second["isError"] is True
        post = await mcp.call_tool(
            "write_posts", brief_id=planned["brief_id"], idea_ids=[planned["single_post"]["id"]]
        )
        assert post["isError"] is True
        assert len(fake_llm.calls) == 1
    finally:
        held.set()
        result = await first
    assert result["isError"] is False, result


async def test_an_abandoned_reply_reservation_expires(
    ready, mcp, fake_llm, monkeypatch, db, user, fixed_clock
):
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", 1)
    db.add(
        ReplyCall(
            user_id=user.id,
            called_at=fixed_clock() - timedelta(minutes=16),
            succeeded=None,
            model_calls=[],
        )
    )
    await db.commit()
    fake_llm.replies = [_answer(), _answer()]
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert result["isError"] is False, result


async def test_a_reply_that_outlives_its_reservation_uses_no_generation(
    ready, mcp, fake_llm, fixed_clock
):
    def late(_):
        fixed_clock.advance(timedelta(minutes=16))
        return _answer()

    fake_llm.standing[ReplySet] = late
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert result["isError"] is True
    usage = (await mcp.call_tool("get_usage"))["structuredContent"]
    assert usage["allowance"]["generations"]["used"] == 0


async def test_reply_models_use_the_configured_reply_and_humanizing_models(
    ready, mcp, fake_llm, monkeypatch
):
    monkeypatch.setattr(settings, "LLM_REPLYING_MODEL", "reply-model")
    monkeypatch.setattr(settings, "LLM_HUMANIZING_MODEL", "humanizer-model")
    fake_llm.replies = [_answer(), _answer()]
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert result["isError"] is False
    assert [call.model for call in fake_llm.calls] == ["reply-model", "humanizer-model"]


async def test_unset_reply_model_uses_its_own_default(ready, mcp, fake_llm, monkeypatch):
    monkeypatch.delenv("LLM_REPLYING_MODEL", raising=False)
    configured = Settings()  # pyright: ignore[reportCallIssue]
    monkeypatch.setattr(settings, "LLM_REPLYING_MODEL", configured.LLM_REPLYING_MODEL)
    monkeypatch.setattr(settings, "LLM_SKETCHING_MODEL", "my-sketch-model")
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", None)
    fake_llm.replies = [_answer(), _answer()]
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert result["structuredContent"]["generations_left"] is None
    assert fake_llm.calls[0].model == "openai/gpt-6.1-terra"


async def test_every_reply_is_scrubbed_before_and_after_the_humanizer(ready, mcp, fake_llm):
    fake_llm.replies = [
        _answer([f"“Sketch {i}”…" for i in range(5)]),
        _answer([f"“Final {i}”…" for i in range(5)]),
    ]
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert result["isError"] is False
    humanizer_input = json.loads(fake_llm.calls[1].messages[1]["content"])
    assert [reply["text"] for reply in humanizer_input] == [f'"Sketch {i}"...' for i in range(5)]
    assert [reply["text"] for reply in result["structuredContent"]["replies"]] == [
        f'"Final {i}"...' for i in range(5)
    ]


async def test_reply_character_limit_follows_the_x_account(
    ready, mcp, fake_llm, fake_x_publisher, connect_x
):
    fake_x_publisher.account = XAccount(user_id="1001", handle="ada", subscription_type="Premium")
    await connect_x()
    fake_llm.replies = [_answer(["a" * 300] * 5), _answer(["a" * 300] * 5)]
    result = await mcp.call_tool("write_replies", **CONTEXT)
    assert result["isError"] is False, result
    assert "25000" in str(fake_llm.calls[0].messages)


async def test_in_flight_reply_already_counts_toward_the_hourly_limit(
    ready, mcp, fake_llm, monkeypatch
):
    monkeypatch.setattr("pumpkit.posts.version_writing.VERSION_ATTEMPTS_PER_WINDOW", 1)
    fake_llm.replies = [_answer(), _answer()]
    held = asyncio.Event()
    fake_llm.held[ReplySet] = held
    first = asyncio.create_task(mcp.call_tool("write_replies", **CONTEXT))
    try:
        async with asyncio.timeout(3):
            while not fake_llm.calls:
                await asyncio.sleep(0.01)
        result = await mcp.call_tool("write_replies", **CONTEXT)
        assert result["isError"] is True
        assert "retry_at" in result["structuredContent"]
    finally:
        held.set()
        await first
