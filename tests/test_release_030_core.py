"""
Regression tests for the 0.3.0 review — transport, filters, handlers,
middleware, dispatcher and Bot helpers.

Every test documents a defect that was reproduced before the fix, or a
contract taken from the official MAX documentation (November 2026).
All tests are offline: HTTP goes only to loopback test servers.
"""

import asyncio
import logging
import os
import stat
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from aioscam import Bot, Command, Dispatcher, F, Router
from aioscam.client import AioScamClient
from aioscam.client.client import _fit_upload_name
from aioscam.client.response import Response
from aioscam.dispatcher.event import EventContext
from aioscam.enums import ParseMode
from aioscam.exceptions import DownloadTooLargeError, RetryAfter
from aioscam.filters import AllFilter
from aioscam.limiter import RateLimitConfig, RateLimiter
from aioscam.middleware import CallbackAnswerMiddleware
from aioscam.types.update import Update


def _bot(result=None, **kwargs) -> Bot:
    """A Bot whose HTTP layer is replaced by a recording mock."""
    bot = Bot(token="test-token", auto_telemetry=False, **kwargs)
    bot._client.request = AsyncMock(return_value=Response(ok=True, result=result if result is not None else {}))
    return bot


class _Event:
    """Minimal event for router-level tests."""

    def __init__(self, text="hello"):
        self.text = text
        self.data = {}
        self.bot = "the-bot"


def _message_update(text="hi", chat_id=10, user_id=1, with_sender=True) -> Update:
    message = {"recipient": {"chat_id": chat_id, "chat_type": "dialog"}, "body": {"mid": "mid.1", "text": text}}
    if with_sender:
        message["sender"] = {"user_id": user_id, "first_name": "U"}
    return Update(update_type="message_created", timestamp=1, message=message)


def _callback_update(payload="go", callback_id="cb-1", chat_id=10, user_id=1) -> Update:
    return Update(
        update_type="message_callback",
        timestamp=1,
        callback={"callback_id": callback_id, "payload": payload, "user": {"user_id": user_id, "first_name": "U"}},
        message={"recipient": {"chat_id": chat_id, "chat_type": "dialog"}, "body": {"mid": "mid.kb", "text": "menu"}},
    )


# ═══════════════════════════ transport ══════════════════════════════════════

class TestTokenStaysOnTheApiHost:
    """The bot token is a bearer secret: it must not follow an absolute URL."""

    def test_token_sent_to_api_host(self):
        client = AioScamClient(token="secret", base_url="https://platform-api2.max.ru")
        assert client._auth_token_for("https://platform-api2.max.ru/messages", None) == "secret"

    @pytest.mark.parametrize("url", [
        "https://evil.example/collect",
        "http://platform-api2.max.ru/messages",          # downgraded scheme
        "https://platform-api2.max.ru:8443/messages",    # another port
        "https://platform-api2.max.ru.evil.example/x",   # look-alike host
    ])
    def test_token_withheld_from_any_other_origin(self, url, caplog):
        client = AioScamClient(token="secret", base_url="https://platform-api2.max.ru")
        # The level is set on the framework's own logger: another test may have
        # left it at ERROR, and then the warning would never reach caplog.
        with caplog.at_level(logging.WARNING, logger="aioscam"):
            assert client._auth_token_for(url, None) == ""
        assert "withheld" in caplog.text
        assert "secret" not in caplog.text

    @pytest.mark.asyncio
    async def test_foreign_absolute_url_receives_no_authorization_header(self):
        seen = {}

        async def collect(request):
            seen["authorization"] = request.headers.get("Authorization")
            return web.json_response({})

        app = web.Application()
        app.router.add_post("/collect", collect)
        async with TestServer(app) as server:
            client = AioScamClient(token="secret", base_url="https://platform-api2.max.ru")
            try:
                await client.request(str(server.make_url("/collect")))
            finally:
                await client.close()
        assert seen["authorization"] in (None, "")


class TestResponseHandling:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [200, 201, 202])
    async def test_any_2xx_is_success(self, status):
        async def created(request):
            return web.json_response({"id": 7}, status=status)

        app = web.Application()
        app.router.add_post("/x", created)
        async with TestServer(app) as server:
            client = AioScamClient(token="t", base_url=str(server.make_url("")).rstrip("/"))
            try:
                response = await client.request("/x")
            finally:
                await client.close()
        assert response.ok and response.result == {"id": 7}

    @pytest.mark.asyncio
    async def test_json_body_is_parsed_whatever_the_content_type(self):
        async def plain(request):
            return web.Response(text='{"marker": 5}', content_type="text/plain")

        app = web.Application()
        app.router.add_get("/x", plain)
        async with TestServer(app) as server:
            client = AioScamClient(token="t", base_url=str(server.make_url("")).rstrip("/"))
            try:
                from aioscam.enums import HttpMethod
                response = await client.request("/x", method=HttpMethod.GET)
            finally:
                await client.close()
        assert response.result == {"marker": 5}

    @pytest.mark.asyncio
    async def test_message_text_never_reaches_info_logs(self, caplog):
        async def accept(request):
            return web.json_response({"message": {}})

        app = web.Application()
        app.router.add_post("/messages", accept)
        async with TestServer(app) as server:
            client = AioScamClient(token="t", base_url=str(server.make_url("")).rstrip("/"))
            try:
                with caplog.at_level(logging.INFO, logger="aioscam"):
                    await client.request("/messages", body={"text": "паспорт 4010 123456, тел +79990001122"})
            finally:
                await client.close()
        assert "4010 123456" not in caplog.text
        assert "+79990001122" not in caplog.text


