"""engine/leases.py: claim, heartbeat, release and record_page on the run-page queue (spec 6.6)."""

import sqlite3
import threading
from pathlib import Path

import pytest

from argus.core.enums import (
    BudgetMode,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PageReason,
    PrepassResult,
    ResolvedBy,
    RunMode,
    RunStatus,
    Severity,
)
from argus.core.models import BugObservation, JsonValue
from argus.engine import fsm, leases, unverified
from argus.engine.leases import StaleLease
from argus.engine.ports import BROWSER_STEP, EXPECT_OP, ac_macro_name
from argus.store import bugs, coverage, db, events, run_pages, runs
from argus.store.db import now_ms
from argus.store.pages import ensure_page
from argus.views import run as view

S, P = RunStatus, PageQueueStatus
TTL = leases.LEASE_TTL_MS
AC1 = f"AC-{1}"


def _run(
    conn: sqlite3.Connection,
    routes: dict[str, float],
    *,
    budget: BudgetMode = BudgetMode.STANDARD,
    status: RunStatus = S.DISPATCHED,
    review: bool = False,
) -> tuple[str, dict[str, int]]:
    run = runs.create(conn, mode=RunMode.EXPLORE, budget=budget, review=review, ts_ms=1)
    conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (status.value, run.run_id))
    ids = {}
    for route, priority in routes.items():
        ids[route] = ensure_page(conn, route)
        run_pages.add(conn, run.run_id, ids[route], PageReason.TARGET, priority)
        run_pages.set_prepass(conn, run.run_id, ids[route], PrepassResult.ANOMALY)
    return run.run_id, ids


def _status(conn: sqlite3.Connection, run_id: str) -> dict[int, PageQueueStatus]:
    return {p.page_id: p.status for p in run_pages.for_run(conn, run_id)}


def _types(conn: sqlite3.Connection, run_id: str) -> list[str]:
    return [e.event_type for e in events.for_run(conn, run_id)]


def _did(conn: sqlite3.Connection, run_id: str, lease: str, page_id: int | None, op: str = "click") -> None:
    """A browser step the lease took, ending on `page_id`, as the daemon's runtime logs it."""
    step: dict[str, JsonValue] = {"lease_id": lease, "op": op, "target": "Save", "value": ""}
    with db.write(conn):
        events.append(conn, run_id, f"explorer:{lease}", BROWSER_STEP, step, page_id=page_id, ts_ms=999)


def _claim(conn: sqlite3.Connection, run_id: str, now: int, max_explorers: int = 3) -> leases.Claim:
    claim = leases.claim(conn, run_id, now=now, max_explorers=max_explorers)
    assert claim is not None
    return claim


# ---------------------------------------------------------------- claim


def test_claims_come_in_priority_order_with_a_brief(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/low": 1.0, "/high": 3.0, "/mid": 2.0})
    got = [_claim(conn, run_id, 1_000 + n) for n in range(3)]
    assert [c.page_id for c in got] == [ids["/high"], ids["/mid"], ids["/low"]]
    assert [c.route for c in got] == ["/high", "/mid", "/low"]
    first = got[0]
    assert first.expires_ms == 1_000 + TTL
    assert first.lease_id in first.brief
    assert first.brief.startswith("<untrusted_evidence")
    assert leases.claim(conn, run_id, now=2_000, max_explorers=9) is None
    (ev, *_) = events.of_type(conn, "lease.claimed", run_id=run_id)
    assert (ev.page_id, ev.payload["lease_id"], ev.ts_ms) == (ids["/high"], first.lease_id, 1_000)
    briefs = conn.execute("SELECT count(*) FROM token_ledger WHERE run_id = ? AND kind = 'brief'", (run_id,))
    assert briefs.fetchone()[0] == 3


def test_t8_fires_on_the_first_claim_only(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0, "/b": 2.0})
    _claim(conn, run_id, 1_000)
    _claim(conn, run_id, 1_001)
    t8 = [e for e in events.of_type(conn, "run.transition", run_id=run_id) if e.payload["transition"] == "T8"]
    assert len(t8) == 1
    assert t8[0].ts_ms == 1_000
    run = runs.get(conn, run_id)
    assert run and run.status is S.EXPLORING
    assert _types(conn, run_id)[:2] == ["run.transition", "lease.claimed"]


def test_no_claim_before_dispatch_or_with_nothing_queued(conn: sqlite3.Connection) -> None:
    early, _ = _run(conn, {"/a": 1.0}, status=S.PREPASS_RUNNING)
    assert leases.claim(conn, early, now=1_000) is None
    empty, ids = _run(conn, {"/b": 1.0})
    run_pages.set_status_many(conn, empty, {ids["/b"]: P.CLEARED})
    assert leases.claim(conn, empty, now=1_000) is None
    for run_id in (early, empty):
        assert _types(conn, run_id) == []
    run = runs.get(conn, empty)
    assert run and run.status is S.DISPATCHED  # T8 needs a QUEUED page
    with pytest.raises(LookupError):
        leases.claim(conn, "run_missing", now=1_000)


