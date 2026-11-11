"""Bounded, isolated conversation history for short bot conversations."""

import asyncio
import logging
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Optional

from aioscam.ai.client import AICompletion, OpenAIChat
from aioscam.ai.exceptions import AIBusyError

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ConversationKey:
    bot_id: int
    chat_id: int
    user_id: int


@dataclass
class _Conversation:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    messages: list[dict[str, str]] = field(default_factory=list)
    users: int = 0
    # Whether history_store was already consulted for this conversation.
    loaded: bool = False


class ChatAssistant:
    """Serializes each bot/chat/user conversation. History is in memory only.

    Idle least-recently-used conversations are evicted at capacity. Busy or
    queued conversations are never evicted; new keys receive AIBusyError if
    every slot is busy. Failed/cancelled generations do not change history.

    Pass ``history_store`` (e.g. :class:`aioscam.ai.store.SQLiteHistoryStore`)
    to keep history across restarts: a conversation is read from the store the
    first time it is used and written back after every successful answer and
    reset. A store failure is logged and never fails the answer — the
    conversation simply continues from memory.
    """

    def __init__(
        self,
        client: OpenAIChat,
        *,
        system_prompt: str = "Отвечай кратко и по существу.",
        max_turns: int = 10,
        max_conversations: int = 256,
        max_input_chars: int = 8000,
        max_history_chars: int = 32000,
        max_pending_per_conversation: int = 4,
        history_store: Optional[Any] = None,
    ):
        for name, value in [
            ("max_turns", max_turns),
            ("max_conversations", max_conversations),
            ("max_input_chars", max_input_chars),
            ("max_history_chars", max_history_chars),
            ("max_pending_per_conversation", max_pending_per_conversation),
        ]:
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if not isinstance(system_prompt, str) or len(system_prompt) >= max_history_chars:
            raise ValueError("system_prompt must fit within max_history_chars")
        self.client = client
        self.system_prompt = system_prompt
        self.max_turns = max_turns
        self.max_conversations = max_conversations
        self.max_input_chars = max_input_chars
        self.max_history_chars = max_history_chars
        self.max_pending_per_conversation = max_pending_per_conversation
        self.history_store = history_store
        self._conversations: OrderedDict = OrderedDict()

    async def _ensure_loaded(self, key: ConversationKey, record: _Conversation) -> None:
        """Read stored history once per in-memory conversation (lock is held)."""
        if record.loaded:
            return
        record.loaded = True
        if self.history_store is None:
            return
        try:
            stored = await self.history_store.load(key)
        except Exception as exc:
            logger.warning("AI history could not be loaded: %s", type(exc).__name__)
            return
        if stored and not record.messages:
            record.messages = stored[-2 * self.max_turns:]

    async def _persist(self, key: ConversationKey, messages: list) -> None:
        if self.history_store is None:
            return
        try:
            await self.history_store.save(key, messages)
        except Exception as exc:
            logger.warning("AI history could not be saved: %s", type(exc).__name__)

    def _reserve(self, key: ConversationKey) -> _Conversation:
        if not isinstance(key, ConversationKey):
            raise TypeError("Use ConversationKey(bot_id, chat_id, user_id)")
        record = self._conversations.get(key)
        if record is None:
            if len(self._conversations) >= self.max_conversations:
                idle = next((k for k, v in self._conversations.items() if v.users == 0), None)
                if idle is None:
                    raise AIBusyError("All AI conversations are busy; try again later")
                del self._conversations[idle]
            record = _Conversation()
            self._conversations[key] = record
        self._conversations.move_to_end(key)
        if record.users >= self.max_pending_per_conversation:
            raise AIBusyError("Too many pending requests in this AI conversation")
        record.users += 1
        return record

    async def ask(self, key: ConversationKey, text: str) -> str:
        """Ask within a conversation and return the answer text."""
        return (await self.ask_detailed(key, text)).text

    async def ask_detailed(self, key: ConversationKey, text: str) -> AICompletion:
        """Like :meth:`ask`, with token usage and the finish reason."""
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must not be empty")
        if len(text) > self.max_input_chars or len(text) + len(self.system_prompt) > self.max_history_chars:
            raise ValueError("AI input is too long")
        record = self._reserve(key)
        try:
            async with record.lock:
                await self._ensure_loaded(key, record)
                history = [dict(message) for message in record.messages]
                while (
                    history
                    and sum(len(m["content"]) for m in history) + len(text) + len(self.system_prompt)
                    > self.max_history_chars
                ):
                    del history[:2]
                messages = [{"role": "system", "content": self.system_prompt}] if self.system_prompt else []
                messages += history + [{"role": "user", "content": text}]
                completion = await self._complete(messages)
                answer = completion.text
                history += [{"role": "user", "content": text}, {"role": "assistant", "content": answer}]
                history = history[-2 * self.max_turns :]
                while (
                    history
                    and sum(len(m["content"]) for m in history) + len(self.system_prompt) > self.max_history_chars
                ):
                    del history[:2]
                record.messages = history
                await self._persist(key, history)
                return completion
        finally:
            record.users -= 1

    async def _complete(self, messages: list) -> AICompletion:
        """Use the detailed client call when the client offers one."""
        detailed = getattr(self.client, "complete_detailed", None)
        if callable(detailed):
            result = await detailed(messages)
            if isinstance(result, AICompletion):
                return result
        return AICompletion(text=await self.client.complete(messages))

    async def reset(self, key: ConversationKey) -> None:
        if not isinstance(key, ConversationKey):
            raise TypeError("Use ConversationKey(bot_id, chat_id, user_id)")
        if key not in self._conversations and self.history_store is None:
            return
        record = self._reserve(key)
        try:
            async with record.lock:
                record.messages = []
                record.loaded = True  # an explicit reset outranks stored history
                await self._persist(key, [])
        finally:
            record.users -= 1

    def history(self, key: ConversationKey) -> list[dict[str, str]]:
        """Return a detached snapshot, excluding the system prompt."""
        record = self._conversations.get(key)
        return [dict(message) for message in record.messages] if record else []
