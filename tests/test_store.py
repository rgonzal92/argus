import enum
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import zstandard

from argus.core import enums
from argus.core.enums import DraftAction, FixtureStatus, MacroOp, Severity, TokenKind
from argus.core.models import BugObservation, Fixture, Locator, MacroStep, NavMacro
from argus.store import approvals, bugs, db, events, fixtures, navigation
from argus.store.cas import CAS
from argus.store.pages import ensure_page, section_route
from conftest import ROOT

# ---------------------------------------------------------------- schema and transactions


def test_schema_matches_the_spec() -> None:
    spec = (ROOT / "docs" / "ARGUS_V2_SPEC.md").read_text(encoding="utf-8")
    ddl = re.search(r"```sql\n(.*?)```", spec, re.S)
    assert ddl and ddl.group(1) == (ROOT / "lib/argus/store/schema.sql").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("enum", "table", "column"),
    [
        (enums.RunMode, "runs", "mode"),
        (enums.RunStatus, "runs", "status"),
        (enums.BudgetMode, "runs", "budget"),
        (enums.QAStatus, "runs", "qa_status"),
        (enums.PageQueueStatus, "run_pages", "status"),
        (enums.ObligationKind, "coverage_obligations", "kind"),
        (enums.ObligationStatus, "coverage_obligations", "status"),
        (enums.BugStatus, "bugs", "status"),
        (enums.Severity, "bugs", "severity"),
        (enums.FixtureStatus, "fixtures_ledger", "status"),
        (enums.DraftAction, "jira_drafts", "action"),
        (enums.TokenKind, "token_ledger", "kind"),
        (enums.SignalKind, "signals", "kind"),
        (enums.DraftStatus, "jira_drafts", "status"),
        (enums.PrepassResult, "run_pages", "prepass"),
        (enums.PageReason, "run_pages", "reason"),
        (enums.ResolvedBy, "coverage_obligations", "resolved_by"),
    ],
)
def test_enums_match_schema_checks(conn: sqlite3.Connection, enum: type[enum.StrEnum], table: str, column: str) -> None:
    sql = conn.execute("SELECT sql FROM sqlite_master WHERE name = ?", (table,)).fetchone()[0]
    m = re.search(rf"\b{column}\b[^\n]*?CHECK\({column} IN \(([^)]*)\)", sql, re.S)
    assert m, f"no CHECK list for {table}.{column}"
    assert set(re.findall(r"'([^']*)'", m.group(1))) == {e.value for e in enum}


