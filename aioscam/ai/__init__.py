"""Optional AI helpers. Install with ``pip install 'aioscam[ai]'``."""

from aioscam.ai.assistant import ChatAssistant, ConversationKey
from aioscam.ai.client import AICompletion, OpenAIChat
from aioscam.ai.exceptions import (
    AIAuthenticationError,
    AIBusyError,
    AIError,
    AIQuotaError,
    AIRateLimitError,
    AIRequestError,
    AIResponseError,
    AITimeoutError,
)
from aioscam.ai.limits import AIUsageLimiter
from aioscam.ai.router import build_ai_demo_menu, create_ai_router
from aioscam.ai.store import SQLiteHistoryStore

__all__ = [
    "OpenAIChat",
    "AICompletion",
    "ChatAssistant",
    "ConversationKey",
    "AIUsageLimiter",
    "SQLiteHistoryStore",
    "create_ai_router",
    "build_ai_demo_menu",
    "AIError",
    "AIAuthenticationError",
    "AIBusyError",
    "AIQuotaError",
    "AIRateLimitError",
    "AIRequestError",
    "AIResponseError",
    "AITimeoutError",
]
