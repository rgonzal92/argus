"""engine/build_change.py: the app serves another Build than the Run's (spec 6.7). During the pre-pass the Run
starts over on it, by itself once per Run and else after a human's yes. After the pre-pass the Run goes on, and
it cannot pass on results from two Builds. Every test tells `seen` one fact: the Build the app serves now."""

import sqlite3

import pytest

import sweep_support as logs
import test_fsm as machine
import test_leases as leased
import test_prepass as pre
from argus.core.enums import (
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PageReason,
    PrepassResult,
    ResolvedBy,
    RunStatus,
)
from argus.core.models import JsonValue
from argus.engine import build_change, fsm, leases, prepass, unverified
from argus.engine import decisions as policy
from argus.engine.ports import EnvReport, PageOutcome
from argus.store import coverage, db, decisions, events, research, run_pages, runs
from twin_workspace import reusable_check

S, K, OB, Q = RunStatus, ObligationKind, ObligationStatus, PageQueueStatus
KEY, AC1, AC2 = pre.KEY, pre.AC1, pre.AC2


def _seen(conn: sqlite3.Connection, run_id: str, build: str | None) -> bool:
    with db.write(conn):
        return build_change.seen(conn, run_id, build, db.now_ms())


def _changes(conn: sqlite3.Connection, run_id: str) -> list[object]:
    return [e.payload for e in events.of_type(conn, build_change.CHANGED, run_id=run_id)]


# ---------------------------------------------------------------- no change


def test_the_runs_own_build_or_one_that_could_not_be_read_changes_nothing(conn: sqlite3.Connection) -> None:
    run_id, ids = pre._run(conn, {"/dashboard": 1.0}, build="a")
    pre._record(conn, run_id, ids["/dashboard"])
    before = pre._log(conn, run_id)
    assert _seen(conn, run_id, "a") and _seen(conn, run_id, None)
    assert (pre._get(conn, run_id).build, pre._log(conn, run_id)) == ("a", before)
    assert run_pages.for_run(conn, run_id)[0].prepass is PrepassResult.CLEAN


def test_a_run_that_does_not_exist_is_refused(conn: sqlite3.Connection) -> None:
    with pytest.raises(fsm.FsmError, match="no run run_none"):
        _seen(conn, "run_none", "a")


def test_the_first_build_a_prepass_reads_is_the_runs(conn: sqlite3.Connection) -> None:
    run_id, _ = pre._run(conn, {"/dashboard": 1.0})
    assert _seen(conn, run_id, "a")
    assert pre._get(conn, run_id).build == "a" and _changes(conn, run_id) == []
    late, _ = pre._run(conn, {"/items": 1.0}, status=S.EXPLORING)  # after the pre-pass a Build is read, never set
    assert _seen(conn, late, "a")
    assert pre._get(conn, late).build is None and not coverage.for_run(conn, late, kind=K.DRIFT)


# ---------------------------------------------------------------- during the pre-pass


def test_without_review_the_first_build_change_starts_over_by_itself_and_the_second_waits(
    conn: sqlite3.Connection,
) -> None:
    run_id, ids = pre._run(conn, {"/dashboard": 2.0, "/items": 1.0}, build="a")
    pre._record(conn, run_id, ids["/dashboard"])
    assert _seen(conn, run_id, "b")  # nobody is asked
    run = pre._get(conn, run_id)
    assert (run.status, run.build) == (S.PREPASS_RUNNING, "b") and not decisions.open_blocking(conn, KEY, run_id)
    assert [p.prepass for p in run_pages.for_run(conn, run_id)] == [None, None]
    assert set(pre._obligations(conn, run_id).values()) == {OB.OPEN}
    assert not _seen(conn, run_id, "c")  # once per Run
    (asked,) = decisions.open_blocking(conn, None, run_id)
    assert pre._get(conn, run_id).status is S.AWAITING_PLAN_APPROVAL and "from b to c" in asked.question
    assert fsm.next_step(conn, run_id) == f"argus run plan {run_id} --answer {asked.decision_id} <answer>"
    (paused,) = policy.pauses(conn, pre._get(conn, run_id))  # the event says what it is: no reader guesses
    assert (paused["pause"], paused["build"], paused["decision"]) == ("build", "c", asked.decision_id)
    fsm.answer(conn, run_id, asked.decision_id, "yes")  # no --review: the Gate passes on the answer
    assert _seen(conn, run_id, "c") and pre._get(conn, run_id).build == "c"


