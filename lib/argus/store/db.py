"""SQLite connection, write transactions and forward migrations."""

import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from functools import cache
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
MIGRATIONS: tuple[str, ...] = (
    (files("argus.store") / "schema.sql").read_text(encoding="utf-8"),
    """
CREATE INDEX IF NOT EXISTS run_events_type ON run_events(event_type, seq);
CREATE INDEX IF NOT EXISTS bug_sightings_run ON bug_sightings(run_id);
CREATE INDEX IF NOT EXISTS signals_status ON signals(status, page_id);
CREATE INDEX IF NOT EXISTS unresolved_edges_src ON unresolved_edges(src);
CREATE INDEX IF NOT EXISTS page_nodes_node ON page_nodes(node_id);
CREATE INDEX IF NOT EXISTS nav_macros_page ON nav_macros(target_page_id);
""",
    """
ALTER TABLE decisions ADD COLUMN run_id TEXT;
ALTER TABLE decisions ADD COLUMN gate TEXT CHECK(gate IN ('plan', 'close'));
ALTER TABLE decisions ADD COLUMN bug_id TEXT;
DROP INDEX decisions_key;
CREATE UNIQUE INDEX decisions_key
  ON decisions(coalesce(page_id, 0), question, coalesce(tenant, '')) WHERE run_id IS NULL;
CREATE INDEX decisions_run ON decisions(run_id, gate) WHERE run_id IS NOT NULL;
UPDATE decisions
  SET run_id = substr(question, 2, instr(question, '] ') - 2),
      gate = CASE WHEN question LIKE '%cannot place bug %' THEN 'close' ELSE 'plan' END,
      bug_id = CASE
        WHEN question LIKE '%cannot place bug %:%'
          AND instr(substr(question, instr(question, 'cannot place bug ') + 17), ':') > 1
        THEN substr(
          question,
          instr(question, 'cannot place bug ') + 17,
          instr(substr(question, instr(question, 'cannot place bug ') + 17), ':') - 1
        )
        ELSE NULL
      END,
      question = substr(question, instr(question, '] ') + 2)
  WHERE question LIKE '[run_%] %'
    AND instr(question, '] ') > 6
    AND substr(question, 2, instr(question, '] ') - 2) NOT GLOB '*[^0-9a-z_]*';
""",
    """
CREATE TABLE route_values (
  route_pattern TEXT NOT NULL,
  source        TEXT NOT NULL CHECK(source IN ('visited','link','ticket')),
  path          TEXT NOT NULL,
  detail        TEXT NOT NULL DEFAULT '',
  seen_ms       INTEGER NOT NULL,
  PRIMARY KEY (route_pattern, source)
);
""",
)

# `map sync` refills these from source, so an old definition of one is dropped and recreated (after a backup).
# Listed children first: the order they are dropped in.
CODE_MAP = (
    "page_nodes",
    "schema_constraints",
    "unresolved_edges",
    "code_edges",
    "code_fts_stem",
    "code_fts_tri",
    "code_nodes",
    "indexed_files",
)
# What says the code map already holds a repo's files: cleared with it, so the next sync reads every file again.
_CODE_MAP_META = ("tsctx:%", "dirty:%", "rules:%", "rule_counts:%", "resolved_pairs")


class SchemaError(RuntimeError):
    """A store table that holds workspace state differs from this argus's schema; nothing was changed."""


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def connect(path: Path, *, notice: Callable[[str], None] | None = None) -> sqlite3.Connection:
    """Open the store, creating, migrating or upgrading it (see upgrade; `notice` gets what an upgrade did).
    Safe when several processes open it at once."""
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        raise RuntimeError(f"SQLite {sqlite3.sqlite_version} is too old: argus needs 3.38 or newer")
    conn = sqlite3.connect(path, autocommit=True, timeout=5.0)
    try:
        conn.row_factory = sqlite3.Row
        for pragma in PRAGMAS:
            conn.execute(pragma)
        _enable_wal(conn)
        migrate(conn)
        note = upgrade(conn, path)
    except BaseException:
        conn.close()
        raise
    if note and notice:
        notice(note)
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


