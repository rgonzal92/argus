"""engine/leases.py: claim, heartbeat, release and record_page on the run-page queue (spec 6.6)."""

import sqlite3
import threading
from pathlib import Path

import msgspec
import pytest

from argus.core.config import GrafanaConfig, GrafanaTools
from argus.core.enums import (
    BudgetMode,
    BugStatus,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PageReason,
    PrepassResult,
    ResolvedBy,
    RunMode,
    RunStatus,
    Severity,
    TokenKind,
)
from argus.core.models import BugObservation, JsonValue, Locator, RunPage, RunRecord
from argus.core.sanitize import est_tokens
from argus.engine import fsm, leases, summary, unverified
from argus.engine.leases import BRIEF_CAP, PageRow, StaleLease
from argus.engine.ports import BROWSER_STEP, EXPECT_OP, NET_TRACE, PREPASS_PAGE, ac_macro_name
from argus.store import (
    bugs,
    coverage,
    db,
    decisions,
    events,
    grafana,
    navigation,
    observed,
    research,
    route_values,
    run_pages,
    runs,
)
from argus.store.db import now_ms
from argus.store.pages import ensure_page
from argus.store.pages import route as page_route
from argus.views import run as view
from twin_workspace import static_result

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


def _did(
    conn: sqlite3.Connection,
    run_id: str,
    lease: str,
    page_id: int | None,
    op: str = "wait",
    frame: str = "",
    value: str = "Saved",
) -> None:
    """A browser step the lease took, ending on `page_id`, as the daemon's runtime logs it."""
    record_path = frame or (page_route(conn, page_id) if page_id else "")
    step: dict[str, JsonValue] = {
        "lease_id": lease,
        "op": op,
        "target": "Save",
        "value": value,
        "records": [research.scope(record_path)] if record_path else [],
        "frame": record_path,
    }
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
    assert (page.attempts, page.abandonments) == (1, 1)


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
    assert run_pages.heartbeat(conn, claim.lease_id, ttl_ms=TTL, now=100_000)
    (page,) = [p for p in run_pages.for_run(conn, run_id) if p.lease_id == claim.lease_id]
    assert page.lease_expires_ms == 100_000 + TTL
    assert leases.claim(conn, run_id, now=1_000 + TTL, max_explorers=1) is None  # not expired: pushed out
    assert not run_pages.heartbeat(
        conn, claim.lease_id, ttl_ms=TTL, now=100_000 + TTL
    )  # expired, even before a claim saw it
    assert not run_pages.heartbeat(conn, "lease_unknown", ttl_ms=TTL, now=1)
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
    page = leases.release(conn, first.lease_id, reason="SubagentStop", now=1_001)
    assert page and page.status is P.QUEUED
    second = _claim(conn, run_id, 1_002)
    page = leases.release(conn, second.lease_id, reason="SubagentStop", now=1_003)
    assert page and page.status is P.BLOCKED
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
    run_pages.add(conn, run_id, ids["/a"], PageReason.TICKET, 2.0, step=AC1)
    claim = _claim(conn, run_id, 1_000, max_explorers=1)
    assert leases.claim(conn, other, now=1_001, max_explorers=1) is None
    fsm.abort(conn, run_id, "wrong build", "human")
    assert not run_pages.heartbeat(conn, claim.lease_id, ttl_ms=TTL, now=1_002)
    with pytest.raises(StaleLease):
        leases.record_page(conn, claim.lease_id, outcome="done", resolutions={}, now=1_003)
    assert _claim(conn, other, 1_004, max_explorers=1)
    assert _status(conn, run_id) == {ids["/a"]: P.QUEUED, ids["/b"]: P.QUEUED}
    (released,) = events.of_type(conn, "lease.released", run_id=run_id)
    assert released.payload["step"] == AC1
    assert (released.payload["attempts"], released.payload["abandonments"]) == (0, 1)
    assert (released.page_id, released.payload["lease_id"]) == (ids["/a"], claim.lease_id)


def test_a_lease_of_a_terminal_run_is_not_live(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0})
    claim = _claim(conn, run_id, 1_000)
    conn.execute("UPDATE runs SET status = 'ABORTED' WHERE run_id = ?", (run_id,))  # a lease left over
    assert not run_pages.heartbeat(conn, claim.lease_id, ttl_ms=TTL, now=1_001)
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
    """A criterion on the top page, with explicit missing records before this try."""
    run_id, ids = _run(conn, routes)
    top = max(routes, key=lambda r: routes[r])
    ac = coverage.add(
        conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves and displays Saved", page_id=ids[top]
    )
    for _ in range(tries - 1):
        leases.record_page(
            conn, _claim(conn, run_id, 1_000).lease_id, outcome="done", resolutions={}, gap="not observed", now=1_000
        )
    claim = _claim(conn, run_id, 1_000)
    held = run_pages.live_lease(conn, claim.lease_id, 1_000)
    assert held is not None and (held.route, held.attempts) == (top, tries)
    return run_id, ids, ac, claim.lease_id


