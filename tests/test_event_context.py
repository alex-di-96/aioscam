"""
Unit tests for EventContext — all properties and helper methods.
"""

import pytest
from unittest.mock import AsyncMock, MagicMock
from aioscam import Bot, Dispatcher, Router
from aioscam.client.response import Response
from aioscam.dispatcher.event import EventContext
from aioscam.types import Update
from aioscam.types.user import User
from aioscam.types.chat import Chat, ChatType as ChatTypeEnum
from aioscam.types.message import Message, MessageBody, Recipient


def _make_bot():
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value={"id": 99})
    bot.edit_message = AsyncMock(return_value={"id": 99})
    return bot


def _make_message_event(text="hello", chat_id=100, user_id=200):
    sender = User(user_id=user_id, first_name="Test", is_bot=False)
    recipient = Recipient(chat_id=chat_id, chat_type="dialog", user_id=user_id)
    body = MessageBody(mid="mid.abc", seq=1, text=text)
    msg = Message(recipient=recipient, sender=sender, body=body, timestamp=1234567890)

    class FakeEvent:
        def __init__(self):
            self.message = msg
            self.timestamp = 1234567890
            self.user_locale = "ru"

    return EventContext(FakeEvent(), _make_bot())


def _make_callback_event(cb_data="action:ok", chat_id=100, user_id=200, callback_id="cb_1"):
    class FakeCallback:
        def __init__(self):
            self.callback_id = callback_id
            self.data = cb_data
            self.user = User(user_id=user_id, first_name="Clicker", is_bot=False)

    recipient = Recipient(chat_id=chat_id, chat_type="dialog", user_id=user_id)
    body = MessageBody(mid="mid.xyz", seq=2, text="button message")
    sender = User(user_id=999, first_name="Bot", is_bot=True)
    msg = Message(recipient=recipient, sender=sender, body=body, timestamp=1234567890)

    class FakeCallbackEvent:
        def __init__(self):
            self.callback = FakeCallback()
            self.message = msg
            self.timestamp = 1234567890
            self.user_locale = "en"

    return EventContext(FakeCallbackEvent(), _make_bot())


class TestEventContextText:
    def test_text_from_message_body(self):
        ctx = _make_message_event(text="hello world")
        assert ctx.text == "hello world"

    def test_text_none_for_callback(self):
        ctx = _make_callback_event()
        # callback event has message body with text
        assert ctx.text is not None  # "button message"

    def test_text_none_when_no_message(self):
        class EmptyEvent:
            pass
        ctx = EventContext(EmptyEvent(), _make_bot())
        assert ctx.text is None


class TestEventContextChatId:
    def test_chat_id_from_recipient(self):
        ctx = _make_message_event(chat_id=555)
        assert ctx.chat_id == 555

    def test_chat_id_from_callback_message(self):
        ctx = _make_callback_event(chat_id=777)
        assert ctx.chat_id == 777

    def test_chat_id_none_when_no_chat(self):
        class EmptyEvent:
            pass
        ctx = EventContext(EmptyEvent(), _make_bot())
        assert ctx.chat_id is None

    def test_chat_id_fallback_to_event_attribute(self):
        class EventWithChatId:
            chat_id = 888

        ctx = EventContext(EventWithChatId(), _make_bot())
        assert ctx.chat_id == 888


class TestEventContextUserId:
    def test_user_id_from_message_sender(self):
        ctx = _make_message_event(user_id=123)
        assert ctx.user_id == 123

    def test_user_id_from_callback_user(self):
        ctx = _make_callback_event(user_id=456)
        assert ctx.user_id == 456  # callback.user, not sender

    def test_user_id_not_from_bot_sender_in_callback(self):
        # Bot's user_id is 999 in our FakeCallbackEvent, clicker is 456
        ctx = _make_callback_event(user_id=456)
        assert ctx.user_id == 456
        assert ctx.user_id != 999

    def test_user_id_fallback_to_event_attribute(self):
        class EventWithUserId:
            user_id = 321

        ctx = EventContext(EventWithUserId(), _make_bot())
        assert ctx.user_id == 321


