"""
Callback handler
"""

from aioscam.handler.base import BaseHandler


class CallbackHandler(BaseHandler):
    """
    Handler for callback events (button clicks)

    Usage:
        @router.callback_query(F.callback_data.startswith("action:"))
        async def handle_callback(event):
            await event.answer_callback("Button clicked!")

    Argument injection is described in :class:`BaseHandler`.
    """
