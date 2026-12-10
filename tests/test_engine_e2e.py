"""A VERIFY Run end to end on the synthetic twin, through the real engine, code map and integrations: temp git
copies of the twin's sources with a commit naming the ticket that touches the dashboard, `map sync`, the fake
`acli` serving the ticket, and the adapters a surface would wire (CodeFacts over codemap.impact, ReadTicket =
jira.view, PageCheck over a Lease with monitors, audits.layout and macros.replay, EnvReport from /version).

The Run goes CREATED -> ... -> CLOSED with QA Status FAILED (the dashboard's NaN badge is the ticket's own bug,
confirmed on its second strike), then to REPORTED with the verification comment staged. A second case deploys
build b in the middle of the pre-pass: the plan Gate waits until a human says to continue. A variant with a fake
PageCheck and no browser always runs; the browser cases skip without Chrome or Edge, like twin_browser, and fail
under ARGUS_REQUIRE_BROWSER=1."""

import asyncio
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import urllib.request
from collections.abc import Awaitable, Callable, Collection, Iterator, Sequence
from pathlib import Path

import pytest
from playwright.async_api import StorageState

from argus.codemap import impact, sync
from argus.codemap.impact import ImpactHit
from argus.core.config import RepoConfig, WorkspaceConfig, parse_config
from argus.core.enums import (
    BudgetMode,
    BugStatus,
    MacroOp,
    ObligationStatus,
    PrepassResult,
    QAStatus,
    RunMode,
    RunStatus,
    Severity,
    SignalKind,
)
from argus.core.models import BugObservation, MonitorHit, RunRecord
from argus.engine import fsm, hydrator, leases, planner, prepass, triage
from argus.engine.ports import BROWSER_STEP, NET_TRACE, EnvReport, PageCheck, PageOutcome, PageTask
from argus.integrations import audits, jira, macros, monitors
from argus.integrations.browser_pool import Pool
from argus.store import bugs, coverage, db, decisions, events, navigation, run_pages, runs
from argus.store.cas import CAS
from conftest import ROOT
from synthetic_twin.app.server import Twin
from synthetic_twin.grafana_stub import query_loki
from twin_browser import *  # noqa: F403
from twin_browser import BROWSER, TWIN_DIR, app_url, members_frame

KEY = "DEMO-7"
FAKE_BIN = ROOT / "tests" / "synthetic_twin" / "bin"
DASHBOARD = "src/dashboard/DashboardPage.tsx"
SERVICE_LABEL = "service_name"
TICKET = {
    "key": KEY,
    "fields": {
        "summary": "Show the overdue count on the dashboard",
        "description": "AC1: the overdue badge on /dashboard shows a number\n"
        "AC2: the catalog on /catalog lists the items",
    },
}
NAN = BugObservation(
    route_pattern="/dashboard",
    title="Overdue badge shows NaN",
    symptom="The overdue badge on the dashboard renders NaN",
    severity=Severity.HIGH,
)
Look = Callable[[str], Awaitable[bool]]  # an explorer's look at a route: True when the badge shows NaN


# ---------------------------------------------------------------- the code map over git copies of the twin


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


def _commit(root: Path, message: str) -> None:
    _git(root, "add", "-A")
    _git(root, "-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", message)


class Mapped:
    def __init__(self, store: Path, base: Path, repos: Sequence[RepoConfig]) -> None:
        self.store, self.base, self.repos = store, base, repos


@pytest.fixture(scope="module")
def mapped(tmp_path_factory: pytest.TempPathFactory) -> Mapped:
    """The twin's sources copied into one git repo per source repo, with a commit naming the ticket that touches
    the dashboard page, synced into a template store."""
    cfg: WorkspaceConfig = parse_config((TWIN_DIR / "config.toml").read_text(encoding="utf-8"))
    base = tmp_path_factory.mktemp("twin-src")
    shutil.copytree(TWIN_DIR / "src", base / "src")
    for repo in cfg.source_repos:
        _git(base / repo.root, "init", "-q")
        _commit(base / repo.root, "init")
    web = base / next(r.root for r in cfg.source_repos if r.id == "web")
    with (web / DASHBOARD).open("a", encoding="utf-8") as f:
        f.write("// the overdue count comes from the stats call\n")
    _commit(web, f"{KEY} show the overdue count")
    store = base / "template.db"
    conn = db.connect(store)
    sync.sync(conn, cfg.source_repos, base, cfg.codemap.names)
    conn.close()
    return Mapped(store, base, cfg.source_repos)