class TestEventContextFromUser:
    def test_from_user_for_message(self):
        ctx = _make_message_event(user_id=111)
        user = ctx.from_user
        assert user is not None
        assert user.id == 111

    def test_from_user_is_callback_user(self):
        ctx = _make_callback_event(user_id=222)
        user = ctx.from_user
        assert user is not None
        assert user.id == 222

    def test_from_user_of_a_button_press_is_a_user_object(self):
        update = Update(update_type="message_callback", timestamp=1, callback={
            "callback_id": "cb", "payload": "go",
            "user": {"user_id": 7, "first_name": "Anna", "last_name": "K"},
        })
        user = EventContext(update, None).from_user
        assert isinstance(user, User)
        assert (user.id, user.first_name, user.full_name) == (7, "Anna", "Anna K")
        # The update itself keeps the callback exactly as MAX sent it.
        assert update.callback["user"] == {"user_id": 7, "first_name": "Anna", "last_name": "K"}

    @pytest.mark.parametrize("user", [{"user_id": "not-a-number"}, "oops", 5, ["x"]])
    def test_button_press_with_a_malformed_user_is_rejected_when_parsed(self, user):
        with pytest.raises(ValueError):
            Update(update_type="message_callback", timestamp=1, callback={
                "callback_id": "cb", "payload": "go", "user": user,
            })

    def test_button_press_without_a_user_is_still_parsed(self):
        for callback in ({"callback_id": "cb", "payload": "go"}, {"callback_id": "cb", "user": None}):
            update = Update(update_type="message_callback", timestamp=1, callback=callback)
            assert EventContext(update, None).user_id is None


class TestEventContextCallbackProperties:
    def test_callback_id(self):
        ctx = _make_callback_event(callback_id="my_cb")
        assert ctx.callback_id == "my_cb"

    def test_callback_id_none_for_message(self):
        ctx = _make_message_event()
        assert ctx.callback_id is None

    def test_callback_data(self):
        ctx = _make_callback_event(cb_data="action:yes")
        assert ctx.callback_data == "action:yes"

    def test_callback_data_none_for_message(self):
        ctx = _make_message_event()
        assert ctx.callback_data is None

    def test_callback_object(self):
        ctx = _make_callback_event()
        assert ctx.callback is not None


class TestEventContextLocale:
    def test_locale_from_event(self):
        ctx = _make_message_event()
        assert ctx.locale == "ru"

    def test_locale_from_callback_event(self):
        ctx = _make_callback_event()
        assert ctx.locale == "en"

    def test_locale_from_data_overrides_event(self):
        ctx = _make_message_event()
        ctx.data["locale"] = "de"
        assert ctx.locale == "de"


class TestEventContextPayload:
    def test_payload_none_for_regular_message(self):
        ctx = _make_message_event()
        assert ctx.payload is None

    def test_payload_from_bot_started(self):
        class BotStartedEvent:
            payload = "ref_12345"

        ctx = EventContext(BotStartedEvent(), _make_bot())
        assert ctx.payload == "ref_12345"


class TestEventContextAnswer:
    @pytest.mark.asyncio
    async def test_answer_calls_send_message(self):
        ctx = _make_message_event(chat_id=100, user_id=200)
        await ctx.answer("reply text")
        ctx.bot.send_message.assert_called_once()
        call_kwargs = ctx.bot.send_message.call_args[1]
        assert call_kwargs["text"] == "reply text"
        assert call_kwargs["chat_id"] == 100

    @pytest.mark.asyncio
    async def test_answer_raises_when_no_ids(self):
        class EmptyEvent:
            pass
        ctx = EventContext(EmptyEvent(), _make_bot())
        with pytest.raises((ValueError, Exception)):
            await ctx.answer("text")

    @pytest.mark.asyncio
    async def test_hide_keyboard_calls_edit_message(self):
        ctx = _make_message_event()
        await ctx.hide_keyboard()
        ctx.bot.edit_message.assert_called_once()


