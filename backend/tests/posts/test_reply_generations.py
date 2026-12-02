from datetime import datetime, timezone

from pumpkit.core.config import settings
from pumpkit.posts import service, version_writing
from pumpkit.posts.models import ReplyCall
from tests.posts.test_generations_top_ups import _buy_top_up


async def test_usage_counts_only_succeeded_reply_calls_in_the_period(
    db, user, subscribed, fixed_clock, mcp, monkeypatch
):
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", 4)
    for succeeded, month in [(True, 10), (False, 10), (True, 9)]:
        db.add(
            ReplyCall(
                user_id=user.id,
                succeeded=succeeded,
                called_at=datetime(2026, month, 2, tzinfo=timezone.utc),
                model_calls=[],
            )
        )
    await db.commit()

    result = await mcp.call_tool("get_usage")

    assert result["isError"] is False
    assert result["structuredContent"]["allowance"]["generations"] == {
        "limit": 4,
        "used": 1,
        "left": 3,
    }


async def test_reply_success_spends_a_top_up_only_after_the_allowance(
    db, user, subscribed, fixed_clock, mcp, monkeypatch, client, fake_billing
):
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", 2)
    monkeypatch.setattr(settings, "BILLING_TOP_UP_KEY", "pumpkit_top_up")
    user.stripe_customer_id = "cus_1"
    await db.commit()
    await _buy_top_up(client, fake_billing, "cs_replies", fixed_clock())

    for _ in range(3):
        call = await service.record_reply_call(
            db, user_id=user.id, succeeded=True, now=fixed_clock(), model_calls=[]
        )
        await version_writing.charge_reply_generation(
            db, user_id=user.id, reply_call=call, now=fixed_clock()
        )
        await db.commit()

    result = await mcp.call_tool("get_usage")
    allowance = result["structuredContent"]["allowance"]
    assert allowance["generations"] == {"limit": 2, "used": 2, "left": 0}
    assert allowance["top_ups"][0]["generations_left"] == 0


async def test_reply_calls_share_the_write_posts_hourly_limit(
    db, user, subscribed, fixed_clock, mcp, fake_llm
):
    assert (await mcp.call_tool("set_positioning", text="I build small products."))[
        "isError"
    ] is False
    planned = (await mcp.call_tool("plan_posts", brief="Ship small things"))["structuredContent"]
    for number in range(30):
        await service.record_reply_call(
            db, user_id=user.id, succeeded=number % 2 == 0, now=fixed_clock(), model_calls=[]
        )
    await db.commit()
    fake_llm.calls.clear()

    result = await mcp.call_tool(
        "write_posts", brief_id=planned["brief_id"], idea_ids=[planned["single_post"]["id"]]
    )

    assert result["isError"] is True
    assert result["structuredContent"]["retry_at"] == "2026-10-10T13:00:30Z"
    assert fake_llm.calls == []


async def test_settling_a_reply_call_again_keeps_its_single_top_up_charge(
    db, user, subscribed, fixed_clock, mcp, monkeypatch, client, fake_billing
):
    monkeypatch.setattr(settings, "GENERATIONS_MONTHLY_CAP", 4)
    monkeypatch.setattr(settings, "BILLING_TOP_UP_KEY", "pumpkit_top_up")
    user.stripe_customer_id = "cus_1"
    await db.commit()
    await _buy_top_up(client, fake_billing, "cs_replies", fixed_clock())
    last = None
    for _ in range(5):
        last = await service.record_reply_call(
            db, user_id=user.id, succeeded=True, now=fixed_clock(), model_calls=[]
        )
        await version_writing.charge_reply_generation(
            db, user_id=user.id, reply_call=last, now=fixed_clock()
        )
        await db.commit()
    await service.record_reply_call(
        db, user_id=user.id, succeeded=True, now=fixed_clock(), model_calls=[]
    )
    await db.commit()
    assert last is not None
    await version_writing.charge_reply_generation(
        db, user_id=user.id, reply_call=last, now=fixed_clock()
    )
    await db.commit()

    allowance = (await mcp.call_tool("get_usage"))["structuredContent"]["allowance"]
    assert allowance["generations"]["used"] == 5
    assert allowance["top_ups"][0]["generations_left"] == 1
