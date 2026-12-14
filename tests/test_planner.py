"""engine/planner.py: the run pages and coverage obligations of T3, and the re-plan of T15."""

import sqlite3
from collections.abc import Callable, Collection, Sequence
from pathlib import Path

import msgspec
import pytest

import sweep_support as logs
from argus.codemap.impact import ImpactHit
from argus.core.enums import (
    BudgetMode,
    ObligationKind,
    ObligationStatus,
    PageReason,
    PrepassResult,
    QAStatus,
    ResolvedBy,
    RunMode,
    RunStatus,
)
from argus.core.models import BugObservation, RunRecord, encode_json
from argus.engine import fsm, hydrator, leases, planner, prepass, unverified
from argus.engine.decisions import DecisionError
from argus.engine.planner import PlanError
from argus.engine.ports import EnvReport, PageOutcome
from argus.store import coverage, db, decisions, events, route_values, run_pages, runs
from argus.store.cas import CAS
from argus.store.pages import ensure_page
from twin_workspace import declare_routes

KEY = "DEMO-7"
AC = [f"AC-{n}" for n in range(6)]  # indexed by number: AC[1] is the first criterion
K = ObligationKind


class FakeFacts:
    def __init__(self, hits: Sequence[ImpactHit] = (), dark: dict[int, dict[str, list[str]]] | None = None) -> None:
        self.hint: Callable[[int, str], str] = lambda *_: ""
        self.hits = list(hits)
        self.dark = dark or {}

    def touched_files(self, ticket_key: str) -> set[str]:
        return {"web:src/Dashboard.tsx"}

    def impact_of_files(self, files: Collection[str]) -> Sequence[ImpactHit]:
        return self.hits

    def impact_of_pages(self, page_ids: Collection[int]) -> Sequence[ImpactHit]:
        return self.hits

    def search_code(self, text: str, *, limit: int = 20) -> Sequence[ImpactHit]:
        return []

    def dark_features(self, page_id: int) -> dict[str, list[str]]:
        return self.dark.get(page_id, {})

    def sweep_required(self, ticket_key: str) -> bool | None:
        return True

    def services(self, page_id: int) -> list[str]:
        return []

    def criterion_hint(self, page_id: int, text: str) -> str:
        return self.hint(page_id, text)

    def place(self, page_id: int, obs: BugObservation) -> tuple[set[str], str] | None:
        return None


@pytest.fixture
def cas(tmp_path: Path) -> CAS:
    return CAS(tmp_path / "cas")


def _pages(conn: sqlite3.Connection, *routes: str, risk: dict[str, float] | None = None) -> dict[str, int]:
    with db.write(conn):
        ids = {r: ensure_page(conn, r) for r in routes}
        for r, v in (risk or {}).items():
            conn.execute("UPDATE pages SET risk = ? WHERE page_id = ?", (v, ids[r]))
    return ids


def _hit(page_id: int, route: str, score: float) -> ImpactHit:
    return ImpactHit(page_id=page_id, route=route, score=score, depth=0)


def _hydrated(
    conn: sqlite3.Connection,
    cas: CAS,
    facts: FakeFacts,
    text: str,
    budget: BudgetMode = BudgetMode.STANDARD,
    review: bool = False,
) -> RunRecord:
    with db.write(conn):
        run = runs.create(conn, mode=RunMode.VERIFY, ticket_key=KEY, budget=budget, review=review, ts_ms=1)
    t = hydrator.ticket_from_paste(text, KEY)
    return hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=facts,
        ticket=t,
    )


def _obligations(conn: sqlite3.Connection, run_id: str, kind: ObligationKind) -> dict[str, tuple[int | None, str]]:
    return {o.ref: (o.page_id, o.status.value) for o in coverage.for_run(conn, run_id, kind=kind)}


def _transitions(conn: sqlite3.Connection, run_id: str) -> list[str]:
    return [str(e.payload["transition"]) for e in events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id)]


# ---------------------------------------------------------------- plan (T3, then the Gate)


def test_pages_get_reasons_and_priorities_and_an_empty_gate_passes(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard", "/inbox", "/settings", risk={"/dashboard": 0.25, "/settings": 0.5})
    declare_routes(conn)
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 4.0), _hit(p["/inbox"], "/inbox", 2.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: the badge on /inbox shows the count")
    after = planner.plan(conn, cas, run.run_id, facts, extra_routes=["/settings"])
    assert after.status is RunStatus.PREPASS_RUNNING  # nothing to decide: the plan Gate passes on its own (6.4)
    assert _transitions(conn, run.run_id) == ["T2", "T3", "T4", "T5"]
    assert len(events.of_type(conn, fsm.AUTO_PASS_EVENT, run_id=run.run_id)) == 1
    got = {rp.route: (rp.reason, rp.priority) for rp in run_pages.for_run(conn, run.run_id)}
    assert got == {
        "/inbox": (PageReason.TICKET, 0.5 + 1.0),
        "/settings": (PageReason.TICKET, 1.0 + 0.5),
        "/dashboard": (PageReason.IMPACT, 1.0 + 0.25),
    }
    assert _obligations(conn, run.run_id, K.ACCEPTANCE_CRITERION) == {AC[1]: (p["/inbox"], "OPEN")}
    assert _obligations(conn, run.run_id, K.IMPACTED_PAGE) == {r: (i, "OPEN") for r, i in p.items()}
    assert len(coverage.for_run(conn, run.run_id, kind=K.BACKEND_SWEEP)) == 1
    assert coverage.for_run(conn, run.run_id, kind=K.DARK_FEATURE) == []


def test_an_acceptance_criterion_page_is_its_route_then_word_overlap_then_the_top_hit(
    conn: sqlite3.Connection, cas: CAS
) -> None:
    p = _pages(conn, "/dashboard", "/inbox", "/user-settings", "/items/:itemId")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 3.0)])
    text = "\n".join(
        [
            "Many",
            "AC1: the settings link on /inbox works",
            "AC2: the settings form saves",
            "AC3: it works for everyone",
            "AC4: opening /items/42 shows the item",
        ]
    )
    run = _hydrated(conn, cas, facts, text)
    planner.plan(conn, cas, run.run_id, facts)
    pages_of = {ref: page for ref, (page, _) in _obligations(conn, run.run_id, K.ACCEPTANCE_CRITERION).items()}
    assert pages_of == {
        AC[1]: p["/inbox"],
        AC[2]: p["/user-settings"],
        AC[3]: p["/dashboard"],
        AC[4]: p["/items/:itemId"],
    }
    reasons = {rp.route: rp.reason for rp in run_pages.for_run(conn, run.run_id)}
    assert reasons == dict.fromkeys(("/inbox", "/user-settings", "/dashboard", "/items/:itemId"), PageReason.TICKET)


