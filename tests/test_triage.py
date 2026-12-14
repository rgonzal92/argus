"""engine/triage.py: bug identity (fingerprint, v1 rebind), REGRESSED, own_change, the two-strike reverify, the
steps a reverify replays, the pre-close backend sweep and the create_bug Draft."""

import json
import sqlite3
import subprocess
from collections.abc import Collection, Sequence

import pytest
from msgspec.structs import replace

import sweep_support as logs
from argus.core import observability
from argus.core.enums import (
    BugStatus,
    DraftAction,
    DraftStatus,
    FixtureStatus,
    MacroOp,
    ObligationKind,
    ObligationStatus,
    PageReason,
    QAStatus,
    ResolvedBy,
    RunMode,
    Severity,
)
from argus.core.fingerprint import bug_fingerprint
from argus.core.models import Bug, BugObservation, Fixture, JsonValue, PartialHistory, RunRecord
from argus.engine import fsm, summary, sweeps, triage, unverified
from argus.engine.ports import BROWSER_STEP, NET_TRACE, Hit
from argus.store import bugs, coverage, db, decisions, drafts, events, fixtures, research, run_pages, runs
from argus.store.pages import ensure_page
from argus.views import run as view
from argus.views import tables

KEY = "DEMO-7"
TRACE_A, TRACE_B = (f"{n:032x}" for n in (0xA1, 0xB2))
OBS = BugObservation(
    route_pattern="/dashboard",
    title="Badge shows NaN",
    symptom="The loans badge renders NaN after the stats call fails",
    severity=Severity.HIGH,
    http_status=500,
    error_class="TypeError",
    top_frame="at Badge (Badge.tsx:5:3)",
    endpoint="GET /api/stats",
)


class Facts:
    """A CodeFacts double: place() answers `placed`; touched_files() answers `touched` for the ticket."""

    def __init__(self, placed: set[str] | None = None, touched: set[str] | None = None) -> None:
        self.placed, self.touched = placed, touched or set()
        self.place_calls = 0

    def touched_files(self, ticket_key: str) -> set[str]:
        return self.touched if ticket_key == KEY else set()

    def impact_of_files(self, files: Collection[str]) -> Sequence[Hit]:
        return []

    def impact_of_pages(self, page_ids: Collection[int]) -> Sequence[Hit]:
        return []

    def search_code(self, text: str, *, limit: int = 20) -> Sequence[Hit]:
        return []

    def dark_features(self, page_id: int) -> dict[str, list[str]]:
        return {}

    def sweep_required(self, ticket_key: str) -> bool | None:
        return True

    def services(self, page_id: int) -> list[str]:
        return ["stats"]

    def criterion_hint(self, page_id: int, text: str) -> str:
        return ""

    def place(self, page_id: int, obs: BugObservation) -> tuple[set[str], str] | None:
        self.place_calls += 1
        return (self.placed, "its endpoint") if self.placed is not None else None


NOT_OWN = Facts(placed={"web:src/shared/Badge.tsx"}, touched={"web:src/dashboard/DashboardPage.tsx"})


def _run(conn: sqlite3.Connection, mode: RunMode = RunMode.VERIFY, review: bool = False) -> RunRecord:
    with db.write(conn):
        key = KEY if mode is RunMode.VERIFY else None
        run = runs.create(conn, mode=mode, ticket_key=key, review=review)
        runs.set_fields(conn, run.run_id, {"build": "b1", "prepass_started_ms": 1_000})
        run_pages.add(conn, run.run_id, ensure_page(conn, "/dashboard"), PageReason.TICKET, 1.0)
        run_pages.add(conn, run.run_id, ensure_page(conn, "/items/:id"), PageReason.IMPACT, 0.5)
    got = runs.get(conn, run.run_id)
    assert got
    return got


def _observe(
    conn: sqlite3.Connection,
    run_id: str,
    obs: BugObservation = OBS,
    facts: Facts = NOT_OWN,
    actor: str = "prepass",
    trace_id: str | None = None,
) -> str:
    with db.write(conn):
        page_id = ensure_page(conn, obs.route_pattern)
    own, via = triage.own_change(conn, run_id, page_id, obs, facts)
    with db.write(conn):
        return triage.observe(
            conn, run_id, obs, own_change=own, via=via, page_id=page_id, trace_id=trace_id, actor=actor
        )


def _bug(conn: sqlite3.Connection, bug_id: str) -> Bug:
    bug = bugs.get(conn, bug_id)
    assert bug
    return bug