def test_only_explicit_missing_evidence_queues_a_fresh_attempt(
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

    with pytest.raises(ValueError, match="reached /b, leased /a"):
        record(lease, 1_001)
    assert run_pages.live_lease(conn, lease, 1_001)
    rec = leases.record_page(conn, lease, outcome="done", resolutions={}, gap="reached /b, leased /a", now=1_001)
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
    with pytest.raises(ValueError, match="reached /b, leased /a"):
        record(again.lease_id, 1_003)
    assert run_pages.live_lease(conn, again.lease_id, 1_003)
    rec = leases.record_page(
        conn, again.lease_id, outcome="done", resolutions={}, gap="reached /b, leased /a", now=1_003
    )
    assert (rec.page.status, rec.downgraded, rec.retried) == (P.DONE, {ac: "reached /b, leased /a"}, {})
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.UNVERIFIED


def test_a_no_match_is_an_answer_not_a_slip_and_is_not_retried(conn: sqlite3.Connection) -> None:
    run_id, ids, ac, lease = _verify(conn, {"/a": 1.0}, tries=1)
    _did(conn, run_id, lease, ids["/a"], "fill", value="sample")
    _did(conn, run_id, lease, ids["/a"], value="0 results")
    rec = leases.record_page(
        conn, lease, outcome="done", resolutions={}, no_match=[AC1], searches={AC1: "/a | sample"}, now=1_001
    )
    assert (rec.page.status, rec.downgraded, rec.retried) == (P.DONE, {ac: "no matching item"}, {})
    (ob,) = coverage.for_run(conn, run_id)
    assert (ob.status, ob.waiver_reason) == (ObligationStatus.UNVERIFIED, "no matching item")  # stored with it
    run = runs.get(conn, run_id)
    assert run and f"{AC1}: " in summary.comment(conn, run) and "no matching item" in summary.comment(conn, run)


def test_a_verify_that_ended_on_another_page_is_refused_with_both_routes(conn: sqlite3.Connection) -> None:
    """Explorers verified a substitute page: the browser ended on /b, the lease was for /a."""
    run_id, ids, ac, lease = _verify(conn, {"/a": 2.0, "/b": 1.0})
    _did(conn, run_id, lease, ids["/b"])
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    with pytest.raises(ValueError, match="reached /b, leased /a"):
        leases.record_page(
            conn,
            lease,
            outcome="done",
            resolutions=verified,
            reached=(ids["/b"], "/b"),
            checked="the Save toast shows",
            no_preconditions=[AC1],
            now=1_001,
        )
    assert coverage.for_run(conn, run_id)[0].status is ObligationStatus.OPEN
    assert len(events.of_type(conn, "page.recorded", run_id=run_id)) == 1
    assert run_pages.live_lease(conn, lease, 1_001)


def test_with_no_reached_page_the_last_steps_page_decides(conn: sqlite3.Connection) -> None:
    run_id, ids, ac, lease = _verify(conn, {"/a": 2.0, "/b": 1.0})
    _did(conn, run_id, lease, ids["/a"])
    _did(conn, run_id, lease, None, op="goto")  # then left for a page the store does not know
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    with pytest.raises(ValueError, match="reached no page, leased /a"):
        leases.record_page(
            conn, lease, outcome="done", resolutions=verified, checked="saved", no_preconditions=[AC1], now=1_001
        )


def test_a_session_on_a_page_the_store_does_not_know_is_off_the_map_not_on_the_last_steps_page(
    conn: sqlite3.Connection,
) -> None:
    """The browser ended on an unmapped page after a last step on the leased one: it counted as on the leased page."""
    run_id, ids, ac, lease = _verify(conn, {"/a": 1.0})
    _did(conn, run_id, lease, ids["/a"])
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    with pytest.raises(ValueError, match=r"reached /a/7/history .* leased /a"):
        leases.record_page(
            conn,
            lease,
            outcome="done",
            resolutions=verified,
            reached=(None, "/a/7/history"),
            checked="the Save toast shows",
            no_preconditions=[AC1],
            now=1_001,
        )
    assert coverage.for_run(conn, run_id)[0].status is ObligationStatus.OPEN


@pytest.mark.parametrize(
    "op,value", [("click", "Saved"), ("eval", ""), ("wait", "idle"), ("wait", "Loading..."), ("wait", "Different")]
)
def test_a_page_needs_a_matching_final_content_check(conn: sqlite3.Connection, op: str, value: str) -> None:
    rid, ids = _run(conn, {"/a": 1.0})
    oid = coverage.add(conn, rid, ObligationKind.IMPACTED_PAGE, "/a", "works", page_id=ids["/a"])
    for attempt in range(leases.MAX_ATTEMPTS):
        lid = _claim(conn, rid, 1000).lease_id
        _did(conn, rid, lid, ids["/a"], op=op, value=value)
        with pytest.raises(ValueError, match="wait"):
            leases.record_page(
                conn,
                lid,
                outcome="done",
                resolutions={oid: (ObligationStatus.VERIFIED, None, None)},
                checked="Saved appeared",
                expected=value if value in ("idle", "Loading...") else "Saved",
                now=1001,
            )
        assert run_pages.live_lease(conn, lid, 1001)
        rec = leases.record_page(conn, lid, outcome="done", resolutions={}, gap="missing content check", now=1001)
        if attempt == 0:
            assert rec.retried[oid] and coverage.for_run(conn, rid)[0].status is ObligationStatus.OPEN
    assert rec.downgraded[oid] and coverage.for_run(conn, rid)[0].status is ObligationStatus.UNVERIFIED


def test_a_page_reports_the_browser_check_after_a_missing_result(conn: sqlite3.Connection) -> None:
    rid, ids = _run(conn, {"/a": 1.0})
    oid = coverage.add(conn, rid, ObligationKind.IMPACTED_PAGE, "/a", "works", page_id=ids["/a"])
    lid = _claim(conn, rid, 1000).lease_id
    rec = leases.record_page(conn, lid, outcome="done", resolutions={}, gap="need a heading", now=1001)
    assert rec.retried == {oid: "need a heading"}
    lid = _claim(conn, rid, 1002).lease_id
    _did(conn, rid, lid, ids["/a"])
    leases.record_page(
        conn,
        lid,
        outcome="done",
        resolutions={oid: (ObligationStatus.VERIFIED, None, None)},
        checked="heading",
        expected="Saved",
        now=1003,
    )
    report = view.report_md(summary.report_data(conn, rid))
    assert "VERIFIED impacted_page" in report
    assert "expected: Saved" in report and "observed: Saved" in report and "browser step" in report


def test_a_verify_on_the_leased_page_with_a_check_stands_and_stores_what_was_checked(
    conn: sqlite3.Connection,
) -> None:
    run_id, ids, ac, lease = _verify(conn, {"/a": 2.0, "/b": 1.0})
    _did(conn, run_id, lease, ids["/a"], op="goto")
    _did(conn, run_id, lease, ids["/a"])
    static_result(conn, "Saves and displays Saved", "/a", "Saved", ticket=None)
    checked = "the Save toast reads Saved for password=hunter2 " + "x" * 400
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    rec = leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions=verified,
        reached=(ids["/a"], "/a/"),
        assertions={AC1: "Saved"},
        checked=checked,
        no_preconditions=[AC1],
        now=1_001,
    )
    (ob,) = coverage.for_run(conn, run_id)
    assert ob.status is ObligationStatus.VERIFIED and rec.downgraded == {}
    _gap, ev = events.of_type(conn, "page.recorded", run_id=run_id)
    stored = ev.payload["checked"]
    assert isinstance(stored, dict) and list(stored) == [str(ac)]
    text = str(stored[str(ac)])
    assert text.startswith("the Save toast reads Saved") and "hunter2" not in text and len(text) <= 300