@pytest.mark.parametrize(("budget", "expected"), [(BudgetMode.STANDARD, 0), (BudgetMode.DEEP, 3)])
def test_only_a_deep_run_owes_its_dark_features(
    conn: sqlite3.Connection, cas: CAS, budget: BudgetMode, expected: int
) -> None:
    p = _pages(conn, "/dashboard", "/inbox")
    dark = {p["/dashboard"]: {"flag": ["showBeta"], "query_param": ["tab"]}, p["/inbox"]: {"overlay": ["help"]}}
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 2.0), _hit(p["/inbox"], "/inbox", 1.0)], dark)
    run = _hydrated(conn, cas, facts, "Badge\nAC1: the badge shows the count", budget)
    planner.plan(conn, cas, run.run_id, facts)
    found = coverage.for_run(conn, run.run_id, kind=K.DARK_FEATURE)
    assert len(found) == expected
    if expected:
        assert {(o.page_id, o.ref) for o in found} == {
            (p["/dashboard"], "/dashboard flag:showBeta"),
            (p["/dashboard"], "/dashboard query_param:tab"),
            (p["/inbox"], "/inbox overlay:help"),
        }


def test_no_page_at_all_is_refused_with_a_hint(conn: sqlite3.Connection, cas: CAS) -> None:
    run = _hydrated(conn, cas, FakeFacts(), "Badge\nAC1: the badge shows the count")
    with pytest.raises(PlanError, match="--page"):
        planner.plan(conn, cas, run.run_id, FakeFacts())
    with pytest.raises(PlanError, match="/nowhere"):
        planner.plan(conn, cas, run.run_id, FakeFacts(), extra_routes=["/nowhere"])
    assert runs.get(conn, run.run_id) == run
    assert run_pages.for_run(conn, run.run_id) == []
    assert coverage.for_run(conn, run.run_id) == []


def test_a_refused_plan_guard_writes_nothing(
    conn: sqlite3.Connection, cas: CAS, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(fsm.GUARDS, "plan_complete", lambda *a: ["not complete"])
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: x")
    with pytest.raises(fsm.GuardRefused):
        planner.plan(conn, cas, run.run_id, facts)
    assert run_pages.for_run(conn, run.run_id) == []
    assert coverage.for_run(conn, run.run_id) == []


def test_page_approval_is_explicit_and_only_for_this_run(conn: sqlite3.Connection, cas: CAS) -> None:
    ids = _pages(conn, "/home")
    declare_routes(conn)
    orphan = ensure_page(conn, "/archive")
    facts = FakeFacts([_hit(ids["/home"], "/home", 1)])
    run = _hydrated(conn, cas, facts, "Home\nAC1: /home shows the title", review=True)
    rid = run.run_id
    other = _hydrated(conn, cas, facts, "Home\nAC1: /home shows the title")
    decisions.answer(conn, decisions.ask(conn, "Include /archive?", page_id=orphan), "yes")
    after = planner.plan(conn, cas, rid, facts, extra_routes=["/archive"])
    (question,) = fsm.open_ambiguities(conn, after, run_only=True)
    assert question.page_id == orphan and "/archive" in question.question
    assert not route_values.direct(conn, "/archive", rid)
    with pytest.raises(fsm.GuardRefused):
        fsm.approve(conn, rid, fsm.HUMAN)
    with pytest.raises(DecisionError):
        fsm.answer(conn, other.run_id, question.decision_id, "yes")
    for answer in ("no", "yes but not this page", "ok"):
        with pytest.raises(DecisionError):
            fsm.answer(conn, rid, question.decision_id, answer)
    fsm.answer(conn, rid, question.decision_id, "Yes")
    assert route_values.direct(conn, "/archive", rid)
    assert not route_values.direct(conn, "/archive", other.run_id)
    ticket = hydrator.ticket_from_paste("Archive\nAC1: /home shows a link", KEY)
    after = planner.replan(conn, cas, rid, facts, ticket)
    assert not fsm.open_ambiguities(conn, after, run_only=True)
    assert "/archive" in _obligations(conn, rid, K.IMPACTED_PAGE)
    assert fsm.approve(conn, rid, fsm.HUMAN).status is RunStatus.PREPASS_RUNNING
    assert (
        planner.plan(conn, cas, other.run_id, facts, extra_routes=["/archive"]).status
        is RunStatus.AWAITING_PLAN_APPROVAL
    )


def test_stale_page_needs_a_decision_until_its_route_returns(conn: sqlite3.Connection, cas: CAS) -> None:
    pid = _pages(conn, "/home")["/home"]
    declare_routes(conn)
    facts = FakeFacts([_hit(pid, "/home", 1)])
    text = "Home\nAC1: /home shows the title"
    run = _hydrated(conn, cas, facts, text)
    conn.execute("UPDATE repos SET head_sha=NULL")
    after = planner.plan(conn, cas, run.run_id, facts)
    assert after.status is RunStatus.AWAITING_PLAN_APPROVAL
    assert "--answer" in fsm.next_step(conn, run.run_id)
    conn.execute("UPDATE repos SET head_sha='fresh'")
    assert (
        planner.replan(conn, cas, run.run_id, facts, hydrator.ticket_from_paste(text, KEY)).status
        is RunStatus.PREPASS_RUNNING
    )
    assert not decisions.approved_pages(conn, run.run_id)


def test_an_explore_run_queues_its_targets(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/items/:itemId", "/items/:itemId/detail")
    with db.write(conn):
        run = runs.create(conn, mode=RunMode.EXPLORE, ts_ms=1)
        events.append(conn, run.run_id, "human", "run.started", {"targets": ["/items/1"]}, ts_ms=1)
    facts = FakeFacts([_hit(p["/items/:itemId/detail"], "/items/:itemId/detail", 1.0)])
    hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=facts,
        ticket=None,
    )
    assert planner.plan(conn, cas, run.run_id, facts).status is RunStatus.PREPASS_RUNNING
    got = {rp.route: (rp.reason, rp.priority) for rp in run_pages.for_run(conn, run.run_id)}
    assert got == {
        "/items/:itemId": (PageReason.TARGET, 1.0),
        "/items/:itemId/detail": (PageReason.IMPACT, 1.0),
    }
    assert coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION) == []


