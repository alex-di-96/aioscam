"""
Base handler class
"""

import inspect
from typing import Any, Callable, Dict, List, Optional

from aioscam.filters.base import ensure_filter, resolve_filter

_POSITIONAL = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)


class BaseHandler:
    """
    Base class for all event handlers

    Handlers process events that pass filters. The same argument-injection
    rules apply to message, callback and generic event handlers:

    * the event goes to the parameter named ``event``; when there is none, it
      is passed as the first positional argument (``async def h(ctx): ...``);
    * ``data`` receives the whole data dict (filter results + ``state``);
    * any other parameter is filled from the data dict by name
      (``state``, ``command_args``, ``start_payload``, ...);
    * ``bot`` receives ``event.bot`` unless a filter already supplied it;
    * a ``**kwargs`` parameter receives every data item not bound above.
    """

    def __init__(self, callback: Callable, filters: Optional[List[Any]] = None):
        self.callback = callback
        # Fail at registration, not silently at dispatch time.
        self.filters = [ensure_filter(f) for f in (filters or [])]

        self._params: Dict[str, inspect.Parameter] = {}
        self._first_positional: Optional[str] = None
        self._accepts_kwargs = False
        if callback is not None:
            # Inspect once: the signature of a registered callback never changes.
            self._params = dict(inspect.signature(callback).parameters)
            self._accepts_kwargs = any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in self._params.values()
            )
            self._first_positional = next(
                (name for name, p in self._params.items() if p.kind in _POSITIONAL), None
            )

    async def check(self, event: Any) -> Optional[Dict]:
        """
        Check if event passes all filters

        Args:
            event: Event object

        Returns:
            Filter data if passed, None otherwise
        """
        data: Dict = {}
        for f in self.filters:
            result = await resolve_filter(f, event)
            if result is None:
                return None
            data.update(result)
        return data

    def _build_call(self, event: Any, data: Optional[Dict]) -> tuple:
        """Bind the event and data items to the callback's parameters."""
        data = data or {}
        params = self._params
        args: tuple = ()
        kwargs: Dict[str, Any] = {}

        if "event" in params:
            kwargs["event"] = event
        elif (
            self._first_positional is not None
            and self._first_positional != "data"
            and self._first_positional not in data
        ):
            # No parameter is called "event": the first positional one is it.
            args = (event,)

        bound_positionally = self._first_positional if args else None

        if "data" in params and "data" != bound_positionally:
            kwargs["data"] = data
        if "bot" in params and "bot" not in data and "bot" != bound_positionally:
            kwargs["bot"] = getattr(event, "bot", None)

        for key, value in data.items():
            if key in kwargs or key == bound_positionally:
                continue
            if key in params or self._accepts_kwargs:
                kwargs[key] = value

        return args, kwargs

    async def handle(self, event: Any, data: Optional[Dict] = None) -> Any:
        """
        Handle event

        Args:
            event: Event object
            data: Filter data

        Returns:
            Handler result
        """
        if not self.callback:
            return None

        args, kwargs = self._build_call(event, data)
        result = self.callback(*args, **kwargs)
        # Covers coroutine functions and callables that return an awaitable
        # (functools.partial, objects with an async __call__).
        if inspect.isawaitable(result):
            result = await result
        return result
