"""engine/prepass.py: the env check (T7, a Build change), the resumable page list, recording one page's outcome,
T6 with the dispatch policy, and the async run that checks pages outside any write (spec 6.2, 6.7)."""

import asyncio
import sqlite3
from collections.abc import Callable, Collection, Sequence

import msgspec
import pytest

from argus.core.enums import (
    BudgetMode,
    BugStatus,
    MacroOp,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PageReason,
    PrepassResult,
    ResolvedBy,
    RunMode,
    RunStatus,
    Severity,
    SignalKind,
)
from argus.core.models import BugObservation, MacroStep, MonitorHit, NavMacro, RunRecord
from argus.engine import decisions as policy
from argus.engine import fsm, prepass, summary, unverified
from argus.engine.ports import ENV_WARNING, NET_TRACE, EnvReport, Hit, PageOutcome, PageTask, ac_macro_name
from argus.store import bugs, coverage, db, decisions, events, navigation, research, run_pages, runs
from argus.store.pages import ensure_page
from argus.views.run import report_md
from twin_workspace import reusable_check, static_result

S, K, OB = RunStatus, ObligationKind, ObligationStatus
KEY = "DEMO-7"
AC1, AC2 = (f"AC-{n}" for n in (1, 2))
AC1_TEXT = "the badge shows a number"
TRACE = f"{0xA1:032x}"
CLEAN = PageOutcome(result=PrepassResult.CLEAN)
OBS = BugObservation(
    route_pattern="/dashboard",
    title="Badge shows NaN",
    symptom="The loans badge renders NaN",
    severity=Severity.HIGH,
    http_status=500,
    error_class="TypeError",
)


class Facts:
    """A CodeFacts double: every page reaches the 'stats' service; bugs are placed on an untouched file."""

    def touched_files(self, ticket_key: str) -> set[str]:
        return {"web:src/dashboard/DashboardPage.tsx"}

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
        return {"web:src/shared/Badge.tsx"}, "its endpoint"


FACTS = Facts()


def _run(
    conn: sqlite3.Connection,
    routes: dict[str, float],
    *,
    status: RunStatus = S.PREPASS_RUNNING,
    build: str | None = None,
    budget: BudgetMode = BudgetMode.STANDARD,
    review: bool = False,
) -> tuple[str, dict[str, int]]:
    """A VERIFY Run with its pages, one impacted_page obligation each, a criterion on the first route, the sweep."""
    with db.write(conn):
        run = runs.create(conn, mode=RunMode.VERIFY, ticket_key=KEY, budget=budget, review=review, ts_ms=1)
        conn.execute("UPDATE runs SET status = ?, build = ? WHERE run_id = ?", (status.value, build, run.run_id))
        ids = {}
        for route, priority in routes.items():
            ids[route] = ensure_page(conn, route)
            run_pages.add(conn, run.run_id, ids[route], PageReason.IMPACT, priority)
            coverage.add(conn, run.run_id, K.IMPACTED_PAGE, route, f"{route} works", page_id=ids[route])
        first = next(iter(ids.values()))
        coverage.add(conn, run.run_id, K.ACCEPTANCE_CRITERION, AC1, AC1_TEXT, page_id=first)
        coverage.add(conn, run.run_id, K.BACKEND_SWEEP, "backend", "no backend errors")
    return run.run_id, ids


