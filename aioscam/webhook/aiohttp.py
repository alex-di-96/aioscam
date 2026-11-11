"""
Aiohttp webhook handler
"""

import asyncio
import hmac
import logging
import re
from typing import Optional, Set

from aiohttp import web

from aioscam.bot import Bot
from aioscam.dispatcher import Dispatcher
from aioscam.dispatcher.dispatcher import describe_parse_error
from aioscam.types.update import Update
from aioscam.webhook.base import BaseWebhookHandler

logger = logging.getLogger(__name__)

# Shape of the secret accepted by POST /subscriptions (MAX documentation).
_SECRET_PATTERN = re.compile(r"[a-zA-Z0-9_-]{5,256}")


class AiohttpWebhookHandler(BaseWebhookHandler):
    """
    Aiohttp-specific webhook handler with optional secret token validation.

    Usage (with secret token — use this in production):
        await bot.subscribe_webhook(url, secret="my_secret")
        handler = AiohttpWebhookHandler(bot, dp, secret_token="my_secret")
        app = web.Application()
        app.router.add_post('/webhook', handler.handle)
        # Max sends X-Max-Bot-Api-Secret: my_secret on each request

    Usage (no auth — local experiments only):
        handler = AiohttpWebhookHandler(bot, dp)

    Delivery contract of MAX that shapes the responses:

    * the endpoint must answer HTTP 200 within 30 seconds; anything else is a
      failed delivery, retried up to 10 times with growing pauses, and after
      8 hours without a success MAX removes the subscription;
    * therefore a handler error answers 500 (the update is delivered again),
      an update that cannot be parsed is acknowledged (retrying cannot help),
      and a handler still running after ``ack_timeout`` seconds is
      acknowledged while it finishes in the background (otherwise MAX would
      deliver the same update again and it would be processed twice).
    """

    def __init__(
        self,
        bot: Bot,
        dispatcher: Dispatcher,
        path: str = "/webhook",
        secret_token: Optional[str] = None,
        ack_timeout: Optional[float] = 25.0,
    ):
        """
        Args:
            bot: Bot instance
            dispatcher: Dispatcher instance
            path: Webhook path
            secret_token: The ``secret`` given to subscribe_webhook(); checked
                against the ``X-Max-Bot-Api-Secret`` header of every request.
            ack_timeout: Seconds to wait for the handler before answering 200
                anyway. ``None`` waits for the handler however long it takes.
        """
        super().__init__(bot, dispatcher, path)
        self._secret_token = secret_token
        self._ack_timeout = ack_timeout
        # Handlers that outlived ack_timeout; referenced so they are not
        # garbage-collected before they finish.
        self._late_tasks: Set[asyncio.Task] = set()

        if not secret_token:
            logger.warning(
                "Webhook handler for %s has no secret_token: anyone who learns the URL can "
                "send forged updates on behalf of any user. Pass secret= to "
                "subscribe_webhook() and the same value as secret_token here.", path,
            )
        elif not _SECRET_PATTERN.fullmatch(secret_token):
            logger.warning(
                "Webhook secret_token does not match the form MAX accepts "
                "(5-256 characters of A-Z, a-z, 0-9, '_' or '-'); the subscription would be rejected."
            )

    async def handle_request(self, request: web.Request) -> web.Response:
        """
        Handle aiohttp webhook request.

        Validates X-Max-Bot-Api-Secret when secret_token is set.

        Args:
            request: aiohttp Request

        Returns:
            aiohttp Response
        """
        # Validate secret token if configured
        if self._secret_token:
            incoming = request.headers.get("X-Max-Bot-Api-Secret", "")
            if not hmac.compare_digest(incoming.encode(), self._secret_token.encode()):
                logger.warning(
                    "Webhook rejected: invalid or missing X-Max-Bot-Api-Secret "
                    f"(from {request.remote})"
                )
                return web.json_response(
                    {"ok": False, "error": "Unauthorized"}, status=401
                )

        # ── parse: failures here are permanent, retrying would not help ─────
        try:
            data = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Body is not valid JSON"}, status=400)
        if not isinstance(data, dict):
            return web.json_response({"ok": False, "error": "Update must be a JSON object"}, status=400)
        try:
            update = Update(**data)
        except Exception as e:
            logger.error(
                "Webhook update could not be parsed and was skipped (type=%r): %s",
                data.get("update_type"), describe_parse_error(e),
            )
            # Acknowledge: MAX would otherwise retry it ten times.
            return web.json_response({"ok": True, "skipped": True})

        # ── handle: failures here are worth a redelivery ────────────────────
        task = asyncio.ensure_future(self.dispatcher.feed_update(self.bot, update))
        try:
            if self._ack_timeout is None:
                await task
            else:
                await asyncio.wait_for(asyncio.shield(task), timeout=self._ack_timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "Webhook handler exceeded %ss; acknowledged, processing continues in background",
                self._ack_timeout,
            )
            self._late_tasks.add(task)
            task.add_done_callback(self._late_task_done)
            return web.json_response({"ok": True})
        except asyncio.CancelledError:
            task.cancel()
            raise
        except Exception as e:
            logger.error(f"Webhook error: {e}", exc_info=True)
            return web.json_response({"ok": False, "error": "Internal error"}, status=500)
        return web.json_response({"ok": True})

    def _late_task_done(self, task: asyncio.Task) -> None:
        self._late_tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            logger.error("Webhook handler failed after acknowledgement: %s", task.exception())

    async def handle(self, request: web.Request) -> web.Response:
        """Direct handler for aiohttp router"""
        return await self.handle_request(request)
