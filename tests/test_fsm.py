"""engine/fsm.py: the transition table of spec section 6.1 (plus T15, replan), transition(), the guards, the
Gates (6.4), QA Status (6.5), advance() and the Run commands."""

import sqlite3
from collections.abc import Callable, Mapping

import pytest
from msgspec.structs import replace

from argus.core.enums import (
    BudgetMode,
    BugStatus,
    DraftAction,
    DraftStatus,
    FixtureStatus,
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
)
from argus.core.models import BugObservation, Fixture, JsonValue, RunRecord
from argus.engine import fsm, triage, unverified
from argus.engine.fsm import TRANSITIONS, FsmError, GuardRefused, IllegalTransition, StaleStatus
from argus.store import bugs, coverage, db, decisions, drafts, events, fixtures, run_pages, runs
from argus.store.pages import ensure_page
from argus.views import run as run_view
from argus.views import tables

S = RunStatus
BEFORE_CLOSED = [s for s in S if s not in (S.CLOSED, S.REPORTED, S.ABORTED)]
KEY = "DEMO-7"
AC1, AC2 = (f"AC-{n}" for n in (1, 2))
OB, Q = ObligationStatus, PageQueueStatus
K = ObligationKind


def _run_at(
    conn: sqlite3.Connection, status: RunStatus, *, mode: RunMode = RunMode.VERIFY, review: bool = False
) -> str:
    key = KEY if mode is RunMode.VERIFY else None
    run = runs.create(conn, mode=mode, persona="admin", ticket_key=key, review=review, ts_ms=1)
    conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (status.value, run.run_id))
    return run.run_id


def _status(conn: sqlite3.Connection, run_id: str) -> RunStatus:
    run = runs.get(conn, run_id)
    assert run
    return run.status


# ---------------------------------------------------------------- the table


def test_the_table_is_spec_6_1_plus_replan() -> None:
    by_id: dict[str, set[tuple[RunStatus | None, RunStatus]]] = {}
    for key, t in TRANSITIONS.items():
        by_id.setdefault(t.id, set()).add(key)
    assert by_id == {
        "T1": {(None, S.CREATED)},
        "T2": {(S.CREATED, S.HYDRATED)},
        "T3": {(S.HYDRATED, S.PLANNED)},
        "T4": {(S.PLANNED, S.AWAITING_PLAN_APPROVAL)},
        "T5": {(S.AWAITING_PLAN_APPROVAL, S.PREPASS_RUNNING)},
        "T6": {(S.PREPASS_RUNNING, S.DISPATCHED)},
        "T7": {(S.PREPASS_RUNNING, S.AWAITING_PLAN_APPROVAL)},
        "T8": {(S.DISPATCHED, S.EXPLORING)},
        "T9": {(S.DISPATCHED, S.AWAITING_CLOSE_DECISION)},
        "T10": {(S.EXPLORING, S.AWAITING_CLOSE_DECISION)},
        "T11": {(S.AWAITING_CLOSE_DECISION, S.CLOSED)},
        "T12": {(S.AWAITING_CLOSE_DECISION, S.EXPLORING)},
        "T13": {(S.CLOSED, S.REPORTED)},
        "T14": {(s, S.ABORTED) for s in BEFORE_CLOSED},
        "T15": {(S.AWAITING_PLAN_APPROVAL, S.PLANNED), (S.AWAITING_CLOSE_DECISION, S.PLANNED)},
    }
    assert TRANSITIONS[(S.PLANNED, S.AWAITING_PLAN_APPROVAL)].guard is None
    assert all(t.trigger for t in TRANSITIONS.values())
    assert not [k for k in TRANSITIONS if k[0] in fsm.TERMINAL]


# ---------------------------------------------------------------- transition()


def test_transition_needs_the_callers_write(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED)
    with pytest.raises(RuntimeError, match="transaction"):
        fsm.transition(conn, run_id, S.AWAITING_PLAN_APPROVAL, actor="coordinator")
    assert _status(conn, run_id) is S.PLANNED


def test_an_unguarded_transition_moves_the_status_and_logs_it(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED)
    with db.write(conn):
        run = fsm.transition(
            conn, run_id, S.AWAITING_PLAN_APPROVAL, actor="coordinator", payload={"note": "auto"}, ts_ms=42
        )
    assert (run.status, run.updated_ms) == (S.AWAITING_PLAN_APPROVAL, 42)
    assert runs.get(conn, run_id) == run
    (ev,) = events.for_run(conn, run_id)
    assert (ev.event_type, ev.actor, ev.ts_ms) == ("run.transition", "coordinator", 42)
    assert ev.payload == {"note": "auto", "transition": "T4", "from": "PLANNED", "to": "AWAITING_PLAN_APPROVAL"}


def test_reserved_payload_keys_cannot_be_overridden(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED)
    with db.write(conn):
        fsm.transition(conn, run_id, S.AWAITING_PLAN_APPROVAL, actor="human", payload={"to": "CLOSED"})
    assert events.for_run(conn, run_id)[0].payload["to"] == "AWAITING_PLAN_APPROVAL"


@pytest.mark.parametrize(
    ("frm", "to"),
    [
        (S.CREATED, S.CLOSED),
        (S.REPORTED, S.ABORTED),
        (S.ABORTED, S.CREATED),
        (S.CLOSED, S.ABORTED),
        (S.CREATED, S.CREATED),
    ],
)
def test_a_transition_outside_the_table_changes_nothing(
    conn: sqlite3.Connection, frm: RunStatus, to: RunStatus
) -> None:
    run_id = _run_at(conn, frm)
    with pytest.raises(IllegalTransition), db.write(conn):
        fsm.transition(conn, run_id, to, actor="human")
    assert _status(conn, run_id) is frm
    assert events.for_run(conn, run_id) == []


def test_an_unknown_run_is_refused(conn: sqlite3.Connection) -> None:
    with pytest.raises(FsmError, match="no run"), db.write(conn):
        fsm.transition(conn, "run_missing", S.HYDRATED, actor="coordinator")


def _guard(reasons: list[str], seen: list[tuple[str, str, Mapping[str, JsonValue]]]) -> fsm.Guard:
    def guard(conn: sqlite3.Connection, run: RunRecord, actor: str, payload: Mapping[str, JsonValue]) -> list[str]:
        seen.append((run.run_id, actor, payload))
        return reasons

    return guard