@pytest.fixture
def store(mapped: Mapped, tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, CAS]]:
    shutil.copy(mapped.store, tmp_path / "store.db")
    conn = db.connect(tmp_path / "store.db")
    yield conn, CAS(tmp_path / "cas")
    conn.close()


@pytest.fixture
def acli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake acli on PATH, serving the ticket."""
    issues = tmp_path / "acli" / "issues"
    issues.mkdir(parents=True)
    (issues / f"{KEY}.json").write_text(json.dumps(TICKET), encoding="utf-8")
    monkeypatch.setenv("ACLI_FAKE_DIR", str(issues.parent))
    monkeypatch.setenv("PATH", f"{FAKE_BIN}{os.pathsep}{os.environ['PATH']}")


class MapFacts:
    """CodeFacts over codemap.impact and git, the way the surface wires it. It opens no write, and the engine asks
    it before opening its own."""

    def __init__(self, conn: sqlite3.Connection, mapped: Mapped) -> None:
        self.conn, self.mapped = conn, mapped

    def touched_files(self, ticket_key: str) -> set[str]:
        return {
            f"{r.id}:{rel}"
            for r in self.mapped.repos
            for rel in impact.files_for_ticket(self.mapped.base / r.root, ticket_key)
        }

    def impact_of_files(self, files: Collection[str]) -> Sequence[ImpactHit]:
        by_repo: dict[str, set[str]] = {}
        for key in files:
            repo, _, rel = key.partition(":")
            by_repo.setdefault(repo, set()).add(rel)
        seeds = [n for repo, rels in by_repo.items() for n in impact.seeds_for_files(self.conn, repo, rels)]
        return impact.impact(self.conn, seeds)

    def impact_of_pages(self, page_ids: Collection[int]) -> Sequence[ImpactHit]:
        return impact.impact(self.conn, [d[0] for p in page_ids for d in impact.dependencies(self.conn, p)])

    def dark_features(self, page_id: int) -> dict[str, list[str]]:
        return impact.dark_features(self.conn, page_id)

    def services(self, page_id: int) -> list[str]:
        return impact.services(self.conn, page_id)

    def place(self, page_id: int, obs: BugObservation) -> set[str] | None:
        """The components the page is built from; None when the map knows none."""
        found = {f"{d[1]}:{d[2]}" for d in impact.dependencies(self.conn, page_id) if d[3] == "component"}
        return found or None


# ---------------------------------------------------------------- the Run, as a surface and an explorer drive it


def _run(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    run = runs.get(conn, run_id)
    assert run
    return run


def _plan(conn: sqlite3.Connection, cas: CAS, facts: MapFacts) -> str:
    """run start, plan hydrate (the ticket read through acli), run plan. The plan Gate has nothing to decide."""
    run = fsm.start(
        conn, mode=RunMode.VERIFY, persona="admin", signed_in=True, ticket_key=KEY, budget=BudgetMode.STANDARD
    )
    ticket = hydrator.ticket_from_json(jira.view(KEY))
    hydrator.hydrate(conn, cas, run.run_id, facts=facts, ticket=ticket, personas=["admin", "readonly"])
    assert planner.plan(conn, cas, run.run_id, facts).status is RunStatus.PREPASS_RUNNING
    return run.run_id


async def _explore(conn: sqlite3.Connection, run_id: str, facts: MapFacts, look: Look) -> list[str]:
    """Claim every queued page and record it: an explorer that finds the NaN badge observes a bug and fails the
    page's obligations with it, else verifies them. Returns the briefs."""
    briefs = []
    while (claim := leases.claim(conn, run_id, service_label=SERVICE_LABEL)) is not None:
        briefs.append(claim.brief)
        actor = f"explorer:{claim.lease_id}"
        step = {"lease_id": claim.lease_id, "op": MacroOp.GOTO.value, "target": claim.route, "value": ""}
        broken = await look(claim.route)
        own = triage.own_change(conn, run_id, claim.page_id, NAN, facts) if broken else None
        with db.write(conn):
            events.append(conn, run_id, actor, BROWSER_STEP, dict(step), page_id=claim.page_id)
            bug = (
                triage.observe(conn, run_id, NAN, own_change=own, page_id=claim.page_id, actor=actor)
                if broken
                else None
            )
        mine = [o for o in coverage.for_run(conn, run_id, status=ObligationStatus.OPEN) if o.page_id == claim.page_id]
        verdict = (ObligationStatus.FAILED, bug, None) if bug else (ObligationStatus.VERIFIED, None, None)
        leases.record_page(conn, claim.lease_id, outcome="done", resolutions={o.obligation_id: verdict for o in mine})
    return briefs