def test_a_blocking_ambiguity_holds_the_plan_gate_only_with_review(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    text = "Badge\nAC1: the limit is TBD\nAC2: shows the count"
    run = _hydrated(conn, cas, facts, text, review=True)
    after = planner.plan(conn, cas, run.run_id, facts)
    assert after.status is RunStatus.AWAITING_PLAN_APPROVAL
    assert _transitions(conn, run.run_id) == ["T2", "T3", "T4"]
    assert _obligations(conn, run.run_id, K.ACCEPTANCE_CRITERION)[AC[1]][1] == "OPEN"  # the human is asked


def _approve_dashboard(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    (question,) = decisions.open_blocking(conn, KEY, run_id, gate="plan", run_only=True)
    assert question.page_id and "/dashboard" in question.question
    return fsm.answer(conn, run_id, question.decision_id, "yes")


def test_without_review_an_unsettled_criterion_is_unverified_at_plan_time_and_the_run_goes_on(
    conn: sqlite3.Connection, cas: CAS
) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: the limit is TBD\nAC2: shows the count")
    planner.plan(conn, cas, run.run_id, facts)
    after = _approve_dashboard(conn, run.run_id)
    assert after.status is RunStatus.PREPASS_RUNNING and _transitions(conn, run.run_id) == ["T2", "T3", "T4", "T5"]
    found = {o.ref: o for o in coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)}
    assert (found[AC[1]].status, found[AC[2]].status) == (ObligationStatus.UNVERIFIED, ObligationStatus.OPEN)
    assert found[AC[1]].waiver_reason == unverified.NOT_SETTLED
    assert [pg.step for pg in run_pages.for_run(conn, run.run_id) if pg.step] == [AC[2]]  # nothing to explore for AC1
    assert decisions.open_blocking(conn, KEY, run.run_id)  # the question stays for the human
    assert fsm.qa_status(conn, after) is QAStatus.BLOCKED


def test_a_criterion_the_ticket_has_since_settled_is_planned_whatever_its_old_question(
    conn: sqlite3.Connection, cas: CAS
) -> None:
    """The question asked about "TBD" stays open, but it is about text no longer on the ticket."""
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    _hydrated(conn, cas, facts, "Badge\nAC1: the limit is TBD\nAC2: shows the count")  # an earlier Run asked
    run = _hydrated(conn, cas, facts, "Badge\nAC1: the limit is 50\nAC2: shows the count")
    planner.plan(conn, cas, run.run_id, facts)
    found = {o.ref: o for o in coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)}
    assert (found[AC[1]].status, found[AC[1]].waiver_reason) == (ObligationStatus.OPEN, None)


def test_a_code_hint_is_kept_as_the_criterions_hint_and_changes_nothing_else(
    conn: sqlite3.Connection, cas: CAS
) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: the limit is TBD\nAC2: shows the count")
    seen: list[tuple[int, str]] = []

    def hint(page_id: int, text: str) -> str:
        seen.append((page_id, text))
        return "Limit max 200 (LimitValidator)"

    facts.hint = hint
    planner.plan(conn, cas, run.run_id, facts)
    found = {o.ref: o for o in coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)}
    # a hint to check: the criterion is explored, and the hint stays with it to cap whatever is recorded
    assert (found[AC[1]].status, found[AC[1]].waiver_reason) == (ObligationStatus.OPEN, None)
    assert found[AC[1]].hint == f"{unverified.NOT_SETTLED}{unverified.HINTED}Limit max 200 (LimitValidator)"
    assert seen == [(p["/dashboard"], "the limit is TBD")]  # asked only for the unsettled criterion
    assert sorted(pg.step for pg in run_pages.for_run(conn, run.run_id) if pg.step) == [AC[1], AC[2]]
    assert (found[AC[2]].waiver_reason, found[AC[2]].hint) == (None, None)