# ── Real update shapes, checked down to the request that leaves the bot ──────

USER = {"user_id": 7, "first_name": "Anna", "last_name": "K", "is_bot": False}
BOT_USER = {"user_id": 9, "first_name": "Bot", "is_bot": True}


def _wire_bot():
    """A real Bot whose transport records requests instead of sending them."""
    client = MagicMock()
    client.request = AsyncMock(return_value=Response(ok=True, result={"message": {"body": {"mid": "sent"}}}))
    return Bot(token="dummy", client=client, auto_brand=False, auto_telemetry=False)


def _requests(bot):
    """(HTTP method, path, query, body) of every request the bot made."""
    return [
        (call.kwargs["method"].value, call.args[0], call.kwargs.get("params"), call.kwargs.get("body"))
        for call in bot.client.request.call_args_list
    ]


def _message(text="hi", chat_id=5, chat_type="dialog", sender=USER, mid="mid.1", **body):
    message = {"recipient": {"chat_id": chat_id, "chat_type": chat_type}, "body": {"mid": mid, "text": text, **body}}
    if sender is not None:
        message["sender"] = sender
    return message


def _callback(payload="go", message=True, **callback):
    raw = {"update_type": "message_callback", "timestamp": 1,
           "callback": {"callback_id": "cb-1", "user": USER, **callback}}
    if payload is not None:
        raw["callback"]["payload"] = payload
    if message:
        raw["message"] = _message("menu", sender=BOT_USER, mid="mid.kb")
    return Update(**raw)


BOT_ADDED = {"update_type": "bot_added", "timestamp": 1, "chat_id": -500, "is_channel": False}


class TestBotAddedWithoutUser:
    """MAX, November 2026: ``bot_added`` no longer carries the ``user`` object."""

    def test_no_actor_and_the_chat_of_the_event(self):
        ctx = EventContext(Update(**BOT_ADDED), _wire_bot())
        assert ctx.from_user is None and ctx.user_id is None
        assert ctx.chat_id == -500
        assert ctx.chat.chat_type == "chat"

    def test_channel_is_told_apart_from_a_group(self):
        ctx = EventContext(Update(**{**BOT_ADDED, "is_channel": True}), _wire_bot())
        assert ctx.chat_id == -500 and ctx.chat.chat_type == "channel"

    def test_no_message_no_callback_no_payload(self):
        ctx = EventContext(Update(**BOT_ADDED), _wire_bot())
        assert (ctx.text, ctx.mid, ctx.callback_id, ctx.callback_data, ctx.payload) == (None,) * 5

    async def test_answer_goes_to_the_chat_alone(self):
        bot = _wire_bot()
        await EventContext(Update(**BOT_ADDED), bot).answer("Спасибо, что добавили")
        assert _requests(bot) == [
            ("POST", "/messages", {"chat_id": -500}, {"text": "Спасибо, что добавили", "attachments": []}),
        ]

    async def test_reply_has_nothing_to_quote_and_is_a_plain_answer(self):
        bot = _wire_bot()
        await EventContext(Update(**BOT_ADDED), bot).reply("hello")
        ((_, _, params, body),) = _requests(bot)
        assert params == {"chat_id": -500} and "link" not in body

    async def test_answer_callback_is_a_no_op(self):
        bot = _wire_bot()
        assert await EventContext(Update(**BOT_ADDED), bot).answer_callback("ok") is None
        assert _requests(bot) == []

    async def test_handler_can_greet_the_chat_through_the_dispatcher(self):
        bot, dp, router = _wire_bot(), Dispatcher(), Router()
        seen = {}

        @router.bot_added()
        async def greet(event):
            seen.update(user_id=event.user_id, chat_id=event.chat_id)
            await event.answer("hello")

        dp.include_router(router)
        await dp.feed_update(bot, Update(**BOT_ADDED))
        assert seen == {"user_id": None, "chat_id": -500}
        assert [(method, path, params) for method, path, params, _ in _requests(bot)] == [
            ("POST", "/messages", {"chat_id": -500}),
        ]

    def test_a_server_that_still_sends_the_user_is_understood(self):
        ctx = EventContext(Update(**{**BOT_ADDED, "user": USER}), _wire_bot())
        assert ctx.user_id == 7 and ctx.chat_id == -500


