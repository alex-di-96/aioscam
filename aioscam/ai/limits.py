"""Per-user request limits for paid AI calls ("denial of wallet" protection)."""

import time
from collections import OrderedDict, deque
from typing import Callable, Deque, Optional

from aioscam.ai.exceptions import AIQuotaError


class AIUsageLimiter:
    """
    Sliding-window limits on how often one user may start a generation.

    Every generation costs money, and any chat member can type ``/ai``. Without
    a limit a single user — or a script pressing a button — can run up the
    provider bill as fast as the model answers. The limiter is in memory (it
    resets with the process) and counts *started* generations, including the
    ones the provider later fails: a failed call may still be billed.

    Usage::

        limiter = AIUsageLimiter(per_minute=5, per_day=100)
        router = create_ai_router(assistant, bot_id=bot_id, usage_limiter=limiter)

    A limit of ``None`` is not enforced.
    """

    def __init__(
        self,
        per_minute: Optional[int] = 5,
        per_day: Optional[int] = 200,
        *,
        max_users: int = 10000,
        clock: Callable[[], float] = time.monotonic,
    ):
        for name, value in (("per_minute", per_minute), ("per_day", per_day)):
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f"{name} must be a positive integer or None")
        if type(max_users) is not int or max_users < 1:
            raise ValueError("max_users must be a positive integer")
        self.per_minute = per_minute
        self.per_day = per_day
        self.max_users = max_users
        self._clock = clock
        # user_id -> start times of that user's generations in the last day
        self._starts: "OrderedDict[int, Deque[float]]" = OrderedDict()

    def check(self, user_id: int) -> None:
        """
        Register one generation for ``user_id`` or raise :class:`AIQuotaError`.

        A refused request is not counted, so waiting really does restore access.
        """
        now = self._clock()
        starts = self._starts.get(user_id)
        if starts is None:
            starts = self._starts[user_id] = deque()
        self._starts.move_to_end(user_id)

        while starts and now - starts[0] >= 86400:
            starts.popleft()

        if self.per_day is not None and len(starts) >= self.per_day:
            raise AIQuotaError("Daily AI request limit reached", retry_after=86400 - (now - starts[0]))

        if self.per_minute is not None:
            recent = [moment for moment in starts if now - moment < 60]
            if len(recent) >= self.per_minute:
                raise AIQuotaError("Too many AI requests per minute", retry_after=60 - (now - recent[0]))

        starts.append(now)

        # Forget the users who have been idle the longest.
        while len(self._starts) > self.max_users:
            self._starts.popitem(last=False)

    def remaining_today(self, user_id: int) -> Optional[int]:
        """Generations ``user_id`` may still start today; ``None`` if unlimited."""
        if self.per_day is None:
            return None
        now = self._clock()
        starts = self._starts.get(user_id, ())
        return max(0, self.per_day - sum(1 for moment in starts if now - moment < 86400))
