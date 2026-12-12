"""engine/prepass.py: the env check (T7, a Build change), the resumable page list, recording one page's outcome,
T6 with the dispatch policy, and the async run that checks pages outside any write (spec 6.2, 6.7)."""

import asyncio
import sqlite3
from collections.abc import Collection, Sequence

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
from argus.engine import fsm, prepass, unverified
from argus.engine.ports import ENV_WARNING, NET_TRACE, EnvReport, Hit, PageOutcome, PageTask, ac_macro_name
from argus.store import bugs, coverage, db, decisions, events, navigation, run_pages, runs
from argus.store.pages import ensure_page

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

    def services(self, page_id: int) -> list[str]:
        return ["stats"]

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
        run = runs.create(
            conn, mode=RunMode.VERIFY, persona="admin", ticket_key=KEY, budget=budget, review=review, ts_ms=1
        )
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


def test_an_unknown_build_is_a_warning_and_the_prepass_goes_on(conn: sqlite3.Connection) -> None:
    """A work PC: /version was a 404 page signed in, and every Run held on it."""
    run_id, _ = _run(conn, {"/dashboard": 1.0})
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


@pytest.mark.asyncio
async def test_a_version_404_or_302_no_longer_holds_the_run(conn: sqlite3.Connection) -> None:
    """The user's loop: env check failed on build unknown, they answered yes and approved, it held again. Now the
    Run goes on with build unknown."""
    run_id, _ = _run(conn, {"/a": 1.0})

    async def check(task: PageTask) -> PageOutcome:
        return CLEAN

    for why in ("HTTP 404", "HTTP 302 to https://app.staging.example.com/home"):
        warning = f"build unknown (https://app.staging.example.com/version: {why}): build tracking is off"
        run = await prepass.run(conn, run_id, EnvReport(build=None, healthy=True, warning=warning), check, facts=FACTS)
        assert run.status is S.DISPATCHED and run.build is None, why
        with db.write(conn):  # back to the pre-pass for the second answer
            conn.execute("UPDATE runs SET status = 'PREPASS_RUNNING' WHERE run_id = ?", (run_id,))
            conn.execute("UPDATE run_pages SET prepass = NULL WHERE run_id = ?", (run_id,))
    assert "T7" not in _log(conn, run_id)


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
    assert _log(conn, run_id).count("T7") == 2


def test_a_yes_does_not_cover_another_failure(conn: sqlite3.Connection) -> None:
    run_id, _ = _run(conn, {"/dashboard": 1.0})
    down = EnvReport(build="a", healthy=False, detail="health: HTTP 500")
    assert not prepass.apply_env(conn, run_id, down)
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    fsm.answer(conn, run_id, asked.decision_id, "yes")
    assert not prepass.apply_env(conn, run_id, msgspec.structs.replace(down, detail="health: HTTP 503"))


def test_without_review_the_first_build_change_starts_over_by_itself_and_the_second_holds(
    conn: sqlite3.Connection,
) -> None:
    run_id, ids = _run(conn, {"/dashboard": 2.0, "/items": 1.0}, build="a")
    _record(conn, run_id, ids["/dashboard"])
    assert prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=True))  # nobody is asked
    run = _get(conn, run_id)
    assert (run.status, run.build) == (S.PREPASS_RUNNING, "b") and not decisions.open_blocking(conn, KEY, run_id)
    assert [p.prepass for p in run_pages.for_run(conn, run_id)] == [None, None]
    assert set(_obligations(conn, run_id).values()) == {OB.OPEN}
    assert not prepass.apply_env(conn, run_id, EnvReport(build="c", healthy=True))  # once per Run
    (asked,) = decisions.open_blocking(conn, None, run_id)
    assert _get(conn, run_id).status is S.AWAITING_PLAN_APPROVAL and "from b to c" in asked.question
    assert fsm.next_step(conn, run_id) == f"argus run plan {run_id} --answer {asked.decision_id} <answer>"


