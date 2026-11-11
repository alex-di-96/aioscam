"""Delivery regressions found by clicking the deployed MAX MiniApp."""

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from aioscam import Bot, Dispatcher
from aioscam.types import Update
from tests.test_ai_demo import load_demo


@pytest.fixture
def delivery_demo(monkeypatch):
    # Sessions in memory: a test run must not leave a database file behind.
    monkeypatch.setenv("WEBAPP_SESSION_DB", "")
    demo = load_demo(monkeypatch)
    transport = MagicMock()

    async def deliver(path, **kwargs):
        assert path == "/messages"
        params = kwargs["params"]
        if "chat_id" in params:
            assert params["chat_id"] == -456, "User ID is not the MAX chat ID"
        else:
            assert params["user_id"] == 123
        return SimpleNamespace(result={"message": {"body": {"mid": "offline-mid"}}})

    transport.request = AsyncMock(side_effect=deliver)
    demo.bot = Bot(token="offline-demo", client=transport, auto_brand=False, auto_telemetry=False)
    demo.sse.publish = AsyncMock(return_value=1)
    return demo, transport


def auth_headers():
    params = {"auth_date": str(int(time.time())), "user": json.dumps({"id": 123, "first_name": "Offline"})}
    secret = hmac.new(b"WebAppData", b"offline-demo", hashlib.sha256).digest()
    params["hash"] = hmac.new(
        secret, "\n".join(f"{k}={v}" for k, v in sorted(params.items())).encode(), hashlib.sha256
    ).hexdigest()
    return {"Authorization": "MaxWebApp " + urlencode(params)}


async def session_headers(client):
    """
    What the demo page does first: exchange initData for a session key.
    The demo API accepts only that key on its routes.
    """
    opened = await client.post("/api/session", headers=auth_headers())
    assert opened.status == 200
    return {"Authorization": "MaxSession " + (await opened.json())["key"]}


@pytest.mark.parametrize("body,recipient", [
    ({"text": "hello"}, {"user_id": 123}),
    ({"text": "hello", "chat_id": -456}, {"chat_id": -456}),
])
async def test_miniapp_send_delivers_to_one_recipient(delivery_demo, body, recipient):
    demo, transport = delivery_demo
    async with TestClient(TestServer(demo.build_web_app())) as client:
        response = await client.post("/api/send", json=body, headers=await session_headers(client))
        assert response.status == 200
        assert (await response.json())["mid"] == "offline-mid"
    assert transport.request.call_args.kwargs["params"] == recipient
    assert demo.sse.publish.call_args.kwargs["event"] == "message_sent"


async def test_miniapp_command_delivers_to_authenticated_user(delivery_demo):
    demo, transport = delivery_demo
    async with TestClient(TestServer(demo.build_web_app())) as client:
        response = await client.post(
            "/api/command", json={"command": "status"}, headers=await session_headers(client))
        assert response.status == 200
        assert (await response.json())["command"] == "status"
    assert transport.request.call_args.kwargs["params"] == {"user_id": 123}
    assert demo.sse.publish.call_args.kwargs["event"] == "command_executed"


async def test_echo_dispatches_typed_user_and_pushes_to_the_same_user(delivery_demo):
    demo, transport = delivery_demo
    dp = Dispatcher()
    dp.include_router(demo.router)
    await dp.feed_update(demo.bot, Update(
        update_type="message_created", timestamp=1,
        message={"sender": {"user_id": 123, "first_name": "Offline", "is_bot": False},
                 "recipient": {"chat_id": -456, "chat_type": "dialog"},
                 "body": {"text": "/echo hello"}},
    ))
    assert demo.sse.publish.call_args.kwargs["user_id"] == 123
    assert demo.sse.publish.call_args.kwargs["data"]["text"] == "hello"
    assert transport.request.await_count == 2  # Echo plus SSE delivery confirmation.


async def test_health_exposes_imported_framework_version(delivery_demo):
    from aioscam import __version__

    demo, _ = delivery_demo
    async with TestClient(TestServer(demo.build_web_app())) as client:
        response = await client.get("/health")
        assert response.status == 200
        assert (await response.json())["framework_version"] == __version__


@pytest.mark.parametrize("enabled", [True, False])
async def test_welcome_and_health_show_ai_only_when_enabled(delivery_demo, monkeypatch, enabled):
    demo, transport = delivery_demo
    monkeypatch.setenv("AI_ENABLED", "1" if enabled else "0")
    dp = Dispatcher()
    dp.include_router(demo.router)
    await dp.feed_update(demo.bot, Update(
        update_type="message_created", timestamp=1,
        message={"sender": {"user_id": 123, "first_name": "Offline", "is_bot": False},
                 "recipient": {"chat_id": -456, "chat_type": "dialog"}, "body": {"text": "/start"}},
    ))
    body = transport.request.call_args.kwargs["body"]
    assert ("Тест ИИ" in body["text"]) is enabled
    if enabled:
        assert {b["payload"] for row in body["attachments"][0]["payload"]["buttons"] for b in row} == {
            "ai:test", "ai:context", "ai:reset"
        }
    else:
        assert body["attachments"] == []
    async with TestClient(TestServer(demo.build_web_app())) as client:
        response = await client.get("/health")
        assert (await response.json())["ai_enabled"] is enabled


@pytest.mark.parametrize("enabled", [True, False])
async def test_miniapp_ai_entry_sends_menu_only_when_enabled(delivery_demo, monkeypatch, enabled):
    from aioscam.ai import OpenAIChat

    demo, transport = delivery_demo
    monkeypatch.setenv("AI_ENABLED", "1" if enabled else "0")
    monkeypatch.setattr(OpenAIChat, "timeweb", lambda **kwargs: pytest.fail("Menu must not create an AI client"))
    async with TestClient(TestServer(demo.build_web_app())) as client:
        response = await client.post(
            "/api/command", json={"command": "ai"}, headers=await session_headers(client))
        assert response.status == (200 if enabled else 400)
    if enabled:
        body = transport.request.call_args.kwargs["body"]
        assert "Тест ИИ" in body["text"]
        assert {b["payload"] for row in body["attachments"][0]["payload"]["buttons"] for b in row} == {
            "ai:test", "ai:context", "ai:reset"
        }
    else:
        transport.request.assert_not_awaited()
