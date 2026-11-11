import asyncio
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest

from aioscam import Bot, Dispatcher, Router
from aioscam.client.client import AioScamClient
from aioscam.dispatcher.event import EventContext
from aioscam.exceptions import NetworkError, UnauthorizedError
from aioscam.limiter import RateLimitConfig
from aioscam.polls import PollManager
from aioscam.registry import ChatRegistry
from aioscam.types.update import Update
from aioscam.webapp.init_data import validate_init_data
from aioscam.webhook.aiohttp import AiohttpWebhookHandler


def session_with_statuses(*statuses):
    session = MagicMock()
    session.closed = False
    responses = []
    for status in statuses:
        if isinstance(status, tuple):
            status, payload = status
        else:
            payload = {"retry_after": 0} if status == 429 else {"success": status == 200}
        response = MagicMock()
        response.status = status
        response.headers = {}
        response.text = AsyncMock(return_value=json.dumps(payload))
        response.json = AsyncMock(return_value=payload)
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=response)
        manager.__aexit__ = AsyncMock(return_value=False)
        responses.append(manager)
    session.request.side_effect = responses
    session.post.side_effect = responses
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("request_method", ["request", "request_form"])
async def test_http_429_is_retried(request_method):
    session = session_with_statuses(429, 200)
    client = AioScamClient(token="dummy", session=session,
        rate_limit=RateLimitConfig(backoff_base=0.001, max_retries=1))
    try:
        result = await getattr(client, request_method)("/messages")
        observed = (result.ok, session.request.call_count + session.post.call_count)
    except Exception as exc:
        observed = (type(exc).__name__, session.request.call_count + session.post.call_count)
    assert observed == (True, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("request_method", ["request", "request_form"])
async def test_http_401_preserves_exception(request_method):
    client = AioScamClient(token="dummy", session=session_with_statuses(401))
    with pytest.raises(UnauthorizedError):
        await getattr(client, request_method)("/me")


def message_update(user_id=10, update_type="message_created"):
    return Update(update_type=update_type, timestamp=user_id,
        message={"sender": {"user_id": 999, "first_name": "Bot", "is_bot": True},
                 "recipient": {"chat_id": 1, "chat_type": "chat"},
                 "body": {"mid": "m1", "text": "hello"}},
        callback={"callback_id": f"cb{user_id}", "payload": "click",
                  "user": {"user_id": user_id, "first_name": "User"}})


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["message_created", "message_callback", "bot_started"])
async def test_sibling_router_first_match_stops_with_none(kind):
    parent, first, second = Router("parent"), Router("first"), Router("second")
    called = []

    @getattr(first, kind)()
    async def first_handler(event):
        called.append("first")

    @getattr(second, kind)()
    async def second_handler(event):
        called.append("second")

    parent.include_router(first)
    parent.include_router(second)
    await parent.process_event(kind, EventContext(message_update(update_type=kind), MagicMock()))
    assert called == ["first"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["message_created", "message_callback", "bot_started"])
async def test_parent_middleware_covers_children(kind):
    parent, child = Router("parent"), Router("child")
    called = []

    @parent.middleware()
    async def middleware(event, handler):
        called.append("middleware")
        return await handler(event)

    @getattr(child, kind)()
    async def child_handler(event):
        called.append("handler")

    parent.include_router(child)
    await parent.process_event(kind, EventContext(message_update(update_type=kind), MagicMock()))
    assert called == ["middleware", "handler"]


def test_collapse_keeps_callbacks_of_different_users():
    updates = [message_update(user_id=uid, update_type="message_callback") for uid in (10, 20)]
    retained = Dispatcher._collapse_backlog(updates)
    assert [u.callback["user"]["user_id"] for u in retained] == [10, 20]