def test_connect_is_idempotent_and_refuses_newer_schema(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    c1 = db.connect(path)
    assert c1.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
    assert c1.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c1.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    db.connect(path).close()
    c1.execute(f"PRAGMA user_version = {len(db.MIGRATIONS) + 1}")
    with pytest.raises(RuntimeError, match="newer"):
        db.connect(path)


V2_INDEXES = {
    "run_events_type",
    "bug_sightings_run",
    "signals_status",
    "unresolved_edges_src",
    "page_nodes_node",
    "nav_macros_page",
}


def _indexes(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}


def test_a_new_store_has_the_v2_indexes_and_a_v1_store_gains_them(tmp_path: Path) -> None:
    c = db.connect(tmp_path / "new.db")
    assert _indexes(c) >= V2_INDEXES
    c.close()
    old = sqlite3.connect(tmp_path / "v1.db", autocommit=True)
    for statement in db._statements(db.MIGRATIONS[0]):
        old.execute(statement)
    old.execute("INSERT INTO pages(route_pattern) VALUES ('/kept')")
    assert old.execute("PRAGMA user_version").fetchone()[0] == 1 and not V2_INDEXES & _indexes(old)
    old.close()
    c = db.connect(tmp_path / "v1.db")
    assert c.execute("PRAGMA user_version").fetchone()[0] == 2 and _indexes(c) >= V2_INDEXES
    assert db.schema_drift(c) == ([], []) and c.execute("SELECT 1 FROM pages WHERE route_pattern = '/kept'").fetchone()
    plan = " ".join(str(r[3]) for r in c.execute("EXPLAIN QUERY PLAN SELECT * FROM page_nodes WHERE node_id = 1"))
    assert "page_nodes_node" in plan


def test_write_rolls_back_on_error(conn: sqlite3.Connection) -> None:
    with pytest.raises(ZeroDivisionError), db.write(conn):
        conn.execute("INSERT INTO meta VALUES ('k', 'v')")
        _ = 1 / 0
    assert conn.execute("SELECT count(*) FROM meta").fetchone()[0] == 0
    assert not conn.in_transaction


def test_write_commits_on_success_and_rolls_back_on_base_exceptions(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        conn.execute("INSERT INTO meta VALUES ('kept', 'v')")
    with pytest.raises(KeyboardInterrupt), db.write(conn):
        conn.execute("INSERT INTO meta VALUES ('dropped', 'v')")
        raise KeyboardInterrupt
    assert [r[0] for r in conn.execute("SELECT key FROM meta WHERE key IN ('kept', 'dropped')")] == ["kept"]
    assert not conn.in_transaction


def _run(
    conn: sqlite3.Connection, run_id: str = "run_1", status: str = "CREATED", closed_ms: int | None = None
) -> None:
    conn.execute(
        "INSERT INTO runs(run_id, mode, ticket_key, persona, status, created_ms, updated_ms, closed_ms)"
        " VALUES (?, 'VERIFY', 'DEMO-1', 'admin', ?, 1, 1, ?)",
        (run_id, status, closed_ms),
    )


def test_events_append_only_and_inside_a_transaction(conn: sqlite3.Connection) -> None:
    with pytest.raises(RuntimeError):
        events.append(conn, "run_1", "daemon", "run.transition")
    with db.write(conn):
        _run(conn)
        seq = events.append(conn, "run_1", "daemon", "run.transition", {"to": "CREATED", "cas": []}, trace_id="t")
    got = events.for_run(conn, "run_1")
    assert [e.seq for e in got] == [seq] and got[0].payload == {"to": "CREATED", "cas": []}
    for sql in ("UPDATE run_events SET actor = 'x'", "DELETE FROM run_events"):
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(sql)


def test_token_totals(conn: sqlite3.Connection) -> None:
    events.record_tokens(conn, TokenKind.BRIEF, 500, run_id="r", ts_ms=10)
    events.record_tokens(conn, TokenKind.BRIEF, 300, run_id="r", ts_ms=20)
    events.record_tokens(conn, TokenKind.PREPASS_SAVED, 9000, run_id="q", ts_ms=20)
    totals = {t.kind: (t.entries, t.est_tokens) for t in events.token_totals(conn)}
    assert totals == {TokenKind.BRIEF: (2, 800), TokenKind.PREPASS_SAVED: (1, 9000)}
    assert [t.kind for t in events.token_totals(conn, run_id="q")] == [TokenKind.PREPASS_SAVED]
    assert events.token_totals(conn, since_ms=15, run_id="r")[0].est_tokens == 300


def test_pages_and_sections(conn: sqlite3.Connection) -> None:
    route = section_route("/items/:id/settings", "/loans/limits/")
    assert route == "/items/:id/settings#loans/limits"
    pid = ensure_page(conn, route)
    assert ensure_page(conn, route) == pid
    row = conn.execute("SELECT host_route, section_path FROM pages WHERE page_id = ?", (pid,)).fetchone()
    assert tuple(row) == ("/items/:id/settings", "loans/limits")


# ---------------------------------------------------------------- bugs and search

OBS = [
    BugObservation(
        route_pattern="/items/1/limits",
        title="Saving loan limits fails",
        symptom="TypeError: Cannot read properties of undefined (reading 'limits') at saveLimits",
        severity=Severity.HIGH,
        http_status=None,
        error_class="TypeError",
        top_frame="at saveLimits (/a.js:1:2)",
        endpoint="POST /graphql SaveLimits",
    ),
    BugObservation(
        route_pattern="/dashboard",
        title="Badge shows NaN",
        symptom="Overdue badge renders NaN after branch switch",
        severity=Severity.MEDIUM,
    ),
    BugObservation(
        route_pattern="/members",
        title="Readonly user can delete members",
        symptom="DELETE /api/members/9 returns 200 for the readonly persona",
        severity=Severity.CRITICAL,
        http_status=200,
        endpoint="DELETE /api/members/:id",
    ),
]


@pytest.fixture
def bug_ids(conn: sqlite3.Connection) -> list[str]:
    with db.write(conn):
        return [bugs.insert_bug(conn, o) for o in OBS]


def test_tier1_exact_fingerprint(conn: sqlite3.Connection, bug_ids: list[str]) -> None:
    fp = conn.execute("SELECT fingerprint FROM bugs WHERE bug_id = ?", (bug_ids[0],)).fetchone()[0]
    hits = bugs.search(conn, "anything", fingerprint=fp)
    assert hits[0].bug_id == bug_ids[0] and hits[0].tier == 1
    assert bugs.find_by_fingerprint(conn, fp) == bug_ids[0]


def test_tier2_stemmed_and_substring_matches(conn: sqlite3.Connection, bug_ids: list[str]) -> None:
    assert bugs.search(conn, "saved limit", rerank=False)[0].bug_id == bug_ids[0]  # porter stems
    assert bugs.search(conn, "api/members", rerank=False)[0].bug_id == bug_ids[2]  # trigram substring
    assert bugs.search(conn, "veLimi", rerank=False)[0].bug_id == bug_ids[0]  # fragment of a frame
    assert bugs.search(conn, "zzzz qqqq") == []


def test_tier3_rerank_ranks_a_paraphrase_first(conn: sqlite3.Connection, bug_ids: list[str]) -> None:
    hits = bugs.search(conn, "the overdue badge displays NaN once the branch is switched")
    assert hits[0].bug_id == bug_ids[1] and hits[0].tier == 3
    assert hits == sorted(hits, key=lambda h: h.score, reverse=True)


def test_search_text_with_a_nul_byte_still_searches(conn: sqlite3.Connection, bug_ids: list[str]) -> None:
    assert bugs.search(conn, "veLimi\x00 api/members\x00x", rerank=False)  # FTS5 cannot parse a NUL in a phrase


def test_search_follows_updates(conn: sqlite3.Connection, bug_ids: list[str]) -> None:
    conn.execute("UPDATE bugs SET title = 'Limits cannot be stored', symptom = 'x' WHERE bug_id = ?", (bug_ids[0],))
    assert all(h.bug_id != bug_ids[0] for h in bugs.search(conn, "saving", rerank=False))
    assert bugs.search(conn, "stored", rerank=False)[0].bug_id == bug_ids[0]


def test_sightings_are_recorded_once(conn: sqlite3.Connection, bug_ids: list[str]) -> None:
    with db.write(conn):
        _run(conn)
        assert bugs.add_sighting(conn, bug_ids[0], "run_1", build="b2", ts_ms=5_000_000_000_000)
        assert not bugs.add_sighting(conn, bug_ids[0], "run_1", build="b3")
        bugs.rebind_fingerprint(conn, bug_ids[0], "f" * 64)
    row = conn.execute("SELECT last_build, last_seen_ms FROM bugs WHERE bug_id = ?", (bug_ids[0],)).fetchone()
    assert tuple(row) == ("b2", 5_000_000_000_000)
    assert bugs.find_by_fingerprint(conn, "f" * 64) == bug_ids[0]


def test_search_latency(conn: sqlite3.Connection) -> None:
    """Spec budget: three tiers in 1.5 ms in-process. The best of 100 runs is compared, so other tests running
    in parallel on the same cores do not make it flaky (best of 30 still missed by 10 % on a slower laptop)."""
    with db.write(conn):
        for i in range(300):
            o = OBS[i % 3]
            bugs.insert_bug(
                conn,
                BugObservation(
                    route_pattern=f"/p{i}",
                    title=f"{o.title} {i}",
                    symptom=o.symptom,
                    severity=o.severity,
                    top_frame=f"at f{i} (/x.js:1:1)",
                ),
            )
    bugs.search(conn, "badge shows NaN")
    runs = []
    tracer = sys.gettrace()  # CI runs under --cov: its tracer, not the search, dominates a sub-millisecond call
    sys.settrace(None)
    try:
        for _ in range(100):
            t = time.perf_counter()
            bugs.search(conn, "the overdue badge displays NaN", fingerprint="0" * 64)
            runs.append(time.perf_counter() - t)
    finally:
        sys.settrace(tracer)
    assert min(runs) < 0.0015


# ---------------------------------------------------------------- CAS


def test_cas_round_trip_and_dedupe(tmp_path: Path) -> None:
    cas = CAS(tmp_path / "cas")
    h = cas.put(b"evidence" * 100)
    assert cas.put(b"evidence" * 100) == h and cas.get(h) == b"evidence" * 100
    assert cas.path(h).parent.name == h[:2]
    with pytest.raises(ValueError):
        cas.path("../../etc/passwd")
    cas.path(h).write_bytes(zstandard.ZstdCompressor().compress(b"tampered"))
    with pytest.raises(ValueError, match="corrupt"):
        cas.get(h)


def test_cas_gc_handles_missing_root(conn: sqlite3.Connection, tmp_path: Path) -> None:
    r = CAS(tmp_path / "missing").gc(conn, retention_days=14)
    assert (r.kept, r.removed, r.bytes_freed) == (0, 0, 0)


def test_put_of_existing_bytes_refreshes_the_gc_grace(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cas = CAS(tmp_path / "cas")
    h = cas.put(b"seen before")
    os.utime(cas.path(h), ns=(0, 0))
    assert cas.put(b"seen before") == h  # a new run stores the same bytes; its event row is not committed yet
    cas.gc(conn, retention_days=14)
    assert cas.path(h).exists()


def test_cas_gc(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cas = CAS(tmp_path / "cas")
    day = 86_400_000
    now = 100 * day
    blobs = {
        k: cas.put(k.encode()) for k in ("sighting", "open_run", "old_run", "recent_run", "orphan", "young_orphan")
    }
    for k, h in blobs.items():
        if k != "young_orphan":
            os.utime(cas.path(h), ns=(0, 0))
    os.utime(cas.path(blobs["young_orphan"]), ns=(now * 1_000_000,) * 2)
    with db.write(conn):
        _run(conn, "open", "EXPLORING")
        _run(conn, "old", "REPORTED", closed_ms=now - 30 * day)
        _run(conn, "recent", "REPORTED", closed_ms=now - 2 * day)
        events.append(conn, "open", "daemon", "x", {"cas": [blobs["open_run"]]})
        events.append(conn, "old", "daemon", "x", {"cas": [blobs["old_run"]]})
        events.append(conn, "recent", "daemon", "x", {"cas": [blobs["recent_run"]]})
        bug = bugs.insert_bug(conn, OBS[1])
        conn.execute("UPDATE bugs SET status = 'INVALID' WHERE bug_id = ?", (bug,))
        bugs.add_sighting(conn, bug, "old", evidence_cas=blobs["sighting"])
    result = cas.gc(conn, retention_days=14, now=now)
    alive = {k for k, h in blobs.items() if cas.path(h).exists()}
    assert alive == {"sighting", "open_run", "recent_run", "young_orphan"}
    assert (result.removed, result.kept) == (2, 4)


def test_gc_keeps_runs_holding_a_live_bug(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cas = CAS(tmp_path / "cas")
    h = cas.put(b"screenshot")
    os.utime(cas.path(h), ns=(0, 0))
    with db.write(conn):
        _run(conn, "old", "REPORTED", closed_ms=1)
        events.append(conn, "old", "daemon", "x", {"cas": [h]})
        bugs.add_sighting(conn, bugs.insert_bug(conn, OBS[0]), "old")
    cas.gc(conn, retention_days=1, now=10**12)
    assert cas.path(h).exists()


# ---------------------------------------------------------------- navigation and fixtures


def test_locators_and_heals(conn: sqlite3.Connection) -> None:
    pid = ensure_page(conn, "/items/:id")
    loc = Locator(page_id=pid, intent="save button", test_id="save", aria_role="button", aria_name="Save")
    navigation.save_locator(conn, loc, "b1")
    assert navigation.get_locator(conn, pid, "save button") == loc
    healed = Locator(page_id=pid, intent="save button", test_id="save-v2", aria_role="button", aria_name="Save")
    navigation.record_heal(conn, healed, "b2", a11y_regressed=True)
    navigation.record_heal(conn, healed, "b2", a11y_regressed=False)
    navigation.record_hit(conn, pid, "save button")
    row = conn.execute(
        "SELECT heal_count, a11y_regressed, hit_count, test_id, confirmed_build FROM locator_cache"
    ).fetchone()
    assert tuple(row) == (2, 1, 1, "save-v2", "b2")
    assert navigation.get_locator(conn, pid, "missing") is None


def test_macros_prefer_verified_and_reliable(conn: sqlite3.Connection) -> None:
    pid = ensure_page(conn, "/items/:id/edit")
    steps = (MacroStep(op=MacroOp.GOTO, target="/items/1"), MacroStep(op=MacroOp.CLICK, target="edit button"))
    navigation.save_macro(conn, NavMacro(name="a", target_page_id=pid, steps=steps))
    navigation.save_macro(conn, NavMacro(name="b", target_page_id=pid, steps=steps[:1]))
    assert navigation.macro_for_page(conn, pid, verified_only=True) is None
    navigation.record_replay(conn, "b", True, "b1")
    got = navigation.macro_for_page(conn, pid)
    assert got is not None and got.name == "b" and got.steps == steps[:1]
    navigation.record_replay(conn, "b", False, "b2")
    assert navigation.macro_for_page(conn, pid, verified_only=True) is None
    navigation.save_macro(conn, NavMacro(name="b", target_page_id=pid, steps=steps, writes=True))
    assert conn.execute("SELECT writes, verified_build FROM nav_macros WHERE name='b'").fetchone()[:] == (1, None)


def test_fixtures_tear_down_newest_first(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        _run(conn)
    ids = [
        fixtures.register(
            conn,
            Fixture(run_id="run_1", kind="item", remote_id=str(i), teardown_op="DeleteItem", teardown_args={"id": i}),
        )
        for i in range(3)
    ]
    assert [f.fixture_id for f in fixtures.live(conn, "run_1")] == ids[::-1]
    fixtures.mark(conn, ids[2], FixtureStatus.TORN_DOWN)
    fixtures.mark(conn, ids[1], FixtureStatus.ORPHANED)
    assert [f.remote_id for f in fixtures.live(conn, "run_1")] == ["0"]
    with pytest.raises(ValueError):
        fixtures.mark(conn, ids[0], FixtureStatus.LIVE)


# ---------------------------------------------------------------- approval tokens

SHA = "a" * 64


def test_token_lifecycle(tmp_path: Path) -> None:
    d = tmp_path / "approvals"
    t = approvals.mint(d, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    assert oct(d.stat().st_mode & 0o777) == "0o700"
    assert oct((d / f"{t.token_id}.json").stat().st_mode & 0o777) == "0o600"
    assert approvals.check(d, t.token_id, "draft_1", DraftAction.COMMENT, "DEMO-7") == t
    with pytest.raises(approvals.ApprovalError, match="different"):
        approvals.check(d, t.token_id, "draft_1", DraftAction.CREATE_BUG, "DEMO-7")
    with pytest.raises(approvals.ApprovalError, match="changed"):
        approvals.consume(d, t.token_id, "draft_1", DraftAction.COMMENT, "DEMO-7", "b" * 64)
    approvals.consume(d, t.token_id, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    with pytest.raises(approvals.ApprovalError, match=r"already used|no such"):
        approvals.consume(d, t.token_id, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    with pytest.raises(approvals.ApprovalError, match="malformed"):
        approvals.check(d, "../x", "draft_1", DraftAction.COMMENT, "DEMO-7")


def test_token_refused_when_loosened_or_expired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = tmp_path / "approvals"
    t = approvals.mint(d, "draft_1", DraftAction.CREATE_BUG, "DEMO", SHA)
    os.chmod(d / f"{t.token_id}.json", 0o644)
    with pytest.raises(approvals.ApprovalError, match="private"):
        approvals.check(d, t.token_id, "draft_1", DraftAction.CREATE_BUG, "DEMO")
    os.chmod(d / f"{t.token_id}.json", 0o600)
    link_id = "e" * 32
    os.symlink(d / f"{t.token_id}.json", d / f"{link_id}.json")
    with pytest.raises(approvals.ApprovalError, match="private"):
        approvals.check(d, link_id, "draft_1", DraftAction.CREATE_BUG, "DEMO")
    (d / f"{link_id}.json").unlink()
    monkeypatch.setattr(approvals, "now_ms", lambda: t.expires_ms)
    with pytest.raises(approvals.ApprovalError, match="expired"):
        approvals.check(d, t.token_id, "draft_1", DraftAction.CREATE_BUG, "DEMO")
    (d / ("f" * 32 + ".json")).write_text("junk")
    assert approvals.sweep(d) == 2 and not list(d.iterdir())


def test_racing_publishers_consume_a_token_once(tmp_path: Path) -> None:
    d = tmp_path / "approvals"
    for _ in range(20):
        t = approvals.mint(d, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
        barrier = threading.Barrier(8)
        wins: list[int] = []

        def publish(barrier: threading.Barrier = barrier, token_id: str = t.token_id, wins: list[int] = wins) -> None:
            barrier.wait()
            try:
                approvals.consume(d, token_id, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
                wins.append(1)
            except approvals.ApprovalError:
                pass

        threads = [threading.Thread(target=publish) for _ in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join()
        assert len(wins) == 1


def test_sweep_removes_a_named_token(tmp_path: Path) -> None:
    d = tmp_path / "approvals"
    t = approvals.mint(d, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    assert approvals.sweep(d, t.token_id) == 1
    assert approvals.sweep(tmp_path / "missing") == 0


def test_token_is_bound_to_its_draft(tmp_path: Path) -> None:
    d = tmp_path / "approvals"
    t = approvals.mint(d, "draft_A", DraftAction.COMMENT, "DEMO-7", SHA)
    with pytest.raises(approvals.ApprovalError, match="different"):
        approvals.check(d, t.token_id, "draft_B", DraftAction.COMMENT, "DEMO-7")
    with pytest.raises(approvals.ApprovalError, match="different"):
        approvals.consume(d, t.token_id, "draft_B", DraftAction.COMMENT, "DEMO-7", SHA)
    assert approvals.consume(d, t.token_id, "draft_A", DraftAction.COMMENT, "DEMO-7", SHA) == t


def test_mint_tightens_an_existing_directory(tmp_path: Path) -> None:
    d = tmp_path / "approvals"
    d.mkdir()
    os.chmod(d, 0o740)  # created earlier with a looser mode
    approvals.mint(d, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    assert oct(d.stat().st_mode & 0o777) == "0o700"


def test_sweep_during_mint_never_sees_a_half_written_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = tmp_path / "approvals"
    real_fdopen = os.fdopen

    def sweep_then_open(fd: int, mode: str) -> object:
        approvals.sweep(d)  # a sweep running while mint writes the token
        return real_fdopen(fd, mode)

    monkeypatch.setattr(os, "fdopen", sweep_then_open)
    t = approvals.mint(d, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    monkeypatch.undo()
    assert approvals.check(d, t.token_id, "draft_1", DraftAction.COMMENT, "DEMO-7") == t


def test_a_malformed_token_file_is_an_approval_error(tmp_path: Path) -> None:
    d = tmp_path / "approvals"
    t = approvals.mint(d, "draft_1", DraftAction.COMMENT, "DEMO-7", SHA)
    (d / f"{t.token_id}.json").write_bytes(b'{"token_id": 1}')
    with pytest.raises(approvals.ApprovalError, match="malformed"):
        approvals.check(d, t.token_id, "draft_1", DraftAction.COMMENT, "DEMO-7")
    (d / f"{t.token_id}.json").write_bytes(b"not json")
    with pytest.raises(approvals.ApprovalError, match="malformed"):
        approvals.check(d, t.token_id, "draft_1", DraftAction.COMMENT, "DEMO-7")


def test_connect_closes_the_connection_when_opening_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[sqlite3.Connection] = []
    real = sqlite3.connect

    def tracked(path: Path, **kw: Any) -> sqlite3.Connection:
        conn: sqlite3.Connection = real(path, **kw)
        opened.append(conn)
        return conn

    def newer(conn: sqlite3.Connection) -> int:
        raise RuntimeError("store schema v99 is newer than this argus")

    monkeypatch.setattr(sqlite3, "connect", tracked)
    monkeypatch.setattr(db, "migrate", newer)
    with pytest.raises(RuntimeError, match="newer"):
        db.connect(tmp_path / "argus.db")
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        opened[0].execute("SELECT 1")