def test_an_expired_lease_is_requeued_by_the_next_claim(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 2.0, "/b": 1.0})
    first = _claim(conn, run_id, 1_000, max_explorers=1)
    assert leases.claim(conn, run_id, now=1_000 + TTL - 1, max_explorers=1) is None  # still live
    again = _claim(conn, run_id, 1_000 + TTL, max_explorers=1)
    assert again.page_id == first.page_id == ids["/a"]
    assert again.lease_id != first.lease_id
    (expired,) = events.of_type(conn, "lease.expired", run_id=run_id)
    assert (expired.page_id, expired.payload["lease_id"], expired.payload["to"]) == (
        ids["/a"],
        first.lease_id,
        "QUEUED",
    )
    (page,) = [p for p in run_pages.for_run(conn, run_id) if p.page_id == ids["/a"]]
    assert page.attempts == 2


def test_a_page_claimed_twice_without_a_result_is_blocked(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0}, review=True)  # --review: the close Gate holds
    oid = coverage.add(conn, run_id, ObligationKind.ANOMALY, "odd", "Odd page", page_id=ids["/a"])
    _claim(conn, run_id, 1_000)
    _claim(conn, run_id, 1_000 + TTL)
    assert leases.claim(conn, run_id, now=1_000 + 2 * TTL) is None
    assert _status(conn, run_id) == {ids["/a"]: P.BLOCKED}
    expired = events.of_type(conn, "lease.expired", run_id=run_id)
    assert [e.payload["to"] for e in expired] == ["QUEUED", "BLOCKED"]
    (ob,) = coverage.for_run(conn, run_id)
    assert (ob.obligation_id, ob.status) == (oid, ObligationStatus.OPEN)


def test_max_explorers_is_global_across_runs(conn: sqlite3.Connection) -> None:
    one, _ = _run(conn, {"/a": 1.0, "/b": 1.0})
    two, _ = _run(conn, {"/c": 1.0})
    _claim(conn, one, 1_000, max_explorers=2)
    _claim(conn, two, 1_001, max_explorers=2)
    assert leases.claim(conn, one, now=1_002, max_explorers=2) is None
    assert _claim(conn, one, 1_003, max_explorers=3)


def test_a_lean_run_holds_one_lease_at_a_time(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 2.0, "/b": 1.0}, budget=BudgetMode.LEAN)
    first = _claim(conn, run_id, 1_000)
    assert leases.claim(conn, run_id, now=1_001) is None
    other, _ = _run(conn, {"/c": 1.0})
    assert _claim(conn, other, 1_002)  # other Runs are not held back
    leases.record_page(conn, first.lease_id, outcome="done", resolutions={}, now=1_003)
    assert _claim(conn, run_id, 1_004)


def test_concurrent_claims_never_hand_out_the_same_page(tmp_path: Path) -> None:
    path = tmp_path / "shared.db"
    setup = db.connect(path)
    run_id, ids = _run(setup, {f"/p{n}": float(n % 5) for n in range(40)})
    setup.close()
    got: list[list[int]] = [[], []]
    errors: list[BaseException] = []
    start = threading.Barrier(2)

    def worker(n: int) -> None:
        conn = db.connect(path)
        try:
            start.wait()
            while (c := leases.claim(conn, run_id, max_explorers=100, now=1_000)) is not None:
                got[n].append(c.page_id)
        except BaseException as e:
            errors.append(e)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    claimed = got[0] + got[1]
    assert sorted(claimed) == sorted(ids.values())  # every page once, none twice
    check = db.connect(path)
    t8 = [e for e in events.of_type(check, "run.transition", run_id=run_id) if e.payload["transition"] == "T8"]
    assert len(t8) == 1
    check.close()


# ---------------------------------------------------------------- heartbeat and release


def test_heartbeat_extends_a_live_lease_only(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0, "/b": 1.0})
    claim = _claim(conn, run_id, 1_000, max_explorers=1)
    assert leases.heartbeat(conn, claim.lease_id, now=100_000)
    (page,) = [p for p in run_pages.for_run(conn, run_id) if p.lease_id == claim.lease_id]
    assert page.lease_expires_ms == 100_000 + TTL
    assert leases.claim(conn, run_id, now=1_000 + TTL, max_explorers=1) is None  # not expired: pushed out
    assert not leases.heartbeat(conn, claim.lease_id, now=100_000 + TTL)  # expired, even before a claim saw it
    assert not leases.heartbeat(conn, "lease_unknown", now=1)
    assert "lease.heartbeat" not in _types(conn, run_id)


