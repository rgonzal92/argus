"""The Run FSM under random command sequences (spec 6): a hypothesis state machine drives up to three Runs through
the real engine commands (start, hydrate, plan, approve, answer, the pre-pass, claims, record-page, reverify, the
sweep, waive, requeue, close, report, abort, drift, re-plan, lease expiry) on a temp file store, with a fake
PageCheck and CodeFacts and an injected lease clock, and checks after every step:

- each Run's run.transition events chain from nothing to its status, so every status change was logged;
- a fault inside a transition's write leaves the status and the ledger as they were;
- REPORTED and ABORTED never change;
- no CLOSED or REPORTED Run has an OPEN obligation;
- qa_status is set exactly on CLOSED and REPORTED VERIFY Runs and equals the 6.5 oracle at T11;
- live leases never exceed max_explorers, lease ids are never reused, no page holds two live leases.
"""

import asyncio
import contextlib
import sqlite3
import tempfile
import time
from collections.abc import Collection, Sequence
from pathlib import Path

from hypothesis import HealthCheck, event, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

import sweep_support as logs
from argus.core.enums import (
    BudgetMode,
    BugStatus,
    FixtureStatus,
    ObligationKind,
    ObligationStatus,
    PageQueueStatus,
    PrepassResult,
    QAStatus,
    RunMode,
    RunStatus,
    Severity,
)
from argus.core.models import BugObservation, Fixture, JsonValue, RunRecord
from argus.engine import decisions as policy
from argus.engine import fsm, hydrator, leases, obligations, planner, prepass, summary, sweeps, triage
from argus.engine.hydrator import HydrateError, PageRef
from argus.engine.leases import StaleLease
from argus.engine.planner import PlanError
from argus.engine.ports import BROWSER_STEP, SWEEP_RECORDED, EnvReport, PageOutcome, PageTask
from argus.engine.prepass import PrepassError
from argus.store import bugs, coverage, db, decisions, events, fixtures, grafana, run_pages, runs
from argus.store.cas import CAS
from argus.store.db import now_ms
from argus.store.pages import ensure_page
from twin_workspace import reusable_check

S, OB, K, Q = RunStatus, ObligationStatus, ObligationKind, PageQueueStatus
KEY = "DEMO-7"
ROUTES = ("/dashboard", "/items", "/members")
OWN, OTHER = "web:src/dashboard/DashboardPage.tsx", "web:src/shared/Badge.tsx"
TICKET = "Badge count\nAC1: the badge on /dashboard shows the count\nAC2: the list on /items loads"
CHANGED = TICKET + "\nAC3: the list on /members loads"
REFUSED = (policy.DecisionError, fsm.FsmError, PlanError, HydrateError, StaleLease, PrepassError)
MAX_EXPLORERS = 2
OUTCOMES = st.sampled_from(["clean", "clean", "anomaly", "error", "finding", "ac"])


class Boom(Exception):
    pass


class Facts:
    """The dashboard is the ticket's own change; a bug on /members cannot be placed."""

    def __init__(self, ids: dict[str, int]) -> None:
        self.ids = ids
        self.route = {v: k for k, v in ids.items()}

    def touched_files(self, ticket_key: str) -> set[str]:
        return {OWN}

    def impact_of_files(self, files: Collection[str]) -> Sequence[PageRef]:
        return [PageRef(page_id=self.ids[r], route=r, score=3.0 - n) for n, r in enumerate(ROUTES[:2])]

    def impact_of_pages(self, page_ids: Collection[int]) -> Sequence[PageRef]:
        return [PageRef(page_id=self.ids["/items"], route="/items", score=1.0)]

    def search_code(self, text: str, *, limit: int = 20) -> Sequence[PageRef]:
        return []

    def dark_features(self, page_id: int) -> dict[str, list[str]]:
        return {"flag": ["beta"]} if self.route[page_id] == "/dashboard" else {}

    def sweep_required(self, ticket_key: str) -> bool | None:
        return True

    def services(self, page_id: int) -> list[str]:
        return ["stats"]

    def criterion_hint(self, page_id: int, text: str) -> str:
        return ""

    def place(self, page_id: int, obs: BugObservation) -> tuple[set[str], str] | None:
        files = {"/dashboard": {OWN}, "/items": {OTHER}}.get(self.route[page_id])
        return (files, "its endpoint") if files else None


def _bug_obs(route: str) -> BugObservation:
    return BugObservation(route_pattern=route, title=f"Broken {route}", symptom="boom", severity=Severity.HIGH)