def test_with_review_a_build_change_waits_then_a_yes_starts_the_prepass_over(conn: sqlite3.Connection) -> None:
    run_id, ids = pre._run(conn, {"/dashboard": 2.0, "/items": 1.0}, build="a", review=True)
    reusable_check(conn, run_id, ids["/dashboard"])
    pre._record(conn, run_id, ids["/dashboard"], PageOutcome(PrepassResult.CLEAN, ac_passed={AC1: "number"}))
    assert pre._obligations(conn, run_id)[(K.IMPACTED_PAGE, "/dashboard")] is OB.VERIFIED
    assert not _seen(conn, run_id, "b")
    assert (pre._get(conn, run_id).status, pre._get(conn, run_id).build) == (S.AWAITING_PLAN_APPROVAL, "a")
    assert [p.prepass for p in run_pages.for_run(conn, run_id)] == [PrepassResult.CLEAN, None]  # kept until a yes
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert (asked.run_id, asked.gate) == (run_id, "plan")
    assert asked.question == (
        "The Build changed from a to b since the Run was planned. Answer `yes` to re-check every page on b"
        f" and reopen what the old Build decided, or run `argus run close --abort {run_id} <reason>`."
    )
    fsm.answer(conn, run_id, asked.decision_id, "yes, continue on b")
    fsm.approve(conn, run_id, "human")  # --review keeps the Gate shut after the answer too
    assert _seen(conn, run_id, "b")
    run = pre._get(conn, run_id)
    assert (run.status, run.build) == (S.PREPASS_RUNNING, "b")
    assert [p.prepass for p in run_pages.for_run(conn, run_id)] == [None, None]
    assert set(pre._obligations(conn, run_id).values()) == {OB.OPEN}
    assert _changes(conn, run_id) == [{"from": "a", "to": "b", "continued": True}]
    assert [t.page_id for t in prepass.pending(conn, run_id)] == [ids["/dashboard"], ids["/items"]]


def _yes(conn: sqlite3.Connection, run_id: str) -> None:
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    fsm.answer(conn, run_id, asked.decision_id, "yes")
    fsm.approve(conn, run_id, "human")


def test_a_yes_counts_for_one_switch_only(conn: sqlite3.Connection) -> None:
    """Back on a Build a human once said yes to: that yes was for an earlier switch, so the Run asks again."""
    run_id, _ = pre._run(conn, {"/dashboard": 1.0}, build="a", review=True)
    for build in ("b", "a"):
        assert not _seen(conn, run_id, build)
        _yes(conn, run_id)
        assert _seen(conn, run_id, build)
    assert not _seen(conn, run_id, "b")
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert "from a to b" in asked.question and pre._get(conn, run_id).build == "a"


def test_a_yes_is_for_the_build_it_names(conn: sqlite3.Connection) -> None:
    run_id, _ = pre._run(conn, {"/dashboard": 1.0}, build="a", review=True)
    assert not _seen(conn, run_id, "b")
    _yes(conn, run_id)
    assert not _seen(conn, run_id, "c")  # deployed again before the pre-pass ran: nobody said yes to c
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert "from a to c" in asked.question and pre._get(conn, run_id).build == "a"