def test_a_jira_comment_that_names_the_criterion_is_quoted_ahead_of_the_code(
    conn: sqlite3.Connection, cas: CAS
) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: the limit is TBD\nAC2: the colour is TBD")
    dossier = hydrator.load(cas, run)
    assert dossier.ticket
    said = ("AC12 is fine", "For ac 1 the limit\nis 200, password=hunter2 " + "x" * 300)
    with db.write(conn):
        ticket = msgspec.structs.replace(dossier.ticket, comments=said)
        h = cas.put(encode_json(msgspec.structs.replace(dossier, ticket=ticket)))
        runs.set_fields(conn, run.run_id, {"dossier_cas": h})
    assert hydrator.ticket_hash(ticket) == hydrator.ticket_hash(dossier.ticket)  # a new comment is not drift
    facts.hint = lambda page_id, text: "Limit: max 200 (V)"
    planner.plan(conn, cas, run.run_id, facts)
    found = {o.ref: o.hint or "" for o in coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)}
    quote = found[AC[1]].removeprefix(unverified.NOT_SETTLED + unverified.COMMENTED)
    assert quote.startswith('"For ac 1 the limit is 200, password=') and "hunter2" not in quote
    assert len(quote) == planner.COMMENT_CAP + 2 and unverified.HINTED not in found[AC[1]]
    assert found[AC[2]] == f"{unverified.NOT_SETTLED}{unverified.HINTED}Limit: max 200 (V)"  # no comment names it


