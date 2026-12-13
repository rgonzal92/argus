"""Phase 4 store additions: runs, the run-page queue, coverage obligations, decisions, and the reads the engine
needs from bugs, navigation, signals and the ledgers."""

import sqlite3

import pytest

from argus.core import allowlists
from argus.core.enums import (
    BudgetMode,
    BugStatus,
    FixtureStatus,
    MacroOp,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PageReason,
    PrepassResult,
    QAStatus,
    ResolvedBy,
    RunMode,
    RunStatus,
    Severity,
    TokenKind,
)
from argus.core.models import ApiCall, BugObservation, Fixture, Locator, MacroStep, NavMacro, RunRecord
from argus.store import bugs, coverage, db, decisions, events, fixtures, navigation, pages, run_pages, runs, signals
from argus.store.pages import ensure_page

AC1, AC2 = (f"AC-{n}" for n in (1, 2))


def _verify(
    conn: sqlite3.Connection,
    ts_ms: int = 100,
    *,
    tenant: str | None = None,
    budget: BudgetMode = BudgetMode.STANDARD,
    review: bool = False,
) -> RunRecord:
    return runs.create(
        conn,
        mode=RunMode.VERIFY,
        ticket_key="DEMO-7",
        tenant=tenant,
        budget=budget,
        review=review,
        ts_ms=ts_ms,
    )


# ---------------------------------------------------------------- runs


def test_create_and_get_a_run(conn: sqlite3.Connection) -> None:
    run = _verify(conn, tenant="t1", budget=BudgetMode.LEAN, review=True)
    assert run.run_id.startswith("run_")
    assert (run.mode, run.status, run.budget, run.review) == (RunMode.VERIFY, RunStatus.CREATED, BudgetMode.LEAN, True)
    assert (run.created_ms, run.updated_ms, run.tenant, run.qa_status) == (100, 100, "t1", None)
    assert runs.get(conn, run.run_id) == run
    assert runs.get(conn, "run_missing") is None


def test_mode_and_ticket_key_must_agree(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="VERIFY"):
        runs.create(
            conn,
            mode=RunMode.VERIFY,
        )
    with pytest.raises(ValueError, match="EXPLORE"):
        runs.create(conn, mode=RunMode.EXPLORE, ticket_key="DEMO-7")
    explore = runs.create(
        conn,
        mode=RunMode.EXPLORE,
    )
    assert explore.ticket_key is None and explore.mode is RunMode.EXPLORE


def test_set_status_is_guarded_by_the_current_status(conn: sqlite3.Connection) -> None:
    run = _verify(conn)
    assert runs.set_status(conn, run.run_id, RunStatus.CREATED, RunStatus.HYDRATED, ts_ms=200)
    assert not runs.set_status(conn, run.run_id, RunStatus.CREATED, RunStatus.HYDRATED, ts_ms=300)
    got = runs.get(conn, run.run_id)
    assert got and (got.status, got.updated_ms, got.closed_ms) == (RunStatus.HYDRATED, 200, None)
    assert not runs.set_status(conn, "run_missing", RunStatus.CREATED, RunStatus.HYDRATED)


@pytest.mark.parametrize("terminal", [RunStatus.CLOSED, RunStatus.ABORTED])
def test_closing_or_aborting_stamps_closed_ms_once(conn: sqlite3.Connection, terminal: RunStatus) -> None:
    run = _verify(conn)
    conn.execute("UPDATE runs SET status = 'AWAITING_CLOSE_DECISION' WHERE run_id = ?", (run.run_id,))
    assert runs.set_status(conn, run.run_id, RunStatus.AWAITING_CLOSE_DECISION, terminal, ts_ms=500)
    got = runs.get(conn, run.run_id)
    assert got and got.closed_ms == 500
    if terminal is RunStatus.CLOSED:
        assert runs.set_status(conn, run.run_id, RunStatus.CLOSED, RunStatus.REPORTED, ts_ms=900)
        got = runs.get(conn, run.run_id)
        assert got and (got.closed_ms, got.updated_ms) == (500, 900)


def test_set_fields_updates_allowlisted_columns_only(conn: sqlite3.Connection) -> None:
    run = _verify(conn)
    fields: dict[str, str | int | None] = {"build": "b1", "ticket_hash": "h", "qa_status": QAStatus.PASSED}
    assert runs.set_fields(conn, run.run_id, fields, ts_ms=700)
    got = runs.get(conn, run.run_id)
    assert got and (got.build, got.ticket_hash, got.qa_status, got.updated_ms) == ("b1", "h", QAStatus.PASSED, 700)
    assert runs.set_fields(conn, run.run_id, {"build": None, "prepass_started_ms": 650})
    got = runs.get(conn, run.run_id)
    assert got and (got.build, got.prepass_started_ms) == (None, 650)
    for bad in ({"status": "CLOSED"}, {"run_id": "x"}, {"build = 'x', status": "CLOSED"}, {}):
        with pytest.raises(ValueError):
            runs.set_fields(conn, run.run_id, bad)
    assert not runs.set_fields(conn, "run_missing", {"build": "b1"})