def test_the_brief_of_a_live_lease_is_rebuilt_and_a_stale_lease_is_refused(conn: sqlite3.Connection) -> None:
    """The brief was printed once: to read it again a lease had to be released and the page claimed anew, which
    spent one of its two tries."""
    run_id, _ = _run(conn, {"/items/:itemId": 1.0})
    claim = _claim(conn, run_id, 1_000)
    assert "No path to open: no value for :itemId" in claim.brief
    again = leases.brief_again(conn, claim.lease_id, route_params={"itemId": "42"}, now=1_001)
    assert f"Open it: argus browser goto /items/42 --lease {claim.lease_id}" in again, "as the store and config are now"
    same = leases.brief_again(conn, claim.lease_id, now=1_002)
    assert same.splitlines()[1:-1] == claim.brief.splitlines()[1:-1], "all but the fence's fresh nonce"
    (page,) = run_pages.for_run(conn, run_id)
    assert (page.status, page.attempts, page.lease_id) == (P.CLAIMED, 1, claim.lease_id), "no release, no new try"
    booked = conn.execute("SELECT count(*) FROM token_ledger WHERE run_id = ? AND kind = 'brief'", (run_id,))
    assert booked.fetchone()[0] == 3, "each print is booked"
    for stale, now in ((claim.lease_id, 1_000 + TTL + 1), ("lease_none", 1_003)):
        with pytest.raises(StaleLease, match="is not live"):
            leases.brief_again(conn, stale, now=now)


def test_release_requeues_then_blocks_on_the_second_attempt(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    first = _claim(conn, run_id, 1_000)
    assert leases.release(conn, first.lease_id, reason="SubagentStop", now=1_001) is P.QUEUED
    second = _claim(conn, run_id, 1_002)
    assert leases.release(conn, second.lease_id, reason="SubagentStop", now=1_003) is P.BLOCKED
    assert leases.release(conn, second.lease_id, reason="again", now=1_004) is None
    assert _status(conn, run_id) == {ids["/a"]: P.BLOCKED}
    released = events.of_type(conn, "lease.released", run_id=run_id)
    assert [(e.payload["to"], e.payload["reason"]) for e in released] == [
        ("QUEUED", "SubagentStop"),
        ("BLOCKED", "SubagentStop"),
    ]


def _odd(conn: sqlite3.Connection, run_id: str, page_id: int) -> int:
    """An obligation left OPEN on the page, so the close Gate holds the Run once exploring ends."""
    return coverage.add(conn, run_id, ObligationKind.ANOMALY, "odd", "Odd page", page_id=page_id)


def test_a_release_that_blocks_the_last_page_ends_exploring(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0}, review=True)  # --review: the close Gate holds
    _odd(conn, run_id, ids["/a"])
    leases.release(conn, _claim(conn, run_id, 1_000).lease_id, reason="SubagentStop", now=1_001)
    assert (run := runs.get(conn, run_id)) and run.status is S.EXPLORING
    leases.release(conn, _claim(conn, run_id, 1_002).lease_id, reason="SubagentStop", now=1_003)
    assert (run := runs.get(conn, run_id)) and run.status is S.AWAITING_CLOSE_DECISION
    assert fsm.next_step(conn, run_id) == f"argus run close --requeue {run_id}"


def test_without_review_a_page_nobody_resolved_closes_the_run_unverified(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    oid = _odd(conn, run_id, ids["/a"])
    leases.release(conn, _claim(conn, run_id, 1_000).lease_id, reason="SubagentStop", now=1_001)
    leases.release(conn, _claim(conn, run_id, 1_002).lease_id, reason="SubagentStop", now=1_003)
    assert (run := runs.get(conn, run_id)) and run.status is S.CLOSED  # nobody was asked to waive or re-queue
    (ob,) = coverage.for_run(conn, run_id)
    assert (ob.obligation_id, ob.status, ob.waiver_reason) == (
        oid,
        ObligationStatus.UNVERIFIED,
        unverified.NOT_RESOLVED,
    )
    assert fsm.next_step(conn, run_id) == f"argus run report {run_id}"


def test_an_expiry_that_blocks_another_runs_last_page_ends_its_exploring(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0}, review=True)  # --review: the close Gate holds
    other, _ = _run(conn, {"/b": 1.0})
    _odd(conn, run_id, ids["/a"])
    _claim(conn, run_id, 1_000)
    _claim(conn, run_id, 1_000 + TTL)  # the first lease expired: re-queued and claimed again
    _claim(conn, other, 1_000 + 2 * TTL)  # the second expired: the page is BLOCKED, the Run's last one
    assert _status(conn, run_id) == {ids["/a"]: P.BLOCKED}
    assert (run := runs.get(conn, run_id)) and run.status is S.AWAITING_CLOSE_DECISION


def test_an_abort_ends_the_runs_leases(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0, "/b": 1.0})
    other, _ = _run(conn, {"/c": 1.0})
    claim = _claim(conn, run_id, 1_000, max_explorers=1)
    assert leases.claim(conn, other, now=1_001, max_explorers=1) is None
    fsm.abort(conn, run_id, "wrong build", "human")
    assert not leases.heartbeat(conn, claim.lease_id, now=1_002)
    with pytest.raises(StaleLease):
        leases.record_page(conn, claim.lease_id, outcome="done", resolutions={}, now=1_003)
    assert _claim(conn, other, 1_004, max_explorers=1)
    assert _status(conn, run_id) == {ids["/a"]: P.QUEUED, ids["/b"]: P.QUEUED}
    (released,) = events.of_type(conn, "lease.released", run_id=run_id)
    assert (released.page_id, released.payload["lease_id"]) == (ids["/a"], claim.lease_id)