def test_a_yes_to_an_unhealthy_app_on_another_build_is_not_a_yes_to_that_build(conn: sqlite3.Connection) -> None:
    run_id, _ = pre._run(conn, {"/dashboard": 1.0}, build="a", review=True)
    down = EnvReport(build="b", healthy=False, detail="stats is down")
    assert not prepass.apply_env(conn, run_id, down)
    _yes(conn, run_id)  # go on despite the failure
    assert not prepass.apply_env(conn, run_id, down)  # the failure is waved on; the Build is asked about
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert "The Build changed from a to b" in asked.question and pre._get(conn, run_id).build == "a"
    assert [p["pause"] for p in policy.pauses(conn, pre._get(conn, run_id))] == ["env", "build"]


def test_a_refused_build_change_changes_nothing_and_leaves_only_an_abort(conn: sqlite3.Connection) -> None:
    run_id, ids = pre._run(conn, {"/dashboard": 1.0}, build="a", review=True)
    pre._record(conn, run_id, ids["/dashboard"])
    _seen(conn, run_id, "b")
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    fsm.answer(conn, run_id, asked.decision_id, "no")
    fsm.approve(conn, run_id, "human")
    assert fsm.next_step(conn, run_id) == f"argus run close --abort {run_id} <reason>"  # not a pre-pass it refuses
    before = pre._log(conn, run_id)
    with pytest.raises(fsm.FsmError, match="abort"):
        _seen(conn, run_id, "b")
    assert not prepass.apply_env(conn, run_id, EnvReport(None, True))
    assert fsm.next_step(conn, run_id) == f"argus run close --abort {run_id} <reason>"
    with pytest.raises(fsm.FsmError, match="abort"):
        prepass.apply_env(conn, run_id, EnvReport("b", True))
    assert not research.issue(conn, run_id)
    assert fsm.next_step(conn, run_id) == f"argus run close --abort {run_id} <reason>"
    assert (pre._get(conn, run_id).build, pre._log(conn, run_id)) == ("a", before)
    assert run_pages.for_run(conn, run_id)[0].prepass is PrepassResult.CLEAN


def test_a_sign_in_pause_before_a_build_change_does_not_read_as_a_refused_build(conn: sqlite3.Connection) -> None:
    """The human answered the sign-in Ambiguity without a yes-word, then the pre-pass started over on another
    Build. Told apart by its shape, that pause read as a Build a human had refused, and `next:` named an abort."""
    run_id, ids = pre._run(conn, {"/dashboard": 1.0}, build="a")
    signed_out = PageOutcome(PrepassResult.ERROR, error="signed out", auth_expired=True)
    prepass.record(conn, run_id, ids["/dashboard"], signed_out, facts=pre.FACTS)
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    fsm.answer(conn, run_id, asked.decision_id, "signed in again")
    assert _seen(conn, run_id, "b")
    assert [p["pause"] for p in policy.pauses(conn, pre._get(conn, run_id))] == ["sign-in"]
    assert fsm.next_step(conn, run_id) == f"argus run prepass {run_id}"


def test_a_yes_to_a_build_pause_written_before_the_pause_field_still_starts_over(conn: sqlite3.Connection) -> None:
    """A Run in flight when argus was upgraded: its T7 event names no `pause`, so it is read by its shape."""
    run_id, _ = pre._run(conn, {"/dashboard": 1.0}, build="a", review=True)
    with db.write(conn):
        asked = decisions.ask(conn, build_change.question(run_id, "a", "b"), run_id=run_id, gate="plan", blocking=True)
        old: dict[str, JsonValue] = {"build": "b", "decision": asked, "env": None}
        fsm.transition(conn, run_id, S.AWAITING_PLAN_APPROVAL, actor=fsm.PREPASS, payload=old)
    fsm.answer(conn, run_id, asked, "yes")
    fsm.approve(conn, run_id, "human")
    assert _seen(conn, run_id, "b")  # not asked again
    assert pre._get(conn, run_id).build == "b" and pre._log(conn, run_id).count("T7") == 1