def test_with_the_sweep_switched_off_no_sweep_is_planned_or_re_planned(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: shows the count")
    planner.plan(conn, cas, run.run_id, facts, sweep=False)
    assert not coverage.for_run(conn, run.run_id, kind=K.BACKEND_SWEEP)
    with db.write(conn):
        conn.execute("UPDATE runs SET status = 'AWAITING_CLOSE_DECISION' WHERE run_id = ?", (run.run_id,))
    new = hydrator.ticket_from_paste("Badge\nAC1: shows the total", KEY)
    planner.replan(conn, cas, run.run_id, facts, new, sweep=False)
    assert not coverage.for_run(conn, run.run_id, kind=K.BACKEND_SWEEP)


def test_an_answered_question_gives_its_criterion_a_normal_obligation(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: the limit is TBD")
    with db.write(conn):
        for d in decisions.open_blocking(conn, KEY, run.run_id):
            decisions.answer(conn, d.decision_id, "the limit is 50")
    planner.plan(conn, cas, run.run_id, facts)
    assert _obligations(conn, run.run_id, K.ACCEPTANCE_CRITERION)[AC[1]][1] == "OPEN"
    assert [pg.step for pg in run_pages.for_run(conn, run.run_id) if pg.step] == [AC[1]]


# ---------------------------------------------------------------- replan (T15)


@pytest.mark.parametrize("waiting", [RunStatus.AWAITING_PLAN_APPROVAL, RunStatus.AWAITING_CLOSE_DECISION])
def test_replan_keeps_unchanged_verified_criteria_and_drops_open_ones_that_left(
    conn: sqlite3.Connection, cas: CAS, waiting: RunStatus
) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    old = "Badge\nAC1: shows the count\nAC2: hides at zero\nAC3: blinks\nAC4: is blue"
    run = _hydrated(conn, cas, facts, old)
    planner.plan(conn, cas, run.run_id, facts)
    _approve_dashboard(conn, run.run_id)
    ids = {o.ref: o.obligation_id for o in coverage.for_run(conn, run.run_id)}
    with db.write(conn):
        for ref in (AC[1], AC[2], AC[4]):
            coverage.resolve(conn, ids[ref], ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
        coverage.resolve(conn, ids[AC[3]], ObligationStatus.FAILED, ResolvedBy.EXPLORER)  # it left: it decides nothing
        conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (waiting.value, run.run_id))
        conn.execute("UPDATE run_pages SET status = 'DONE', attempts = 2 WHERE run_id = ?", (run.run_id,))
    new = hydrator.ticket_from_paste("Badge\nAC1: shows the count\nAC2: hides when empty\nAC5: is round", KEY)
    assert hydrator.check_drift(conn, cas, run.run_id, new)

    after = planner.replan(
        conn,
        cas,
        run.run_id,
        facts,
        new,
    )

    assert after.status is RunStatus.PREPASS_RUNNING  # the drift is re-planned: nothing left to decide
    assert after.ticket_hash == hydrator.ticket_hash(new)
    assert _transitions(conn, run.run_id)[-3:] == ["T15", "T4", "T5"]
    acs = {o.ref: (o.status, o.text) for o in coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)}
    assert acs == {
        AC[1]: (ObligationStatus.VERIFIED, "shows the count"),
        AC[2]: (ObligationStatus.OPEN, "hides when empty"),
        AC[4]: (ObligationStatus.VERIFIED, "is blue"),  # verified before it left: kept as history; the rest go
        AC[5]: (ObligationStatus.OPEN, "is round"),
    }
    (deleted,) = events.of_type(conn, "obligation.deleted", run_id=run.run_id)
    assert deleted.payload == {"kind": "acceptance_criterion", "ref": AC[3]}
    (drift,) = coverage.for_run(conn, run.run_id, kind=K.DRIFT)
    assert (drift.status, drift.resolved_by) == (ObligationStatus.VERIFIED, ResolvedBy.COORDINATOR)
    assert not hydrator.check_drift(conn, cas, run.run_id, new)
    d = hydrator.load(cas, after)
    assert d.ticket == new
    # nobody re-queues at the close Gate without --review: the changed and the new criterion are explored again
    steps = {pg.step: (pg.status.value, pg.attempts) for pg in run_pages.for_run(conn, run.run_id) if pg.step}
    assert steps == {AC[1]: ("DONE", 2), AC[2]: ("QUEUED", 0), AC[5]: ("QUEUED", 0)}


def test_replan_is_refused_outside_a_gate(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: x")
    new = hydrator.ticket_from_paste("Badge\nAC1: y", KEY)
    with pytest.raises(PlanError, match="HYDRATED"):
        planner.replan(
            conn,
            cas,
            run.run_id,
            facts,
            new,
        )
    assert runs.get(conn, run.run_id) == run


def test_replan_warns_about_untested_roles(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: x")
    planner.plan(conn, cas, run.run_id, facts)
    conn.execute("UPDATE runs SET status = 'AWAITING_PLAN_APPROVAL' WHERE run_id = ?", (run.run_id,))
    new = hydrator.ticket_from_paste("Badge\nAC1: As an auditor, I see the count", KEY)
    after = planner.replan(
        conn,
        cas,
        run.run_id,
        facts,
        new,
    )
    assert [a for a in hydrator.load(cas, after).ambiguities if not a.blocking and "auditor" in a.question]


def test_a_criterion_that_turns_unsettled_in_a_replan_is_unverified_and_has_no_step(
    conn: sqlite3.Connection, cas: CAS
) -> None:
    """The re-plan is what asks about it, so the plan counts it as unsettled before the question is stored."""
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: shows the count\nAC2: hides at zero")
    planner.plan(conn, cas, run.run_id, facts)
    with db.write(conn):
        conn.execute("UPDATE runs SET status = 'AWAITING_CLOSE_DECISION' WHERE run_id = ?", (run.run_id,))
    new = hydrator.ticket_from_paste("Badge\nAC1: shows the count\nAC2: hides at zero, limit TBD", KEY)
    after = planner.replan(
        conn,
        cas,
        run.run_id,
        facts,
        new,
    )
    found = {o.ref: o for o in coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)}
    assert (found[AC[2]].status, found[AC[2]].waiver_reason) == (ObligationStatus.UNVERIFIED, unverified.NOT_SETTLED)
    assert [pg.step for pg in run_pages.for_run(conn, run.run_id) if pg.step] == [AC[1]]  # nothing to explore for AC2
    with db.write(conn):
        coverage.resolve(conn, found[AC[1]].obligation_id, ObligationStatus.VERIFIED, ResolvedBy.EXPLORER)
    assert fsm.qa_status(conn, after) is QAStatus.BLOCKED  # whatever the rest shows


def test_a_replan_plans_a_criterion_whose_question_a_human_answered_before(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    old = _hydrated(conn, cas, facts, "Badge\nAC1: the limit is TBD")  # an earlier Run asked, and a human answered
    with db.write(conn):
        for d in decisions.open_blocking(conn, KEY, old.run_id):
            decisions.answer(conn, d.decision_id, "the limit is 50")
    run = _hydrated(conn, cas, facts, "Badge\nAC1: shows the count")
    planner.plan(conn, cas, run.run_id, facts)
    with db.write(conn):
        conn.execute("UPDATE runs SET status = 'AWAITING_CLOSE_DECISION' WHERE run_id = ?", (run.run_id,))
    new = hydrator.ticket_from_paste("Badge\nAC1: the limit is TBD", KEY)
    planner.replan(
        conn,
        cas,
        run.run_id,
        facts,
        new,
    )
    (ac,) = coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)
    assert (ac.status, ac.waiver_reason) == (ObligationStatus.OPEN, None)
    assert [pg.step for pg in run_pages.for_run(conn, run.run_id) if pg.step] == [AC[1]]


def test_drift_keeps_pages_open_through_replan_and_build_change(conn: sqlite3.Connection, cas: CAS) -> None:
    """The whole path, no status set by hand: nobody explores, and drift holds the close Gate; the
    ticket's criteria change; the re-plan sends the Run back to its pre-pass, and that meets another Build."""
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run_id = _hydrated(conn, cas, facts, "Badge\nAC1: shows the count\nAC2: is red").run_id
    planner.plan(conn, cas, run_id, facts)
    _approve_dashboard(conn, run_id)
    assert prepass.apply_env(conn, run_id, EnvReport(build="a", healthy=True))
    for task in prepass.pending(conn, run_id):
        prepass.record(conn, run_id, task.page_id, PageOutcome(result=PrepassResult.CLEAN), facts=facts)
    prepass.finish(conn, run_id)
    start = db.now_ms()
    for n in range(3 * leases.MAX_ATTEMPTS + 1):  # three steps, and no explorer records one: every lease runs out
        leases.claim(conn, run_id, now=start + 2 * n * leases.LEASE_TTL_MS)
    new = hydrator.ticket_from_paste("Badge\nAC1: shows the count\nAC2: is blue", KEY)
    assert hydrator.check_drift(conn, cas, run_id, new) == "criteria"
    logs.trace(conn, run_id)
    logs.submit(conn, run_id, [[]])  # the last thing owed before the close Gate

    def on_page() -> dict[str, tuple[ObligationStatus, ResolvedBy | None]]:
        return {o.ref: (o.status, o.resolved_by) for o in coverage.for_run(conn, run_id) if o.page_id}

    pending = (ObligationStatus.OPEN, None)
    assert on_page() == dict.fromkeys((AC[1], AC[2], "/dashboard"), pending)
    assert (
        planner.replan(
            conn,
            cas,
            run_id,
            facts,
            new,
        ).status
        is RunStatus.PREPASS_RUNNING
    )
    assert on_page()[AC[1]] == pending

    assert prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=True))

    assert on_page() == dict.fromkeys((AC[1], AC[2], "/dashboard"), (ObligationStatus.OPEN, None))
    assert {pg.status.value for pg in run_pages.for_run(conn, run_id)} == {"QUEUED"}
    assert [t.page_id for t in prepass.pending(conn, run_id)] == [p["/dashboard"]]  # its old result is gone


# ---------------------------------------------------------------- criterion steps