def test_open_runs_excludes_terminal_ones(conn: sqlite3.Connection) -> None:
    a, b, c = _verify(conn, ts_ms=1), _verify(conn, ts_ms=2), _verify(conn, ts_ms=3)
    conn.execute("UPDATE runs SET status = 'REPORTED' WHERE run_id = ?", (a.run_id,))
    conn.execute("UPDATE runs SET status = 'ABORTED' WHERE run_id = ?", (c.run_id,))
    assert [r.run_id for r in runs.open_runs(conn)] == [b.run_id]


# ---------------------------------------------------------------- run pages: the claim-lease queue


@pytest.fixture
def run_id(conn: sqlite3.Connection) -> str:
    return _verify(conn).run_id


def _pages(conn: sqlite3.Connection, *routes: str) -> list[int]:
    return [ensure_page(conn, r) for r in routes]


def test_add_keeps_the_higher_priority_and_its_reason(conn: sqlite3.Connection, run_id: str) -> None:
    (p,) = _pages(conn, "/dashboard")
    run_pages.add(conn, run_id, p, PageReason.IMPACT, 0.5)
    run_pages.add(conn, run_id, p, PageReason.TICKET, 1.5)
    run_pages.add(conn, run_id, p, PageReason.ANOMALY, 0.1)
    (row,) = run_pages.for_run(conn, run_id)
    assert (row.page_id, row.route, row.reason, row.priority) == (p, "/dashboard", PageReason.TICKET, 1.5)
    assert (row.status, row.prepass, row.attempts, row.lease_id) == (PageQueueStatus.QUEUED, None, 0, None)


def test_for_run_orders_by_priority_and_filters_by_status(conn: sqlite3.Connection, run_id: str) -> None:
    a, b, c = _pages(conn, "/a", "/b", "/c")
    for page, prio in ((a, 0.2), (b, 0.9), (c, 0.5)):
        run_pages.add(conn, run_id, page, PageReason.IMPACT, prio)
    assert [r.page_id for r in run_pages.for_run(conn, run_id)] == [b, c, a]
    assert run_pages.set_status_many(conn, run_id, {a: PageQueueStatus.CLEARED, c: PageQueueStatus.CLEARED}) == 2
    assert [r.page_id for r in run_pages.for_run(conn, run_id, status=PageQueueStatus.CLEARED)] == [c, a]
    assert run_pages.for_run(conn, "run_other") == []


def test_prepass_results_set_and_reset(conn: sqlite3.Connection, run_id: str) -> None:
    a, b = _pages(conn, "/a", "/b")
    for page in (a, b):
        run_pages.add(conn, run_id, page, PageReason.IMPACT, 1.0)
    assert run_pages.set_prepass(conn, run_id, a, PrepassResult.ANOMALY)
    assert not run_pages.set_prepass(conn, run_id, 999, PrepassResult.CLEAN)
    run_pages.set_status_many(conn, run_id, {b: PageQueueStatus.CLEARED})
    assert {r.page_id: r.prepass for r in run_pages.for_run(conn, run_id)} == {a: PrepassResult.ANOMALY, b: None}
    assert run_pages.reset_prepass(conn, run_id) == 2
    rows = run_pages.for_run(conn, run_id)
    assert {(r.prepass, r.status, r.attempts) for r in rows} == {(None, PageQueueStatus.QUEUED, 0)}


def test_claim_takes_the_highest_priority_queued_page(conn: sqlite3.Connection, run_id: str) -> None:
    a, b, c = _pages(conn, "/a", "/b", "/c")
    for page, prio in ((a, 0.2), (b, 0.9), (c, 0.9)):
        run_pages.add(conn, run_id, page, PageReason.IMPACT, prio)
    run_pages.set_status_many(conn, run_id, {b: PageQueueStatus.CLEARED})
    with db.write(conn):
        first = run_pages.claim_next(conn, run_id, now=1000, ttl_ms=180_000)
        second = run_pages.claim_next(conn, run_id, now=1000, ttl_ms=180_000)
        third = run_pages.claim_next(conn, run_id, now=1000, ttl_ms=180_000)
    assert first and second and third is None
    assert (first.page_id, second.page_id) == (c, a)  # b is CLEARED; ties break on page id
    assert first.status is PageQueueStatus.CLAIMED and first.attempts == 1
    assert first.lease_expires_ms == 181_000 and first.lease_id and first.lease_id.startswith("lease_")
    assert first.lease_id != second.lease_id
    assert run_pages.claim_next(conn, "run_other", now=1000, ttl_ms=1) is None