async def _close(
    conn: sqlite3.Connection, run_id: str, facts: MapFacts, look: Look, logs: list[dict[str, object]]
) -> None:
    """bug reverify for each suspected bug (its steps replayed by `look`), then the pre-close sweep over `logs`."""
    for bug_id in dict.fromkeys(
        s.bug_id for s in bugs.run_sightings(conn, run_id) if s.bug_status is BugStatus.SUSPECTED
    ):
        steps = triage.steps_for(conn, run_id, bug_id)
        again = await look(str(steps[0]["target"])) if steps else None
        with db.write(conn):
            triage.record_reverify(conn, run_id, bug_id, again)
            fsm.advance(conn, run_id)
    services = sorted({s for p in run_pages.for_run(conn, run_id) for s in facts.services(p.page_id)})
    plans = triage.sweep_plan(conn, run_id, services, SERVICE_LABEL)
    results = [query_loki(logs, q.logql, q.start_ms, q.end_ms, q.limit) for q in plans]
    found = triage.sweep_findings(conn, run_id, results, facts=facts)
    with db.write(conn):
        triage.record_sweep(conn, run_id, results, findings=found)
        fsm.advance(conn, run_id)


def _assert_closed_failed_and_reported(conn: sqlite3.Connection, run_id: str, briefs: list[str]) -> None:
    run = _run(conn, run_id)
    assert (run.status, run.qa_status) == (RunStatus.CLOSED, QAStatus.FAILED), fsm.next_step(conn, run_id)
    moves = [e.payload["transition"] for e in events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id)]
    assert moves == ["T1", "T2", "T3", "T4", "T5", "T6", "T8", "T10", "T11"]
    assert [e.payload["gate"] for e in events.of_type(conn, fsm.AUTO_PASS_EVENT, run_id=run_id)] == ["plan", "close"]
    (sighting, again) = bugs.run_sightings(conn, run_id)
    assert (sighting.bug_status, sighting.own_change, again.strike) == (BugStatus.CONFIRMED, True, 2)
    assert [e.payload["reproduced"] for e in events.of_type(conn, triage.BUG_REVERIFIED, run_id=run_id)] == [True]
    assert [e.payload["outcome"] for e in events.of_type(conn, triage.SWEEP_RECORDED, run_id=run_id)] == ["VERIFIED"]
    by_ref = {o.ref: o for o in coverage.for_run(conn, run_id)}
    assert (by_ref[f"AC-{1}"].status, by_ref[f"AC-{1}"].bug_id) == (ObligationStatus.FAILED, sighting.bug_id)
    assert by_ref[f"AC-{2}"].status is ObligationStatus.VERIFIED
    assert by_ref["/dashboard"].status is ObligationStatus.FAILED
    traces = events.of_type(conn, NET_TRACE, run_id=run_id)
    assert traces and all(e.payload["service"] == "toolshed-gateway" for e in traces)
    dash = next(b for b in briefs if "page /dashboard" in b)
    assert "query_loki_logs" in dash and "Overdue badge" not in dash  # the bug was not known yet at the claim

    reported, draft = fsm.report(conn, run_id, "human")
    assert reported.status is RunStatus.REPORTED and draft is not None
    body = str(draft.payload["body"])
    assert body.startswith("QA Status: FAILED (build a") and "Overdue badge shows NaN [this change]" in body


