"""
Message handler
"""

from aioscam.handler.base import BaseHandler


class MessageHandler(BaseHandler):
    """
    Handler for message events

    Usage:
        @router.message_created(Command("start"))
        async def cmd_start(event):
            await event.answer("Hello!")

    Argument injection is described in :class:`BaseHandler`.
    """
