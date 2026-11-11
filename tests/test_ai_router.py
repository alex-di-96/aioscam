from unittest.mock import AsyncMock, MagicMock

import pytest

from aioscam import Bot, Dispatcher, Router
from aioscam.ai import AIRequestError, ChatAssistant, ConversationKey, create_ai_router
from aioscam.types import Update


def setup_router(allowed_user_ids=(7,)):
    transport = MagicMock()
    transport.request = AsyncMock(return_value=MagicMock(result={}))
    bot = Bot(token="offline", client=transport, auto_brand=False, auto_telemetry=False)
    provider = AsyncMock()
    provider.complete.return_value = "answer"
    assistant = ChatAssistant(provider)
    dp = Dispatcher()
    dp.include_router(create_ai_router(assistant, bot_id=9, allowed_user_ids=allowed_user_ids))
    return dp, bot, assistant, transport


def message(text, user_id=7, chat_id=11):
    return Update(
        update_type="message_created",
        timestamp=1,
        message={
            "sender": {"user_id": user_id, "first_name": "test", "is_bot": False},
            "recipient": {"chat_id": chat_id, "chat_type": "dialog"},
            "body": {"text": text},
        },
    )


async def test_commands_preserve_conversation_and_reset_without_provider_call():
    dp, bot, ai, transport = setup_router()
    await dp.feed_update(bot, message("/ai hello"))
    assert ai.history(ConversationKey(9, 11, 7))[-1]["content"] == "answer"
    assert transport.request.call_args.kwargs["body"]["text"] == "answer"
    await dp.feed_update(bot, message("/ai_reset"))
    assert ai.history(ConversationKey(9, 11, 7)) == []
    ai.client.complete.assert_awaited_once()


async def test_ai_help_contains_real_clickable_test_and_reset_buttons():
    dp, bot, ai, transport = setup_router()
    await dp.feed_update(bot, message("/ai"))
    body = transport.request.call_args.kwargs["body"]
    buttons = body["attachments"][0]["payload"]["buttons"]
    assert {b["payload"] for row in buttons for b in row} == {"ai:test", "ai:context", "ai:reset"}
    assert "14" in body["text"]
    ai.client.complete.assert_not_awaited()


async def test_callback_is_acknowledged_before_generation_and_uses_clicking_user():
    dp, bot, ai, transport = setup_router()

    async def complete(messages):
        # Acknowledged first; the typing indicator may follow, generation is last.
        assert transport.request.call_args_list[0].args[0] == "/answers"
        return "7"

    ai.client.complete.side_effect = complete
    raw = message("button").model_dump(by_alias=True)
    raw["update_type"] = "message_callback"
    raw["message"]["sender"]["user_id"] = 9  # The bot sent the original message.
    raw["callback"] = {"callback_id": "cb", "payload": "ai:test", "user": {"user_id": 7}}
    await dp.feed_update(bot, Update(**raw))
    assert ai.history(ConversationKey(9, 11, 7))[-1]["content"] == "7"
    assert ai.history(ConversationKey(9, 11, 9)) == []
    assert transport.request.call_args.kwargs["body"]["text"] == "7"


async def test_unauthorized_user_and_unrelated_messages_never_reach_gateway():
    dp, bot, ai, transport = setup_router()
    await dp.feed_update(bot, message("/ai private", user_id=99))
    await dp.feed_update(bot, message("ordinary chat"))
    ai.client.complete.assert_not_awaited()
    assert transport.request.await_count == 1


async def test_ai_router_wins_before_existing_catchall_even_if_result_is_none():
    dp, bot, ai, transport = setup_router()
    fallback = Router("fallback")

    @fallback.message_created()
    async def catchall(event):
        pytest.fail("AI commands must not fall through into the WebApp router")

    dp.include_router(fallback)
    await dp.feed_update(bot, message("/ai hello"))
    ai.client.complete.assert_awaited_once()


async def test_generated_text_is_plain_and_split_even_with_bot_default_markdown():
    dp, bot, ai, transport = setup_router()
    ai.client.complete.return_value = "<b>untrusted</b> *" + "x" * 8000
    await dp.feed_update(bot, message("/ai hello"))
    # Only the messages: the typing indicator is a separate request.
    bodies = [c.kwargs["body"] for c in transport.request.call_args_list if c.args[0] == "/messages"]
    assert len(bodies) == 3
    assert all(len(body["text"]) <= 4000 and "format" not in body for body in bodies)
    assert "".join(b["text"] for b in bodies) == ai.client.complete.return_value


async def test_provider_failure_returns_safe_text_and_keeps_history():
    dp, bot, ai, transport = setup_router()
    ai.client.complete.side_effect = AIRequestError("provider private details")
    await dp.feed_update(bot, message("/ai hello"))
    assert ai.history(ConversationKey(9, 11, 7)) == []
    assert "private" not in transport.request.call_args.kwargs["body"]["text"]


async def test_incomplete_ai_message_has_no_outbound_request():
    dp, bot, ai, transport = setup_router()
    await dp.feed_update(bot, Update(update_type="message_created", message={"body": {"text": "/ai hello"}}))
    ai.client.complete.assert_not_awaited()
    transport.request.assert_not_awaited()


async def test_open_access_keeps_different_users_histories_and_resets_separate():
    dp, bot, ai, transport = setup_router(allowed_user_ids=None)
    ai.client.complete.side_effect = ["first answer", "second answer"]
    await dp.feed_update(bot, message("/ai hello", user_id=99))
    await dp.feed_update(bot, message("/ai hello", user_id=100))
    assert ai.history(ConversationKey(9, 11, 99))[-1]["content"] == "first answer"
    assert ai.history(ConversationKey(9, 11, 100))[-1]["content"] == "second answer"
    await dp.feed_update(bot, message("/ai_reset", user_id=99))
    assert ai.history(ConversationKey(9, 11, 99)) == []
    assert ai.history(ConversationKey(9, 11, 100))[-1]["content"] == "second answer"
    assert ai.client.complete.await_count == 2


async def test_open_access_callback_uses_clicking_user_and_acknowledges():
    dp, bot, ai, transport = setup_router(allowed_user_ids=None)
    raw = message("button").model_dump(by_alias=True)
    raw["update_type"] = "message_callback"
    raw["callback"] = {"callback_id": "open-cb", "payload": "ai:test", "user": {"user_id": 100}}
    await dp.feed_update(bot, Update(**raw))
    assert ai.history(ConversationKey(9, 11, 100))[-1]["content"] == "answer"
    assert ai.history(ConversationKey(9, 11, 7)) == []
    assert transport.request.call_args_list[0].args[0] == "/answers"


async def test_open_access_still_ignores_events_without_user_identity():
    dp, bot, ai, transport = setup_router(allowed_user_ids=None)
    raw = message("/ai hello").model_dump(by_alias=True)
    raw["message"]["sender"] = None
    await dp.feed_update(bot, Update(**raw))
    ai.client.complete.assert_not_awaited()


async def test_explicit_empty_allowlist_does_not_silently_open_access():
    dp, bot, ai, transport = setup_router(allowed_user_ids=())
    await dp.feed_update(bot, message("/ai hello"))
    ai.client.complete.assert_not_awaited()
    assert "ограничен" in transport.request.call_args.kwargs["body"]["text"]