def _get(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    run = runs.get(conn, run_id)
    assert run
    return run


def _log(conn: sqlite3.Connection, run_id: str) -> list[str]:
    return [
        str(e.payload["transition"]) if e.event_type == fsm.TRANSITION_EVENT else e.event_type
        for e in events.for_run(conn, run_id)
    ]


def _obligations(conn: sqlite3.Connection, run_id: str) -> dict[tuple[ObligationKind, str], ObligationStatus]:
    return {(o.kind, o.ref): o.status for o in coverage.for_run(conn, run_id)}


def _record(conn: sqlite3.Connection, run_id: str, page_id: int, outcome: PageOutcome = CLEAN) -> bool:
    return prepass.record(conn, run_id, page_id, outcome, facts=FACTS)


# ---------------------------------------------------------------- apply_env


def test_a_healthy_env_sets_the_build_and_the_start_once(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/dashboard": 1.0})
    assert prepass.apply_env(conn, run_id, EnvReport(build="a", healthy=True), now=1_000)
    assert prepass.apply_env(conn, run_id, EnvReport(build="a", healthy=True), now=2_000)
    run = _get(conn, run_id)
    assert (run.status, run.build, run.prepass_started_ms) == (S.PREPASS_RUNNING, "a", 1_000)
    assert _log(conn, run_id) == []


def test_an_unhealthy_env_takes_t7_with_a_blocking_question_each_time(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/dashboard": 1.0})
    down = EnvReport(build="a", healthy=False, detail="stats is down")
    assert not prepass.apply_env(conn, run_id, down)
    assert _get(conn, run_id).status is S.AWAITING_PLAN_APPROVAL
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert (asked.run_id, asked.gate) == (
        run_id,
        "plan",
    ) and "the app answered unhealthy: stats is down" in asked.question
    assert not asked.question.startswith("[") and "env check 1" not in asked.question
    assert fsm.answer(conn, run_id, asked.decision_id, "redeployed").status is S.PREPASS_RUNNING
    assert not prepass.apply_env(conn, run_id, down)  # still down: a new question, T7 again
    assert _log(conn, run_id) == ["T7", "gate.auto_pass", "T5", "T7"]
    (again,) = decisions.open_blocking(conn, KEY, run_id)
    assert again.decision_id != asked.decision_id and again.question == asked.question


def test_the_env_hold_says_when_the_app_gave_no_reply(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/dashboard": 1.0})
    assert not prepass.apply_env(conn, run_id, EnvReport(build="a", healthy=False, detail="timed out", no_reply=True))
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert asked.question.startswith("env check failed on build a: no reply from the app: timed out. Answer `yes` to")


UNKNOWN = "build unknown (https://app.staging.example.com/version: HTTP 404): build tracking is off"


def test_explore_keeps_going_with_an_unknown_build(conn: sqlite3.Connection) -> None:
    run_id = runs.create(conn, mode=RunMode.EXPLORE, budget=BudgetMode.STANDARD).run_id
    conn.execute("UPDATE runs SET status='PREPASS_RUNNING' WHERE run_id=?", (run_id,))
    env = EnvReport(build=None, healthy=True, warning=UNKNOWN)
    assert prepass.apply_env(conn, run_id, env, now=1_000)
    assert prepass.apply_env(conn, run_id, env, now=2_000)  # a rerun: the same warning is logged once
    run = _get(conn, run_id)
    assert (run.status, run.build, run.prepass_started_ms) == (S.PREPASS_RUNNING, None, 1_000)
    assert [e.payload["warning"] for e in events.of_type(conn, ENV_WARNING, run_id=run_id)] == [UNKNOWN]
    assert not decisions.open_blocking(conn, KEY, run_id)
    assert prepass.apply_env(conn, run_id, EnvReport(build="a", healthy=True))  # known again: the warning is over
    assert [e.payload["warning"] for e in events.of_type(conn, ENV_WARNING, run_id=run_id)] == [UNKNOWN, ""]
    assert _get(conn, run_id).build == "a"


def test_a_previous_env_waiver_cannot_cover_an_unknown_build(conn: sqlite3.Connection) -> None:
    rid, _ = _run(conn, {"/a": 1.0}, build="old")
    env = EnvReport(build=None, healthy=False, detail="offline")
    with db.write(conn):
        fsm.pause(conn, rid, "env", "Continue?", None, 100, env.detail)
    (asked,) = decisions.open_blocking(conn, KEY, rid)
    fsm.answer(conn, rid, asked.decision_id, "yes")
    assert policy.env_waved_on(conn, _get(conn, rid), env)
    assert not prepass.apply_env(conn, rid, env)
    assert _get(conn, rid).build == "old" and _get(conn, rid).prepass_started_ms is None
    assert "VERIFY stopped" in fsm.next_step(conn, rid)
    with pytest.raises(fsm.FsmError):
        fsm.approve(conn, rid, "human")
    assert research.issue(conn, rid)
    assert prepass.apply_env(conn, rid, EnvReport(build="new", healthy=True))
    assert _get(conn, rid).build == "new" and not research.issue(conn, rid)


def test_build_recovery_preserves_tenant_block_and_research(conn: sqlite3.Connection) -> None:
    rid, _ = _run(conn, {"/a": 1.0})
    conn.execute("INSERT INTO investigation VALUES(?, 'pending', 'tenant mismatch', 'prior')", (rid,))
    for build in (None, "", "  "):
        assert not prepass.apply_env(conn, rid, EnvReport(build=build, healthy=True))
        assert "VERIFY stopped" in fsm.next_step(conn, rid)
    prepass.apply_env(conn, rid, EnvReport(build="a", healthy=True))
    row = conn.execute("SELECT pending,blocked,agency FROM investigation WHERE run_id=?", (rid,)).fetchone()
    assert tuple(row) == ("pending", "tenant mismatch", "prior")
    assert "tenant mismatch" in fsm.next_step(conn, rid)


@pytest.mark.parametrize("env", [EnvReport("b", True), EnvReport("a", False)])
def test_tenant_recovery_waits_for_health_or_build_decision(conn: sqlite3.Connection, env: EnvReport) -> None:
    rid, _ = _run(conn, {"/a": 1.0}, build="a", review=True)
    conn.execute("INSERT INTO investigation(run_id,blocked) VALUES(?, 'tenant mismatch')", (rid,))
    assert not prepass.apply_env(conn, rid, EnvReport(None, True))
    assert not prepass.apply_env(conn, rid, env)
    (asked,) = decisions.open_blocking(conn, KEY, rid)
    assert "--answer" in fsm.next_step(conn, rid)
    fsm.answer(conn, rid, asked.decision_id, "yes")
    assert "--approve" in fsm.next_step(conn, rid)
    fsm.approve(conn, rid, "human")
    assert "tenant mismatch" in fsm.next_step(conn, rid)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [S.PREPASS_RUNNING, S.DISPATCHED, S.EXPLORING])
async def test_tenant_retry_needs_a_build_and_tenant_confirmation(conn: sqlite3.Connection, status: RunStatus) -> None:
    rid, _ = _run(conn, {"/a": 1.0}, status=status, build="a")
    research.set_block(conn, rid, tenant="tenant mismatch")

    async def confirm() -> None:
        assert research.blocks(conn, rid) == ("", "tenant mismatch")
        research.set_block(conn, rid, tenant="")

    async def check(task: PageTask) -> PageOutcome:
        assert status is S.PREPASS_RUNNING and not research.issue(conn, rid)
        return CLEAN

    with pytest.raises(prepass.PrepassError, match="known build"):
        await prepass.run(conn, rid, EnvReport(None, True), check, facts=FACTS, prepare=confirm)
    with pytest.raises(prepass.PrepassError, match="agency"):
        await prepass.run(conn, rid, EnvReport("a", True), check, facts=FACTS)
    await prepass.run(conn, rid, EnvReport("b", True), check, facts=FACTS, prepare=confirm)
    assert not research.issue(conn, rid)
    if status is not S.PREPASS_RUNNING:
        assert [o.ref for o in coverage.for_run(conn, rid, kind=K.DRIFT)] == ["build b"]


def test_a_yes_to_a_held_env_failure_does_not_hold_again_on_it(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/dashboard": 1.0})
    with db.write(conn):  # `run start --review`: the plan Gate waits for an approval
        conn.execute("UPDATE runs SET review = 1 WHERE run_id = ?", (run_id,))
    down = EnvReport(build="a", healthy=False, detail="https://app.staging.example.com/health: HTTP 500")
    assert not prepass.apply_env(conn, run_id, down)
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert "Answer `yes` to go on anyway" in asked.question
    assert fsm.answer(conn, run_id, asked.decision_id, "yes, go on").status is S.AWAITING_PLAN_APPROVAL
    assert fsm.approve(conn, run_id, fsm.HUMAN).status is S.PREPASS_RUNNING
    assert prepass.apply_env(conn, run_id, down)  # the same failure on the same build: no second hold
    assert _log(conn, run_id).count("T7") == 1
    (said,) = events.of_type(conn, ENV_WARNING, run_id=run_id)
    assert down.detail in str(said.payload["warning"])
    assert not prepass.apply_env(conn, run_id, msgspec.structs.replace(down, build="b"))  # another build: holds
    assert [p["pause"] for p in policy.pauses(conn, _get(conn, run_id))] == ["env", "env"]  # the yes was for build a


def test_a_yes_does_not_cover_another_failure(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/dashboard": 1.0})
    down = EnvReport(build="a", healthy=False, detail="health: HTTP 500")
    assert not prepass.apply_env(conn, run_id, down)
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    fsm.answer(conn, run_id, asked.decision_id, "yes")
    assert not prepass.apply_env(conn, run_id, msgspec.structs.replace(down, detail="health: HTTP 503"))


def test_outside_the_prepass_the_env_check_only_hands_the_build_on(conn: sqlite3.Connection) -> None:
    """What follows from a Build is build_change's to say (test_build_change.py). An unhealthy app pauses no
    Run that is past its pre-pass."""
    run_id, _ = _run(conn, {"/dashboard": 1.0}, status=S.EXPLORING, build="a")
    assert not prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=False, detail="stats is down"))
    assert _get(conn, run_id).status is S.EXPLORING and not decisions.open_blocking(conn, KEY, run_id)
    assert [o.ref for o in coverage.for_run(conn, run_id, kind=K.DRIFT)] == ["build b"]


def test_an_unhealthy_app_on_another_build_pauses_for_the_failure_first(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/dashboard": 1.0}, build="a")
    assert not prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=False, detail="stats is down"))
    (paused,) = policy.pauses(conn, _get(conn, run_id))
    assert (paused["pause"], paused["build"], paused["env"]) == ("env", "b", "stats is down")
    assert _get(conn, run_id).build == "a" and not coverage.for_run(conn, run_id, kind=K.DRIFT)


# ---------------------------------------------------------------- pending


def test_pending_lists_unchecked_pages_by_priority_with_their_macros(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/items": 1.0, "/dashboard": 3.0, "/members": 2.0}, build="a")
    step = MacroStep(op=MacroOp.GOTO, target="/items")
    with db.write(conn):
        navigation.save_macro(
            conn, NavMacro(name="to-items", target_page_id=ids["/items"], steps=(step,)), source_run=run_id
        )
        for ac in (AC1, AC2):  # the second has a macro but no obligation in this Run
            name = ac_macro_name(KEY, ac, AC1_TEXT)
            navigation.save_macro(
                conn,
                NavMacro(
                    name=name,
                    target_page_id=ids["/items"],
                    steps=(step, MacroStep(op=MacroOp.WAIT, value="number")),
                    assert_text="number",
                ),
                source_run=run_id,
            )
    assert not prepass.pending(conn, run_id)[-1].ac_macros
    static_result(conn, AC1_TEXT, "/items", "number")
    _record(conn, run_id, ids["/members"])
    tasks = prepass.pending(conn, run_id)
    assert [t.route for t in tasks] == ["/dashboard", "/items"]
    dash, items = tasks
    assert dash == PageTask(
        run_id=run_id,
        page_id=ids["/dashboard"],
        route="/dashboard",
        build="a",
    )
    assert (items.macro, items.ac_macros) == ("to-items", (ac_macro_name(KEY, AC1, AC1_TEXT),))  # it is on /items


def test_pending_offers_no_macro_recorded_for_a_criterion_since_rewritten(conn: sqlite3.Connection) -> None:
    """AC ids are positional: a macro recorded for a criterion's old text must not verify its new text."""
    run_id, ids = _run(conn, {"/items": 1.0}, build="a")
    step = MacroStep(op=MacroOp.GOTO, target="/items")
    old = ac_macro_name(KEY, AC1, "the badge shows a count")
    with db.write(conn):
        navigation.save_macro(conn, NavMacro(name=old, target_page_id=ids["/items"], steps=(step,)), source_run=run_id)
    (items,) = prepass.pending(conn, run_id)
    assert items.ac_macros == ()


# ---------------------------------------------------------------- record


def test_a_clean_load_with_navigation_still_needs_a_content_check(conn: sqlite3.Connection) -> None:
    rid, ids = _run(conn, {"/dashboard": 1.0, "/items": 2.0})
    with db.write(conn):
        navigation.save_macro(
            conn,
            NavMacro(name="items", target_page_id=ids["/items"], steps=(MacroStep(op=MacroOp.GOTO, target="/items"),)),
        )
    for pid in ids.values():
        assert _record(conn, rid, pid)
    prepass.finish(conn, rid)
    assert _obligations(conn, rid)[K.IMPACTED_PAGE, "/items"] is OB.OPEN
    assert all(p.status is PageQueueStatus.QUEUED for p in run_pages.for_run(conn, rid))


def test_replay_claim_must_match_the_saved_check_on_its_own_page(conn: sqlite3.Connection) -> None:
    rid, ids = _run(conn, {"/dashboard": 2.0, "/items": 1.0}, build="a")
    reusable_check(conn, rid, ids["/dashboard"])
    for route, text in [("/items", "number"), ("/dashboard", "unrelated")]:
        assert _record(conn, rid, ids[route], PageOutcome(PrepassResult.CLEAN, ac_passed={AC1: text}))
    assert set(_obligations(conn, rid).values()) == {OB.OPEN}


def test_a_clean_page_verifies_its_page_and_passed_criteria(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 1.0}, build="a")
    reusable_check(conn, run_id, ids["/dashboard"])
    outcome = PageOutcome(
        result=PrepassResult.CLEAN, ac_passed={AC1: "number"}, trace_ids=(TRACE, TRACE), evidence_cas=("c1",)
    )
    assert _record(conn, run_id, ids["/dashboard"], outcome)
    assert run_pages.for_run(conn, run_id)[0].prepass is PrepassResult.CLEAN
    obligations = {o.ref: o for o in coverage.for_run(conn, run_id)}
    assert (obligations["/dashboard"].status, obligations["/dashboard"].resolved_by) == (
        OB.VERIFIED,
        ResolvedBy.PREPASS,
    )
    assert (obligations[AC1].status, obligations[AC1].evidence_cas) == (OB.VERIFIED, "c1")
    assert obligations["backend"].status is OB.OPEN
    report = report_md(summary.report_data(conn, run_id))
    assert report.count("expected: number; observed: number; Pre-pass replay") == 2
    (trace,) = events.of_type(conn, NET_TRACE, run_id=run_id)
    assert (trace.trace_id, trace.page_id, trace.actor) == (TRACE, ids["/dashboard"], "prepass")
    assert trace.payload == {"trace_id": TRACE, "page_id": ids["/dashboard"], "service": "stats", "failed": None}
    (page,) = events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id)
    assert (page.page_id, page.payload["result"], page.payload["cas"]) == (ids["/dashboard"], "clean", ["c1"])
    assert page.payload["found"] == []


def test_findings_become_suspected_bugs_and_hits_make_an_anomaly(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 1.0}, build="a")
    hit = MonitorHit(kind=SignalKind.JS_ERROR, sig_key="k", message="boom", url="http://localhost/dashboard", ts_ms=1)
    outcome = PageOutcome(result=PrepassResult.CLEAN, hits=(hit,), findings=(OBS,), trace_ids=(TRACE,))
    _record(conn, run_id, ids["/dashboard"], outcome)
    assert run_pages.for_run(conn, run_id)[0].prepass is PrepassResult.ANOMALY
    assert _obligations(conn, run_id)[(K.IMPACTED_PAGE, "/dashboard")] is OB.OPEN
    (sighting,) = bugs.run_sightings(conn, run_id)
    assert (sighting.bug_status, sighting.trace_id, sighting.own_change) == (BugStatus.SUSPECTED, TRACE, False)
    assert _log(conn, run_id) == ["bug.observed", NET_TRACE, prepass.PREPASS_PAGE]
    (page,) = events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id)
    assert page.payload["bugs"] == [sighting.bug_id]