def test_starting_over_owes_again_an_unsettled_criterion_with_its_hint(conn: sqlite3.Connection) -> None:
    """The ticket is as unsettled on the new Build: the hint must cap what the next explorer records too."""
    run_id, ids = pre._run(conn, {"/dashboard": 1.0}, build="a")
    hint = f"{unverified.NOT_SETTLED}{unverified.HINTED}Limit: max 200 (V)"
    with db.write(conn):
        other = coverage.add(conn, run_id, K.ACCEPTANCE_CRITERION, AC2, "it saves", page_id=ids["/dashboard"])
        coverage.resolve(conn, other, OB.UNVERIFIED, ResolvedBy.EXPLORER, waiver_reason="no matching item")
        (ac1,) = [o for o in coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION) if o.ref == AC1]
        coverage.note(conn, ac1.obligation_id, hint)  # as the plan left it
        said = unverified.recorded(hint, OB.VERIFIED.value)  # as its explorer's record was capped
        coverage.resolve(conn, ac1.obligation_id, OB.UNVERIFIED, ResolvedBy.EXPLORER, waiver_reason=said)
    assert _seen(conn, run_id, "b")
    found = {
        o.ref: (o.status, o.hint, o.waiver_reason) for o in coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION)
    }
    assert found == {AC1: (OB.OPEN, hint, None), AC2: (OB.OPEN, None, None)}  # what the old Build showed is gone


def test_starting_over_does_not_lift_the_cap_on_a_hinted_criterion(conn: sqlite3.Connection) -> None:
    """Explored and capped on Build a; the pre-pass starts over on b; what the next explorer records is capped too."""
    run_id, ids = leased._run(conn, {"/a": 1.0})
    conn.execute("UPDATE runs SET mode = 'VERIFY', ticket_key = 'DEMO-7', build = 'a' WHERE run_id = ?", (run_id,))
    ac = coverage.add(conn, run_id, K.ACCEPTANCE_CRITERION, AC1, "The limit is TBD", page_id=ids["/a"])
    coverage.note(conn, ac, "not settled. A hint: Limit max 200")
    run_pages.add(conn, run_id, ids["/a"], PageReason.TICKET, 2.0, step=AC1)

    def explore(now: int) -> tuple[leases.Claim, leases.Recorded]:
        claim = leased._claim(conn, run_id, now)
        leased._did(conn, run_id, claim.lease_id, ids["/a"])
        res: leases.Resolutions = {ac: (OB.VERIFIED, None, None)}
        return claim, leases.record_page(
            conn, claim.lease_id, outcome="done", resolutions=res, checked="200", no_preconditions=[AC1], now=now + 1
        )

    assert explore(1_000)[1].downgraded == {ac: "not settled. A hint: Limit max 200; recorded VERIFIED"}
    conn.execute("UPDATE runs SET status = 'PREPASS_RUNNING' WHERE run_id = ?", (run_id,))  # a re-plan since then
    assert _seen(conn, run_id, "b")
    with db.write(conn):  # the pre-pass ran again and dispatched
        run_pages.set_prepass(conn, run_id, ids["/a"], PrepassResult.ANOMALY)
        conn.execute("UPDATE runs SET status = 'DISPATCHED' WHERE run_id = ?", (run_id,))
    claim, rec = explore(2_000)
    assert "Unsettled: not settled. A hint: Limit max 200." in claim.brief
    assert rec.downgraded == {ac: "not settled. A hint: Limit max 200; recorded VERIFIED"}
    (ob,) = [o for o in coverage.for_run(conn, run_id) if o.obligation_id == ac]
    assert ob.status is OB.UNVERIFIED