class TestDownloads:
    @staticmethod
    def _server(payload: bytes):
        async def media(request):
            return web.Response(body=payload)

        app = web.Application()
        app.router.add_get("/media", media)
        return TestServer(app)

    @pytest.mark.asyncio
    async def test_max_bytes_aborts_an_oversized_download_to_memory(self):
        async with self._server(b"x" * 300_000) as server:
            client = AioScamClient(token="t")
            try:
                with pytest.raises(DownloadTooLargeError):
                    await client.download_file_bytes(str(server.make_url("/media")), "tok", max_bytes=100_000)
            finally:
                await client.close()

    @pytest.mark.asyncio
    async def test_max_bytes_aborts_a_download_to_disk_and_leaves_no_partial_file(self, tmp_path):
        target = tmp_path / "big.bin"
        async with self._server(b"x" * 300_000) as server:
            client = AioScamClient(token="t")
            try:
                with pytest.raises(DownloadTooLargeError):
                    await client.download_file(str(target), str(server.make_url("/media")), "tok", max_bytes=1000)
            finally:
                await client.close()
        assert not target.exists()

    @pytest.mark.asyncio
    async def test_download_within_limit_is_written(self, tmp_path):
        target = tmp_path / "ok.bin"
        async with self._server(b"abc") as server:
            client = AioScamClient(token="t")
            try:
                status = await client.download_file(str(target), str(server.make_url("/media")), "tok", max_bytes=10)
            finally:
                await client.close()
        assert status == 200 and target.read_bytes() == b"abc"

    @pytest.mark.asyncio
    @pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="needs O_NOFOLLOW")
    async def test_download_does_not_write_through_a_planted_symlink(self, tmp_path):
        victim = tmp_path / "victim.txt"
        victim.write_text("precious")
        link = tmp_path / "aioscam_predictable.jpg"
        link.symlink_to(victim)
        async with self._server(b"overwritten") as server:
            client = AioScamClient(token="t")
            try:
                with pytest.raises(OSError):
                    await client.download_file(str(link), str(server.make_url("/media")), "tok")
            finally:
                await client.close()
        assert victim.read_text() == "precious"

    def test_make_temp_file_is_private_and_unpredictable(self, tmp_path):
        first = AioScamClient.make_temp_file(".jpg", directory=str(tmp_path))
        second = AioScamClient.make_temp_file(".jpg", directory=str(tmp_path))
        assert first != second and first.endswith(".jpg") and os.path.exists(first)
        assert stat.S_IMODE(os.stat(first).st_mode) == 0o600


class TestUploadFileName:
    """POST /uploads: a file name may hold at most 200 characters (MAX, November 2026)."""

    def test_short_name_is_untouched(self):
        assert _fit_upload_name("report.pdf") == "report.pdf"

    def test_long_name_is_cut_to_200_and_keeps_its_extension(self):
        fitted = _fit_upload_name("я" * 300 + ".pdf")
        assert len(fitted) == 200 and fitted.endswith(".pdf")

    @pytest.mark.asyncio
    async def test_upload_sends_the_fitted_name(self):
        seen = {}

        async def accept(request):
            part = await (await request.multipart()).next()
            seen["filename"] = part.filename
            await part.read()
            return web.json_response({"token": "tok"})

        app = web.Application()
        app.router.add_post("/upload", accept)
        async with TestServer(app) as server:
            client = AioScamClient(token="t")
            try:
                await client.upload_file_buffer(str(server.make_url("/upload")), b"data", "n" * 250 + ".bin", "file")
            finally:
                await client.close()
        assert len(seen["filename"]) == 200 and seen["filename"].endswith(".bin")


class TestRetryAfterCap:
    @pytest.mark.asyncio
    async def test_excessive_server_wait_is_raised_instead_of_slept(self, monkeypatch):
        slept = []

        async def fake_sleep(delay):
            slept.append(delay)

        monkeypatch.setattr("aioscam.limiter.limiter.asyncio.sleep", fake_sleep)
        limiter = RateLimiter(RateLimitConfig(retry_after_max=120))

        async def always_429():
            raise RetryAfter("slow down", retry_after=3600)

        with pytest.raises(RetryAfter):
            await limiter.execute(always_429)
        assert 3600 not in slept

    @pytest.mark.asyncio
    async def test_reasonable_server_wait_is_honoured_in_full(self, monkeypatch):
        slept = []

        async def fake_sleep(delay):
            slept.append(delay)

        monkeypatch.setattr("aioscam.limiter.limiter.asyncio.sleep", fake_sleep)
        limiter = RateLimiter(RateLimitConfig(retry_after_max=120))
        calls = 0

        async def once_429():
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RetryAfter("slow down", retry_after=7)
            return "ok"

        assert await limiter.execute(once_429) == "ok"
        assert 7 in slept

    def test_each_limiter_gets_its_own_default_config(self):
        assert RateLimiter().config is not RateLimiter().config