class TestIdsOnEveryUpdateType:
    @pytest.mark.parametrize("raw,user_id,chat_id", [
        ({"update_type": "bot_removed", "chat_id": -5, "is_channel": False, "user": USER}, 7, -5),
        ({"update_type": "bot_started", "chat_id": 5, "user": USER, "payload": "ref"}, 7, 5),
        ({"update_type": "bot_stopped", "chat_id": 5, "user": USER}, 7, 5),
        ({"update_type": "user_added", "chat_id": -5, "user": USER, "inviter_id": 9}, 7, -5),
        ({"update_type": "user_removed", "chat_id": -5, "user": USER, "admin_id": 9}, 7, -5),
        ({"update_type": "chat_title_changed", "chat_id": -5, "user": USER, "title": "T"}, 7, -5),
        ({"update_type": "dialog_muted", "chat_id": 5, "user": USER, "muted_until": 1}, 7, 5),
        ({"update_type": "dialog_removed", "chat_id": 5, "user": USER}, 7, 5),
        ({"update_type": "message_removed", "chat_id": -5, "user_id": 7, "message_id": "mid.9"}, 7, -5),
        ({"update_type": "bot_admin_permissions_changed", "chat_id": -5, "user_id": 7, "bot_id": 9,
          "is_channel": True, "is_admin": True, "permissions": ["write"]}, 7, -5),
        ({"update_type": "message_created", "message": _message()}, 7, 5),
        ({"update_type": "message_edited", "message": _message(chat_id=-5, chat_type="chat")}, 7, -5),
        ({"update_type": "message_created", "message": _message(chat_id=-5, chat_type="channel", sender=None)},
         None, -5),
        ({"update_type": "comment_created", "chat_id": -5, "post_id": "p1",
          "message": _message(chat_id=-5, chat_type="channel")}, 7, -5),
        ({"update_type": "brand_new_event"}, None, None),
    ], ids=lambda value: value.get("update_type") if isinstance(value, dict) else None)
    def test_user_and_chat(self, raw, user_id, chat_id):
        ctx = EventContext(Update(timestamp=1, **raw), _wire_bot())
        assert (ctx.user_id, ctx.chat_id) == (user_id, chat_id)

    def test_dialog_message_is_attributed_to_its_sender_not_to_the_recipient(self):
        message = _message()
        message["recipient"]["user_id"] = 9  # the bot itself
        ctx = EventContext(Update(update_type="message_created", timestamp=1, message=message), _wire_bot())
        assert ctx.user_id == 7

    def test_callback_is_attributed_to_the_user_who_pressed(self):
        ctx = EventContext(_callback(), _wire_bot())
        assert (ctx.user_id, ctx.chat_id) == (7, 5)  # message.sender is the bot (9)

    def test_callback_without_its_message(self):
        ctx = EventContext(_callback(message=False), _wire_bot())
        assert (ctx.user_id, ctx.chat_id, ctx.mid, ctx.text) == (7, None, None, None)
        assert (ctx.callback_id, ctx.callback_data) == ("cb-1", "go")

    def test_deep_link_payload_and_locale_of_bot_started(self):
        ctx = EventContext(Update(update_type="bot_started", timestamp=1, chat_id=5, user=USER,
                                  payload="ref_42", user_locale="ru"), _wire_bot())
        assert (ctx.payload, ctx.locale, ctx.chat.chat_type) == ("ref_42", "ru", "dialog")