def test_live_leases_and_heartbeat(conn: sqlite3.Connection, run_id: str) -> None:
    a, b = _pages(conn, "/a", "/b")
    for page in (a, b):
        run_pages.add(conn, run_id, page, PageReason.IMPACT, 1.0)
    la = run_pages.claim_next(conn, run_id, now=0, ttl_ms=100)
    lb = run_pages.claim_next(conn, run_id, now=0, ttl_ms=300)
    assert la and lb and la.lease_id and lb.lease_id
    assert {r.lease_id for r in run_pages.live_leases(conn, 50)} == {la.lease_id, lb.lease_id}
    assert [r.lease_id for r in run_pages.live_leases(conn, 100)] == [lb.lease_id]  # expiry is exclusive
    assert run_pages.limiting_lease(conn, run_id, 50, 3) is None
    assert run_pages.limiting_lease(conn, run_id, 50, 3, one_per_run=True) in (la, lb)
    assert run_pages.limiting_lease(conn, "other", 50, 2) in (la, lb)
    assert run_pages.heartbeat(conn, la.lease_id, now=90, ttl_ms=100)
    assert {r.lease_id for r in run_pages.live_leases(conn, 150)} == {la.lease_id, lb.lease_id}
    assert not run_pages.heartbeat(conn, "lease_unknown", now=90, ttl_ms=100)


def test_expire_requeues_and_reports_the_expired_leases(conn: sqlite3.Connection, run_id: str) -> None:
    a, b = _pages(conn, "/a", "/b")
    for page in (a, b):
        run_pages.add(conn, run_id, page, PageReason.IMPACT, 1.0)
    la = run_pages.claim_next(conn, run_id, now=0, ttl_ms=100)
    lb = run_pages.claim_next(conn, run_id, now=0, ttl_ms=500)
    assert la and lb
    with pytest.raises(RuntimeError):
        run_pages.expire(conn, 200)  # select-then-update: only inside a write transaction
    with db.write(conn):
        expired = run_pages.expire(conn, 200)
    assert [(e.page_id, e.lease_id, e.status, e.attempts) for e in expired] == [
        (la.page_id, la.lease_id, PageQueueStatus.CLAIMED, 1)
    ]
    rows = {r.page_id: r for r in run_pages.for_run(conn, run_id)}
    assert (rows[la.page_id].status, rows[la.page_id].lease_id, rows[la.page_id].attempts) == (
        PageQueueStatus.QUEUED,
        None,
        1,
    )
    assert rows[lb.page_id].status is PageQueueStatus.CLAIMED
    assert la.lease_id and not run_pages.heartbeat(conn, la.lease_id, now=210, ttl_ms=100)
    again = run_pages.claim_next(conn, run_id, now=300, ttl_ms=100)
    assert again and again.page_id == la.page_id and again.attempts == 2  # the engine blocks at two attempts


def test_finish_release_and_requeue(conn: sqlite3.Connection, run_id: str) -> None:
    a, b, c = _pages(conn, "/a", "/b", "/c")
    for page in (a, b, c):
        run_pages.add(conn, run_id, page, PageReason.IMPACT, 1.0)
    la, lb, lc = (run_pages.claim_next(conn, run_id, now=0, ttl_ms=100) for _ in range(3))
    assert la and lb and lc and la.lease_id and lb.lease_id and lc.lease_id
    done = run_pages.finish(conn, la.lease_id, PageQueueStatus.DONE, result_cas="ab" * 32)
    assert done and (done.page_id, done.status, done.lease_id, done.result_cas) == (
        la.page_id,
        PageQueueStatus.DONE,
        None,
        "ab" * 32,
    )
    assert run_pages.finish(conn, la.lease_id, PageQueueStatus.DONE) is None  # the lease is gone
    with pytest.raises(ValueError):
        run_pages.finish(conn, lb.lease_id, PageQueueStatus.QUEUED)
    released = run_pages.release(conn, lb.lease_id)
    assert released and (released.status, released.lease_id, released.attempts) == (PageQueueStatus.QUEUED, None, 1)
    blocked = run_pages.release(conn, lc.lease_id, to=PageQueueStatus.BLOCKED)
    assert blocked and blocked.status is PageQueueStatus.BLOCKED
    with pytest.raises(ValueError):
        run_pages.release(conn, "lease_x", to=PageQueueStatus.DONE)
    assert run_pages.release(conn, "lease_x") is None
    assert run_pages.requeue(conn, run_id, [(a, ""), (lc.page_id, "")]) == 2
    rows = {r.page_id: r for r in run_pages.for_run(conn, run_id)}
    assert {(rows[p].status, rows[p].attempts) for p in (a, lc.page_id)} == {(PageQueueStatus.QUEUED, 0)}
    assert rows[a].result_cas == "ab" * 32  # earlier evidence stays referenced


# ---------------------------------------------------------------- coverage obligations


def test_obligations_are_unique_per_kind_and_ref(conn: sqlite3.Connection, run_id: str) -> None:
    (p,) = _pages(conn, "/dashboard")
    oid = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "badge shows a count", ts_ms=1)
    assert coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "badge shows a count", page_id=p) == oid
    other = coverage.add(conn, run_id, ObligationKind.IMPACTED_PAGE, AC1, "same ref, other kind", page_id=p)
    assert other != oid
    (ob,) = coverage.for_run(conn, run_id, kind=ObligationKind.ACCEPTANCE_CRITERION)
    assert (ob.obligation_id, ob.ref, ob.page_id, ob.status, ob.resolved_by) == (
        oid,
        AC1,
        p,
        ObligationStatus.OPEN,
        None,
    )


