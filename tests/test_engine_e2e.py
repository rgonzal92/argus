"""A VERIFY Run end to end on the synthetic twin, through the real engine, code map and integrations: temp git
copies of the twin's sources with a commit naming the ticket that touches the zone reports page, `map sync`, the fake
`acli` serving the ticket, and the adapters a surface would wire (CodeFacts over codemap.impact, ReadTicket =
jira.view, PageCheck = surface.browser.page_check, EnvReport from /version).

The Run goes CREATED -> ... -> CLOSED with QA Status FAILED (the zone reports' NaN drift badge is the ticket's own bug,
confirmed on its second strike), then to REPORTED with the verification comment staged. A second case deploys
build b in the middle of the pre-pass: the plan Gate waits until a human says to continue. A variant with a fake
PageCheck and no browser always runs; the browser cases skip without Chrome or Edge, like twin_browser, and fail
under ARGUS_REQUIRE_BROWSER=1."""

import asyncio
import json
import secrets
import shutil
import sqlite3
import urllib.request
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import pytest
from playwright.async_api import StorageState

import twin_workspace as tw
from argus.codemap.impact import MapFacts
from argus.core.config import AppConfig, GrafanaConfig, WorkspaceConfig
from argus.core.enums import (
    BudgetMode,
    BugStatus,
    MacroOp,
    ObligationKind,
    ObligationStatus,
    PrepassResult,
    QAStatus,
    RunMode,
    RunStatus,
    Severity,
    SignalKind,
)
from argus.core.models import BugObservation, GrafanaSource, JsonValue, MonitorHit, RunRecord
from argus.engine import build_change, fsm, hydrator, leases, obligations, planner, prepass, summary, sweeps, triage
from argus.engine.ports import BROWSER_STEP, NET_TRACE, EnvReport, PageOutcome, PageTask
from argus.integrations import auth, jira, runtime
from argus.integrations.browser_pool import Pool
from argus.integrations.vault import Vault
from argus.store import bugs, coverage, db, decisions, events, grafana, research, run_pages, runs
from argus.store.cas import CAS
from synthetic_twin.app.server import LIVE_UNIT, Twin
from synthetic_twin.grafana_stub import query_loki
from twin_browser import BROWSER, app_url, main_frame

KEY = tw.KEY
SERVICE_LABEL = "service_name"
acli = tw.acli  # the fake acli, serving the ticket KEY
NAN = BugObservation(
    route_pattern="/zone-reports",
    title="Drift badge shows NaN",
    symptom="The sensor drift badge on the zone reports renders NaN",
    severity=Severity.HIGH,
)
Look = Callable[[str], Awaitable[bool]]  # an explorer's look at a route: True when the badge shows NaN


@pytest.fixture
def store(mapped: tw.Mapped, tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, CAS]]:
    shutil.copy(mapped.store, tmp_path / "argus.db")
    conn = db.connect(tmp_path / "argus.db")
    yield conn, CAS(tmp_path / "cas")
    conn.close()


# ---------------------------------------------------------------- the Run, as a surface and an explorer drive it


def _run(conn: sqlite3.Connection, run_id: str) -> RunRecord:
    run = runs.get(conn, run_id)
    assert run
    return run


def _plan(conn: sqlite3.Connection, cas: CAS, facts: MapFacts) -> str:
    """run start, plan hydrate (the ticket read through acli), run plan. The plan Gate has nothing to decide."""
    run = fsm.start(conn, mode=RunMode.VERIFY, signed_in=True, ticket_key=KEY, budget=BudgetMode.STANDARD)
    ticket = hydrator.ticket_from_json(jira.view(KEY))
    hydrator.hydrate(
        conn,
        cas,
        run.run_id,
        facts=facts,
        ticket=ticket,
    )
    assert planner.plan(conn, cas, run.run_id, facts).status is RunStatus.PREPASS_RUNNING
    return run.run_id


async def _explore(conn: sqlite3.Connection, run_id: str, facts: MapFacts, look: Look) -> list[str]:
    """Claim every queued page and record it: an explorer that finds the NaN badge observes a bug and fails the
    page's obligations with it, else verifies them. Pages are claimed in waves (as many as may be live at once)
    and looked at concurrently; the store writes stay sequential. Returns the briefs."""
    briefs = []
    while wave := list(iter(lambda: leases.claim(conn, run_id, service_label=SERVICE_LABEL), None)):
        found = await asyncio.gather(*(look(c.route) for c in wave))
        for claim, broken in zip(wave, found, strict=True):
            briefs.append(claim.brief)
            _record(conn, run_id, facts, claim, broken)
    return briefs