class TestCallbackDataForms:
    def test_payload_of_the_pressed_button(self):
        assert EventContext(_callback("order:42"), None).callback_data == "order:42"

    def test_button_without_a_payload(self):
        ctx = EventContext(_callback(None), None)
        assert ctx.callback_data is None and ctx.callback_id == "cb-1"

    def test_data_key_of_a_hand_built_callback(self):
        assert EventContext(_callback(None, data="legacy:1"), None).callback_data == "legacy:1"

    def test_payload_attribute_of_a_typed_callback(self):
        class TypedCallback:
            callback_id = "cb-typed"
            payload = "typed:1"

        class Event:
            callback = TypedCallback()

        ctx = EventContext(Event(), None)
        assert (ctx.callback_id, ctx.callback_data) == ("cb-typed", "typed:1")

    def test_message_event_has_no_callback(self):
        ctx = EventContext(Update(update_type="message_created", timestamp=1, message=_message()), None)
        assert (ctx.callback, ctx.callback_id, ctx.callback_data) == (None, None, None)


class TestRawDictShapes:
    """Events built by hand: an object whose message is a raw dict, or a plain dict."""

    @staticmethod
    def _event_with_dict_message(**extra):
        class Event:
            message = _message("raw text", chat_id=-5, chat_type="chat", mid="mid.raw")

        for name, value in extra.items():
            setattr(Event, name, value)
        return Event()

    def test_object_event_with_a_dict_message(self):
        ctx = EventContext(self._event_with_dict_message(), _wire_bot())
        assert (ctx.text, ctx.mid, ctx.user_id, ctx.chat_id) == ("raw text", "mid.raw", 7, -5)
        assert ctx.locale is None

    async def test_reply_to_a_dict_message(self):
        bot = _wire_bot()
        await EventContext(self._event_with_dict_message(), bot).reply("ok")
        ((_, _, params, body),) = _requests(bot)
        assert params["chat_id"] == -5 and body["link"] == {"mid": "mid.raw", "type": "reply"}

    async def test_hide_keyboard_of_a_dict_message(self):
        bot = _wire_bot()
        await EventContext(self._event_with_dict_message(), bot).hide_keyboard()
        ((method, path, params, body),) = _requests(bot)
        assert (method, path, params) == ("PUT", "/messages", {"message_id": "mid.raw"})
        assert body["text"] == "raw text"

    def test_dict_message_event(self):
        ctx = EventContext({"update_type": "message_created", "message": _message(chat_id=-5)}, None)
        assert (ctx.user_id, ctx.chat_id) == (7, -5)

    def test_dict_callback_event_is_attributed_to_the_user_who_pressed(self):
        ctx = EventContext({"update_type": "message_callback", "callback": {"callback_id": "cb", "user": USER},
                            "message": _message(sender=BOT_USER)}, None)
        assert (ctx.user_id, ctx.chat_id) == (7, 5)

    def test_dict_bot_started_event(self):
        ctx = EventContext({"update_type": "bot_started", "user_id": 4, "chat_id": 6, "payload": "ref"}, None)
        assert (ctx.user_id, ctx.chat_id, ctx.payload, ctx.from_user) == (4, 6, "ref", None)

    def test_dict_event_with_a_top_level_sender(self):
        ctx = EventContext({"sender": USER, "chat_id": 6}, None)
        assert (ctx.user_id, ctx.chat_id) == (7, 6)

    def test_empty_dict_event(self):
        ctx = EventContext({}, None)
        assert (ctx.user_id, ctx.chat_id, ctx.payload, ctx.from_user, ctx.chat) == (None,) * 5


