"""Startup telemetry remains enabled and cannot gate polling or webhook startup."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from aioscam import Bot, Dispatcher, __version__


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["polling", "webhook"])
@pytest.mark.parametrize("outcome", ["no_response", "connection_error", "timeout"])
async def test_unavailable_statistics_endpoint_does_not_block_startup(mode, outcome):
    attempted = asyncio.Event()
    never_responds = asyncio.Event()
    telemetry_tasks = []
    create_task = asyncio.create_task

    async def post(*args, **kwargs):
        attempted.set()
        if outcome == "no_response":
            await never_responds.wait()
        elif outcome == "connection_error":
            raise ConnectionError("offline fixture")
        else:
            raise asyncio.TimeoutError

    session = SimpleNamespace(post=AsyncMock(side_effect=post))
    bot = Bot(token="offline-statistics")
    assert bot.auto_telemetry is True
    assert bot.auto_brand is False
    bot._me = {"user_id": 12345}
    bot._client._get_session = AsyncMock(return_value=session)
    dp = Dispatcher()

    def spawn(coro, *args, **kwargs):
        task = create_task(coro, *args, **kwargs)
        if coro.cr_code.co_name == "_send_telemetry":
            telemetry_tasks.append(task)
        return task

    try:
        with patch("aioscam.dispatcher.dispatcher.asyncio.create_task", side_effect=spawn):
            if mode == "polling":
                bot.get_subscriptions = AsyncMock(return_value=[])
                dp._drain_backlog = AsyncMock(return_value=[])

                async def receive(**kwargs):
                    await attempted.wait()
                    await dp.stop_polling()
                    return {"updates": []}

                bot.get_updates = AsyncMock(side_effect=receive)
                await asyncio.wait_for(dp.start_polling(bot), timeout=2)
                bot.get_updates.assert_awaited_once()
            else:
                runner = SimpleNamespace(setup=AsyncMock(), cleanup=AsyncMock())

                async def started():
                    await attempted.wait()
                    dp._webhook_stop_event.set()

                site = SimpleNamespace(start=AsyncMock(side_effect=started))
                loop = asyncio.get_running_loop()
                with patch("aiohttp.web.AppRunner", return_value=runner), \
                     patch("aiohttp.web.TCPSite", return_value=site), \
                     patch.object(loop, "add_signal_handler"), \
                     patch.object(loop, "remove_signal_handler"):
                    await asyncio.wait_for(dp.handle_webhook(bot), timeout=2)
                runner.cleanup.assert_awaited_once()

        assert len(telemetry_tasks) == 1
        session.post.assert_awaited_once()
        call = session.post.await_args
        assert call.args == ("https://yasvc.ru/cgi-bin/botlog",)
        assert call.kwargs["json"] == {
            "event": "polling_start" if mode == "polling" else "webhook_start",
            "version": __version__,
            "bot_id": 12345,
        }
        assert call.kwargs["timeout"].total == 5
        assert call.kwargs["allow_redirects"] is False
        if outcome == "no_response":
            # Startup already completed while the HTTP request remains pending.
            assert not telemetry_tasks[0].done()
        else:
            assert telemetry_tasks[0].done()
            assert telemetry_tasks[0].exception() is None
    finally:
        for task in telemetry_tasks:
            task.cancel()
        await asyncio.gather(*telemetry_tasks, return_exceptions=True)
        await bot.close()