def _record(conn: sqlite3.Connection, run_id: str, facts: MapFacts, claim: leases.Claim, broken: bool) -> None:
    actor = f"explorer:{claim.lease_id}"
    step = {"lease_id": claim.lease_id, "op": MacroOp.GOTO.value, "target": claim.route, "value": ""}
    own, via = triage.own_change(conn, run_id, claim.page_id, NAN, facts) if broken else (None, None)
    with db.write(conn):
        events.append(conn, run_id, actor, BROWSER_STEP, dict(step), page_id=claim.page_id)
        mode: dict[str, JsonValue] = {
            "lease_id": claim.lease_id,
            "op": "wait",
            "target": "Mode",
            "value": "Mode: enabled",
            "fields": [research.scope("Mode")],
            "frame": "/settings",
        }
        events.append(conn, run_id, actor, BROWSER_STEP, dict(mode), page_id=claim.page_id)
        looked: dict[str, JsonValue] = {
            "lease_id": claim.lease_id,
            "op": MacroOp.WAIT.value,
            "target": "result",
            "value": "NaN" if broken else "Drift",
            "fields": [research.scope("result")],
            "frame": claim.route,
        }
        events.append(conn, run_id, actor, BROWSER_STEP, dict(looked), page_id=claim.page_id)  # the check: a wait
        bug = (
            triage.observe(conn, run_id, NAN, own_change=own, via=via, page_id=claim.page_id, actor=actor)
            if broken
            else None
        )
    held = next(p for p in run_pages.for_run(conn, run_id) if p.lease_id == claim.lease_id)
    mine = obligations.by_step(conn, held.run_id, status=ObligationStatus.OPEN).get(
        (held.page_id, held.step), []
    )  # the step's: a criterion's, or its page's
    verdict = (ObligationStatus.FAILED, bug, None) if bug else (ObligationStatus.VERIFIED, None, None)
    res = {o.obligation_id: verdict for o in mine}
    bare = [o.ref for o in mine if o.kind is ObligationKind.ACCEPTANCE_CRITERION]
    for o in mine:
        if o.ref in bare:
            tw.display_rule(conn, o.ref, o.text, claim.route, "number" if broken else "Drift")
    leases.record_page(
        conn,
        claim.lease_id,
        outcome="done",
        resolutions=res,
        checked="the badge shows a number",
        no_preconditions=bare,
        rule="Mode=enabled",
        expected="number" if bug else "Drift",
        assertions=dict.fromkeys(bare, "NaN" if bug else "Drift"),
    )


async def _close(
    conn: sqlite3.Connection, run_id: str, facts: MapFacts, look: Look, logs: list[dict[str, object]]
) -> None:
    """bug reverify for each suspected bug (its steps replayed by `look`), then the pre-close sweep over `logs`."""
    for bug_id in dict.fromkeys(
        s.bug_id for s in bugs.run_sightings(conn, run_id) if s.bug_status is BugStatus.SUSPECTED
    ):
        plan = triage.repro_plan(conn, bug_id, run_id=run_id)
        again = await look(plan.steps[0].target) if plan and plan.steps else None
        triage.record_reverify(conn, run_id, bug_id, again)
    config = GrafanaConfig(service_label=SERVICE_LABEL)
    with db.write(conn):
        grafana.put_sources(conn, [GrafanaSource(kind="loki", datasource_uid="logs", service_label=SERVICE_LABEL)])
    sweep = sweeps.prepare(conn, run_id, config, facts)
    assert sweep
    results = [query_loki(logs, q.logql, q.start_ms, q.end_ms, q.limit) for q in sweep.calls]
    sweeps.record(conn, run_id, results, facts=facts, config=config, plan_id=sweep.id)