def test_a_criterion_is_its_own_step_and_a_page_step_cannot_resolve_it(conn: sqlite3.Connection, cas: CAS) -> None:
    """A criterion over two surfaces was pinned to one page step, so that page's explorer verified it there."""
    p = _pages(conn, "/units", "/unit-alerts")
    facts = FakeFacts([_hit(p["/units"], "/units", 2.0), _hit(p["/unit-alerts"], "/unit-alerts", 1.0)])
    run = _hydrated(conn, cas, facts, "Alerts\nAC1: a unit alert raised on the units list shows on the alerts page")
    planner.plan(conn, cas, run.run_id, facts)
    rows = run_pages.for_run(conn, run.run_id)
    (ac,) = coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)
    (step,) = [r for r in rows if r.step]
    assert (step.step, step.page_id, step.reason) == (AC[1], ac.page_id, PageReason.TICKET)
    assert {r.page_id for r in rows if not r.step} == set(p.values())  # and both pages keep their page steps
    page_step = next(r for r in rows if not r.step and r.page_id == ac.page_id)
    assert step.priority == page_step.priority  # at the ticket's priority
    conn.execute("UPDATE runs SET status = 'DISPATCHED' WHERE run_id = ?", (run.run_id,))
    conn.execute("UPDATE run_pages SET status = 'DONE' WHERE run_id = ? AND page_id != ?", (run.run_id, ac.page_id))
    criterion = leases.claim(conn, run.run_id, now=1_000)
    assert criterion is not None and criterion.page_id == ac.page_id and AC[1] in criterion.brief  # first on a tie
    claim = leases.claim(conn, run.run_id, now=1_001)
    assert claim is not None and claim.page_id == ac.page_id
    held = next(r for r in run_pages.for_run(conn, run.run_id) if r.lease_id == claim.lease_id)
    assert held.step == ""
    verified = {ac.obligation_id: (ObligationStatus.VERIFIED, None, None)}
    with pytest.raises(ValueError, match="not an obligation of"):
        leases.record_page(conn, claim.lease_id, outcome="done", resolutions=verified, now=1_002)
    impacted = next(o for o in coverage.for_run(conn, run.run_id) if o.kind is K.IMPACTED_PAGE)
    with pytest.raises(ValueError, match="not an obligation of"):  # a criterion step owns its criterion only
        held_res = {impacted.obligation_id: (ObligationStatus.VERIFIED, None, None)}
        leases.record_page(conn, criterion.lease_id, outcome="done", resolutions=held_res, now=1_004)
    failed = {ac.obligation_id: (ObligationStatus.FAILED, "bug_1", None)}
    with pytest.raises(ValueError, match="missing evidence"):
        leases.record_page(conn, criterion.lease_id, outcome="done", resolutions=failed, now=1_005)
    first = leases.record_page(
        conn, criterion.lease_id, outcome="done", resolutions={}, gap="no observation", now=1_005
    )
    assert ac.obligation_id in first.retried
    again = leases.claim(conn, run.run_id, now=1_006)
    assert again and AC[1] in again.brief
    leases.record_page(conn, again.lease_id, outcome="done", resolutions={}, gap="no observation", now=1_007)
    assert next(o for o in coverage.for_run(conn, run.run_id) if o.ref == AC[1]).status is ObligationStatus.UNVERIFIED