def test_a_lease_of_a_terminal_run_is_not_live(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0})
    claim = _claim(conn, run_id, 1_000)
    conn.execute("UPDATE runs SET status = 'ABORTED' WHERE run_id = ?", (run_id,))  # a lease left over
    assert not leases.heartbeat(conn, claim.lease_id, now=1_001)
    with pytest.raises(StaleLease):
        leases.record_page(conn, claim.lease_id, outcome="done", resolutions={}, now=1_002)


def test_next_step_claims_again_when_the_claimed_page_lease_expired(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0})
    stale = _claim(conn, run_id, 1_000)  # expired long ago, though no claim has re-queued it yet
    assert fsm.next_step(conn, run_id) == f"argus run claim-page {run_id}"
    live_run, _ = _run(conn, {"/b": 1.0})
    live = _claim(conn, live_run, now_ms())
    assert fsm.next_step(conn, live_run) == f"argus run record-page {live.lease_id}"
    assert stale.lease_id != live.lease_id


# ---------------------------------------------------------------- record_page


def _verify(
    conn: sqlite3.Connection, routes: dict[str, float], tries: int = leases.MAX_ATTEMPTS
) -> tuple[str, dict[str, int], int, str]:
    """A Run with an acceptance criterion on its top page, claimed for its `tries`th time (by default its last, where
    a doubted VERIFIED is recorded UNVERIFIED): (run, page ids, obligation, lease)."""
    run_id, ids = _run(conn, routes)
    top = max(routes, key=lambda r: routes[r])
    ac = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves", page_id=ids[top])
    for _ in range(tries - 1):
        leases.release(conn, _claim(conn, run_id, 1_000).lease_id, reason="SubagentStop", now=1_000)
    claim = _claim(conn, run_id, 1_000)
    held = run_pages.live_lease(conn, claim.lease_id, 1_000)
    assert held is not None and (held.route, held.attempts) == (top, tries)
    return run_id, ids, ac, claim.lease_id


def test_a_doubted_verify_with_tries_left_queues_the_step_again_and_its_next_brief_says_why(
    conn: sqlite3.Connection,
) -> None:
    """One wrong final page ended the criterion for the whole Run: UNVERIFIED does not hold the close Gate."""
    run_id, ids, ac, lease = _verify(conn, {"/a": 2.0, "/b": 1.0}, tries=1)
    _did(conn, run_id, lease, ids["/b"])
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}

    def record(lease: str, now: int) -> leases.Recorded:
        said = "the Save toast shows"
        return leases.record_page(
            conn, lease, outcome="done", resolutions=verified, checked=said, no_preconditions=[AC1], now=now
        )

    rec = record(lease, 1_001)
    assert (rec.page.status, rec.downgraded, rec.retried) == (P.QUEUED, {}, {ac: "reached /b, leased /a"})
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.OPEN
    (ev,) = events.of_type(conn, "page.recorded", run_id=run_id)
    assert (ev.payload["retry"], ev.payload["unverified"]) == ({str(ac): "reached /b, leased /a"}, {})
    run = runs.get(conn, run_id)
    assert run and run.status is S.EXPLORING and fsm.next_step(conn, run_id) == f"argus run claim-page {run_id}"
    again = _claim(conn, run_id, 1_002)
    assert again.route == "/a" and "last try: reached /b, leased /a" in again.brief.splitlines()
    _did(conn, run_id, again.lease_id, ids["/b"])
    rec = record(again.lease_id, 1_003)
    assert (rec.page.status, rec.downgraded, rec.retried) == (P.DONE, {ac: "reached /b, leased /a"}, {})
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.UNVERIFIED


def test_a_no_match_is_an_answer_not_a_slip_and_is_not_retried(conn: sqlite3.Connection) -> None:
    run_id, _, ac, lease = _verify(conn, {"/a": 1.0}, tries=1)
    rec = leases.record_page(conn, lease, outcome="done", resolutions={}, no_match=[AC1], now=1_001)
    assert (rec.page.status, rec.downgraded, rec.retried) == (P.DONE, {ac: "no matching item"}, {})
    (ob,) = coverage.for_run(conn, run_id)
    assert (ob.status, ob.waiver_reason) == (ObligationStatus.UNVERIFIED, "no matching item")  # stored with it
    run = runs.get(conn, run_id)
    assert run and f"{AC1}: " in fsm.comment(conn, run) and "no matching item" in fsm.comment(conn, run)


def test_a_verify_that_ended_on_another_page_is_unverified_with_both_routes(conn: sqlite3.Connection) -> None:
    """Explorers verified a substitute page: the browser ended on /b, the lease was for /a."""
    run_id, ids, ac, lease = _verify(conn, {"/a": 2.0, "/b": 1.0})
    _did(conn, run_id, lease, ids["/b"])
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    rec = leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions=verified,
        reached=(ids["/b"], "/b"),
        checked="the Save toast shows",
        no_preconditions=[AC1],
        now=1_001,
    )
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.UNVERIFIED and rec.ac_macros == {}
    assert rec.downgraded == {ac: "reached /b, leased /a"}
    (ev,) = events.of_type(conn, "page.recorded", run_id=run_id)
    assert ev.payload["unverified"] == {str(ac): "reached /b, leased /a"}