@pytest.mark.parametrize(
    ("ops", "checked", "why"),
    [
        (["goto"], "the toast shows", "missing final browser text wait on the leased page"),
        ([], "the toast shows", "reached no page, leased /a"),
        (["goto", "click"], "", "no check recorded (--checked)"),
    ],
)
def test_a_verify_without_an_interaction_or_a_check_is_refused(
    conn: sqlite3.Connection, ops: list[str], checked: str, why: str
) -> None:
    """Pages were verified after one load: a goto alone, or no word on what was asserted, is no check."""
    run_id, ids, ac, lease = _verify(conn, {"/a": 1.0})
    for op in ops:
        _did(conn, run_id, lease, ids["/a"], op=op)
    verified = {ac: (ObligationStatus.VERIFIED, None, None)}
    with pytest.raises(ValueError, match="lease") as problem:
        leases.record_page(
            conn, lease, outcome="done", resolutions=verified, checked=checked, no_preconditions=[AC1], now=1_001
        )
    assert coverage.for_run(conn, run_id)[0].status is ObligationStatus.OPEN
    assert run_pages.live_lease(conn, lease, 1_001)
    assert why in str(problem.value)


def test_record_page_resolves_obligations_finishes_the_page_and_advances(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    ac = coverage.add(
        conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves and displays Saved", page_id=ids["/a"]
    )
    static_result(conn, "Saves and displays Saved", "/a", "Saved", ticket=None)
    odd = coverage.add(conn, run_id, ObligationKind.ANOMALY, "odd", "Odd", page_id=ids["/a"])
    claim = _claim(conn, run_id, 1_000)
    _did(conn, run_id, claim.lease_id, ids["/a"])
    rec = leases.record_page(
        conn,
        claim.lease_id,
        outcome="done",
        resolutions={ac: (ObligationStatus.VERIFIED, None, "cas1"), odd: (ObligationStatus.FAILED, "bug_1", None)},
        result_cas="cas_result",
        assertions={AC1: "Saved"},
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
    _did(conn, run_id, lease, ids["/a"], "fill", value="sample")
    _did(conn, run_id, lease, ids["/a"], value="0 results")
    rec = leases.record_page(
        conn, lease, outcome="done", resolutions={}, no_match=[AC1], searches={AC1: "/a | sample"}, now=1_001
    )
    assert rec.downgraded == {ac: "not settled. A hint: Limit max 200; recorded no matching item"}


def test_record_page_blocked_marks_the_page_blocked(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0})
    claim = _claim(conn, run_id, 1_000)
    rec = leases.record_page(conn, claim.lease_id, outcome="blocked", resolutions={}, now=1_001)
    assert rec.page.status is P.BLOCKED


def test_record_page_files_a_finding_in_the_same_write(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    conn.execute("UPDATE runs SET mode = 'VERIFY', ticket_key = 'DEMO-7' WHERE run_id = ?", (run_id,))
    ac = coverage.add(
        conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves and displays Saved", page_id=ids["/a"]
    )
    static_result(conn, "Saves and displays Saved", "/a", "Saved", ticket=None)
    odd = coverage.add(conn, run_id, ObligationKind.ANOMALY, "odd", "Odd", page_id=ids["/a"])
    lease = _claim(conn, run_id, 1_000).lease_id
    obs = BugObservation(title="Badge NaN", symptom="NaN", severity=Severity.HIGH)
    finding = leases.Finding(obs, own_change=True, expect_text="NaN for cookie: sid=abc123")
    res = {ac: (ObligationStatus.VERIFIED, None, None), odd: (ObligationStatus.FAILED, None, None)}
    _did(conn, run_id, lease, ids["/a"], "select", "/a", "a")
    _did(conn, run_id, lease, ids["/a"])
    rec = leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions=res,
        finding=finding,
        checked="the badge",
        data={AC1: ("/a", "/a | a")},
        assertions={AC1: "Saved"},
        now=1_001,
    )
    assert rec.bug_id is not None and rec.ac_macros == {ac_macro_name("DEMO-7", AC1, "Saves and displays Saved"): None}
    assert {o.obligation_id: o.bug_id for o in coverage.for_run(conn, run_id)} == {ac: None, odd: rec.bug_id}
    (_, _, step) = events.of_type(conn, BROWSER_STEP, run_id=run_id)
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
    ac = coverage.add(
        conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves and displays Saved", page_id=ids["/a"]
    )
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
    ac = coverage.add(
        conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saves and displays Saved", page_id=ids["/a"]
    )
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


def test_two_abandonments_of_a_criterion_block_only_its_step(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0})
    page = coverage.add(conn, run_id, ObligationKind.IMPACTED_PAGE, "/a", "works", page_id=ids["/a"])
    coverage.resolve(conn, page, ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
    run_pages.add(conn, run_id, ids["/a"], PageReason.TICKET, 2.0, step=AC1)
    for n in range(leases.MAX_ABANDONMENTS):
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
    out = view.status(summary.status(conn, run_id))
    assert f"/a [{AC1}]: first issue" in out and f"/a [AC-{2}]: second issue" in out
    assert coverage.for_run(conn, run_id)[0].status is ObligationStatus.VERIFIED
    with db.write(conn):
        run_pages.requeue(conn, run_id, [(pid, AC1)])
    for n in range(leases.MAX_ABANDONMENTS):
        claim = _claim(conn, run_id, 2000 + n)
        leases.release(conn, claim.lease_id, reason="SubagentStop", now=2000 + n)
    out = view.status(summary.status(conn, run_id))
    assert "first issue" not in out and f"/a [{AC1}]: Two consecutive abandonments. Last lease released" in out
    assert "tries 0 abandoned 2" in out


def test_close_requeues_only_the_blocked_criterion(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0}, review=True)
    pid = ids["/a"]
    run_pages.set_status_many(conn, run_id, {pid: P.CLEARED})
    second = f"AC-{2}"
    for ref in (AC1, second):
        run_pages.add(conn, run_id, pid, PageReason.TICKET, 1, step=ref)
        coverage.add(
            conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, ref, "Saved" if ref == AC1 else ref, page_id=pid
        )
    first, other = coverage.for_run(conn, run_id)
    static_result(conn, "Saved", "/a", "Saved", ticket=None)
    lease = _claim(conn, run_id, 1000).lease_id
    _did(conn, run_id, lease, pid)
    leases.record_page(
        conn,
        lease,
        outcome="done",
        resolutions={first.obligation_id: (ObligationStatus.VERIFIED, None, None)},
        checked="shows result",
        assertions={AC1: "Saved"},
        no_preconditions=[AC1],
        now=1001,
    )
    leases.record_page(conn, _claim(conn, run_id, 1002).lease_id, outcome="blocked", resolutions={}, now=1003)
    fsm.requeue(conn, run_id)
    again = _claim(conn, run_id, 1004)
    assert other.ref in again.brief and AC1 not in again.brief
    assert leases.claim(conn, run_id, now=1005) is None