def test_a_failed_call_marks_its_trace_and_the_page_event_names_the_first_hits(conn: sqlite3.Connection) -> None:
    """A brief listed every trace id the pre-pass saw, and said nowhere what made the page an anomaly."""
    run_id, ids = _run(conn, {"/dashboard": 1.0}, build="a")
    other = f"{0xB2:032x}"
    hits = tuple(
        MonitorHit(kind=SignalKind.HTTP_ERROR, sig_key=f"k{n}", message=f"GET /api/stats -> 50{n}", url="", ts_ms=n)
        for n in range(7)
    )
    failed = ((TRACE, "GET /api/stats -> 500"),)
    outcome = PageOutcome(PrepassResult.ANOMALY, hits, trace_ids=(TRACE, other), failed_calls=failed)
    _record(conn, run_id, ids["/dashboard"], outcome)
    traces = {e.trace_id: e.payload["failed"] for e in events.of_type(conn, NET_TRACE, run_id=run_id)}
    assert traces == {TRACE: "GET /api/stats -> 500", other: None}, "every id is kept: the backend sweep reads them"
    (page,) = events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id)
    assert page.payload["hits"] == 7
    assert page.payload["found"] == [f"http_error: GET /api/stats -> 50{n}" for n in range(5)]


class OwnFacts(Facts):
    """Places every bug on a touched file, and fails when the code map is asked inside a store write (git)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def touched_files(self, ticket_key: str) -> set[str]:
        assert not self.conn.in_transaction, "touched_files ran inside a write"
        return super().touched_files(ticket_key)

    def place(self, page_id: int, obs: BugObservation) -> tuple[set[str], str] | None:
        assert not self.conn.in_transaction, "place ran inside a write"
        return self.touched_files(""), "its endpoint"


def test_record_asks_the_code_map_before_its_write(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 1.0}, build="a")
    outcome = PageOutcome(result=PrepassResult.ANOMALY, findings=(OBS,))
    assert prepass.record(conn, run_id, ids["/dashboard"], outcome, facts=OwnFacts(conn))
    (sighting,) = bugs.run_sightings(conn, run_id)
    assert sighting.own_change is True


def test_a_page_is_recorded_once_and_only_during_the_prepass(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 1.0}, build="a")
    assert _record(conn, run_id, ids["/dashboard"])
    assert not _record(conn, run_id, ids["/dashboard"], PageOutcome(result=PrepassResult.ERROR))
    other, other_ids = _run(conn, {"/items": 1.0}, status=S.AWAITING_PLAN_APPROVAL)
    assert not _record(conn, other, other_ids["/items"])
    assert run_pages.for_run(conn, run_id)[0].prepass is PrepassResult.CLEAN
    assert run_pages.for_run(conn, other)[0].prepass is None
    assert len(events.of_type(conn, prepass.PREPASS_PAGE)) == 1


# ---------------------------------------------------------------- finish


def test_a_passed_macro_does_not_verify_a_criterion_the_ticket_left_unsettled(conn: sqlite3.Connection) -> None:
    """However its macro came to be kept, nothing settled the criterion in this Run (ADR 0005)."""
    run_id, ids = _run(conn, {"/dashboard": 1.0}, build="a")
    reusable_check(conn, run_id, ids["/dashboard"])
    hint = f"{unverified.NOT_SETTLED}{unverified.HINTED}Limit: max 200 (V)"
    with db.write(conn):
        (ac1,) = coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION)
        coverage.note(conn, ac1.obligation_id, hint)  # as the plan left it
    outcome = PageOutcome(result=PrepassResult.CLEAN, ac_passed={AC1: "number"}, evidence_cas=("c1",))
    assert _record(conn, run_id, ids["/dashboard"], outcome)
    (ac1,) = coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION)
    assert ac1.status is OB.OPEN and ac1.hint == hint
    assert _obligations(conn, run_id)[K.IMPACTED_PAGE, "/dashboard"] is OB.OPEN


def test_finish_dispatches_and_advances_in_one_write(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 2.0, "/items": 1.0}, build="a")
    with pytest.raises(fsm.GuardRefused, match="T6"):
        prepass.finish(conn, run_id)
    reusable_check(conn, run_id, ids["/dashboard"])
    _record(conn, run_id, ids["/dashboard"], PageOutcome(result=PrepassResult.CLEAN, ac_passed={AC1: "number"}))
    _record(conn, run_id, ids["/items"], PageOutcome(result=PrepassResult.ANOMALY))
    run = prepass.finish(conn, run_id)
    assert run.status is S.DISPATCHED
    status = {p.page_id: p.status for p in run_pages.for_run(conn, run_id)}
    assert status == {ids["/dashboard"]: PageQueueStatus.CLEARED, ids["/items"]: PageQueueStatus.QUEUED}
    assert _log(conn, run_id)[-1] == "T6"


@pytest.mark.parametrize("status", [S.AWAITING_PLAN_APPROVAL, S.DISPATCHED, S.ABORTED])
def test_finish_leaves_a_run_that_moved_on_as_it_is(conn: sqlite3.Connection, status: RunStatus) -> None:
    run_id, _ = _run(conn, {"/dashboard": 1.0}, status=status, build="a")
    before = _log(conn, run_id)
    assert prepass.finish(conn, run_id) == _get(conn, run_id)
    assert _get(conn, run_id).status is status and _log(conn, run_id) == before


# ---------------------------------------------------------------- run


@pytest.mark.asyncio
async def test_run_checks_pending_pages_outside_any_write_then_dispatches(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0, "/b": 3.0, "/c": 2.0}, build=None)
    seen: list[str] = []
    live, peak = 0, 0

    async def check(task: PageTask) -> PageOutcome:
        nonlocal live, peak
        assert not conn.in_transaction
        assert task.build == "a"
        seen.append(task.route)
        live += 1
        peak = max(peak, live)
        await asyncio.sleep(0.01)
        live -= 1
        if task.route == "/c":
            raise TimeoutError("page did not load")
        return CLEAN

    run = await prepass.run(conn, run_id, EnvReport(build="a", healthy=True), check, facts=FACTS, concurrency=2)
    assert sorted(seen) == ["/a", "/b", "/c"] and seen[0] == "/b"
    assert peak == 2
    assert run.status is S.DISPATCHED  # /c errored and a criterion is open on /a, so both stay QUEUED
    by_page = {p.route: p.prepass for p in run_pages.for_run(conn, run_id)}
    assert by_page == {"/a": PrepassResult.CLEAN, "/b": PrepassResult.CLEAN, "/c": PrepassResult.ERROR}
    errored = [e for e in events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id) if e.page_id == ids["/c"]]
    assert "TimeoutError" in str(errored[0].payload["error"])


@pytest.mark.asyncio
async def test_a_page_check_that_never_settles_ends_as_an_error(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hung check (a rAF that never fires in a hidden iframe) would hold every later `run prepass` on the same
    first page; past PAGE_CHECK_S it is that page's error and the others are checked."""
    monkeypatch.setattr(prepass, "PAGE_CHECK_S", 0.05)
    run_id, ids = _run(conn, {"/a": 1.0, "/hangs": 2.0}, build="a")

    async def check(task: PageTask) -> PageOutcome:
        if task.route == "/hangs":
            await asyncio.Event().wait()
        return CLEAN

    run = await asyncio.wait_for(prepass.run(conn, run_id, EnvReport(build="a", healthy=True), check, facts=FACTS), 5)
    assert run.status is S.DISPATCHED
    by_page = {p.route: p.prepass for p in run_pages.for_run(conn, run_id)}
    assert by_page == {"/a": PrepassResult.CLEAN, "/hangs": PrepassResult.ERROR}
    (hung,) = [e for e in events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id) if e.page_id == ids["/hangs"]]
    assert hung.payload["error"] == "the page check took longer than 0.05 s"


