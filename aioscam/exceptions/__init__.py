"""
Exceptions for AioScam
"""

from aioscam.exceptions.exceptions import (
    AioScamError,
    RemovedMethodError,
    ApiError,
    BotTokenError,
    NetworkError,
    TimeoutError,
    DownloadTooLargeError,
    RetryAfter,
    UnauthorizedError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
    FSMError,
    DispatcherError,
)

__all__ = [
    "AioScamError",
    "RemovedMethodError",
    "ApiError",
    "BotTokenError",
    "NetworkError",
    "TimeoutError",
    "DownloadTooLargeError",
    "RetryAfter",
    "UnauthorizedError",
    "ForbiddenError",
    "NotFoundError",
    "ValidationError",
    "FSMError",
    "DispatcherError",
]
