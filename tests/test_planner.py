"""engine/planner.py: the run pages and coverage obligations of T3, and the re-plan of T15."""

import sqlite3
from collections.abc import Collection, Sequence
from pathlib import Path

import pytest

from argus.codemap.impact import ImpactHit
from argus.core.enums import (
    BudgetMode,
    ObligationKind,
    ObligationStatus,
    PageReason,
    ResolvedBy,
    RunMode,
    RunStatus,
)
from argus.core.models import BugObservation, RunRecord
from argus.engine import fsm, hydrator, planner
from argus.engine.planner import PlanError
from argus.store import coverage, db, events, run_pages, runs
from argus.store.cas import CAS
from argus.store.pages import ensure_page

KEY = "DEMO-7"
AC = [f"AC-{n}" for n in range(6)]  # indexed by number: AC[1] is the first criterion
K = ObligationKind


class FakeFacts:
    def __init__(self, hits: Sequence[ImpactHit] = (), dark: dict[int, dict[str, list[str]]] | None = None) -> None:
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

    def services(self, page_id: int) -> list[str]:
        return []

    def place(self, page_id: int, obs: BugObservation) -> set[str] | None:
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
    conn: sqlite3.Connection, cas: CAS, facts: FakeFacts, text: str, budget: BudgetMode = BudgetMode.STANDARD
) -> RunRecord:
    with db.write(conn):
        run = runs.create(conn, mode=RunMode.VERIFY, persona="admin", ticket_key=KEY, budget=budget, ts_ms=1)
    t = hydrator.ticket_from_paste(text, KEY)
    return hydrator.hydrate(conn, cas, run.run_id, facts=facts, ticket=t, personas=["admin"])


def _obligations(conn: sqlite3.Connection, run_id: str, kind: ObligationKind) -> dict[str, tuple[int | None, str]]:
    return {o.ref: (o.page_id, o.status.value) for o in coverage.for_run(conn, run_id, kind=kind)}


def _transitions(conn: sqlite3.Connection, run_id: str) -> list[str]:
    return [str(e.payload["transition"]) for e in events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id)]


# ---------------------------------------------------------------- plan (T3, then the Gate)


def test_pages_get_reasons_and_priorities_and_an_empty_gate_passes(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard", "/inbox", "/settings", risk={"/dashboard": 0.25, "/settings": 0.5})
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


def test_an_explore_run_queues_its_targets(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/items/:itemId", "/items/:itemId/detail")
    with db.write(conn):
        run = runs.create(conn, mode=RunMode.EXPLORE, persona="admin", ts_ms=1)
        events.append(conn, run.run_id, "human", "run.started", {"targets": ["/items/1"]}, ts_ms=1)
    facts = FakeFacts([_hit(p["/items/:itemId/detail"], "/items/:itemId/detail", 1.0)])
    hydrator.hydrate(conn, cas, run.run_id, facts=facts, ticket=None, personas=["admin"])
    planner.plan(conn, cas, run.run_id, facts)
    got = {rp.route: (rp.reason, rp.priority) for rp in run_pages.for_run(conn, run.run_id)}
    assert got == {
        "/items/:itemId": (PageReason.TARGET, 1.0),
        "/items/:itemId/detail": (PageReason.IMPACT, 1.0),
    }
    assert coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION) == []


def test_a_blocking_ambiguity_holds_the_plan_gate(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: the limit is TBD")
    after = planner.plan(conn, cas, run.run_id, facts)
    assert after.status is RunStatus.AWAITING_PLAN_APPROVAL
    assert _transitions(conn, run.run_id) == ["T2", "T3", "T4"]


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
    ids = {o.ref: o.obligation_id for o in coverage.for_run(conn, run.run_id)}
    with db.write(conn):
        for ref in (AC[1], AC[2], AC[4]):
            coverage.resolve(conn, ids[ref], ObligationStatus.VERIFIED, ResolvedBy.PREPASS)
        conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (waiting.value, run.run_id))
    new = hydrator.ticket_from_paste("Badge\nAC1: shows the count\nAC2: hides when empty\nAC5: is round", KEY)
    assert hydrator.check_drift(conn, cas, run.run_id, new)

    after = planner.replan(conn, cas, run.run_id, facts, new, personas=["admin"])

    assert after.status is RunStatus.PREPASS_RUNNING  # the drift is re-planned: nothing left to decide
    assert after.ticket_hash == hydrator.ticket_hash(new)
    assert _transitions(conn, run.run_id)[-3:] == ["T15", "T4", "T5"]
    acs = {o.ref: (o.status, o.text) for o in coverage.for_run(conn, run.run_id, kind=K.ACCEPTANCE_CRITERION)}
    assert acs == {
        AC[1]: (ObligationStatus.VERIFIED, "shows the count"),
        AC[2]: (ObligationStatus.OPEN, "hides when empty"),
        AC[4]: (ObligationStatus.VERIFIED, "is blue"),  # verified before it left: kept, only OPEN ones go
        AC[5]: (ObligationStatus.OPEN, "is round"),
    }
    (deleted,) = events.of_type(conn, "obligation.deleted", run_id=run.run_id)
    assert deleted.payload == {"kind": "acceptance_criterion", "ref": AC[3]}
    (drift,) = coverage.for_run(conn, run.run_id, kind=K.DRIFT)
    assert (drift.status, drift.resolved_by) == (ObligationStatus.VERIFIED, ResolvedBy.COORDINATOR)
    assert not hydrator.check_drift(conn, cas, run.run_id, new)
    d = hydrator.load(cas, after)
    assert d.ticket == new


def test_replan_is_refused_outside_a_gate(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: x")
    new = hydrator.ticket_from_paste("Badge\nAC1: y", KEY)
    with pytest.raises(PlanError, match="HYDRATED"):
        planner.replan(conn, cas, run.run_id, facts, new, personas=["admin"])
    assert runs.get(conn, run.run_id) == run


def test_replan_asks_about_roles_against_the_same_personas_as_hydrate(conn: sqlite3.Connection, cas: CAS) -> None:
    p = _pages(conn, "/dashboard")
    facts = FakeFacts([_hit(p["/dashboard"], "/dashboard", 1.0)])
    run = _hydrated(conn, cas, facts, "Badge\nAC1: x")
    planner.plan(conn, cas, run.run_id, facts)
    conn.execute("UPDATE runs SET status = 'AWAITING_PLAN_APPROVAL' WHERE run_id = ?", (run.run_id,))
    new = hydrator.ticket_from_paste("Badge\nAC1: As an auditor, I see the count", KEY)
    after = planner.replan(conn, cas, run.run_id, facts, new, personas=["admin", "auditor"])
    assert not [a for a in hydrator.load(cas, after).ambiguities if "auditor" in a.question]