def test_changed_text_reopens_an_obligation(conn: sqlite3.Connection, run_id: str) -> None:
    oid = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "old text")
    assert coverage.resolve(conn, oid, ObligationStatus.VERIFIED, ResolvedBy.PREPASS, evidence_cas="cd" * 32)
    coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "old text")
    assert coverage.for_run(conn, run_id)[0].status is ObligationStatus.VERIFIED  # unchanged text keeps it
    coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "new text", ts_ms=9)
    (ob,) = coverage.for_run(conn, run_id)
    assert (ob.text, ob.status, ob.resolved_by, ob.evidence_cas, ob.updated_ms) == (
        "new text",
        ObligationStatus.OPEN,
        None,
        None,
        9,
    )
    coverage.note(conn, oid, "a hint")
    coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "new text")
    assert coverage.for_run(conn, run_id)[0].hint == "a hint"  # the hint is the text's: it stays with it
    coverage.resolve(conn, oid, ObligationStatus.UNVERIFIED, ResolvedBy.EXPLORER, waiver_reason="a hint; recorded x")
    coverage.note(conn, oid, "another hint")  # not OPEN: its hint is not replaced
    assert coverage.for_run(conn, run_id)[0].hint == "a hint"
    coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "newer text")
    (ob,) = coverage.for_run(conn, run_id)
    assert (ob.status, ob.waiver_reason, ob.hint) == (ObligationStatus.OPEN, None, None)


def test_resolve_only_moves_open_obligations(conn: sqlite3.Connection, run_id: str) -> None:
    a = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "x")
    b = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC2, "y")
    c = coverage.add(conn, run_id, ObligationKind.BACKEND_SWEEP, "sweep", "no backend errors")
    assert coverage.resolve(conn, a, ObligationStatus.FAILED, ResolvedBy.EXPLORER, bug_id="bug_1")
    assert not coverage.resolve(conn, a, ObligationStatus.VERIFIED, ResolvedBy.EXPLORER)
    with pytest.raises(ValueError, match="reason"):
        coverage.resolve(conn, b, ObligationStatus.WAIVED, ResolvedBy.HUMAN)
    with pytest.raises(ValueError, match="human"):
        coverage.resolve(conn, b, ObligationStatus.WAIVED, ResolvedBy.COORDINATOR, waiver_reason="later")
    with pytest.raises(ValueError, match="OPEN"):
        coverage.resolve(conn, b, ObligationStatus.OPEN, ResolvedBy.HUMAN)
    with pytest.raises(ValueError, match="who resolved"):
        coverage.resolve(conn, b, ObligationStatus.VERIFIED, None)
    assert coverage.resolve(conn, b, ObligationStatus.WAIVED, ResolvedBy.HUMAN, waiver_reason="out of scope")
    assert [o.obligation_id for o in coverage.for_run(conn, run_id, status=ObligationStatus.OPEN)] == [c]
    assert coverage.resolve(conn, c, ObligationStatus.UNVERIFIED, None, waiver_reason="no log source")
    by_id = {o.obligation_id: o for o in coverage.for_run(conn, run_id)}
    assert (by_id[a].status, by_id[a].bug_id) == (ObligationStatus.FAILED, "bug_1")
    assert (by_id[b].resolved_by, by_id[b].waiver_reason) == (ResolvedBy.HUMAN, "out of scope")
    assert (by_id[c].status, by_id[c].resolved_by) == (ObligationStatus.UNVERIFIED, None)  # nobody resolved it


