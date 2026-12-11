"""Store writes made from browser event handlers. A handler runs on the event loop, and a write that waits for
SQLite's write lock (another process may hold it for up to the busy timeout) would freeze every page meanwhile. So
a handler queues its write and returns; one task per queue applies the queue in batches, each in one transaction
that never waits for the lock: while the lock is taken, the task sleeps and tries again. `awrite` is the same for a
write the caller awaits."""

import asyncio
import contextlib
import sqlite3
import time
from collections.abc import AsyncIterator, Callable

from argus.store import db

RETRY_S = 0.05
Write = Callable[[sqlite3.Connection], object]  # runs inside the batch's write transaction


def busy(e: sqlite3.OperationalError) -> bool:
    """The write lock is taken; an extended code (SQLITE_BUSY_SNAPSHOT, 517) counts by its primary code."""
    return (e.sqlite_errorcode & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


@contextlib.asynccontextmanager
async def awrite(conn: sqlite3.Connection, *, timeout_s: float = 5.0) -> AsyncIterator[sqlite3.Connection]:
    """`db.write` for the event loop: while another connection holds the write lock it sleeps and tries again,
    instead of blocking the loop for the busy timeout. Past `timeout_s` it raises the busy error, as `db.write` does
    after its busy timeout. Its body must not await: the transaction would stay open across the wait."""
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            conn.execute("PRAGMA busy_timeout=0")
            try:
                conn.execute("BEGIN IMMEDIATE")
            finally:
                conn.execute(db.PRAGMAS[0])
            break
        except sqlite3.OperationalError as e:
            if not busy(e) or time.monotonic() >= deadline:
                raise
        await asyncio.sleep(RETRY_S)
    with db.write(conn, begun=True):
        yield conn


class WriteQueue:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self.error = ""  # the last error that made a batch be dropped
        self._writes: list[Write] = []
        self._task: asyncio.Task[None] | None = None

    def put(self, write: Write) -> None:
        """Queue a write; returns at once. Call it on the event loop."""
        self._writes.append(write)
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def flush(self, timeout_s: float = 30.0) -> None:
        """Wait until the queue is applied, or the timeout passes (the lock is still taken); the queue is kept."""
        if self._task is not None and not self._task.done():
            await asyncio.wait({self._task}, timeout=timeout_s)

    async def _run(self) -> None:
        alone = 0  # after a batch fails, its writes are retried one at a time, so only the bad one is dropped
        while self._writes:
            batch = self._writes[:1] if alone else self._writes[:]
            done = self._apply(batch)
            if done is None:
                await asyncio.sleep(RETRY_S)
                continue
            if not done and len(batch) > 1:
                alone = len(batch)
                continue
            alone = max(0, alone - 1)
            del self._writes[: len(batch)]

    def _apply(self, batch: list[Write]) -> bool | None:
        """None when the lock is taken; False when the batch failed otherwise (rolled back, its error kept)."""
        try:
            if self.conn.in_transaction:  # this connection's owner holds a transaction across an await
                return None
            with db.write(self.conn, wait=False):
                for write in batch:
                    write(self.conn)
        except sqlite3.OperationalError as e:
            if busy(e):
                return None
            self.error = f"{type(e).__name__}: {e}"
            return False
        except Exception as e:  # a closed store, a bad row: never raised into the event loop
            self.error = f"{type(e).__name__}: {e}"
            return False
        return True
