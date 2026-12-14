"""A store made by an older argus. Code-map tables are rebuilt in place after a backup, because `map sync` refills
them from source; a changed table that holds Run or bug state is refused, never dropped."""

import sqlite3
from pathlib import Path

import pytest

import twin_workspace as tw
from argus.engine import obligations
from argus.store import coverage, db
from argus.surface import cmd_misc
from argus.surface.context import EXIT_UNAVAILABLE, Ctx, invoke
from conftest import ROOT

TWIN = ROOT / "tests" / "synthetic_twin"
CURRENT = (ROOT / "lib" / "argus" / "store" / "schema.sql").read_text(encoding="utf-8")
# The schema before the pw-test rule (3d183d3): no 'e2e_test' node kind, no 'covers' edge kind.
BEFORE_PW_TEST = CURRENT.replace("'overlay','e2e_test'", "'overlay'").replace(",'guards','covers'", ",'guards'")
# The first schema (14084b6): also no indexed_files.module column.
FIRST = "\n".join(line for line in BEFORE_PW_TEST.splitlines() if not line.lstrip().startswith("module "))


def _old_store(path: Path, schema: str) -> None:
    """A store as that argus left it: its schema at user_version 1, with rows in a code-map and a state table."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, autocommit=True)
    conn.execute("BEGIN")
    for statement in db._statements(schema):
        conn.execute(statement)
    conn.execute("INSERT INTO repos(repo_id, root, role, head_sha) VALUES ('web', 'web', 'frontend', 'abc')")
    conn.execute("INSERT INTO pages(route_pattern) VALUES ('/kept')")
    conn.execute("INSERT INTO meta(key, value) VALUES ('rules:web', 'old'), ('current_build', 'b7')")
    conn.execute("COMMIT")
    conn.close()


@pytest.fixture
def ws(mapped: tw.Mapped, tmp_path: Path) -> Path:
    for repo in mapped.repos:
        (tmp_path / repo.root).symlink_to(mapped.base / repo.root)
    (tmp_path / ".argus").mkdir()
    (tmp_path / ".argus" / "config.toml").write_text((TWIN / "config.toml").read_text(encoding="utf-8"))
    return tmp_path


def test_the_old_schemas_are_what_this_test_claims() -> None:
    assert BEFORE_PW_TEST != CURRENT and "'e2e_test'" not in BEFORE_PW_TEST and "'covers'" not in BEFORE_PW_TEST
    assert "module " not in FIRST and "module " in BEFORE_PW_TEST


@pytest.mark.parametrize("schema", [BEFORE_PW_TEST, FIRST], ids=["before-pw-test", "first"])
def test_map_sync_upgrades_an_old_store_in_place_after_a_backup(ws: Path, schema: str) -> None:
    store = ws / ".argus" / "argus.db"
    _old_store(store, schema)
    ctx = Ctx(ws, data_dir=ws / "data")
    r = invoke(cmd_misc.map_sync, ctx, [])
    ctx.close()
    assert r.exit == 0, r.err
    backups = sorted((ws / ".argus").glob("argus.db.*.bak"))
    assert len(backups) == 1
    assert "rebuilt the code map" in r.err and str(backups[0].name) in r.err and "[WARN]" in r.err
    conn = sqlite3.connect(store)
    assert conn.execute("SELECT count(*) FROM code_nodes WHERE kind = 'e2e_test'").fetchone()[0] > 0
    assert conn.execute("SELECT count(*) FROM code_edges WHERE kind = 'covers'").fetchone()[0] > 0
    assert conn.execute("SELECT count(*) FROM indexed_files WHERE module IS NOT NULL").fetchone()[0] > 0
    assert conn.execute("SELECT 1 FROM pages WHERE route_pattern = '/kept'").fetchone()  # state is untouched
    assert conn.execute("SELECT value FROM meta WHERE key = 'current_build'").fetchone()[0] == "b7"
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"page_nodes_node", "unresolved_edges_src", "run_events_type"} <= indexes  # rebuilt with the code map
    old = sqlite3.connect(backups[0])  # the backup is the store as it was
    assert old.execute("SELECT value FROM meta WHERE key = 'rules:web'").fetchone()[0] == "old"
    assert "'e2e_test'" not in old.execute("SELECT sql FROM sqlite_master WHERE name = 'code_nodes'").fetchone()[0]
    ctx = Ctx(ws, data_dir=ws / "data")
    again = invoke(cmd_misc.map_sync, ctx, [])  # a current store is left alone
    ctx.close()
    assert again.exit == 0 and "[WARN]" not in again.err
    assert len(list((ws / ".argus").glob("argus.db.*.bak"))) == 1


def test_a_changed_state_table_is_refused_with_the_way_out_and_nothing_is_dropped(ws: Path) -> None:
    store = ws / ".argus" / "argus.db"
    _old_store(store, BEFORE_PW_TEST.replace("'tests','other'", "'tests','other','legacy'"))
    ctx = Ctx(ws, data_dir=ws / "data")
    r = invoke(cmd_misc.map_sync, ctx, [])
    ctx.close()
    assert r.exit == EXIT_UNAVAILABLE
    assert "older argus" in r.err and "repos" in r.err and "next: " in r.err and "internal error" not in r.err
    assert not list((ws / ".argus").glob("argus.db.*.bak"))
    conn = sqlite3.connect(store)
    assert "'e2e_test'" not in conn.execute("SELECT sql FROM sqlite_master WHERE name = 'code_nodes'").fetchone()[0]
    assert conn.execute("SELECT 1 FROM pages WHERE route_pattern = '/kept'").fetchone()


def test_a_new_store_matches_the_schema_and_is_not_backed_up(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "argus.db")
    assert db.schema_drift(conn) == ([], [])
    conn.close()
    assert not list(tmp_path.glob("*.bak"))


def test_v2_to_v3_migration_backfills_run_scoped_decisions_and_preserves_workspace_rows(tmp_path: Path) -> None:
    store = tmp_path / "argus.db"
    raw = sqlite3.connect(store, autocommit=True)
    raw.execute("BEGIN")
    for migration in db.MIGRATIONS[:2]:
        for stmt in db._statements(migration):
            raw.execute(stmt)
    raw.execute("PRAGMA user_version = 2")
    raw.execute(
        "INSERT INTO decisions(question, blocking, asked_ms) VALUES"
        " ('[run_abc1] env check 1 failed: stats down', 1, 10),"
        " ('[run_abc1] The code map cannot place bug bug_42: is it the ticket''s own change?', 1, 11),"
        " ('DEMO-7 is not settled: [run_a] x', 1, 12),"
        " ('[DEMO-7] which count', 0, 13)"
    )
    raw.execute("COMMIT")
    raw.close()

    conn = db.connect(store)
    assert db.schema_drift(conn) == ([], [])
    rows = conn.execute("SELECT question, run_id, gate, bug_id FROM decisions ORDER BY decision_id").fetchall()
    assert [tuple(r) for r in rows] == [
        ("env check 1 failed: stats down", "run_abc1", "plan", None),
        ("The code map cannot place bug bug_42: is it the ticket's own change?", "run_abc1", "close", "bug_42"),
        ("DEMO-7 is not settled: [run_a] x", None, None, None),
        ("[DEMO-7] which count", None, None, None),
    ]
    conn.close()


def test_v4_to_v5_migration_adds_criterion_steps_and_unverified_and_keeps_every_row(tmp_path: Path) -> None:
    store = tmp_path / "argus.db"
    raw = sqlite3.connect(store, autocommit=True)
    raw.execute("BEGIN")
    for migration in db.MIGRATIONS[:4]:
        for stmt in db._statements(migration):
            raw.execute(stmt)
    raw.execute("PRAGMA user_version = 4")
    raw.execute("INSERT INTO pages(route_pattern) VALUES ('/units')")
    raw.execute(
        "INSERT INTO runs(run_id, mode, status, persona, budget, created_ms, updated_ms)"
        " VALUES ('run_a', 'EXPLORE', 'ABORTED', 'admin', 'standard', 1, 1)"
    )
    raw.execute(
        "INSERT INTO run_pages(run_id, page_id, reason, priority, lease_id) VALUES ('run_a', 1, 'target', 2, 'l1')"
    )
    raw.execute(
        "INSERT INTO coverage_obligations(run_id, kind, ref, text, page_id, status, resolved_by, updated_ms)"
        " VALUES ('run_a', 'impacted_page', '/units', 'works', 1, 'VERIFIED', 'prepass', 3)"
    )
    raw.execute("INSERT INTO route_values VALUES ('/units/:id', 'visited', '/units/7', '', 4)")
    raw.execute("COMMIT")
    raw.close()

    conn = db.connect(store)
    assert db.schema_drift(conn) == ([], [])
    assert tuple(conn.execute("SELECT page_id, step, priority, lease_id FROM run_pages").fetchone()) == (
        1,
        "",
        2.0,
        "l1",
    )
    assert tuple(conn.execute("SELECT ref, status, resolved_by FROM coverage_obligations").fetchone()) == (
        "/units",
        "VERIFIED",
        "prepass",
    )
    assert tuple(conn.execute("SELECT path, source FROM route_values").fetchone()) == ("/units/7", "visited")
    conn.execute(
        "INSERT INTO run_pages(run_id, page_id, step, reason, priority) VALUES ('run_a', 1, ?, 'ticket', 2)",
        (f"AC-{1}",),
    )  # a criterion step on the same page: the key holds the step
    conn.execute("UPDATE coverage_obligations SET status = 'UNVERIFIED'")
    conn.execute(
        "INSERT INTO route_values(route_pattern,source,path,detail,seen_ms) "
        "VALUES ('/units/:id', 'discovered', '/units/9', 'found', 5)"
    )
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"run_pages_claim", "run_pages_lease", "coverage_open"} <= indexes
    conn.close()


def test_v5_to_v6_migration_lets_route_values_come_from_a_spec_or_an_api_reply(tmp_path: Path) -> None:
    store = tmp_path / "argus.db"
    raw = sqlite3.connect(store, autocommit=True)
    raw.execute("BEGIN")
    for migration in db.MIGRATIONS[:5]:
        for stmt in db._statements(migration):
            raw.execute(stmt)
    raw.execute("PRAGMA user_version = 5")
    raw.execute("INSERT INTO route_values VALUES ('/units/:id', 'visited', '/units/7', '', 4)")
    raw.execute("COMMIT")
    raw.close()

    conn = db.connect(store)
    assert db.schema_drift(conn) == ([], [])
    conn.execute(
        "INSERT INTO route_values(route_pattern,source,path,detail,seen_ms) "
        "VALUES ('/units/:id', 'spec', '/units/8', '', 5)"
    )
    conn.execute(
        "INSERT INTO route_values(route_pattern,source,path,detail,seen_ms) "
        "VALUES ('/units/:id', 'api', '/units/9', '', 6)"
    )
    assert [r[0] for r in conn.execute("SELECT path FROM route_values ORDER BY seen_ms")] == [
        "/units/7",
        "/units/8",
        "/units/9",
    ]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO route_values(route_pattern,source,path,detail,seen_ms) "
            "VALUES ('/units/:id', 'guess', '/units/1', '', 7)"
        )
    conn.close()


def test_v6_to_v7_migration_adds_the_silent_write_signal_and_keeps_rows_and_the_index(tmp_path: Path) -> None:
    store = tmp_path / "argus.db"
    raw = sqlite3.connect(store, autocommit=True)
    raw.execute("BEGIN")
    for migration in db.MIGRATIONS[:6]:
        for stmt in db._statements(migration):
            raw.execute(stmt)
    raw.execute("PRAGMA user_version = 6")
    raw.execute("INSERT INTO pages(route_pattern) VALUES ('/units')")
    raw.execute(
        "INSERT INTO signals(page_id, kind, sig_key, first_seen_ms, last_seen_ms) VALUES (1, 'js_error', 'k', 1, 2)"
    )
    raw.execute("COMMIT")
    raw.close()

    conn = db.connect(store)
    assert db.schema_drift(conn) == ([], [])
    conn.execute(
        "INSERT INTO signals(page_id, kind, sig_key, first_seen_ms, last_seen_ms) VALUES (1, 'silent_write', 's', 3, 3)"
    )
    assert [r[0] for r in conn.execute("SELECT kind FROM signals ORDER BY signal_id")] == ["js_error", "silent_write"]
    assert conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'signals_status'").fetchone()
    conn.close()


def test_v8_to_v9_migration_gives_the_hint_its_own_column_and_old_rows_go_on_as_they_did(tmp_path: Path) -> None:
    store = tmp_path / "argus.db"
    raw = sqlite3.connect(store, autocommit=True)
    raw.execute("BEGIN")
    for migration in db.MIGRATIONS[:8]:
        for stmt in db._statements(migration):
            raw.execute(stmt)
    raw.execute("PRAGMA user_version = 8")
    raw.execute(
        "INSERT INTO runs(run_id, mode, ticket_key, persona, created_ms, updated_ms,status)"
        " VALUES ('run_1', 'VERIFY', 'DEMO-7', 'admin', 1, 1,'REPORTED')"
    )
    hint = "not settled. A hint from the code: Größe ≤ 200 (LimitValidator)"
    old = [  # ref, kind, status, resolved by, reason: as the argus before this migration left them
        ("open hinted", "acceptance_criterion", "OPEN", None, hint),
        ("open", "acceptance_criterion", "OPEN", None, None),
        ("capped", "acceptance_criterion", "UNVERIFIED", "explorer", f"{hint}; recorded VERIFIED"),
        ("capped twice", "acceptance_criterion", "UNVERIFIED", "explorer", "a; recorded b; recorded FAILED"),
        ("no match", "acceptance_criterion", "UNVERIFIED", "explorer", "no matching item"),
        ("not settled", "acceptance_criterion", "UNVERIFIED", "coordinator", "not settled"),
        ("open at close", "impacted_page", "UNVERIFIED", "coordinator", "still open when the Run closed"),
        ("sweep", "backend_sweep", "UNVERIFIED", "coordinator", "no log source"),
        ("verified", "impacted_page", "VERIFIED", "prepass", None),
        ("waived", "acceptance_criterion", "WAIVED", "human", "out of scope"),
    ]
    raw.executemany(
        "INSERT INTO coverage_obligations(run_id, ref, kind, status, resolved_by, waiver_reason, text, updated_ms)"
        " VALUES ('run_1', ?, ?, ?, ?, ?, 'a text', 1)",
        old,
    )
    raw.execute("COMMIT")
    raw.close()

    conn = db.connect(store)
    assert db.schema_drift(conn) == ([], [])
    got = {o.ref: (str(o.status), o.resolved_by, o.waiver_reason, o.hint) for o in coverage.for_run(conn, "run_1")}
    assert got == {
        "open hinted": ("OPEN", None, None, hint),  # the hint left the reason's column
        "open": ("OPEN", None, None, None),
        "capped": ("UNVERIFIED", "explorer", f"{hint}; recorded VERIFIED", hint),  # its reason up to the record
        "capped twice": ("UNVERIFIED", "explorer", "a; recorded b; recorded FAILED", "a; recorded b"),
        "no match": ("UNVERIFIED", "explorer", "no matching item", None),
        "not settled": ("UNVERIFIED", None, "not settled", None),  # nobody resolved it
        "open at close": ("UNVERIFIED", None, "still open when the Run closed", None),
        "sweep": ("UNVERIFIED", "coordinator", "no log source", None),
        "verified": ("VERIFIED", "prepass", None, None),
        "waived": ("WAIVED", "human", "out of scope", None),
    }
    with db.write(conn):  # a Build change after the upgrade reopens what it reopened before it
        obligations.build_changed(conn, "run_1")
    after = {o.ref: (str(o.status), o.hint) for o in coverage.for_run(conn, "run_1")}
    assert after == {
        "open hinted": ("OPEN", hint),
        "open": ("OPEN", None),
        "capped": ("OPEN", hint),  # explored again, and capped again
        "capped twice": ("OPEN", "a; recorded b"),
        "no match": ("OPEN", None),
        "not settled": ("UNVERIFIED", None),
        "open at close": ("UNVERIFIED", None),
        "sweep": ("OPEN", None),
        "verified": ("OPEN", None),
        "waived": ("WAIVED", None),
    }
    conn.close()


def test_v13_screen_and_source_facts_survive_without_trusting_old_exemptions(tmp_path: Path) -> None:
    store = tmp_path / "argus.db"
    raw = sqlite3.connect(store, autocommit=True)
    for migration in db.MIGRATIONS[:13]:
        for stmt in db._statements(migration):
            raw.execute(stmt)
    raw.execute("PRAGMA user_version=13")
    raw.execute("INSERT INTO screens VALUES('run_1','ref','criterion','choice')")
    raw.execute("INSERT INTO research VALUES('key','route','/orders/:tab','[]','{}')")
    raw.execute("INSERT INTO research VALUES('key','independent','old','[]','{}')")
    raw.close()
    conn = db.connect(store)
    try:
        assert tuple(conn.execute("SELECT * FROM screens").fetchone()) == ("run_1", "ref", "criterion", "choice", "{}")
        assert {r[0] for r in conn.execute("SELECT kind FROM research")} == {"route", "unresolved"}
        conn.execute(
            "INSERT INTO research VALUES('key','route','/orders/:tab','[]',?)", ('{"tabs":{"tab":["history"]}}',)
        )
        assert conn.execute("SELECT count(*) FROM research").fetchone()[0] == 3
    finally:
        conn.close()


@pytest.mark.parametrize("problem", ["", "orphan", "drift", "other key"])
def test_backend_upgrade_preserves_basis_or_rolls_back(tmp_path: Path, problem: str) -> None:
    raw = sqlite3.connect(tmp_path / "before.db", autocommit=True)
    try:
        for migration in db.MIGRATIONS[:17]:
            for stmt in db._statements(migration):
                raw.execute(stmt)
        raw.execute("PRAGMA user_version=17")
        raw.execute(
            "INSERT INTO runs(run_id,mode,status,ticket_key,created_ms,updated_ms)"
            " VALUES('r','VERIFY','REPORTED','DEMO-7',1,1)"
        )
        raw.execute("""INSERT INTO coverage_obligations(
            obligation_id,run_id,kind,ref,text,status,resolved_by,updated_ms,hint,archived)
            VALUES(43,'r','acceptance_criterion','check','Ready','VERIFIED','explorer',3,'old hint',1)""")
        raw.execute("INSERT INTO verification_basis VALUES(43,'evidence')")
        if problem == "orphan":
            raw.execute("INSERT INTO verification_basis VALUES(44,'orphan')")
        if problem == "drift":
            raw.execute("ALTER TABLE coverage_obligations ADD COLUMN retained TEXT")
        if problem == "other key":
            raw.execute("INSERT INTO pending_seeds VALUES('unknown','token')")
        raw.execute("PRAGMA foreign_keys=ON")
        if problem:
            with pytest.raises(db.SchemaError if problem == "drift" else sqlite3.IntegrityError):
                db.migrate(raw)
            assert raw.execute("PRAGMA user_version").fetchone()[0] == 17
        else:
            db.migrate(raw)
            assert raw.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.schema_drift(raw) == ([], [])
        assert raw.execute("""SELECT obligation_id,status,hint,archived,digest FROM coverage_obligations
            JOIN verification_basis USING(obligation_id)""").fetchall() == [(43, "VERIFIED", "old hint", 1, "evidence")]
    finally:
        raw.close()


def test_upgrade_keeps_history_and_requires_fresh_evidence_for_open_runs() -> None:
    raw = sqlite3.connect(":memory:", autocommit=True)
    try:
        for migration in db.MIGRATIONS[:14]:
            for stmt in db._statements(migration):
                raw.execute(stmt)
        raw.execute("PRAGMA user_version=14")
        for status in ("REPORTED", "EXPLORING"):
            raw.execute(
                "INSERT INTO runs(run_id,mode,status,ticket_key,created_ms,updated_ms) "
                "VALUES(?,'VERIFY',?,'DEMO-7',1,1)",
                (status, status),
            )
            raw.execute(
                """INSERT INTO coverage_obligations(run_id,kind,ref,text,status,resolved_by,updated_ms)
                VALUES(?,'acceptance_criterion','check','Ready','VERIFIED','explorer',3)""",
                (status,),
            )
        db.migrate(raw)
        assert dict(raw.execute("SELECT run_id,status FROM coverage_obligations")) == {
            "REPORTED": "VERIFIED",
            "EXPLORING": "UNVERIFIED",
        }
    finally:
        raw.close()
