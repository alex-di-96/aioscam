"""Offline regression tests for the October MAX API review."""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from aioscam import Bot, Dispatcher
from aioscam.dispatcher.event import EventContext
from aioscam.filters.builtin import Command, ContentType, Text
from aioscam.methods import GetUpdates
from aioscam.middleware.manager import MiddlewareManager
from aioscam.registry import ChatRegistry
from aioscam.types import Update
from aioscam.types.update import BotAdminPermissionsChanged


@pytest.mark.parametrize("message", [None, {}, {"body": None}, {"body": {}}, {"body": {"text": None}}])
async def test_incomplete_created_messages_do_not_crash_filters_or_dispatch(message):
    bot = MagicMock()
    dp = Dispatcher()
    seen = []

    @dp.message_created(Command("ping"))
    async def command(event):
        pytest.fail("A missing command must not match")

    @dp.message_created(Text(contains=["ping"]))
    async def text(event):
        pytest.fail("Missing text must not match")

    @dp.message_created(ContentType("image"))
    async def image(event):
        pytest.fail("Missing attachments must not match")

    @dp.message_created()
    async def fallback(event):
        seen.append(event.text)

    await dp.feed_update(bot, Update(update_type="message_created", timestamp=1, message=message))
    assert seen == [None]


@pytest.mark.parametrize("message", [None, {}, {"body": None}, {"body": {"text": None}}, {"body": {"text": "hello"}}])
async def test_webapp_demo_ignores_incomplete_messages(message, monkeypatch):
    monkeypatch.setenv("MAX_BOT_TOKEN", "offline-demo-token")
    path = Path(__file__).parents[1] / "examples/webapp_bot.py"
    spec = importlib.util.spec_from_file_location("offline_webapp_demo", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.sse.publish = AsyncMock()
    context = EventContext(Update(update_type="message_created", message=message), MagicMock())
    await module.on_any_message(context)
    module.sse.publish.assert_not_awaited()


async def test_floating_middleware_next_completes_before_outer_finally():
    manager = MiddlewareManager()
    events = []

    async def outer(event, next_handler):
        try:
            return await next_handler(event)
        finally:
            events.append("save")

    async def floating(event, next_handler):
        next_handler(event)

    async def handler(event):
        events.append("start")
        await asyncio.sleep(0)
        events.append("done")
        return 42

    manager.add(outer)
    manager.add(floating)
    assert await manager.execute(None, handler) == 42
    assert events == ["start", "done", "save"]


async def test_floating_next_error_is_propagated():
    manager = MiddlewareManager()

    async def middleware(event, next_handler):
        next_handler(event)

    async def handler(event):
        raise ValueError("downstream")

    manager.add(middleware)
    with pytest.raises(ValueError, match="downstream"):
        await manager.execute(None, handler)


async def test_middleware_can_catch_awaited_downstream_error():
    manager = MiddlewareManager()

    async def middleware(event, next_handler):
        try:
            await next_handler(event)
        except ValueError:
            return "handled"

    async def handler(event):
        raise ValueError("downstream")

    manager.add(middleware)
    assert await manager.execute(None, handler) == "handled"


async def test_middleware_next_accepts_create_task_and_runs_once():
    manager = MiddlewareManager()
    handler = AsyncMock(return_value=7)

    async def middleware(event, next_handler):
        return await asyncio.create_task(next_handler(event))

    manager.add(middleware)
    assert await manager.execute(None, handler) == 7
    handler.assert_awaited_once()


async def test_repeated_next_fails_without_second_handler_call():
    manager = MiddlewareManager()
    handler = AsyncMock()

    async def middleware(event, next_handler):
        await next_handler(event)
        await next_handler(event)

    manager.add(middleware)
    with pytest.raises(RuntimeError, match="more than once"):
        await manager.execute(None, handler)
    handler.assert_awaited_once()


async def test_cancelled_middleware_does_not_leave_a_downstream_task():
    manager = MiddlewareManager()
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def middleware(event, next_handler):
        next_handler(event)
        await started.wait()
        raise asyncio.CancelledError()

    async def handler(event):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    manager.add(middleware)
    with pytest.raises(asyncio.CancelledError):
        await manager.execute(None, handler)
    assert stopped.is_set()


@pytest.mark.parametrize("prefix", ["!", ".", "?", "/"])
async def test_command_honors_configured_prefix_and_word_boundary(prefix):
    command = Command("ai", prefixes=prefix)
    result = await command(SimpleNamespace(text=prefix + "ai hello"))
    assert result.passed and result.data["command_args"] == "hello"
    assert not (await command(SimpleNamespace(text=prefix + "ai-reset"))).passed


def test_callback_payload_survives_raw_update_conversion():
    context = EventContext(
        Update(
            update_type="message_callback",
            payload="wrong-top-level",
            callback={"callback_id": "cb", "payload": "vote:7", "user": {"user_id": 17}},
        ),
        MagicMock(),
    )
    assert context.callback_data == "vote:7"
    assert context.user_id == 17


@pytest.mark.parametrize("kind", ["audio", "video"])
def test_attachment_duration_survives_parse_and_serialization(kind):
    update = Update(
        update_type="message_created",
        message={"body": {"attachments": [{"type": kind, "duration": 42, "payload": {"token": "offline"}}]}},
    )
    assert update.message.attachments[0].duration == 42
    assert update.model_dump()["message"]["body"]["attachments"][0]["duration"] == 42


async def test_message_time_bounds_preserve_the_api_direction():
    client = MagicMock()
    client.request = AsyncMock(return_value=MagicMock(result={"messages": []}))
    bot = Bot(token="offline", client=client, auto_brand=False, auto_telemetry=False)
    await bot.get_messages(chat_id=1, from_time=9000, to_time=1000)
    assert client.request.call_args.kwargs["params"]["from"] == 9000
    assert client.request.call_args.kwargs["params"]["to"] == 1000


def test_admin_rights_event_is_rejected_by_polling_before_io():
    with pytest.raises(ValueError, match="webhook-only"):
        GetUpdates(types=["message_created", "bot_admin_permissions_changed"])


async def test_typed_admin_rights_event_reaches_webhook_router_and_registry(tmp_path):
    registry = ChatRegistry(tmp_path / "events.db")
    dp = Dispatcher(registry=registry)
    seen = []
    bot = MagicMock()

    @dp.bot_admin_permissions_changed()
    async def handler(event):
        seen.append(event.event.permissions)

    event = BotAdminPermissionsChanged(
        timestamp=1, chat_id=-7, user_id=11, bot_id=22, is_channel=True, is_admin=False, permissions=["future_right"]
    )
    try:
        await dp.feed_update(bot, event)
        assert seen == [["future_right"]]
        chat = await registry.get(-7)
        assert chat["bot_is_admin"] == 0
        assert chat["bot_permissions"] == []
    finally:
        await registry.close()
