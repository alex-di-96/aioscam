"""
Regression tests for the 0.3.0 review — WebApp auth, fail guard, SSE,
webhook delivery, signed contacts, polls, deep links, database file
permissions, formatting helpers and the AI branch.

All tests are offline; AI tests use fake clients, no provider is called.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import stat
import time
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from aioscam import Bot, Dispatcher
from aioscam.ai import (
    AICompletion,
    AIQuotaError,
    AIUsageLimiter,
    ChatAssistant,
    ConversationKey,
    SQLiteHistoryStore,
    create_ai_router,
)
from aioscam.client.response import Response
from aioscam.db import Database
from aioscam.enums import MarkupType, ParseMode
from aioscam.polls import PollManager
from aioscam.types.attachment import Contact, parse_attachment
from aioscam.types.message import MessageEntity
from aioscam.types.update import Update
from aioscam.utils import formatting
from aioscam.utils.deep_linking import create_deep_link, create_webapp_deep_link
from aioscam.webapp import EventStreamManager
from aioscam.webapp.aiohttp import WebAppFailGuard, WebAppMiddleware, client_address, cors_middleware
from aioscam.webapp.failguard import parse_trusted_proxies
from aioscam.webhook.aiohttp import AiohttpWebhookHandler

BOT_TOKEN = "test-bot-token"


def _init_data(extra=None, token=BOT_TOKEN, auth_date=None) -> str:
    """A correctly signed initData string."""
    params = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "q1",
        "user": json.dumps({"id": 42, "first_name": "Ann"}),
    }
    params.update(extra or {})
    check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(params)


def _api_app(**middleware_kwargs) -> web.Application:
    async def me(request):
        return web.json_response({"user_id": request["webapp_init_data"].user.id})

    app = web.Application(middlewares=[WebAppMiddleware(bot_token=BOT_TOKEN, **middleware_kwargs)])
    app.router.add_get("/api/me", me)
    return app


# ═══════════════════════════ WebApp auth responses ══════════════════════════

class TestAuthErrorBodyDoesNotReflectInput:
    """
    The 401 body used to contain str(exc): server-side hints and, for parse
    errors, the attacker-supplied parameter name. A frontend that put the
    error into innerHTML executed it.
    """

    @pytest.mark.asyncio
    async def test_duplicate_parameter_name_is_not_echoed(self):
        payload = "<img src=x onerror=alert(1)>"
        async with TestClient(TestServer(_api_app())) as client:
            resp = await client.get("/api/me", params=[("initData", f"{payload}=1&{payload}=2&hash=x")])
            body, text = await resp.json(), await resp.text()
        assert resp.status == 401
        assert body == {"ok": False, "error": "initData is malformed", "code": "malformed"}
        assert "onerror" not in text and "<img" not in text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("raw,code", [
        (lambda: _init_data(token="another-bot"), "invalid_signature"),
        (lambda: _init_data(auth_date=int(time.time()) - 10 * 86400), "expired"),
        (lambda: "auth_date=1&user=%7B%7D", "malformed"),  # no hash
    ])
    async def test_stable_codes_and_no_server_hints(self, raw, code):
        async with TestClient(TestServer(_api_app())) as client:
            resp = await client.get("/api/me", headers={"X-Webapp-Init-Data": raw()})
            body, text = await resp.json(), await resp.text()
        assert resp.status == 401 and body["code"] == code
        assert "MAX_BOT_TOKEN" not in text and "max_age" not in text and "—" not in text

    @pytest.mark.asyncio
    async def test_missing_init_data_still_looks_like_an_unknown_route(self):
        async with TestClient(TestServer(_api_app())) as client:
            resp = await client.get("/api/me")
            assert resp.status == 404 and (await resp.json()) == {"ok": False, "error": "Not Found"}

    @pytest.mark.asyncio
    async def test_valid_init_data_passes(self):
        async with TestClient(TestServer(_api_app())) as client:
            resp = await client.get("/api/me", headers={"X-Webapp-Init-Data": _init_data()})
            assert resp.status == 200 and (await resp.json()) == {"user_id": 42}

    def test_exception_text_never_quotes_received_values(self):
        from aioscam.webapp import WebAppParseError, validate_init_data

        # Correctly signed, so validation reaches the auth_date check.
        with pytest.raises(WebAppParseError) as excinfo:
            validate_init_data(_init_data(auth_date="<script>alert(1)</script>"), BOT_TOKEN)
        assert "script" not in str(excinfo.value)
        with pytest.raises(WebAppParseError) as excinfo:
            validate_init_data("<b>=1&<b>=2&hash=x", BOT_TOKEN)
        assert "<b>" not in str(excinfo.value)


class TestCors:
    @pytest.mark.asyncio
    async def test_disallowed_origin_gets_no_grant_and_vary_is_set(self):
        async def ok(request):
            return web.json_response({})

        app = web.Application(middlewares=[cors_middleware(allow_origins=["https://app.example"])])
        app.router.add_get("/x", ok)
        app.router.add_route("OPTIONS", "/x", ok)
        async with TestClient(TestServer(app)) as client:
            denied = await client.options("/x", headers={"Origin": "https://evil.example"})
            allowed = await client.get("/x", headers={"Origin": "https://app.example"})
        assert "Access-Control-Allow-Origin" not in denied.headers
        assert denied.headers["Vary"] == "Origin"
        assert allowed.headers["Access-Control-Allow-Origin"] == "https://app.example"


# ═══════════════════════════ fail guard ═════════════════════════════════════

def _request(remote, forwarded=None, real_ip=None):
    headers = {}
    if forwarded:
        headers["X-Forwarded-For"] = forwarded
    if real_ip:
        headers["X-Real-IP"] = real_ip
    return MagicMock(remote=remote, headers=headers)


class TestClientAddress:
    def test_forwarding_headers_are_ignored_without_trusted_proxies(self):
        assert client_address(_request("203.0.113.7", forwarded="1.2.3.4")) == "203.0.113.7"

    def test_client_is_the_first_untrusted_hop_from_the_right(self):
        proxies = parse_trusted_proxies(["127.0.0.1", "10.0.0.0/8"])
        request = _request("127.0.0.1", forwarded="6.6.6.6, 198.51.100.9, 10.1.2.3")
        # "6.6.6.6" was prepended by the client itself and must not be believed.
        assert client_address(request, proxies) == "198.51.100.9"

    def test_untrusted_peer_cannot_use_forwarding_headers(self):
        proxies = parse_trusted_proxies(["127.0.0.1"])
        assert client_address(_request("203.0.113.7", forwarded="1.2.3.4"), proxies) == "203.0.113.7"

    def test_real_ip_fallback(self):
        proxies = parse_trusted_proxies(["127.0.0.1"])
        assert client_address(_request("127.0.0.1", real_ip="198.51.100.9"), proxies) == "198.51.100.9"

    def test_bad_proxy_spec_is_rejected(self):
        with pytest.raises(ValueError):
            parse_trusted_proxies(["not-an-address"])


class TestFailGuardBehindProxy:
    @pytest.mark.asyncio
    async def test_one_offender_does_not_ban_other_users(self):
        guard = WebAppFailGuard(max_failures=3, window=60, ban_seconds=300)
        app = _api_app(fail_guard=guard, trusted_proxies=["127.0.0.1", "::1"])
        async with TestClient(TestServer(app)) as client:
            for _ in range(5):
                await client.get("/api/me", headers={"X-Webapp-Init-Data": "junk", "X-Forwarded-For": "198.51.100.66"})
            banned = await client.get(
                "/api/me", headers={"X-Webapp-Init-Data": _init_data(), "X-Forwarded-For": "198.51.100.66"},
            )
            honest = await client.get(
                "/api/me", headers={"X-Webapp-Init-Data": _init_data(), "X-Forwarded-For": "198.51.100.77"},
            )
        assert banned.status == 404
        assert honest.status == 200  # shared the proxy address with the offender

    @pytest.mark.asyncio
    async def test_missing_proxy_configuration_is_reported_once(self, caplog):
        guard = WebAppFailGuard(max_failures=50)
        async with TestClient(TestServer(_api_app(fail_guard=guard))) as client:
            with caplog.at_level(logging.WARNING, logger="aioscam"):
                for _ in range(3):
                    await client.get("/api/me", headers={"X-Webapp-Init-Data": "junk", "X-Forwarded-For": "1.2.3.4"})
        assert caplog.text.count("trusted_proxies") == 2  # one record naming the option twice


class TestFailGuardMemory:
    def test_tracked_addresses_are_bounded(self):
        guard = WebAppFailGuard(max_failures=100, max_tracked=50)
        for i in range(5000):
            guard.record_failure(f"10.{i // 65536}.{(i // 256) % 256}.{i % 256}")
        assert len(guard._failures) <= 50

    def test_ban_table_is_bounded(self):
        guard = WebAppFailGuard(max_failures=1, ban_seconds=300, max_tracked=20)
        for i in range(500):
            guard.record_failure(f"10.0.{i // 256}.{i % 256}")
        assert len(guard._banned_until) <= 20


# ═══════════════════════════ SSE ════════════════════════════════════════════

class TestEventStreamLimits:
    @pytest.mark.asyncio
    async def test_stalled_client_cannot_grow_memory(self):
        manager = EventStreamManager(queue_size=3)
        queue = manager._connect(1)
        for i in range(100):
            await manager.publish(1, "tick", {"i": i})
        assert queue.qsize() == 3
        assert [queue.get_nowait()["data"]["i"] for _ in range(3)] == [97, 98, 99]  # newest kept

    @pytest.mark.asyncio
    async def test_publish_never_blocks_on_a_full_queue(self):
        manager = EventStreamManager(queue_size=1)
        manager._connect(1)
        await asyncio.wait_for(manager.broadcast("e", {}), timeout=1)
        await asyncio.wait_for(manager.broadcast("e", {}), timeout=1)

    def test_per_user_limit_evicts_the_oldest_stream(self):
        from aioscam.webapp.events import _CLOSE

        manager = EventStreamManager(max_connections_per_user=2)
        first, second, third = manager._connect(1), manager._connect(1), manager._connect(1)
        assert manager.connection_count(1) == 2
        assert first.get_nowait() is _CLOSE  # told to end
        assert second.empty() and third.empty()

    @pytest.mark.asyncio
    async def test_global_limit_turns_new_subscribers_away(self):
        manager = EventStreamManager(max_connections=1)
        manager._connect(1)

        async def events(request):
            return await manager.stream(request, user_id=2)

        app = web.Application()
        app.router.add_get("/events", events)
        async with TestClient(TestServer(app)) as client:
            resp = await client.get("/events")
            assert resp.status == 503 and resp.headers["Retry-After"] == "30"

    @pytest.mark.asyncio
    async def test_event_name_cannot_inject_sse_fields(self):
        from aioscam.webapp.events import _send_sse

        response = MagicMock()
        response.write = AsyncMock()
        await _send_sse(response, "msg\ndata: forged", {"a": 1})
        wire = response.write.call_args.args[0].decode()
        assert wire.count("\ndata: ") == 1


# ═══════════════════════════ webhook ════════════════════════════════════════

def _webhook_request(body, headers=None):
    request = MagicMock()
    request.headers = headers or {}
    request.remote = "127.0.0.1"
    request.json = AsyncMock(return_value=body)
    return request


class TestWebhookDelivery:
    @pytest.mark.asyncio
    async def test_slow_handler_is_acknowledged_before_max_gives_up(self):
        finished = asyncio.Event()

        async def slow_feed(bot, update):
            await asyncio.sleep(0.2)
            finished.set()

        dp = Dispatcher()
        dp.feed_update = slow_feed
        handler = AiohttpWebhookHandler(Bot(token="t"), dp, secret_token="secret1", ack_timeout=0.05)
        response = await handler.handle(_webhook_request(
            {"update_type": "bot_started", "timestamp": 1}, {"X-Max-Bot-Api-Secret": "secret1"},
        ))
        assert response.status == 200 and not finished.is_set()
        await asyncio.wait_for(finished.wait(), timeout=2)  # keeps running in the background

    @pytest.mark.asyncio
    async def test_missing_secret_is_reported(self, caplog):
        with caplog.at_level(logging.WARNING, logger="aioscam"):
            AiohttpWebhookHandler(Bot(token="t"), Dispatcher())
        assert "no secret_token" in caplog.text

    @pytest.mark.asyncio
    async def test_secret_with_a_form_max_rejects_is_reported(self, caplog):
        with caplog.at_level(logging.WARNING, logger="aioscam"):
            AiohttpWebhookHandler(Bot(token="t"), Dispatcher(), secret_token="has space")
        assert "does not match" in caplog.text

    @pytest.mark.asyncio
    async def test_wrong_secret_is_rejected_before_the_body_is_read(self):
        handler = AiohttpWebhookHandler(Bot(token="t"), Dispatcher(), secret_token="secret1")
        request = _webhook_request({"update_type": "bot_started"}, {"X-Max-Bot-Api-Secret": "secret2"})
        response = await handler.handle(request)
        assert response.status == 401
        request.json.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_parse_failure_log_has_no_update_content(self, caplog):
        handler = AiohttpWebhookHandler(Bot(token="t"), Dispatcher(), secret_token="secret1")
        body = {"update_type": "message_created", "message": {"body": {"markup": [{"type": "x", "тел": "+79995556677"}]}}}
        with caplog.at_level(logging.INFO, logger="aioscam"):
            response = await handler.handle(_webhook_request(body, {"X-Max-Bot-Api-Secret": "secret1"}))
        assert response.status == 200
        assert "could not be parsed" in caplog.text and "+79995556677" not in caplog.text


# ═══════════════════════════ contacts / markup / video ══════════════════════

VCF = "BEGIN:VCARD\r\nVERSION:3.0\r\nPRODID:ez-vcard 0.10.3\r\nTEL;TYPE=cell:79990000000\r\nFN:Ivan Ivanov\r\nEND:VCARD\r\n"


def _contact(vcf=VCF, user_id=7, sign_with=BOT_TOKEN, **payload):
    data = {"vcf_info": vcf, "max_info": {"user_id": user_id, "first_name": "Ivan"}}
    if sign_with:
        data["hash"] = hmac.new(sign_with.encode(), vcf.encode(), hashlib.sha256).hexdigest()
    data.update(payload)
    return parse_attachment({"type": "contact", "payload": data})


class TestSignedContact:
    """request_contact: payload.hash == HMAC-SHA256(bot_token, vcf_info) — MAX documentation."""

    def test_fields_are_read_from_the_vcard(self):
        contact = _contact()
        assert isinstance(contact, Contact)
        assert (contact.phone, contact.full_name, contact.user_id) == ("79990000000", "Ivan Ivanov", 7)

    def test_contact_signed_for_this_bot_and_sent_by_its_owner_is_verified(self):
        assert _contact().verify(BOT_TOKEN, sender_id=7)

    def test_contact_without_a_hash_is_never_verified(self):
        # Shared through the attach menu or forwarded from the phone book.
        assert not _contact(sign_with=None).verify(BOT_TOKEN, sender_id=7)

    def test_contact_signed_for_another_bot_is_rejected(self):
        assert not _contact(sign_with="another-bot-token").verify(BOT_TOKEN, sender_id=7)

    def test_tampered_phone_is_rejected(self):
        forged = _contact()
        forged.payload["vcf_info"] = VCF.replace("79990000000", "79991234567")
        assert not forged.verify(BOT_TOKEN, sender_id=7)

    def test_somebody_elses_signed_contact_is_rejected(self):
        # User 8 relays the contact that user 7 legitimately shared.
        assert not _contact(user_id=7).verify(BOT_TOKEN, sender_id=8)

    def test_double_escaped_line_breaks_and_uppercase_hex_are_accepted(self):
        escaped = VCF.replace("\r\n", "\\r\\n")
        contact = parse_attachment({"type": "contact", "payload": {
            "vcf_info": escaped,
            "hash": hmac.new(BOT_TOKEN.encode(), VCF.encode(), hashlib.sha256).hexdigest().upper(),
        }})
        assert contact.is_signed_by(BOT_TOKEN)

    def test_empty_token_never_verifies(self):
        assert not _contact().is_signed_by("")


class TestMarkupAndVideo:
    def test_entity_offsets_are_utf16_code_units(self):
        text = "😀😀 привет"
        entity = MessageEntity(**{"type": "strong", "from": 5, "length": 6})
        assert entity.extract(text) == "привет"
        assert text[5:11] != "привет"  # the naive slice is wrong after emoji

    def test_mention_fields_and_official_type_names(self):
        entity = MessageEntity(**{"type": "user_mention", "from": 0, "length": 4, "user_id": 99, "user_link": "@ann"})
        assert (entity.user_id, entity.user_link) == (99, "@ann")
        assert entity.type == MarkupType.USER_MENTION

    def test_markup_is_available_on_an_incoming_message(self):
        update = Update(update_type="message_created", timestamp=1, message={
            "recipient": {"chat_id": 1},
            "body": {"text": "see link", "markup": [{"type": "link", "from": 4, "length": 4, "url": "https://e.example"}]},
        })
        entity = update.message.body.entities[0]
        assert entity.extract(update.message.body.text) == "link" and entity.url == "https://e.example"

    def test_video_type(self):
        assert parse_attachment({"type": "video", "payload": {}, "video_type": "video_message"}).is_video_message
        assert not parse_attachment({"type": "video", "payload": {}}).is_video_message


# ═══════════════════════════ formatting ═════════════════════════════════════

class TestFormatting:
    def test_official_markdown_syntax(self):
        assert formatting.TextFormat.underline("x") == "++x++"
        assert formatting.TextFormat.highlight("x") == "^^x^^"
        assert formatting.TextFormat.heading("x") == "# x"
        assert formatting.TextFormat.quote("a\nb") == "> a\n> b"
        assert formatting.Mention("Иван Иванов", 5) == "[Иван Иванов](max://user/5)"

    def test_escape_html(self):
        assert formatting.escape_html('<a href="x">&</a>') == "&lt;a href=&quot;x&quot;&gt;&amp;&lt;/a&gt;"

    @pytest.mark.parametrize("fmt,default,expected", [
        (None, ParseMode.HTML, "html"),
        ("none", ParseMode.HTML, None),
        (ParseMode.NONE, ParseMode.MARKDOWN, None),
        ("markdown", None, "markdown"),
        (None, None, None),
        (None, ParseMode.NONE, None),
    ])
    def test_resolve_format(self, fmt, default, expected):
        assert formatting.resolve_format(fmt, default) == expected


# ═══════════════════════════ polls ══════════════════════════════════════════

def _poll_bot():
    bot = MagicMock()
    bot.send_message = AsyncMock(return_value={"message": {"body": {"mid": "mid.1"}}})
    bot.edit_message = AsyncMock(return_value={})
    bot.send_callback = AsyncMock(return_value={})
    return bot


def _vote(bot, poll_id, action, user_id=10, chat_id=1):
    event = MagicMock()
    event.bot, event.user_id, event.chat_id = bot, user_id, chat_id
    event.callback_data, event.callback_id = f"apoll:{poll_id}:{action}", "cb"
    event.from_user = {"first_name": "*Bold*", "last_name": "[x](https://evil.example)"}
    return event


@pytest.fixture
async def polls(tmp_path):
    manager = PollManager(tmp_path / "polls.db")
    await manager.start()
    yield manager
    await manager.close()


class TestPollHardening:
    @pytest.mark.asyncio
    async def test_user_written_poll_text_is_sent_as_plain_text(self, polls):
        bot = _poll_bot()
        poll_id = await polls.send_poll(bot, 1, "**Q** [x](https://evil.example)", ["<b>A</b>", "B"], visibility="pub")
        assert bot.send_message.call_args.kwargs["format"] == "none"
        await polls._on_vote(_vote(bot, poll_id, 0))
        assert bot.edit_message.call_args.kwargs["format"] == "none"

    @pytest.mark.asyncio
    async def test_vote_from_another_chat_is_not_counted(self, polls):
        bot = _poll_bot()
        poll_id = await polls.send_poll(bot, 1, "Q?", ["A", "B"])
        await polls._on_vote(_vote(bot, poll_id, 0, chat_id=999))
        assert (await polls.results(poll_id))["total_voters"] == 0
        await polls._on_vote(_vote(bot, poll_id, 0, chat_id=1))
        assert (await polls.results(poll_id))["total_voters"] == 1

    @pytest.mark.asyncio
    async def test_poll_cannot_be_closed_from_another_chat_even_by_its_creator(self, polls):
        bot = _poll_bot()
        poll_id = await polls.send_poll(bot, 1, "Q?", ["A", "B"], creator_id=10)
        await polls._on_vote(_vote(bot, poll_id, "close", user_id=10, chat_id=999))
        assert (await polls.results(poll_id))["closed"] == 0


# ═══════════════════════════ deep links ═════════════════════════════════════

class TestDeepLinks:
    def test_start_payload_within_the_limit(self):
        assert create_deep_link("my_bot", "ref_1") == "https://max.ru/my_bot?start=ref_1"
        create_deep_link("my_bot", "x" * 128)

    def test_start_payload_over_128_characters_is_refused(self):
        # MAX would silently drop it, and the bot would see a start without payload.
        with pytest.raises(ValueError, match="128"):
            create_deep_link("my_bot", "x" * 129)

    def test_webapp_link(self):
        assert create_webapp_deep_link("my_bot", "order_42") == "https://max.ru/my_bot?startapp=order_42"
        assert create_webapp_deep_link("my_bot") == "https://max.ru/my_bot?startapp"

    @pytest.mark.parametrize("payload", ["x" * 513, "has space", "кириллица", "a=b"])
    def test_webapp_payload_rules(self, payload):
        with pytest.raises(ValueError):
            create_webapp_deep_link("my_bot", payload)


# ═══════════════════════════ database file ══════════════════════════════════

class TestDatabaseFilePermissions:
    @pytest.mark.asyncio
    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    async def test_new_database_is_private_to_its_owner(self, tmp_path):
        path = tmp_path / "state" / "bot.db"
        db = Database.open(path)
        try:
            await db.execute("CREATE TABLE t (x)")
        finally:
            await db.close()
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700

    @pytest.mark.asyncio
    @pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
    async def test_existing_directory_keeps_its_permissions(self, tmp_path):
        shared = tmp_path / "shared"
        shared.mkdir(mode=0o755)
        os.chmod(shared, 0o755)
        db = Database.open(shared / "bot.db")
        try:
            await db.execute("CREATE TABLE t (x)")
        finally:
            await db.close()
        assert stat.S_IMODE(os.stat(shared).st_mode) == 0o755


# ═══════════════════════════ AI branch ══════════════════════════════════════

class _FakeAI:
    """Stands in for OpenAIChat: records prompts, returns scripted completions."""

    def __init__(self, *completions):
        self.completions = list(completions)
        self.calls = []

    async def complete_detailed(self, messages):
        self.calls.append([dict(m) for m in messages])
        item = self.completions.pop(0) if self.completions else AICompletion(text="ok")
        if isinstance(item, Exception):
            raise item
        return item

    async def complete(self, messages):
        return (await self.complete_detailed(messages)).text


KEY = ConversationKey(bot_id=1, chat_id=10, user_id=42)


class TestUsageLimiter:
    def test_per_minute_limit_and_retry_after(self):
        now = [1000.0]
        limiter = AIUsageLimiter(per_minute=2, per_day=None, clock=lambda: now[0])
        limiter.check(42)
        now[0] += 10
        limiter.check(42)
        with pytest.raises(AIQuotaError) as excinfo:
            limiter.check(42)
        assert 49 <= excinfo.value.retry_after <= 50
        now[0] += 51
        limiter.check(42)  # the first request left the window

    def test_users_are_limited_independently(self):
        limiter = AIUsageLimiter(per_minute=1, per_day=None)
        limiter.check(1)
        limiter.check(2)
        with pytest.raises(AIQuotaError):
            limiter.check(1)

    def test_refused_requests_do_not_extend_the_wait(self):
        now = [0.0]
        limiter = AIUsageLimiter(per_minute=1, per_day=None, clock=lambda: now[0])
        limiter.check(1)
        for _ in range(100):
            now[0] += 0.5
            with pytest.raises(AIQuotaError):
                limiter.check(1)
            if now[0] >= 59:
                break
        now[0] = 61
        limiter.check(1)

    def test_daily_limit(self):
        now = [0.0]
        limiter = AIUsageLimiter(per_minute=None, per_day=3, clock=lambda: now[0])
        for _ in range(3):
            limiter.check(7)
            now[0] += 3600
        assert limiter.remaining_today(7) == 0
        with pytest.raises(AIQuotaError):
            limiter.check(7)
        now[0] = 86400 + 1
        limiter.check(7)

    def test_memory_is_bounded(self):
        limiter = AIUsageLimiter(per_minute=5, per_day=None, max_users=10)
        for user in range(1000):
            limiter.check(user)
        assert len(limiter._starts) == 10

    @pytest.mark.parametrize("kwargs", [{"per_minute": 0}, {"per_day": -1}, {"per_minute": 1.5}, {"max_users": 0}])
    def test_invalid_configuration(self, kwargs):
        with pytest.raises(ValueError):
            AIUsageLimiter(**kwargs)


class TestHistoryStore:
    @pytest.mark.asyncio
    async def test_history_survives_a_restart(self, tmp_path):
        path = tmp_path / "bot.db"
        store = SQLiteHistoryStore(path)
        first = ChatAssistant(_FakeAI(AICompletion(text="7")), history_store=store)
        await first.ask(KEY, "Запомни число 7")
        await store.close()

        store = SQLiteHistoryStore(path)  # a new process
        ai = _FakeAI(AICompletion(text="14"))
        second = ChatAssistant(ai, history_store=store)
        assert await second.ask(KEY, "Умножь на 2") == "14"
        sent = [m["content"] for m in ai.calls[0]]
        assert "Запомни число 7" in sent and "7" in sent
        await store.close()

    @pytest.mark.asyncio
    async def test_reset_removes_stored_history(self, tmp_path):
        store = SQLiteHistoryStore(tmp_path / "bot.db")
        assistant = ChatAssistant(_FakeAI(), history_store=store)
        await assistant.ask(KEY, "hello")
        assert await store.load(KEY)
        await assistant.reset(KEY)
        assert await store.load(KEY) == []
        await store.close()

    @pytest.mark.asyncio
    async def test_reset_works_for_a_conversation_known_only_to_the_store(self, tmp_path):
        store = SQLiteHistoryStore(tmp_path / "bot.db")
        await store.save(KEY, [{"role": "user", "content": "old"}, {"role": "assistant", "content": "reply"}])
        assistant = ChatAssistant(_FakeAI(), history_store=store)  # empty memory after a restart
        await assistant.reset(KEY)
        assert await store.load(KEY) == []
        await store.close()

    @pytest.mark.asyncio
    async def test_expired_history_is_ignored_and_purged(self, tmp_path, monkeypatch):
        store = SQLiteHistoryStore(tmp_path / "bot.db", ttl=100)
        await store.save(KEY, [{"role": "user", "content": "old"}, {"role": "assistant", "content": "reply"}])
        real_time = time.time
        monkeypatch.setattr("aioscam.ai.store.time.time", lambda: real_time() + 1000)
        assert await store.load(KEY) == []
        assert await store.purge_expired() == 1
        await store.close()

    @pytest.mark.asyncio
    async def test_failed_generation_is_not_persisted(self, tmp_path):
        from aioscam.ai import AIRequestError

        store = SQLiteHistoryStore(tmp_path / "bot.db")
        assistant = ChatAssistant(_FakeAI(AIRequestError("boom")), history_store=store)
        with pytest.raises(AIRequestError):
            await assistant.ask(KEY, "hello")
        assert await store.load(KEY) == []
        await store.close()

    @pytest.mark.asyncio
    async def test_broken_store_does_not_break_answers(self):
        store = MagicMock()
        store.load = AsyncMock(side_effect=RuntimeError("disk full"))
        store.save = AsyncMock(side_effect=RuntimeError("disk full"))
        assistant = ChatAssistant(_FakeAI(AICompletion(text="still works")), history_store=store)
        assert await assistant.ask(KEY, "hello") == "still works"

    @pytest.mark.asyncio
    async def test_history_shares_the_bot_database_with_other_components(self, tmp_path):
        path = tmp_path / "bot.db"
        store, polls = SQLiteHistoryStore(path), PollManager(path)
        await store.start()
        await polls.start()
        assert store._db is polls._db
        await store.close()
        await polls.close()


class TestAssistantDetails:
    @pytest.mark.asyncio
    async def test_usage_and_finish_reason_are_exposed(self):
        completion = AICompletion(text="hi", finish_reason="stop", prompt_tokens=12, completion_tokens=3, model="m")
        assistant = ChatAssistant(_FakeAI(completion))
        result = await assistant.ask_detailed(KEY, "hello")
        assert (result.prompt_tokens, result.completion_tokens, result.truncated) == (12, 3, False)

    @pytest.mark.asyncio
    async def test_client_without_the_detailed_call_still_works(self):
        legacy = MagicMock(spec=["complete"])
        legacy.complete = AsyncMock(return_value="plain")
        assert await ChatAssistant(legacy).ask(KEY, "hello") == "plain"

    def test_truncated(self):
        assert AICompletion(text="x", finish_reason="length").truncated


def _ai_event(text="/ai привет", user_id=42, chat_id=10):
    update = Update(update_type="message_created", timestamp=1, message={
        "sender": {"user_id": user_id, "first_name": "U"},
        "recipient": {"chat_id": chat_id, "chat_type": "dialog"},
        "body": {"mid": "m1", "text": text},
    })
    bot = Bot(token="t", auto_telemetry=False)
    bot._client.request = AsyncMock(return_value=Response(ok=True, result={}))
    return bot, update


def _sent_texts(bot):
    return [
        call.kwargs["body"]["text"] for call in bot._client.request.call_args_list
        if call.args and call.args[0] == "/messages"
    ]


class TestAIRouter:
    @pytest.mark.asyncio
    async def test_quota_refusal_does_not_reach_the_provider(self):
        ai = _FakeAI()
        dp = Dispatcher()
        dp.include_router(create_ai_router(
            ChatAssistant(ai), bot_id=1, usage_limiter=AIUsageLimiter(per_minute=1, per_day=None), show_typing=False,
        ))
        bot, update = _ai_event()
        await dp._process_update(bot, update)
        await dp._process_update(bot, update)
        assert len(ai.calls) == 1  # the second generation was never started
        assert "Лимит запросов" in _sent_texts(bot)[-1]

    @pytest.mark.asyncio
    async def test_typing_indicator_is_shown_while_generating(self):
        dp = Dispatcher()
        dp.include_router(create_ai_router(ChatAssistant(_FakeAI()), bot_id=1))
        bot, update = _ai_event()
        await dp._process_update(bot, update)
        paths = [call.args[0] for call in bot._client.request.call_args_list]
        assert paths[0] == "/chats/10/actions" and "/messages" in paths

    @pytest.mark.asyncio
    async def test_typing_failure_does_not_lose_the_answer(self):
        from aioscam.exceptions import ForbiddenError

        dp = Dispatcher()
        dp.include_router(create_ai_router(ChatAssistant(_FakeAI(AICompletion(text="ответ"))), bot_id=1))
        bot, update = _ai_event()

        async def request(path, **kwargs):
            if path.endswith("/actions"):
                raise ForbiddenError("no rights")
            return Response(ok=True, result={})

        bot._client.request = AsyncMock(side_effect=request)
        await dp._process_update(bot, update)
        assert _sent_texts(bot) == ["ответ"]

    @pytest.mark.asyncio
    async def test_truncated_answer_is_marked(self):
        dp = Dispatcher()
        completion = AICompletion(text="начало ответа", finish_reason="length")
        dp.include_router(create_ai_router(ChatAssistant(_FakeAI(completion)), bot_id=1, show_typing=False))
        bot, update = _ai_event()
        await dp._process_update(bot, update)
        assert _sent_texts(bot)[0].startswith("начало ответа") and "обрезан" in _sent_texts(bot)[0]

    @pytest.mark.asyncio
    async def test_model_output_is_sent_without_markup_despite_a_bot_default(self):
        dp = Dispatcher()
        completion = AICompletion(text="<b>not markup</b> *either*")
        dp.include_router(create_ai_router(ChatAssistant(_FakeAI(completion)), bot_id=1, show_typing=False))
        bot, update = _ai_event()
        bot.parse_mode = ParseMode.HTML
        await dp._process_update(bot, update)
        body = [c.kwargs["body"] for c in bot._client.request.call_args_list if c.args[0] == "/messages"][0]
        assert "format" not in body

    def test_limiter_type_is_checked(self):
        with pytest.raises(TypeError):
            create_ai_router(ChatAssistant(_FakeAI()), bot_id=1, usage_limiter=object())
