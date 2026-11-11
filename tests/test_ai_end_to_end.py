"""Real loopback HTTP: polling/Dispatcher/MAX transport/OpenAI SDK/Gateway.

All credentials are dummy values. Socket guards reject any external connection.
"""

import asyncio
import json
import socket

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aioscam import Bot, Dispatcher
from aioscam.ai import ChatAssistant, ConversationKey, OpenAIChat, create_ai_router
from aioscam.limiter import RateLimitConfig
from aioscam.types import Update

httpx = pytest.importorskip("httpx")
pytest.importorskip("openai")


def message(text, user_id=7):
    return {
        "update_type": "message_created",
        "timestamp": 1,
        "message": {
            "sender": {"user_id": user_id, "first_name": "Offline", "is_bot": False},
            "recipient": {"chat_id": 11, "chat_type": "dialog"},
            "body": {"text": text},
        },
    }


def button(payload, user_id=7):
    raw = message("AI test", user_id=9)
    raw["update_type"] = "message_callback"
    raw["callback"] = {"callback_id": "cb-" + payload, "payload": payload, "user": {"user_id": user_id}}
    return raw


class LoopbackServices:
    def __init__(self):
        self.incoming = asyncio.Queue()
        self.outgoing = asyncio.Queue()
        self.gateway_calls = []
        self.max_calls = []
        self.events = []
        self.commands_registered = asyncio.Event()
        self.gateway_started = asyncio.Event()
        self.gateway_release = asyncio.Event()
        self.block_gateway = False
        self.gateway_status = 200
        self.marker = 0

    async def max_request(self, request):
        assert request.headers["Authorization"] == "offline-max-key"
        self.max_calls.append((request.method, request.path))
        if request.method == "GET" and request.path == "/me":
            return web.json_response({"user_id": 9, "first_name": "Offline", "is_bot": True})
        if request.method == "PATCH" and request.path == "/me/commands":
            self.commands = (await request.json())["commands"]
            self.commands_registered.set()
            return web.json_response({"success": True})
        if request.method == "GET" and request.path == "/subscriptions":
            return web.json_response({"subscriptions": []})
        if request.method == "GET" and request.path == "/updates":
            if request.query.get("timeout") == "0":
                return web.json_response({"updates": [], "marker": self.marker})
            try:
                update = await asyncio.wait_for(self.incoming.get(), timeout=0.05)
            except asyncio.TimeoutError:
                return web.json_response({"updates": [], "marker": self.marker})
            self.marker += 1
            return web.json_response({"updates": [update], "marker": self.marker})
        if request.method == "POST" and request.path == "/answers":
            self.events.append("callback_ack")
            return web.json_response({"success": True})
        if request.method == "POST" and request.path == "/messages":
            body = await request.json()
            self.events.append("max_message")
            await self.outgoing.put(body)
            return web.json_response({"message": {"body": {"mid": "offline-mid", "text": body["text"]}}})
        raise AssertionError("Unexpected MAX request: " + request.method + " " + request.path)

    async def gateway_request(self, request):
        assert request.headers["Authorization"] == "Bearer offline-ai-key"
        assert request.path == "/v1/chat/completions"
        body = await request.json()
        assert body["model"] == "offline/model"
        assert body["max_tokens"] == 64
        self.gateway_calls.append(body)
        self.events.append("gateway_request")
        self.gateway_started.set()
        if self.block_gateway:
            await self.gateway_release.wait()
        if self.gateway_status != 200:
            return web.json_response(
                {"error": {"message": "offline-secret-provider-details"}}, status=self.gateway_status
            )
        text = body["messages"][-1]["content"]
        if "Умножь" in text:
            has_memory = any("Запомни число 7" in item["content"] for item in body["messages"][:-1])
            answer = "14" if has_memory else "нет контекста"
        elif text == "long":
            answer = "<b>plain</b> *" + "x" * 8100
        else:
            answer = "7"
        return web.json_response(
            {
                "id": "offline-completion",
                "object": "chat.completion",
                "created": 1,
                "model": "offline/model",
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": answer}}],
            }
        )

    def client(self, **kwargs):
        return OpenAIChat(
            api_key="offline-ai-key",
            model="offline/model",
            base_url=str(self.gateway.make_url("/v1")),
            max_output_tokens=64,
            token_parameter="max_tokens",
            timeout=2,
            http_client=httpx.AsyncClient(trust_env=False),
            **kwargs,
        )

    def bot(self):
        return Bot(
            token="offline-max-key",
            base_url=str(self.max.make_url("/")).rstrip("/"),
            auto_brand=False,
            auto_telemetry=False,
            rate_limit=RateLimitConfig(rate=1000, burst=1000, max_retries=0),
        )


@pytest.fixture
async def loopback(monkeypatch):
    original_connect = socket.socket.connect
    original_resolve = socket.getaddrinfo

    def allow_host(host):
        if isinstance(host, bytes):
            host = host.decode("ascii")
        assert host in ("127.0.0.1", "::1", "localhost"), "External network is forbidden in offline AI tests"

    def connect(sock, address):
        if isinstance(address, tuple):
            allow_host(address[0])
        return original_connect(sock, address)

    def resolve(host, *args, **kwargs):
        allow_host(host)
        return original_resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    services = LoopbackServices()
    max_app = web.Application()
    max_app.router.add_route("*", "/{path:.*}", services.max_request)
    gateway_app = web.Application()
    gateway_app.router.add_post("/v1/chat/completions", services.gateway_request)
    async with TestServer(max_app) as max_server, TestServer(gateway_app) as gateway_server:
        services.max = max_server
        services.gateway = gateway_server
        try:
            yield services
        finally:
            services.gateway_release.set()


