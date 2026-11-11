"""
Automatic answer for callbacks a handler forgot to answer.

MAX shows a loading spinner on an inline button until the bot calls
``POST /answers`` for that press. A handler that returns early, raises, or
simply forgets ``send_callback`` leaves the button spinning. This middleware
closes that gap::

    from aioscam.middleware import CallbackAnswerMiddleware

    dp.add_middleware(CallbackAnswerMiddleware())

After the handler finishes (normally or with an exception) it checks whether
the callback was answered — through ``event.answer_callback()`` or
``bot.send_callback()`` — and, if not, sends an empty answer that only
dismisses the spinner. Handlers that do answer are not affected.
"""

import logging
from typing import Any, Callable, Optional

from aioscam.middleware.base import BaseMiddleware

logger = logging.getLogger(__name__)


class CallbackAnswerMiddleware(BaseMiddleware):
    """Dismiss the button spinner when the handler did not answer the callback."""

    def __init__(self, notification: Optional[str] = None):
        """
        Args:
            notification: Popup text for the automatic answer; ``None``
                          (default) dismisses the spinner silently.
        """
        self.notification = notification

    async def __call__(self, event: Any, handler: Callable) -> Any:
        try:
            return await handler(event)
        finally:
            await self._answer_if_needed(event)

    async def _answer_if_needed(self, event: Any) -> None:
        callback_id = getattr(event, "callback_id", None)
        bot = getattr(event, "bot", None)
        if not callback_id or bot is None:
            return  # not a callback event
        answered = getattr(bot, "callback_answered", None)
        if callable(answered) and answered(callback_id):
            return
        try:
            await bot.send_callback(callback_id=callback_id, notification=self.notification)
        except Exception as exc:
            # Never let the safety net replace the handler's own outcome.
            logger.warning("Automatic callback answer failed: %s", exc)