@pytest.mark.asyncio
async def test_batch_orders_one_users_callbacks_but_allows_other_users():
    dp = Dispatcher(state_guard_callbacks=["click"])
    first_started, other_started, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen = []

    @dp.message_callback()
    async def callback(event, state):
        if event.callback_id == "first":
            first_started.set()
            await release.wait()
            await state.set_state("first_done")
        elif event.callback_id == "second":
            assert await state.get_state() == "first_done"
        else:
            other_started.set()
        seen.append(event.callback_id)

    first = message_update(10, "message_callback")
    first.callback["callback_id"] = "first"
    second = message_update(10, "message_callback")
    second.callback["callback_id"] = "second"
    other = message_update(20, "message_callback")
    task = asyncio.create_task(dp._process_batch(MagicMock(), [first, second, other]))
    try:
        await asyncio.wait_for(first_started.wait(), timeout=2)
        await asyncio.wait_for(other_started.wait(), timeout=2)
        assert seen == ["cb20"]
        assert not task.done()
    finally:
        release.set()
        await asyncio.wait_for(task, timeout=2)
    assert seen == ["cb20", "first", "second"]


@pytest.mark.asyncio
async def test_partial_backlog_survives_transient_failure():
    registry = SimpleNamespace(start=AsyncMock(), get_marker=AsyncMock(return_value=None),
        apply_update=AsyncMock(), set_marker=AsyncMock(), close=AsyncMock())
    dp = Dispatcher(registry=registry)
    dp._process_update = AsyncMock()
    calls = []

    async def get_updates(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"updates": [{"update_type": "bot_added", "chat_id": 1, "timestamp": 1}], "marker": 10}
        if len(calls) == 2:
            raise NetworkError("simulated transient disconnect")
        await dp.stop_polling()
        return {"updates": [], "marker": 10}

    bot = SimpleNamespace(auto_brand=False, auto_telemetry=False,
        get_subscriptions=AsyncMock(return_value=[]), get_updates=get_updates)
    await dp.start_polling(bot, backlog="process")
    await asyncio.sleep(0)
    observed = {"dispatched": dp._process_update.await_count,
                "registered": registry.apply_update.await_count,
                "resumed_marker": calls[-1]["marker"]}
    assert observed == {"dispatched": 1, "registered": 1, "resumed_marker": 10}


@pytest.mark.asyncio
@pytest.mark.parametrize("quiz", [False, True])
async def test_concurrent_single_choice_has_one_answer(quiz):
    polls = PollManager(":memory:")
    await polls.start()
    bot = SimpleNamespace(send_message=AsyncMock(return_value={"message": {"body": {"mid": "m1"}}}),
        edit_message=AsyncMock(), send_callback=AsyncMock())
    try:
        if quiz:
            poll_id = await polls.send_quiz(bot, 1, "Q", ["A", "B"], correct_option=1)
        else:
            poll_id = await polls.send_poll(bot, 1, "Q", ["A", "B"])

        def event(option):
            return SimpleNamespace(bot=bot, callback_data=f"apoll:{poll_id}:{option}",
                user_id=10, callback_id=f"cb{option}", from_user={"first_name": "User"})

        await asyncio.gather(polls._on_vote(event(0)), polls._on_vote(event(1)))
        result = await polls.results(poll_id)
        assert sum(result["counts"].values()) == 1, result["counts"]
    finally:
        await polls.close()


@pytest.mark.asyncio
async def test_standalone_webhook_updates_registry():
    registry = ChatRegistry(":memory:")
    await registry.start()
    try:
        dp = Dispatcher(registry=registry)
        handler = AiohttpWebhookHandler(MagicMock(), dp)
        request = MagicMock()
        request.json = AsyncMock(return_value={"update_type": "bot_added", "chat_id": 123})
        response = await handler.handle_request(request)
        assert response.status == 200
        assert await registry.get(123) is not None
    finally:
        await registry.close()


@pytest.mark.parametrize("name", ["C++ %22", "Alice%22,%22id%22:999,%22padding%22:%22"])
def test_signed_user_is_not_decoded_twice(name):
    params = {"auth_date": str(int(time.time())),
              "user": json.dumps({"id": 1, "first_name": name})}
    secret = hmac.new(b"WebAppData", b"dummy", hashlib.sha256).digest()
    check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    params["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    result = validate_init_data(urlencode(params), "dummy")
    assert result.user is not None
    assert result.user.id == 1
    assert result.user.first_name == name