# ---------------------------------------------------------------- without a browser


def test_a_verify_run_end_to_end_with_a_fake_page_check(
    store: tuple[sqlite3.Connection, CAS], mapped: Mapped, acli: None
) -> None:
    conn, cas = store
    facts = MapFacts(conn, mapped)
    run_id = _plan(conn, cas, facts)
    seen: list[str] = []

    async def check(task: PageTask) -> PageOutcome:
        assert not conn.in_transaction and task.build == "a"
        seen.append(task.route)
        if task.route != "/dashboard":
            return PageOutcome(result=PrepassResult.CLEAN, trace_ids=(f"{len(seen):032x}",))
        hit = MonitorHit(kind=SignalKind.BAD_TEXT, sig_key="NaN #overdue", message="NaN", url=task.route, ts_ms=1)
        return PageOutcome(result=PrepassResult.ANOMALY, hits=(hit,), trace_ids=(f"{0xD0:032x}",))

    async def look(route: str) -> bool:
        return route == "/dashboard"

    async def drive() -> list[str]:
        run = await prepass.run(conn, run_id, EnvReport(build="a", healthy=True), check, facts=facts)
        assert run.status is RunStatus.DISPATCHED
        briefs = await _explore(conn, run_id, facts, look)
        await _close(conn, run_id, facts, look, [])
        return briefs

    briefs = asyncio.run(drive())
    assert sorted(seen) == ["/catalog", "/dashboard"]
    _assert_closed_failed_and_reported(conn, run_id, briefs)


# ---------------------------------------------------------------- in the browser


def _env(twin: Twin) -> EnvReport:
    """`env check`: the deployed Build from /version and the health endpoint."""
    with urllib.request.urlopen(app_url(twin, "/version"), timeout=5) as r:
        build = json.loads(r.read())["build"]
    with urllib.request.urlopen(app_url(twin, "/health"), timeout=5) as r:
        healthy = json.loads(r.read()).get("ok") is True
    return EnvReport(build=build, healthy=healthy)


def _browser_check(
    pool: Pool, states: dict[str, StorageState], twin: Twin, conn: sqlite3.Connection, cas: CAS
) -> PageCheck:
    """The pre-pass check of one page: reach it (its macro, or its route), replay the criteria's macros, scan it
    and audit its layout with the monitors attached, and report the hits and the trace ids the page sent."""

    async def check(task: PageTask) -> PageOutcome:
        assert not conn.in_transaction
        lease = await pool.lease(f"prepass-{secrets.token_hex(4)}", states[task.persona], persona=task.persona)
        try:
            mon = monitors.attach(lease, conn, cas, run_id=task.run_id, build=task.build)
            page = await lease.page()
            macro = navigation.macro_by_name(conn, task.macro) if task.macro else None
            if macro is not None:
                await macros.replay(
                    conn, lease, macro, base_url=app_url(twin, ""), build=task.build, run_id=task.run_id
                )
            else:
                await page.goto(app_url(twin, re.sub(r":\w+", "1", task.route)))
            await lease.network.idle(quiet_ms=300, timeout_ms=10_000)
            passed = []
            for name in task.ac_macros:
                found = navigation.macro_by_name(conn, name)
                if (
                    found
                    and (await macros.replay(conn, lease, found, base_url=app_url(twin, ""), run_id=task.run_id)).ok
                ):
                    passed.append(name.rsplit(":", 1)[-1])
            await mon.scan(page)
            await mon.report(page, await audits.layout(page))
            await mon.settle()
            hits = tuple(mon.drain())
            traces = tuple(dict.fromkeys(c.trace_id for c in lease.network.calls if c.trace_id))
            evidence = tuple(dict.fromkeys(c for h in hits for c in h.evidence_cas))
            result = PrepassResult.ANOMALY if hits else PrepassResult.CLEAN
            return PageOutcome(
                result=result, hits=hits, ac_passed=tuple(passed), trace_ids=traces, evidence_cas=evidence
            )
        finally:
            await pool.release(lease.lease_id)

    return check