def _assert_closed_failed_and_reported(conn: sqlite3.Connection, run_id: str, briefs: list[str]) -> None:
    run = _run(conn, run_id)
    assert (run.status, run.qa_status) == (RunStatus.CLOSED, QAStatus.FAILED), fsm.next_step(conn, run_id)
    moves = [e.payload["transition"] for e in events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id)]
    assert moves == ["T1", "T2", "T3", "T4", "T5", "T6", "T8", "T10", "T11"]
    assert [e.payload["gate"] for e in events.of_type(conn, fsm.AUTO_PASS_EVENT, run_id=run_id)] == ["plan", "close"]
    (sighting, again) = bugs.run_sightings(conn, run_id)
    assert (sighting.bug_status, sighting.own_change, again.strike) == (BugStatus.CONFIRMED, True, 2)
    assert [e.payload["reproduced"] for e in events.of_type(conn, triage.BUG_REVERIFIED, run_id=run_id)] == [True]
    assert [e.payload["outcome"] for e in events.of_type(conn, sweeps.SWEEP_RECORDED, run_id=run_id)] == ["VERIFIED"]
    by_ref = {o.ref: o for o in coverage.for_run(conn, run_id)}
    assert (by_ref[f"AC-{1}"].status, by_ref[f"AC-{1}"].bug_id) == (ObligationStatus.FAILED, sighting.bug_id)
    assert by_ref[f"AC-{2}"].status is ObligationStatus.VERIFIED
    assert by_ref["/zone-reports"].status is ObligationStatus.FAILED
    traces = events.of_type(conn, NET_TRACE, run_id=run_id)
    assert traces and all(e.payload["service"] == "atlas-device-service" for e in traces)
    zones = next(b for b in briefs if "page /zone-reports" in b)
    assert "\nPre-pass found (" in zones and "Drift badge" not in zones  # the bug was not known yet at the claim

    reported, draft = summary.report(conn, run_id, "human")
    assert reported.status is RunStatus.REPORTED and draft is not None
    body = str(draft.payload["body"])
    assert body.startswith("QA Status: FAILED (build a") and "Drift badge shows NaN [this change]" in body


# ---------------------------------------------------------------- without a browser


def test_a_verify_run_end_to_end_with_a_fake_page_check(
    store: tuple[sqlite3.Connection, CAS], mapped: tw.Mapped, acli: None
) -> None:
    conn, cas = store
    facts = MapFacts(conn)
    run_id = _plan(conn, cas, facts)
    seen: list[str] = []

    async def check(task: PageTask) -> PageOutcome:
        assert not conn.in_transaction and task.build == "a"
        seen.append(task.route)
        if task.route != "/zone-reports":
            return PageOutcome(result=PrepassResult.CLEAN, trace_ids=(f"{len(seen):032x}",))
        hit = MonitorHit(kind=SignalKind.BAD_TEXT, sig_key="NaN #drift-badge", message="NaN", url=task.route, ts_ms=1)
        failed = ((f"{0xD0:032x}", "POST /graphql ZoneReportStats -> 500"),)
        return PageOutcome(PrepassResult.ANOMALY, hits=(hit,), trace_ids=(f"{0xD0:032x}",), failed_calls=failed)

    async def look(route: str) -> bool:
        return route == "/zone-reports"

    async def drive() -> list[str]:
        run = await prepass.run(conn, run_id, EnvReport(build="a", healthy=True), check, facts=facts)
        assert run.status is RunStatus.DISPATCHED
        briefs = await _explore(conn, run_id, facts, look)
        await _close(conn, run_id, facts, look, [])
        return briefs

    briefs = asyncio.run(drive())
    assert sorted(seen) == ["/devices/groups", "/devices/units", "/zone-reports"]  # the code search adds one
    _assert_closed_failed_and_reported(conn, run_id, briefs)
    zones = [b for b in briefs if "page /zone-reports" in b]  # its page step and its criterion's step
    assert len(zones) == 2 and any(f", criterion step AC-{1}," in b for b in zones)
    for brief in zones:
        assert f"- {0xD0:032x} POST /graphql ZoneReportStats -> 500: query_loki_logs " in brief, (
            "the failed call's logs"
        )
    assert not any("query_loki_logs" in b for b in briefs if b not in zones), "a call that went through is not listed"


# ---------------------------------------------------------------- in the browser


def _env(twin: Twin) -> EnvReport:
    """`env check`: the deployed Build from /version and the health endpoint."""
    with urllib.request.urlopen(app_url(twin, "/version"), timeout=5) as r:
        build = json.loads(r.read())["build"]
    with urllib.request.urlopen(app_url(twin, "/health"), timeout=5) as r:
        healthy = json.loads(r.read()).get("ok") is True
    return EnvReport(build=build, healthy=healthy)