def test_a_replan_drops_the_step_of_a_criterion_that_left_the_ticket(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/inbox", "/settings")
    facts = FakeFacts([_hit(p["/inbox"], "/inbox", 1.0)])
    run = _hydrated(
        conn, cas, facts, "X\nAC1: the inbox lists mail\nAC2: the settings save", budget=BudgetMode.STANDARD
    )
    conn.execute("UPDATE runs SET review = 1 WHERE run_id = ?", (run.run_id,))
    planner.plan(conn, cas, run.run_id, facts)
    assert {r.step for r in run_pages.for_run(conn, run.run_id) if r.step} == {AC[1], AC[2]}
    planner.replan(
        conn,
        cas,
        run.run_id,
        facts,
        hydrator.ticket_from_paste("X\nAC1: the inbox lists mail", KEY),
    )
    assert {r.step for r in run_pages.for_run(conn, run.run_id) if r.step} == {AC[1]}


def test_answer_after_plan_does_not_create_step_on_replan(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    body = "Badge\nAC1: the limit is TBD"
    run = _hydrated(conn, cas, facts, body)
    planner.plan(conn, cas, run.run_id, facts)
    with db.write(conn):
        for d in decisions.open_blocking(conn, KEY, run.run_id):
            decisions.answer(conn, d.decision_id, "50")
        conn.execute("UPDATE runs SET status='AWAITING_CLOSE_DECISION' WHERE run_id=?", (run.run_id,))
    new = hydrator.ticket_from_paste(body + "\nAC2: red", KEY)
    planner.replan(
        conn,
        cas,
        run.run_id,
        facts,
        new,
    )
    assert [pg.step for pg in run_pages.for_run(conn, run.run_id) if pg.step] == [AC[2]]
    ac = next(o for o in coverage.for_run(conn, run.run_id) if o.ref == AC[1])
    assert ac.status is ObligationStatus.UNVERIFIED and "plan time" in (ac.waiver_reason or "")


def test_replan_preserves_a_hinted_step_and_its_attempts(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    body = "Badge\nAC1: the limit is TBD"
    run = _hydrated(conn, cas, facts, body)
    facts.hint = lambda *_: "old hint"
    planner.plan(conn, cas, run.run_id, facts)
    original = next(o.hint for o in coverage.for_run(conn, run.run_id) if o.ref == AC[1])
    assert original and "old hint" in original
    with db.write(conn):
        conn.execute("UPDATE runs SET status='AWAITING_CLOSE_DECISION' WHERE run_id=?", (run.run_id,))
        conn.execute("UPDATE run_pages SET attempts=1 WHERE run_id=? AND step=?", (run.run_id, AC[1]))
    _pages(conn, "/limit")
    new = hydrator.ticket_from_paste(body + "\nAC2: red", KEY)
    planner.replan(
        conn,
        cas,
        run.run_id,
        facts,
        new,
    )
    step = next(pg for pg in run_pages.for_run(conn, run.run_id) if pg.step == AC[1])
    ac = next(o for o in coverage.for_run(conn, run.run_id) if o.ref == AC[1])
    assert (step.page_id, step.attempts, ac.hint) == (p["/dashboard"], 1, original)


def test_replan_refreshes_search_and_retires_old_question(conn: sqlite3.Connection, cas: CAS) -> None:
    ids = _pages(conn, "/one", "/two")
    declare_routes(conn)
    facts = FakeFacts([_hit(ids["/one"], "/one", 1)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: TBD?", review=True)
    planner.plan(conn, cas, run.run_id, facts)
    facts.hits = [_hit(ids["/two"], "/two", 1)]
    new = hydrator.ticket_from_paste("Badge\nAC1: Always ready", KEY)
    updated = planner.replan(
        conn,
        cas,
        run.run_id,
        facts,
        new,
    )
    assert hydrator.load(cas, updated).impact[0].route == "/two"
    assert not fsm.open_ambiguities(conn, updated, gate="plan")


def test_required_screens_and_explicit_alternatives(conn: sqlite3.Connection, cas: CAS) -> None:
    from argus.engine import obligations, summary
    from argus.store import research

    routes = _pages(conn, "/orders", "/list", "/report")
    facts = FakeFacts()
    run = _hydrated(conn, cas, facts, "Orders\nAC1: show all orders")
    rid = run.run_id
    scope = research.scope(research.criterion(KEY, AC[1], "show all orders"))
    for route in routes:
        detail = research.Serving(alternative="summary" if route != "/orders" else "")
        conn.execute("INSERT INTO research VALUES(?,'route',?,'[]',?)", (scope, route, encode_json(detail).decode()))
    planner.plan(conn, cas, rid, facts)
    checks = coverage.for_run(conn, rid, kind=K.ACCEPTANCE_CRITERION)
    assert {o.page_id for o in checks} == set(routes.values())
    assert all(o.ref.startswith(AC[1] + "@") for o in checks)
    for route in ("/report", "/orders"):
        ob = next(o for o in checks if o.page_id == routes[route])
        coverage.resolve(conn, ob.obligation_id, ObligationStatus.VERIFIED, ResolvedBy.EXPLORER)
        step = next(p for p in run_pages.for_run(conn, rid) if p.step == ob.ref)
        obligations.satisfy_alternatives(conn, step.run_id)
        screens = summary.status(conn, rid).verdict.screens
        assert len(screens) == 4
        assert screens[-1] == AC[1] + (" overall VERIFIED" if route == "/orders" else " overall UNVERIFIED")
    assert obligations.alternatives(conn, rid) == {f"{AC[1]}@{routes['/list']}"}
    conn.execute(
        "UPDATE coverage_obligations SET status='FAILED' WHERE run_id=? AND ref=?", (rid, f"{AC[1]}@{routes['/list']}")
    )
    results = summary.status(conn, rid).verdict.screens
    assert any("/list FAILED" in line for line in results)
    assert results[-1] == AC[1] + " overall FAILED"


def test_tabs_on_one_route_keep_distinct_steps_and_results(conn: sqlite3.Connection, cas: CAS) -> None:
    from argus.engine import leases, summary
    from argus.store import research

    pattern = "/orders/:tab"
    pid = _pages(conn, pattern)[pattern]
    facts = FakeFacts()
    rid = _hydrated(conn, cas, facts, "Orders\nAC1: Check both views").run_id
    key = research.scope(research.criterion(KEY, AC[1], "Check both views"))
    for tab in ("overview", "settings"):
        detail = research.Serving(tabs={"tab": (tab,)})
        conn.execute("INSERT INTO research VALUES(?,'route',?,'[]',?)", (key, pattern, encode_json(detail).decode()))
    planner.plan(conn, cas, rid, facts, sweep=False)
    checks = coverage.for_run(conn, rid, kind=K.ACCEPTANCE_CRITERION)
    assert {o.ref for o in checks} == {p.step for p in run_pages.for_run(conn, rid) if p.step}
    assert len(checks) == 2 and {o.page_id for o in checks} == {pid}
    assert {research.binding(conn, rid, o.ref)["tab"] for o in checks} == {"overview", "settings"}
    coverage.resolve(conn, checks[0].obligation_id, ObligationStatus.VERIFIED, ResolvedBy.EXPLORER)
    results = summary.status(conn, rid).verdict.screens
    assert all(any("tab=" + v in s for s in results) for v in ("overview", "settings"))
    assert results[-1] == AC[1] + " overall UNVERIFIED"
    step = next(p for p in run_pages.for_run(conn, rid) if p.step)
    assert "Required tab=" in "\n".join(leases._criterion(conn, step))


@pytest.mark.parametrize("ranked", [False, True])
def test_an_alternative_does_not_create_an_extra_obligation(conn: sqlite3.Connection, cas: CAS, ranked: bool) -> None:
    from argus.engine import obligations
    from argus.store import research

    routes = _pages(conn, "/list", "/report")
    facts = FakeFacts([_hit(routes["/list"], "/list", 1)] if ranked else [])
    run = _hydrated(conn, cas, facts, "Orders\nAC1: show all orders", review=True)
    key = research.scope(research.criterion(KEY, AC[1], "show all orders"))
    for route in routes:
        conn.execute(
            "INSERT INTO research VALUES(?,'route',?,'[]',?)",
            (key, route, encode_json(research.Serving(alternative="summary")).decode()),
        )
    planner.plan(conn, cas, run.run_id, facts, sweep=False)
    for question in decisions.open_blocking(conn, KEY, run.run_id, run_only=True):
        fsm.answer(conn, run.run_id, question.decision_id, "yes")
    planner.replan(
        conn, cas, run.run_id, facts, hydrator.ticket_from_paste("Orders\nAC1: show all orders", KEY), sweep=False
    )
    checks = coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)
    winner = next(o.ref for o in checks if o.page_id == routes["/report"])
    obligations.prepass_checked(conn, run.run_id, routes["/report"], clean=True, passed={winner: "Orders"})
    assert fsm.qa_status(conn, run) is (QAStatus.BLOCKED if ranked else QAStatus.PASSED)
    if ranked:
        obligations.prepass_checked(conn, run.run_id, routes["/list"], clean=True)
        assert fsm.qa_status(conn, run) is QAStatus.BLOCKED
        page = next(o for o in coverage.for_run(conn, run.run_id, kind=K.IMPACTED_PAGE) if o.page_id == routes["/list"])
        obligations.explored(conn, [page], {page.obligation_id: (ObligationStatus.VERIFIED, None, None)})
        assert fsm.qa_status(conn, run) is QAStatus.PASSED


def test_source_routed_unsettled_criterion_keeps_its_hint_and_cap(conn: sqlite3.Connection, cas: CAS) -> None:
    from argus.engine import obligations
    from argus.store import research

    pid = _pages(conn, "/orders")["/orders"]
    facts = FakeFacts()
    facts.hint = lambda *_: "max 200"
    rid = _hydrated(conn, cas, facts, "Orders\nAC1: the limit is TBD").run_id
    key = research.scope(research.criterion(KEY, AC[1], "the limit is TBD"))
    conn.execute("INSERT INTO research VALUES(?,'route','/orders','[]','{}')", (key,))
    planner.plan(conn, cas, rid, facts)
    ob = coverage.for_run(conn, rid, kind=K.ACCEPTANCE_CRITERION)[0]
    assert ob.hint and "max 200" in ob.hint and ob.status is ObligationStatus.OPEN
    obligations.prepass_checked(conn, rid, pid, clean=True, passed={ob.ref: "Ready"})
    assert coverage.for_run(conn, rid, kind=K.ACCEPTANCE_CRITERION)[0].status is ObligationStatus.UNVERIFIED


def test_hundred_tabs_share_lookup_and_report_queries(conn: sqlite3.Connection, cas: CAS) -> None:
    from argus.engine import summary
    from argus.store import research

    pattern = "/orders/:tab"
    _pages(conn, pattern)
    facts = FakeFacts()
    rid = _hydrated(conn, cas, facts, "Orders\nAC1: Check all views").run_id
    key = research.scope(research.criterion(KEY, AC[1], "Check all views"))
    detail = research.Serving(tabs={"tab": tuple(map(str, range(100)))})
    conn.execute("INSERT INTO research VALUES(?,'route',?,'[]',?)", (key, pattern, encode_json(detail).decode()))
    queries: list[str] = []
    conn.set_trace_callback(queries.append)
    planner.plan(conn, cas, rid, facts, sweep=False)
    assert sum("FROM research " in q or "SELECT page_id FROM pages WHERE" in q for q in queries) < 10
    rows = coverage.for_run(conn, rid)
    queries.clear()
    assert len(summary.screen_results(conn, rid, rows)) == 101
    assert len(queries) == 2
    conn.set_trace_callback(None)


@pytest.mark.parametrize("mode", [RunMode.EXPLORE, RunMode.VERIFY])
def test_requested_records_get_independent_checks(conn: sqlite3.Connection, cas: CAS, mode: RunMode) -> None:
    from argus.engine import obligations

    pid = ensure_page(conn, "/items/:id")
    targets = ["/items/1", "/items/2?unrelated=yes", "/items/2"]
    facts = FakeFacts()
    if mode is RunMode.EXPLORE:
        with db.write(conn):
            run = runs.create(conn, mode=mode, ts_ms=1)
            events.append(conn, run.run_id, "human", "run.started", {"targets": targets}, ts_ms=1)
        hydrator.hydrate(conn, cas, run.run_id, facts=facts, ticket=None)
        targets = []
    else:
        run = _hydrated(conn, cas, facts, "Check items")
    planner.plan(conn, cas, run.run_id, facts, extra_routes=targets, sweep=False)
    obligations.prepass_checked(conn, run.run_id, pid, clean=True)
    opened = obligations.by_step(conn, run.run_id, status=ObligationStatus.OPEN)
    assert {k for k in opened if k[1].startswith("target:")} == {(pid, "target:/items/1"), (pid, "target:/items/2")}
    for step in run_pages.for_run(conn, run.run_id):
        if step.step.startswith("target:"):
            assert leases._doubt(conn, step, [], (pid, "/items/3"), "checked") == "wrong requested record or path"


def test_explicit_criterion_records_stay_distinct(conn: sqlite3.Connection, cas: CAS) -> None:
    from argus.store import research, route_values

    ensure_page(conn, "/orders/:id")
    facts = FakeFacts()
    rid = _hydrated(conn, cas, facts, "Orders\nAC1: /orders/1 and /orders/2 show Ready").run_id
    planner.plan(conn, cas, rid, facts, sweep=False)
    checks = coverage.for_run(conn, rid, kind=K.ACCEPTANCE_CRITERION)
    assert len(checks) == 2
    for check in checks:
        binding = research.binding(conn, rid, check.ref)
        path, _ = route_values.resolve(conn, "/orders/:id", {}, rid, binding)
        for order in ("1", "2"):
            assert route_values.on_screen(conn, "/orders/:id", rid, check.ref, "/orders/" + order, "shell") == (
                path == "/orders/" + order
            )