@pytest.mark.asyncio
async def test_run_resumes_with_only_the_unchecked_pages(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/a": 1.0, "/b": 2.0}, build="a")
    _record(conn, run_id, ids["/b"])
    seen: list[str] = []

    async def check(task: PageTask) -> PageOutcome:
        seen.append(task.route)
        return CLEAN

    run = await prepass.run(conn, run_id, EnvReport(build="a", healthy=True), check, facts=FACTS)
    assert seen == ["/a"]
    assert run.status is S.DISPATCHED


@pytest.mark.asyncio
async def test_run_checks_nothing_when_the_env_fails(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0})

    async def check(task: PageTask) -> PageOutcome:
        raise AssertionError("no page is checked on a failed env")

    run = await prepass.run(conn, run_id, EnvReport(build="a", healthy=False), check, facts=FACTS)
    assert run.status is S.AWAITING_PLAN_APPROVAL


# ---------------------------------------------------------------- an expired sign-in (spec 8.1)

SIGNED_OUT = PageOutcome(
    result=PrepassResult.ANOMALY, findings=(OBS,), error="redirected to sign-in", auth_expired=True
)


def test_an_expired_sign_in_ends_the_page_as_error_and_waits_at_the_plan_gate(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 2.0, "/items": 1.0}, build="a")
    assert _record(conn, run_id, ids["/dashboard"], SIGNED_OUT)
    run = _get(conn, run_id)
    assert run.status is S.AWAITING_PLAN_APPROVAL
    assert [p.prepass for p in run_pages.for_run(conn, run_id)] == [PrepassResult.ERROR, None]
    assert bugs.run_sightings(conn, run_id) == []  # a sign-in screen's findings are not the page's
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert (asked.run_id, asked.gate) == (run_id, "plan") and "sign-in expired" in asked.question
    assert not asked.question.startswith("[") and "sign-in 1" not in asked.question
    assert "`argus auth login`" in asked.question and "answer yes" in asked.question
    assert _log(conn, run_id) == [prepass.PREPASS_PAGE, "T7"]
    (page,) = events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id)
    assert (page.payload["result"], page.payload["auth_expired"]) == ("error", True)
    assert not _record(conn, run_id, ids["/items"])  # nothing more is recorded until the human signs in