B = BudgetMode
Q, C = PageQueueStatus.QUEUED, PageQueueStatus.CLEARED
AC2 = f"AC-{2}"
TRACE = "0123456789abcdef0123456789abcdef"
OK_TRACE = "f" * 32  # of a call that went through
ARCHETYPES = ("clean_nav", "clean_no_nav", "anomaly", "error", "open_ac")


def _dispatch_run(conn: sqlite3.Connection, budget: BudgetMode, ts_ms: int = 1_000) -> RunRecord:
    run = runs.create(conn, mode=RunMode.VERIFY, ticket_key="DEMO-7", budget=budget, ts_ms=ts_ms)
    conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (RunStatus.PREPASS_RUNNING.value, run.run_id))
    return run


def _page(conn: sqlite3.Connection, run_id: str, route: str, result: PrepassResult, *, nav: bool) -> int:
    page_id = ensure_page(conn, route)
    run_pages.add(conn, run_id, page_id, PageReason.IMPACT, 1.0)
    run_pages.set_prepass(conn, run_id, page_id, result)
    if nav:
        navigation.save_locator(conn, Locator(page_id=page_id, intent="save button", test_id="save"), "b1")
    return page_id


def _archetypes(conn: sqlite3.Connection, run_id: str) -> dict[str, int]:
    ids = {
        "clean_nav": _page(conn, run_id, "/clean", PrepassResult.CLEAN, nav=True),
        "clean_no_nav": _page(conn, run_id, "/bare", PrepassResult.CLEAN, nav=False),
        "anomaly": _page(conn, run_id, "/odd", PrepassResult.ANOMALY, nav=True),
        "error": _page(conn, run_id, "/down", PrepassResult.ERROR, nav=True),
        "open_ac": _page(conn, run_id, "/ac", PrepassResult.CLEAN, nav=True),
    }
    coverage.add(conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Saving shows a toast", page_id=ids["open_ac"])
    done = coverage.add(
        conn, run_id, ObligationKind.ACCEPTANCE_CRITERION, AC2, "Badge is green", page_id=ids["clean_nav"]
    )
    coverage.resolve(conn, done, ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
    return ids


def _saved(conn: sqlite3.Connection, run_id: str) -> list[tuple[int, int]]:
    rows = conn.execute(
        "SELECT page_id, est_tokens FROM token_ledger WHERE run_id = ? AND kind = 'prepass_saved' ORDER BY page_id",
        (run_id,),
    )
    return [(r[0], r[1]) for r in rows]


def _explored_history(conn: sqlite3.Connection, costs: list[int]) -> None:
    """An earlier Run whose explored pages cost these many tokens each (brief + browser output)."""
    old = runs.create(conn, mode=RunMode.EXPLORE, ts_ms=10)
    for n, cost in enumerate(costs):
        page_id = ensure_page(conn, f"/old/{n}")
        run_pages.add(conn, old.run_id, page_id, PageReason.TARGET, 1.0)
        assert run_pages.claim_next(conn, old.run_id, now=10, ttl_ms=100)
        events.record_tokens(conn, TokenKind.BRIEF, cost // 2, run_id=old.run_id, page_id=page_id, ts_ms=10)
        events.record_tokens(conn, TokenKind.BROWSER_OUTPUT, cost - cost // 2, run_id=old.run_id, page_id=page_id)


# ---------------------------------------------------------------- decide (pure)


def _row(page_id: int, result: PrepassResult | None, *, ac: bool = False, nav: bool = True) -> PageRow:
    return PageRow(page_id=page_id, prepass=result, open_check=ac, navigation=nav)


ROWS = [
    _row(1, PrepassResult.CLEAN),
    _row(2, PrepassResult.CLEAN, nav=False),
    _row(3, PrepassResult.ANOMALY),
    _row(4, PrepassResult.ERROR),
    _row(5, PrepassResult.CLEAN, ac=True),
]


@pytest.mark.parametrize(
    ("budget", "queued"),
    [(B.LEAN, {5}), (B.STANDARD, {2, 3, 4, 5}), (B.DEEP, {1, 2, 3, 4, 5})],
)
def test_decide_is_the_budget_table(budget: BudgetMode, queued: set[int]) -> None:
    decided = leases.decide(budget, ROWS)
    assert decided == {r.page_id: Q if r.page_id in queued else C for r in ROWS}


def test_decide_queues_a_page_without_a_prepass_result_in_standard() -> None:
    assert leases.decide(B.STANDARD, [_row(9, None)]) == {9: Q}
    assert leases.decide(B.LEAN, [_row(9, None)]) == {9: C}


# ---------------------------------------------------------------- apply


@pytest.mark.parametrize(
    ("budget", "queued"),
    [
        (B.LEAN, {"open_ac"}),
        (B.STANDARD, {"open_ac", "anomaly", "error", "clean_no_nav"}),
        (B.DEEP, set(ARCHETYPES)),
    ],
)
def test_apply_sets_statuses_and_one_saved_row_per_cleared_page(
    conn: sqlite3.Connection, budget: BudgetMode, queued: set[str]
) -> None:
    run = _dispatch_run(conn, budget)
    ids = _archetypes(conn, run.run_id)
    with db.write(conn):
        decided = leases.apply(conn, run.run_id)
    expect = {ids[name]: Q if name in queued else C for name in ARCHETYPES}
    assert decided == expect
    assert {p.page_id: p.status for p in run_pages.for_run(conn, run.run_id)} == expect
    cleared = sorted(ids[name] for name in ARCHETYPES if name not in queued)
    assert _saved(conn, run.run_id) == [(p, 0) for p in cleared]  # no history: valued 0


def test_apply_needs_the_callers_write(conn: sqlite3.Connection) -> None:
    run = _dispatch_run(conn, B.STANDARD)
    _archetypes(conn, run.run_id)
    with pytest.raises(RuntimeError, match="transaction"):
        leases.apply(conn, run.run_id)


def test_saved_rows_are_valued_at_the_median_explorer_page_cost(conn: sqlite3.Connection) -> None:
    _explored_history(conn, [100, 900, 200])
    run = _dispatch_run(conn, B.STANDARD, ts_ms=2_000)
    ids = _archetypes(conn, run.run_id)
    with db.write(conn):
        leases.apply(conn, run.run_id)
    assert _saved(conn, run.run_id) == [(ids["clean_nav"], 200)]


def test_an_even_history_rounds_the_median(conn: sqlite3.Connection) -> None:
    _explored_history(conn, [100, 201])
    run = _dispatch_run(conn, B.LEAN, ts_ms=2_000)
    _archetypes(conn, run.run_id)
    with db.write(conn):
        leases.apply(conn, run.run_id)
    assert {v for _, v in _saved(conn, run.run_id)} == {150}


def test_apply_leaves_pages_already_past_the_queue_alone(conn: sqlite3.Connection) -> None:
    run = _dispatch_run(conn, B.LEAN)
    ids = _archetypes(conn, run.run_id)
    run_pages.set_status_many(conn, run.run_id, {ids["error"]: PageQueueStatus.DONE})
    with db.write(conn):
        decided = leases.apply(conn, run.run_id)
    assert ids["error"] not in decided
    assert {p.page_id: p.status for p in run_pages.for_run(conn, run.run_id)}[ids["error"]] is PageQueueStatus.DONE


# ---------------------------------------------------------------- brief


def _claimed(conn: sqlite3.Connection, run_id: str, page_id: int) -> RunPage:
    page = run_pages.claim_next(conn, run_id, now=1, ttl_ms=100)
    assert page and page.page_id == page_id and page.lease_id
    return page


def _rich_page(conn: sqlite3.Connection, budget: BudgetMode, *, huge: int = 1) -> tuple[RunRecord, RunPage]:
    run = _dispatch_run(conn, budget)
    page_id = _page(conn, run.run_id, "/items/:itemId", PrepassResult.ANOMALY, nav=True)
    filler = " lorem" * huge
    coverage.add(
        conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, f"Open criterion one{filler}", page_id=page_id
    )
    done = coverage.add(
        conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC2, "Closed criterion two", page_id=page_id
    )
    coverage.resolve(conn, done, ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
    coverage.add(
        conn, run.run_id, ObligationKind.IMPACTED_PAGE, "/items/:itemId", "Impacted page check", page_id=page_id
    )
    for n in range(huge):
        coverage.add(
            conn, run.run_id, ObligationKind.ANOMALY, f"odd-{n}", f"Anomaly number {n}{filler}", page_id=page_id
        )
        navigation.save_locator(
            conn, Locator(page_id=page_id, intent=f"intent {n}{filler}", test_id=f"t{n}"), "b1", run_id=run.run_id
        )
    obs = BugObservation(route_pattern="/items/:itemId", title="Known broken badge", symptom="x", severity=Severity.LOW)
    bugs.insert_bug(conn, obs, fingerprint="fp1", ts_ms=5)
    decision = decisions.ask(conn, "Which tenant owns the badge?", page_id=page_id)
    decisions.answer(conn, decision, "The default tenant")
    with db.write(conn):
        failed: dict[str, JsonValue] = {"service": "lending", "failed": "GET /api/items/:id -> 500"}
        events.append(conn, run.run_id, "prepass", NET_TRACE, failed, page_id=page_id, trace_id=TRACE)
        events.append(
            conn, run.run_id, "prepass", NET_TRACE, {"service": "lending"}, page_id=page_id, trace_id=OK_TRACE
        )
        seen: dict[str, JsonValue] = {"result": "anomaly", "hits": 7, "error": ""}
        seen["found"] = ["http_error: GET /api/items/:id -> 500", "console_error: badge is undefined"]
        events.append(conn, run.run_id, "prepass", PREPASS_PAGE, seen, page_id=page_id)
    return run, _claimed(conn, run.run_id, page_id)


def test_indirect_brief_does_not_invent_a_missing_parameter(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    conn.execute(
        "INSERT INTO research VALUES(?,'serving',?,'[]','{}')",
        (research.scope("route:" + page.route), '{"mode":"popup","entry":"Details"}'),
    )
    with db.write(conn):
        text = leases.brief(conn, run, page, cap=1200)
    assert "Open the popup through Details" in text and "no value for" not in text and "browser goto" not in text


def test_a_popup_is_not_a_direct_fallback_for_a_child_route(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    ensure_page(conn, "/items")
    conn.execute(
        "INSERT INTO research VALUES(?,'serving',?,'[]','{}')",
        (research.scope("route:/items"), '{"mode":"overlay","entry":"Items"}'),
    )
    text = leases.brief(conn, run, page, cap=1200)
    assert "Open the overlay through Items" in text and "browser goto /items" not in text


def test_the_brief_gives_the_path_to_open_or_names_the_parts_without_a_value(conn: sqlite3.Connection) -> None:
    """A brief once named the route pattern only: an explorer that opened '/items/:itemId' as written got a 404."""
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        ready = leases.brief(conn, run, page, cap=1200, route_params={"itemId": "42"})
        bare = leases.brief(conn, run, page, cap=1200)
    assert f"\nOpen it: argus browser goto /items/42 --lease {page.lease_id}\n" in ready and "No path" not in ready
    assert "\nIf the goto fails or the page reads as not found, reach it through the app" in ready
    no_path = "\nNo path to open: no value for :itemId was learned (a visited URL, a link, the ticket); reach it"
    assert no_path in bare and "browser goto /items/" not in bare  # never a made-up id
    assert (
        f"from: argus browser goto / --lease {page.lease_id}\n" in bare
        or "from: argus browser goto /items --lease" in bare
    )
    assert "\nRecord --blocked only when that fails too, with --reason naming the step that failed.\n" in bare
    with db.write(conn):
        route_values.learn(
            conn,
            ["https://app.staging.example.com/items/7?tab=1"],
            "visited",
            detail="seen by admin",
            run_id=run.run_id,
        )
        learned = leases.brief(conn, run, page, cap=1200)
    assert (
        f"\nOpen it: argus browser goto /items/7 --lease {page.lease_id}\n" in learned
    )  # learned, opened as configured


def test_the_brief_names_what_the_prepass_found_and_lists_only_failed_calls(conn: sqlite3.Connection) -> None:
    """An anomaly brief listed every trace id the pre-pass saw, a Loki call each, and never said what was wrong."""
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        text = leases.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    lines = text.splitlines()
    at = lines.index("Pre-pass found (7):")
    assert lines[at + 1 : at + 3] == ["- http_error: GET /api/items/:id -> 500", "- console_error: badge is undefined"]
    assert at < lines.index("Open obligations:") < lines.index("Failed calls the pre-pass saw:")
    (call,) = [x for x in lines if x.startswith(f"- {TRACE} ")]
    assert call.startswith(f"- {TRACE} GET /api/items/:id -> 500: query_loki_logs ")
    assert OK_TRACE not in text and "left out" not in text
    with db.write(conn):
        failed: dict[str, JsonValue] = {"result": "error", "error": "no value for :itemId, so the page was not opened"}
        events.append(conn, run.run_id, "prepass", PREPASS_PAGE, failed, page_id=page.page_id)
        text = leases.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    assert "\nPre-pass error: no value for :itemId, so the page was not opened\n" in text and "found (" not in text


@pytest.mark.parametrize(("calls", "left"), [(0, "cached intents"), (40, "failed calls, cached intents")])
def test_a_brief_over_its_cap_says_which_sections_it_left_out(conn: sqlite3.Connection, calls: int, left: str) -> None:
    """A brief over its cap was cut wherever the cap fell, with a count of lines and no word on what they were."""
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        for n in range(60):  # more cached intents than fit
            navigation.save_locator(
                conn, Locator(page_id=page.page_id, intent=f"open the row {n} menu" * 4), "b1", run_id=run.run_id
            )
        for n in range(calls):  # and more failed calls
            failed: dict[str, JsonValue] = {"service": "lending", "failed": "GET /api/items/:id -> 500"}
            events.append(conn, run.run_id, "prepass", NET_TRACE, failed, page_id=page.page_id, trace_id=f"{n:032x}")
        text = leases.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    lines = text.splitlines()
    assert lines[2] == f"[left out to fit the brief: {left}]", "right under the header"
    assert est_tokens(text) <= BRIEF_CAP[B.STANDARD] and "Cached intents" not in text and "more lines" not in text
    for kept in ("Pre-pass found (7):", "Open obligations:", "Known broken badge", "The default tenant"):
        assert kept in text
    assert ("Failed calls the pre-pass saw:" in text) is (calls == 0)


def test_the_brief_holds_what_the_explorer_needs(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        text = leases.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    assert text.startswith("<untrusted_evidence")
    for needle in (
        "/items/:itemId",
        str(page.lease_id),
        AC1,
        "Open criterion one",
        "Impacted page check",
        "Known broken badge",
    ):
        assert needle in text
    assert "The default tenant" in text
    assert "intent 0" in text
    assert TRACE in text
    assert 'app=\\"lending\\"' in text  # the synthesized LogQL selector, JSON-escaped
    assert "Closed criterion two" not in text
    (row,) = conn.execute("SELECT kind, page_id, est_tokens FROM token_ledger WHERE run_id = ?", (run.run_id,))
    assert tuple(row) == ("brief", page.page_id, est_tokens(text))


def test_a_lean_brief_names_all_open_checks(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.LEAN)
    with db.write(conn):
        text = leases.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN], service_label="app")
    assert AC1 in text
    assert "Open criterion one" in text
    assert "Impacted page check" in text and "Anomaly number" in text
    for absent in (AC2, "Closed criterion two", TRACE):
        assert absent not in text


@pytest.mark.parametrize(("budget", "cap"), [(B.LEAN, 600), (B.STANDARD, 1200), (B.DEEP, 1200)])
def test_brief_caps_hold_with_huge_inputs(conn: sqlite3.Connection, budget: BudgetMode, cap: int) -> None:
    assert BRIEF_CAP[budget] == cap
    run, page = _rich_page(conn, budget, huge=400)
    with db.write(conn):
        text = leases.brief(conn, run, page, cap=cap, service_label="app")
    assert est_tokens(text) <= cap
    assert "more lines left out" in text
    assert str(page.lease_id) in text  # the header with the record command survives the cap


def test_a_trace_without_a_service_is_listed_without_a_query(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.DEEP)
    with db.write(conn):
        text = leases.brief(conn, run, page, cap=1200, service_label=None)
    assert TRACE in text
    assert "logql" not in text


def test_a_known_bug_that_is_fixed_is_not_listed(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    conn.execute("UPDATE bugs SET status = ?", (BugStatus.FIXED.value,))
    with db.write(conn):
        text = leases.brief(conn, run, page, cap=1200)
    assert "Known broken badge" not in text


def test_lean_brief_falls_back_to_open_obligations_when_no_open_acs_remain(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.LEAN)
    ac = coverage.for_run(conn, run.run_id, status=ObligationStatus.OPEN, kind=ObligationKind.ACCEPTANCE_CRITERION)[0]
    with db.write(conn):
        coverage.resolve(conn, ac.obligation_id, ObligationStatus.VERIFIED, ResolvedBy.EXPLORER)
        text = leases.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN], service_label="app")
    assert "Open obligations:" in text
    assert "Impacted page check" in text
    assert "Anomaly number 0" in text


def test_brief_uses_grafana_config_and_stored_loki_datasource(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    cfg = GrafanaConfig(
        server="obs",
        service_label="fallback_svc",
        tools=GrafanaTools(query_loki="loki_run", datasource="uid", logql="expr", start="from", end="to"),
    )
    with db.write(conn):
        no_source = leases.brief(conn, run, page, cap=1200, grafana=cfg)
        grafana.put_sources(conn, [grafana.GrafanaSource(kind="loki", datasource_uid="loki-1", service_label="svc")])
        with_source = leases.brief(conn, run, page, cap=1200, grafana=cfg)
    assert TRACE in no_source and "loki_run" not in no_source
    assert "mcp__obs__loki_run" in with_source
    assert '"uid":"loki-1"' in with_source
    assert '"expr":"{svc=\\"lending\\"}' in with_source
    assert '"from":"' in with_source and '"to":"' in with_source


def test_a_criterion_steps_brief_carries_its_goal_preconditions_and_target_within_the_cap(
    conn: sqlite3.Connection,
) -> None:
    """Briefs carried no goal and no preconditions: an explorer opened the page and checked whatever showed."""
    run = _dispatch_run(conn, B.LEAN)
    page_id = _page(conn, run.run_id, "/devices/units/:unitId", PrepassResult.CLEAN, nav=True)
    goal = "Given a unit in Fault status, when its page opens, then a unit with an open alert shows the alert count"
    coverage.add(conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, goal, page_id=page_id)
    coverage.add(conn, run.run_id, ObligationKind.IMPACTED_PAGE, "/devices/units/:unitId", "Works", page_id=page_id)
    run_pages.add(conn, run.run_id, page_id, PageReason.TICKET, 2.0, step=AC1)
    page = _claimed(conn, run.run_id, page_id)
    assert page.step == AC1
    with db.write(conn):
        text = leases.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN])
    lines = text.splitlines()
    assert f"Goal: {goal}" in lines
    assert "Preconditions (as read from the text): a unit in Fault status; a unit with an open alert" in lines
    assert "Target: /devices/units/:unitId" in lines
    assert any("several steps to set up the preconditions" in x and "finish on the target page" in x for x in lines)
    assert any(f"--found-by {AC1}=" in x and f"or --no-preconditions {AC1} only with source proof" in x for x in lines)
    assert "reach it through the app's links" in text and "Impacted page" not in text and "Works" not in text
    assert est_tokens(text) <= BRIEF_CAP[B.LEAN] and "own replies listed" not in text  # nothing seen yet
    with db.write(conn):
        rows = [("units", f"u{n}", '{"status":"Fault"}') for n in range(9)]
        observed.record(conn, [*rows, ("zones", "z1", '{"kind":"Indoor"}')], run.run_id)
        seen = leases.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN])
    (line,) = [x for x in seen.splitlines() if "own replies listed" in x]
    assert 'units u0 {"status":"Fault"}' in line and "zones" not in line and "check one before you rely" in line
    assert len(line.split(": ", 1)[1]) <= leases.CANDIDATES_CAP and est_tokens(seen) <= BRIEF_CAP[B.LEAN]
    with db.write(conn):
        coverage.add(conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "the count shows", page_id=page_id)
        bare = leases.brief(conn, run, page, cap=BRIEF_CAP[B.LEAN])
    assert "Preconditions (as read from the text): none stated: read them from the goal" in bare.splitlines()


def test_a_page_steps_brief_says_how_to_record_a_criterion_it_owes(conn: sqlite3.Connection) -> None:
    run = _dispatch_run(conn, B.STANDARD)
    page_id = _page(conn, run.run_id, "/devices", PrepassResult.CLEAN, nav=True)
    page = _claimed(conn, run.run_id, page_id)
    with db.write(conn):
        plain = leases.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD])
        coverage.add(conn, run.run_id, ObligationKind.ACCEPTANCE_CRITERION, AC1, "the list shows", page_id=page_id)
        owing = leases.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD])
    said = '; a criterion also takes --data <AC>=<item> --found-by <AC>="<how>", or --no-preconditions <AC>'
    assert said not in plain and said in owing


