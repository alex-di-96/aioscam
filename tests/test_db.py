import asyncio
import sqlite3
import threading

import pytest

from aioscam.db import Database
from aioscam.polls import PollManager
from aioscam.registry import ChatRegistry


@pytest.mark.asyncio
async def test_concurrent_start_preserves_both_schemas():
    db = Database.open(":memory:")
    try:
        await asyncio.gather(
            db.executescript("CREATE TABLE IF NOT EXISTS a (value INTEGER);"),
            db.executescript("CREATE TABLE IF NOT EXISTS b (value INTEGER);"),
        )
        await db.execute("INSERT INTO a VALUES (1)")
        await db.execute("INSERT INTO b VALUES (2)")
        assert (await db.execute("SELECT a.value + b.value AS n FROM a, b"))[0]["n"] == 3
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_failed_transaction_rolls_back_and_connection_remains_usable():
    db = Database.open(":memory:")
    try:
        await db.executescript("CREATE TABLE t (id INTEGER PRIMARY KEY, n INTEGER); INSERT INTO t VALUES (1, 5);")

        def fail(conn):
            conn.execute("UPDATE t SET n=99")
            conn.execute("INSERT INTO t VALUES (1, 1)")

        with pytest.raises(sqlite3.IntegrityError):
            await db.transaction(fail)
        assert (await db.execute("SELECT n FROM t"))[0]["n"] == 5
        with pytest.raises(sqlite3.IntegrityError):
            await db.execute("INSERT INTO t VALUES (1, 1)")
        assert await db.transaction(lambda c: c.execute("SELECT n FROM t").fetchone()["n"]) == 5
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_transaction_serializes_separate_connections(tmp_path):
    path = tmp_path / "db.sqlite"
    databases = [Database(path), Database(path)]
    try:
        await databases[0].executescript("CREATE TABLE t (n INTEGER); INSERT INTO t VALUES (0);")

        def increment(conn):
            n = conn.execute("SELECT n FROM t").fetchone()["n"]
            conn.execute("UPDATE t SET n=?", (n + 1,))

        await asyncio.gather(*(databases[i % 2].transaction(increment) for i in range(20)))
        assert (await databases[0].execute("SELECT n FROM t"))[0]["n"] == 20
    finally:
        await asyncio.gather(*(db.close() for db in databases))


@pytest.mark.asyncio
async def test_cancelled_worker_retains_lock_until_sqlite_finishes():
    db = Database.open(":memory:")
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def operation(conn):
        loop.call_soon_threadsafe(started.set)
        if not release.wait(5):
            raise TimeoutError("test worker was not released")
        conn.execute("INSERT INTO t VALUES (7)")

    try:
        await db.executescript("CREATE TABLE t (n INTEGER);")
        task = asyncio.create_task(db.transaction(operation))
        await asyncio.wait_for(started.wait(), timeout=3)
        task.cancel()
        reader = asyncio.create_task(db.execute("SELECT n FROM t"))
        try:
            await asyncio.sleep(0)
            assert not reader.done()
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await reader)[0]["n"] == 7
    finally:
        release.set()
        await db.close()


@pytest.mark.asyncio
async def test_component_close_is_idempotent_with_shared_database(tmp_path):
    path = tmp_path / "shared.db"
    registry, polls = ChatRegistry(path), PollManager(path)
    await asyncio.gather(registry.start(), polls.start())
    db = polls._db
    try:
        assert db is registry._db
        await registry.close()
        await registry.close()
        assert db._refs == 1
        assert db._conn is not None
        await registry.start()
        assert registry._db is db
        assert db._refs == 2
    finally:
        await registry.close()
        await polls.close()
    assert db._conn is None