def test_with_review_a_build_change_waits_then_continuing_discards_the_prepass(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 2.0, "/items": 1.0}, build="a", review=True)
    _record(conn, run_id, ids["/dashboard"])
    assert _obligations(conn, run_id)[(K.IMPACTED_PAGE, "/dashboard")] is OB.VERIFIED
    b = EnvReport(build="b", healthy=True)
    assert not prepass.apply_env(conn, run_id, b)
    assert (_get(conn, run_id).status, _get(conn, run_id).build) == (S.AWAITING_PLAN_APPROVAL, "a")
    assert [p.prepass for p in run_pages.for_run(conn, run_id)] == [PrepassResult.CLEAN, None]  # kept until a yes
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    assert (asked.run_id, asked.gate) == (run_id, "plan") and "from a to b" in asked.question
    assert asked.question == (
        "The Build changed from a to b since the Run was planned. Answer `yes` to re-check every page on b"
        f" and reopen what the old Build decided, or run `argus run close --abort {run_id} <reason>`."
    )
    fsm.answer(conn, run_id, asked.decision_id, "yes, continue on b")
    fsm.approve(conn, run_id, "human")  # --review holds the Gate after the answer too
    assert prepass.apply_env(conn, run_id, b)
    run = _get(conn, run_id)
    assert (run.status, run.build) == (S.PREPASS_RUNNING, "b")
    assert [p.prepass for p in run_pages.for_run(conn, run_id)] == [None, None]
    assert set(_obligations(conn, run_id).values()) == {OB.OPEN}
    (changed,) = events.of_type(conn, prepass.BUILD_CHANGED, run_id=run_id)
    assert changed.payload == {"from": "a", "to": "b", "continued": True}
    assert [t.page_id for t in prepass.pending(conn, run_id)] == [ids["/dashboard"], ids["/items"]]


def test_a_declined_build_change_changes_nothing(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 1.0}, build="a", review=True)
    _record(conn, run_id, ids["/dashboard"])
    b = EnvReport(build="b", healthy=True)
    prepass.apply_env(conn, run_id, b)
    (asked,) = decisions.open_blocking(conn, KEY, run_id)
    fsm.answer(conn, run_id, asked.decision_id, "no")
    fsm.approve(conn, run_id, "human")
    assert fsm.next_step(conn, run_id) == f"argus run close --abort {run_id} <reason>"  # not a pre-pass it refuses
    before = _log(conn, run_id)
    with pytest.raises(prepass.PrepassError, match="abort"):
        prepass.apply_env(conn, run_id, b)
    assert (_get(conn, run_id).build, _log(conn, run_id)) == ("a", before)
    assert run_pages.for_run(conn, run_id)[0].prepass is PrepassResult.CLEAN


def test_a_build_change_after_the_prepass_is_logged_and_keeps_the_run_from_passing(
    conn: sqlite3.Connection,
) -> None:
    """Its results come from two Builds: the Run goes on, nobody is asked, and it cannot end PASSED."""
    run_id, _ = _run(conn, {"/dashboard": 1.0}, status=S.EXPLORING, build="a")
    assert not prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=True))
    assert not prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=True))  # seen again: one row
    assert (_get(conn, run_id).status, _get(conn, run_id).build) == (S.EXPLORING, "a")
    changed = events.of_type(conn, prepass.BUILD_CHANGED, run_id=run_id)
    assert changed[0].payload == {"from": "a", "to": "b", "continued": False}
    assert decisions.open_blocking(conn, KEY, run_id) == []
    (moved,) = coverage.for_run(conn, run_id, kind=K.DRIFT)
    assert (moved.status, moved.waiver_reason) == (OB.UNVERIFIED, unverified.build_moved("a", "b"))


