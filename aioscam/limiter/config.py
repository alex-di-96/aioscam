"""
Rate Limit Configuration
"""

from dataclasses import dataclass
from typing import Optional


@dataclass
class RateLimitConfig:
    """
    Rate limiter configuration

    Attributes:
        rate: Requests per second (default: 10 — safe for most APIs)
        burst: Maximum burst size (tokens in bucket, default: 20)
        max_retries: Max retries on 429 response (default: 3)
        backoff_base: Base backoff delay in seconds (default: 1.0)
        backoff_max: Maximum backoff delay in seconds (default: 60.0)
        retry_429: Automatically retry on 429 (default: True)
        retry_after_max: Longest server-requested wait (seconds) the limiter
            sleeps through before retrying. A 429 that asks for more is raised
            to the caller as RetryAfter instead of blocking a handler — and the
            update batch it belongs to — for minutes or hours. ``None`` waits
            for any duration (the pre-0.3.0 behaviour). Default: 120.
    """

    rate: float = 10.0
    burst: int = 20
    max_retries: int = 3
    backoff_base: float = 1.0
    backoff_max: float = 60.0
    retry_429: bool = True
    retry_after_max: Optional[float] = 120.0

    @classmethod
    def strict(cls) -> "RateLimitConfig":
        """Conservative settings for production"""
        return cls(rate=5.0, burst=10, max_retries=5)

    @classmethod
    def relaxed(cls) -> "RateLimitConfig":
        """Relaxed settings for development/testing"""
        return cls(rate=30.0, burst=50, max_retries=1)