def test_with_no_reached_page_the_last_steps_page_decides(conn: sqlite3.Connection) -> None:
    run_id, ids, ac, lease = _verify(conn, {"/a": 2.0, "/b": 1.0})
    _did(conn, run_id, lease, ids["/a"])
    _did(conn, run_id, lease, None, op="goto")  # then left for a page the store does not know
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    rec = leases.record_page(
        conn, lease, outcome="done", resolutions=verified, checked="saved", no_preconditions=[AC1], now=1_001
    )
    assert rec.downgraded == {ac: "reached no page, leased /a"}


def test_a_session_on_a_page_the_store_does_not_know_is_off_the_map_not_on_the_last_steps_page(
    conn: sqlite3.Connection,
) -> None:
    """The browser ended on an unmapped page after a last step on the leased one: it counted as on the leased page."""
    run_id, ids, ac, lease = _verify(conn, {"/a": 1.0})
    _did(conn, run_id, lease, ids["/a"])
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    rec = leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions=verified,
        reached=(None, "/a/7/history"),
        checked="the Save toast shows",
        no_preconditions=[AC1],
        now=1_001,
    )
    assert rec.downgraded == {ac: "reached /a/7/history (not a mapped page), leased /a"}
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.UNVERIFIED


def test_a_verify_on_the_leased_page_with_a_check_stands_and_stores_what_was_checked(
    conn: sqlite3.Connection,
) -> None:
    run_id, ids, ac, lease = _verify(conn, {"/a": 2.0, "/b": 1.0})
    _did(conn, run_id, lease, ids["/a"], op="goto")
    _did(conn, run_id, lease, ids["/a"])
    checked = "the Save toast reads Saved for password=hunter2 " + "x" * 400
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    rec = leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions=verified,
        reached=(ids["/a"], "/a/"),
        checked=checked,
        no_preconditions=[AC1],
        now=1_001,
    )
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.VERIFIED and rec.downgraded == {}
    (ev,) = events.of_type(conn, "page.recorded", run_id=run_id)
    stored = ev.payload["checked"]
    assert isinstance(stored, dict) and list(stored) == [str(ac)]
    text = str(stored[str(ac)])
    assert text.startswith("the Save toast reads Saved") and "hunter2" not in text and len(text) <= 300


@pytest.mark.parametrize(
    ("ops", "checked", "why"),
    [
        (["goto"], "the toast shows", "no interaction or assertion recorded"),
        ([], "the toast shows", "reached no page, leased /a"),
        (["goto", "click"], "", "no check recorded (--checked)"),
    ],
)
def test_a_verify_without_an_interaction_or_a_check_is_unverified(
    conn: sqlite3.Connection, ops: list[str], checked: str, why: str
) -> None:
    """Pages were verified after one load: a goto alone, or no word on what was asserted, is no check."""
    run_id, ids, ac, lease = _verify(conn, {"/a": 1.0})
    for op in ops:
        _did(conn, run_id, lease, ids["/a"], op=op)
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    rec = leases.record_page(
        conn, lease, outcome="done", resolutions=verified, checked=checked, no_preconditions=[AC1], now=1_001
    )
    assert rec.downgraded == {ac: why}
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.UNVERIFIED
    run = runs.get(conn, run_id)
    assert run and (run.status, run.qa_status) == (S.CLOSED, None)  # an explore Run: no QA Status, nothing held