def test_starting_over_on_the_new_build_takes_back_the_row_that_said_two_builds(conn: sqlite3.Connection) -> None:
    """Every result is taken again on one Build, so none of them is mixed; the ticket's own drift row stays."""
    run_id, _ = _run(conn, {"/dashboard": 1.0}, status=S.EXPLORING, build="a")
    assert not prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=True))  # as close reads it
    assert [o.ref for o in coverage.for_run(conn, run_id, kind=K.DRIFT)] == ["build b"]
    with db.write(conn):  # the ticket changed too, and the Run is back in its pre-pass
        coverage.add(conn, run_id, K.DRIFT, "ticket", "the ticket is as planned")
        conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (S.PREPASS_RUNNING.value, run_id))
    assert prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=True))
    assert _get(conn, run_id).build == "b"
    assert [(o.ref, o.status) for o in coverage.for_run(conn, run_id, kind=K.DRIFT)] == [("ticket", OB.OPEN)]


def test_a_build_change_reopens_an_unsettled_criterion_with_its_hint(conn: sqlite3.Connection) -> None:
    """The ticket is as unsettled on the new Build: the hint must cap what the next explorer records too."""
    run_id, ids = _run(conn, {"/dashboard": 1.0}, build="a")
    hint = f"{unverified.NOT_SETTLED}{unverified.HINTED}Limit: max 200 (V)"
    with db.write(conn):
        other = coverage.add(conn, run_id, K.ACCEPTANCE_CRITERION, AC2, "it saves", page_id=ids["/dashboard"])
        coverage.resolve(conn, other, OB.UNVERIFIED, ResolvedBy.EXPLORER, waiver_reason="no matching item")
        (ac1,) = [o for o in coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION) if o.ref == AC1]
        coverage.note(conn, ac1.obligation_id, hint)  # as the plan left it
        said = unverified.recorded(hint, OB.VERIFIED.value)  # as its explorer's record was capped
        coverage.resolve(conn, ac1.obligation_id, OB.UNVERIFIED, ResolvedBy.EXPLORER, waiver_reason=said)
    assert prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=True))
    found = {
        o.ref: (o.status, o.hint, o.waiver_reason) for o in coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION)
    }
    assert found == {AC1: (OB.OPEN, hint, None), AC2: (OB.OPEN, None, None)}  # what the old Build showed is gone


def test_a_build_change_reopens_what_the_close_gate_settled(conn: sqlite3.Connection) -> None:
    """The Gate settled them because nobody explored them on the old Build: the new Build is explored afresh."""
    run_id, ids = _run(conn, {"/dashboard": 1.0}, status=S.AWAITING_CLOSE_DECISION, build="a")
    with db.write(conn):
        fsm.advance(conn, run_id)  # the close Gate: the sweep is still owed, so the Run waits there
    on_page = {o.ref: (o.status, o.waiver_reason) for o in coverage.for_run(conn, run_id) if o.page_id}
    assert on_page == dict.fromkeys(("/dashboard", AC1), (OB.UNVERIFIED, unverified.NOT_RESOLVED))
    with db.write(conn):  # re-planned from the Gate and approved: the Run is back in its pre-pass
        conn.execute("UPDATE runs SET status = ? WHERE run_id = ?", (S.PREPASS_RUNNING.value, run_id))
    assert prepass.apply_env(conn, run_id, EnvReport(build="b", healthy=True))
    assert {o.ref: o.status for o in coverage.for_run(conn, run_id) if o.page_id} == {
        "/dashboard": OB.OPEN,
        AC1: OB.OPEN,
    }
    assert [t.page_id for t in prepass.pending(conn, run_id)] == [ids["/dashboard"]]


# ---------------------------------------------------------------- pending