class TestAnswerOnTheWire:
    async def test_channel_post_is_answered_by_chat_alone(self):
        bot = _wire_bot()
        post = Update(update_type="message_created", timestamp=1,
                      message=_message("post", chat_id=-100, chat_type="channel", sender=None))
        await EventContext(post, bot).answer("comment")
        assert _requests(bot)[0][2] == {"chat_id": -100}

    async def test_event_without_a_chat_is_answered_by_user_alone(self):
        bot = _wire_bot()
        await EventContext(_callback(message=False), bot).answer("hi")
        assert _requests(bot)[0][2] == {"user_id": 7}

    async def test_event_without_chat_and_user_cannot_be_answered(self):
        bot = _wire_bot()
        with pytest.raises(ValueError, match="neither chat_id nor user_id"):
            await EventContext(Update(update_type="brand_new_event", timestamp=1), bot).answer("hi")
        assert _requests(bot) == []

    async def test_keyboard_and_format_reach_the_message_body(self):
        bot = _wire_bot()
        keyboard = {"buttons": [[{"type": "callback", "text": "Go", "payload": "go"}]]}
        ctx = EventContext(Update(update_type="message_created", timestamp=1, message=_message()), bot)
        await ctx.answer("<b>menu</b>", keyboard=keyboard, format="html")
        ((method, path, params, body),) = _requests(bot)
        assert (method, path, params["chat_id"]) == ("POST", "/messages", 5)
        assert body == {"text": "<b>menu</b>", "format": "html",
                        "attachments": [{"type": "inline_keyboard", "payload": keyboard}]}

    async def test_autosplit_sends_a_long_text_in_parts(self):
        bot = _wire_bot()
        ctx = EventContext(Update(update_type="message_created", timestamp=1, message=_message()), bot)
        await ctx.answer("a" * 4000 + "b" * 10, autosplit=True)
        assert [body["text"] for _, _, _, body in _requests(bot)] == ["a" * 4000, "b" * 10]

    async def test_reply_quotes_the_message_of_the_event(self):
        bot = _wire_bot()
        ctx = EventContext(Update(update_type="message_created", timestamp=1, message=_message(mid="mid.q")), bot)
        await ctx.reply("ok")
        assert _requests(bot)[0][3]["link"] == {"mid": "mid.q", "type": "reply"}

    async def test_reply_keeps_an_explicit_target(self):
        bot = _wire_bot()
        ctx = EventContext(Update(update_type="message_created", timestamp=1, message=_message(mid="mid.q")), bot)
        await ctx.reply("ok", reply_to_mid="mid.other")
        assert _requests(bot)[0][3]["link"]["mid"] == "mid.other"


class TestAnswerCallbackOnTheWire:
    async def test_bare_acknowledgement(self):
        bot = _wire_bot()
        await EventContext(_callback(), bot).answer_callback()
        ((method, path, params, _),) = _requests(bot)
        assert (method, path, params) == ("POST", "/answers", {"callback_id": "cb-1"})
        assert bot.callback_answered("cb-1")

    async def test_notification_and_new_message_text(self):
        bot = _wire_bot()
        await EventContext(_callback(), bot).answer_callback("Принято", message="<b>Готово</b>", format="html")
        ((_, _, params, body),) = _requests(bot)
        assert params == {"callback_id": "cb-1"}
        assert body == {"notification": "Принято", "message": {"text": "<b>Готово</b>", "format": "html"}}

    async def test_message_event_sends_nothing(self):
        bot = _wire_bot()
        ctx = EventContext(Update(update_type="message_created", timestamp=1, message=_message()), bot)
        assert await ctx.answer_callback("ok") is None
        assert _requests(bot) == []