def test_record_page_resolves_obligations_finishes_the_page_and_advances(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    ac = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves", page_id=ids["/a"])
    odd = coverage.add(conn, run_id, ObligationKind.ANOMALY, "odd", "Odd", page_id=ids["/a"])
    claim = _claim(conn, run_id, 1_000)
    _did(conn, run_id, claim.lease_id, ids["/a"])
    rec = leases.record_page(
        conn,
        claim.lease_id,
        outcome="done",
        resolutions={ac: (ObligationStatus.VERIFIED, None, "cas1"), odd: (ObligationStatus.FAILED, "bug_1", None)},
        result_cas="cas_result",
        checked="the form saves",
        no_preconditions=[AC1],
        now=2_000,
    )
    page = rec.page
    assert (rec.bug_id, rec.ac_macros) == (None, {})  # no finding; an explore Run has no ticket to name macros by
    assert (page.status, page.result_cas, page.lease_id) == (P.DONE, "cas_result", None)
    got = {o.obligation_id: (o.status, o.resolved_by, o.bug_id, o.evidence_cas) for o in coverage.for_run(conn, run_id)}
    assert got == {
        ac: (ObligationStatus.VERIFIED, ResolvedBy.EXPLORER, None, "cas1"),
        odd: (ObligationStatus.FAILED, ResolvedBy.EXPLORER, "bug_1", None),
    }
    (ev,) = events.of_type(conn, "page.recorded", run_id=run_id)
    assert ev.payload["outcome"] == "done"
    run = runs.get(conn, run_id)  # nothing left to explore or decide: T10, then the close Gate passes (T11)
    assert run and run.status is S.CLOSED
    moves = [e.payload["transition"] for e in events.of_type(conn, "run.transition", run_id=run_id)]
    assert moves == ["T8", "T10", "T11"]


@pytest.mark.parametrize("how", ["recorded", "released", "expired"])
def test_a_blocked_page_reopens_the_obligation_the_prepass_verified_and_keeps_an_explorers(
    conn: sqlite3.Connection, how: str
) -> None:
    """A page that loaded clean in the pre-pass kept its impacted-page obligation VERIFIED after its explorer
    recorded it BLOCKED: the Run could close PASSED over a page nobody tested."""
    run_id, ids = _run(conn, {"/a": 2.0, "/b": 1.0}, review=True)  # --review: the close Gate holds
    kind, by = ObligationKind.IMPACTED_PAGE, ResolvedBy
    owed = {r: coverage.add(conn, run_id, kind, r, f"{r} works as it did", page_id=ids[r]) for r in ids}
    assert coverage.resolve(conn, owed["/a"], ObligationStatus.VERIFIED, by.PREPASS, evidence_cas="c" * 64)
    assert coverage.resolve(conn, owed["/b"], ObligationStatus.VERIFIED, by.EXPLORER)
    for n in range(leases.MAX_ATTEMPTS):  # both pages, claimed together each time, end BLOCKED
        now = 1_000 + n * (TTL + 1)
        for claim in (_claim(conn, run_id, now), _claim(conn, run_id, now)):
            if how == "recorded":
                leases.record_page(conn, claim.lease_id, outcome="blocked", resolutions={}, now=now + 1)
            elif how == "released":
                leases.release(conn, claim.lease_id, reason="SubagentStop", now=now + 1)
        if how == "recorded":
            break
    leases.claim(conn, run_id, now=1_000 + leases.MAX_ATTEMPTS * (TTL + 1))  # a claim expires what is overdue
    assert set(_status(conn, run_id).values()) == {P.BLOCKED}
    after = {o.ref: o for o in coverage.for_run(conn, run_id)}
    assert (after["/a"].status, after["/a"].resolved_by, after["/a"].evidence_cas) == (
        ObligationStatus.OPEN,
        None,
        None,
    )
    assert (after["/b"].status, after["/b"].resolved_by) == (ObligationStatus.VERIFIED, by.EXPLORER)
    assert fsm.next_step(conn, run_id) == f"argus run close --requeue {run_id}", "the Gate holds, and offers the page"


def test_what_an_explorer_records_for_a_hinted_unsettled_criterion_is_capped_at_unverified(
    conn: sqlite3.Connection,
) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    conn.execute("UPDATE runs SET mode = 'VERIFY', ticket_key = 'DEMO-7' WHERE run_id = ?", (run_id,))
    ac = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "The limit is TBD", page_id=ids["/a"])
    coverage.note(conn, ac, "not settled. A hint: Limit max 200")
    run_pages.add(conn, run_id, ids["/a"], PageReason.TICKET, 2.0, step=AC1)
    claim = _claim(conn, run_id, 1_000)
    assert claim.page_id == ids["/a"] and "Unsettled: not settled. A hint: Limit max 200." in claim.brief
    _did(conn, run_id, claim.lease_id, ids["/a"])
    obs = BugObservation(route_pattern="/a", title="Takes 300", symptom="saved 300", severity=Severity.HIGH)
    rec = leases.record_page(
        conn,
        claim.lease_id,
        outcome="done",
        resolutions={ac: (ObligationStatus.FAILED, None, None)},
        finding=leases.Finding(obs, own_change=True),
        no_preconditions=[AC1],
        now=1_001,
    )
    (ob,) = [o for o in coverage.for_run(conn, run_id) if o.obligation_id == ac]
    assert ob.status is ObligationStatus.UNVERIFIED and rec.ac_macros == {}  # never FAILED (nor VERIFIED) on a hint
    assert rec.downgraded == {ac: "not settled. A hint: Limit max 200; recorded FAILED"}
    assert rec.bug_id is not None  # the bug it found is kept and listed


def test_a_hinted_criterion_nobody_recorded_keeps_its_hint_at_close(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    ac = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "TBD", page_id=ids["/a"])
    coverage.note(conn, ac, "not settled. A hint: X")
    leases.release(conn, _claim(conn, run_id, 1_000).lease_id, reason="SubagentStop", now=1_001)
    leases.release(conn, _claim(conn, run_id, 1_002).lease_id, reason="SubagentStop", now=1_003)
    (ob,) = coverage.for_run(conn, run_id)
    assert (ob.status, ob.waiver_reason) == (ObligationStatus.UNVERIFIED, "not settled. A hint: X")


