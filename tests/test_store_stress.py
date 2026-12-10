"""Concurrent writers: several processes hammer one store with read-modify-write transactions.
BEGIN IMMEDIATE must serialize them with no lost update and no 'database is locked' error."""

import multiprocessing as mp
import sqlite3
from pathlib import Path

from argus.store import db, events

PROCS, WRITES = 6, 150


def _writer(path: str, n: int, worker: int) -> None:
    conn = db.connect(Path(path))
    for i in range(n):
        with db.write(conn):
            value = int(conn.execute("SELECT value FROM meta WHERE key = 'counter'").fetchone()[0])
            conn.execute("UPDATE meta SET value = ? WHERE key = 'counter'", (str(value + 1),))
            events.append(conn, "run_1", f"w{worker}", "stress", {"i": i})
    conn.close()


def test_concurrent_writers_lose_nothing(tmp_path: Path) -> None:
    path = tmp_path / "store.db"
    conn = db.connect(path)
    with db.write(conn):
        conn.execute("INSERT INTO meta VALUES ('counter', '0')")
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=_writer, args=(str(path), WRITES, w)) for w in range(PROCS)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=120)
    assert [p.exitcode for p in procs] == [0] * PROCS
    assert conn.execute("SELECT value FROM meta WHERE key = 'counter'").fetchone()[0] == str(PROCS * WRITES)
    seqs = [r[0] for r in conn.execute("SELECT seq FROM run_events ORDER BY seq")]
    assert seqs == list(range(1, PROCS * WRITES + 1))


def test_first_open_races_migrate_once(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=_writer, args=(str(path), 0, w)) for w in range(PROCS)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
    assert [p.exitcode for p in procs] == [0] * PROCS
    c = sqlite3.connect(path)
    assert c.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