def test_a_filed_bug_whose_ticket_is_done_becomes_fixed(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    filed, other, open_ = (_observe(conn, run.run_id, replace(OBS, http_status=code)) for code in (500, 502, 503))
    with db.write(conn):
        for bug_id, key in ((filed, "DEMO-100"), (other, "DEMO-101")):
            conn.execute("UPDATE bugs SET status = 'FILED', jira_key = ? WHERE bug_id = ?", (key, bug_id))
    assert set(triage.filed(conn)) == {"DEMO-100", "DEMO-101"}
    with db.write(conn):
        assert [b.bug_id for b in triage.fixed_in_jira(conn, ["DEMO-100", "DEMO-999"])] == [filed]
    statuses = [_bug(conn, b).status for b in (filed, other, open_)]
    assert statuses == [BugStatus.FIXED, BugStatus.FILED, BugStatus.SUSPECTED]
    with db.write(conn):
        assert triage.fixed_in_jira(conn, ["DEMO-100"]) == []  # already FIXED: nothing changes the second time


# ---------------------------------------------------------------- observe: identity


def test_observe_runs_inside_the_callers_write(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    with pytest.raises(RuntimeError, match="write"):
        triage.observe(conn, run.run_id, OBS, own_change=False, page_id=1, actor="prepass")


def test_first_sight_inserts_a_suspected_bug_with_a_strike_one_sighting(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    bug_id = _observe(conn, run.run_id, trace_id=TRACE_A)
    bug = _bug(conn, bug_id)
    assert (bug.status, bug.strikes, bug.last_build) == (BugStatus.SUSPECTED, 1, "b1")
    [s] = bugs.run_sightings(conn, run.run_id)
    assert (s.bug_id, s.strike, s.own_change, s.trace_id, s.build) == (bug_id, 1, False, TRACE_A, "b1")
    [e] = events.of_type(conn, triage.BUG_OBSERVED, run_id=run.run_id)
    assert e.payload == {"bug_id": bug_id, "tier": 0, "lease_id": None, "own_change": False, "via": "its endpoint"}


def test_the_same_fingerprint_is_one_bug_across_sightings_and_runs(conn: sqlite3.Connection) -> None:
    run1, run2 = _run(conn), _run(conn)
    first = _observe(conn, run1.run_id)
    assert _observe(conn, run1.run_id) == first
    assert _observe(conn, run2.run_id) == first
    assert conn.execute("SELECT count(*) FROM bugs").fetchone()[0] == 1
    assert [s.strike for s in bugs.run_sightings(conn, run1.run_id)] == [1]
    assert [s.strike for s in bugs.run_sightings(conn, run2.run_id)] == [1]
    assert [e.payload["tier"] for e in events.of_type(conn, triage.BUG_OBSERVED)] == [0, 1, 1]


def test_a_near_match_rebinds_an_imported_v1_bug(conn: sqlite3.Connection) -> None:
    with db.write(conn):
        v1 = bugs.insert_bug(conn, OBS, fingerprint="v1:abc123")
    moved = replace(OBS, top_frame="at LoanBadge (LoanBadge.tsx:9:1)")
    run = _run(conn)
    assert _observe(conn, run.run_id, moved) == v1
    assert _bug(conn, v1).fingerprint == bug_fingerprint(
        moved.route_pattern, moved.http_status, moved.top_frame, moved.error_class, endpoint=moved.endpoint
    )
    assert events.of_type(conn, triage.BUG_OBSERVED)[0].payload["tier"] == 2


def test_a_near_match_on_a_native_bug_is_a_new_bug(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    first = _observe(conn, run.run_id)
    second = _observe(conn, run.run_id, replace(OBS, top_frame="at LoanBadge (LoanBadge.tsx:9:1)"))
    assert second != first


def test_distinct_explorer_bugs_without_technical_signature_do_not_collide(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    a = BugObservation(route_pattern="/items/:itemId", title="Badge shows NaN", symptom="NaN", severity=Severity.HIGH)
    b = BugObservation(
        route_pattern="/items/:itemId", title="Export button does nothing", symptom="no click", severity=Severity.MEDIUM
    )
    first = _observe(conn, run.run_id, a)
    second = _observe(conn, run.run_id, b)
    repeat = _observe(conn, run.run_id, replace(a, title="  badge shows NaN "))
    assert first != second
    assert repeat == first


def test_an_unrelated_v1_bug_is_not_rebound(conn: sqlite3.Connection) -> None:
    other = replace(OBS, title="Members table is empty", symptom="No rows after paging to the end")
    with db.write(conn):
        v1 = bugs.insert_bug(conn, other, fingerprint="v1:abc123")
    run = _run(conn)
    assert _observe(conn, run.run_id) != v1
    assert _bug(conn, v1).fingerprint == "v1:abc123"


def test_a_fixed_bug_seen_again_is_regressed(conn: sqlite3.Connection) -> None:
    run1 = _run(conn)
    bug_id = _observe(conn, run1.run_id)
    with db.write(conn):
        bugs.set_status(conn, bug_id, BugStatus.FIXED)
    run2 = _run(conn)
    _observe(conn, run2.run_id)
    bug = _bug(conn, bug_id)
    assert (bug.status, bug.regressed_count) == (BugStatus.REGRESSED, 1)


def test_a_confirmed_bug_seen_in_a_new_run_takes_its_strike_count(conn: sqlite3.Connection) -> None:
    run1 = _run(conn)
    bug_id = _observe(conn, run1.run_id)
    with db.write(conn):
        bugs.set_status(conn, bug_id, BugStatus.CONFIRMED)
    run2 = _run(conn)
    _observe(conn, run2.run_id)
    assert [s.strike for s in bugs.run_sightings(conn, run2.run_id)] == [2]


def test_a_bug_is_filed_on_the_runs_page_whatever_route_the_finding_names(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    with db.write(conn):
        page_id = ensure_page(conn, "/items/:itemId")
        run_pages.add(conn, run.run_id, page_id, PageReason.IMPACT, 0.5)
    found = []
    for route in ("/items/42", "/items/:itemId"):
        with db.write(conn):
            obs = replace(OBS, route_pattern=route)
            found.append(triage.observe(conn, run.run_id, obs, own_change=False, page_id=page_id, actor="prepass"))
    assert found[0] == found[1]
    assert _bug(conn, found[0]).page_id == page_id
    assert conn.execute("SELECT count(*) FROM bugs").fetchone()[0] == 1


# ---------------------------------------------------------------- observe: own change


def test_own_change_when_the_placed_files_meet_the_touched_files(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    own = Facts(placed={"web:src/dashboard/DashboardPage.tsx"}, touched={"web:src/dashboard/DashboardPage.tsx"})
    _observe(conn, run.run_id, facts=own)
    assert [s.own_change for s in bugs.run_sightings(conn, run.run_id)] == [True]


def test_partial_history_only_rules_out_readable_files(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    files = PartialHistory({"web:one"}, ("api",))
    for placed, expected in (({"web:one", "api:two"}, True), ({"web:other"}, False), ({"api:two"}, None)):
        assert triage.own_change(conn, run.run_id, 1, OBS, Facts(placed, files))[0] is expected


def test_not_own_change_when_they_do_not_meet(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    bug_id = _observe(conn, run.run_id, facts=NOT_OWN)
    said = events.of_type(conn, triage.BUG_OBSERVED)[0].payload["via"]
    assert said == "its endpoint" and f"(placed by {said})" in view.report_md(
        summary.report_data(conn, run.run_id)
    )  # what place said
    assert f"(placed by {said})" in summary.comment(conn, run)  # the staged Jira comment
    assert f"(placed by {said})" in tables.bug_detail(conn, _bug(conn, bug_id), bugs.sightings(conn, bug_id))
    assert [s.own_change for s in bugs.run_sightings(conn, run.run_id)] == [False]
    assert decisions.open_blocking(conn, KEY, run.run_id) == []


def test_without_review_an_unplaceable_bug_blocks_the_run_and_asks_nobody(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    bug_id = _observe(conn, run.run_id, facts=Facts(placed=None, touched={"web:x.tsx"}))
    assert decisions.open_blocking(conn, None, run.run_id, gate="close") == []
    (ob,) = coverage.for_run(conn, run.run_id, kind=ObligationKind.ANOMALY)
    assert (ob.ref, ob.status, ob.waiver_reason) == (f"bug {bug_id}", ObligationStatus.UNVERIFIED, unverified.UNPLACED)
    assert [s.own_change for s in bugs.run_sightings(conn, run.run_id)] == [False]  # never FAILED on a guess
    assert events.of_type(conn, triage.BUG_OBSERVED)[0].payload["via"] is None
    assert "(the code map could not place it)" in view.report_md(summary.report_data(conn, run.run_id))
    assert "(the code map could not place it)" in summary.comment(conn, run)
    assert fsm.qa_status(conn, run) is QAStatus.BLOCKED  # and never PASSED


def test_with_review_an_unplaceable_bug_asks_a_blocking_run_question(conn: sqlite3.Connection) -> None:
    run = _run(conn, review=True)
    bug_id = _observe(conn, run.run_id, facts=Facts(placed=None, touched={"web:x.tsx"}))
    [d] = decisions.open_blocking(conn, None, run.run_id, gate="close")
    assert d.blocking and (d.run_id, d.gate, d.bug_id, d.ticket_key) == (run.run_id, "close", bug_id, None)
    assert bug_id in d.question and not d.question.startswith("[")
    assert [s.own_change for s in bugs.run_sightings(conn, run.run_id)] == [False]
    assert events.of_type(conn, triage.BUG_OBSERVED)[0].payload["own_change"] is None


class WriteFreeFacts(Facts):
    """Fails when the code map is asked inside a store write: place() and touched_files() run git."""

    def __init__(self, conn: sqlite3.Connection, placed: set[str] | None, touched: set[str]) -> None:
        super().__init__(placed, touched)
        self.conn = conn

    def touched_files(self, ticket_key: str) -> set[str]:
        assert not self.conn.in_transaction, "touched_files ran inside a write"
        return super().touched_files(ticket_key)

    def place(self, page_id: int, obs: BugObservation) -> tuple[set[str], str] | None:
        assert not self.conn.in_transaction, "place ran inside a write"
        return super().place(page_id, obs)


def test_own_change_asks_the_code_map_before_the_write(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    facts = WriteFreeFacts(conn, {"web:a.tsx"}, {"web:a.tsx"})
    page_id = ensure_page(conn, "/dashboard")
    own, via = triage.own_change(conn, run.run_id, page_id, OBS, facts)
    with db.write(conn):
        triage.observe(conn, run.run_id, OBS, own_change=own, via=via, page_id=page_id, actor="explorer:lease_a")
        with pytest.raises(RuntimeError, match="before"):
            triage.own_change(conn, run.run_id, page_id, OBS, facts)
    assert [s.own_change for s in bugs.run_sightings(conn, run.run_id)] == [True]


def test_an_explore_run_never_owns_a_bug_and_asks_nothing(conn: sqlite3.Connection) -> None:
    run = _run(conn, RunMode.EXPLORE)
    facts = Facts(placed=None)
    _observe(conn, run.run_id, facts=facts)
    _observe(conn, run.run_id, replace(OBS, http_status=502), facts=Facts(placed={"a"}, touched={"a"}))
    assert [s.own_change for s in bugs.run_sightings(conn, run.run_id)] == [False, False]
    assert decisions.open_blocking(conn, None, run.run_id) == [] and facts.place_calls == 0


# ---------------------------------------------------------------- two strikes


def _reverify(conn: sqlite3.Connection, run_id: str, bug_id: str, reproduced: bool | None) -> BugStatus:
    return triage.record_reverify(conn, run_id, bug_id, reproduced, evidence_cas="cas_1")


def test_a_reproduced_bug_is_confirmed_with_a_strike_two_sighting(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    own = Facts(placed={"a"}, touched={"a"})
    bug_id = _observe(conn, run.run_id, facts=own)
    assert _reverify(conn, run.run_id, bug_id, True) is BugStatus.CONFIRMED
    bug = _bug(conn, bug_id)
    assert (bug.status, bug.strikes) == (BugStatus.CONFIRMED, 2)
    sightings = bugs.run_sightings(conn, run.run_id)
    assert [(s.strike, s.own_change, s.evidence_cas) for s in sightings] == [(1, True, None), (2, True, "cas_1")]
    [e] = events.of_type(conn, triage.BUG_REVERIFIED, run_id=run.run_id)
    assert e.payload == {"bug_id": bug_id, "reproduced": True}


@pytest.mark.parametrize("reproduced", [False, None])
def test_a_bug_not_reproduced_stays_suspected(conn: sqlite3.Connection, reproduced: bool | None) -> None:
    run = _run(conn)
    bug_id = _observe(conn, run.run_id)
    assert _reverify(conn, run.run_id, bug_id, reproduced) is BugStatus.SUSPECTED
    assert (_bug(conn, bug_id).status, _bug(conn, bug_id).strikes) == (BugStatus.SUSPECTED, 1)
    assert [s.strike for s in bugs.run_sightings(conn, run.run_id)] == [1]
    [e] = events.of_type(conn, triage.BUG_REVERIFIED, run_id=run.run_id)
    assert e.payload == {"bug_id": bug_id, "reproduced": reproduced}


def test_reverify_needs_a_known_bug(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    with pytest.raises(ValueError, match="no bug"):
        triage.record_reverify(conn, run.run_id, "bug_missing", True)


# ---------------------------------------------------------------- latest_sighting & repro_plan


def _step(conn: sqlite3.Connection, run_id: str, lease: str, op: str, target: str = "", value: str = "") -> None:
    with db.write(conn):
        payload: dict[str, JsonValue] = {"lease_id": lease, "op": op, "target": target, "value": value}
        events.append(conn, run_id, f"explorer:{lease}", BROWSER_STEP, payload)


def test_repro_plan_replays_explorer_steps_since_last_goto_with_expect_and_match_keys(
    conn: sqlite3.Connection,
) -> None:
    run = _run(conn)
    _step(conn, run.run_id, "lease_a", MacroOp.GOTO.value, "/items")
    _step(conn, run.run_id, "lease_a", MacroOp.CLICK.value, "first item")
    _step(conn, run.run_id, "lease_b", MacroOp.GOTO.value, "/members")
    _step(conn, run.run_id, "lease_a", MacroOp.GOTO.value, "/dashboard")
    _step(conn, run.run_id, "lease_b", MacroOp.CLICK.value, "next page")
    _step(conn, run.run_id, "lease_a", MacroOp.CLICK.value, "loans badge")
    _step(conn, run.run_id, "lease_a", "expect", value="NaN")
    bug_id = _observe(conn, run.run_id, actor="explorer:lease_a")
    _step(conn, run.run_id, "lease_a", MacroOp.CLICK.value, "after the bug")
    plan = triage.repro_plan(conn, bug_id, run_id=run.run_id)
    assert plan is not None
    assert (plan.run_id, plan.bug_id) == (run.run_id, bug_id)
    assert [(s.op, s.target) for s in plan.steps] == [(MacroOp.GOTO, "/dashboard"), (MacroOp.CLICK, "loans badge")]
    assert plan.expect_texts == ("NaN",) and "500" in plan.match_keys
    seen = triage.latest_sighting(conn, bug_id)
    assert seen is not None and seen.run_id == run.run_id


def test_graphql_evidence_does_not_follow_navigation(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    with db.write(conn):
        events.append(
            conn,
            run.run_id,
            "explorer:a",
            BROWSER_STEP,
            {"lease_id": "a", "op": "goto", "path": "/items", "graphql": ["500 List: error"]},
        )
        events.append(
            conn, run.run_id, "explorer:a", BROWSER_STEP, {"lease_id": "a", "op": "click", "path": "/dashboard"}
        )
    bug_id = _observe(conn, run.run_id, actor="explorer:a")
    plan = triage.repro_plan(conn, bug_id, run_id=run.run_id)
    assert plan and plan.path == "/dashboard" and not plan.graphql


def test_historical_sighting_needs_a_new_observation(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    bug = _observe(conn, run.run_id)
    conn.execute("UPDATE runs SET historical=1")
    with pytest.raises(ValueError, match="new Run"):
        triage.repro_plan(conn, bug)
    current = _run(conn)
    assert _observe(conn, current.run_id) == bug
    assert triage.repro_plan(conn, bug) is not None


def test_indirect_replay_requires_a_recorded_entry(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    bug = _observe(conn, run.run_id, actor="prepass")
    conn.execute(
        "INSERT INTO research VALUES(?,'serving',?,'[]','{}')",
        (research.scope("route:/dashboard"), '{"mode":"overlay","entry":"Details"}'),
    )
    plan = triage.repro_plan(conn, bug)
    assert plan and not plan.steps and "Open the overlay through Details" in plan.skip_reason
    assert "route_params" not in plan.skip_reason


def test_repro_plan_falls_back_to_sample_route_for_prepass_and_is_empty_without_goto(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    prepass_bug = _observe(conn, run.run_id, replace(OBS, route_pattern="/members/:memberId"), actor="prepass")
    prepass_plan = triage.repro_plan(conn, prepass_bug, route_params={"memberId": "7"})
    assert prepass_plan is not None and [(s.op, s.target) for s in prepass_plan.steps] == [(MacroOp.GOTO, "/members/7")]
    assert prepass_plan.skip_reason == ""
    unset = triage.repro_plan(conn, prepass_bug)
    assert unset is not None and unset.steps == (), "no made-up id: a path with ':memberId' in it is not replayed"
    assert unset.skip_reason == "no value for :memberId was learned and [app.route_params] sets none"

    _step(conn, run.run_id, "lease_c", MacroOp.CLICK.value, "loans badge")
    no_goto = _observe(conn, run.run_id, replace(OBS, http_status=502), actor="explorer:lease_c")
    no_goto_plan = triage.repro_plan(conn, no_goto, run_id=run.run_id)
    assert no_goto_plan is not None and no_goto_plan.steps == ()
    assert no_goto_plan.skip_reason == "its explorer recorded no goto, so there are no steps to replay"
    assert triage.repro_plan(conn, "bug_never_seen") is None and triage.latest_sighting(conn, "bug_never_seen") is None


def test_a_bug_the_backend_sweep_found_has_no_steps_and_says_why(conn: sqlite3.Connection) -> None:
    """Its page was loaded and searched for a backend exception's name, which no page shows: the replay could
    only ever answer "not reproduced" or nothing."""
    run = _run(conn)
    swept = _observe(conn, run.run_id, replace(OBS, error_class="NullPointerException"), actor=triage.SWEEP_ACTOR)
    plan = triage.repro_plan(conn, swept, route_params={"memberId": "7"})
    assert plan is not None and plan.steps == ()
    assert plan.skip_reason == (
        f"the backend sweep found it in the logs, which no page shows: read `argus bug show {swept}` and decide"
    )
    _step(conn, run.run_id, "lease_d", MacroOp.GOTO.value, "/dashboard")
    _observe(conn, run.run_id, replace(OBS, error_class="NullPointerException"), actor="explorer:lease_d")
    seen = triage.repro_plan(conn, swept)
    assert seen is not None and seen.steps and not seen.skip_reason, "an explorer saw it since: its steps are replayed"


# ---------------------------------------------------------------- the backend sweep


def _sweep_obligation(conn: sqlite3.Connection, run_id: str) -> int:
    with db.write(conn):
        conn.execute("UPDATE runs SET status='EXPLORING' WHERE run_id=?", (run_id,))
        conn.execute("UPDATE run_pages SET status='DONE' WHERE run_id=?", (run_id,))
        return coverage.add(conn, run_id, ObligationKind.BACKEND_SWEEP, "backend", "Backend logs are clean")


def _net_trace(conn: sqlite3.Connection, run_id: str, route: str, trace_id: str, ts_ms: int | None = None) -> None:
    with db.write(conn):
        page_id = ensure_page(conn, route)
        body: dict[str, JsonValue] = {"trace_id": trace_id}
        events.append(conn, run_id, "prepass", NET_TRACE, body, page_id=page_id, trace_id=trace_id, ts_ms=ts_ms)


def test_sweep_plan_is_empty_without_ids(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    assert observability.sweep("service_name", ["stats"], events.trace_spans(conn, run.run_id), 5000) == ([], [])


def test_sweep_plan_queries_the_runs_trace_and_fixture_ids(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    _net_trace(conn, run.run_id, "/dashboard", TRACE_A)
    with db.write(conn):
        live = fixtures.register(
            conn, Fixture(run_id=run.run_id, kind="item", remote_id="item41", teardown_op="d", teardown_args={})
        )
        fixtures.register(
            conn, Fixture(run_id=run.run_id, kind="item", remote_id="item42", teardown_op="d", teardown_args={})
        )
        fixtures.mark(conn, live, FixtureStatus.TORN_DOWN)
    [q], left = observability.sweep(
        "service_name",
        ["stats", "gateway"],
        events.trace_spans(conn, run.run_id) + fixtures.remote_spans(conn, run.run_id),
        db.now_ms(),
    )
    assert left == [] and q.limit == 40 and 0 < q.end_ms - q.start_ms <= 3_600_000
    assert all(token in q.logql for token in (TRACE_A, "item41", "item42")) and "service_name=~" in q.logql


def test_sweep_plan_covers_the_hours_its_traces_were_captured_in(conn: sqlite3.Connection) -> None:
    """Not the pre-pass start to now: a Run left open overnight still sweeps two short windows."""
    run = _run(conn)
    _net_trace(conn, run.run_id, "/dashboard", TRACE_A, ts_ms=10 * 3_600_000)
    _net_trace(conn, run.run_id, "/dashboard", TRACE_B, ts_ms=15 * 3_600_000)
    plans, _ = observability.sweep("service_name", ["stats"], events.trace_spans(conn, run.run_id), 30 * 3600000)
    assert [TRACE_A in q.logql for q in plans] == [True, False] and all(q.end_ms < 16 * 3_600_000 for q in plans)


@pytest.mark.parametrize("results", [[[]], [[], []]])
def test_clean_replies_verify_the_sweep(conn: sqlite3.Connection, results: list[list[str]]) -> None:
    run = _run(conn)
    ob = _sweep_obligation(conn, run.run_id)
    for n in range(len(results)):
        _net_trace(conn, run.run_id, "/dashboard", f"{n:032x}", 1000 + n * 7200000)
    assert logs.submit(conn, run.run_id, results) is ObligationStatus.VERIFIED
    [o] = coverage.for_run(conn, run.run_id, kind=ObligationKind.BACKEND_SWEEP)
    assert (o.obligation_id, o.status, o.resolved_by, o.bug_id) == (
        ob,
        ObligationStatus.VERIFIED,
        ResolvedBy.COORDINATOR,
        None,
    )
    [e] = events.of_type(conn, sweeps.SWEEP_RECORDED, run_id=run.run_id)
    assert e.payload == {
        "plan_id": str(events.of_type(conn, sweeps.PLANNED, run_id=run.run_id)[-1].seq),
        "outcome": "VERIFIED",
        "queries": len(results),
        "lines": 0,
        "left_out": 0,
        "swept": len(results),
        "bug_ids": [],
    }


def test_error_lines_fail_the_sweep_with_a_bug_on_the_traces_page(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    _sweep_obligation(conn, run.run_id)
    _net_trace(conn, run.run_id, "/dashboard", TRACE_B, 1000)
    _net_trace(conn, run.run_id, "/items/:id", TRACE_A)
    line = f"level=error trace={TRACE_A} NullReferenceException in ItemsController Authorization: Bearer abcdefgh123"
    assert logs.submit(conn, run.run_id, [[], [line]]) is ObligationStatus.FAILED
    [o] = coverage.for_run(conn, run.run_id, kind=ObligationKind.BACKEND_SWEEP)
    assert (o.status, o.resolved_by) == (ObligationStatus.FAILED, ResolvedBy.COORDINATOR)
    bug = _bug(conn, o.bug_id or "")
    assert bug.page_id == ensure_page(conn, "/items/:id") and bug.status is BugStatus.SUSPECTED
    assert "abcdefgh123" not in bug.symptom and "NullReferenceException" in bug.symptom
    [s] = bugs.run_sightings(conn, run.run_id)
    assert s.trace_id == TRACE_A
    [e] = events.of_type(conn, sweeps.SWEEP_RECORDED, run_id=run.run_id)
    assert e.payload == {
        "plan_id": str(events.of_type(conn, sweeps.PLANNED, run_id=run.run_id)[-1].seq),
        "outcome": "FAILED",
        "queries": 2,
        "lines": 1,
        "left_out": 0,
        "swept": 2,
        "bug_ids": [bug.bug_id],
    }


def test_two_failures_on_one_route_are_two_bugs_when_their_endpoints_differ(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    base = replace(OBS, top_frame=None, error_class="HttpError")
    first = _observe(conn, run.run_id, replace(base, endpoint="POST /api/items/1"))
    assert _observe(conn, run.run_id, replace(base, endpoint="POST /api/items/99")) == first
    assert _observe(conn, run.run_id, replace(base, endpoint="POST /api/orders")) != first
    assert _bug(conn, first).endpoint == "POST /api/items/1"


DOTNET = [
    "fail: Lending.Api.ItemsController[0]",
    f"      => SpanId:00f067aa0ba902b7, TraceId:{TRACE_A.upper()}, ParentId:0000000000000000 => RequestPath:/items",
    "      Saving the item failed",
    "      System.NullReferenceException: Object reference not set to an instance of an object.",
    "         at Lending.Api.ItemsController.Save(Item item) in ItemsController.cs:line 42",
]


def test_a_plain_text_stack_trace_stays_whole_on_the_page_of_its_inline_trace_id(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    _sweep_obligation(conn, run.run_id)
    _net_trace(conn, run.run_id, "/dashboard", TRACE_B)
    _net_trace(conn, run.run_id, "/items/:id", TRACE_A)
    assert logs.submit(conn, run.run_id, [DOTNET]) is ObligationStatus.FAILED
    [bug] = [_bug(conn, s.bug_id) for s in bugs.run_sightings(conn, run.run_id)]
    assert bug.page_id == ensure_page(conn, "/items/:id")
    assert all(line.strip() in bug.symptom for line in DOTNET), "the frames stay with their header line"
    [s] = bugs.run_sightings(conn, run.run_id)
    assert s.trace_id == TRACE_A
    [e] = events.of_type(conn, sweeps.SWEEP_RECORDED, run_id=run.run_id)
    assert e.payload["lines"] == len(DOTNET) and e.payload["bug_ids"] == [bug.bug_id]


def test_a_replys_first_line_does_not_join_the_record_of_the_reply_before_it(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    _sweep_obligation(conn, run.run_id)
    _net_trace(conn, run.run_id, "/items/:id", TRACE_A)
    _net_trace(conn, run.run_id, "/dashboard", TRACE_B, 1000)
    replies = [[f"ERROR a trace_id={TRACE_A}"], ["   at other.Frame() from a page cut mid-trace", "ERROR b"]]
    assert logs.submit(conn, run.run_id, replies) is ObligationStatus.FAILED
    seen = {s.trace_id: _bug(conn, s.bug_id).symptom for s in bugs.run_sightings(conn, run.run_id)}
    assert TRACE_A in seen and "other.Frame" not in seen[TRACE_A]
    assert any("other.Frame" in text and "ERROR b" in text for tid, text in seen.items() if tid != TRACE_A)


def test_a_record_naming_a_trace_the_browser_never_saw_goes_to_the_top_page_with_its_id(
    conn: sqlite3.Connection,
) -> None:
    run = _run(conn)
    _sweep_obligation(conn, run.run_id)
    _net_trace(conn, run.run_id, "/items/:id", TRACE_A)
    foreign = f"{0xC3:032x}"
    lines = [f"ERROR [worker,trace_id={foreign}] job failed", "\tat jobs.Sync.run(Sync.java:7)"]
    assert logs.submit(conn, run.run_id, [lines]) is ObligationStatus.FAILED
    [s] = bugs.run_sightings(conn, run.run_id)
    bug = _bug(conn, s.bug_id)
    assert s.trace_id == foreign and bug.page_id == ensure_page(conn, "/dashboard")
    assert "job failed" in bug.symptom and "Sync.java" in bug.symptom


@pytest.mark.parametrize(
    ("reply", "lines"),
    [
        ('{"level":"Error","msg":"boom"}', ['{"level":"Error","msg":"boom"}']),  # a JSON log line is a line
        (DOTNET[0] + "\n" + DOTNET[1], DOTNET[:2]),
        ({"streams": [{"stream": {"app": "a"}, "values": [["1", "one"], ["2", "two"]]}]}, ["one", "two"]),
        ({"data": {"resultType": "streams", "result": [{"values": [["1", "one"]]}]}}, ["one"]),
        (
            [{"line": '{"level":"Error"}'}, '{"msg":"a JSON line in a list"}'],
            ['{"level":"Error"}', '{"msg":"a JSON line in a list"}'],
        ),
    ],
)
def test_log_lines_are_read_from_plain_text_json_lines_and_loki_streams(reply: JsonValue, lines: list[str]) -> None:
    assert sweeps._log_lines(reply) == lines


def test_the_sweep_asks_the_code_map_before_the_write(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    _sweep_obligation(conn, run.run_id)
    _net_trace(conn, run.run_id, "/items/:id", TRACE_A)
    facts = WriteFreeFacts(conn, {"web:a.tsx"}, {"web:a.tsx"})
    assert logs.submit(conn, run.run_id, [[f"level=error trace={TRACE_A} boom"]], facts) is ObligationStatus.FAILED
    [s] = bugs.run_sightings(conn, run.run_id)
    assert (s.trace_id, s.own_change) == (TRACE_A, True)


def test_error_lines_without_their_findings_are_refused(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    ob = _sweep_obligation(conn, run.run_id)
    logs.trace(conn, run.run_id)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(triage, "sweep_findings", lambda *a, **kw: [])
        with pytest.raises(ValueError, match="without their findings"):
            logs.submit(conn, run.run_id, [["level=error boom"]])
    assert coverage.for_run(conn, run.run_id)[0].obligation_id == ob
    assert coverage.for_run(conn, run.run_id)[0].status is ObligationStatus.OPEN


def test_without_a_grafana_source_the_sweep_stays_open(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    _sweep_obligation(conn, run.run_id)
    assert logs.submit(conn, run.run_id, None) is ObligationStatus.OPEN
    [o] = coverage.for_run(conn, run.run_id, kind=ObligationKind.BACKEND_SWEEP)
    assert o.status is ObligationStatus.OPEN
    [e] = events.of_type(conn, sweeps.SWEEP_RECORDED, run_id=run.run_id)
    assert e.payload["outcome"] == "OPEN"


def test_a_sweep_with_no_log_source_to_ask_is_unverified_with_its_reason(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    _sweep_obligation(conn, run.run_id)
    assert logs.submit(conn, run.run_id, None, no_source=True) is ObligationStatus.UNVERIFIED
    [o] = coverage.for_run(conn, run.run_id, kind=ObligationKind.BACKEND_SWEEP)
    assert (o.status, o.waiver_reason) == (ObligationStatus.UNVERIFIED, unverified.NO_LOG_SOURCE)


def test_a_sweep_that_had_nothing_to_query_is_unverified_never_verified(conn: sqlite3.Connection) -> None:
    """No backend service or no id to look up: no log was read, so the sweep cannot stand for a clean backend."""
    run = _run(conn)
    _sweep_obligation(conn, run.run_id)
    with pytest.raises(ValueError, match="0 calls were planned"):
        logs.submit(conn, run.run_id, [[]])
    assert logs.submit(conn, run.run_id, []) is ObligationStatus.UNVERIFIED
    [o] = coverage.for_run(conn, run.run_id, kind=ObligationKind.BACKEND_SWEEP)
    assert (o.status, o.waiver_reason) == (ObligationStatus.UNVERIFIED, unverified.NOTHING_TO_QUERY)


# ---------------------------------------------------------------- staging a create_bug Draft


def test_stage_refuses_a_suspected_bug(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    bug_id = _observe(conn, run.run_id)
    with db.write(conn), pytest.raises(ValueError, match="CONFIRMED"):
        triage.stage(conn, bug_id, project_key="DEMO")
    assert conn.execute("SELECT count(*) FROM jira_drafts").fetchone()[0] == 0


def test_stage_drafts_a_regressed_bug(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    bug_id = _observe(conn, run.run_id)
    with db.write(conn):
        bugs.set_status(conn, bug_id, BugStatus.REGRESSED, frm=(BugStatus.SUSPECTED,))
        draft_id = triage.stage(conn, bug_id, project_key="DEMO")
    d = drafts.get(conn, draft_id)
    assert d and (d.action, d.bug_id) == (DraftAction.CREATE_BUG, bug_id)


def test_stage_drafts_a_confirmed_bug_masked_and_capped_without_acli(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_subprocess(*a: object, **k: object) -> None:
        raise AssertionError("stage must never run acli")

    monkeypatch.setattr(subprocess, "run", no_subprocess)
    monkeypatch.setattr(subprocess, "Popen", no_subprocess)
    noisy = replace(OBS, symptom="token=s3cr3tvalue " + "very long symptom line\n" * 2_000)
    run = _run(conn)
    bug_id = _observe(conn, run.run_id, noisy)
    _reverify(conn, run.run_id, bug_id, True)
    with db.write(conn):
        draft_id = triage.stage(conn, bug_id, project_key="DEMO")
    d = drafts.get(conn, draft_id)
    assert d and (d.action, d.status, d.target_key, d.bug_id) == (
        DraftAction.CREATE_BUG,
        DraftStatus.STAGED,
        "DEMO",
        bug_id,
    )
    assert d.payload["projectKey"] == "DEMO" and d.payload["type"] == "Bug"
    assert d.payload["summary"] == "Badge shows NaN"
    description = str(d.payload["description"])
    assert "s3cr3tvalue" not in description and "[masked]" in description
    assert len(description) <= triage.DESCRIPTION_TOKENS * 4 and "more lines left out" in description
    assert _bug(conn, bug_id).status is BugStatus.CONFIRMED


@pytest.mark.parametrize(
    ("reply", "lines"),
    [
        ('{"level":"ERROR","msg":"db failed","result":null}', ['{"level":"ERROR","msg":"db failed","result":null}']),
        ('{"level":"error","line":42,"msg":"x"}', ['{"level":"error","line":42,"msg":"x"}']),
        ([{"line": f'{{"text":"boom","trace_id":"{TRACE_A}"}}'}], [f'{{"text":"boom","trace_id":"{TRACE_A}"}}']),
        ([{"message": "db failed", "result": None}], ['{"message":"db failed","result":null}']),
    ],
)
def test_a_structured_json_log_line_is_a_line_not_a_reply(reply: JsonValue, lines: list[str]) -> None:
    assert sweeps._log_lines(reply) == lines


EMPTY_REPLY: dict[str, JsonValue] = {"data": [], "hints": ["widen the range"], "metadata": {"linesReturned": 0}}
ENTRIES: list[JsonValue] = [{"timestamp": "1", "line": "ERROR one", "labels": {"app": "a"}}, {"line": "ERROR two"}]


@pytest.mark.parametrize(
    ("reply", "lines"),
    [
        (EMPTY_REPLY, []),
        (json.dumps(EMPTY_REPLY), []),  # the same reply as JSON text: it was once kept whole, as one "log line"
        (json.dumps(EMPTY_REPLY, indent=2), []),
        ({"data": None, "metadata": {"linesReturned": 0}}, []),  # a Go server writes an empty list as null
        ({"data": ENTRIES, "streams": [], "metadata": {"linesReturned": 2}}, ["ERROR one", "ERROR two"]),
        (json.dumps({"data": ENTRIES}), ["ERROR one", "ERROR two"]),
        ({"type": "text", "text": json.dumps(EMPTY_REPLY)}, []),  # inside an MCP content item
        ({"content": [{"type": "text", "text": json.dumps({"data": ENTRIES})}]}, ["ERROR one", "ERROR two"]),
    ],
)
def test_a_grafana_mcp_reply_is_read_as_an_object_and_as_json_text(reply: JsonValue, lines: list[str]) -> None:
    assert sweeps._log_lines(reply) == lines


@pytest.mark.parametrize("reply", ['{"status":"success"}', {"hints": []}, '{"data":[{"labels":{}}]}', '{"data":7}'])
def test_json_of_an_unknown_shape_is_refused_not_kept_as_a_line(reply: JsonValue) -> None:
    with pytest.raises(ValueError, match=r"--results: not a Loki reply: an object with keys \["):
        sweeps._log_lines(reply)


def test_sweep_bugs_are_told_apart_by_exception_class_and_top_frame(conn: sqlite3.Connection) -> None:
    run = _run(conn)
    _sweep_obligation(conn, run.run_id)
    _net_trace(conn, run.run_id, "/items/:id", TRACE_A)
    _net_trace(conn, run.run_id, "/items/:id", TRACE_B)
    lines = [
        f"ERROR trace_id={TRACE_A} java.lang.IllegalStateException: boom",
        "\tat com.acme.Orders.save(Orders.java:10)",
        f"ERROR trace_id={TRACE_B} java.lang.NullPointerException: npe",
        "\tat com.acme.Items.load(Items.java:5)",
        "level=error db failed",
    ]
    assert logs.submit(conn, run.run_id, [lines]) is ObligationStatus.FAILED
    found = {(b.error_class, b.top_frame) for b in (_bug(conn, s.bug_id) for s in bugs.run_sightings(conn, run.run_id))}
    assert found == {
        ("java.lang.IllegalStateException", "com.acme.Orders.save(Orders.java:10)"),
        ("java.lang.NullPointerException", "com.acme.Items.load(Items.java:5)"),
        (triage.SWEEP_ERROR_CLASS, None),
    }
