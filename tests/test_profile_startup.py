"""Startup must not attempt the unsupported MAX profile-write operation."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from aioscam import Bot, Dispatcher


@pytest.mark.asyncio
async def test_polling_startup_does_not_invoke_legacy_branding():
    bot = Bot(token="offline", auto_telemetry=False)
    bot.auto_brand = True  # Compatibility with applications assigning the old flag.
    bot._ensure_branding = AsyncMock()
    bot.get_subscriptions = AsyncMock(return_value=[])
    dp = Dispatcher()
    dp._drain_backlog = AsyncMock(return_value=[])

    async def receive(**kwargs):
        await dp.stop_polling()
        return {"updates": []}

    bot.get_updates = AsyncMock(side_effect=receive)
    await asyncio.wait_for(dp.start_polling(bot), timeout=2)
    bot._ensure_branding.assert_not_awaited()
    bot.get_updates.assert_awaited_once()


@pytest.mark.asyncio
async def test_webhook_startup_does_not_invoke_legacy_branding():
    bot = SimpleNamespace(auto_brand=True, auto_telemetry=False,
                          _ensure_branding=AsyncMock())
    dp = Dispatcher()
    runner = SimpleNamespace(setup=AsyncMock(), cleanup=AsyncMock())

    async def started():
        dp._webhook_stop_event.set()

    site = SimpleNamespace(start=AsyncMock(side_effect=started))
    loop = asyncio.get_running_loop()
    with patch("aiohttp.web.AppRunner", return_value=runner), \
         patch("aiohttp.web.TCPSite", return_value=site), \
         patch.object(loop, "add_signal_handler"), \
         patch.object(loop, "remove_signal_handler"):
        await asyncio.wait_for(dp.handle_webhook(bot), timeout=2)
    bot._ensure_branding.assert_not_awaited()
    runner.cleanup.assert_awaited_once()