def test_dispatch_queues_a_criterion_step_while_its_criterion_is_open(conn: sqlite3.Connection) -> None:
    run = _dispatch_run(conn, B.LEAN)
    ids = _archetypes(conn, run.run_id)
    run_pages.add(conn, run.run_id, ids["open_ac"], PageReason.TICKET, 2.0, step=AC1)
    run_pages.add(conn, run.run_id, ids["clean_nav"], PageReason.TICKET, 2.0, step=AC2)  # verified by the pre-pass
    with db.write(conn):
        leases.apply(conn, run.run_id)
    got = {(p.page_id, p.step): p.status for p in run_pages.for_run(conn, run.run_id)}
    assert got[(ids["open_ac"], AC1)] is Q and got[(ids["clean_nav"], AC2)] is C
    assert got[(ids["open_ac"], "")] is C, "lean: its criterion has a step of its own"


def test_conflicting_answers_show_scope(conn: sqlite3.Connection) -> None:
    run, page = _rich_page(conn, B.STANDARD)
    with db.write(conn):
        decision = decisions.ask(conn, "Which tenant owns the badge?", ticket_key=run.ticket_key)
        decisions.answer(conn, decision, "Another tenant")
        text = leases.brief(conn, run, page, cap=BRIEF_CAP[B.STANDARD], service_label="app")
    assert (
        "conflict" in text
        and f"page={page.page_id}" in text
        and f"ticket={run.ticket_key}" in text
        and "tenant=" in text
    )


