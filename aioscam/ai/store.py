"""Optional persistent conversation history for ChatAssistant."""

import json
import logging
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from aioscam.db import DEFAULT_DB_PATH, Database

logger = logging.getLogger(__name__)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS ai_history (
    bot_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    messages TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (bot_id, chat_id, user_id)
);
"""


class SQLiteHistoryStore:
    """
    Keeps AI conversation history in the bot database, so a restart does not
    make the assistant forget what was said.

    Usage::

        store = SQLiteHistoryStore(ttl=7 * 86400)      # .aioscam/bot.db
        assistant = ChatAssistant(client, history_store=store)
        ...
        await store.close()

    What is stored: the user's questions and the model's answers, as plain
    text, for each (bot, chat, user). Treat the database file accordingly —
    the framework creates it readable by its owner only. ``ttl`` (seconds)
    makes a conversation expire after that long without new messages;
    ``purge_expired()`` physically removes expired rows.

    The store shares the connection of ChatRegistry and PollManager when it
    points at the same file.
    """

    def __init__(self, path: Union[str, Path] = DEFAULT_DB_PATH, ttl: Optional[float] = 30 * 86400):
        if ttl is not None and ttl <= 0:
            raise ValueError("ttl must be positive or None")
        self._db = Database.open(path)
        self._ttl = ttl
        self._started = False
        self._released = False

    async def start(self) -> None:
        if self._started:
            return
        if self._released:
            self._db = Database.open(self._db.path)
            self._released = False
        await self._db.executescript(_SCHEMA)
        self._started = True

    async def close(self) -> None:
        if self._released:
            return
        self._released = True
        await self._db.close()
        self._started = False

    async def _execute(self, sql: str, params: tuple = ()) -> list:
        if not self._started:
            await self.start()
        return await self._db.execute(sql, params)

    async def load(self, key: Any) -> List[Dict[str, str]]:
        """History for a ConversationKey; empty when unknown or expired."""
        rows = await self._execute(
            "SELECT messages, updated_at FROM ai_history WHERE bot_id=? AND chat_id=? AND user_id=?",
            (key.bot_id, key.chat_id, key.user_id),
        )
        if not rows:
            return []
        if self._ttl is not None and time.time() - rows[0]["updated_at"] > self._ttl:
            return []
        try:
            messages = json.loads(rows[0]["messages"])
        except (ValueError, TypeError):
            logger.warning("Stored AI history is not valid JSON; starting a new conversation")
            return []
        return [
            {"role": item["role"], "content": item["content"]}
            for item in messages
            if isinstance(item, dict)
            and item.get("role") in ("user", "assistant")
            and isinstance(item.get("content"), str)
        ]

    async def save(self, key: Any, messages: List[Dict[str, str]]) -> None:
        """Replace the stored history; an empty list deletes the row."""
        if not messages:
            await self.delete(key)
            return
        await self._execute(
            "INSERT INTO ai_history (bot_id, chat_id, user_id, messages, updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(bot_id, chat_id, user_id) DO UPDATE SET "
            "messages=excluded.messages, updated_at=excluded.updated_at",
            (key.bot_id, key.chat_id, key.user_id, json.dumps(messages, ensure_ascii=False), time.time()),
        )

    async def delete(self, key: Any) -> None:
        await self._execute(
            "DELETE FROM ai_history WHERE bot_id=? AND chat_id=? AND user_id=?",
            (key.bot_id, key.chat_id, key.user_id),
        )

    async def purge_expired(self) -> int:
        """Delete conversations older than ``ttl``; returns how many were removed."""
        if self._ttl is None:
            return 0
        cutoff = time.time() - self._ttl
        rows = await self._execute("SELECT COUNT(*) AS n FROM ai_history WHERE updated_at < ?", (cutoff,))
        await self._execute("DELETE FROM ai_history WHERE updated_at < ?", (cutoff,))
        return rows[0]["n"] if rows else 0