@pytest.mark.parametrize("restricted", [False, True])
async def test_standalone_demo_polls_buttons_history_reset_and_plain_long_reply(loopback, monkeypatch, restricted):
    import examples.ai_bot as demo

    dp = Dispatcher()
    bot = loopback.bot()
    ai_client = loopback.client()
    monkeypatch.setenv("TIMEWEB_AI_API_KEY", "offline-ai-key")
    monkeypatch.setenv("TIMEWEB_AI_MODEL", "offline/model")
    if restricted:
        monkeypatch.setenv("AI_ALLOWED_USER_IDS", "7,8")
    else:
        monkeypatch.delenv("AI_ALLOWED_USER_IDS", raising=False)
    monkeypatch.setenv("AI_MAX_OUTPUT_TOKENS", "64")

    def make_gateway(cls, **kwargs):
        assert kwargs["api_key"] == "offline-ai-key" and kwargs["model"] == "offline/model"
        return ai_client

    monkeypatch.setattr(demo.OpenAIChat, "timeweb", classmethod(make_gateway))
    monkeypatch.setattr(demo, "Bot", lambda **kwargs: bot)
    monkeypatch.setattr(demo, "Dispatcher", lambda: dp)
    task = asyncio.create_task(demo.main())

    async def exchange(update):
        await loopback.incoming.put(update)
        return await asyncio.wait_for(loopback.outgoing.get(), timeout=3)

    try:
        await asyncio.wait_for(loopback.commands_registered.wait(), timeout=3)
        assert {c["name"] for c in loopback.commands} == {"start", "ai", "ai_reset"}
        welcome = await exchange(message("/start"))
        assert "Тест ИИ" in welcome["text"]
        assert {b["payload"] for row in welcome["attachments"][0]["payload"]["buttons"] for b in row} == {
            "ai:test", "ai:context", "ai:reset"
        }
        assert not loopback.gateway_calls
        help_message = await exchange(message("/ai"))
        buttons = help_message["attachments"][0]["payload"]["buttons"]
        assert {b["payload"] for row in buttons for b in row} == {"ai:test", "ai:context", "ai:reset"}
        assert not loopback.gateway_calls
        assert (await exchange(button("ai:test")))["text"] == "7"
        assert loopback.events.index("callback_ack") < loopback.events.index("gateway_request")
        assert (await exchange(button("ai:context")))["text"] == "14"
        assert (await exchange(message("/ai Умножь число на 2", user_id=8)))["text"] == "нет контекста"
        count = len(loopback.gateway_calls)
        response = (await exchange(message("/ai hello", user_id=99)))["text"]
        if restricted:
            assert "ограничен" in response
            assert len(loopback.gateway_calls) == count
        else:
            assert response == "7"
            assert len(loopback.gateway_calls) == count + 1
        count = len(loopback.gateway_calls)
        assert "сброшен" in (await exchange(button("ai:reset")))["text"]
        assert len(loopback.gateway_calls) == count
        assert (await exchange(message("/ai Умножь число на 2")))["text"] == "нет контекста"
        first = await exchange(message("/ai long"))
        rest = [await asyncio.wait_for(loopback.outgoing.get(), timeout=3) for _ in range(2)]
        replies = [first, *rest]
        assert all(len(reply["text"]) <= 4000 and "format" not in reply for reply in replies)
        assert "".join(reply["text"] for reply in replies) == "<b>plain</b> *" + "x" * 8100
    finally:
        await dp.stop_polling()
        try:
            await asyncio.wait_for(task, timeout=3)
        finally:
            await bot.close()
            await ai_client.close()
    assert ai_client._client.is_closed()
    assert bot.client._session.closed
    assert ("GET", "/updates") in loopback.max_calls


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 503])
async def test_real_http_provider_error_has_safe_max_reply_and_no_partial_history(loopback, status):
    async with loopback.client() as client, loopback.bot() as bot:
        assistant = ChatAssistant(client)
        dp = Dispatcher()
        dp.include_router(create_ai_router(assistant, bot_id=9, allowed_user_ids={7}))
        loopback.gateway_status = status
        await dp.feed_update(bot, Update(**message("/ai hello")))
        reply = await asyncio.wait_for(loopback.outgoing.get(), timeout=2)
        assert "недоступен" in reply["text"]
        assert "offline-secret" not in json.dumps(reply)
        assert assistant.history(ConversationKey(9, 11, 7)) == []
        assert len(loopback.gateway_calls) == 1
        loopback.gateway_status = 200
        await dp.feed_update(bot, Update(**message("/ai recover")))
        assert (await loopback.outgoing.get())["text"] == "7"
        assert len(assistant.history(ConversationKey(9, 11, 7))) == 2


async def test_real_http_cancellation_and_busy_reset_are_clean(loopback):
    async with loopback.client() as client, loopback.bot() as bot:
        assistant = ChatAssistant(client, max_pending_per_conversation=1)
        dp = Dispatcher()
        dp.include_router(create_ai_router(assistant, bot_id=9, allowed_user_ids={7}))
        loopback.block_gateway = True
        task = asyncio.create_task(dp.feed_update(bot, Update(**message("/ai blocked"))))
        try:
            await asyncio.wait_for(loopback.gateway_started.wait(), timeout=2)
            await dp.feed_update(bot, Update(**message("/ai_reset")))
            reply = await asyncio.wait_for(loopback.outgoing.get(), timeout=2)
            assert "занят" in reply["text"]
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert assistant.history(ConversationKey(9, 11, 7)) == []
            assert assistant._conversations[ConversationKey(9, 11, 7)].users == 0
            assert client._semaphore._value == 4
            assert loopback.outgoing.empty()
        finally:
            loopback.gateway_release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
