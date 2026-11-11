"""
Generic event handler
"""

from typing import Any, Callable, List, Optional

from aioscam.handler.base import BaseHandler


class EventHandler(BaseHandler):
    """
    Generic event handler for any event type

    Usage:
        @router.on_event("bot_started")
        async def on_bot_started(event):
            print("Bot started!")

    Argument injection is described in :class:`BaseHandler`.
    """

    def __init__(
        self,
        callback: Callable,
        event_type: Optional[str] = None,
        filters: Optional[List[Any]] = None,
    ):
        super().__init__(callback, filters)
        self.event_type = event_type
