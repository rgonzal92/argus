import sqlite3
import tempfile
from pathlib import Path

import pytest

import test_env_seed as seedtest
import test_fsm as m
import test_jira as jt
import test_leases as leased
import test_prepass as pre
import test_triage as t
from argus.codemap import impact
from argus.core import observability as logs
from argus.core.enums import BugStatus, PageReason, SignalKind, TokenKind
from argus.core.jsondoc import SeedError
from argus.core.models import Fixture
from argus.engine import build_change, feedback, fsm, leases, obligations, prepass, summary, sweeps, triage
from argus.integrations import env_seed, jira
from argus.store import bugs, coverage, db, drafts, events, navigation, run_pages, signals
from argus.views import run as view


def test_windows() -> None:
    h = 3600000
    calls, left = logs.sweep("svc", ["a"], [("fx", h, 7 * h), ("trace", h + 300000, h + 300000)], 10 * h)
    assert "trace" in calls[0].logql
    assert left == ["fx"]


@pytest.mark.parametrize("raw", [b'[{"isError":true,"content":[]}]', b'[{"values":[["bad"]]}]', b'[{"type":"text"}]'])
def test_errors(raw: bytes) -> None:
    with pytest.raises(ValueError):
        sweeps.parse_loki_results(raw)


def test_build(conn: sqlite3.Connection) -> None:
    r = m._run_at(conn, m.S.EXPLORING)
    conn.execute("UPDATE runs SET build='a'")
    with db.write(conn):
        for b in "bba":
            build_change.seen(conn, r, b, 1)
    assert [e.payload["to"] for e in events.of_type(conn, build_change.CHANGED, run_id=r)] == ["b", "a"]
    fsm.abort(conn, r, "done", "human")
    with db.write(conn):
        build_change.seen(conn, r, "c", 2)
    assert len(events.of_type(conn, build_change.CHANGED, run_id=r)) == 2


def test_requeue(conn: sqlite3.Connection) -> None:
    r = m._run_at(conn, m.S.AWAITING_CLOSE_DECISION)
    m._ob(conn, r, page_id=m._page(conn, r, "/a", m.Q.BLOCKED))
    m._ob(conn, r, kind=m.K.BACKEND_SWEEP, ref="backend", status=m.OB.VERIFIED)
    fsm.requeue(conn, r)
    assert coverage.for_run(conn, r, kind=m.K.BACKEND_SWEEP)[0].status == m.OB.OPEN
    with pytest.raises(ValueError):
        sweeps.open_run(conn, r)


def test_close(conn: sqlite3.Connection) -> None:
    r, _ = m._swept_at_the_close_gate(conn, True)
    with pytest.raises(fsm.GuardRefused):
        fsm.close(conn, r, "human")


def test_commit(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError), db.write(conn):
        conn.execute("PRAGMA defer_foreign_keys=ON")
        conn.execute("INSERT INTO page_nodes VALUES(123,456)")
    assert not conn.in_transaction


def test_repeat(conn: sqlite3.Connection) -> None:
    r = t._run(conn).run_id
    bug = t._observe(conn, r)
    triage.record_reverify(conn, r, bug, None)
    t._observe(conn, r, trace_id=t.TRACE_A)
    assert bugs.run_sightings(conn, r)[0].trace_id == t.TRACE_A
    assert fsm._unchecked(conn, m._run(conn, r)) == [bug]
    with db.write(conn):
        bugs.set_status(conn, bug, BugStatus.CONFIRMED)
        first = triage.stage(conn, bug, project_key="D")
        assert triage.stage(conn, bug, project_key="D") == first
        assert len(drafts.staged(conn)) == 1


def test_report_twice(conn: sqlite3.Connection) -> None:
    r = m._run_at(conn, m.S.CLOSED)
    _, d = summary.report(conn, r, "human")
    assert d and summary.report(conn, r, "human")[1] == d
    assert len(drafts.staged(conn)) == 1


def test_concurrent_signals(conn: sqlite3.Connection) -> None:
    a, b = (m._run_at(conn, m.S.EXPLORING) for _ in range(2))
    p = m._page(conn, a, "/dash", m.Q.DONE)
    for r in (a, b, a, b):
        signals.record_signal(conn, p, SignalKind.BAD_TEXT, "x", run_id=r)
    assert signals.active(conn, p)[0].seen_runs == 2


def test_page_totals(conn: sqlite3.Connection) -> None:
    r = m._run_at(conn, m.S.EXPLORING)
    p = m._page(conn, r, "/dash", m.Q.DONE)
    run_pages.add(conn, r, p, PageReason.TICKET, 0, step=m.AC1)
    conn.execute("UPDATE run_pages SET attempts=1,status='BLOCKED'")
    events.record_tokens(conn, TokenKind.BRIEF, 100, run_id=r, page_id=p)
    assert events.explorer_page_costs(conn) == [100]
    assert "two attempts" not in feedback.render(feedback.analyze(conn, 0))


def test_old_build(conn: sqlite3.Connection) -> None:
    r, p = pre._run(conn, {"/dash": 1.0}, build="b")
    assert not prepass.record(conn, r, p["/dash"], pre.CLEAN, facts=pre.FACTS, build="a")


@pytest.mark.asyncio
async def test_seed(conn: sqlite3.Connection) -> None:
    recipe = seedtest._create_recipe()
    net = seedtest._FakeNet(body=b'{"data":{"createItem":{"id":"42"}}}')

    async def make(r: str) -> Fixture:
        return await env_seed.seed(conn, seedtest._lease(net), recipe, base_url="https://example.org", run_id=r)

    with pytest.raises(SeedError):
        await make("missing")
    assert not net.sent
    fx = await make(seedtest._new_run(conn, "run_seed"))
    assert "persona" not in fx.teardown_args


