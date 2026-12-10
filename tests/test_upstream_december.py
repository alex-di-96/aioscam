"""MAX contracts re-checked on 2026-12-07 (dev.max.ru, api-schema 0.0.34, Go SDK v3); all requests mocked."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from aioscam import Bot, Dispatcher, Router
from aioscam.client.client import AioScamClient
from aioscam.client.response import Response
from aioscam.enums import HttpMethod
from aioscam.exceptions import ApiError, ForbiddenError, NotFoundError
from aioscam.types import Subscription, Update
from tests.test_review_regressions import session_with_statuses


@pytest.fixture
def bot():
    client = MagicMock()
    client.request = AsyncMock(return_value=Response(ok=True, result={"success": True}))
    return Bot(token="dummy", client=client, auto_brand=False, auto_telemetry=False)


# ── November 2026: HTTP 200 + {"success": false, "code": ...} ─────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("code,expected", [
    ("not.found", NotFoundError),
    ("chat.denied", ForbiddenError),
])
async def test_http_200_refusal_is_typed_by_error_code(code, expected):
    client = AioScamClient(token="dummy", session=session_with_statuses(
        (200, {"success": False, "code": code, "message": "text may change"}),
    ))
    with pytest.raises(expected) as error:
        await client.request("/messages", method=HttpMethod.DELETE, params={"message_id": "mid.1"})
    assert error.value.code == code
    assert error.value.response["success"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"success": False, "code": "proto.payload", "message": "Bad payload"},
    {"success": False, "code": None, "message": "Refused"},
    {"success": False, "message": "Refused"},
    {"success": False, "code": ["not.found"], "message": "Malformed code"},
])
async def test_http_200_refusal_with_other_or_missing_code_stays_generic(payload):
    client = AioScamClient(token="dummy", session=session_with_statuses((200, payload)))
    with pytest.raises(ApiError) as error:
        await client.request("/subscriptions")
    assert type(error.value) is ApiError
    assert error.value.code == payload.get("code")


@pytest.mark.asyncio
async def test_http_status_wins_over_error_code_outside_2xx():
    client = AioScamClient(token="dummy", session=session_with_statuses(
        (403, {"code": "not.found", "message": "Denied"}),
    ))
    with pytest.raises(ForbiddenError):
        await client.request("/chats/1")


@pytest.mark.asyncio
async def test_add_chat_members_refusal_keeps_failed_users():
    refusal = {
        "success": False, "code": "add.participant.privacy", "message": "Privacy",
        "failed_user_ids": [10],
        "failed_user_details": [{"error_code": "add.participant.privacy", "user_ids": [10]}],
    }
    client = AioScamClient(token="dummy", session=session_with_statuses((200, refusal)))
    bot = Bot(token="dummy", client=client, auto_brand=False, auto_telemetry=False)
    with pytest.raises(ApiError) as error:
        await bot.add_chat_members(1, [10])
    assert error.value.code == "add.participant.privacy"
    assert error.value.response["failed_user_ids"] == [10]
    assert error.value.response["failed_user_details"][0]["user_ids"] == [10]


# ── November 2026: bot_added no longer carries "user" ─────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("is_channel,chat_type", [(False, "chat"), (True, "channel")])
async def test_bot_added_without_user_is_routed_and_answered_by_chat(bot, is_channel, chat_type):
    dispatcher, router, seen = Dispatcher(), Router(), []

    @router.bot_added()
    async def on_added(event):
        seen.append((event.chat_id, event.user_id, event.from_user, event.chat.chat_type))
        await event.answer("hello")

    dispatcher.include_router(router)
    await dispatcher.feed_update(
        bot, Update(update_type="bot_added", timestamp=1, chat_id=-77, is_channel=is_channel),
    )
    assert seen == [(-77, None, None, chat_type)]
    args, kwargs = bot.client.request.call_args
    assert args[0] == "/messages"
    assert kwargs["params"] == {"chat_id": -77}


# ── api-schema 0.0.34 / Go SDK v3 ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_get_messages_sends_before_and_after(bot):
    bot.client.request.return_value = Response(ok=True, result={"messages": []})
    await bot.get_messages(chat_id=10, count=5, before=2000, after=1000)
    bot.client.request.assert_called_with(
        "/messages", method=HttpMethod.GET,
        params={"count": 5, "chat_id": 10, "before": 2000, "after": 1000},
    )


@pytest.mark.asyncio
async def test_get_messages_keeps_documented_from_and_to(bot):
    bot.client.request.return_value = Response(ok=True, result={"messages": []})
    await bot.get_messages(chat_id=10, from_time=9000, to_time=1000)
    assert bot.client.request.call_args.kwargs["params"] == {"count": 100, "chat_id": 10, "from": 9000, "to": 1000}


@pytest.mark.asyncio
async def test_send_comment_link_preview_is_a_query_parameter(bot):
    await bot.send_comment("mid.post", "https://example.com", disable_link_preview=True)
    bot.client.request.assert_called_with(
        "/messages/mid.post/comments", method=HttpMethod.POST,
        body={"text": "https://example.com"}, params={"disable_link_preview": True},
    )


@pytest.mark.asyncio
async def test_send_comment_without_preview_flag_sends_no_query(bot):
    await bot.send_comment("mid.post", "Hello")
    assert "params" not in bot.client.request.call_args.kwargs


@pytest.mark.asyncio
async def test_subscriptions_are_objects_with_time_and_update_types(bot):
    raw = {"url": "https://bot.example/hook", "time": 1765000000000, "update_types": ["message_created"]}
    bot.client.request.return_value = Response(ok=True, result={"subscriptions": [raw]})
    subscriptions = await bot.get_subscriptions()
    assert subscriptions == [raw]
    parsed = Subscription(**subscriptions[0])
    assert parsed.time == 1765000000000
    assert parsed.update_types == ["message_created"]
