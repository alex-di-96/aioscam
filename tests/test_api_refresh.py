"""API contracts checked against dev.max.ru on 2026-09-06 (no live requests)."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from aioscam import Bot, Dispatcher, Router
from aioscam.client.request import RequestBuilder
from aioscam.enums import HttpMethod, UpdateType
from aioscam.exceptions import ApiError, RetryAfter
from aioscam.methods import SendCallback, SendMessage
from aioscam.registry import ChatRegistry
from aioscam.limiter import RateLimiter, RateLimitConfig
from aioscam.types.update import Update
from aioscam.webhook import AiohttpWebhookHandler
from tests.test_review_regressions import session_with_statuses
from aioscam.client.client import AioScamClient


@pytest.fixture
def bot():
    client = MagicMock()
    client.request = AsyncMock(return_value=MagicMock(ok=True, result={"success": True}))
    return Bot(token="dummy", client=client, auto_brand=False, auto_telemetry=False)


@pytest.mark.asyncio
async def test_commands_use_new_endpoint_and_clear(bot):
    for commands in ([{"name": "start", "description": "Start"}], []):
        await bot.set_my_commands(commands)
        bot.client.request.assert_called_with(
            "/me/commands", method=HttpMethod.PATCH, body={"commands": commands},
        )


@pytest.mark.asyncio
async def test_message_lookup_path_and_message_list(bot):
    await bot.get_message("mid.42")
    bot.client.request.assert_called_with("/messages/mid.42", method=HttpMethod.GET)
    bot.client.request.return_value.result = {"messages": [{"body": {"mid": "mid.42"}}]}
    messages = await bot.get_messages(message_ids=["mid.42", "mid.43"], count=12, from_time=500, to_time=0)
    assert messages == [{"body": {"mid": "mid.42"}}]
    assert bot.client.request.call_args.kwargs["params"] == {
        "message_ids": "mid.42,mid.43", "count": 12, "from": 500, "to": 0,
    }
    await bot.get_messages(chat_id=10, limit=7)
    assert bot.client.request.call_args.kwargs["params"] == {"chat_id": 10, "count": 7}


@pytest.mark.asyncio
@pytest.mark.parametrize("kwargs", [{}, {"chat_id": 1, "offset": 5}, {"chat_id": 1, "count": 101}])
async def test_message_list_rejects_unsupported_parameters(bot, kwargs):
    with pytest.raises(ValueError):
        await bot.get_messages(**kwargs)
    bot.client.request.assert_not_called()


@pytest.mark.asyncio
async def test_edit_preserves_attachments_unless_explicitly_removed(bot):
    await bot.edit_message("m1", text="Changed")
    assert bot.client.request.call_args.kwargs["body"] == {"text": "Changed"}
    await bot.edit_message("m1", text="", attachments=[])
    assert bot.client.request.call_args.kwargs["body"] == {"text": "", "attachments": []}
    await bot.edit_message("m1", keyboard=None)
    assert bot.client.request.call_args.kwargs["body"] == {"attachments": []}


@pytest.mark.asyncio
async def test_edit_does_not_modify_callers_attachments(bot):
    attachments = [{"type": "image", "payload": {"token": "image-token"}}]
    await bot.edit_message("m1", attachments=attachments, keyboard={"buttons": []})
    assert len(attachments) == 1
    assert len(bot.client.request.call_args.kwargs["body"]["attachments"]) == 2


@pytest.mark.parametrize("method", [SendMessage(text="hello", disable_link_preview=False),
                                   SendCallback("cb1", message="hello", disable_link_preview=True)])
def test_link_preview_is_a_boolean_query_parameter(method):
    builder = RequestBuilder(method.path, method.http_method).set_params(method.params).set_body(method.body)
    request = builder.build()
    assert request["params"]["disable_link_preview"] in ("true", "false")
    assert "disable_link_preview" not in request["json"]


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"notify": False}, {"attachments": [{"type": "image"}]}])
async def test_send_message_routes_preview_through_both_paths(bot, extra):
    await bot.send_message(chat_id=1, text="hello", disable_link_preview=False, **extra)
    call = bot.client.request.call_args
    assert call.kwargs["params"]["disable_link_preview"] is False
    assert "disable_link_preview" not in call.kwargs["body"]


def test_callback_keyboard_is_message_attachment_and_preserves_input():
    message = {"text": "Updated", "attachments": [{"type": "image"}]}
    keyboard = {"buttons": [[{"type": "callback", "text": "Vote", "payload": "v"}]]}
    body = SendCallback("cb", message=message, keyboard=keyboard, notification="Done").body
    assert "keyboard" not in body
    assert body["message"]["attachments"][1] == {"type": "inline_keyboard", "payload": keyboard}
    assert body["notification"] == "Done"
    assert len(message["attachments"]) == 1
    assert SendCallback("cb", keyboard=keyboard).body["message"]["attachments"]


@pytest.mark.asyncio
async def test_comment_crud_matches_official_paths(bot):
    await bot.send_comment("mid.post", "Hello", format="html", reply_to_mid="mid.parent-comment")
    bot.client.request.assert_called_with(
        "/messages/mid.post/comments", method=HttpMethod.POST,
        body={"text": "Hello", "format": "html", "link": {"type": "reply", "mid": "mid.parent-comment"}},
    )
    await bot.edit_comment("mid.post", "mid.comment", "Edited")
    bot.client.request.assert_called_with(
        "/messages/mid.post/comments", method=HttpMethod.PUT,
        params={"comment_id": "mid.comment"}, body={"text": "Edited"},
    )
    assert await bot.delete_comment("mid.post", "mid.comment") is True
    bot.client.request.assert_called_with(
        "/messages/mid.post/comments", method=HttpMethod.DELETE, params={"comment_id": "mid.comment"},
    )
    await bot.get_comment("mid.post", "mid.comment")
    bot.client.request.assert_called_with("/messages/mid.post/comments/mid.comment", method=HttpMethod.GET)
    bot.client.request.return_value.result = {"messages": [{"body": {"mid": "mid.comment"}}]}
    assert len(await bot.get_comments("mid.post", comment_ids=["a", "b"], before=20, after=0, count=5)) == 1
    assert bot.client.request.call_args.kwargs["params"] == {
        "comment_ids": "a,b", "before": 20, "after": 0, "count": 5,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["comment_created", "comment_edited"])
async def test_comment_events_reach_router_with_post_context(bot, kind):
    assert UpdateType(kind).value == kind
    dp = Dispatcher()
    router = Router()
    seen = []

    @getattr(router, kind)()
    async def comment_handler(event, state):
        await state.set_state("comment_seen")
        seen.append((event.message.recipient.post_id, event.text, event.chat_id))

    dp.include_router(router)
    await dp.feed_update(bot, Update(update_type=kind, message={
        "recipient": {"chat_id": -10, "chat_type": "channel", "post_id": "mid.post"},
        "body": {"mid": "mid.comment", "text": "Comment"},
    }))
    assert seen == [("mid.post", "Comment", -10)]
    assert await dp.storage.get_state(-10, None) == "comment_seen"


@pytest.mark.asyncio
async def test_comment_removed_has_ids_without_message(bot):
    registry = ChatRegistry(":memory:")
    dp = Dispatcher(registry=registry)
    seen = []

    @dp.comment_removed()
    async def removed(event, state):
        assert event.message is None
        assert event.chat.chat_type == "channel"
        await state.set_state("removed")
        seen.append((event.event.message_id, event.event.post_id, event.chat_id, event.user_id))

    try:
        await dp.feed_update(bot, Update(update_type="comment_removed", message_id="mid.comment",
                                         post_id="mid.post", chat_id=-10, user_id=7))
        assert seen == [("mid.comment", "mid.post", -10, 7)]
        assert await dp.storage.get_state(-10, 7) == "removed"
        assert (await registry.get(-10))["type"] == "channel"
    finally:
        await registry.close()


@pytest.mark.asyncio
async def test_webhook_validates_current_header_before_ingestion(bot):
    registry = ChatRegistry(":memory:")
    dp = Dispatcher(registry=registry)
    handler = AiohttpWebhookHandler(bot, dp, secret_token="correct-secret")
    request = MagicMock()
    request.json = AsyncMock(return_value={"update_type": "bot_added", "chat_id": -1, "is_channel": True})
    try:
        for headers in ({}, {"X-Max-Secret-Token": "correct-secret"}, {"X-Max-Bot-Api-Secret": "wrong"}):
            request.headers = headers
            assert (await handler.handle(request)).status == 401
        request.json.assert_not_called()
        request.headers = {"X-Max-Bot-Api-Secret": "correct-secret"}
        assert (await handler.handle(request)).status == 200
        assert (await registry.get(-1))["type"] == "channel"
        await registry.apply_update(Update(update_type="chat_title_changed", chat_id=-1, title="Renamed"))
        assert (await registry.get(-1))["type"] == "channel"
    finally:
        await registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["message_created", "comment_created"])
async def test_webhook_handler_failure_is_not_acknowledged(bot, kind, caplog):
    dp = Dispatcher()

    @getattr(dp, kind)()
    async def broken_handler(event):
        raise RuntimeError("internal handler failure")

    request = MagicMock()
    request.json = AsyncMock(return_value={"update_type": kind, "message": {
        "recipient": {"chat_id": 10}, "body": {"text": "Hello"},
    }})
    response = await AiohttpWebhookHandler(bot, dp).handle(request)
    assert response.status == 500
    assert "internal handler failure" not in response.text
    assert "Error processing update" in caplog.text
    assert "No handler" not in caplog.text


@pytest.mark.asyncio
async def test_registry_sync_does_not_call_removed_listing(bot):
    registry = ChatRegistry(":memory:")
    try:
        await registry.sync(bot)
        bot.client.request.assert_not_called()
    finally:
        await registry.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("request_method", ["request", "request_form"])
async def test_http_200_unsuccessful_result_raises_api_error(request_method):
    client = AioScamClient(token="dummy", session=session_with_statuses(
        (200, {"success": False, "message": "operation refused"}),
    ))
    with pytest.raises(ApiError, match="operation refused") as error:
        await getattr(client, request_method)("/subscriptions")
    assert error.value.response["success"] is False


def test_retry_after_header_and_error_payload_preserved():
    from aioscam.client.response import Response
    client = AioScamClient(token="dummy")
    with pytest.raises(RetryAfter) as error:
        client._handle_error(Response(ok=False, status_code=429, headers={"Retry-After": "90"},
                                     result={"code": "too.many.requests", "message": "Slow down"}, error="HTTP 429"))
    assert error.value.retry_after == 90
    assert error.value.code == "too.many.requests"


@pytest.mark.asyncio
async def test_server_retry_delay_is_not_capped_by_client_backoff(monkeypatch):
    sleep = AsyncMock()
    monkeypatch.setattr("aioscam.limiter.limiter.asyncio.sleep", sleep)
    limiter = RateLimiter(RateLimitConfig(backoff_max=1, max_retries=1))
    request = AsyncMock(side_effect=[RetryAfter("Slow down", retry_after=90), "ok"])
    assert await limiter.execute(request) == "ok"
    sleep.assert_awaited_once_with(90)


@pytest.mark.parametrize("delay", ["NaN", "inf", "not-a-number"])
def test_invalid_retry_delay_has_finite_fallback(delay):
    from aioscam.client.response import Response
    client = AioScamClient(token="dummy")
    with pytest.raises(RetryAfter) as error:
        client._handle_error(Response(ok=False, status_code=429, result={"retry_after": delay}))
    assert error.value.retry_after == 1