def test_pending_lists_unchecked_pages_by_priority_with_their_macros(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/items": 1.0, "/dashboard": 3.0, "/members": 2.0}, build="a")
    step = MacroStep(op=MacroOp.GOTO, target="/items")
    with db.write(conn):
        navigation.save_macro(conn, NavMacro(name="to-items", target_page_id=ids["/items"], steps=(step,)))
        for ac in (AC1, AC2):  # the second has a macro but no obligation in this Run
            name = ac_macro_name(KEY, ac, AC1_TEXT)
            navigation.save_macro(conn, NavMacro(name=name, target_page_id=ids["/items"], steps=(step,)))
    _record(conn, run_id, ids["/members"])
    tasks = prepass.pending(conn, run_id)
    assert [t.route for t in tasks] == ["/dashboard", "/items"]
    dash, items = tasks
    assert dash == PageTask(run_id=run_id, page_id=ids["/dashboard"], route="/dashboard", build="a", persona="admin")
    assert (items.macro, items.ac_macros) == ("to-items", (ac_macro_name(KEY, AC1, AC1_TEXT),))  # it is on /items


def test_pending_offers_no_macro_recorded_for_a_criterion_since_rewritten(conn: sqlite3.Connection) -> None:
    """AC ids are positional: a macro recorded for a criterion's old text must not verify its new text."""
    run_id, ids = _run(conn, {"/items": 1.0}, build="a")
    step = MacroStep(op=MacroOp.GOTO, target="/items")
    old = ac_macro_name(KEY, AC1, "the badge shows a count")
    with db.write(conn):
        navigation.save_macro(conn, NavMacro(name=old, target_page_id=ids["/items"], steps=(step,)))
    (items,) = prepass.pending(conn, run_id)
    assert items.ac_macros == ()


# ---------------------------------------------------------------- record


def test_a_clean_page_verifies_its_page_and_passed_criteria(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 1.0}, build="a")
    outcome = PageOutcome(result=PrepassResult.CLEAN, ac_passed=(AC1,), trace_ids=(TRACE, TRACE), evidence_cas=("c1",))
    assert _record(conn, run_id, ids["/dashboard"], outcome)
    assert run_pages.for_run(conn, run_id)[0].prepass is PrepassResult.CLEAN
    obligations = {o.ref: o for o in coverage.for_run(conn, run_id)}
    assert (obligations["/dashboard"].status, obligations["/dashboard"].resolved_by) == (
        OB.VERIFIED,
        ResolvedBy.PREPASS,
    )
    assert (obligations[AC1].status, obligations[AC1].evidence_cas) == (OB.VERIFIED, "c1")
    assert obligations["backend"].status is OB.OPEN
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
    hint = f"{unverified.NOT_SETTLED}{unverified.HINTED}Limit: max 200 (V)"
    with db.write(conn):
        (ac1,) = coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION)
        coverage.note(conn, ac1.obligation_id, hint)  # as the plan left it
    outcome = PageOutcome(result=PrepassResult.CLEAN, ac_passed=(AC1,), evidence_cas=("c1",))
    assert _record(conn, run_id, ids["/dashboard"], outcome)
    (ac1,) = coverage.for_run(conn, run_id, kind=K.ACCEPTANCE_CRITERION)
    assert (ac1.status, ac1.resolved_by, ac1.evidence_cas) == (OB.UNVERIFIED, ResolvedBy.PREPASS, "c1")
    assert ac1.waiver_reason == unverified.recorded(hint, OB.VERIFIED.value)


def test_finish_dispatches_and_advances_in_one_write(conn: sqlite3.Connection) -> None:
    run_id, ids = _run(conn, {"/dashboard": 2.0, "/items": 1.0}, build="a")
    with pytest.raises(fsm.GuardRefused, match="T6"):
        prepass.finish(conn, run_id)
    step = MacroStep(op=MacroOp.GOTO, target="/dashboard")
    with db.write(conn):  # cached navigation, so a clean page with no open criterion is cleared
        navigation.save_macro(conn, NavMacro(name="to-dash", target_page_id=ids["/dashboard"], steps=(step,)))
    _record(conn, run_id, ids["/dashboard"], PageOutcome(result=PrepassResult.CLEAN, ac_passed=(AC1,)))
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
    assert (asked.run_id, asked.gate) == (run_id, "plan") and "'admin'" in asked.question
    assert not asked.question.startswith("[") and "sign-in 1" not in asked.question
    assert "`argus auth login admin`" in asked.question and "answer yes" in asked.question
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
