"""
Shared SQLite database for framework components

ChatRegistry, PollManager (and future components) keep their tables in ONE
bot-local database file — ``.aioscam/bot.db`` by default. ``Database.open()``
returns a cached instance per resolved path, so components pointing at the
same file share a single connection and asyncio lock instead of competing
writers.

Usage:
    registry = ChatRegistry()          # both land in .aioscam/bot.db
    polls = PollManager()              # same Database instance under the hood

    # custom path — still shared when the path matches:
    registry = ChatRegistry("data/mybot.db")
    polls = PollManager("data/mybot.db")
"""

import asyncio
import logging
import os
import sqlite3
from pathlib import Path
from typing import Callable, Dict, Optional, TypeVar, Union

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = ".aioscam/bot.db"
T = TypeVar("T")


class Database:
    """
    Thin async wrapper over stdlib sqlite3 (executor-based, no dependencies).

    Instances are cached per absolute path — every component opening the same
    file gets the same object. ``:memory:`` databases are never cached (each
    caller gets a private one). Reference counting makes ``close()`` safe to
    call from every component: the connection actually closes when the last
    user releases it.
    """

    _instances: Dict[str, "Database"] = {}

    def __init__(self, path: Union[str, Path] = DEFAULT_DB_PATH):
        self._path = Path(path)
        self._conn: Optional[sqlite3.Connection] = None
        self._lock = asyncio.Lock()
        self._refs = 0

    @classmethod
    def open(cls, path: Union[str, Path] = DEFAULT_DB_PATH) -> "Database":
        """Get the shared Database for a path (acquires one reference)."""
        if str(path) == ":memory:":
            db = cls(path)
        else:
            key = str(Path(path).resolve())
            db = cls._instances.get(key)
            if db is None:
                db = cls(key)
                cls._instances[key] = db
        db._refs += 1
        return db

    @property
    def path(self) -> Path:
        return self._path

    async def start(self) -> None:
        """Open the connection (idempotent, creates parent dirs)."""
        await self._run_locked(self._open)

    def _open(self) -> None:
        if self._conn is not None:
            return
        if str(self._path) != ":memory:":
            self._create_private(self._path)
        conn = sqlite3.connect(str(self._path), check_same_thread=False)
        conn.row_factory = sqlite3.Row
        self._conn = conn
        logger.info(f"Database opened: {self._path}")

    @staticmethod
    def _create_private(path: Path) -> None:
        """
        Create a new database file (and its directory) readable by the owner only.

        The bot database holds chat ids, poll votes with voter names and the
        polling marker. With the usual umask a new file is world-readable.
        Only things created here are restricted — an existing directory or
        file keeps the permissions its administrator gave it.
        """
        parent = path.parent
        if not parent.exists():
            parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        if not path.exists():
            try:
                os.close(os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            except FileExistsError:
                pass  # created by a concurrent opener
            except OSError:
                pass  # e.g. a filesystem without POSIX modes; sqlite will create it

    async def _run_locked(self, operation: Callable[[], T]) -> T:
        """Keep the connection locked until its worker finishes, even on cancellation."""
        async with self._lock:
            worker = asyncio.create_task(asyncio.to_thread(operation))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # Cancelling to_thread does not stop the SQLite operation. Do not
                # let another coroutine use/close its connection in the meantime.
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
                if not worker.cancelled():
                    worker.exception()
                raise

    async def close(self) -> None:
        """Release one reference; the connection closes with the last one."""
        if self._refs > 0:
            self._refs -= 1
        if self._refs > 0:
            return
        key = str(self._path.resolve()) if str(self._path) != ":memory:" else None
        if key and self._instances.get(key) is self:
            del self._instances[key]

        def _close():
            if self._conn is not None:
                self._conn.close()
                self._conn = None

        await self._run_locked(_close)

    async def executescript(self, script: str) -> None:
        """Run a DDL script (component schema setup)."""
        def _run():
            self._open()
            self._conn.executescript(script)
            self._conn.commit()

        await self._run_locked(_run)

    async def execute(self, sql: str, params: tuple = ()) -> list:
        """Run one statement, commit, return fetched rows."""
        def _run():
            self._open()
            with self._conn:
                return self._conn.execute(sql, params).fetchall()

        return await self._run_locked(_run)

    async def transaction(self, operation: Callable[[sqlite3.Connection], T]) -> T:
        """Run a synchronous callback atomically; roll back if it fails.

        BEGIN IMMEDIATE serializes writers even across different processes.
        The callback must use the supplied connection without committing itself.
        """
        def _run():
            self._open()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                result = operation(self._conn)
                self._conn.commit()
                return result
            except BaseException:
                self._conn.rollback()
                raise

        return await self._run_locked(_run)