def test_reopen_for_build_and_delete_dropped(conn: sqlite3.Connection, run_id: str) -> None:
    kind = ObligationKind.ACCEPTANCE_CRITERION
    a, b, c = (coverage.add(conn, run_id, kind, f"AC-{n}", f"text {n}") for n in (1, 2, 3))
    coverage.resolve(conn, a, ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
    coverage.resolve(conn, b, ObligationStatus.FAILED, ResolvedBy.EXPLORER, bug_id="bug_1")
    drift = coverage.add(conn, run_id, ObligationKind.DRIFT, "ticket", "changed")
    coverage.resolve(conn, drift, ObligationStatus.VERIFIED, ResolvedBy.COORDINATOR)  # re-planned: stays so
    d, e, f = (coverage.add(conn, run_id, kind, f"AC-{n}", f"text {n}") for n in (4, 5, 6))
    coverage.resolve(conn, d, ObligationStatus.UNVERIFIED, ResolvedBy.EXPLORER, waiver_reason="hinted")  # tested
    coverage.resolve(conn, e, ObligationStatus.UNVERIFIED, None, waiver_reason="not settled")  # from the start
    coverage.resolve(conn, f, ObligationStatus.UNVERIFIED, ResolvedBy.COORDINATOR, waiver_reason="open at close")
    assert coverage.reopen_for_build(conn, run_id) == 4  # what somebody resolved: a, b, d and f, never e
    by_id = {o.obligation_id: o for o in coverage.for_run(conn, run_id)}
    assert (by_id[a].status, by_id[a].resolved_by) == (ObligationStatus.OPEN, None)
    assert (by_id[b].status, by_id[b].bug_id) == (ObligationStatus.OPEN, None)
    assert (by_id[d].status, by_id[f].status, by_id[f].waiver_reason) == (ObligationStatus.OPEN,) * 2 + (None,)
    assert by_id[e].status is ObligationStatus.UNVERIFIED  # set at plan time: a new Build does not settle it
    for ob in (b, d, f):
        coverage.resolve(conn, ob, ObligationStatus.FAILED, ResolvedBy.EXPLORER)
    coverage.resolve(conn, a, ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
    dropped = coverage.delete_dropped(conn, run_id, kind, keep={AC1})
    assert dropped == [f"AC-{n}" for n in (2, 3, 4, 5, 6)]  # a: VERIFIED
    assert {o.obligation_id for o in coverage.for_run(conn, run_id)} == {a, drift}
    assert c not in {o.obligation_id for o in coverage.for_run(conn, run_id)}


# ---------------------------------------------------------------- decisions


def test_ask_is_idempotent_and_keeps_an_answer(conn: sqlite3.Connection) -> None:
    (p,) = _pages(conn, "/dashboard")
    d = decisions.ask(conn, "Which badge?", ticket_key="DEMO-7", page_id=p, blocking=True, ts_ms=1)
    assert decisions.ask(conn, "Which badge?", ticket_key="DEMO-7", page_id=p, ts_ms=2) == d
    assert decisions.ask(conn, "Which badge?", ticket_key="DEMO-7", page_id=p, tenant="t2") != d
    assert decisions.ask(conn, "Which badge?", ticket_key="DEMO-7") != d  # no page is its own scope
    assert decisions.answer(conn, d, "the overdue one", ts_ms=5)
    assert decisions.ask(conn, "Which badge?", ticket_key="DEMO-7", page_id=p) == d
    (got,) = [x for x in decisions.answered_for(conn, ticket_key="DEMO-7") if x.decision_id == d]
    assert (got.answer, got.answered_ms, got.blocking, got.asked_ms) == ("the overdue one", 5, True, 1)
    assert decisions.get(conn, d) == got
    assert decisions.get(conn, 9999) is None
    assert not decisions.answer(conn, 9999, "x")
    with pytest.raises(ValueError):
        decisions.answer(conn, d, "  ")


def test_open_blocking_covers_the_ticket_and_the_run(conn: sqlite3.Connection) -> None:
    ticket = decisions.ask(conn, "TBD limit?", ticket_key="DEMO-7", blocking=True)
    decisions.ask(conn, "Vague word", ticket_key="DEMO-7", assumption="means any")  # not blocking
    env = decisions.ask(conn, "env check failed", run_id="run_a", gate="plan", blocking=True)
    unplaced = decisions.ask(conn, "cannot place bug_1", run_id="run_a", gate="close", bug_id="bug_1", blocking=True)
    decisions.ask(conn, "env check failed", run_id="run_b", gate="plan", blocking=True)
    decisions.ask(conn, "Other ticket?", ticket_key="DEMO-8", blocking=True)
    assert {d.decision_id for d in decisions.open_blocking(conn, "DEMO-7", "run_a")} == {ticket, env, unplaced}
    assert {d.decision_id for d in decisions.open_blocking(conn, "DEMO-7", "run_a", gate="plan")} == {ticket, env}
    assert {d.decision_id for d in decisions.open_blocking(conn, "DEMO-7", "run_a", gate="plan", run_only=True)} == {
        env
    }
    assert {d.decision_id for d in decisions.open_blocking(conn, "DEMO-7", "run_a", gate="close")} == {unplaced}
    assert {d.decision_id for d in decisions.open_blocking(conn, None, "run_a")} == {env, unplaced}
    decisions.answer(conn, env, "fixed")
    assert {d.decision_id for d in decisions.open_blocking(conn, "DEMO-7", "run_a", gate="plan")} == {ticket}


def test_run_scoped_questions_deduplicate_open_rows_and_reask_after_answer(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="run_id"):
        decisions.ask(conn, "orphan", gate="plan")
    first = decisions.ask(conn, "env check failed", run_id="run_a", gate="plan", blocking=True)
    assert decisions.ask(conn, "env check failed", run_id="run_a", gate="plan", blocking=True) == first
    decisions.answer(conn, first, "redeployed")
    second = decisions.ask(conn, "env check failed", run_id="run_a", gate="plan", blocking=True)
    assert second != first
    got = decisions.get(conn, second)
    assert got is not None and (got.run_id, got.gate, got.answer) == ("run_a", "plan", None)


def test_answered_for_filters_by_ticket_page_and_tenant(conn: sqlite3.Connection) -> None:
    p, q = _pages(conn, "/a", "/b")
    ids = {
        "ticket": decisions.ask(conn, "q1", ticket_key="DEMO-7"),
        "page": decisions.ask(conn, "q2", page_id=p),
        "tenant": decisions.ask(conn, "q3", page_id=p, tenant="t2"),
        "other": decisions.ask(conn, "q4", page_id=q),
        "open": decisions.ask(conn, "q5", ticket_key="DEMO-7"),
    }
    for key, d in ids.items():
        if key != "open":
            decisions.answer(conn, d, f"answer {key}")
    assert {d.decision_id for d in decisions.answered_for(conn, ticket_key="DEMO-7")} == {ids["ticket"]}
    assert {d.decision_id for d in decisions.answered_for(conn, page_id=p)} == {ids["page"], ids["tenant"]}
    assert {d.decision_id for d in decisions.answered_for(conn, page_id=p, tenant="t1")} == {ids["page"]}
    assert {d.decision_id for d in decisions.answered_for(conn, ticket_key="DEMO-7", page_id=q)} == {
        ids["ticket"],
        ids["other"],
    }
    assert len(decisions.answered_for(conn)) == 4


def test_answered_for_leaves_out_a_runs_own_rulings(conn: sqlite3.Connection) -> None:
    (p,) = _pages(conn, "/a")
    mine = decisions.ask(conn, "is bug_x this change's own?", page_id=p, run_id="run_a", gate="close", bug_id="bug_x")
    kept = decisions.ask(conn, "q1", page_id=p)
    for d in (mine, kept):
        decisions.answer(conn, d, "yes")
    assert [d.decision_id for d in decisions.answered_for(conn, page_id=p)] == [kept]
    assert [d.decision_id for d in decisions.answered_for(conn)] == [kept]


# ---------------------------------------------------------------- bugs


def _obs(route: str = "/dashboard", title: str = "Badge shows NaN") -> BugObservation:
    return BugObservation(route_pattern=route, title=title, symptom="NaN in badge", severity=Severity.MEDIUM)


def test_get_and_set_status(conn: sqlite3.Connection) -> None:
    bug_id = bugs.insert_bug(conn, _obs(), build="b1", ts_ms=10)
    bug = bugs.get(conn, bug_id)
    assert bug and (bug.status, bug.strikes, bug.title, bug.first_build, bug.first_seen_ms) == (
        BugStatus.SUSPECTED,
        1,
        "Badge shows NaN",
        "b1",
        10,
    )
    assert bugs.get(conn, "bug_missing") is None
    assert not bugs.set_status(conn, bug_id, BugStatus.CONFIRMED, frm=(BugStatus.FILED,))
    assert bugs.set_status(conn, bug_id, BugStatus.CONFIRMED, frm=(BugStatus.SUSPECTED,))
    bug = bugs.get(conn, bug_id)
    assert bug and (bug.status, bug.strikes) == (BugStatus.CONFIRMED, 2)
    assert bugs.set_status(conn, bug_id, BugStatus.FIXED)
    assert not bugs.set_status(conn, "bug_missing", BugStatus.FIXED)


def test_mark_regressed_only_moves_a_fixed_bug(conn: sqlite3.Connection) -> None:
    bug_id = bugs.insert_bug(conn, _obs(), build="b1")
    assert not bugs.mark_regressed(conn, bug_id, build="b2")
    bugs.set_status(conn, bug_id, BugStatus.FIXED)
    assert bugs.mark_regressed(conn, bug_id, build="b3")
    bug = bugs.get(conn, bug_id)
    assert bug and (bug.status, bug.regressed_count, bug.last_build) == (BugStatus.REGRESSED, 1, "b3")


def test_for_pages_and_run_sightings(conn: sqlite3.Connection, run_id: str) -> None:
    a = bugs.insert_bug(conn, _obs("/dashboard"))
    b = bugs.insert_bug(conn, _obs("/members", "Delete allowed"))
    c = bugs.insert_bug(conn, _obs("/dashboard", "Chart empty"), status=BugStatus.CONFIRMED, fingerprint="fp-c")
    dash = ensure_page(conn, "/dashboard")
    assert {x.bug_id for x in bugs.for_pages(conn, [dash])} == {a, c}
    assert [x.bug_id for x in bugs.for_pages(conn, [dash], statuses=[BugStatus.CONFIRMED])] == [c]
    assert bugs.for_pages(conn, []) == []
    bugs.add_sighting(conn, a, run_id, trace_id="t1", ts_ms=5)
    bugs.add_sighting(conn, a, run_id, strike=2, ts_ms=6)
    bugs.add_sighting(conn, b, "run_other", ts_ms=7)
    assert bugs.set_own_change(conn, a, run_id, True) == 2
    got = bugs.run_sightings(conn, run_id)
    assert [(s.bug_id, s.strike, s.own_change, s.bug_status, s.trace_id) for s in got] == [
        (a, 1, True, BugStatus.SUSPECTED, "t1"),
        (a, 2, True, BugStatus.SUSPECTED, None),
    ]
    assert bugs.set_own_change(conn, b, run_id, True) == 0


# ---------------------------------------------------------------- navigation and API calls


def test_navigation_reads(conn: sqlite3.Connection) -> None:
    p, q = _pages(conn, "/a", "/b")
    assert not navigation.has_navigation(conn, p)
    navigation.save_locator(conn, Locator(page_id=p, intent="save button", test_id="save"), "b1")
    navigation.save_locator(conn, Locator(page_id=p, intent="cancel button", aria_role="button"), "b1")
    assert navigation.has_navigation(conn, p)
    assert [loc.intent for loc in navigation.locators_for_page(conn, p)] == ["cancel button", "save button"]
    assert navigation.locators_for_page(conn, q) == []
    macro = NavMacro(name="to-b", target_page_id=q, steps=(MacroStep(op=MacroOp.GOTO, target="/b"),))
    navigation.save_macro(conn, macro)
    assert navigation.has_navigation(conn, q)
    assert navigation.macro_by_name(conn, "to-b") == macro
    assert navigation.macro_by_name(conn, "missing") is None


def test_calls_for_page(conn: sqlite3.Connection) -> None:
    p, q = _pages(conn, "/members", "/items")
    signals.upsert_api_call(conn, ApiCall(page_id=p, method="get", path_pattern="/api/members", is_write=False))
    signals.upsert_api_call(conn, ApiCall(page_id=p, method="DELETE", path_pattern="/api/m/:id", is_write=True))
    signals.upsert_api_call(conn, ApiCall(page_id=q, method="GET", path_pattern="/api/items", is_write=False))
    calls = signals.calls_for_page(conn, p)
    assert [(c.method, c.path_pattern, c.is_write) for c in calls] == [
        ("GET", "/api/members", False),
        ("DELETE", "/api/m/:id", True),
    ]


# ---------------------------------------------------------------- ledgers


def test_of_type_and_trace_spans(conn: sqlite3.Connection, run_id: str) -> None:
    with db.write(conn):
        events.append(conn, run_id, "prepass", "net.trace", {}, trace_id="t2", page_id=1, ts_ms=10)
        events.append(conn, run_id, "prepass", "net.trace", {}, trace_id="t1", page_id=2, ts_ms=20)
        events.append(conn, run_id, "prepass", "net.trace", {}, trace_id="t2", page_id=1, ts_ms=30)
        events.append(conn, run_id, "explorer:l", "browser.step", {"op": "goto"}, page_id=1, ts_ms=40)
        events.append(conn, "run_other", "prepass", "net.trace", {}, trace_id="t9", ts_ms=50)
    assert events.trace_spans(conn, run_id) == [("t2", 10, 30), ("t1", 20, 20)]  # first and last capture
    assert [e.trace_id for e in events.of_type(conn, "net.trace", run_id=run_id)] == ["t2", "t1", "t2"]
    assert len(events.of_type(conn, "net.trace")) == 4
    assert [e.ts_ms for e in events.of_type(conn, "net.trace", run_id=run_id, page_id=1)] == [10, 30]
    assert [e.ts_ms for e in events.of_type(conn, "net.trace", since_ms=25)] == [30, 50]
    first = events.of_type(conn, "net.trace", run_id=run_id)[0]
    assert [e.ts_ms for e in events.of_type(conn, "net.trace", run_id=run_id, after_seq=first.seq)] == [20, 30]
    assert events.of_type(conn, "browser.step", run_id=run_id)[0].payload == {"op": "goto"}
    with db.write(conn):  # many Runs' events of one type: one Run's few are found through run_events_run
        for n in range(300):
            events.append(conn, f"run_{n % 60}", "prepass", "net.trace", {}, ts_ms=60 + n)
    conn.execute("ANALYZE")
    sent: list[str] = []
    conn.set_trace_callback(sent.append)  # the SQL as run, with its values
    events.of_type(conn, "net.trace", run_id=run_id)
    conn.set_trace_callback(None)
    plan = " ".join(str(r[3]) for r in conn.execute(f"EXPLAIN QUERY PLAN {sent[-1]}"))
    assert "run_events_run" in plan, plan  # one Run's events through its index, not a scan of every Run's


def test_explorer_page_costs_cover_explored_pages_of_recent_runs(conn: sqlite3.Connection) -> None:
    old, new = _verify(conn, ts_ms=1), _verify(conn, ts_ms=2)
    a, b = _pages(conn, "/a", "/b")
    for r in (old, new):
        for page in (a, b):
            run_pages.add(conn, r.run_id, page, PageReason.IMPACT, 1.0)
        run_pages.claim_next(conn, r.run_id, now=0, ttl_ms=10)  # page a gets an explorer, b is never claimed
    for r, n in ((old, 1000), (new, 300)):
        events.record_tokens(conn, TokenKind.BRIEF, n, run_id=r.run_id, page_id=a)
        events.record_tokens(conn, TokenKind.BROWSER_OUTPUT, n, run_id=r.run_id, page_id=a)
        events.record_tokens(conn, TokenKind.PREPASS_SAVED, 50_000, run_id=r.run_id, page_id=a)
        events.record_tokens(conn, TokenKind.BRIEF, 7, run_id=r.run_id, page_id=b)
    assert sorted(events.explorer_page_costs(conn)) == [600, 2000]
    assert events.explorer_page_costs(conn, last_runs=1) == [600]
    assert events.explorer_page_costs(conn, last_runs=0) == []


# ---------------------------------------------------------------- allowlists


def test_rule_names_and_clean_diag_keys() -> None:
    assert len(allowlists.RULE_NAMES) == len(set(allowlists.RULE_NAMES)) == 30
    assert {"route-jsx", "cs-fluent", "guard-branch", "pw-test", "schema-openapi"} <= set(allowlists.RULE_NAMES)
    keys = allowlists.CLEAN_DIAG_KEYS
    assert {"rule.route-jsx.matches", "rule.route-jsx.missed", "package.zod"} <= keys
    assert all(k.isascii() and " " not in k for k in keys)


# ---------------------------------------------------------------- reads moved out of the engine


def test_page_reads(conn: sqlite3.Connection) -> None:
    a, b = _pages(conn, "/items/:itemId", "/dashboard")
    conn.execute("UPDATE pages SET title = 'Dashboard', risk = 0.5 WHERE page_id = ?", (b,))
    assert (pages.route(conn, a), pages.route(conn, 999)) == ("/items/:itemId", None)
    assert pages.listing(conn) == [(a, "/items/:itemId", "", 0.0), (b, "/dashboard", "Dashboard", 0.5)]
    assert pages.map_counts(conn) == {"files": 0, "nodes": 0, "edges": 0, "unresolved_edges": 0}


def test_fixture_remote_spans_cover_live_and_torn_down(conn: sqlite3.Connection, run_id: str) -> None:
    ids = [
        fixtures.register(conn, Fixture(run_id=run_id, kind="item", remote_id=r, teardown_op="x", teardown_args={}))
        for r in ("42", "43")
    ]
    fixtures.mark(conn, ids[0], FixtureStatus.TORN_DOWN)
    assert [i for i, _, _ in fixtures.remote_spans(conn, run_id)] == ["42", "43"]
    assert all(a <= b for _, a, b in fixtures.remote_spans(conn, run_id))
    assert fixtures.remote_spans(conn, "run_other") == []


def test_cached_pages_and_macro_names(conn: sqlite3.Connection, run_id: str) -> None:
    p, q = _pages(conn, "/a", "/b")
    navigation.save_locator(conn, Locator(page_id=q, intent="save button", test_id="save"), "b1")
    navigation.save_locator(conn, Locator(page_id=p, intent="save button", test_id="save"), "b1")
    assert navigation.cached_page_ids(conn) == [p, q]
    step = (MacroStep(op=MacroOp.GOTO, target="/b"),)
    navigation.save_macro(conn, NavMacro(name="to-b", target_page_id=q, steps=step), source_run=run_id)
    navigation.save_macro(conn, NavMacro(name="ac:DEMO-7:x", target_page_id=q, steps=step))
    navigation.save_macro(conn, NavMacro(name="other", target_page_id=q, steps=step))
    assert navigation.macro_names(conn, source_run=run_id, prefix="ac:DEMO-7:") == ["to-b", "ac:DEMO-7:x"]
    assert navigation.macro_names(conn, source_run=run_id) == ["to-b"]
    navigation.save_macro(conn, NavMacro("no-click", q, step, writes=True))
    assert navigation.macro_for_page(conn, q, submission=True) is None
    submit = NavMacro("submit", q, (MacroStep(MacroOp.CLICK, "save"),), writes=True)
    navigation.save_macro(conn, submit)
    assert navigation.macro_for_page(conn, q, submission=True) == submit
    assert navigation.macro_names(conn, source_run="run_other", prefix="ac:DEMO_7") == []  # '_' is literal


def test_blocked_pages_since(conn: sqlite3.Connection) -> None:
    old, new = _verify(conn, ts_ms=100), _verify(conn, ts_ms=500)
    for run in (old, new):
        (p,) = _pages(conn, "/a")
        run_pages.add(conn, run.run_id, p, PageReason.TICKET, 1.0)
        run_pages.set_status_many(conn, run.run_id, {p: PageQueueStatus.BLOCKED})
    assert run_pages.blocked_since(conn, 0) == 2
    assert run_pages.blocked_since(conn, 200) == 1


@pytest.mark.parametrize("status", ["ABORTED", "REPORTED", None])
def test_heartbeat_rejects_terminal_or_expired(conn: sqlite3.Connection, run_id: str, status: str | None) -> None:
    (page,) = _pages(conn, "/a")
    run_pages.add(conn, run_id, page, PageReason.IMPACT, 1.0)
    held = run_pages.claim_next(conn, run_id, now=0, ttl_ms=100)
    assert held and held.lease_id
    if status:
        conn.execute("UPDATE runs SET status=? WHERE run_id=?", (status, run_id))
    assert not run_pages.heartbeat(conn, held.lease_id, now=1 if status else 100, ttl_ms=200)
    assert run_pages.for_run(conn, run_id)[0].lease_expires_ms == 100