def _browser_look(pool: Pool, states: dict[str, StorageState], twin: Twin) -> Look:
    """An explorer's look in a fresh context: open the route and read the drift badge once the stats load."""

    async def look(route: str) -> bool:
        lease = await pool.lease(
            f"look-{secrets.token_hex(4)}",
            states["admin"],
        )
        try:
            page = await lease.page()
            await page.goto(app_url(twin, route))
            await lease.network.idle(quiet_ms=300, timeout_ms=10_000)
            badge = main_frame(page).get_by_test_id("ZoneReports-drift-badge")
            return await badge.count() == 1 and (await badge.inner_text()) == "NaN"
        finally:
            await pool.release(lease.lease_id)

    return look


def _runtime(pool: Pool, conn: sqlite3.Connection, cas: CAS, twin: Twin, tmp_path: Path) -> runtime.BrowserRuntime:
    app = AppConfig(
        base_url=app_url(twin, ""),
        staging_hosts=pool.net_cfg.policy.staging_hosts,
        route_params={"unitId": LIVE_UNIT, "tabId": "overview"},
    )
    cfg = WorkspaceConfig(app=app)

    class _Settings:
        config = cfg
        policy = pool.net_cfg.policy

    vault = Vault(tmp_path / "vault", tmp_path / "vault.key")
    return runtime.BrowserRuntime(pool, auth.Auth(pool, vault, _Settings()), conn, cas, _Settings())


@BROWSER
async def test_a_verify_run_end_to_end_in_the_browser(
    store: tuple[sqlite3.Connection, CAS],
    mapped: tw.Mapped,
    acli: None,
    pool: Pool,
    personas: dict[str, StorageState],
    twin: Twin,
    tmp_path: Path,
) -> None:
    conn, cas = store
    facts = MapFacts(conn)
    run_id = _plan(conn, cas, facts)
    rt, look = _runtime(pool, conn, cas, twin, tmp_path), _browser_look(pool, personas, twin)

    with rt.cached_states(personas["admin"]):
        run = await prepass.run(conn, run_id, _env(twin), rt.page_check, facts=facts, concurrency=3)
    assert (run.status, run.build) == (RunStatus.DISPATCHED, "a")
    results = {p.route: p.prepass for p in run_pages.for_run(conn, run_id)}
    assert results["/zone-reports"] is PrepassResult.ANOMALY  # the NaN badge, the hydration warning, the overflow
    briefs = await _explore(conn, run_id, facts, look)
    await _close(conn, run_id, facts, look, twin.logs)
    _assert_closed_failed_and_reported(conn, run_id, briefs)


@BROWSER
async def test_a_build_deployed_during_the_prepass_starts_it_over_without_a_human(
    store: tuple[sqlite3.Connection, CAS],
    mapped: tw.Mapped,
    acli: None,
    pool: Pool,
    personas: dict[str, StorageState],
    twin: Twin,
    tmp_path: Path,
) -> None:
    conn, cas = store
    facts = MapFacts(conn)
    run_id = _plan(conn, cas, facts)
    rt = _runtime(pool, conn, cas, twin, tmp_path)
    assert prepass.apply_env(conn, run_id, _env(twin))  # the pre-pass starts on build a and is interrupted
    first, *rest = prepass.pending(conn, run_id)
    with rt.cached_states(personas["admin"]):
        assert prepass.record(conn, run_id, first.page_id, await rt.page_check(first), facts=facts)
    assert rest, "the interrupted pre-pass left pages to check"

    twin.build = "b"
    try:
        with rt.cached_states(personas["admin"]):
            run = await prepass.run(conn, run_id, _env(twin), rt.page_check, facts=facts, concurrency=3)
        assert not decisions.open_blocking(conn, KEY, run_id)  # the first Build change of a Run asks nobody
    finally:
        twin.build = "a"
    assert (run.status, run.build) == (RunStatus.DISPATCHED, "b")
    (changed,) = events.of_type(conn, build_change.CHANGED, run_id=run_id)
    assert changed.payload == {"from": "a", "to": "b", "continued": True}
    checked = [e.page_id or 0 for e in events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id)]
    assert checked[0] == first.page_id and sorted(checked[1:]) == sorted(
        p.page_id
        for p in run_pages.for_run(conn, run_id)
        if not p.step  # a criterion step has no pre-pass
    )
    moves = [e.payload["transition"] for e in events.of_type(conn, fsm.TRANSITION_EVENT, run_id=run_id)]
    assert moves[-1] == "T6" and "T7" not in moves