def _oracle(conn: sqlite3.Connection, run: RunRecord) -> QAStatus | None:
    """Spec 6.5, written independently of fsm.qa_status."""
    if run.mode is RunMode.EXPLORE:
        return None
    sightings = bugs.run_sightings(conn, run.run_id)
    confirmed = (BugStatus.CONFIRMED, BugStatus.FILED, BugStatus.REGRESSED)
    own = {s.bug_id for s in sightings if s.own_change and s.bug_status in confirmed}
    obligations = coverage.for_run(conn, run.run_id)
    if [o for o in obligations if o.status is OB.FAILED and o.bug_id in own]:
        return QAStatus.FAILED
    if any(o.kind is K.BACKEND_SWEEP and o.status is OB.FAILED for o in obligations):
        for sweep in events.of_type(conn, SWEEP_RECORDED, run_id=run.run_id):
            ids = sweep.payload.get("bug_ids")
            if isinstance(ids, list) and any(bug in ids for bug in own):
                return QAStatus.FAILED
    return QAStatus.PASSED if not own and all(o.status is OB.VERIFIED for o in obligations) else QAStatus.BLOCKED


class Clock:
    """Stands in for the time module in store.db: every now_ms() is 1 ms after the last, so the ledger's order and
    timestamps (which the strike and Gate rules compare) are the same in every replay of an example."""

    monotonic, sleep = staticmethod(time.monotonic), staticmethod(time.sleep)

    def __init__(self) -> None:
        self.ns = 1_700_000_000_000 * 1_000_000

    def time_ns(self) -> int:
        self.ns += 1_000_000
        return self.ns


class RunMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        setattr(db, "time", Clock())  # noqa: B010  (a module attribute; restored in teardown)
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(Path(self.tmp.name) / "argus.db")
        self.cas = CAS(Path(self.tmp.name) / "cas")
        with db.write(self.conn):
            self.ids = {r: ensure_page(self.conn, r) for r in ROUTES}
        self.facts = Facts(self.ids)
        self.clock = now_ms()
        self.runs: list[str] = []
        self.seen: dict[str, RunStatus] = {}
        self.qa: dict[str, QAStatus | None] = {}
        self.leases: list[str] = []  # every lease id ever issued
        self.build = "b1"

    def teardown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()
        setattr(db, "time", time)  # noqa: B010

    # ------------------------------------------------------------ helpers

    def _run(self, run_id: str) -> RunRecord:
        run = runs.get(self.conn, run_id)
        assert run
        return run

    def _pick(self, data: st.DataObject, *statuses: RunStatus) -> RunRecord | None:
        found = [r for r in map(self._run, self.runs) if not statuses or r.status in statuses]
        return data.draw(st.sampled_from(found)) if found else None

    def _ledger(self, run_id: str) -> tuple[object, ...]:
        return (
            self._run(run_id),
            events.for_run(self.conn, run_id),
            coverage.for_run(self.conn, run_id),
            run_pages.for_run(self.conn, run_id),
        )

    # ------------------------------------------------------------ rules

    @precondition(lambda self: len(self.runs) < 3)
    @rule(
        mode=st.sampled_from(RunMode),
        budget=st.sampled_from(BudgetMode),
        review=st.booleans(),
        signed_in=st.sampled_from([True, True, True, False]),
    )
    def start(self, mode: RunMode, budget: BudgetMode, review: bool, signed_in: bool) -> None:
        try:
            run = fsm.start(
                self.conn,
                mode=mode,
                signed_in=signed_in,
                ticket_key=KEY if mode is RunMode.VERIFY else None,
                targets=["/dashboard"] if mode is RunMode.EXPLORE else [],
                budget=budget,
                review=review,
            )
        except fsm.GuardRefused:
            assert not signed_in
            return
        self.runs.append(run.run_id)

    @precondition(lambda self: self.runs)
    @rule(data=st.data())
    def step_forward(self, data: st.DataObject) -> None:
        """A few of what `run status` says to do next on one Run, with the human's and the browser's choices
        drawn."""
        picked = self._pick(data)
        if picked is None:
            return
        for _ in range(data.draw(st.integers(1, 6))):
            self._step(self._run(picked.run_id), data)
            self.check()

    def _step(self, run: RunRecord, data: st.DataObject) -> None:
        r, s = run.run_id, run.status
        try:
            if s is S.CREATED:
                ticket = hydrator.ticket_from_paste(TICKET, KEY) if run.mode is RunMode.VERIFY else None
                hydrator.hydrate(
                    self.conn,
                    self.cas,
                    r,
                    facts=self.facts,
                    ticket=ticket,
                )
            elif s is S.HYDRATED:
                planner.plan(self.conn, self.cas, r, self.facts)
            elif s is S.AWAITING_PLAN_APPROVAL:
                self._plan_gate(run, data)
            elif s is S.PREPASS_RUNNING:
                self._prepass(run, data)
            elif s in (S.DISPATCHED, S.EXPLORING):
                self._explore(run, data)
            elif s is S.AWAITING_CLOSE_DECISION:
                self._close_gate(run, data)
            elif s is S.CLOSED:
                summary.report(self.conn, r, "human")
        except REFUSED:
            pass

    def _plan_gate(self, run: RunRecord, data: st.DataObject) -> None:
        asks = decisions.open_blocking(self.conn, run.ticket_key, run.run_id)
        if asks:
            fsm.answer(self.conn, run.run_id, asks[0].decision_id, data.draw(st.sampled_from(["yes", "no"])))
        else:
            fsm.approve(self.conn, run.run_id, "human")

    def _prepass(self, run: RunRecord, data: st.DataObject) -> None:
        env = data.draw(st.sampled_from(["ok", "ok", "ok", "down", "new build"]))
        if env == "new build":
            self.build = f"b{int(self.build[1:]) + 1}"
        report = EnvReport(build=self.build, healthy=env != "down", detail="stats is down")
        drawn = {r: data.draw(OUTCOMES) for r in ROUTES}

        async def check(task: PageTask) -> PageOutcome:
            assert not self.conn.in_transaction
            kind = drawn[task.route]
            if kind == "error":
                raise TimeoutError("no page")
            if kind == "finding":
                return PageOutcome(result=PrepassResult.ANOMALY, findings=(_bug_obs(task.route),), trace_ids=("t1",))
            ac = {"/dashboard": f"AC-{1}", "/items": f"AC-{2}"}.get(task.route, "")
            passed = {ac: "count"} if kind == "ac" and ac else {}
            return PageOutcome(result=PrepassResult(kind if kind == "anomaly" else "clean"), ac_passed=passed)

        concurrency = data.draw(st.integers(1, 3))
        asyncio.run(prepass.run(self.conn, run.run_id, report, check, facts=self.facts, concurrency=concurrency))

    def _explore(self, run: RunRecord, data: st.DataObject) -> None:
        r = run.run_id
        held = [p for p in run_pages.live_leases(self.conn, self.clock) if p.run_id == r]
        queued = run_pages.for_run(self.conn, r, status=Q.QUEUED)
        unchecked = fsm._unchecked(self.conn, run)
        choice = data.draw(st.sampled_from(["claim", "record", "reverify", "sweep", "observe"]))
        if choice == "claim" and queued:
            claim = leases.claim(self.conn, r, max_explorers=MAX_EXPLORERS, now=self.clock)
            if claim is not None:
                self.leases.append(claim.lease_id)
        elif choice == "observe" and held:
            page = data.draw(st.sampled_from(held))
            actor = f"explorer:{page.lease_id}"
            obs = _bug_obs(page.route)
            own, via = triage.own_change(self.conn, r, page.page_id, obs, self.facts)
            with db.write(self.conn):
                triage.observe(self.conn, r, obs, own_change=own, via=via, page_id=page.page_id, actor=actor)
                fsm.advance(self.conn, r)
        elif choice == "record" and held:
            page = data.draw(st.sampled_from(held))
            assert page.lease_id
            mine = obligations.by_step(self.conn, page.run_id, status=OB.OPEN).get(
                (page.page_id, page.step), []
            )  # the step's: a criterion's, or its page's
            seen = [s.bug_id for s in bugs.run_sightings(self.conn, r)]
            resolutions: dict[int, tuple[ObligationStatus, str | None, str | None]] = {}
            for o in mine:
                pick = data.draw(st.sampled_from(["verify", "fail", "leave"]))
                if pick == "verify":
                    resolutions[o.obligation_id] = (OB.VERIFIED, None, None)
                elif pick == "fail":
                    resolutions[o.obligation_id] = (OB.FAILED, seen[-1] if seen else None, None)
            outcome = data.draw(st.sampled_from(["done", "done", "blocked"]))
            checked = data.draw(st.sampled_from(["the row shows its status", ""]))
            step: dict[str, JsonValue] = {"lease_id": page.lease_id, "op": "click", "target": "Row", "value": ""}
            with db.write(self.conn):
                events.append(self.conn, r, f"explorer:{page.lease_id}", BROWSER_STEP, step, page_id=page.page_id)
            try:
                leases.record_page(
                    self.conn,
                    page.lease_id,
                    outcome=outcome,  # type: ignore[arg-type]
                    resolutions=resolutions,
                    checked=checked,
                    no_preconditions=[o.ref for o in mine if o.kind is ObligationKind.ACCEPTANCE_CRITERION],
                    now=self.clock,
                )
            except ValueError as error:
                assert "use --done --missing" in str(error)
                assert run_pages.live_lease(self.conn, page.lease_id, self.clock) == page
                leases.record_page(
                    self.conn, page.lease_id, outcome="done", resolutions={}, gap="no final check", now=self.clock
                )
        elif choice == "reverify" and unchecked:
            again = data.draw(st.sampled_from([True, False, None]))
            triage.record_reverify(self.conn, r, unchecked[0], again)
        elif choice == "sweep" and not fsm.busy(self.conn, run) and run.status is S.EXPLORING:
            if not coverage.for_run(self.conn, r, status=OB.OPEN, kind=ObligationKind.BACKEND_SWEEP):
                return
            if grafana.source(self.conn, "loki") is None and data.draw(st.booleans()):
                logs.submit(self.conn, r, None, self.facts)
                return
            plan = logs.prepare(self.conn, r, self.facts)
            lines = [data.draw(st.sampled_from([[], ["ERROR t1 failed"]])) for _ in plan.calls]
            sweeps.record(self.conn, r, lines, facts=self.facts, config=logs.CONFIG, plan_id=plan.id)

    def _close_gate(self, run: RunRecord, data: st.DataObject) -> None:
        r = run.run_id
        asks = decisions.open_blocking(self.conn, None, r)
        opened = coverage.for_run(self.conn, r, status=OB.OPEN)
        choice = data.draw(st.sampled_from(["answer", "waive", "requeue", "close"]))
        if asks and choice in ("answer", "close"):
            fsm.answer(self.conn, r, asks[0].decision_id, data.draw(st.sampled_from(["yes", "no"])))
        elif opened and choice == "waive":
            fsm.waive(self.conn, r, data.draw(st.sampled_from(opened)).obligation_id, "checked by hand", "human")
        elif choice == "requeue":
            fsm.requeue(self.conn, r)
        else:
            fsm.close(self.conn, r, "human")

    @precondition(lambda self: self.runs)
    @rule(data=st.data(), what=st.sampled_from(["abort", "fixture", "tick", "tick", "release", "drift", "fault"]))
    def perturb(self, data: st.DataObject, what: str) -> None:
        """Something other than the next step: an abort, a fixture, time passing, an explorer stopping, the ticket
        changing, or a fault inside a transition's write."""
        run = self._pick(data)
        assert run
        if what == "abort":
            with contextlib.suppress(*REFUSED):
                fsm.abort(self.conn, run.run_id, data.draw(st.sampled_from(["", "wrong build"])), "human")
        elif what == "fixture":
            live = fixtures.live(self.conn, run.run_id)
            with db.write(self.conn):
                if data.draw(st.booleans()) and live:
                    fixtures.mark(self.conn, live[0].fixture_id, FixtureStatus.TORN_DOWN)
                else:
                    fx = Fixture(run_id=run.run_id, kind="item", remote_id="42", teardown_op="x", teardown_args={})
                    fixtures.register(self.conn, fx)
        elif what == "tick":
            self.clock += data.draw(st.sampled_from([1_000, 60_000, leases.LEASE_TTL_MS]))
        elif what == "release":
            live_leases = run_pages.live_leases(self.conn, self.clock)
            if live_leases and (lease_id := data.draw(st.sampled_from(live_leases)).lease_id):
                leases.release(self.conn, lease_id, reason="SubagentStop", now=self.clock)
        elif what == "drift":
            self._drift(run, data)
        else:
            self._fault(run, data)

    def _drift(self, run: RunRecord, data: st.DataObject) -> None:
        """The ticket changes before the Run closes; at a Gate the human may re-plan."""
        if run.mode is RunMode.EXPLORE or run.status is S.CREATED:
            return
        ticket = hydrator.ticket_from_paste(CHANGED, KEY)
        hydrator.check_drift(self.conn, self.cas, run.run_id, ticket)
        if run.status in planner.GATES and data.draw(st.booleans()):
            with contextlib.suppress(*REFUSED):
                planner.replan(
                    self.conn,
                    self.cas,
                    run.run_id,
                    self.facts,
                    ticket,
                )

    def _fault(self, run: RunRecord, data: st.DataObject) -> None:
        targets = [to for (frm, to) in fsm.TRANSITIONS if frm is run.status]
        if not targets:
            return
        to = data.draw(st.sampled_from(targets))
        before = self._ledger(run.run_id)
        try:
            with db.write(self.conn):
                with contextlib.suppress(fsm.FsmError):
                    fsm.transition(self.conn, run.run_id, to, actor="human", payload={"reason": "x", "signed_in": True})
                raise Boom
        except Boom:
            pass
        assert self._ledger(run.run_id) == before

    # ------------------------------------------------------------ invariants

    @invariant()
    def check(self) -> None:
        """Run after every rule, and after every step inside step_forward (where T11 and T13 can follow each
        other)."""
        for r in self.runs:
            self._chain(r)
            self._terminal_and_qa(r)
        live = run_pages.live_leases(self.conn, self.clock)
        assert len(live) <= MAX_EXPLORERS
        held = [(p.run_id, p.page_id, p.step) for p in live]
        assert len(held) == len(set(held))
        assert len(self.leases) == len(set(self.leases))

    def _chain(self, r: str) -> None:
        """Every status change was logged: the transition events chain from nothing to the status."""
        moves = events.of_type(self.conn, fsm.TRANSITION_EVENT, run_id=r)
        frm: str | None = None
        for e in moves:
            assert e.payload["from"] == frm, (r, [m.payload for m in moves])
            frm = str(e.payload["to"])
        assert frm == self._run(r).status.value

    def _terminal_and_qa(self, r: str) -> None:
        run, prev = self._run(r), self.seen.get(r)
        if prev in fsm.TERMINAL:
            assert run.status is prev
        if run.status is S.CLOSED and prev is not S.CLOSED:
            self.qa[r] = _oracle(self.conn, run)
            event(f"closed with QA Status {self.qa[r]}")
        if run.status in (S.CLOSED, S.REPORTED):
            assert r in self.qa, f"{r} reached {run.status} without passing CLOSED"
            assert run.qa_status == self.qa[r]
            assert not coverage.for_run(self.conn, r, status=OB.OPEN)
        else:
            assert run.qa_status is None
        if prev is not run.status:
            event(f"reached {run.status.value} ({run.mode.value})")
        self.seen[r] = run.status