def test_temp(conn: sqlite3.Connection, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d, directory, token = jt._staged(conn, tmp_path)

    def fail(**_kwargs: str) -> None:
        raise OSError("full")

    monkeypatch.setattr(tempfile, "mkstemp", fail)
    with pytest.raises(jira.JiraError, match="full"):
        jira.publish(conn, directory, d.draft_id, token)
    assert (directory / f"{token}.json").exists() and drafts.claim(conn, d.draft_id)


def test_restage(conn: sqlite3.Connection) -> None:
    r = m._run_at(conn, m.S.CLOSED)
    _, d = summary.report(conn, r, "human")
    assert d
    drafts.mark_failed(conn, d.draft_id, uncertain=True)
    with pytest.raises(ValueError):
        summary.report(conn, r, "human", restage=True)
    _, new = summary.report(conn, r, "human", restage=True, checked=True)
    assert new and new.draft_id != d.draft_id and new.payload == d.payload


def test_archived(conn: sqlite3.Connection) -> None:
    r = m._run_at(conn, m.S.EXPLORING)
    m._ob(conn, r, status=m.OB.VERIFIED)
    coverage.delete_dropped(conn, r, m.K.ACCEPTANCE_CRITERION, keep=[])
    obligations.build_changed(conn, r, now=500)
    assert coverage.for_run(conn, r)[0].status == m.OB.VERIFIED


def test_missing_repo(tmp_path: Path) -> None:
    with pytest.raises(OSError):
        impact.files_for_ticket(tmp_path / "gone", "DEMO-1")


def test_risk(conn: sqlite3.Connection) -> None:
    r = m._run_at(conn, m.S.AWAITING_CLOSE_DECISION)
    p = m._page(conn, r, "/dash", m.Q.DONE)
    navigation.record_usage(conn, r, p, healed=True)
    fsm.close(conn, r, "human")
    assert conn.execute("SELECT heal_ewma FROM pages WHERE page_id=?", (p,)).fetchone()[0] == pytest.approx(0.3)


def test_migration_from_nine(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    c = sqlite3.connect(path)
    for sql in db.MIGRATIONS[:9]:
        c.executescript(sql)
    c.execute("PRAGMA user_version=9")
    c.execute("INSERT INTO pages(route_pattern) VALUES('/sample')")
    c.execute("INSERT INTO nav_macros(name,target_page_id,steps,created_ms) VALUES ('old',1,'[]',1)")
    c.commit()
    c.close()
    upgraded = db.connect(path)
    try:
        macro = navigation.macro_by_name(upgraded, "old")
        assert macro and macro.assert_text is None
        assert not upgraded.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        upgraded.close()


def test_uncertain_bug_retry(conn: sqlite3.Connection) -> None:
    r = t._run(conn).run_id
    bug = t._observe(conn, r)
    with db.write(conn):
        bugs.set_status(conn, bug, BugStatus.CONFIRMED)
        d = triage.stage(conn, bug, project_key="DEMO")
        drafts.mark_failed(conn, d, uncertain=True)
        with pytest.raises(ValueError, match="Jira"):
            triage.stage(conn, bug, project_key="DEMO")
        assert triage.stage(conn, bug, project_key="DEMO", checked=True) != d


def test_recent_events(conn: sqlite3.Connection) -> None:
    r = m._run_at(conn, m.S.EXPLORING)
    with db.write(conn):
        for i in range(10):
            events.append(conn, r, "test", str(i), {})
    assert events.recent(conn, r, 2) == events.for_run(conn, r)[-2:]


def test_duplicate_warning_is_printed_once(conn: sqlite3.Connection) -> None:
    r = m._run_at(conn, m.S.EXPLORING)
    p = m._page(conn, r, "/dash", m.Q.DONE)
    run_pages.add(conn, r, p, PageReason.TICKET, 0, step=m.AC1)
    signals.record_signal(conn, p, SignalKind.BAD_TEXT, "unique-warning", run_id=r)
    assert view.report_md(summary.report_data(conn, m._run(conn, r).run_id)).count("unique-warning") == 1


def test_expiry_during_ownership_lookup(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    run, _ = leased._run(conn, {"/dashboard": 1.0})
    claim = leased._claim(conn, run, 1000)
    times = iter([1001, 999999])
    monkeypatch.setattr(leases, "now_ms", lambda: next(times))
    with pytest.raises(leases.StaleLease):
        leases.record_page(
            conn, claim.lease_id, outcome="done", resolutions={}, finding=leases.Finding(t.OBS), facts=t.NOT_OWN
        )


def test_route_learning_from_full_url(conn: sqlite3.Connection) -> None:
    route = "/orders/:id"
    run, ids, ac, lease = leased._verify(conn, {route: 1.0})
    leased._did(conn, run, lease, ids[route], op="select", frame="/orders", value="123")
    leased._did(conn, run, lease, ids[route], frame="/orders/123")
    leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions={ac: (m.OB.VERIFIED, None, None)},
        checked="order",
        assertions={leased.AC1: "Saved"},
        data={leased.AC1: ("https://example.org/orders/123", "/orders | 123")},
        now=1001,
    )
    assert conn.execute("SELECT path FROM route_values WHERE source='discovered'").fetchone()[0] == "/orders/123"