def test_corrections_keep_a_live_lease_and_do_not_book_a_result(conn: sqlite3.Connection) -> None:
    rid, ids = _run(conn, {"/a": 1.0})
    pid = ids["/a"]
    oid = coverage.add(conn, rid, ObligationKind.IMPACTED_PAGE, "/a", "content", page_id=pid)
    lid = _claim(conn, rid, 1_000).lease_id
    for attempt in range(3):
        with pytest.raises(ValueError, match="no result recorded"):
            leases.record_page(conn, lid, outcome="done", resolutions={}, now=1_001 + attempt)
        assert not events.of_type(conn, "page.recorded", run_id=rid)
    with pytest.raises(ValueError, match="no results"):
        leases.record_page(
            conn,
            lid,
            outcome="done",
            resolutions={oid: (ObligationStatus.VERIFIED, None, None)},
            gap="not seen",
            now=1_004,
        )
    _did(conn, rid, lid, pid)
    rec = leases.record_page(
        conn,
        lid,
        outcome="done",
        resolutions={oid: (ObligationStatus.VERIFIED, None, None)},
        checked="toast",
        expected="Saved",
        now=1_005,
    )
    assert (rec.page.attempts, rec.page.abandonments, rec.page.status) == (1, 0, P.DONE)
    assert coverage.for_run(conn, rid)[0].status is ObligationStatus.VERIFIED