def test_a_refusing_guard_rolls_the_write_back(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    name = TRANSITIONS[(S.CREATED, S.HYDRATED)].guard
    assert name
    seen: list[tuple[str, str, Mapping[str, JsonValue]]] = []
    monkeypatch.setitem(fsm.GUARDS, name, _guard(["no dossier stored"], seen))
    run_id = _run_at(conn, S.CREATED)
    with pytest.raises(GuardRefused) as err, db.write(conn):
        conn.execute("INSERT INTO meta VALUES ('k', 'v')")  # the caller's own work in the same write
        fsm.transition(conn, run_id, S.HYDRATED, actor="coordinator", payload={"x": 1})
    assert err.value.reasons == ["no dossier stored"] and "T2" in str(err.value)
    assert seen == [(run_id, "coordinator", {"x": 1})]
    assert _status(conn, run_id) is S.CREATED
    assert events.for_run(conn, run_id) == []
    assert conn.execute("SELECT count(*) FROM meta").fetchone()[0] == 0


def test_a_passing_guard_lets_the_transition_through(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    name = TRANSITIONS[(S.CREATED, S.HYDRATED)].guard
    assert name
    seen: list[tuple[str, str, Mapping[str, JsonValue]]] = []
    monkeypatch.setitem(fsm.GUARDS, name, _guard([], seen))
    run_id = _run_at(conn, S.CREATED)
    with db.write(conn):
        fsm.transition(conn, run_id, S.HYDRATED, actor="coordinator")
    assert _status(conn, run_id) is S.HYDRATED and len(seen) == 1
    assert [e.payload["transition"] for e in events.for_run(conn, run_id)] == ["T2"]


def test_a_guard_without_an_implementation_refuses(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fsm, "GUARDS", {})
    run_id = _run_at(conn, S.CREATED)
    with pytest.raises(FsmError, match="not implemented"), db.write(conn):
        fsm.transition(conn, run_id, S.HYDRATED, actor="coordinator")
    assert _status(conn, run_id) is S.CREATED


def test_a_status_changed_under_the_guard_is_stale(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """The UPDATE is guarded by the status read: a change in between is caught, not overwritten."""
    name = TRANSITIONS[(S.CREATED, S.HYDRATED)].guard
    assert name

    def racing(c: sqlite3.Connection, run: RunRecord, actor: str, payload: Mapping[str, JsonValue]) -> list[str]:
        c.execute("UPDATE runs SET status = 'ABORTED' WHERE run_id = ?", (run.run_id,))
        return []

    monkeypatch.setitem(fsm.GUARDS, name, racing)
    run_id = _run_at(conn, S.CREATED)
    with pytest.raises(StaleStatus), db.write(conn):
        fsm.transition(conn, run_id, S.HYDRATED, actor="coordinator")
    assert _status(conn, run_id) is S.CREATED
    assert events.for_run(conn, run_id) == []


# ---------------------------------------------------------------- helpers for the guards, Gates and commands


def _run(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    run = runs.get(conn, run_id)
    assert run
    return run


def _reasons(
    conn: sqlite3.Connection, name: str, run_id: str, payload: Mapping[str, JsonValue] | None = None
) -> list[str]:
    return fsm.GUARDS[name](conn, _run(conn, run_id), "human", payload or {})


def _page(
    conn: sqlite3.Connection,
    run_id: str,
    route: str,
    status: PageQueueStatus = Q.QUEUED,
    prepass: PrepassResult | None = None,
) -> int:
    page_id = ensure_page(conn, route)
    run_pages.add(conn, run_id, page_id, PageReason.TICKET, 1.0)
    run_pages.set_status_many(conn, run_id, {page_id: status})
    if prepass:
        run_pages.set_prepass(conn, run_id, page_id, prepass)
    return page_id


def _ob(
    conn: sqlite3.Connection,
    run_id: str,
    kind: ObligationKind = K.ACCEPTANCE_CRITERION,
    ref: str = AC1,
    *,
    page_id: int | None = None,
    status: ObligationStatus = OB.OPEN,
    bug_id: str | None = None,
) -> int:
    oid = coverage.add(conn, run_id, kind, ref, f"{ref} holds", page_id=page_id, ts_ms=1)
    if status is OB.WAIVED:
        coverage.resolve(conn, oid, status, ResolvedBy.HUMAN, waiver_reason="out of scope")
    elif status is not OB.OPEN:
        why = "no matching item" if status is OB.UNVERIFIED else None
        coverage.resolve(conn, oid, status, ResolvedBy.EXPLORER, bug_id=bug_id, waiver_reason=why)
    return oid


def _bug(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    status: BugStatus = BugStatus.SUSPECTED,
    own: bool = False,
    ts: int = 10,
    title: str = "Badge shows NaN",
) -> str:
    obs = BugObservation(route_pattern="/dashboard", title=title, symptom="NaN", severity=Severity.MEDIUM)
    bug_id = bugs.insert_bug(conn, obs, status=status, fingerprint=title, ts_ms=ts)
    bugs.add_sighting(conn, bug_id, run_id, own_change=own, ts_ms=ts)
    return bug_id


def _ask(conn: sqlite3.Connection, run_id: str | None = None) -> int:
    """A blocking question: the Run's own (an env check failure) with a run id, else the ticket's."""
    if run_id:
        return decisions.ask(conn, "env check failed: b2 unhealthy", run_id=run_id, gate="plan", blocking=True)
    return decisions.ask(conn, "Which roles may edit?", ticket_key=KEY, blocking=True)


def _fixture(conn: sqlite3.Connection, run_id: str) -> int:
    fx = Fixture(run_id=run_id, kind="item", remote_id="42", teardown_op="delete_item", teardown_args={})
    return fixtures.register(conn, fx)


def _log(conn: sqlite3.Connection, run_id: str) -> list[str]:
    """The Run's ledger: a transition by its id, any other event by its type."""
    return [str(e.payload.get("transition") or e.event_type) for e in events.for_run(conn, run_id)]


# ---------------------------------------------------------------- guards


def test_every_guard_named_in_the_table_is_registered() -> None:
    assert {t.guard for t in TRANSITIONS.values() if t.guard} == set(fsm.GUARDS)


def test_persona_signed_in_takes_the_callers_word(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.CREATED)
    assert _reasons(conn, "persona_signed_in", run_id, {"signed_in": True}) == []
    for payload in ({"signed_in": False}, {}, {"signed_in": "yes"}):
        assert _reasons(conn, "persona_signed_in", run_id, payload) == ["persona not signed in"]


@pytest.mark.parametrize(
    ("mode", "fields", "allowed"),
    [
        (RunMode.VERIFY, {}, False),
        (RunMode.VERIFY, {"dossier_cas": "c1"}, False),
        (RunMode.VERIFY, {"ticket_hash": "h1"}, False),
        (RunMode.VERIFY, {"dossier_cas": "c1", "ticket_hash": "h1"}, True),
        (RunMode.EXPLORE, {}, False),
        (RunMode.EXPLORE, {"dossier_cas": "c1"}, True),
    ],
)
def test_dossier_stored(conn: sqlite3.Connection, mode: RunMode, fields: dict[str, str], allowed: bool) -> None:
    run_id = _run_at(conn, S.CREATED, mode=mode)
    if fields:
        runs.set_fields(conn, run_id, fields)
    assert (_reasons(conn, "dossier_stored", run_id) == []) is allowed


def test_plan_complete_needs_a_page_and_an_acceptance_criterion_obligation(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.HYDRATED)
    assert _reasons(conn, "plan_complete", run_id) == [
        "no page is planned",
        "no acceptance criterion has a coverage obligation",
    ]
    _page(conn, run_id, "/dashboard")
    _ob(conn, run_id, K.IMPACTED_PAGE, "/dashboard")
    assert _reasons(conn, "plan_complete", run_id) == ["no acceptance criterion has a coverage obligation"]
    _ob(conn, run_id)
    assert _reasons(conn, "plan_complete", run_id) == []


def test_plan_complete_for_an_explore_run_needs_only_a_page(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.HYDRATED, mode=RunMode.EXPLORE)
    assert _reasons(conn, "plan_complete", run_id) == ["no page is planned"]
    _page(conn, run_id, "/dashboard")
    assert _reasons(conn, "plan_complete", run_id) == []


def test_the_plan_gate_guard_passes_an_empty_gate_or_a_human_approval(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_PLAN_APPROVAL, review=True)
    assert _reasons(conn, "plan_gate", run_id) == ["the Run was started with --review"]
    with db.write(conn):
        events.append(conn, run_id, "human", "gate.approved", {"gate": "plan"})
    assert _reasons(conn, "plan_gate", run_id) == []
    q = _ask(conn)
    assert _reasons(conn, "plan_gate", run_id) == [f"blocking question {q} is unanswered: Which roles may edit?"]


def test_an_approval_from_an_earlier_visit_to_the_plan_gate_does_not_count(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_PLAN_APPROVAL, review=True)
    with db.write(conn):
        events.append(conn, run_id, "human", "gate.approved", {"gate": "plan"})
        back: dict[str, JsonValue] = {"transition": "T7", "from": "PREPASS_RUNNING", "to": "AWAITING_PLAN_APPROVAL"}
        events.append(conn, run_id, "prepass", "run.transition", back)
    assert _reasons(conn, "plan_gate", run_id) == ["the Run was started with --review"]


def test_prepass_complete_needs_a_result_on_every_page(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PREPASS_RUNNING)
    _page(conn, run_id, "/dashboard", prepass=PrepassResult.CLEAN)
    members = _page(conn, run_id, "/members")
    assert _reasons(conn, "prepass_complete", run_id) == ["no pre-pass result yet for /members"]
    run_pages.set_prepass(conn, run_id, members, PrepassResult.ERROR)
    assert _reasons(conn, "prepass_complete", run_id) == []


def test_env_failure_recorded_needs_a_blocking_question_of_the_run(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PREPASS_RUNNING)
    _ask(conn)  # the ticket's question, not the Run's
    decisions.ask(conn, "slow login", run_id=run_id, gate="plan", blocking=False)
    assert _reasons(conn, "env_failure_recorded", run_id) == ["no env failure recorded"]
    _ask(conn, run_id)
    assert _reasons(conn, "env_failure_recorded", run_id) == []


@pytest.mark.parametrize(
    ("status", "queued"),
    [(Q.QUEUED, True), (Q.CLAIMED, True), (Q.CLEARED, False), (Q.DONE, False), (Q.BLOCKED, False)],
)
def test_page_queued_and_nothing_queued(conn: sqlite3.Connection, status: PageQueueStatus, queued: bool) -> None:
    run_id = _run_at(conn, S.DISPATCHED)
    assert _reasons(conn, "page_queued", run_id) == ["no page is QUEUED"]
    _page(conn, run_id, "/dashboard", status)
    assert (_reasons(conn, "page_queued", run_id) == []) is queued
    assert (_reasons(conn, "nothing_queued", run_id) == []) is not queued


def test_exploration_done_waits_for_the_queue(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.EXPLORING)
    page = _page(conn, run_id, "/dashboard", Q.CLAIMED)
    assert _reasons(conn, "exploration_done", run_id) == ["1 page(s) still QUEUED or CLAIMED"]
    run_pages.set_status_many(conn, run_id, {page: Q.DONE})
    assert _reasons(conn, "exploration_done", run_id) == []


def test_exploration_done_waits_for_each_suspected_bugs_second_strike(conn: sqlite3.Connection) -> None:
    run_id, other = _run_at(conn, S.EXPLORING), _run_at(conn, S.EXPLORING)
    bug = _bug(conn, run_id, ts=50)
    _bug(conn, run_id, status=BugStatus.CONFIRMED, title="Chart empty")  # confirmed: nothing left to check
    _bug(conn, other, title="Other run's bug")  # sighted in another Run only
    waiting = [f"suspected bug {bug} has had no second-strike attempt"]
    assert _reasons(conn, "exploration_done", run_id) == waiting
    with db.write(conn):
        events.append(conn, run_id, "coordinator", "bug.reverified", {"bug_id": bug, "reproduced": None}, ts_ms=40)
        events.append(conn, other, "coordinator", "bug.reverified", {"bug_id": bug, "reproduced": None}, ts_ms=60)
    assert _reasons(conn, "exploration_done", run_id) == waiting  # one too early, one in another Run
    with db.write(conn):
        events.append(conn, run_id, "coordinator", "bug.reverified", {"bug_id": bug, "reproduced": False}, ts_ms=60)
    assert _reasons(conn, "exploration_done", run_id) == []


def test_exploration_done_waits_for_the_backend_sweep(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.EXPLORING)
    sweep = _ob(conn, run_id, K.BACKEND_SWEEP, "sweep")
    assert _reasons(conn, "exploration_done", run_id) == ["the backend sweep obligation is OPEN"]
    coverage.resolve(conn, sweep, OB.VERIFIED, ResolvedBy.COORDINATOR)
    assert _reasons(conn, "exploration_done", run_id) == []


def test_the_close_guard_refuses_any_open_obligation(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION, review=True)
    oid = _ob(conn, run_id)
    assert _reasons(conn, "close_gate", run_id) == [f"obligation {oid} (acceptance_criterion {AC1}) is OPEN"]
    coverage.resolve(conn, oid, OB.WAIVED, ResolvedBy.HUMAN, waiver_reason="manual check")
    assert _reasons(conn, "close_gate", run_id) == []  # --review holds the Gate, not the guard


def test_no_live_fixtures_and_abort(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.CLOSED)
    fx = _fixture(conn, run_id)
    live = ["1 live fixture(s) must be torn down first"]
    assert _reasons(conn, "no_live_fixtures", run_id) == live
    assert _reasons(conn, "abort", run_id, {"reason": "wrong build"}) == live
    fixtures.mark(conn, fx, FixtureStatus.TORN_DOWN)
    assert _reasons(conn, "no_live_fixtures", run_id) == []
    assert _reasons(conn, "abort", run_id, {"reason": "wrong build"}) == []
    for payload in ({"reason": "  "}, {}):
        assert _reasons(conn, "abort", run_id, payload) == ["a human gives a reason"]


# ---------------------------------------------------------------- Gates (6.4)


def test_the_plan_gate_waits_for_questions_drift_and_review(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_PLAN_APPROVAL)
    assert fsm.plan_gate(conn, _run(conn, run_id)) == []
    decisions.ask(conn, "Nice to know", ticket_key=KEY)  # not blocking
    decisions.ask(conn, "Another ticket's question", ticket_key="DEMO-8", blocking=True)
    assert fsm.plan_gate(conn, _run(conn, run_id)) == []
    q, env = _ask(conn), _ask(conn, run_id)
    drift = _ob(conn, run_id, K.DRIFT, "drift")
    assert fsm.plan_gate(conn, _run(conn, run_id)) == [  # the ticket's question holds no Run without --review
        f"blocking question {env} is unanswered: env check failed: b2 unhealthy",
        f"drift (obligation {drift}): re-plan or proceed",
    ]
    decisions.answer(conn, env, "redeployed")
    coverage.resolve(conn, drift, OB.WAIVED, ResolvedBy.HUMAN, waiver_reason="proceed")
    assert fsm.plan_gate(conn, _run(conn, run_id)) == []
    review = _run_at(conn, S.AWAITING_PLAN_APPROVAL, review=True)
    asked = f"blocking question {q} is unanswered: Which roles may edit?"
    assert fsm.plan_gate(conn, _run(conn, review)) == [asked, "the Run was started with --review"]
    with pytest.raises(fsm.GuardRefused, match="Which roles may edit"):
        fsm.approve(conn, review, "human")  # an approval does not pass an open question
    decisions.answer(conn, q, "admins only")
    assert fsm.plan_gate(conn, _run(conn, review)) == ["the Run was started with --review"]


def test_an_unplaced_bug_question_holds_the_close_gate_only(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_PLAN_APPROVAL)  # back at the plan Gate after a Build change
    bug_id = _bug(conn, run_id)
    cause = decisions.ask(conn, f"cannot place {bug_id}", run_id=run_id, gate="close", bug_id=bug_id, blocking=True)
    assert fsm.plan_gate(conn, _run(conn, run_id)) == []
    assert fsm.next_step(conn, run_id) == f"argus run plan --approve {run_id}"
    assert fsm.approve(conn, run_id, "human").status is S.PREPASS_RUNNING
    reasons = fsm.close_gate(conn, _run(conn, run_id))
    assert [r for r in reasons if r.startswith(f"blocking question {cause} ")]


def test_the_close_gate_waits_for_obligations_drift_causes_and_review(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    _ask(conn)  # a ticket ambiguity holds only the plan Gate
    _ob(conn, run_id, K.IMPACTED_PAGE, "/members", status=OB.VERIFIED)
    assert fsm.close_gate(conn, _run(conn, run_id)) == []
    oid = _ob(conn, run_id)
    drift = _ob(conn, run_id, K.DRIFT, "drift")
    cause = decisions.ask(conn, "cannot place bug_1", run_id=run_id, gate="close", bug_id="bug_1", blocking=True)
    assert fsm.close_gate(conn, _run(conn, run_id)) == [
        f"obligation {oid} (acceptance_criterion {AC1}) is OPEN",
        f"obligation {drift} (drift drift) is OPEN",
        f"blocking question {cause} is unanswered: cannot place bug_1",
    ]
    review = _run_at(conn, S.AWAITING_CLOSE_DECISION, review=True)
    assert fsm.close_gate(conn, _run(conn, review)) == ["the Run was started with --review"]


# ---------------------------------------------------------------- advance()


def test_advance_takes_every_automatic_step_to_a_fixed_point(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED)
    with db.write(conn):
        run = fsm.advance(conn, run_id)
    assert run.status is S.PREPASS_RUNNING
    assert _log(conn, run_id) == ["T4", "gate.auto_pass", "T5"]
    assert events.of_type(conn, "gate.auto_pass", run_id=run_id)[0].payload == {"gate": "plan"}
    with db.write(conn):
        assert fsm.advance(conn, run_id) == run
    assert len(events.for_run(conn, run_id)) == 3


def test_advance_stops_at_a_gate_with_something_to_decide(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED, review=True)
    with db.write(conn):
        assert fsm.advance(conn, run_id).status is S.AWAITING_PLAN_APPROVAL
    assert _log(conn, run_id) == ["T4"]


def test_advance_closes_a_dispatched_run_with_nothing_queued(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.DISPATCHED)
    _page(conn, run_id, "/dashboard", Q.CLEARED, prepass=PrepassResult.CLEAN)
    _ob(conn, run_id, status=OB.VERIFIED)
    with db.write(conn):
        run = fsm.advance(conn, run_id)
    assert (run.status, run.qa_status) == (S.CLOSED, QAStatus.PASSED)
    assert _log(conn, run_id) == ["T9", "gate.auto_pass", "T11"]
    assert events.of_type(conn, "gate.auto_pass", run_id=run_id)[0].payload == {"gate": "close"}


def test_advance_leaves_a_dispatched_run_with_queued_pages(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.DISPATCHED)
    _page(conn, run_id, "/dashboard")
    with db.write(conn):
        assert fsm.advance(conn, run_id).status is S.DISPATCHED
    assert _log(conn, run_id) == []


def test_advance_takes_t10_and_waits_at_a_close_gate_with_an_open_obligation(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.EXPLORING)
    _page(conn, run_id, "/dashboard", Q.DONE)
    _ob(conn, run_id)
    with db.write(conn):
        run = fsm.advance(conn, run_id)
    assert (run.status, run.qa_status) == (S.AWAITING_CLOSE_DECISION, None)
    assert _log(conn, run_id) == ["T10"]


def test_an_unverified_obligation_does_not_hold_the_close_gate_and_the_run_closes_blocked(
    conn: sqlite3.Connection,
) -> None:
    run_id = _run_at(conn, S.EXPLORING)
    _page(conn, run_id, "/dashboard", Q.DONE)
    _ob(conn, run_id, status=OB.UNVERIFIED)
    with db.write(conn):
        run = fsm.advance(conn, run_id)
    assert (run.status, run.qa_status) == (S.CLOSED, QAStatus.BLOCKED)


def test_advance_closes_an_explore_run_without_a_qa_status(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.EXPLORING, mode=RunMode.EXPLORE)
    with db.write(conn):
        run = fsm.advance(conn, run_id)
    assert (run.status, run.qa_status) == (S.CLOSED, None)


def test_advance_needs_the_callers_write(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED)
    with pytest.raises(RuntimeError, match="transaction"):
        fsm.advance(conn, run_id)


# ---------------------------------------------------------------- QA Status (6.5)


@pytest.mark.parametrize(
    ("obligation", "bug_status", "own", "expected"),
    [
        (OB.VERIFIED, None, False, QAStatus.PASSED),
        (OB.WAIVED, None, False, QAStatus.BLOCKED),
        (OB.OPEN, None, False, QAStatus.BLOCKED),
        (OB.UNVERIFIED, None, False, QAStatus.BLOCKED),
        (OB.FAILED, BugStatus.CONFIRMED, True, QAStatus.FAILED),
        (OB.FAILED, BugStatus.FILED, True, QAStatus.FAILED),
        (OB.FAILED, BugStatus.REGRESSED, True, QAStatus.FAILED),
        (OB.FAILED, BugStatus.CONFIRMED, False, QAStatus.BLOCKED),
        (OB.FAILED, BugStatus.SUSPECTED, True, QAStatus.BLOCKED),
    ],
)
def test_qa_status(
    conn: sqlite3.Connection,
    obligation: ObligationStatus,
    bug_status: BugStatus | None,
    own: bool,
    expected: QAStatus,
) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    _ob(conn, run_id, K.IMPACTED_PAGE, "/members", status=OB.VERIFIED)
    bug_id = _bug(conn, run_id, status=bug_status, own=own) if bug_status else None
    _ob(conn, run_id, status=obligation, bug_id=bug_id)
    assert fsm.qa_status(conn, _run(conn, run_id)) is expected


def test_an_own_change_sighting_in_another_run_does_not_fail_this_one(conn: sqlite3.Connection) -> None:
    run_id, other = _run_at(conn, S.AWAITING_CLOSE_DECISION), _run_at(conn, S.CLOSED)
    bug = _bug(conn, other, status=BugStatus.CONFIRMED, own=True)
    bugs.add_sighting(conn, bug, run_id, own_change=False, ts_ms=11)
    _ob(conn, run_id, status=OB.FAILED, bug_id=bug)
    assert fsm.qa_status(conn, _run(conn, run_id)) is QAStatus.BLOCKED


def test_an_explore_run_has_no_qa_status(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION, mode=RunMode.EXPLORE)
    assert fsm.qa_status(conn, _run(conn, run_id)) is None


# ---------------------------------------------------------------- commands


def test_start_creates_a_run_and_logs_t1_and_its_targets(conn: sqlite3.Connection) -> None:
    run = fsm.start(
        conn,
        mode=RunMode.EXPLORE,
        persona="admin",
        signed_in=True,
        targets=("/dashboard", "/members"),
        tenant="t1",
        budget=BudgetMode.DEEP,
    )
    assert (run.status, run.mode, run.budget, run.tenant, run.review) == (
        S.CREATED,
        RunMode.EXPLORE,
        BudgetMode.DEEP,
        "t1",
        False,
    )
    assert runs.get(conn, run.run_id) == run
    t1, started = events.for_run(conn, run.run_id)
    assert (t1.event_type, t1.actor) == ("run.transition", "coordinator")
    assert t1.payload == {"signed_in": True, "transition": "T1", "from": None, "to": "CREATED"}
    assert started.event_type == "run.started"
    assert started.payload["targets"] == ["/dashboard", "/members"]


def test_start_refuses_a_persona_that_is_not_signed_in(conn: sqlite3.Connection) -> None:
    with pytest.raises(GuardRefused, match="T1"):
        fsm.start(conn, mode=RunMode.VERIFY, persona="admin", signed_in=False, ticket_key=KEY, budget=BudgetMode.LEAN)
    assert conn.execute("SELECT count(*) FROM runs").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM run_events").fetchone()[0] == 0


def test_an_explore_run_needs_a_target(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="target"):
        fsm.start(conn, mode=RunMode.EXPLORE, persona="admin", signed_in=True, budget=BudgetMode.STANDARD)


def test_approve_passes_a_gate_held_by_review_and_waives_drift(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_PLAN_APPROVAL, review=True)
    _ob(conn, run_id, K.DRIFT, "drift")
    run = fsm.approve(conn, run_id, "human")
    assert run.status is S.PREPASS_RUNNING
    assert _log(conn, run_id) == ["gate.approved", "T5"]
    assert all(e.actor == "human" for e in events.for_run(conn, run_id))
    (drift,) = coverage.for_run(conn, run_id, kind=K.DRIFT)
    assert (drift.status, drift.resolved_by) == (OB.WAIVED, ResolvedBy.HUMAN)


def test_a_planned_run_can_be_approved(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PLANNED, review=True)
    assert fsm.approve(conn, run_id, "human").status is S.PREPASS_RUNNING
    assert _log(conn, run_id) == ["T4", "gate.approved", "T5"]


def test_approve_is_refused_while_a_blocking_question_is_open(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_PLAN_APPROVAL)
    env = _ask(conn, run_id)
    with pytest.raises(GuardRefused, match="T5"):
        fsm.approve(conn, run_id, "human")
    assert _run(conn, run_id).status is S.AWAITING_PLAN_APPROVAL
    assert _log(conn, run_id) == []
    run = fsm.answer(conn, run_id, env, "redeployed")
    assert run.status is S.PREPASS_RUNNING  # the answer left nothing to decide, so the Gate passed on its own
    assert _log(conn, run_id) == ["gate.auto_pass", "T5"]


def test_approve_outside_the_plan_gate_is_illegal(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.DISPATCHED)
    with pytest.raises(IllegalTransition):
        fsm.approve(conn, run_id, "human")
    assert _log(conn, run_id) == []


@pytest.mark.parametrize(
    ("text", "own"), [("yes, it is", True), ("Own change", True), ("no", False), ("not ours", False)]
)
def test_answering_an_unplaced_bug_sets_its_own_change(conn: sqlite3.Connection, text: str, own: bool) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    bug_id, other = _bug(conn, run_id, own=not own), _bug(conn, run_id, own=False, title="Other")
    bugs.add_sighting(conn, bug_id, run_id, strike=2, own_change=not own, ts_ms=11)
    asked = decisions.ask(conn, f"cannot place {bug_id}", run_id=run_id, gate="close", bug_id=bug_id, blocking=True)
    fsm.answer(conn, run_id, asked, text)
    sightings = bugs.run_sightings(conn, run_id)
    assert [s.own_change for s in sightings if s.bug_id == bug_id] == [own, own]
    assert [s.own_change for s in sightings if s.bug_id == other] == [False]


def test_answering_another_question_leaves_own_change_alone(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_PLAN_APPROVAL, review=True)
    bug_id = _bug(conn, run_id, own=True)
    fsm.answer(conn, run_id, _ask(conn, run_id), "no")
    assert [s.own_change for s in bugs.run_sightings(conn, run_id) if s.bug_id == bug_id] == [True]


def test_affirmative_reads_the_first_word() -> None:
    assert [fsm.affirmative(t) for t in ("Yes.", "y", "own", "OK go", "continue on b")] == [True] * 5
    assert [fsm.affirmative(t) for t in ("no", "not own", "", "maybe yes", "nope")] == [False] * 5


def test_answer_an_unknown_decision(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_PLAN_APPROVAL, review=True)
    with pytest.raises(FsmError, match="no decision"):
        fsm.answer(conn, run_id, 999, "yes")


def test_waiving_the_last_open_obligation_closes_the_run_blocked(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    oid = _ob(conn, run_id)
    run = fsm.waive(conn, run_id, oid, "checked by hand", "human")
    assert (run.status, run.qa_status) == (S.CLOSED, QAStatus.BLOCKED)
    assert _log(conn, run_id) == ["obligation.waived", "gate.auto_pass", "T11"]
    (ob,) = coverage.for_run(conn, run_id)
    assert (ob.status, ob.waiver_reason) == (OB.WAIVED, "checked by hand")


def test_waive_refuses_an_obligation_that_is_not_open_or_not_the_runs(conn: sqlite3.Connection) -> None:
    run_id, other = _run_at(conn, S.AWAITING_CLOSE_DECISION), _run_at(conn, S.AWAITING_CLOSE_DECISION)
    for oid in (_ob(conn, run_id, status=OB.VERIFIED), _ob(conn, other)):
        with pytest.raises(FsmError, match="not an OPEN obligation"):
            fsm.waive(conn, run_id, oid, "x", "human")
    with pytest.raises(ValueError, match="reason"):
        fsm.waive(conn, run_id, _ob(conn, run_id, ref=AC2), " ", "human")
    assert _log(conn, run_id) == []


def test_requeue_returns_the_open_obligations_pages_to_the_queue(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    blocked = _page(conn, run_id, "/dashboard", Q.BLOCKED)
    done = _page(conn, run_id, "/members", Q.DONE)
    conn.execute("UPDATE run_pages SET attempts = 2 WHERE run_id = ?", (run_id,))
    _ob(conn, run_id, page_id=blocked)
    _ob(conn, run_id, ref=AC2, page_id=done, status=OB.VERIFIED)
    run = fsm.requeue(conn, run_id)
    assert run.status is S.EXPLORING
    assert {p.page_id: (p.status, p.attempts) for p in run_pages.for_run(conn, run_id)} == {
        blocked: (Q.QUEUED, 0),
        done: (Q.DONE, 2),
    }
    (t12,) = events.for_run(conn, run_id)
    assert (t12.payload["transition"], t12.payload["pages"]) == ("T12", [blocked])


def test_requeue_needs_an_open_obligation_with_a_page(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    _ob(conn, run_id)
    with pytest.raises(FsmError, match="re-queue"):
        fsm.requeue(conn, run_id)
    assert _run(conn, run_id).status is S.AWAITING_CLOSE_DECISION


def test_close_is_refused_while_an_obligation_is_open(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION, review=True)
    _ob(conn, run_id)
    with pytest.raises(GuardRefused, match="T11"):
        fsm.close(conn, run_id, "human")
    run = _run(conn, run_id)
    assert (run.status, run.qa_status) == (S.AWAITING_CLOSE_DECISION, None)


def test_close_by_a_human_fixes_the_qa_status(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION, review=True)
    _ob(conn, run_id, status=OB.VERIFIED)
    run = fsm.close(conn, run_id, "human")
    assert (run.status, run.qa_status) == (S.CLOSED, QAStatus.PASSED)
    assert [(e.actor, e.payload["transition"]) for e in events.for_run(conn, run_id)] == [("human", "T11")]


def test_close_waits_for_an_unplaceable_cause_to_be_answered(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION, review=True)
    cause = decisions.ask(conn, "cannot place bug_1", run_id=run_id, gate="close", bug_id="bug_1", blocking=True)
    with pytest.raises(GuardRefused, match="T11"):
        fsm.close(conn, run_id, "human")
    decisions.answer(conn, cause, "not this ticket's change")
    assert fsm.close(conn, run_id, "human").status is S.CLOSED


def test_abort_is_refused_while_a_fixture_is_live(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.EXPLORING)
    fx = _fixture(conn, run_id)
    with pytest.raises(GuardRefused, match="T14"):
        fsm.abort(conn, run_id, "wrong build", "human")
    run = _run(conn, run_id)
    assert (run.status, run.abort_reason) == (S.EXPLORING, None)
    fixtures.mark(conn, fx, FixtureStatus.TORN_DOWN)
    run = fsm.abort(conn, run_id, "wrong build", "human")
    assert (run.status, run.abort_reason) == (S.ABORTED, "wrong build")
    assert events.for_run(conn, run_id)[-1].payload["reason"] == "wrong build"


@pytest.mark.asyncio
async def test_abort_with_teardown_tears_down_before_the_transition(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.EXPLORING)
    fx = _fixture(conn, run_id)
    seen: list[tuple[bool, RunStatus]] = []

    async def teardown() -> None:
        seen.append((conn.in_transaction, _run(conn, run_id).status))
        with db.write(conn):
            fixtures.mark(conn, fx, FixtureStatus.TORN_DOWN)

    run = await fsm.abort_with_teardown(conn, run_id, "wrong build", "human", teardown)
    assert seen == [(False, S.EXPLORING)]
    assert run.status is S.ABORTED


@pytest.mark.asyncio
async def test_abort_with_teardown_tears_nothing_down_for_an_abort_it_would_refuse(conn: sqlite3.Connection) -> None:
    called: list[int] = []

    async def teardown() -> None:
        called.append(1)

    with pytest.raises(IllegalTransition):
        await fsm.abort_with_teardown(conn, _run_at(conn, S.CLOSED), "late", "human", teardown)
    with pytest.raises(GuardRefused, match="reason"):
        await fsm.abort_with_teardown(conn, _run_at(conn, S.EXPLORING), " ", "human", teardown)
    assert called == []


def test_report_stages_the_verification_comment_and_publishes_nothing(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.CLOSED)
    runs.set_fields(conn, run_id, {"qa_status": "BLOCKED", "build": "b2"})
    _ob(conn, run_id, status=OB.VERIFIED)
    _ob(conn, run_id, ref=AC2, status=OB.WAIVED)
    _bug(conn, run_id, title="Badge shows NaN")
    run, draft = fsm.report(conn, run_id, "coordinator")
    assert run.status is S.REPORTED
    assert draft is not None
    assert (draft.action, draft.target_key, draft.run_id) == (DraftAction.COMMENT, KEY, run_id)
    stored = drafts.get(conn, draft.draft_id)
    assert stored is not None
    assert (stored.status, stored.published_ms, stored.result_key) == (DraftStatus.STAGED, None, None)
    body = str(draft.payload["body"])
    for text in ("QA Status: BLOCKED", "b2", f"VERIFIED acceptance_criterion {AC1}", "out of scope", "NaN", "to check"):
        assert text in body
    assert (
        unverified.NO_LOG_CHECK in body
    )  # no sweep obligation was planned ([grafana] sweep = false): the comment says so
    assert events.for_run(conn, run_id)[-1].payload["draft_id"] == draft.draft_id


def test_report_cleans_and_masks_the_comment(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.CLOSED)
    _bug(conn, run_id, title="Badge leaks token=s3cr3tvalue\u200b and \u202eflips")
    _, draft = fsm.report(conn, run_id, "coordinator")
    assert draft is not None
    body = str(draft.payload["body"])
    assert "s3cr3tvalue" not in body and "token=[masked]" in body
    assert "\u200b" not in body and "\u202e" not in body and "flips" in body


def test_report_is_refused_while_a_fixture_is_live(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.CLOSED)
    _fixture(conn, run_id)
    with pytest.raises(GuardRefused, match="T13"):
        fsm.report(conn, run_id, "coordinator")
    assert _run(conn, run_id).status is S.CLOSED
    assert conn.execute("SELECT count(*) FROM jira_drafts").fetchone()[0] == 0


def test_an_explore_report_stages_no_draft(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.CLOSED, mode=RunMode.EXPLORE)
    run, draft = fsm.report(conn, run_id, "coordinator")
    assert (run.status, draft) == (S.REPORTED, None)


@pytest.mark.parametrize("status", [S.REPORTED, S.ABORTED])
def test_a_terminal_run_refuses_every_command(conn: sqlite3.Connection, status: RunStatus) -> None:
    run_id = _run_at(conn, status)
    oid, d = _ob(conn, run_id), _ask(conn, run_id)
    commands: list[Callable[[], object]] = [
        lambda: fsm.approve(conn, run_id, "human"),
        lambda: fsm.answer(conn, run_id, d, "yes"),
        lambda: fsm.waive(conn, run_id, oid, "x", "human"),
        lambda: fsm.requeue(conn, run_id),
        lambda: fsm.close(conn, run_id, "human"),
        lambda: fsm.abort(conn, run_id, "x", "human"),
        lambda: fsm.report(conn, run_id, "human"),
    ]
    for command in commands:
        with pytest.raises(FsmError):
            command()
    with db.write(conn):
        assert fsm.advance(conn, run_id).status is status
    assert _log(conn, run_id) == []
    assert coverage.for_run(conn, run_id)[0].status is OB.OPEN
    assert decisions.open_blocking(conn, None, run_id)


# ---------------------------------------------------------------- next_step (6.7)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (S.CREATED, "argus plan hydrate {r}"),
        (S.HYDRATED, "argus run plan {r}"),
        (S.PLANNED, "argus run plan --approve {r}"),
        (S.AWAITING_PLAN_APPROVAL, "argus run plan --approve {r}"),
        (S.PREPASS_RUNNING, "argus run prepass {r}"),
        (S.DISPATCHED, "argus run claim-page {r}"),
        (S.EXPLORING, "argus run claim-page {r}"),
        (S.AWAITING_CLOSE_DECISION, "argus run close {r}"),
        (S.CLOSED, "argus run report {r}"),
        (S.REPORTED, "nothing: {r} is REPORTED"),
        (S.ABORTED, "nothing: {r} is ABORTED"),
    ],
)
def test_next_step_for_each_state(conn: sqlite3.Connection, status: RunStatus, expected: str) -> None:
    run_id = _run_at(conn, status)
    _page(conn, run_id, "/dashboard")
    assert fsm.next_step(conn, run_id) == expected.format(r=run_id)


def test_next_step_on_a_closed_run_tears_its_live_fixtures_down_first(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.CLOSED)
    fx = fixtures.register(
        conn, Fixture(run_id=run_id, kind="item", remote_id="42", teardown_op="delete_item", teardown_args={})
    )
    assert fsm.next_step(conn, run_id) == f"argus seed teardown {run_id}"
    fixtures.mark(conn, fx, FixtureStatus.TORN_DOWN)
    assert fsm.next_step(conn, run_id) == f"argus run report {run_id}"


def test_next_step_answers_an_open_question_first(conn: sqlite3.Connection) -> None:
    plan, close = _run_at(conn, S.AWAITING_PLAN_APPROVAL, review=True), _run_at(conn, S.AWAITING_CLOSE_DECISION)
    unattended = _run_at(conn, S.AWAITING_PLAN_APPROVAL)
    q, cause = (
        _ask(conn),
        decisions.ask(conn, "cannot place bug_1", run_id=close, gate="close", bug_id="bug_1", blocking=True),
    )
    assert fsm.next_step(conn, plan) == f"argus run plan {plan} --answer {q} <answer>"
    assert fsm.next_step(conn, unattended) == f"argus run plan --approve {unattended}"  # no --review: nobody is asked
    assert fsm.next_step(conn, close) == f"argus run plan {close} --answer {cause} <answer>"


def test_next_step_replans_once_for_changed_criteria_and_then_asks_the_human(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    drift = _ob(conn, run_id, K.DRIFT, "ticket")
    assert fsm.next_step(conn, run_id) == f"argus run plan {run_id} --replan"
    with db.write(conn):
        events.append(conn, run_id, "coordinator", fsm.TRANSITION_EVENT, {"transition": "T15"})
    assert fsm.next_step(conn, run_id) == f"argus run close {run_id} --waive {drift} <reason>"  # a second drift
    review = _run_at(conn, S.AWAITING_CLOSE_DECISION, review=True)
    held = _ob(conn, review, K.DRIFT, "ticket")
    assert fsm.next_step(conn, review) == f"argus run close {review} --waive {held} <reason>"


def test_next_step_while_exploring(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.EXPLORING)
    page = _page(conn, run_id, "/dashboard")
    with db.write(conn):
        claimed = run_pages.claim_next(conn, run_id, now=db.now_ms(), ttl_ms=180_000)
    assert claimed
    assert fsm.next_step(conn, run_id) == f"argus run record-page {claimed.lease_id}"
    run_pages.set_status_many(conn, run_id, {page: Q.DONE})
    bug = _bug(conn, run_id)
    assert fsm.next_step(conn, run_id) == f"argus bug reverify {bug} --run {run_id}"
    with db.write(conn):
        events.append(conn, run_id, "coordinator", "bug.reverified", {"bug_id": bug, "reproduced": None}, ts_ms=20)
    _ob(conn, run_id, K.BACKEND_SWEEP, "sweep")
    assert fsm.next_step(conn, run_id) == f"argus run close --sweep {run_id}"


def test_next_step_at_the_close_gate_requeues_or_waives(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    oid = _ob(conn, run_id)
    assert fsm.next_step(conn, run_id) == f"argus run close {run_id} --waive {oid} <reason>"
    _ob(conn, run_id, ref=AC2, page_id=_page(conn, run_id, "/dashboard", Q.BLOCKED))
    assert fsm.next_step(conn, run_id) == f"argus run close --requeue {run_id}"


def test_next_step_at_the_close_gate_sweeps_before_a_waiver(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)  # T9: every page was cleared, the sweep never ran
    _ob(conn, run_id, K.BACKEND_SWEEP, "backend")
    assert fsm.next_step(conn, run_id) == f"argus run close --sweep {run_id}"
    _ob(conn, run_id)
    assert fsm.next_step(conn, run_id) == f"argus run close --sweep {run_id}"


def test_next_step_offers_a_waiver_once_a_sweep_found_no_log_source(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    oid = _ob(conn, run_id, K.BACKEND_SWEEP, "backend")
    triage._record_sweep(conn, run_id, None)
    assert fsm.next_step(conn, run_id) == f"argus run close {run_id} --waive {oid} <reason>"


def test_a_sweep_with_no_log_source_ends_exploring_and_the_close_gate_offers_the_waiver(
    conn: sqlite3.Connection,
) -> None:
    """No Grafana: the sweep is recorded as not run and stays OPEN for the close Gate, so T10 may pass."""
    run_id = _run_at(conn, S.EXPLORING)
    _page(conn, run_id, "/dashboard", Q.DONE)
    oid = _ob(conn, run_id, K.BACKEND_SWEEP, "backend")
    assert fsm.next_step(conn, run_id) == f"argus run close --sweep {run_id}"
    triage._record_sweep(conn, run_id, None)
    assert _reasons(conn, "exploration_done", run_id) == []
    run = runs.get(conn, run_id)
    assert run is not None and run.status is S.AWAITING_CLOSE_DECISION
    assert fsm.next_step(conn, run_id) == f"argus run close {run_id} --waive {oid} <reason>"


def _traced(conn: sqlite3.Connection, run_id: str, n: int) -> None:
    with db.write(conn):
        for i in range(n):
            events.append(conn, run_id, "prepass", "net.trace", {}, trace_id=f"{i:032x}", ts_ms=1_000 + i)


def test_a_sweep_the_call_cap_cut_short_is_partial_and_the_run_closes_blocked(conn: sqlite3.Connection) -> None:
    """A sweep that skipped 285 ids reported as passed."""
    run_id = _run_at(conn, S.EXPLORING)
    _page(conn, run_id, "/dashboard", Q.DONE)
    _ob(conn, run_id, K.BACKEND_SWEEP, "backend")
    _traced(conn, run_id, 485)
    assert triage._record_sweep(conn, run_id, [[], [], [], []], planned=4, left_out=285) is OB.UNVERIFIED
    (ev,) = events.of_type(conn, triage.SWEEP_RECORDED, run_id=run_id)
    assert (ev.payload["outcome"], ev.payload["swept"], ev.payload["left_out"]) == ("UNVERIFIED", 200, 285)
    run = runs.get(conn, run_id)
    assert run is not None and (run.status, run.qa_status) == (S.CLOSED, QAStatus.BLOCKED)


def test_error_lines_fail_a_sweep_whatever_the_cap_left_out(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.EXPLORING)
    page = _page(conn, run_id, "/dashboard", Q.DONE)
    _ob(conn, run_id, K.BACKEND_SWEEP, "backend")
    _traced(conn, run_id, 10)
    obs = BugObservation(route_pattern="/dashboard", title="Backend errors", symptom="boom", severity=Severity.HIGH)
    found = [triage.Finding(page, obs, None, None, None)]
    assert triage._record_sweep(conn, run_id, [["ERROR boom"]], planned=1, findings=found, left_out=5) is OB.FAILED


def test_a_pause_says_why_the_run_waits_and_an_older_one_is_read_by_its_shape(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.PREPASS_RUNNING)
    conn.execute("UPDATE runs SET build = 'a' WHERE run_id = ?", (run_id,))
    older: list[tuple[dict[str, JsonValue], str]] = [  # T7 as it was written before the `pause` field
        ({"build": "a", "decision": 1, "env": "health: HTTP 500"}, "env"),
        ({"build": "b", "decision": 2, "env": None}, "build"),  # another Build than the Run's
        ({"build": "a", "decision": 3, "env": None}, "sign-in"),
        ({"build": None, "decision": 4, "env": None}, "sign-in"),  # the Build was unknown
    ]
    with db.write(conn):
        for body, _ in older:
            events.append(conn, run_id, fsm.PREPASS, fsm.TRANSITION_EVENT, {**body, "transition": "T7"})
    run = _run(conn, run_id)
    assert [p["pause"] for p in fsm.pauses(conn, run)] == [why for _, why in older]
    with db.write(conn):  # written now: the field says it, whatever the shape
        fsm.pause(conn, run_id, "sign-in", "sign-in expired: sign in again", "b", 7)
    last = fsm.pauses(conn, run)[-1]
    assert (last["pause"], last["build"], last["env"], last["transition"]) == ("sign-in", "b", None, "T7")
    assert events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id)[-1].actor == fsm.PREPASS
    assert _status(conn, run_id) is S.AWAITING_PLAN_APPROVAL and decisions.get(conn, int(str(last["decision"])))
    assert [p["decision"] for p in fsm.pauses(conn, run, after_seq=2)] == [3, 4, last["decision"]]


def _lease(conn: sqlite3.Connection, run_id: str, route: str) -> str:
    _page(conn, run_id, route)
    with db.write(conn):
        claimed = run_pages.claim_next(conn, run_id, now=db.now_ms(), ttl_ms=180_000)
    assert claimed and claimed.lease_id
    return claimed.lease_id


def test_next_step_waits_on_a_lease_when_a_lean_run_cannot_claim(conn: sqlite3.Connection) -> None:
    run_id = _run_at(conn, S.EXPLORING)
    conn.execute("UPDATE runs SET budget = ? WHERE run_id = ?", (BudgetMode.LEAN.value, run_id))
    lease = _lease(conn, run_id, "/dashboard")
    _page(conn, run_id, "/items")  # QUEUED, but a lean Run holds one lease at a time
    assert fsm.next_step(conn, run_id) == f"argus run record-page {lease}"


def test_next_step_waits_on_a_lease_when_max_explorers_are_live(conn: sqlite3.Connection) -> None:
    other, run_id = _run_at(conn, S.EXPLORING), _run_at(conn, S.DISPATCHED)
    theirs = _lease(conn, other, "/dashboard")
    _page(conn, run_id, "/items")
    assert fsm.next_step(conn, run_id) == f"argus run claim-page {run_id}"  # 1 live of the default 3
    assert fsm.next_step(conn, run_id, max_explorers=1) == f"argus run record-page {theirs}"
    mine = _lease(conn, run_id, "/members")
    assert fsm.next_step(conn, run_id, max_explorers=2) == f"argus run record-page {mine}"  # its own lease first


# ---------------------------------------------------------------- a sweep's bugs at the close Gate


def _sweep_finding(conn: sqlite3.Connection, error_class: str, own: bool | None) -> triage.Finding:
    obs = BugObservation(route_pattern="/dashboard", title="Backend errors", symptom="boom", severity=Severity.HIGH)
    return triage.Finding(ensure_page(conn, "/dashboard"), replace(obs, error_class=error_class), own, None, None)


def _swept_at_the_close_gate(conn: sqlite3.Connection, *owns: bool) -> tuple[str, list[str]]:
    """A VERIFY Run whose pages were all cleared (T9), then a sweep that finds one new bug per `owns`, in order."""
    run_id = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    _ob(conn, run_id, K.BACKEND_SWEEP, "backend")
    classes = [f"{run_id}Error{i}" for i in range(len(owns))]
    findings = [_sweep_finding(conn, c, own) for c, own in zip(classes, owns, strict=True)]
    assert triage._record_sweep(conn, run_id, [["ERROR boom"]], planned=1, findings=findings) is OB.FAILED
    found = events.of_type(conn, triage.SWEEP_RECORDED, run_id=run_id)[-1].payload["bug_ids"]
    assert isinstance(found, list)
    by_class = {b.error_class: b.bug_id for b in filter(None, (bugs.get(conn, str(i)) for i in found))}
    return run_id, [by_class[c] for c in classes]


def test_a_swept_bug_holds_the_close_gate_until_its_second_strike(conn: sqlite3.Connection) -> None:
    run_id, [bug] = _swept_at_the_close_gate(conn, True)
    run = _run(conn, run_id)
    assert (run.status, run.qa_status) == (S.AWAITING_CLOSE_DECISION, None)
    assert fsm.close_gate(conn, run) == [f"suspected bug {bug} has had no second-strike attempt"]
    assert fsm.next_step(conn, run_id) == f"argus bug reverify {bug} --run {run_id}"
    triage.record_reverify(conn, run_id, bug, True)
    assert (_run(conn, run_id).status, _run(conn, run_id).qa_status) == (S.CLOSED, QAStatus.FAILED)


def test_a_sweep_links_its_own_change_bug_and_fails_on_any_of_its_bugs(conn: sqlite3.Connection) -> None:
    run_id, [theirs, mine] = _swept_at_the_close_gate(conn, False, True)
    [o] = coverage.for_run(conn, run_id, kind=K.BACKEND_SWEEP)
    assert o.bug_id == mine != theirs  # the own-change bug, not the first one found
    run_id, [first, second] = _swept_at_the_close_gate(conn, True, True)
    triage.record_reverify(conn, run_id, first, None)  # stays SUSPECTED
    triage.record_reverify(conn, run_id, second, True)
    assert (_run(conn, run_id).status, _run(conn, run_id).qa_status) == (S.CLOSED, QAStatus.FAILED)


def test_answer_refuses_another_runs_own_question(conn: sqlite3.Connection) -> None:
    run_a, run_b = _run_at(conn, S.AWAITING_CLOSE_DECISION), _run_at(conn, S.AWAITING_CLOSE_DECISION)
    bug = _bug(conn, run_b)
    asked = decisions.ask(conn, f"cannot place {bug}", run_id=run_b, gate="close", bug_id=bug, blocking=True)
    with pytest.raises(FsmError, match=f"decision {asked} is {run_b}'s"):
        fsm.answer(conn, run_a, asked, "yes")
    got = decisions.get(conn, asked)
    assert got is not None and got.answer is None
    assert [s.own_change for s in bugs.run_sightings(conn, run_b)] == [False]
    assert _status(conn, run_b) is S.AWAITING_CLOSE_DECISION


@pytest.mark.parametrize("status", sorted(fsm.CONFIRMED))
def test_unlinked_bug_blocks_and_explains_close(conn: sqlite3.Connection, status: BugStatus) -> None:
    r = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    _ob(conn, r, status=OB.VERIFIED)
    bug_id = _bug(conn, r, status=status, own=True)
    run = fsm.close(conn, r, "human")
    assert run.qa_status is QAStatus.BLOCKED
    for text in (run_view.status(conn, r), run_view.report_md(conn, run, None), fsm.comment(conn, run)):
        assert bug_id in text and "no failed obligation" in text
    b = bugs.get(conn, bug_id)
    assert b and "evidence -" in tables.bug_detail(conn, b, bugs.sightings(conn, bug_id))


def test_page_stays_open_for_sweep_and_bug_check(conn: sqlite3.Connection) -> None:
    r = _run_at(conn, S.AWAITING_CLOSE_DECISION)
    page = _page(conn, r, "/dashboard", Q.DONE)
    oid = _ob(conn, r, page_id=page)
    _ob(conn, r, K.BACKEND_SWEEP, "backend")
    with db.write(conn):
        fsm.advance(conn, r)
    assert "--sweep" in fsm.next_step(conn, r)
    bug = _bug(conn, r)
    triage._record_sweep(conn, r, [])
    assert [o.obligation_id for o in coverage.for_run(conn, r, status=OB.OPEN)] == [oid]
    triage.record_reverify(conn, r, bug, None)
    assert _run(conn, r).status is S.CLOSED
    assert coverage.for_run(conn, r, kind=K.ACCEPTANCE_CRITERION)[0].status is OB.UNVERIFIED
