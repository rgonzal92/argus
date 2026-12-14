"""SQLite connection, write transactions and forward migrations."""

import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from functools import cache
from importlib.resources import files
from pathlib import Path

from argus.store.preflight import check_idle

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
    # v5: criterion steps (run_pages.step: '' a page, else an AC id), the UNVERIFIED obligation status, and route
    # values an explorer discovered. SQLite cannot alter a CHECK or a primary key: each table is copied and rebuilt.
    """
CREATE TEMP TABLE old_run_pages AS SELECT * FROM run_pages;
DROP TABLE run_pages;
CREATE TABLE run_pages(
  run_id           TEXT NOT NULL REFERENCES runs(run_id),
  page_id          INTEGER NOT NULL REFERENCES pages(page_id),
  step             TEXT NOT NULL DEFAULT '',  -- '' a page step; else the acceptance criterion (AC id) it checks
  reason           TEXT NOT NULL CHECK(reason IN ('ticket','impact','dark_feature','target','anomaly')),
  priority         REAL NOT NULL,
  status           TEXT NOT NULL DEFAULT 'QUEUED' CHECK(status IN ('QUEUED','CLEARED','CLAIMED','DONE','BLOCKED')),
  prepass          TEXT CHECK(prepass IN ('clean','anomaly','error')),
  lease_id         TEXT,
  lease_expires_ms INTEGER,
  attempts         INTEGER NOT NULL DEFAULT 0,
  result_cas       TEXT,
  PRIMARY KEY(run_id, page_id, step)
) STRICT, WITHOUT ROWID;
INSERT INTO run_pages(run_id, page_id, reason, priority, status, prepass, lease_id, lease_expires_ms, attempts,
  result_cas)
  SELECT run_id, page_id, reason, priority, status, prepass, lease_id, lease_expires_ms, attempts, result_cas
  FROM old_run_pages;
DROP TABLE old_run_pages;
CREATE INDEX run_pages_claim ON run_pages(run_id, status, priority DESC);
CREATE UNIQUE INDEX run_pages_lease ON run_pages(lease_id) WHERE lease_id IS NOT NULL;
CREATE TEMP TABLE old_coverage AS SELECT * FROM coverage_obligations;
DROP TABLE coverage_obligations;
CREATE TABLE coverage_obligations(
  obligation_id INTEGER PRIMARY KEY,
  run_id        TEXT NOT NULL REFERENCES runs(run_id),
  kind          TEXT NOT NULL CHECK(kind IN (
                  'acceptance_criterion','impacted_page','dark_feature','backend_sweep','anomaly','drift')),
  ref           TEXT NOT NULL,
  text          TEXT NOT NULL,
  page_id       INTEGER REFERENCES pages(page_id),
  status        TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','VERIFIED','FAILED','WAIVED','UNVERIFIED')),
  resolved_by   TEXT CHECK(resolved_by IN ('prepass','explorer','coordinator','human')),
  bug_id        TEXT,
  evidence_cas  TEXT,
  waiver_reason TEXT,
  updated_ms    INTEGER NOT NULL,
  UNIQUE(run_id, kind, ref),
  CHECK(status <> 'WAIVED' OR (resolved_by = 'human' AND waiver_reason IS NOT NULL))
) STRICT;
INSERT INTO coverage_obligations SELECT * FROM old_coverage;
DROP TABLE old_coverage;
CREATE INDEX coverage_open ON coverage_obligations(run_id, status);
CREATE TEMP TABLE old_route_values AS SELECT * FROM route_values;
DROP TABLE route_values;
CREATE TABLE route_values (
  route_pattern TEXT NOT NULL,
  source        TEXT NOT NULL CHECK(source IN ('discovered','visited','link','ticket')),
  path          TEXT NOT NULL,
  detail        TEXT NOT NULL DEFAULT '',
  seen_ms       INTEGER NOT NULL,
  PRIMARY KEY (route_pattern, source)
);
INSERT INTO route_values SELECT * FROM old_route_values;
DROP TABLE old_route_values;
""",
    """
CREATE TEMP TABLE old_route_values AS SELECT * FROM route_values;
DROP TABLE route_values;
CREATE TABLE route_values (
  route_pattern TEXT NOT NULL,
  source        TEXT NOT NULL CHECK(source IN ('discovered','visited','link','ticket','spec','api')),
  path          TEXT NOT NULL,
  detail        TEXT NOT NULL DEFAULT '',
  seen_ms       INTEGER NOT NULL,
  PRIMARY KEY (route_pattern, source)
);
INSERT INTO route_values SELECT * FROM old_route_values;
DROP TABLE old_route_values;
""",
    """
CREATE TEMP TABLE old_signals AS SELECT * FROM signals;
DROP TABLE signals;
CREATE TABLE signals(
  signal_id     INTEGER PRIMARY KEY,
  page_id       INTEGER NOT NULL REFERENCES pages(page_id),
  kind          TEXT NOT NULL CHECK(kind IN (
                  'js_error','console_error','http_error','graphql_error','slow_call','broken_image','bad_text',
                  'hydration','wcag','overflow','schema_drift','visual_drift','silent_write')),
  sig_key       TEXT NOT NULL,              -- normalized: what makes two hits the same signal
  sample        TEXT,
  status        TEXT NOT NULL DEFAULT 'ACTIVE' CHECK(status IN ('ACTIVE','IGNORED','PROMOTED')),
  bug_id        TEXT REFERENCES bugs(bug_id),   -- set when PROMOTED
  first_build   TEXT,
  last_build    TEXT,
  seen_runs     INTEGER NOT NULL DEFAULT 1,
  first_seen_ms INTEGER NOT NULL,
  last_seen_ms  INTEGER NOT NULL,
  UNIQUE(page_id, kind, sig_key)
) STRICT;
INSERT INTO signals SELECT * FROM old_signals;
DROP TABLE old_signals;
CREATE INDEX IF NOT EXISTS signals_status ON signals(status, page_id);
CREATE TABLE observed_entities(
  kind      TEXT NOT NULL,                  -- the key an API reply kept the record under: 'units', 'adminAlertRules'
  remote_id TEXT NOT NULL,
  fields    TEXT NOT NULL,                  -- JSON: booleans and short one-word values only (watch.traits)
  seen_ms   INTEGER NOT NULL,
  PRIMARY KEY(kind, remote_id)
) STRICT, WITHOUT ROWID;
""",
    # every claim and status call reads the live leases of every Run: through the few CLAIMED rows, not a scan
    "CREATE INDEX run_pages_live ON run_pages(lease_expires_ms) WHERE status = 'CLAIMED';",
    # v9: the hint of an unsettled criterion gets its own column (it shared waiver_reason while the obligation was
    # OPEN), and an obligation that was UNVERIFIED from the start names no resolver. Old rows go on as they did: an
    # explored criterion gets its hint back (its reason up to the last '; recorded '), and what the coordinator left
    # UNVERIFIED, but for the sweep, names no resolver either, so a Build change still leaves it.
    """
ALTER TABLE coverage_obligations ADD COLUMN hint TEXT;
UPDATE coverage_obligations SET hint = waiver_reason, waiver_reason = NULL
  WHERE status = 'OPEN' AND waiver_reason IS NOT NULL;
UPDATE coverage_obligations
  SET hint = (
    SELECT nullif(replace(substr(head, 1, length(head) - 1), char(1), '; recorded '), '')
    FROM (SELECT rtrim(marked, replace(marked, char(1), '')) AS head
          FROM (SELECT replace(coverage_obligations.waiver_reason, '; recorded ', char(1)) AS marked)))
  WHERE kind = 'acceptance_criterion' AND status = 'UNVERIFIED' AND resolved_by = 'explorer';
UPDATE coverage_obligations SET resolved_by = NULL
  WHERE status = 'UNVERIFIED' AND resolved_by = 'coordinator' AND kind <> 'backend_sweep';
""",
    """
CREATE TABLE signal_runs(signal_id INTEGER NOT NULL REFERENCES signals ON DELETE CASCADE,run_id TEXT NOT NULL,
 PRIMARY KEY(signal_id,run_id)) WITHOUT ROWID;
ALTER TABLE nav_macros ADD COLUMN assert_text TEXT;
ALTER TABLE coverage_obligations ADD COLUMN archived INTEGER NOT NULL DEFAULT 0;
ALTER TABLE jira_drafts ADD COLUMN uncertain INTEGER NOT NULL DEFAULT 0;
CREATE TABLE pending_seeds(run_id TEXT NOT NULL REFERENCES runs(run_id), token TEXT PRIMARY KEY);
CREATE TABLE run_locator_counts(run_id TEXT NOT NULL, page_id INTEGER NOT NULL, hits INTEGER DEFAULT 0,
 heals INTEGER DEFAULT 0, PRIMARY KEY(run_id,page_id)) WITHOUT ROWID;
""",
    """
ALTER TABLE runs DROP COLUMN persona;
ALTER TABLE runs ADD COLUMN historical INTEGER NOT NULL DEFAULT 0;
UPDATE runs SET historical = 1;
""",
    """
CREATE TABLE research(scope TEXT, kind TEXT, note TEXT, sources TEXT CHECK(json_valid(sources)),
 PRIMARY KEY(scope,kind,note)) STRICT, WITHOUT ROWID;
""",
    """
CREATE TABLE investigation(run_id TEXT PRIMARY KEY REFERENCES runs(run_id), pending TEXT, blocked TEXT,
 agency TEXT) STRICT;
CREATE TABLE lookup_pages(run_id TEXT,page_id INTEGER,step TEXT,PRIMARY KEY(run_id,page_id,step)) STRICT;
CREATE TABLE lookup_leases(lease_id TEXT PRIMARY KEY, failure TEXT, scope TEXT) STRICT;
CREATE TABLE screens(run_id TEXT, ref TEXT, criterion TEXT, alternative TEXT, PRIMARY KEY(run_id,ref)) STRICT;
ALTER TABLE route_values RENAME TO prior_route_values;
CREATE TABLE route_values (
  route_pattern TEXT NOT NULL,
  source TEXT NOT NULL CHECK(source IN ('discovered','visited','link','ticket','spec','api')),
  path TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '', seen_ms INTEGER NOT NULL,
  scope TEXT NOT NULL DEFAULT 'legacy', PRIMARY KEY(route_pattern,source,scope)
);
INSERT INTO route_values SELECT *, 'legacy' FROM prior_route_values;
DROP TABLE prior_route_values;
CREATE TABLE confirmed_paths(scope TEXT,route TEXT,path TEXT,PRIMARY KEY(scope,route,path)) WITHOUT ROWID;
ALTER TABLE observed_entities RENAME TO prior_entities;
CREATE TABLE observed_entities(
  kind TEXT NOT NULL, remote_id TEXT NOT NULL, fields TEXT NOT NULL, seen_ms INTEGER NOT NULL,
  scope TEXT NOT NULL, PRIMARY KEY(kind,remote_id,scope)
) STRICT, WITHOUT ROWID;
INSERT INTO observed_entities SELECT *, 'legacy' FROM prior_entities;
DROP TABLE prior_entities;
ALTER TABLE nav_macros ADD COLUMN scope TEXT;
ALTER TABLE locator_cache ADD COLUMN scope TEXT;
ALTER TABLE research ADD COLUMN details TEXT NOT NULL DEFAULT '{}';
UPDATE research SET scope='legacy:'||scope;
""",
    """
ALTER TABLE screens ADD COLUMN params TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(params));
ALTER TABLE research RENAME TO prior_research;
CREATE TABLE research(scope TEXT, kind TEXT, note TEXT, sources TEXT CHECK(json_valid(sources)),
 details TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(details)),
 PRIMARY KEY(scope,kind,note,details)) STRICT, WITHOUT ROWID;
INSERT INTO research SELECT * FROM prior_research;
DROP TABLE prior_research;
UPDATE research SET kind='unresolved' WHERE kind='independent';
""",
    """
CREATE TABLE verification_basis(
 obligation_id INTEGER PRIMARY KEY REFERENCES coverage_obligations(obligation_id) ON DELETE CASCADE,
 digest TEXT NOT NULL
) STRICT;
UPDATE coverage_obligations SET status='UNVERIFIED',waiver_reason='repeat check with current screen evidence'
 WHERE kind='acceptance_criterion' AND status='VERIFIED' AND NOT archived
 AND run_id IN (SELECT run_id FROM runs WHERE status NOT IN ('CLOSED','REPORTED','ABORTED'));
""",
    "ALTER TABLE run_pages ADD COLUMN abandonments INTEGER NOT NULL DEFAULT 0 CHECK(abandonments >= 0);",
    """
CREATE TABLE run_information(
 run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
 kind TEXT NOT NULL CHECK(kind IN ('telemetry','unload')),
 occurrences INTEGER NOT NULL,
 PRIMARY KEY(run_id,kind)
) STRICT, WITHOUT ROWID;
""",
    """
-- Dropping the parent cascades through verification_basis even inside this transaction.
CREATE TEMP TABLE saved_basis AS SELECT * FROM verification_basis;
CREATE TEMP TABLE old_coverage AS SELECT * FROM coverage_obligations;
DELETE FROM verification_basis;
DROP TABLE coverage_obligations;
CREATE TABLE coverage_obligations(
  obligation_id INTEGER PRIMARY KEY,
  run_id        TEXT NOT NULL REFERENCES runs(run_id),
  kind          TEXT NOT NULL CHECK(kind IN (
                  'acceptance_criterion','impacted_page','dark_feature','backend_sweep','anomaly','drift')),
  ref           TEXT NOT NULL,
  text          TEXT NOT NULL,
  page_id       INTEGER REFERENCES pages(page_id),
  status        TEXT NOT NULL DEFAULT 'OPEN' CHECK(status IN ('OPEN','VERIFIED','FAILED','WAIVED','UNVERIFIED','N/A')),
  resolved_by   TEXT CHECK(resolved_by IN ('prepass','explorer','coordinator','human')),
  bug_id        TEXT,
  evidence_cas  TEXT,
  waiver_reason TEXT,
  updated_ms    INTEGER NOT NULL,
  hint          TEXT,
  archived      INTEGER NOT NULL DEFAULT 0,
  sweep_reason  TEXT CHECK(sweep_reason IS NULL OR kind='backend_sweep'),
  UNIQUE(run_id, kind, ref),
  CHECK(status <> 'WAIVED' OR (resolved_by = 'human' AND waiver_reason IS NOT NULL)),
  CHECK(status <> 'N/A' OR (kind='backend_sweep' AND resolved_by IS NOT NULL
      AND resolved_by IN ('coordinator','human') AND length(trim(coalesce(waiver_reason,'')))>0
      AND bug_id IS NULL AND sweep_reason IS NULL))
) STRICT;
INSERT INTO coverage_obligations SELECT obligation_id,run_id,kind,ref,text,page_id,status,resolved_by,
  bug_id,evidence_cas,waiver_reason,updated_ms,hint,archived,NULL FROM old_coverage;
DROP TABLE old_coverage;
CREATE INDEX coverage_open ON coverage_obligations(run_id, status);
INSERT INTO verification_basis SELECT * FROM saved_basis;
DROP TABLE saved_basis;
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
_CODE_MAP_META = (
    "tsctx:%",
    "dirty:%",
    "rules:%",
    "rule_counts:%",
    "resolved_pairs",
    "map_revision",
    "map_marks",
    "map_answered",
)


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
            if version == 10:
                check_idle(conn)
            if version == 17:
                _, changed = schema_drift(conn, version)
                if {"coverage_obligations", "verification_basis"}.intersection(changed):
                    raise SchemaError("An older argus changed coverage or verification_basis. Keep the old store.")
            for statement in _statements(MIGRATIONS[version]):
                conn.execute(statement)
            if version == 17 and conn.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("foreign key violation while upgrading coverage evidence")
            conn.execute(f"PRAGMA user_version = {version + 1}")


def _norm(sql: str) -> str:
    return " ".join(re.sub(r"--[^\n]*", "", sql).split())


def _owner(table: str) -> str:
    """The table an object belongs to: an FTS shadow table (code_fts_stem_data) belongs to its FTS table."""
    return next((t for t in CODE_MAP if table == t or table.startswith(t + "_")), table)


@cache
def _schema(version: int | None = None) -> tuple[tuple[str, str, str, str], ...]:
    """(type, name, table, sql) of every object the current schema creates, in creation order."""
    with closing(sqlite3.connect(":memory:", autocommit=True)) as mem:
        for statement in (s for migration in MIGRATIONS[:version] for s in _statements(migration)):
            mem.execute(statement)
        sql = "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
        return tuple(tuple(row) for row in mem.execute(sql + " ORDER BY rowid"))


def schema_drift(conn: sqlite3.Connection, version: int | None = None) -> tuple[list[str], list[str]]:
    """(code-map tables, other tables) with an object missing, extra or defined differently from the schema.
    Comments and whitespace do not count: an older argus edited the schema in place, at the same user_version."""
    want = {name: (_owner(table), _norm(sql)) for _, name, table, sql in _schema(version)}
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
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException as error:
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error as rollback:
                error.add_note(f"Rollback also failed: {rollback}")
        raise