def test_after_signing_in_again_yes_passes_the_gate_and_the_error_pages_are_rechecked(
    conn: sqlite3.Connection,
) -> None:
    run_id, ids = _run(conn, {"/dashboard": 3.0, "/items": 2.0, "/members": 1.0}, build="a")
    _record(conn, run_id, ids["/members"], PageOutcome(result=PrepassResult.ERROR, error="unreachable"))
    _record(conn, run_id, ids["/dashboard"], SIGNED_OUT)
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert fsm.answer(conn, run_id, asked.decision_id, "yes, signed in").status is S.PREPASS_RUNNING
    assert prepass.apply_env(conn, run_id, EnvReport(build="a", healthy=True))
    assert [t.route for t in prepass.pending(conn, run_id)] == ["/dashboard", "/items"]  # /members keeps its error
    assert _record(conn, run_id, ids["/dashboard"], SIGNED_OUT)  # expired again: a new question, T7 again
    assert len(decisions.open_blocking(conn, KEY, run_id)) == 1
    assert _log(conn, run_id).count("T7") == 2


@pytest.mark.asyncio
async def test_run_stops_checking_pages_once_the_sign_in_expired(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 3.0, "/b": 2.0, "/c": 1.0}, build="a")
    seen: list[str] = []

    async def check(task: PageTask) -> PageOutcome:
        seen.append(task.route)
        return SIGNED_OUT

    run = await prepass.run(conn, run_id, EnvReport(build="a", healthy=True), check, facts=FACTS)
    assert seen == ["/a"]
    assert run.status is S.AWAITING_PLAN_APPROVAL
    assert [p.prepass for p in run_pages.for_run(conn, run_id)] == [PrepassResult.ERROR, None, None]


@pytest.mark.asyncio
async def test_concurrent_findings_share_history(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/a": 1.0, "/b": 2.0}, build="a")
    calls: list[str] = []

    def history(key: str) -> Callable[[], None]:
        assert not conn.in_transaction
        return lambda: calls.append(key)

    async def check(task: PageTask) -> PageOutcome:
        return PageOutcome(result=PrepassResult.CLEAN, findings=(OBS,))

    await prepass.run(
        conn, run_id, EnvReport(build="a", healthy=True), check, facts=FACTS, concurrency=2, history_loader=history
    )
    assert calls == [KEY]