def test_starting_over_owes_the_sweep_again(conn: sqlite3.Connection) -> None:
    """The sweep answered for the old Build's logs: that answer no longer counts, and the sweep is run again."""
    run_id = machine._run_at(conn, S.EXPLORING)
    pages = [machine._page(conn, run_id, "/dashboard", Q.DONE), machine._page(conn, run_id, "/other", Q.DONE)]
    logs.trace(conn, run_id)
    machine._ob(conn, run_id, K.BACKEND_SWEEP, "backend")
    assert logs.submit(conn, run_id, [[]]) is OB.VERIFIED
    conn.execute("UPDATE runs SET status = 'PREPASS_RUNNING', build = 'a' WHERE run_id = ?", (run_id,))  # re-planned
    assert _seen(conn, run_id, "b")
    with db.write(conn):  # checked and explored again, on b
        conn.execute("UPDATE runs SET status = 'EXPLORING' WHERE run_id = ?", (run_id,))
        run_pages.set_status_many(conn, run_id, dict.fromkeys(pages, Q.DONE))
    assert machine._reasons(conn, "exploration_done", run_id) == ["the backend sweep obligation is OPEN"]
    assert fsm.next_step(conn, run_id) == f"argus run close --sweep {run_id}"


# ---------------------------------------------------------------- after the pre-pass


def test_a_build_change_after_the_prepass_is_logged_and_keeps_the_run_from_passing(
    conn: sqlite3.Connection,
) -> None:
    """Its results come from two Builds: the Run goes on, nobody is asked, and it cannot end PASSED."""
    run_id, _ = pre._run(conn, {"/dashboard": 1.0}, status=S.EXPLORING, build="a")
    assert _seen(conn, run_id, "b") and _seen(conn, run_id, "b")  # seen again: one row
    assert (pre._get(conn, run_id).status, pre._get(conn, run_id).build) == (S.EXPLORING, "a")
    assert _changes(conn, run_id)[0] == {"from": "a", "to": "b", "continued": False}
    assert decisions.open_blocking(conn, KEY, run_id) == []
    (moved,) = coverage.for_run(conn, run_id, kind=K.DRIFT)
    assert (moved.status, moved.waiver_reason) == (OB.UNVERIFIED, unverified.build_moved("a", "b"))


def test_starting_over_on_the_new_build_takes_back_the_row_that_said_two_builds(conn: sqlite3.Connection) -> None:
    """Every result is taken again on one Build, so none of them is mixed; the ticket's own drift row stays."""
    run_id, _ = pre._run(conn, {"/dashboard": 1.0}, status=S.EXPLORING, build="a")
    assert _seen(conn, run_id, "b")  # as close reads it
    assert [o.ref for o in coverage.for_run(conn, run_id, kind=K.DRIFT)] == ["build b"]
    with db.write(conn):  # the ticket changed too, and the Run is back in its pre-pass
        coverage.add(conn, run_id, K.DRIFT, "ticket", "the ticket is as planned")
        conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (S.PREPASS_RUNNING.value, run_id))
    assert _seen(conn, run_id, "b")
    assert pre._get(conn, run_id).build == "b"
    assert [(o.ref, o.status) for o in coverage.for_run(conn, run_id, kind=K.DRIFT)] == [("ticket", OB.OPEN)]


def test_old_sign_in_pause_before_a_switch(conn: sqlite3.Connection) -> None:
    r, _ = pre._run(conn, {"/dashboard": 1.0}, build="a")
    with db.write(conn):
        events.append(conn, r, "prepass", fsm.TRANSITION_EVENT, {"transition": "T7", "build": "a"})
    assert _seen(conn, r, "b")
    assert policy.pauses(conn, pre._get(conn, r))[0]["pause"] == "sign-in"


def test_close_only_fetches_a_known_build(conn: sqlite3.Connection) -> None:
    rid = machine._run_at(conn, RunStatus.EXPLORING)
    run = machine._run(conn, rid)
    assert build_change.check_at_close(conn, run, lambda: pytest.fail("unexpected fetch")) == ""
    runs.set_fields(conn, rid, {"build": "a"})
    run = machine._run(conn, rid)
    assert build_change.check_at_close(conn, run, lambda: None) == ""
