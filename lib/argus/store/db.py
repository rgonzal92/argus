"""SQLite connection, write transactions and forward migrations."""

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.resources import files
from pathlib import Path

PRAGMAS = (
    "PRAGMA busy_timeout=5000",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA temp_store=MEMORY",
    "PRAGMA mmap_size=268435456",
)
MIN_SQLITE = (3, 38, 0)

# Index i holds the SQL that takes the schema from version i to version i + 1. Only ever append.
MIGRATIONS: tuple[str, ...] = ((files("argus.store") / "schema.sql").read_text(encoding="utf-8"),)


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def connect(path: Path) -> sqlite3.Connection:
    """Open the store, creating or migrating it. Safe when several processes open it at once."""
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise RuntimeError(f"SQLite {sqlite3.sqlite_version} is too old: argus needs 3.38 or newer")
    conn = sqlite3.connect(path, autocommit=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    for pragma in PRAGMAS:
        conn.execute(pragma)
    _enable_wal(conn)
    migrate(conn)
    return conn


def _enable_wal(conn: sqlite3.Connection, wait_s: float = 5.0) -> None:
    """Switching a new file to WAL needs an exclusive lock and does not wait on busy_timeout, so retry."""
    deadline = time.monotonic() + wait_s
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or time.monotonic() > deadline:
                raise
            time.sleep(0.01)


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations, each in its own BEGIN IMMEDIATE. Returns the schema version."""
    while True:
        with write(conn):
            version: int = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > len(MIGRATIONS):
                raise RuntimeError(f"store schema v{version} is newer than this argus (v{len(MIGRATIONS)})")
            if version == len(MIGRATIONS):
                return version
            for statement in _statements(MIGRATIONS[version]):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version + 1}")


def _statements(script: str) -> Iterator[str]:
    """Split a script into complete statements. executescript would commit the open transaction."""
    buf = ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                yield buf
            buf = ""
    if buf.strip():
        raise ValueError("migration ends with an incomplete statement")


@contextmanager
def write(conn: sqlite3.Connection, *, wait: bool = True) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on any error. Every state change and the run_events row
    describing it go through one of these. With wait=False a write lock held by another connection raises
    sqlite3.OperationalError ('database is locked') at once, instead of after the busy timeout."""
    if wait:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute("PRAGMA busy_timeout=0")
        try:
            conn.execute("BEGIN IMMEDIATE")
        finally:
            conn.execute(PRAGMAS[0])
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