def _norm(sql: str) -> str:
    return " ".join(re.sub(r"--[^\n]*", "", sql).split())


def _owner(table: str) -> str:
    """The table an object belongs to: an FTS shadow table (code_fts_stem_data) belongs to its FTS table."""
    return next((t for t in CODE_MAP if table == t or table.startswith(t + "_")), table)


@cache
def _schema() -> tuple[tuple[str, str, str, str], ...]:
    """(type, name, table, sql) of every object the current schema creates, in creation order."""
    with closing(sqlite3.connect(":memory:", autocommit=True)) as mem:
        for statement in (s for migration in MIGRATIONS for s in _statements(migration)):
            mem.execute(statement)
        sql = "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        return tuple(tuple(row) for row in mem.execute(sql + " ORDER BY rowid"))


def schema_drift(conn: sqlite3.Connection) -> tuple[list[str], list[str]]:
    """(code-map tables, other tables) with an object missing, extra or defined differently from the schema.
    Comments and whitespace do not count: an older argus edited the schema in place, at the same user_version."""
    want = {name: (_owner(table), _norm(sql)) for _, name, table, sql in _schema()}
    rows = conn.execute(
        "SELECT name, tbl_name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
    )
    have = {name: (_owner(table), _norm(sql)) for name, table, sql in rows}
    tables = {want[n][0] for n in want if have.get(n) != want[n]} | {have[n][0] for n in have.keys() - want.keys()}
    return sorted(t for t in tables if t in CODE_MAP), sorted(t for t in tables if t not in CODE_MAP)


def upgrade(conn: sqlite3.Connection, path: Path) -> str | None:
    """Bring a store an older argus made to the current schema. SQLite cannot alter a CHECK or add a constrained
    column in place, so a drifted code map is backed up (a copy next to the store) and rebuilt empty, for `map sync`
    to refill. A drifted table holding workspace state raises SchemaError and nothing changes. Returns a notice."""
    code_map, other = schema_drift(conn)
    if other:
        raise SchemaError(
            f"{path} was made by an older argus: {', '.join(other)} differ from this argus's schema and hold "
            "workspace state (Runs, bugs, pages, drafts), which argus will not rebuild"
        )
    if not code_map:
        return None
    backup = path.with_name(f"{path.name}.{time.strftime('%Y%m%d-%H%M%S')}-{time.time_ns() % 10**6:06d}.bak")
    conn.execute("VACUUM INTO ?", (str(backup),))
    backup.chmod(path.stat().st_mode & 0o777)
    with write(conn):
        if schema_drift(conn) != (code_map, []):  # another process upgraded it first
            backup.unlink()
            return None
        for table in CODE_MAP:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        for kind, name, table, sql in _schema():
            if _owner(table) in CODE_MAP and (kind != "table" or name in CODE_MAP):  # FTS shadow tables come along
                conn.execute(sql)
        conn.execute(f"DELETE FROM meta WHERE {' OR '.join(['key LIKE ?'] * len(_CODE_MAP_META))}", _CODE_MAP_META)
        conn.execute("UPDATE repos SET head_sha = NULL")
    return (
        f"[WARN] {path.name} was made by an older argus: rebuilt the code map ({', '.join(code_map)} changed) and "
        f"backed up the old store as {backup.name}; `argus map sync` refills it, and links the mapper resolved "
        "before are gone (they stay in the backup)"
    )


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
def write(conn: sqlite3.Connection, *, wait: bool = True, begun: bool = False) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on any error. Every state change and the run_events row
    describing it go through one of these. With wait=False a write lock held by another connection raises
    sqlite3.OperationalError ('database is locked') at once, instead of after the busy timeout. `begun`: the
    caller already ran BEGIN IMMEDIATE (write_queue.awrite, which waits for the lock without blocking)."""
    if begun:
        pass
    elif wait:
        conn.execute("BEGIN IMMEDIATE")
    else:
        conn.execute("PRAGMA busy_timeout=0")
        try:
            conn.execute("BEGIN IMMEDIATE")
        finally:
            conn.execute(PRAGMAS[0])
    ok = False
    try:
        yield conn
        ok = True
    finally:
        conn.execute("COMMIT" if ok else "ROLLBACK")