def _browser_look(pool: Pool, states: dict[str, StorageState], twin: Twin) -> Look:
    """An explorer's look in a fresh context: open the route and read the overdue badge once the stats load."""

    async def look(route: str) -> bool:
        lease = await pool.lease(f"look-{secrets.token_hex(4)}", states["admin"], persona="admin")
        try:
            page = await lease.page()
            await page.goto(app_url(twin, route))
            await lease.network.idle(quiet_ms=300, timeout_ms=10_000)
            badge = members_frame(page).locator("#overdue")
            return await badge.count() == 1 and (await badge.inner_text()) == "NaN"
        finally:
            await pool.release(lease.lease_id)

    return look


@BROWSER
async def test_a_verify_run_end_to_end_in_the_browser(
    store: tuple[sqlite3.Connection, CAS],
    mapped: Mapped,
    acli: None,
    pool: Pool,
    personas: dict[str, StorageState],
    twin: Twin,
) -> None:
    conn, cas = store
    facts = MapFacts(conn, mapped)
    run_id = _plan(conn, cas, facts)
    check, look = _browser_check(pool, personas, twin, conn, cas), _browser_look(pool, personas, twin)

    run = await prepass.run(conn, run_id, _env(twin), check, facts=facts, concurrency=2)
    assert (run.status, run.build) == (RunStatus.DISPATCHED, "a")
    results = {p.route: p.prepass for p in run_pages.for_run(conn, run_id)}
    assert results["/dashboard"] is PrepassResult.ANOMALY  # the NaN badge, the hydration warning, the overflow
    briefs = await _explore(conn, run_id, facts, look)
    await _close(conn, run_id, facts, look, twin.logs)
    _assert_closed_failed_and_reported(conn, run_id, briefs)


@BROWSER
async def test_a_build_deployed_during_the_prepass_holds_the_plan_gate(
    store: tuple[sqlite3.Connection, CAS],
    mapped: Mapped,
    acli: None,
    pool: Pool,
    personas: dict[str, StorageState],
    twin: Twin,
) -> None:
    conn, cas = store
    facts = MapFacts(conn, mapped)
    run_id = _plan(conn, cas, facts)
    check = _browser_check(pool, personas, twin, conn, cas)
    assert prepass.apply_env(conn, run_id, _env(twin))  # the pre-pass starts on build a and is interrupted
    first, *rest = prepass.pending(conn, run_id)
    assert prepass.record(conn, run_id, first.page_id, await check(first), facts=facts)
    assert rest, "the interrupted pre-pass left pages to check"

    twin.build = "b"
    try:
        run = await prepass.run(conn, run_id, _env(twin), check, facts=facts)
        assert (run.status, run.build) == (RunStatus.AWAITING_PLAN_APPROVAL, "a")
        reasons = fsm.plan_gate(conn, run)
        assert len(reasons) == 1 and "from a to b" in reasons[0]
        assert "--answer" in fsm.next_step(conn, run_id)
        (asked,) = decisions.open_blocking(conn, KEY, run_id)

        assert fsm.answer(conn, run_id, asked.decision_id, "yes").status is RunStatus.PREPASS_RUNNING
        run = await prepass.run(conn, run_id, _env(twin), check, facts=facts)
    finally:
        twin.build = "a"
    assert (run.status, run.build) == (RunStatus.DISPATCHED, "b")
    (changed,) = events.of_type(conn, prepass.BUILD_CHANGED, run_id=run_id)
    assert changed.payload == {"from": "a", "to": "b", "continued": True}
    checked = [e.page_id or 0 for e in events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id)]
    assert checked[0] == first.page_id and sorted(checked[1:]) == sorted(
        p.page_id for p in run_pages.for_run(conn, run_id)
    )
    moves = [e.payload["transition"] for e in events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id)]
    assert moves[-3:] == ["T7", "T5", "T6"]
