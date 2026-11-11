"""
Base filter class and the single place where any filter kind is evaluated.

A handler filter can be any of:

* a :class:`BaseFilter` subclass instance (``Command("start")``);
* a ``magic_filter`` expression (``F.callback_data.startswith("buy:")``);
* an FSM ``State`` (shorthand for ``StateFilter(state)``);
* a plain callable — sync or async — taking the event and returning
  ``bool``, a ``dict`` (passed, its items are injected into the handler) or a
  :class:`FilterResult`.

Anything else is a programming error and is rejected when the handler is
registered. It used to be skipped silently, which turned a mistyped access
filter into "handler open to everyone".
"""

import inspect
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Optional


@dataclass
class FilterResult:
    """
    Result of filter execution

    Attributes:
        passed: Whether filter passed
        data: Data to pass to handler
    """

    passed: bool
    data: Optional[dict] = None


def ensure_filter(candidate: Any) -> Any:
    """
    Validate a filter at registration time.

    Raises:
        TypeError: if ``candidate`` is not a supported filter kind.
    """
    from magic_filter import MagicFilter

    from aioscam.fsm.state import State as FsmState

    if isinstance(candidate, (BaseFilter, MagicFilter, FsmState)) or callable(candidate):
        return candidate
    raise TypeError(
        f"Unsupported filter {candidate!r} ({type(candidate).__name__}): use a BaseFilter, "
        "a magic_filter F-expression, an FSM State, or a callable taking the event"
    )


async def resolve_filter(candidate: Any, event: Any) -> Optional[dict]:
    """
    Evaluate one filter of any supported kind against an event.

    Returns:
        ``None`` when the filter rejects the event, otherwise the dict of data
        to inject into the handler (empty when the filter provides none).
    """
    from magic_filter import MagicFilter

    from aioscam.fsm.state import State as FsmState

    if isinstance(candidate, MagicFilter):
        try:
            return {} if candidate.resolve(event) else None
        except Exception:
            # An F-expression over a missing attribute simply does not match.
            return None

    if isinstance(candidate, FsmState):
        from aioscam.filters.builtin import StateFilter

        candidate = StateFilter(candidate)

    # BaseFilter instances are callables too, so one path serves both.
    result = candidate(event)
    if inspect.isawaitable(result):
        result = await result

    if isinstance(result, FilterResult):
        return dict(result.data or {}) if result.passed else None
    if isinstance(result, dict):
        return dict(result)
    return {} if result else None


class BaseFilter(ABC):
    """
    Base class for all filters

    Filters are used to determine if an event should be handled
    """

    @abstractmethod
    async def __call__(self, event: Any) -> FilterResult:
        """
        Check if event matches filter

        Args:
            event: Event object

        Returns:
            FilterResult with pass/fail and optional data
        """
        ...

    def __and__(self, other: Any) -> "AndFilter":
        return AndFilter(self, other)

    def __or__(self, other: Any) -> "OrFilter":
        return OrFilter(self, other)

    def __invert__(self) -> "NotFilter":
        return NotFilter(self)


class AndFilter(BaseFilter):
    """Logical AND: every member must pass; their data is merged for the handler."""

    def __init__(self, *filters: Any):
        self.filters = tuple(ensure_filter(f) for f in filters)

    async def __call__(self, event: Any) -> FilterResult:
        merged: dict = {}
        for f in self.filters:
            data = await resolve_filter(f, event)
            if data is None:
                return FilterResult(passed=False)
            merged.update(data)
        return FilterResult(passed=True, data=merged)


class OrFilter(BaseFilter):
    """Logical OR: the first member that passes wins and supplies the data."""

    def __init__(self, *filters: Any):
        self.filters = tuple(ensure_filter(f) for f in filters)

    async def __call__(self, event: Any) -> FilterResult:
        for f in self.filters:
            data = await resolve_filter(f, event)
            if data is not None:
                return FilterResult(passed=True, data=data)
        return FilterResult(passed=False)


class NotFilter(BaseFilter):
    """Logical NOT filter"""

    def __init__(self, filter: Any):
        self.filter = ensure_filter(filter)

    async def __call__(self, event: Any) -> FilterResult:
        return FilterResult(passed=await resolve_filter(self.filter, event) is None)