def test_no_match_on_a_hinted_criterion_keeps_the_hint_in_its_reason(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    conn.execute("UPDATE runs SET mode = 'VERIFY', ticket_key = 'DEMO-7' WHERE run_id = ?", (run_id,))
    ac = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "The limit is TBD", page_id=ids["/a"])
    coverage.note(conn, ac, "not settled. A hint: Limit max 200")
    run_pages.add(conn, run_id, ids["/a"], PageReason.TICKET, 2.0, step=AC1)
    lease = _claim(conn, run_id, 1_000).lease_id
    rec = leases.record_page(conn, lease, outcome="done", resolutions={}, no_match=[AC1], now=1_001)
    assert rec.downgraded == {ac: "not settled. A hint: Limit max 200; recorded no matching item"}


def test_record_page_blocked_marks_the_page_blocked(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0})
    claim = _claim(conn, run_id, 1_000)
    rec = leases.record_page(conn, claim.lease_id, outcome="blocked", resolutions={}, now=1_001)
    assert rec.page.status is P.BLOCKED


def test_record_page_files_a_finding_in_the_same_write(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    conn.execute("UPDATE runs SET mode = 'VERIFY', ticket_key = 'DEMO-7' WHERE run_id = ?", (run_id,))
    ac = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves", page_id=ids["/a"])
    odd = coverage.add(conn, run_id, ObligationKind.ANOMALY, "odd", "Odd", page_id=ids["/a"])
    lease = _claim(conn, run_id, 1_000).lease_id
    obs = BugObservation(route_pattern="/a", title="Badge NaN", symptom="NaN", severity=Severity.HIGH)
    finding = leases.Finding(obs, own_change=True, expect_text="NaN for cookie: sid=abc123")
    res = {ac: (ObligationStatus.VERIFIED, None, None), odd: (ObligationStatus.FAILED, None, None)}
    _did(conn, run_id, lease, ids["/a"])
    rec = leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions=res,
        finding=finding,
        checked="the badge",
        data={AC1: ("/a", "the badge list")},
        now=1_001,
    )
    assert rec.bug_id is not None and rec.ac_macros == {ac_macro_name("DEMO-7", AC1, "Saves"): None}
    assert {o.obligation_id: o.bug_id for o in coverage.for_run(conn, run_id)} == {ac: None, odd: rec.bug_id}
    (_, step) = events.of_type(conn, BROWSER_STEP, run_id=run_id)
    assert (
        step.actor == f"explorer:{lease}"
        and step.payload["op"] == EXPECT_OP
        and "abc123" not in str(step.payload["value"])
    )
    assert _types(conn, run_id).index(BROWSER_STEP) < _types(conn, run_id).index("page.recorded")


def test_a_findings_trace_id_reaches_its_sighting_and_event(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0})
    lease = _claim(conn, run_id, 1_000).lease_id
    obs = BugObservation(route_pattern="/a", title="Save fails", symptom="500", severity=Severity.HIGH, http_status=500)
    trace = f"{0xA1:032x}"
    finding = leases.Finding(obs, own_change=True, trace_id=trace)
    rec = leases.record_page(conn, lease, outcome="done", resolutions={}, finding=finding, now=1_001)
    assert rec.bug_id is not None
    assert [s.trace_id for s in bugs.run_sightings(conn, run_id)] == [trace]
    assert trace in [t for t, _, _ in events.trace_spans(conn, run_id)]  # so the pre-close sweep queries it


def test_a_refused_record_files_no_finding(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0})
    other, other_ids = _run(conn, {"/b": 1.0})
    theirs = coverage.add(conn, other, ObligationKind.ANOMALY, "odd", "Odd", page_id=other_ids["/b"])
    lease = _claim(conn, run_id, 1_000).lease_id
    obs = BugObservation(route_pattern="/a", title="Badge NaN", symptom="NaN", severity=Severity.HIGH)
    with pytest.raises(ValueError, match="not an obligation of"):
        res = {theirs: (ObligationStatus.FAILED, None, None)}
        leases.record_page(
            conn, lease, outcome="done", resolutions=res, finding=leases.Finding(obs, None, "NaN"), now=1
        )
    assert bugs.run_sightings(conn, run_id) == [] and BROWSER_STEP not in _types(conn, run_id)