RunMachine.TestCase.settings = settings(
    max_examples=150,
    stateful_step_count=40,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.filter_too_much],
)
TestRunMachine = RunMachine.TestCase


def test_clean_run_must_make_progress_to_report(conn: sqlite3.Connection, tmp_path: Path) -> None:
    cas = CAS(tmp_path / "cas")
    with db.write(conn):
        facts = Facts({route: ensure_page(conn, route) for route in ROUTES})
    run = fsm.start(conn, mode=RunMode.VERIFY, signed_in=True, ticket_key=KEY, budget=BudgetMode.LEAN)
    r = run.run_id
    hydrator.hydrate(
        conn,
        cas,
        r,
        facts=facts,
        ticket=hydrator.ticket_from_paste(TICKET.replace("loads", "shows Items"), KEY),
    )
    waiting = planner.plan(conn, cas, r, facts)
    questions = fsm.open_ambiguities(conn, waiting, gate="plan", run_only=True)
    assert {q.page_id for q in questions} == {facts.ids["/dashboard"], facts.ids["/items"]}
    for q in questions:
        waiting = fsm.answer(conn, r, q.decision_id, "yes")
    assert waiting.status is S.PREPASS_RUNNING
    prepass.apply_env(conn, r, EnvReport(build="a", healthy=True))
    results = {f"AC-{i}": text for i, text in enumerate(("count", "Items"), 1)}
    for ac in coverage.for_run(conn, r, kind=K.ACCEPTANCE_CRITERION):
        assert ac.page_id
        reusable_check(conn, r, ac.page_id, facts.route[ac.page_id], ac.ref, ac.text, results[ac.ref])

    async def clean(task: PageTask) -> PageOutcome:
        return PageOutcome(result=PrepassResult.CLEAN, ac_passed=results)

    asyncio.run(prepass.run(conn, r, EnvReport(build="a", healthy=True), clean, facts=facts))
    logs.trace(conn, r)
    logs.submit(conn, r, [[]])
    reported, _ = summary.report(conn, r, "human")
    assert (reported.status, reported.qa_status) == (S.REPORTED, QAStatus.PASSED)