# ═══════════════════════════ filters ════════════════════════════════════════

class TestCallableFilters:
    """A plain function used as a filter was silently skipped: the handler ran for everyone."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("verdict,expected", [(False, []), (True, ["ran"])])
    async def test_async_callable_filter_decides(self, verdict, expected):
        router, hits = Router("t"), []

        async def is_admin(event):
            return verdict

        @router.message_created(is_admin)
        async def admin_only(event):
            hits.append("ran")

        await router.process_message(_Event())
        assert hits == expected

    @pytest.mark.asyncio
    async def test_sync_callable_and_lambda_filters(self):
        router, hits = Router("t"), []

        @router.message_created(lambda event: event.text == "secret")
        async def handler(event):
            hits.append(event.text)

        await router.process_message(_Event("hello"))
        await router.process_message(_Event("secret"))
        assert hits == ["secret"]

    @pytest.mark.asyncio
    async def test_callable_filter_returning_a_dict_injects_handler_arguments(self):
        router, got = Router("t"), {}

        def with_role(event):
            return {"role": "master"}

        @router.message_created(with_role)
        async def handler(event, role):
            got["role"] = role

        await router.process_message(_Event())
        assert got == {"role": "master"}

    @pytest.mark.parametrize("bad", ["start", 42, None, {"a": 1}])
    def test_unsupported_filter_is_rejected_at_registration(self, bad):
        router = Router("t")
        with pytest.raises(TypeError, match="Unsupported filter"):
            @router.message_created(bad)
            async def handler(event):
                pass

    def test_same_rejection_for_callback_and_event_handlers(self):
        router = Router("t")
        with pytest.raises(TypeError):
            router.callback_query("apoll:")(lambda event: None)
        with pytest.raises(TypeError):
            router.on_event("bot_started", 1)(lambda event: None)


class TestFilterCombinators:
    @pytest.mark.asyncio
    async def test_and_keeps_the_data_of_its_members(self):
        result = await (Command("buy") & AllFilter())(_Event("/buy 42"))
        assert result.passed and result.data == {"command": "buy", "command_args": "42"}

    @pytest.mark.asyncio
    async def test_combined_filter_delivers_command_args_to_the_handler(self):
        router, got = Router("t"), {}

        @router.message_created(Command("buy") & AllFilter())
        async def handler(event, command_args=None):
            got["args"] = command_args

        await router.process_message(_Event("/buy 42"))
        assert got == {"args": "42"}

    @pytest.mark.asyncio
    async def test_magic_filter_and_callable_inside_combinators(self):
        both = Command("buy") & F.text.endswith("42")
        assert (await both(_Event("/buy 42"))).passed
        assert not (await both(_Event("/buy 7"))).passed
        either = Command("a") | (lambda event: event.text == "x")
        assert (await either(_Event("x"))).passed
        assert not (await either(_Event("y"))).passed

    @pytest.mark.asyncio
    async def test_not_filter(self):
        assert (await (~Command("a"))(_Event("hello"))).passed
        assert not (await (~Command("a"))(_Event("/a"))).passed


# ═══════════════════════════ handlers ═══════════════════════════════════════

class TestHandlerArgumentBinding:
    @pytest.mark.asyncio
    async def test_first_parameter_need_not_be_called_event(self):
        router, got = Router("t"), []

        @router.message_created()
        async def handler(ctx):
            got.append(ctx)

        event = _Event()
        await router.process_message(event)
        assert got == [event]

    @pytest.mark.asyncio
    async def test_kwargs_receive_all_data_and_bot_is_injected(self):
        router, got = Router("t"), {}

        @router.message_created(Command("go"))
        async def handler(event, bot, **extra):
            got.update(bot=bot, extra=extra)

        await router.process_message(_Event("/go now"), {"state": "STATE"})
        assert got["bot"] == "the-bot"
        assert got["extra"] == {"state": "STATE", "command": "go", "command_args": "now"}

    @pytest.mark.asyncio
    async def test_state_only_handler_is_not_given_the_event_positionally(self):
        router, got = Router("t"), {}

        @router.message_created()
        async def handler(state):
            got["state"] = state

        await router.process_message(_Event(), {"state": "STATE"})
        assert got == {"state": "STATE"}

    @pytest.mark.asyncio
    async def test_data_parameter_is_passed_even_when_empty(self):
        router, got = Router("t"), {}

        @router.message_created()
        async def handler(event, data):
            got["data"] = data

        await router.process_message(_Event())
        assert got == {"data": {}}

    @pytest.mark.asyncio
    async def test_sync_handler_and_callable_object(self):
        router, got = Router("t"), []

        class Callable_:
            async def __call__(self, event):
                got.append("object")

        router.message_created(lambda event: event.text == "o")(Callable_())

        @router.message_created(lambda event: event.text == "s")
        def sync_handler(event):
            got.append("sync")

        await router.process_message(_Event("o"))
        await router.process_message(_Event("s"))
        assert got == ["object", "sync"]


# ═══════════════════════════ middleware ═════════════════════════════════════

class TestMiddlewareResultPassThrough:
    @pytest.mark.asyncio
    async def test_middleware_without_return_does_not_hide_sibling_routers(self):
        root, first, second = Router("root"), Router("first"), Router("second")
        root.include_router(first)
        root.include_router(second)
        hits = []

        @first.middleware()
        async def forgetful(event, handler):
            await handler(event)  # no "return"

        @second.message_created()
        async def handler(event):
            hits.append("second")

        await root.process_message(_Event())
        assert hits == ["second"]

    @pytest.mark.asyncio
    async def test_middleware_that_swallows_an_error_still_returns_none(self):
        router = Router("t")

        @router.middleware()
        async def swallow(event, handler):
            try:
                return await handler(event)
            except RuntimeError:
                return None

        @router.message_created()
        async def boom(event):
            raise RuntimeError("handler bug")

        assert await router.process_message(_Event()) is None

    @pytest.mark.asyncio
    async def test_blocking_middleware_stops_the_search(self):
        root, first, second = Router("root"), Router("first"), Router("second")
        root.include_router(first)
        root.include_router(second)
        hits = []

        @first.middleware()
        async def block(event, handler):
            return "blocked"

        @second.message_created()
        async def handler(event):
            hits.append("second")

        assert await root.process_message(_Event()) == "blocked"
        assert hits == []


# ═══════════════════════════ dispatcher ═════════════════════════════════════

class TestDispatcherConstruction:
    def test_works_when_the_token_is_only_passed_to_bot(self, monkeypatch):
        import aioscam.config as config

        monkeypatch.setattr(config, "_config", None)
        monkeypatch.setenv("MAX_BOT_TOKEN", "")
        Bot(token="explicit-token")
        Dispatcher()  # used to raise ValueError("MAX_BOT_TOKEN is not set!")

    def test_no_second_handler_when_the_application_configured_logging(self, monkeypatch):
        import aioscam.config as config

        framework_logger = logging.getLogger("aioscam.test_dup")
        monkeypatch.setattr(logging.getLogger(), "handlers", [logging.NullHandler()])
        config.setup_framework_logging("aioscam.test_dup")
        assert framework_logger.handlers == []

    def test_explicit_application_level_is_respected_without_aioscam_env(self, monkeypatch):
        import aioscam.config as config

        monkeypatch.delenv("AIOSCAM_ENV", raising=False)
        chosen = logging.getLogger("aioscam.test_level")
        chosen.setLevel(logging.INFO)
        config.setup_framework_logging("aioscam.test_level")
        assert chosen.level == logging.INFO


class TestEnvFileLoading:
    def test_minimal_dotenv_stub_does_not_break_loading(self, monkeypatch):
        import aioscam.config as config

        # Applications' tests replace dotenv with a stub that has only load_dotenv().
        monkeypatch.setattr(config, "load_dotenv", lambda: None)
        config._load_env_files()  # must not raise

    def test_env_next_to_the_package_is_not_loaded_for_another_project(self, monkeypatch, tmp_path):
        import aioscam.config as config

        checkout = tmp_path / "framework"
        (checkout / "aioscam").mkdir(parents=True)
        (checkout / ".env").write_text("MAX_BOT_TOKEN=framework-dev-token\n")
        project = tmp_path / "other_bot"
        project.mkdir()
        loaded = []
        monkeypatch.setattr(config, "__file__", str(checkout / "aioscam" / "config.py"))
        monkeypatch.setattr(config, "load_dotenv", lambda path=None: loaded.append(path))
        monkeypatch.setattr(config.Path, "cwd", classmethod(lambda cls: project))
        monkeypatch.delenv("AIOSCAM_NO_DOTENV", raising=False)
        config._load_env_files()
        assert loaded == []

    def test_env_of_the_running_project_is_loaded(self, monkeypatch, tmp_path):
        import aioscam.config as config

        project = tmp_path / "bot"
        (project / "sub").mkdir(parents=True)
        (project / ".env").write_text("X=1\n")
        loaded = []
        monkeypatch.setattr(config, "__file__", str(tmp_path / "site-packages" / "aioscam" / "config.py"))
        monkeypatch.setattr(config, "load_dotenv", lambda path=None: loaded.append(path))
        monkeypatch.setattr(config.Path, "cwd", classmethod(lambda cls: project / "sub"))
        monkeypatch.delenv("AIOSCAM_NO_DOTENV", raising=False)
        config._load_env_files()
        assert loaded == [project / ".env"]

    def test_opt_out(self, monkeypatch):
        import aioscam.config as config

        loaded = []
        monkeypatch.setattr(config, "load_dotenv", lambda path=None: loaded.append(path))
        monkeypatch.setenv("AIOSCAM_NO_DOTENV", "1")
        config._load_env_files()
        assert loaded == []


class _PollingBot:
    """A fake bot whose long poll blocks until cancelled, after serving queued batches."""

    auto_telemetry = False

    def __init__(self, batches=()):
        self._batches = list(batches)
        self.poll_started = asyncio.Event()

    async def get_subscriptions(self):
        return []

    async def get_updates(self, marker=None, limit=100, timeout=30):
        if timeout == 0:
            return {"updates": [], "marker": marker}
        if self._batches:
            return {"updates": self._batches.pop(0), "marker": (marker or 0) + 1}
        self.poll_started.set()
        await asyncio.sleep(3600)  # an idle long poll


def _raw_message(user_id, text, chat_id=None):
    return {
        "update_type": "message_created",
        "timestamp": 1,
        "message": {
            "sender": {"user_id": user_id, "first_name": "U"},
            "recipient": {"chat_id": chat_id or user_id * 10, "chat_type": "dialog"},
            "body": {"mid": f"m{user_id}{text}", "text": text},
        },
    }


class TestPollingLifecycle:
    @pytest.mark.asyncio
    async def test_stop_polling_interrupts_an_idle_long_poll(self):
        dp, bot = Dispatcher(), _PollingBot()
        task = asyncio.ensure_future(dp.start_polling(bot, timeout=30))
        await asyncio.wait_for(bot.poll_started.wait(), timeout=5)
        await dp.stop_polling()
        await asyncio.wait_for(task, timeout=2)  # used to take up to `timeout` seconds
        assert task.exception() is None

    @pytest.mark.asyncio
    async def test_cancelling_the_polling_task_still_propagates(self):
        dp, bot = Dispatcher(), _PollingBot()
        task = asyncio.ensure_future(dp.start_polling(bot))
        await asyncio.wait_for(bot.poll_started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_unparseable_update_is_skipped_without_logging_its_content(self, caplog):
        broken = {"update_type": "message_created", "message": {"body": {"markup": [{"type": "x", "секрет": "+79991112233"}]}}}
        dp, bot = Dispatcher(), _PollingBot([[broken, _raw_message(1, "ok")]])
        seen = []

        @dp.message_created()
        async def handler(event):
            seen.append(event.text)
            await dp.stop_polling()

        with caplog.at_level(logging.INFO, logger="aioscam"):
            await asyncio.wait_for(dp.start_polling(bot), timeout=5)
        assert seen == ["ok"]
        assert "could not be parsed" in caplog.text
        assert "+79991112233" not in caplog.text


class TestConcurrentUpdates:
    @pytest.mark.asyncio
    async def test_slow_user_does_not_delay_another_user(self):
        gate, order = asyncio.Event(), []
        dp = Dispatcher()
        bot = _PollingBot([[_raw_message(1, "slow")], [_raw_message(2, "fast")]])

        @dp.message_created()
        async def handler(event):
            if event.text == "slow":
                await gate.wait()
                order.append("slow")
            else:
                order.append("fast")
                gate.set()

        task = asyncio.ensure_future(dp.start_polling(bot, concurrent_updates=True))
        await asyncio.wait_for(bot.poll_started.wait(), timeout=5)
        await asyncio.sleep(0.05)
        await dp.stop_polling()
        await asyncio.wait_for(task, timeout=5)
        assert order == ["fast", "slow"]  # in the default mode "fast" would never start

    @pytest.mark.asyncio
    async def test_one_users_updates_keep_their_order_across_batches(self):
        order = []
        dp = Dispatcher()
        bot = _PollingBot([[_raw_message(1, "1")], [_raw_message(1, "2")], [_raw_message(1, "3")]])

        @dp.message_created()
        async def handler(event):
            # The first update is the slowest; ordering must survive anyway.
            await asyncio.sleep({"1": 0.05, "2": 0.02, "3": 0}[event.text])
            order.append(event.text)

        task = asyncio.ensure_future(dp.start_polling(bot, concurrent_updates=True))
        await asyncio.wait_for(bot.poll_started.wait(), timeout=5)
        await dp.stop_polling()
        await asyncio.wait_for(task, timeout=5)  # shutdown waits for in-flight handlers
        assert order == ["1", "2", "3"]

    @pytest.mark.asyncio
    async def test_handlers_outliving_the_shutdown_timeout_are_cancelled(self):
        cancelled = []
        dp = Dispatcher()
        bot = _PollingBot([[_raw_message(1, "stuck")]])

        @dp.message_created()
        async def handler(event):
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        task = asyncio.ensure_future(dp.start_polling(bot, concurrent_updates=True, shutdown_timeout=0.05))
        await asyncio.wait_for(bot.poll_started.wait(), timeout=5)
        await dp.stop_polling()
        await asyncio.wait_for(task, timeout=5)
        assert cancelled == [True]

    @pytest.mark.asyncio
    async def test_default_mode_still_finishes_a_batch_before_the_next_poll(self):
        order = []
        dp = Dispatcher()
        bot = _PollingBot([[_raw_message(1, "a")], [_raw_message(2, "b")]])

        @dp.message_created()
        async def handler(event):
            await asyncio.sleep(0.02 if event.text == "a" else 0)
            order.append(event.text)

        task = asyncio.ensure_future(dp.start_polling(bot))
        await asyncio.wait_for(bot.poll_started.wait(), timeout=5)
        await dp.stop_polling()
        await asyncio.wait_for(task, timeout=5)
        assert order == ["a", "b"]

    @pytest.mark.asyncio
    async def test_invalid_concurrency_limit_is_rejected(self):
        from aioscam.exceptions import DispatcherError

        with pytest.raises(DispatcherError):
            await Dispatcher().start_polling(_PollingBot(), concurrent_updates=True, max_concurrent_updates=0)


class TestSignalHandling:
    @pytest.mark.asyncio
    async def test_signal_handlers_are_installed_only_on_request_and_removed_after(self, monkeypatch):
        import signal

        loop = asyncio.get_running_loop()
        added, removed = [], []
        monkeypatch.setattr(loop, "add_signal_handler", lambda sig, cb: added.append((sig, cb)))
        monkeypatch.setattr(loop, "remove_signal_handler", lambda sig: removed.append(sig))

        dp, bot = Dispatcher(), _PollingBot()
        task = asyncio.ensure_future(dp.start_polling(bot, handle_signals=True))
        await asyncio.wait_for(bot.poll_started.wait(), timeout=5)
        assert {sig for sig, _ in added} == {signal.SIGINT, signal.SIGTERM}
        added[0][1]()  # deliver the "signal"
        await asyncio.wait_for(task, timeout=2)
        assert set(removed) == {signal.SIGINT, signal.SIGTERM}

    @pytest.mark.asyncio
    async def test_no_signal_handlers_by_default(self, monkeypatch):
        loop = asyncio.get_running_loop()
        added = []
        monkeypatch.setattr(loop, "add_signal_handler", lambda sig, cb: added.append(sig))
        dp, bot = Dispatcher(), _PollingBot()
        task = asyncio.ensure_future(dp.start_polling(bot))
        await asyncio.wait_for(bot.poll_started.wait(), timeout=5)
        await dp.stop_polling()
        await asyncio.wait_for(task, timeout=2)
        assert added == []


# ═══════════════════════════ event context ══════════════════════════════════

class TestEventContextHelpers:
    @pytest.mark.asyncio
    async def test_answer_works_for_a_channel_post_without_a_sender(self):
        bot = MagicMock()
        bot.send_message = AsyncMock(return_value={})
        context = EventContext(_message_update(with_sender=False, chat_id=-100), bot)
        await context.answer("hi")
        kwargs = bot.send_message.call_args.kwargs
        assert kwargs["chat_id"] == -100 and kwargs["user_id"] is None

    @pytest.mark.asyncio
    async def test_answer_without_any_destination_fails_clearly(self):
        context = EventContext(Update(update_type="something_new", timestamp=1), MagicMock())
        with pytest.raises(ValueError, match="neither chat_id nor user_id"):
            await context.answer("hi")

    @pytest.mark.asyncio
    async def test_reply_and_mid(self):
        bot = MagicMock()
        bot.send_message = AsyncMock(return_value={})
        context = EventContext(_message_update(), bot)
        assert context.mid == "mid.1"
        await context.reply("ok")
        assert bot.send_message.call_args.kwargs["reply_to_mid"] == "mid.1"

    @pytest.mark.asyncio
    async def test_answer_callback(self):
        bot = MagicMock()
        bot.send_callback = AsyncMock(return_value={})
        context = EventContext(_callback_update(callback_id="cb-9"), bot)
        await context.answer_callback("Готово")
        bot.send_callback.assert_awaited_once_with(callback_id="cb-9", notification="Готово", message=None)

    @pytest.mark.asyncio
    async def test_answer_callback_is_a_no_op_for_non_callback_events(self):
        bot = MagicMock()
        bot.send_callback = AsyncMock()
        assert await EventContext(_message_update(), bot).answer_callback() is None
        bot.send_callback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_hide_keyboard_passes_the_format_of_its_text(self):
        bot = MagicMock()
        bot.edit_message = AsyncMock(return_value={})
        await EventContext(_callback_update(), bot).hide_keyboard("<b>Готово</b>", format="html")
        assert bot.edit_message.call_args.kwargs["format"] == "html"
        assert bot.edit_message.call_args.kwargs["keyboard"] is None


class TestCallbackAnswerMiddleware:
    @staticmethod
    def _dispatcher_and_bot():
        dp = Dispatcher()
        dp.add_middleware(CallbackAnswerMiddleware())
        return dp, _bot()

    @pytest.mark.asyncio
    async def test_forgotten_callback_is_answered_automatically(self):
        dp, bot = self._dispatcher_and_bot()

        @dp.callback_query(F.callback_data == "go")
        async def handler(event):
            pass  # forgot to answer

        await dp._process_update(bot, _callback_update())
        paths = [call.args[0] for call in bot._client.request.call_args_list]
        assert paths == ["/answers"]

    @pytest.mark.asyncio
    async def test_answered_callback_is_not_answered_twice(self):
        dp, bot = self._dispatcher_and_bot()

        @dp.callback_query(F.callback_data == "go")
        async def handler(event):
            await event.answer_callback("Принято")

        await dp._process_update(bot, _callback_update())
        assert bot._client.request.call_count == 1
        assert bot._client.request.call_args.kwargs["body"] == {"notification": "Принято"}

    @pytest.mark.asyncio
    async def test_callback_is_answered_even_when_the_handler_raises(self):
        dp, bot = self._dispatcher_and_bot()

        @dp.callback_query(F.callback_data == "go")
        async def handler(event):
            raise RuntimeError("handler bug")

        await dp._process_update(bot, _callback_update())
        assert [call.args[0] for call in bot._client.request.call_args_list] == ["/answers"]

    @pytest.mark.asyncio
    async def test_messages_are_left_alone(self):
        dp, bot = self._dispatcher_and_bot()

        @dp.message_created()
        async def handler(event):
            pass

        await dp._process_update(bot, _message_update())
        bot._client.request.assert_not_called()


# ═══════════════════════════ bot helpers ════════════════════════════════════

class TestPlainFormatOverride:
    """format="none" must switch markup off even when the bot has a default parse_mode."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("plain", ["none", ParseMode.NONE])
    async def test_send_message_method_path(self, plain):
        bot = _bot(parse_mode=ParseMode.HTML)
        await bot.send_message(chat_id=1, text="<b>user text</b>", format=plain)
        assert "format" not in bot._client.request.call_args.kwargs["body"]

    @pytest.mark.asyncio
    async def test_send_message_generic_path(self):
        bot = _bot(parse_mode=ParseMode.MARKDOWN)
        await bot.send_message(chat_id=1, text="*x*", format="none", attachments=[{"type": "image", "payload": {}}])
        assert "format" not in bot._client.request.call_args.kwargs["body"]

    @pytest.mark.asyncio
    async def test_edit_message(self):
        bot = _bot(parse_mode=ParseMode.HTML)
        await bot.edit_message("mid", text="<b>x</b>", format="none")
        assert "format" not in bot._client.request.call_args.kwargs["body"]

    @pytest.mark.asyncio
    async def test_send_callback(self):
        bot = _bot(parse_mode=ParseMode.HTML)
        await bot.send_callback("cb", message="<b>x</b>", format="none")
        assert "format" not in bot._client.request.call_args.kwargs["body"]["message"]

    @pytest.mark.asyncio
    async def test_default_parse_mode_still_applies_when_format_is_omitted(self):
        bot = _bot(parse_mode=ParseMode.HTML)
        await bot.send_message(chat_id=1, text="<b>x</b>")
        assert bot._client.request.call_args.kwargs["body"]["format"] == "html"

    @pytest.mark.asyncio
    async def test_parse_mode_none_as_bot_default_sends_no_format(self):
        bot = _bot(parse_mode=ParseMode.NONE)
        await bot.send_message(chat_id=1, text="x")
        assert "format" not in bot._client.request.call_args.kwargs["body"]


