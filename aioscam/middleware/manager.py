"""
Middleware manager
"""

import asyncio
from collections.abc import Coroutine
from typing import Any, Callable, List

from aioscam.middleware.base import BaseMiddleware


class _NextStep(Coroutine):
    """Track consumption while remaining usable with await/gather/create_task."""

    def __init__(self, handler, event):
        self.task = asyncio.ensure_future(handler(event))
        self.awaited = False
        self._iterator = None

    def __await__(self):
        self.awaited = True
        return self.task.__await__()

    def send(self, value):
        if self._iterator is None:
            self._iterator = self.__await__()
        return self._iterator.send(value)

    def throw(self, *args):
        if self._iterator is None:
            self._iterator = self.__await__()
        return self._iterator.throw(*args)

    def close(self):
        if self._iterator is not None:
            self._iterator.close()


class MiddlewareManager:
    """
    Manages middleware chain
    
    Executes middleware in order, wrapping around handler
    """
    
    def __init__(self):
        self.middlewares: List[BaseMiddleware] = []
    
    def add(self, middleware: BaseMiddleware) -> None:
        """
        Add middleware
        
        Args:
            middleware: Middleware instance
        """
        self.middlewares.append(middleware)
    
    async def execute(self, event: Any, handler: Callable) -> Any:
        """
        Execute handler through middleware chain
        
        Args:
            event: Event object
            handler: Handler to execute
        
        Returns:
            Handler result
        """
        if not self.middlewares:
            return await handler(event)
        
        # Build middleware chain
        def build_chain(index: int) -> Callable:
            if index >= len(self.middlewares):
                return handler
            else:
                next_handler = build_chain(index + 1)
                middleware = self.middlewares[index]
                
                async def chain(event):
                    step = None

                    def call_next(next_event):
                        nonlocal step
                        if step is not None:
                            raise RuntimeError("Middleware must not call the next handler more than once")
                        step = _NextStep(next_handler, next_event)
                        return step

                    try:
                        result = await middleware(event, call_next)
                        if step is not None and (not step.awaited or not step.task.done()):
                            downstream = await step.task
                            return downstream if result is None or result is step else result
                        if (
                            step is not None
                            and result is None
                            and not step.task.cancelled()
                            and step.task.exception() is None
                        ):
                            # The middleware awaited the next step but did not
                            # return its result ("await handler(event)" without
                            # "return"). Pass the downstream result through:
                            # routers rely on it to tell "handled" from
                            # "no handler matched", and losing it stopped the
                            # search before sibling routers were tried.
                            return step.task.result()
                        return result
                    except BaseException:
                        if step is not None:
                            step.task.cancel()
                            await asyncio.gather(step.task, return_exceptions=True)
                        raise
                
                return chain
        
        chain = build_chain(0)
        return await chain(event)


class StateGuardMiddleware:
    """
    Blocks commands during active FSM state.
    Allows only /cancel and /start.
    Shows hint about expected input.
    """
    
    ALLOWED_COMMANDS = {'/cancel', '/start', '/commands'}
    
    def __init__(self, hints: dict = None):
        self.hints = hints or {}
    
    async def __call__(self, event, handler):
        text = getattr(event, 'text', '') or ''
        
        if not text.startswith('/'):
            return await handler(event)
        
        command = text.split()[0].lower()
        if command in self.ALLOWED_COMMANDS:
            return await handler(event)
        
        # Check if there's active FSM state
        event_data = getattr(event, 'data', {})
        state = event_data.get('state') if isinstance(event_data, dict) else None

        # Block command, send hint
        if state:
            current = await state.get_state()
            if current:
                hint = self.hints.get(current, "Введите ожидаемые данные")
                await event.answer(
                    f"⏳ Сейчас бот ждёт: {hint}\n\n"
                    f"Для отмены: /cancel\n"
                    f"Для перезапуска: /start"
                )
                return None  # Block handler

        return await handler(event)