class TestHideKeyboardOnTheWire:
    async def test_keyboard_is_removed_and_the_text_kept(self):
        bot = _wire_bot()
        await EventContext(_callback(), bot).hide_keyboard()
        assert _requests(bot) == [
            ("PUT", "/messages", {"message_id": "mid.kb"}, {"text": "menu", "attachments": []}),
        ]

    @staticmethod
    def _press_on(*attachments, text="menu"):
        keyboard = {"type": "inline_keyboard", "payload": {"buttons": [[
            {"type": "callback", "text": "Go", "payload": "go"},
        ]]}}
        return Update(update_type="message_callback", timestamp=1,
                      callback={"callback_id": "cb-1", "payload": "go", "user": USER},
                      message=_message(text, sender=BOT_USER, mid="mid.kb", attachments=[*attachments, keyboard]))

    @pytest.mark.parametrize("received,sent_back", [
        ({"type": "image", "payload": {"photo_id": 1, "token": "img", "url": "https://cdn.example/i.jpg"}},
         {"type": "image", "payload": {"token": "img"}}),
        ({"type": "video", "payload": {"token": "vid", "url": "https://cdn.example/v"}, "duration": 5},
         {"type": "video", "payload": {"token": "vid"}}),
        ({"type": "file", "payload": {"token": "doc", "url": "https://cdn.example/f"}, "filename": "a.pdf", "size": 9},
         {"type": "file", "payload": {"token": "doc"}}),
        ({"type": "sticker", "payload": {"code": "abc", "url": "https://cdn.example/s"}, "width": 1, "height": 1},
         {"type": "sticker", "payload": {"code": "abc"}}),
        ({"type": "location", "latitude": 55.75, "longitude": 37.61},
         {"type": "location", "latitude": 55.75, "longitude": 37.61}),
    ], ids=["image", "video", "file", "sticker", "location"])
    async def test_other_attachments_of_the_message_survive(self, received, sent_back):
        bot = _wire_bot()
        await EventContext(self._press_on(received), bot).hide_keyboard()
        ((_, _, params, body),) = _requests(bot)
        assert params == {"message_id": "mid.kb"}
        assert body == {"text": "menu", "attachments": [sent_back]}

    async def test_new_keyboard_goes_after_the_kept_photo(self):
        bot = _wire_bot()
        photo = {"type": "image", "payload": {"token": "img"}}
        keyboard = {"buttons": [[{"type": "callback", "text": "Next", "payload": "next"}]]}
        await EventContext(self._press_on(photo), bot).answer_and_hide_keyboard(text="Step 2", keyboard=keyboard)
        ((_, _, _, body),) = _requests(bot)
        assert body == {"text": "Step 2", "attachments": [photo, {"type": "inline_keyboard", "payload": keyboard}]}

    async def test_photo_without_a_caption_does_not_get_one(self):
        bot = _wire_bot()
        photo = {"type": "image", "payload": {"token": "img"}}
        await EventContext(self._press_on(photo, text=None), bot).hide_keyboard()
        ((_, _, _, body),) = _requests(bot)
        assert body == {"attachments": [photo]}

    async def test_attachment_that_cannot_be_sent_back_stops_the_edit(self):
        bot = _wire_bot()
        unknown = {"type": "future_type", "payload": {"id": 1}}
        with pytest.raises(ValueError, match="future_type"):
            await EventContext(self._press_on(unknown), bot).hide_keyboard()
        assert _requests(bot) == []

    async def test_new_text_with_its_format(self):
        bot = _wire_bot()
        await EventContext(_callback(), bot).hide_keyboard("<b>Closed</b>", format="html")
        ((_, _, _, body),) = _requests(bot)
        assert (body["text"], body["format"], body["attachments"]) == ("<b>Closed</b>", "html", [])

    async def test_new_keyboard_replaces_the_old_one(self):
        bot = _wire_bot()
        keyboard = {"buttons": [[{"type": "callback", "text": "Next", "payload": "next"}]]}
        await EventContext(_callback(), bot).answer_and_hide_keyboard(text="Step 2", keyboard=keyboard)
        ((_, _, params, body),) = _requests(bot)
        assert params == {"message_id": "mid.kb"}
        assert body == {"text": "Step 2", "attachments": [{"type": "inline_keyboard", "payload": keyboard}]}

    @pytest.mark.parametrize("event", [
        Update(**BOT_ADDED),
        Update(update_type="bot_started", timestamp=1, chat_id=5, user=USER),
        _callback(message=False),
    ], ids=["bot_added", "bot_started", "callback_without_message"])
    async def test_event_without_a_message_has_nothing_to_edit(self, event):
        bot = _wire_bot()
        with pytest.raises(ValueError, match="message_id"):
            await EventContext(event, bot).hide_keyboard()
        assert _requests(bot) == []
