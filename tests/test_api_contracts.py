"""Regressions for MAX wire formats; all requests are mocked."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientConnectionError

from aioscam import Bot
from aioscam.client.client import AioScamClient
from aioscam.client.request import RequestBuilder
from aioscam.client.response import Response
from aioscam.dispatcher.event import EventContext
from aioscam.enums import AttachmentType, ChatType
from aioscam.exceptions import ApiError, ForbiddenError, NetworkError, TimeoutError
from aioscam.filters import ChatType as ChatTypeFilter, ContentType
from aioscam.types import Chat, Message, MessageBody, Update, User
from aioscam.types.attachment import Image, InputMedia, InputMediaBuffer
from aioscam.types.keyboard import CallbackButton, ClipboardButton, InlineKeyboard, Keyboard, MessageButton, OpenAppButton
from aioscam.utils.keyboard import KeyboardBuilder
from aioscam.utils.media import UPLOAD_SIZE_LIMITS, process_input_media, validate_upload_size
from tests.test_review_regressions import session_with_statuses


@pytest.fixture
def bot():
    client = MagicMock()
    client.request = AsyncMock(return_value=Response(ok=True, result={"success": True}))
    return Bot(token="dummy", client=client, auto_brand=False, auto_telemetry=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["image", "video", "audio", "file", "contact", "location", "inline_keyboard", "future_type"])
async def test_raw_media_reaches_content_filter(kind):
    update = Update(update_type="message_created", message={
        "recipient": {"chat_id": 1, "chat_type": "chat"},
        "body": {"mid": "mid.1", "text": None, "attachments": [
            {"type": kind, "payload": {"url": "https://example.com/file", "token": "dummy"}},
        ]},
    })
    message = update.message
    assert message.has_attachments
    assert message.attachments is message.body.attachments
    assert (await ContentType(kind)(EventContext(update, None))).passed
    assert not (await ContentType("sticker")(EventContext(update, None))).passed
    assert message.attachments[0].get_token() == "dummy"
    if kind == "image":
        assert isinstance(message.attachments[0], Image)
        assert message.attachments[0].type == AttachmentType.IMAGE


def test_legacy_attachment_access_tracks_canonical_body():
    old = [{"type": "image", "payload": {"token": "old"}}]
    body = MessageBody(text="Hello")
    message = Message(body=body, attachments=old)
    assert body.attachments is None  # Constructor did not mutate the caller's body.
    assert message.attachments[0].get_token() == "old"
    message.body.attachments = []
    assert not message.has_attachments
    message.attachments = old
    assert isinstance(message.body.attachments[0], Image)
    canonical = Message(body={"attachments": []}, attachments=old)
    assert not canonical.has_attachments  # Explicit canonical empty array wins.


def test_markup_uses_official_from_field_and_keeps_legacy_access():
    body = MessageBody(markup=[{"type": "strong", "from": 2, "length": 3}])
    assert body.entities[0].offset == 2
    assert body.markup is body.entities
    assert body.model_dump(by_alias=True)["markup"][0]["from"] == 2
    assert Message(body=None).attachments is None
    request = RequestBuilder("/example").set_body({"body": body, "user": User(user_id=1)}).build()
    assert request["json"]["body"]["markup"][0]["from"] == 2
    assert request["json"]["user"]["user_id"] == 1


@pytest.mark.parametrize("kind", ["chat", "dialog", "channel"])
@pytest.mark.parametrize("status", ["active", "removed", "left", "closed"])
def test_current_chat_schema(kind, status):
    chat = Chat(chat_id=-5, type=kind, status=status, participants_count=10, link="https://max.ru/invite-link")
    assert chat.id == chat.chat_id == -5
    assert chat.member_count == chat.participants_count == 10
    assert chat.link == "https://max.ru/invite-link"
    assert chat.model_dump(by_alias=True)["chat_id"] == -5


@pytest.mark.asyncio
@pytest.mark.parametrize("wire,legacy", [("dialog", "private"), ("chat", "group"), ("channel", "channel")])
async def test_chat_filter_supports_recipient_and_legacy_names(wire, legacy):
    event = EventContext(Update(update_type="message_created", message={
        "recipient": {"chat_id": 1, "chat_type": wire}, "body": {"text": "Hello"},
    }), None)
    assert (await ChatTypeFilter(wire)(event)).passed
    assert (await ChatTypeFilter(legacy)(event)).passed
    assert Chat(id=1, type=ChatType.PRIVATE).id == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("is_channel,kind", [(True, "channel"), (False, "chat")])
async def test_chat_filter_handles_membership_events(is_channel, kind):
    event = EventContext(Update(update_type="bot_added", chat_id=1, is_channel=is_channel), None)
    assert (await ChatTypeFilter(kind)(event)).passed
    assert not (await ChatTypeFilter("dialog")(event)).passed


def test_official_user_name_is_used_for_display():
    assert User(user_id=1, name="Иван").full_name == "Иван"


@pytest.mark.parametrize("inline", [False, True])
def test_keyboard_serialization_is_consistent_and_build_is_idempotent(inline):
    builder = KeyboardBuilder(inline=inline).callback("OK", "action").clipboard("Copy", "secret")
    first, second = builder.build(), builder.build()
    assert first.to_dict() == second.to_dict()
    data = first.to_dict()
    rows = data["payload"]["buttons"] if inline else data["buttons"]
    assert rows == [[{"type": "callback", "text": "OK", "payload": "action"},
                     {"type": "clipboard", "text": "Copy", "payload": "secret"}]]
    assert first.model_dump() == data
    assert json.loads(first.model_dump_json()) == data
    builder.message("Next")
    assert len(first.buttons[0]) == 2  # Existing keyboards are snapshots.
    assert len(builder.build().buttons[0]) == 3


def test_button_payloads_survive_direct_and_nested_serialization():
    button = ClipboardButton(text="Copy", payload="secret")
    request = RequestBuilder("/messages").set_body({"attachments": [
        InlineKeyboard(buttons=[[button, CallbackButton(text="Click", payload="cb")]]),
    ]}).build()
    rows = request["json"]["attachments"][0]["payload"]["buttons"]
    assert rows[0][0]["payload"] == "secret"
    assert rows[0][1]["payload"] == "cb"
    assert OpenAppButton(text="Open").to_dict() == {"text": "Open", "type": "open_app"}


def test_message_button_sends_text_and_rejects_a_hidden_query():
    assert MessageButton(text="/start").to_dict() == {"text": "/start", "type": "message"}
    with pytest.raises(ValueError, match="query"):
        MessageButton(text="Search", query="different text").to_dict()


@pytest.mark.parametrize("inline", [False, True])
def test_keyboard_limits_apply_after_mutations(inline):
    cls = InlineKeyboard if inline else Keyboard
    button = CallbackButton(text="Click", callback_data="x")
    assert cls(buttons=[[button] * 7] * 30).to_dict()
    for rows in ([[button] * 8], [[button]] * 31, [[OpenAppButton(text="Open")] * 4]):
        with pytest.raises(ValueError):
            cls(buttons=rows).to_dict()
    button.callback_data = "x" * 1025
    with pytest.raises(ValueError, match="payload"):
        cls(buttons=[[button]]).to_dict()


@pytest.mark.asyncio
async def test_member_pages_retain_marker_and_list_api_stays_compatible(bot):
    bot.client.request.return_value = Response(ok=True, result={"members": [{"user_id": 1}], "marker": 0})
    page = await bot.get_chat_members_page(10)
    assert page.marker == 0
    assert await bot.get_chat_members(10) == [{"user_id": 1}]
    bot.client.request.side_effect = [
        Response(ok=True, result={"members": [{"user_id": 1}], "marker": 0}),
        Response(ok=True, result={"members": [{"user_id": 2}], "marker": None}),
    ]
    assert [m["user_id"] async for m in bot.iter_chat_members(10)] == [1, 2]
    assert bot.client.request.call_args.kwargs["params"]["marker"] == 0


@pytest.mark.asyncio
async def test_member_iteration_rejects_repeated_marker(bot):
    bot.client.request.return_value = Response(ok=True, result={"members": [], "marker": 4})
    with pytest.raises(ApiError, match="marker"):
        [m async for m in bot.iter_chat_members(10)]
    assert bot.client.request.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["edit_chat", "change_info"])
async def test_chat_avatar_uses_icon_payload(bot, method):
    await getattr(bot, method)(1, avatar="https://example.com/image.jpg", description="")
    assert bot.client.request.call_args.kwargs["body"] == {
        "icon": {"url": "https://example.com/image.jpg"}, "description": "",
    }
    await getattr(bot, method)(1, icon={"token": "image-token"}, notify=False)
    assert bot.client.request.call_args.kwargs["body"] == {"icon": {"token": "image-token"}, "notify": False}
    with pytest.raises(ValueError):
        await getattr(bot, method)(1, avatar="file.jpg", icon={"token": "x"})


@pytest.mark.asyncio
async def test_chat_icon_uploads_image_buffer(bot, monkeypatch):
    upload = AsyncMock(return_value={"type": "image", "payload": {"token": "uploaded"}})
    monkeypatch.setattr("aioscam.utils.media.process_input_media", upload)
    media = InputMediaBuffer(b"png", "image.png")
    await bot.edit_chat(1, icon=media)
    upload.assert_awaited_once_with(bot, media)
    assert bot.client.request.call_args.kwargs["body"] == {"icon": {"token": "uploaded"}}
    upload.reset_mock()
    await bot.edit_chat(1, icon="/tmp/image.png")
    assert isinstance(upload.call_args.args[1], InputMedia)


@pytest.mark.asyncio
@pytest.mark.parametrize("buffer", [False, True])
async def test_upload_checks_http_errors_and_recreates_body_on_429(tmp_path, buffer):
    file = tmp_path / "upload.bin"
    file.write_bytes(b"test payload")
    session = session_with_statuses(429, (200, {"token": "uploaded"}))
    client = AioScamClient(token="dummy", session=session)
    if buffer:
        raw = await client.upload_file_buffer("https://example.com/upload", b"test payload", "file.bin", "file")
    else:
        raw = await client.upload_file("https://example.com/upload", str(file), "file")
    assert json.loads(raw)["token"] == "uploaded"
    forms = [call.kwargs["data"] for call in session.post.call_args_list]
    assert len(forms) == 2
    assert forms[0] is not forms[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("status,payload", [(403, {}), (500, {}), (200, {"success": False})])
async def test_upload_does_not_swallow_api_error(status, payload):
    client = AioScamClient(token="dummy", session=session_with_statuses((status, payload)))
    with pytest.raises(ForbiddenError if status == 403 else ApiError):
        await client.upload_file_buffer("https://example.com/upload", b"test", "file.bin", "file")


@pytest.mark.asyncio
async def test_missing_upload_token_is_an_error(bot):
    bot.get_upload_url = AsyncMock(return_value={"url": "https://example.com/upload"})
    bot.client.upload_file_buffer = AsyncMock(return_value="{}")
    with pytest.raises(ApiError, match="token"):
        await process_input_media(bot, InputMediaBuffer(b"data", "file.bin"))


@pytest.mark.asyncio
async def test_size_validation_precedes_upload_url_request(bot, monkeypatch):
    monkeypatch.setitem(UPLOAD_SIZE_LIMITS, "file", 3)
    bot.get_upload_url = AsyncMock()
    with pytest.raises(ValueError, match="limit"):
        await process_input_media(bot, InputMediaBuffer(b"1234", "file.bin"))
    bot.get_upload_url.assert_not_awaited()


# Video/audio contract, as implemented by the official MAX Go SDK
# (uploads.go decodeUploadResponse + uploads_test.go): POST /uploads issues the
# token up front and the upload host answers "<retval>1</retval>" — not JSON.
# An earlier version of this test required a JSON reply for a pre-issued token,
# which made every real video/audio upload fail with "not valid JSON".
@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["clip.mp4", "voice.mp3"])
async def test_video_audio_upload_uses_preissued_token_with_retval_reply(bot, filename):
    bot.get_upload_url = AsyncMock(return_value={"url": "https://example.com/upload", "token": "pre-token"})
    bot.client.upload_file_buffer = AsyncMock(return_value="<retval>1</retval>")
    attachment = await process_input_media(bot, InputMediaBuffer(b"media", filename))
    assert attachment == {"type": filename == "clip.mp4" and "video" or "audio", "payload": {"token": "pre-token"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["<retval>1</retval>", "[]", "null", "{}"])
async def test_video_upload_without_preissued_token_needs_a_token_in_the_reply(bot, raw):
    # Without a pre-issued token the reply is the only place a token can come from.
    bot.get_upload_url = AsyncMock(return_value={"url": "https://example.com/upload"})
    bot.client.upload_file_buffer = AsyncMock(return_value=raw)
    with pytest.raises(ApiError):
        await process_input_media(bot, InputMediaBuffer(b"video", "clip.mp4"))


@pytest.mark.asyncio
async def test_video_upload_http_error_never_yields_the_preissued_token():
    # The pre-issued token must not be usable when the upload host rejected the file:
    # the HTTP status is checked by the client before any token is extracted.
    client = AioScamClient(token="dummy", session=session_with_statuses((500, {})))
    with pytest.raises(ApiError):
        await client.upload_file_buffer("https://example.com/upload", b"video", "clip.mp4", "video")


@pytest.mark.asyncio
@pytest.mark.parametrize("buffer", [False, True])
async def test_upload_retry_sends_the_entire_file_again(tmp_path, buffer):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    received = []

    async def accept(request):
        reader = await request.multipart()
        part = await reader.next()
        received.append(bytes(await part.read()))
        if len(received) == 1:
            return web.json_response({"retry_after": 0}, status=429)
        return web.json_response({"token": "uploaded"}, status=201)

    app = web.Application()
    app.router.add_post("/upload", accept)
    async with TestServer(app) as server:
        client = AioScamClient(token="dummy")
        payload = b"whole file content" * 100
        try:
            url = str(server.make_url("/upload"))
            if buffer:
                raw = await client.upload_file_buffer(url, payload, "file.bin", "file")
            else:
                file = tmp_path / "file.bin"
                file.write_bytes(payload)
                raw = await client.upload_file(url, str(file), "file")
            assert json.loads(raw)["token"] == "uploaded"
            assert received == [payload, payload]
        finally:
            await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [
    (asyncio.TimeoutError(), TimeoutError), (ClientConnectionError("disconnected"), NetworkError),
])
async def test_upload_timeout_is_a_framework_error(error, expected):
    session = session_with_statuses()
    session.post.side_effect = error
    client = AioScamClient(token="dummy", session=session)
    with pytest.raises(expected):
        await client.upload_file_buffer("https://example.com/upload", b"data", "file.bin", "file")


@pytest.mark.parametrize("kind", ["image", "video", "audio", "file"])
def test_upload_size_boundary(kind):
    validate_upload_size(kind, UPLOAD_SIZE_LIMITS[kind])
    with pytest.raises(ValueError):
        validate_upload_size(kind, UPLOAD_SIZE_LIMITS[kind] + 1)