class TestBotSmallContracts:
    @pytest.mark.asyncio
    async def test_set_my_commands_drops_the_cached_profile(self):
        from aioscam import BotCommand

        bot = _bot(result={"user_id": 1, "commands": []})
        await bot.get_me()
        await bot.get_me()
        assert bot._client.request.call_count == 1  # cached
        await bot.set_my_commands([BotCommand(name="start", description="Запуск")])
        await bot.get_me()
        assert bot._client.request.call_count == 3  # re-read after the change

    @pytest.mark.asyncio
    async def test_get_me_refresh(self):
        bot = _bot(result={"user_id": 1})
        await bot.get_me()
        await bot.get_me(refresh=True)
        assert bot._client.request.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("commands,message", [
        ([{"name": f"c{i}", "description": "d"} for i in range(33)], "at most 32"),
        ([{"name": "", "description": "d"}], "1-64"),
        ([{"name": "x" * 65, "description": "d"}], "1-64"),
        ([{"name": "ok", "description": "d" * 129}], "1-128"),
    ])
    async def test_command_limits_are_checked_before_http(self, commands, message):
        bot = _bot()
        with pytest.raises(ValueError, match=message):
            await bot.set_my_commands(commands)
        bot._client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_path_segments_cannot_escape_their_endpoint(self):
        bot = _bot()
        await bot.get_chat_by_link("https://max.ru/group?x=1#frag")
        assert bot._client.request.call_args.args[0] == "/chats/group%3Fx%3D1%23frag"
        await bot.get_chat_by_id("5/../../me")
        assert bot._client.request.call_args.args[0] == "/chats/5%2F..%2F..%2Fme"
        await bot.pin_message(-123, "mid")
        assert bot._client.request.call_args.args[0] == "/chats/-123/pin"

    @pytest.mark.asyncio
    async def test_notify_reaches_the_body_and_every_autosplit_part(self):
        bot = _bot()
        await bot.send_message(chat_id=1, text="x", notify=False)
        assert bot._client.request.call_args.kwargs["body"]["notify"] is False
        bot._client.request.reset_mock()
        await bot.send_message(chat_id=1, text="x" * 9000, autosplit=True, notify=False)
        bodies = [call.kwargs["body"] for call in bot._client.request.call_args_list]
        assert len(bodies) == 3 and all(body["notify"] is False for body in bodies)

    @pytest.mark.asyncio
    async def test_edit_message_notify(self):
        bot = _bot()
        await bot.edit_message("mid", text="x", notify=False)
        assert bot._client.request.call_args.kwargs["body"]["notify"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("secret", ["abcd", "has space", "x" * 257, "кириллица"])
    async def test_webhook_secret_must_match_the_documented_pattern(self, secret):
        bot = _bot()
        with pytest.raises(ValueError, match="secret"):
            await bot.subscribe_webhook("https://bot.example/hook", secret=secret)
        bot._client.request.assert_not_called()

    @pytest.mark.asyncio
    async def test_webhook_subscription_body(self):
        bot = _bot()
        await bot.subscribe_webhook(
            "https://bot.example/hook", update_types=["message_created"], secret="s3cret_-OK",
        )
        assert bot._client.request.call_args.kwargs["body"] == {
            "url": "https://bot.example/hook", "update_types": ["message_created"], "secret": "s3cret_-OK",
        }

    @pytest.mark.asyncio
    async def test_webhook_url_must_be_https(self):
        with pytest.raises(ValueError, match="https"):
            await _bot().subscribe_webhook("http://bot.example/hook")


class TestMediaSending:
    @pytest.mark.asyncio
    async def test_ready_attachment_is_sent_without_any_pause(self, monkeypatch):
        slept = []

        async def fake_sleep(delay):
            slept.append(delay)

        monkeypatch.setattr("aioscam.bot.bot.asyncio.sleep", fake_sleep)
        bot = _bot()
        await bot._send_with_media({"type": "image", "payload": {"token": "t"}}, chat_id=1)
        assert slept == []  # there used to be a fixed 2-second sleep before every send

    @pytest.mark.asyncio
    async def test_not_ready_is_recognised_by_its_api_code(self, monkeypatch):
        from aioscam.exceptions import ApiError

        async def fake_sleep(delay):
            pass

        monkeypatch.setattr("aioscam.bot.bot.asyncio.sleep", fake_sleep)
        bot = _bot()
        attempts = []

        async def send(**kwargs):
            attempts.append(1)
            if len(attempts) < 3:
                raise ApiError("Key: errors.process.attachment.video.not.processed", code="attachment.not.ready")
            return {"ok": True}

        bot.send_message = send
        assert await bot._send_with_media({"type": "video", "payload": {"token": "t"}}, chat_id=1) == {"ok": True}
        assert len(attempts) == 3

    @pytest.mark.asyncio
    async def test_other_attachment_errors_are_not_retried(self, monkeypatch):
        from aioscam.exceptions import ApiError

        monkeypatch.setattr("aioscam.bot.bot.asyncio.sleep", AsyncMock())
        bot = _bot()
        attempts = []

        async def send(**kwargs):
            attempts.append(1)
            raise ApiError("attachment type is not allowed in this chat", code="proto.payload")

        bot.send_message = send
        with pytest.raises(ApiError):
            await bot._send_with_media({"type": "file", "payload": {"token": "t"}}, chat_id=1)
        assert len(attempts) == 1  # the old substring check retried this five times

    @pytest.mark.asyncio
    async def test_photo_by_url_is_sent_without_uploading(self, monkeypatch):
        monkeypatch.setattr("aioscam.bot.bot.asyncio.sleep", AsyncMock())
        bot = _bot()
        bot.get_upload_url = AsyncMock()
        await bot.send_photo(chat_id=1, photo="https://cdn.example/cat.jpg", caption="кот")
        bot.get_upload_url.assert_not_awaited()
        body = bot._client.request.call_args.kwargs["body"]
        assert body["attachments"] == [{"type": "image", "payload": {"url": "https://cdn.example/cat.jpg"}}]
        assert body["text"] == "кот"