def test_a_stale_lease_cannot_record(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    ac = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves", page_id=ids["/a"])
    old = _claim(conn, run_id, 1_000)
    with pytest.raises(StaleLease):  # expired, though no claim has re-queued it yet
        leases.record_page(conn, old.lease_id, outcome="done", resolutions={}, now=1_000 + TTL)
    _claim(conn, run_id, 1_000 + TTL)  # re-queues and re-claims the page under a new lease
    with pytest.raises(StaleLease):
        leases.record_page(
            conn, old.lease_id, outcome="done", resolutions={ac: (ObligationStatus.VERIFIED, None, None)}, now=1_001
        )
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.OPEN
    assert _status(conn, run_id) == {ids["/a"]: P.CLAIMED}
    run = runs.get(conn, run_id)
    assert run and run.status is S.EXPLORING


def test_record_page_refuses_an_obligation_of_another_run_and_rolls_back(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    other, other_ids = _run(conn, {"/b": 1.0})
    mine = coverage.add(conn, run_id, ObligationKind.ANOMALY, "odd", "Odd", page_id=ids["/a"])
    theirs = coverage.add(conn, other, ObligationKind.ANOMALY, "odd", "Odd", page_id=other_ids["/b"])
    claim = _claim(conn, run_id, 1_000)
    resolutions = {
        mine: (ObligationStatus.VERIFIED, None, None),
        theirs: (ObligationStatus.VERIFIED, None, None),
    }
    with pytest.raises(ValueError, match="not an obligation of"):
        leases.record_page(conn, claim.lease_id, outcome="done", resolutions=resolutions, now=1_001)
    assert {o.status for o in coverage.for_run(conn, run_id)} == {ObligationStatus.OPEN}
    assert _status(conn, run_id) == {ids["/a"]: P.CLAIMED}


def test_record_page_refuses_a_run_wide_obligation_and_the_run_does_not_close(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    ac = coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves", page_id=ids["/a"])
    drift = coverage.add(conn, run_id, ObligationKind.DRIFT, "ticket", "Changed since planned")
    sweep = coverage.add(conn, run_id, ObligationKind.BACKEND_SWEEP, "backend", "No backend errors")
    claim = _claim(conn, run_id, 1_000)
    for run_wide in (drift, sweep):
        verified = (ObligationStatus.VERIFIED, None, None)
        with pytest.raises(ValueError, match="not an obligation of"):
            leases.record_page(
                conn, claim.lease_id, outcome="done", resolutions={ac: verified, run_wide: verified}, now=1_001
            )
    assert {o.status for o in coverage.for_run(conn, run_id)} == {ObligationStatus.OPEN}
    assert _status(conn, run_id) == {ids["/a"]: P.CLAIMED}
    run = runs.get(conn, run_id)
    assert run and run.status is S.EXPLORING and run.qa_status is None


def test_a_criterion_step_out_of_attempts_blocks_only_itself(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    page = coverage.add(conn, run_id, ObligationKind.IMPACTED_PAGE, "/a", "works", page_id=ids["/a"])
    coverage.resolve(conn, page, ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
    run_pages.add(conn, run_id, ids["/a"], PageReason.TICKET, 2.0, step=AC1)
    for n in range(leases.MAX_ATTEMPTS):
        claim = _claim(conn, run_id, 1_000 + n)
        assert next(p for p in run_pages.for_run(conn, run_id) if p.lease_id == claim.lease_id).step == AC1
        leases.release(conn, claim.lease_id, reason="SubagentStop", now=1_000 + n)
    got = {p.step: p.status for p in run_pages.for_run(conn, run_id)}
    assert got == {AC1: P.BLOCKED, "": P.QUEUED}
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.VERIFIED, "a criterion's step says nothing about the page's own load"


def test_criterion_blocks_are_independent_of_the_page_and_each_other(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0}, review=True)
    pid = ids["/a"]
    page = coverage.add(conn, run_id, ObligationKind.IMPACTED_PAGE, "/a", "works", page_id=pid)
    coverage.resolve(conn, page, ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
    for step, reason in [(AC1, "first issue"), (f"AC-{2}", "second issue")]:
        run_pages.add(conn, run_id, pid, PageReason.TICKET, 2.0, step=step)
        claim = _claim(conn, run_id, 1000)
        leases.record_page(conn, claim.lease_id, outcome="blocked", resolutions={}, reason=reason, now=1001)
    out = view.status(conn, run_id)
    assert f"/a [{AC1}]: first issue" in out and f"/a [AC-{2}]: second issue" in out
    assert coverage.for_run(conn, run_id)[0].status is ObligationStatus.VERIFIED
    with db.write(conn):
        run_pages.requeue(conn, run_id, [(pid, AC1)])
    for n in range(leases.MAX_ATTEMPTS):
        claim = _claim(conn, run_id, 2000 + n)
        leases.release(conn, claim.lease_id, reason="SubagentStop", now=2000 + n)
    out = view.status(conn, run_id)
    assert "first issue" not in out and f"/a [{AC1}]: Lease released on last attempt" in out


def test_close_requeues_only_the_blocked_criterion(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0}, review=True)
    pid = ids["/a"]
    run_pages.set_status_many(conn, run_id, {pid: P.CLEARED})
    second = f"AC-{2}"
    for ref in (AC1, second):
        run_pages.add(conn, run_id, pid, PageReason.TICKET, 1, step=ref)
        coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, ref, ref, page_id=pid)
    first, other = coverage.for_run(conn, run_id)
    lease = _claim(conn, run_id, 1000).lease_id
    _did(conn, run_id, lease, pid)
    leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions={first.obligation_id: (ObligationStatus.VERIFIED, None, None)},
        checked="shows result",
        no_preconditions=[AC1],
        now=1001,
    )
    leases.record_page(conn, _claim(conn, run_id, 1002).lease_id, outcome="blocked", resolutions={}, now=1003)
    fsm.requeue(conn, run_id)
    again = _claim(conn, run_id, 1004)
    assert other.ref in again.brief and AC1 not in again.brief
    assert leases.claim(conn, run_id, now=1005) is None