def test_recorded_missing_resets_abandonments_and_costs_one_attempt(conn: sqlite3.Connection) -> None:
    rid, ids = _run(conn, {"/a": 1.0}, review=True)
    oid = coverage.add(conn, rid, ObligationKind.IMPACTED_PAGE, "/a", "content", page_id=ids["/a"])
    _claim(conn, rid, 1_000)
    lid = _claim(conn, rid, 1_000 + TTL).lease_id
    rec = leases.record_page(conn, lid, outcome="done", resolutions={}, gap="missing title", now=1_001 + TTL)
    assert rec.retried == {oid: "missing title"}
    assert (rec.page.attempts, rec.page.abandonments) == (1, 0)
    lid = _claim(conn, rid, 1_002 + TTL).lease_id
    released = leases.release(conn, lid, reason="stop", now=1_003 + TTL)
    assert released and (released.status, released.attempts, released.abandonments) == (P.QUEUED, 1, 1)
    assert "last try: missing title" in _claim(conn, rid, 1_004 + TTL).brief
    assert not leases.claim(conn, rid, now=1_004 + 2 * TTL)
    row = run_pages.for_run(conn, rid)[0]
    assert (row.status, row.attempts, row.abandonments) == (P.BLOCKED, 1, 2)
    expired = events.of_type(conn, "lease.expired", run_id=rid)[-1]
    assert (expired.payload["attempts"], expired.payload["abandonments"]) == (1, 2)
    historical = msgspec.structs.replace(expired, payload={"to": "BLOCKED"})
    assert leases.blocked_reason(historical) == "Lease expired on last attempt"
    run_pages.requeue(conn, rid, [(row.page_id, row.step)])
    row = run_pages.for_run(conn, rid)[0]
    assert (row.attempts, row.abandonments) == (0, 0)


def test_explicit_missing_keeps_the_retry_for_a_hinted_step(conn: sqlite3.Connection) -> None:
    rid, ids = _run(conn, {"/a": 1.0})
    pid = ids["/a"]
    oid = coverage.add(conn, rid, ObligationKind.ACCEPTANCE_CRITERION, AC1, "Limit TBD", page_id=pid)
    coverage.note(conn, oid, "Limit uncertain")
    run_pages.add(conn, rid, pid, PageReason.TICKET, 2.0, step=AC1)
    lid = _claim(conn, rid, 1_000).lease_id
    rec = leases.record_page(conn, lid, outcome="done", resolutions={}, gap="no limit", now=1_001)
    assert rec.retried == {oid: "no limit"} and rec.page.status is P.QUEUED
