"""The daemon's browser commands (surface/browser.py), called in-process on a temp workspace over the synthetic
twin: browser verbs on a live lease log their steps (a secret fill masked), a lease that is not live is refused,
five failures in a row trip the lease's breaker, `run prepass` takes a planned Run to DISPATCHED and resumes after
--max-s, `bug reverify` confirms a bug whose expected text recurs, `run abort` tears down a seeded fixture, the
watchdog's drop_dead closes sessions of dead leases, and `auth login` signs in through a callback, never a person.
`env_report` (integrations/envcheck.py) is checked without a browser.

The workspace holds the twin's config and policy, a copy of the e2e module's code map over git copies of the twin's
sources, and one login in the vault. Skips without Chrome or Edge, like twin_browser, and fails instead
under ARGUS_REQUIRE_BROWSER=1."""

import asyncio
import functools
import json
import re
import shutil
import time
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import urlsplit

import msgspec
import pytest
import pytest_asyncio
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, StorageState

import test_engine_e2e as e2e
import twin_workspace as tw
from argus.codemap import research
from argus.codemap.impact import MapFacts
from argus.core.auth import AuthStatus
from argus.core.config import (
    EnvConfig,
    GuardPolicy,
    JiraFields,
    Redirect,
    SeedCall,
    SeedConfig,
    SeedRecipe,
    WorkspaceConfig,
)
from argus.core.enums import (
    BugStatus,
    FixtureStatus,
    MacroOp,
    ObligationStatus,
    PrepassResult,
    RunStatus,
    Severity,
    SignalKind,
    TokenKind,
)
from argus.core.jsondoc import resolve_baseline
from argus.core.models import BugObservation, Fixture, JsonValue, Locator, MacroStep, NavMacro, ReproPlan
from argus.core.sanitize import MASK
from argus.engine import hydrator, leases, prepass, triage
from argus.engine.leases import Claim
from argus.engine.ports import BROWSER_STEP, NET_TRACE, EnvReport, PageOutcome, PageTask, ac_macro_name
from argus.integrations import audits, env_seed, jira, monitors, probes, reach, runtime
from argus.integrations.auth import KEEP_ALIVE_S, Auth
from argus.integrations.browser_pool import Pool
from argus.integrations.envcheck import env_report
from argus.store import (
    bugs,
    coverage,
    db,
    events,
    fixtures,
    navigation,
    pages,
    route_values,
    run_pages,
    runs,
    signals,
)
from argus.store.db import now_ms
from argus.store.signals import get_baseline
from argus.surface import browser, cli, cmd_run
from argus.surface.context import EXIT_FAILED, EXIT_USAGE, AsyncHandler, Ctx, Reply, ainvoke, invoke
from synthetic_twin.app.server import LIVE_UNIT, PASSWORDS, Twin
from twin_browser import (
    BROWSER,
    DENY_HTTP,
    RESTORE_UNIT_SETTINGS,
    BorrowedPool,
    ScriptedSignIn,
    click_sign_in,
    seed_recipes,
)

acli = tw.acli  # the fake acli, serving the ticket KEY
UNITS, ZONE_REPORTS, TRANSFER = "/devices/units", "/zone-reports", "/config-tool/transfer"
SETTINGS_2 = "/devices/units/unit-02/settings"
UNIT_PAGE = "/devices/units/:unitId/:tabId"
ORG_CENTRAL, ORG_UTC = "org-central", "org-utc"


async def _frame_snapshot(ctx: Ctx, lease: str, within: str = "") -> str:
    """A snapshot scoped to the module iframe, or to the element `within` names inside it: the admin shell's top and
    side nav alone fill a capped full snapshot of a main-module page, so the frame is reached by its ref. It waits for
    the module's page title first: the shell and its module paint after the load event."""
    page = await (await browser.runtime_for(ctx).pool()).get(lease).page()
    await page.frame_locator("#module-main").get_by_test_id("PageTitle-title-display").wait_for()
    for depth in ("3", "4"):  # 4 once a top-level element added beside the shell wraps it
        if re.search(
            r"iframe(?: \[[^\]]*\])* \[ref=", top := await _ok(browser.browser_snapshot, ctx, lease, "--depth", depth)
        ):
            break
    frame = tw.ref(top, "iframe")
    inside = await _ok(browser.browser_snapshot, ctx, lease, "--scope", frame)
    return await _ok(browser.browser_snapshot, ctx, lease, "--scope", tw.ref(inside, within)) if within else inside


async def _fill_login(page: Page, persona: str) -> None:
    """Fill and submit the sign-in form, without waiting for where it leads."""
    await page.get_by_test_id("LoginForm-username-input").fill(persona)
    await page.get_by_test_id("LoginForm-password-input").fill(PASSWORDS[persona])
    await page.get_by_test_id("LoginForm-submit-button").click()


@pytest.fixture(scope="module")
def vault_seed(tmp_path_factory: pytest.TempPathFactory, personas: dict[str, StorageState]) -> Path:
    entries = {"login": json.dumps(personas["admin"]).encode()}
    return tw.seed_vault(tmp_path_factory.mktemp("vault"), entries)


@pytest_asyncio.fixture(loop_scope="session")
async def ctx(
    tmp_path: Path,
    mapped: tw.Mapped,
    acli: Path,
    twin: Twin,
    twin_ws: WorkspaceConfig,
    twin_policy: GuardPolicy,
    vault_seed: Path,
    pool: Pool,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Ctx]:
    """A workspace over the mapped twin; its runtime's Pool borrows the session's browser (BorrowedPool) and keeps
    its own leases, profiles, sink and net config."""
    monkeypatch.setattr(browser, "Pool", functools.partial(BorrowedPool, shared=pool))
    ws = msgspec.structs.replace(twin_ws, seed=SeedConfig(recipes=tuple(seed_recipes(twin).values())))
    argus_dir = tmp_path / "ws" / ".argus"
    argus_dir.mkdir(parents=True)
    (argus_dir / "config.toml").write_text(tw.config_toml(ws), encoding="utf-8")
    (argus_dir / "guard_policy.json").write_bytes(msgspec.json.encode(twin_policy))
    for repo in mapped.repos:
        (argus_dir.parent / repo.root).symlink_to(mapped.base / repo.root)
    shutil.copy(mapped.store, argus_dir / "argus.db")
    tw.copy_vault(vault_seed, argus_dir, tmp_path / "data")  # one signed-in account
    c = Ctx(tmp_path / "ws", data_dir=tmp_path / "data")
    try:
        yield c
    finally:
        if c.browser is not None:
            await c.browser.close()
            c.browser = None
        c.close()


async def _call(handler: AsyncHandler, ctx: Ctx, *argv: str) -> Reply:
    return await ainvoke(handler, ctx, list(argv))


async def _ok(handler: AsyncHandler, ctx: Ctx, *argv: str) -> str:
    r = await _call(handler, ctx, *argv)
    assert r.exit == 0, r.err
    return r.out


async def _dispatched(ctx: Ctx) -> tuple[str, dict[str, Claim]]:
    """A planned Run taken through a browser-free pre-pass that finds every page anomalous, and a claim on each
    of its pages, by route."""
    conn, facts = ctx.db(), MapFacts(ctx.db())
    run_id = e2e._plan(conn, ctx.cas, facts)

    async def check(task: PageTask) -> PageOutcome:
        return PageOutcome(result=PrepassResult.ANOMALY)

    run = await prepass.run(conn, run_id, EnvReport(build="a", healthy=True), check, facts=facts)
    assert run.status is RunStatus.DISPATCHED
    claims = {}
    route_values.learn(
        conn,
        [SETTINGS_2, f"/devices/units/{LIVE_UNIT}/overview", f"/devices/units/{LIVE_UNIT}/settings"],
        "link",
        run_id=run_id,
    )
    while (c := leases.claim(conn, run_id, max_explorers=8)) is not None:
        if c.route not in claims or "criterion step" not in c.brief:
            claims[c.route] = c
    return run_id, claims


def test_env_report_reads_the_build_and_health_and_reports_a_failure(twin: Twin) -> None:
    env = EnvConfig(version_path="/version", health_path="/health")
    assert env_report(twin.origin("app"), env) == EnvReport(build="a", healthy=True)
    down = env_report(twin.origin("config_tool"), EnvConfig(version_path="/version", health_path="/api/no-such-path"))
    assert (down.build, down.healthy) == ("a", False) and "HTTP 401" in down.detail
    html = env_report(twin.origin("app"), EnvConfig(version_path="/version", build_key="build.id", health_path=UNITS))
    assert (html.build, html.healthy) == (None, True)  # build.id is not in the version JSON: unknown, a warning
    assert "JSON with no 'build.id'" in html.warning and f"{UNITS}: HTTP 302" in html.warning  # no session: not judged


@BROWSER
async def test_verbs_drive_a_live_lease_and_log_their_steps_with_secrets_masked(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    await _ok(browser.browser_goto, ctx, lease, SETTINGS_2)
    form = 'form "Unit settings"'
    await _ok(browser.browser_click, ctx, lease, tw.ref(await _frame_snapshot(ctx, lease, form), r'button "Edit"'))
    out = await _frame_snapshot(ctx, lease, form)
    await _ok(browser.browser_fill, ctx, lease, tw.ref(out, r'spinbutton "Airflow limit"'), "150")
    form = "<label>Password <input type=password></label>"
    await _ok(browser.browser_eval, ctx, lease, f"document.body.insertAdjacentHTML('beforeend', '{form}')")
    out = await _ok(browser.browser_snapshot, ctx, lease, "--depth", "2")  # past the shell, at the top level
    out = await _ok(browser.browser_fill, ctx, lease, tw.ref(out, r'textbox "Password"'), "hunter2-secret")
    assert "hunter2" not in out
    await _ok(browser.browser_press, ctx, lease, "Tab")
    assert "probe nav_resilience: ran" in await _ok(browser.probe, ctx, lease, "nav_resilience")

    steps = events.of_type(conn, BROWSER_STEP, run_id=run_id)
    assert [(e.payload["op"], e.payload["target"], e.payload["value"]) for e in steps] == [
        ("goto", SETTINGS_2, ""),
        ("click", "edit button", ""),
        ("fill", "airflow limit spinbutton", "150"),
        ("eval", "", ""),  # the expression is not kept and cannot verify a page
        ("fill", "password textbox", MASK),
        ("press", "", "Tab"),
    ]
    assert {e.payload["lease_id"] for e in steps} == {lease} and "hunter2" not in json.dumps([e.payload for e in steps])


async def _batch(ctx: Ctx, lease: str, steps: object) -> Reply:
    return await ainvoke(browser.browser_batch, ctx, ["-", "--lease", lease], stdin=json.dumps(steps).encode())


@BROWSER
async def test_a_batch_runs_its_steps_with_one_output_and_stops_at_the_first_failure(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    form = "<label>Password <input type=password></label>"
    settings = 'form "Unit settings"'
    await _ok(browser.browser_goto, ctx, lease, SETTINGS_2)
    await _ok(browser.browser_click, ctx, lease, tw.ref(await _frame_snapshot(ctx, lease, settings), r'button "Edit"'))
    await _ok(browser.browser_eval, ctx, lease, f"document.body.insertAdjacentHTML('beforeend', '{form}')")
    # the frame's snapshot first: a shallow one of the top frame then leaves the frame's refs alone
    airflow = tw.ref(await _frame_snapshot(ctx, lease, settings), r'spinbutton "Airflow limit"')
    password = tw.ref(await _ok(browser.browser_snapshot, ctx, lease, "--depth", "2"), r'textbox "Password"')
    first = len(events.of_type(conn, BROWSER_STEP, run_id=run_id))
    booked = {t.kind: t.entries for t in events.token_totals(conn)}[TokenKind.BROWSER_OUTPUT]
    steps = [
        {"op": "fill", "target": airflow, "value": "150"},
        {"op": "fill", "target": password, "value": "hunter2-secret"},
        {"op": "press", "value": "Tab"},
    ]
    r = await _batch(ctx, lease, steps)
    assert r.exit == 0 and "batch: 3 of 3 steps ran" in r.out and "hunter2" not in r.out, r.err
    assert {t.kind: t.entries for t in events.token_totals(conn)}[TokenKind.BROWSER_OUTPUT] == booked + 1
    # the main module is cross-origin: the top document cannot read the field, its own frame can
    top = "(document.querySelector('#module-main')?.contentDocument ?? null) === null"
    assert "true" in await _ok(browser.browser_eval, ctx, lease, top)
    field = tw.ref(await _frame_snapshot(ctx, lease, settings), r'spinbutton "Airflow limit"')
    own = "document.querySelector('[data-testid=UnitSettings-airflowLimit-input]').value"  # in the field's frame
    assert '"150"' in await _ok(browser.browser_eval, ctx, own, "--lease", lease, "--scope", field)
    assert (await _call(browser.browser_eval, ctx, lease, field, own)).exit == 2, "a scope is an option, never a place"

    r = await _batch(ctx, lease, [steps[0], {"op": "click", "target": "e9999"}, {"op": "press", "value": "Tab"}])
    assert r.exit == 0 and "batch: 1 of 3 steps ran" in r.out and "batch stopped at step 2 of 3 (click)" in r.out
    assert 'combobox "Organization"' in r.out, "a stopped batch shows the live page"  # its shell: the cap
    logged = events.of_type(conn, BROWSER_STEP, run_id=run_id)[first:]
    assert [(e.payload["op"], e.payload["target"], e.payload["value"]) for e in logged] == [
        ("fill", "airflow limit spinbutton", "150"),
        ("fill", "password textbox", MASK),
        ("press", "", "Tab"),
        ("eval", "", ""),  # the two evals that ran; the refused third logs nothing
        ("eval", "", ""),
        ("fill", "airflow limit spinbutton", "150"),
    ]

    r = await _batch(ctx, lease, [{"op": "goto", "target": "/settings/danger/wipe"}, {"op": "press", "value": "Tab"}])
    assert "batch: 0 of 2 steps ran" in r.out and "batch stopped at step 1 of 2 (goto)" in r.out, r.out

    for bad in ([], [{"op": "eval", "value": "1"}], [{"op": "click"}], [{"op": "goto", "target": "/x"}] * 21):
        r = await _batch(ctx, lease, bad)
        assert r.exit == EXIT_USAGE and "browser batch" in r.err, r.err
    assert len(events.of_type(conn, BROWSER_STEP, run_id=run_id)) == first + 6, "a refused batch runs no step"


@BROWSER
async def test_a_lease_that_is_not_live_is_refused_and_five_failures_trip_the_breaker(ctx: Ctx) -> None:
    r = await _call(browser.browser_goto, ctx, "lease-nobody-holds", UNITS)
    assert r.exit == EXIT_FAILED and "not live" in r.err

    _, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    for _ in range(4):
        assert (await _call(browser.browser_click, ctx, lease, "e9999")).exit == EXIT_FAILED
    await _ok(browser.browser_goto, ctx, lease, UNITS)  # a success resets the count
    for _ in range(5):
        r = await _call(browser.browser_click, ctx, lease, "e9999")
        assert r.exit == EXIT_FAILED and "record-page" not in r.err
    r = await _call(browser.browser_snapshot, ctx, lease)
    assert r.exit == EXIT_FAILED and f"argus run record-page {lease} --blocked" in r.err

    leases.release(ctx.db(), claims[ZONE_REPORTS].lease_id, reason="test")
    r = await _call(browser.browser_snapshot, ctx, claims[ZONE_REPORTS].lease_id)
    assert r.exit == EXIT_FAILED and "not live" in r.err


@BROWSER
async def test_run_prepass_reaches_dispatched_and_resumes_after_its_time_bound(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    out = await _ok(browser.run_prepass, ctx, run_id, "--max-s", "0")
    assert f"next: argus run prepass {run_id}" in out
    run = runs.get(conn, run_id)
    assert run is not None and run.status is RunStatus.PREPASS_RUNNING

    out = await _ok(browser.run_prepass, ctx, run_id)
    run = runs.get(conn, run_id)
    assert run is not None and (run.status, run.build) == (RunStatus.DISPATCHED, "a"), out
    assert f"next: argus run claim-page {run_id}" in out
    checked = events.of_type(conn, prepass.PREPASS_PAGE, run_id=run_id)
    assert {e.payload["result"] for e in checked} <= {"clean", "anomaly"}, [e.payload for e in checked]
    assert len(checked) == 3  # the zone reports and units pages from the ticket, one more from the code search


@BROWSER
async def test_run_prepass_reads_the_ticket_with_the_mapped_jira_fields(ctx: Ctx, acli: Path) -> None:
    """[jira.fields]: the pre-pass checks drift on the ticket as plan hydrate read it, the mapped fields included,
    so an unchanged ticket is no drift."""
    jira_cfg = msgspec.structs.replace(ctx.config.jira, fields=JiraFields(acceptance_criteria="customfield_10001"))
    _reconfigure(ctx, jira=jira_cfg)
    issue = json.loads((acli / f"{e2e.KEY}.json").read_text(encoding="utf-8"))
    issue["fields"]["customfield_10001"] = "- the units list shows every unit"
    (acli / f"{e2e.KEY}.json").write_text(json.dumps(issue), encoding="utf-8")
    conn, mapped = ctx.db(), ctx.config.jira.fields.mapped()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    with db.write(conn):
        ticket = hydrator.ticket_from_json(jira.view(e2e.KEY, list(mapped.values())), mapped)
        runs.set_fields(conn, run_id, {"ticket_hash": hydrator.ticket_hash(ticket)})  # as plan hydrate stores it
    await _ok(browser.run_prepass, ctx, run_id, "--max-s", "0")
    drift = conn.execute("SELECT COUNT(*) FROM coverage_obligations WHERE run_id = ? AND kind = 'drift'", (run_id,))
    assert drift.fetchone()[0] == 0


@BROWSER
async def test_the_prepass_env_check_goes_through_the_run_session(
    ctx: Ctx, twin: Twin, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A work PC's SSO app: /version without cookies redirected to sign-in, which held every Run."""
    monkeypatch.setattr(twin, "env_gated", True)
    bare = env_report(
        twin.origin("app"), EnvConfig(version_path="/version")
    )  # the cookie-less check: the redirect, not judged
    assert (bare.build, bare.healthy) == (None, True) and "no session" in bare.warning
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    out = await _ok(browser.run_prepass, ctx, run_id, "--max-s", "0")
    run = runs.get(conn, run_id)
    assert run is not None and (run.status, run.build) == (RunStatus.PREPASS_RUNNING, "a"), out
    assert (await _ok(browser.env_check, ctx)).startswith("env: build a, healthy\n")  # `env check` on the daemon
    assert cli.resolve("env check", daemon=True) is browser.env_check and cli.resolve("env check") is not None


@BROWSER
async def test_manual_builds_work_with_signed_in_health_and_recover_from_blanks(
    ctx: Ctx, twin: Twin, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(twin, "env_gated", True)
    _reconfigure(ctx, env=EnvConfig(manual_builds={"api": " ", "web": "1"}, health_path="/health"))
    rid = e2e._plan(ctx.db(), ctx.cas, MapFacts(ctx.db()))
    result = await _call(browser.run_prepass, ctx, rid)
    assert result.exit == EXIT_FAILED and "VERIFY stopped" in result.err and "api" in result.err
    assert "signed in" in await _ok(browser.auth_status, ctx)
    _reconfigure(ctx, env=EnvConfig(manual_builds={"web": "1", "api": "2"}, health_path="/health"))
    assert "manual: api=2, web=1, healthy" in await _ok(browser.env_check, ctx)
    out = await _ok(browser.run_prepass, ctx, rid)
    assert "DISPATCHED" in out and "manual: api=2, web=1" in out


@BROWSER
@pytest.mark.parametrize("version_path", ["", "/no-such-version", "/"])
async def test_verify_stops_until_the_version_path_is_corrected(ctx: Ctx, version_path: str) -> None:
    _reconfigure(ctx, env=EnvConfig(version_path=version_path))
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    reply = await _call(browser.run_prepass, ctx, run_id)
    assert reply.exit == EXIT_FAILED and "VERIFY stopped" in reply.err
    run = runs.get(conn, run_id)
    assert run is not None and (run.status, run.build) == (RunStatus.PREPASS_RUNNING, None)
    assert all(p.prepass is None for p in run_pages.for_run(conn, run_id))
    _reconfigure(ctx, env=EnvConfig(version_path="/version"))
    assert "build a" in await _ok(browser.env_check, ctx)
    out = await _ok(browser.run_prepass, ctx, run_id)
    assert "DISPATCHED" in out and "build a" in out and "VERIFY stopped" not in out


@BROWSER
async def test_bug_reverify_goes_to_the_page_of_a_bug_no_explorer_saw(ctx: Ctx, twin: Twin) -> None:
    """A pre-pass or sweep sighting has no lease, so no steps to replay: reverify loads the bug's page (a route
    parameter filled in as the pre-pass fills it) and confirms only when the recorded failure shows again."""
    """Atlas Ops answers a missing unit with null, no error: the failure toggled here is a unit record that breaks
    the schema (a null name), which fails the page's UnitDetail call. unit-40 (org-coastal) is one no other test
    opens, and its broken record fails no list the other tests load."""
    unit = "unit-40"
    _route_params(ctx, {"unitId": unit, "tabId": "overview"})
    conn = ctx.db()
    run_id, _ = await _dispatched(ctx)
    page_id = pages.page_for_path(conn, f"/devices/units/{unit}/overview")
    assert page_id is not None and pages.route(conn, page_id) == UNIT_PAGE
    obs = BugObservation(
        route_pattern=UNIT_PAGE,
        title="A unit's page fails to load",
        symptom="The UnitDetail call answers an error",
        severity=Severity.HIGH,
        endpoint="UnitDetail",
    )
    with db.write(conn):
        bug_id = triage.observe(conn, run_id, obs, own_change=False, page_id=page_id, actor="prepass")
    plan = triage.repro_plan(conn, bug_id, run_id=run_id, route_params=ctx.config.app.route_params)
    assert plan is not None and [(s.op, s.target) for s in plan.steps] == [
        (MacroOp.GOTO, f"/devices/units/{unit}/overview")
    ]

    out = await _ok(browser.bug_reverify, ctx, bug_id)  # the unit is whole: the page loads clean
    bug = bugs.get(conn, bug_id)
    assert bug is not None and bug.status is BugStatus.SUSPECTED
    assert out.startswith(f"bug {bug_id}: SUSPECTED, not reproduced\n")
    name = twin.units[unit]["name"]
    twin.patch("units", unit, {"name": None})
    try:
        from argus.core.models import MonitorHit

        out = await _ok(browser.bug_reverify, ctx, bug_id)
        assert "could not be checked" in out
        signal = next(h for h in signals.active(conn, page_id) if h.kind == "graphql_error")
        hit = MonitorHit(signal.kind, signal.sig_key, "", plan.steps[0].target, now_ms())
        with db.write(conn):
            assert (
                triage.observe(conn, run_id, obs, own_change=False, page_id=page_id, actor="prepass", hits=[hit])
                == bug_id
            )
        out = await _ok(browser.bug_reverify, ctx, bug_id)
    finally:
        twin.patch("units", unit, {"name": name})
    bug = bugs.get(conn, bug_id)
    assert bug is not None and bug.status is BugStatus.CONFIRMED, out
    assert out.startswith(f"bug {bug_id}: CONFIRMED, reproduced\n")
    seen = [e.payload["reproduced"] for e in events.of_type(conn, triage.BUG_REVERIFIED, run_id=run_id)]
    assert seen == [False, None, True]
    (again,) = [s for s in bugs.run_sightings(conn, run_id) if s.strike == 2]
    assert again.evidence_cas is not None and ctx.cas.get(again.evidence_cas)  # the replay's Monitor hit


@BROWSER
async def test_bug_reverify_opens_no_browser_for_a_sweep_bug_and_says_why(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`(reproduced: to check)` was the whole answer, for every reason a replay reached no verdict."""
    conn = ctx.db()
    run_id, _ = await _dispatched(ctx)
    page_id = pages.page_for_path(conn, ZONE_REPORTS)
    assert page_id is not None
    obs = msgspec.structs.replace(e2e.NAN, title="Backend errors logged during the Run", error_class="backend_error")
    with db.write(conn):
        bug_id = triage.observe(conn, run_id, obs, own_change=False, page_id=page_id, actor=triage.SWEEP_ACTOR)
    monkeypatch.setattr(browser, "runtime_for", lambda _: pytest.fail("a browser cannot show a log line"))
    out = await _ok(browser.bug_reverify, ctx, bug_id)
    assert out.splitlines()[0] == (
        f"bug {bug_id}: SUSPECTED, could not be checked: the backend sweep found it in the logs, which no page"
        f" shows: read `argus bug show {bug_id}` and decide"
    )
    seen = [e.payload["reproduced"] for e in events.of_type(conn, triage.BUG_REVERIFIED, run_id=run_id)]
    assert seen == [None], "the attempt is recorded: the close Gate does not ask for it again"


@BROWSER
async def test_bug_reverify_leaves_a_lease_without_steps_to_check(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, claims = await _dispatched(ctx)
    dash = claims[ZONE_REPORTS]  # an explorer that recorded a bug without ever going anywhere
    obs = msgspec.structs.replace(e2e.NAN, http_status=500, endpoint="ZoneReportStats")
    bug_id = leases.record_page(
        conn,
        dash.lease_id,
        outcome="blocked",
        reason="no navigation",
        resolutions={},
        finding=leases.Finding(obs, own_change=True),
    ).bug_id
    assert bug_id is not None
    out = await _ok(browser.bug_reverify, ctx, bug_id)
    assert "could not be checked: its explorer recorded no goto, so there are no steps to replay\n" in out
    assert [e.payload["reproduced"] for e in events.of_type(conn, triage.BUG_REVERIFIED, run_id=run_id)] == [None]


@BROWSER
async def test_bug_reverify_confirms_a_bug_whose_expected_text_recurs(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, claims = await _dispatched(ctx)
    dash = claims[ZONE_REPORTS]
    await _ok(browser.browser_goto, ctx, dash.lease_id, ZONE_REPORTS)
    finding = leases.Finding(e2e.NAN, own_change=True, expect_text="NaN")  # `run record-page --expect-text NaN`
    bug_id = leases.record_page(
        conn, dash.lease_id, outcome="blocked", reason="badge unavailable", resolutions={}, finding=finding
    ).bug_id
    assert bug_id is not None
    (first,) = bugs.run_sightings(conn, run_id)  # the goto's Monitor hit (the visible NaN), logged for the lease
    assert first.evidence_cas is not None and ctx.cas.get(first.evidence_cas)

    out = await _ok(browser.bug_reverify, ctx, bug_id)
    bug = bugs.get(conn, bug_id)
    assert bug is not None and bug.status is BugStatus.CONFIRMED, out
    assert [e.payload["reproduced"] for e in events.of_type(conn, triage.BUG_REVERIFIED, run_id=run_id)] == [True]


@BROWSER
async def test_seed_teardown_and_run_abort_remove_seeded_fixtures(ctx: Ctx, twin_policy: GuardPolicy) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    r = await _call(browser.seed_setup, ctx, run_id, "unit")  # the same gate as a write probe
    assert r.exit == EXIT_FAILED and "has not been reviewed" in r.err and not fixtures.live(conn, run_id)
    _review(ctx, twin_policy)
    assert "seeded unit" in await _ok(browser.seed_setup, ctx, run_id, "unit")
    assert len(fixtures.live(conn, run_id)) == 1
    assert str(FixtureStatus.TORN_DOWN) in await _ok(browser.seed_teardown, ctx, run_id)
    assert not fixtures.live(conn, run_id)

    await _ok(browser.seed_setup, ctx, run_id, "unit")
    r = await _call(browser.run_abort, ctx, run_id)
    assert r.exit == EXIT_FAILED and fixtures.live(conn, run_id), "an abort without a reason tears nothing down"
    out = await _ok(browser.run_abort, ctx, run_id, "the test is over")  # as the skills write it
    assert out.startswith(f"run {run_id}: ABORTED") and f"run {run_id} ABORTED" in out
    run = runs.get(conn, run_id)
    assert run is not None and run.status is RunStatus.ABORTED and not fixtures.live(conn, run_id)
    rows = conn.execute("SELECT status FROM fixtures_ledger WHERE run_id = ?", (run_id,)).fetchall()
    assert [r[0] for r in rows] == ["TORN_DOWN", "TORN_DOWN"]


@BROWSER
async def test_seed_teardown_writes_a_crashed_runs_baseline_back_with_the_active_login(ctx: Ctx, twin: Twin) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    url = ctx.config.app.base_url.rstrip("/") + "/graphql"
    baseline = twin.units[LIVE_UNIT]["settings"]
    body = resolve_baseline(RESTORE_UNIT_SETTINGS.restore.body, baseline, LIVE_UNIT)
    args: dict[str, JsonValue] = {"method": "POST", "url": url, "body": body, "restore": True}
    with db.write(conn):  # captured, then the Run died mid-probe; the config no longer names the restore recipe
        fixtures.register(conn, Fixture(run_id, RESTORE_UNIT_SETTINGS.kind, LIVE_UNIT, f"POST {url}", args))
    twin.patch("units", LIVE_UNIT, {"settings": {**baseline, "airflowLimit": baseline["airflowLimit"] + 9}})
    try:
        out = await _ok(browser.seed_teardown, ctx, run_id)
        restored = twin.units[LIVE_UNIT]["settings"]["airflowLimit"]
        assert out.splitlines() == [f"unit_settings {LIVE_UNIT}: TORN_DOWN"] and restored == baseline["airflowLimit"], (
            out
        )
    finally:
        twin.patch("units", LIVE_UNIT, {"settings": baseline})


def _reconfigure(ctx: Ctx, **changes: object) -> None:
    """Rewrite the workspace's config.toml; Ctx reads it again on its next use."""
    (ctx.argus_dir / "config.toml").write_text(tw.config_toml(msgspec.structs.replace(ctx.config, **changes)))


@BROWSER
async def test_teardown_removes_each_fixture_newest_first(ctx: Ctx, twin: Twin, twin_policy: GuardPolicy) -> None:
    recipes = seed_recipes(twin)
    scheme = (
        "mutation UpdateProfilePreferences($colorScheme: String!)"
        " { updateProfilePreferences(colorScheme: $colorScheme) { colorScheme } }"
    )

    def prefs(colorScheme: str, **more: str) -> SeedCall:
        variables = {"colorScheme": colorScheme, **more}
        body = {"operationName": "UpdateProfilePreferences", "query": scheme, "variables": variables}
        return SeedCall(method="POST", url="/graphql", body=body)

    prefs_recipe = SeedRecipe(
        kind="preferences",
        create=prefs("light"),
        id_path="data.updateProfilePreferences.colorScheme",
        teardown=prefs("system", fixture="{id}"),  # a variable the operation does not declare is ignored
    )
    _reconfigure(ctx, seed=SeedConfig(recipes=(prefs_recipe, recipes["unit"])))
    _review(ctx, twin_policy)
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    await _ok(browser.seed_setup, ctx, run_id, "unit")
    await _ok(browser.seed_setup, ctx, run_id, "preferences")
    unit, light = (fixtures.live(conn, run_id)[i].remote_id for i in (1, 0))
    assert twin.preferences["admin"]["colorScheme"] == light == "light"
    out = await _ok(browser.seed_teardown, ctx, run_id)
    assert out.splitlines() == [f"preferences {light}: TORN_DOWN", f"unit {unit}: TORN_DOWN"]
    assert unit not in twin.units and twin.preferences["admin"]["colorScheme"] == "system"


@BROWSER
async def test_abort_lists_the_fixtures_it_could_not_remove(ctx: Ctx, twin: Twin) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    stuck = SeedCall(method="POST", url=DENY_HTTP.path.replace("*", "undo") + "/{id}")  # the deny list refuses it
    recipe = msgspec.structs.replace(seed_recipes(twin)["unit"], teardown=stuck)
    await env_seed.aenter(conn, recipe, "4242", ctx.config.app.base_url, run_id)
    out = await _ok(browser.run_abort, ctx, run_id, "the test is over")
    assert "unit 4242: ORPHANED" in out and "remove it by hand" in out and "/api/commands/undo/4242" in out
    run = runs.get(conn, run_id)
    assert run is not None and run.status is RunStatus.ABORTED


def _review(ctx: Ctx, twin_policy: GuardPolicy) -> None:
    reviewed = msgspec.structs.replace(twin_policy, deny=msgspec.structs.replace(twin_policy.deny, reviewed_ms=1))
    (ctx.argus_dir / "guard_policy.json").write_bytes(msgspec.json.encode(reviewed))


@BROWSER
async def test_the_probe_command_aims_boundary_inputs_at_the_pages_constraints(
    ctx: Ctx, twin: Twin, twin_policy: GuardPolicy
) -> None:
    _review(ctx, twin_policy)
    run_id, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    before = twin.units[LIVE_UNIT]["settings"]["airflowLimit"]
    await _ok(browser.browser_goto, ctx, lease, f"/devices/units/{LIVE_UNIT}/settings")
    frame = (await (await browser.runtime_for(ctx).pool()).get(lease).page()).frame_locator("#module-main")
    await frame.get_by_test_id("UnitSettings-edit-button").click()
    await frame.get_by_test_id("UnitSettings-save-button").click()  # captures the UpdateUnitSettings call
    await frame.get_by_test_id("Toast-message-display").filter(has_text="Settings saved").wait_for()
    out = await _ok(browser.probe, ctx, lease, "boundary_inputs", "UpdateUnitSettings")
    assert "probe boundary_inputs: ran" in out and "AirflowLimit = 201 (max 200) was accepted" in out, out
    await _ok(browser.seed_teardown, ctx, run_id)
    assert twin.units[LIVE_UNIT]["settings"]["airflowLimit"] == before


NEVER = "new Promise(() => {})"  # a script that never settles


@BROWSER
async def test_a_command_that_never_settles_times_out_and_frees_the_lease(ctx: Ctx) -> None:
    rt = browser.runtime_for(ctx, command_s=30.0)  # setup gets room on a slow CI runner
    _, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    await _ok(browser.browser_goto, ctx, lease, UNITS)
    rt.command_s = 1.0
    async with asyncio.timeout(10):
        r = await _call(browser.browser_eval, ctx, lease, NEVER)
        assert r.exit == EXIT_FAILED and "did not finish within 1 s" in r.err, r.err
        assert rt.fails[lease] == 1  # counts towards the breaker
        assert "42" in await _ok(browser.browser_eval, ctx, lease, "6 * 7")  # the lease's lock is free again


@BROWSER
async def test_stopping_the_sessions_ends_a_command_in_flight_and_refuses_new_ones(ctx: Ctx) -> None:
    _, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    await _ok(browser.browser_goto, ctx, lease, UNITS)
    rt = browser.runtime_for(ctx)
    hung = asyncio.ensure_future(_call(browser.browser_eval, ctx, lease, NEVER))
    await asyncio.sleep(0.3)
    async with asyncio.timeout(10):
        await rt.stop_sessions()
        assert (await hung).exit == EXIT_FAILED
    assert not rt.sessions and lease not in (await rt.pool()).leases()
    r = await _call(browser.browser_goto, ctx, lease, UNITS)
    assert r.exit == EXIT_FAILED and "stopping" in r.err and not rt.sessions


@BROWSER
async def test_a_session_that_fails_to_open_leaks_no_context_and_its_lock_is_reaped(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    rt = browser.runtime_for(ctx)

    def boom(*_: object, **__: object) -> None:
        raise RuntimeError("monitors failed to attach")

    monkeypatch.setattr(monitors, "attach", boom)
    with pytest.raises(RuntimeError, match="attach"):
        await rt.command(lease, "snapshot")
    assert lease not in rt.sessions and lease not in (await rt.pool()).leases()
    leases.release(ctx.db(), lease, reason="test")
    await rt.drop_dead(now_ms())
    assert lease not in rt._locks


@BROWSER
async def test_drop_dead_closes_the_sessions_of_dead_leases(ctx: Ctx) -> None:
    _, claims = await _dispatched(ctx)
    live, dead = claims[UNITS].lease_id, claims[ZONE_REPORTS].lease_id
    await _ok(browser.browser_goto, ctx, live, UNITS)
    await _ok(browser.browser_goto, ctx, dead, ZONE_REPORTS)
    rt = browser.runtime_for(ctx)
    assert await rt.drop_dead(now_ms()) == []
    leases.release(ctx.db(), dead, reason="test")
    assert await rt.drop_dead(now_ms()) == [dead]
    assert sorted(rt.sessions) == [live] and dead not in (await rt.pool()).leases()


@BROWSER
async def test_finish_stores_the_lease_steps_as_criteria_macros_and_closes_the_session(ctx: Ctx) -> None:
    _, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    await _ok(browser.browser_goto, ctx, lease, UNITS)
    rt = browser.runtime_for(ctx)
    await rt.finish(lease, {f"ac:DEMO-7:AC-{2}": None}, source_run="run_x")
    macro = navigation.macro_by_name(ctx.db(), f"ac:DEMO-7:AC-{2}")
    assert macro is not None and [s.target for s in macro.steps] == [UNITS]
    assert lease not in rt.sessions and lease not in (await rt.pool()).leases()
    await rt.finish("lease_never_used", {f"ac:DEMO-7:AC-{1}": None}, source_run="run_x")  # no session: nothing to store
    assert navigation.macro_by_name(ctx.db(), f"ac:DEMO-7:AC-{1}") is None


@BROWSER
async def test_auth_login_signs_in_through_a_callback_and_auth_status_checks_it(
    ctx: Ctx, capsys: pytest.CaptureFixture[str]
) -> None:
    browser.runtime_for(ctx, waiter=ScriptedSignIn(click_sign_in("readonly")))
    ctx.vault.delete("login")
    before = await _call(browser.auth_status, ctx)
    assert before.exit == EXIT_FAILED and "not signed in" in before.out
    assert "close the window when the app has loaded" in before.out  # the next step says how sign-in ends
    out = await _ok(browser.auth_login, ctx)
    lines = out.splitlines()
    assert lines[0] == "window closed; visiting the app's origins in the background (no new window)"
    assert [f"{o}: signed in (HTTP 200)" for o in ctx.config.auth.origins] == lines[2:6]  # checked, really
    assert "cookies: 127.0.0.1 session only (0 cookies ending within 2 min skipped)" in lines and "suggested" not in out
    assert lines[-2].startswith("argus keeps the profile warm until ") and "headless" not in out
    assert "login" in ctx.vault.names() and (ctx.profile / "Default").is_dir()
    out = await _ok(browser.auth_status, ctx)
    assert "signed in" in out and "signed out" not in out and "not signed in" not in out
    skipped = "(0 cookies ending within 2 min skipped)"
    assert f"cookies: 127.0.0.1 session only {skipped}; argus keeps the profile warm until " in out
    raw_json = await _ok(browser.auth_status, ctx, "--json")
    parsed = msgspec.json.decode(raw_json, type=AuthStatus)
    assert parsed.signed_in and len(parsed.checks) == 4
    log = capsys.readouterr().err  # the daemon's stderr is .argus/daemon.log
    assert "argusd: session:" in log and "127.0.0.1" in log
    state = json.loads(ctx.vault.get("login"))
    assert not [c["value"] for c in state["cookies"] if c["value"] in log], "a cookie value reached the log"


@BROWSER
async def test_auth_status_exits_non_zero_for_a_signed_out_session(ctx: Ctx) -> None:
    ctx.vault.put("login", json.dumps({"cookies": [], "origins": []}).encode())
    r = await _call(browser.auth_status, ctx)
    assert r.exit == EXIT_FAILED and "signed out (HTTP 302" in r.out
    assert "cookies: 127.0.0.1 none" in r.out


@BROWSER
async def test_auth_status_says_a_sign_in_is_in_progress(ctx: Ctx) -> None:
    go, waiting = asyncio.Event(), asyncio.Event()

    async def slow_person(page: Page) -> None:
        waiting.set()  # the sign-in window is open
        await go.wait()
        await _signs_in_and_closes(page)

    browser.runtime_for(ctx, waiter=ScriptedSignIn(slow_person, wait_close=True))
    login = asyncio.ensure_future(_call(browser.auth_login, ctx))
    await asyncio.wait_for(waiting.wait(), 10)
    during = await _call(browser.auth_status, ctx)
    assert during.exit == EXIT_FAILED
    assert during.out == "sign-in in progress: close the browser window to finish\n"
    again = await _call(browser.auth_login, ctx)
    assert again.exit == EXIT_FAILED and "already in progress" in again.err
    go.set()
    assert (await login).exit == 0
    assert (await _call(browser.auth_status, ctx)).exit == 0


@BROWSER
async def test_auth_login_says_when_the_check_does_not_fit_and_suggests_one(ctx: Ctx, twin_ws: WorkspaceConfig) -> None:
    """A work PC's SSO app: `auth login` said "signed in" without checking. Its check now runs; when it does not
    say signed in, a GET the app made during sign-in that answers 2xx with the session and a redirect to sign-in
    without one is suggested. config.toml is left alone."""
    auth = msgspec.structs.replace(twin_ws.auth, check_path="/api/no-such-path")  # the twin answers it 404
    (ctx.argus_dir / "config.toml").write_text(tw.config_toml(msgspec.structs.replace(ctx.config, auth=auth)))
    before = (ctx.argus_dir / "config.toml").read_bytes()
    browser.runtime_for(ctx, waiter=ScriptedSignIn(click_sign_in("readonly")))
    r = await _call(browser.auth_login, ctx)
    assert r.exit == EXIT_FAILED and f"{auth.origins[0]}: check failed: 404" in r.out
    assert 'suggested: [auth] check_path = "/me"' in r.out  # the shell's: 200 signed in, 302 to sign-in without
    assert r.out.splitlines()[-1] == "next: set [auth] check_path in .argus/config.toml, then argus auth status"
    assert (ctx.argus_dir / "config.toml").read_bytes() == before and "login" in ctx.vault.names()


@BROWSER
async def test_auth_login_names_the_hosts_it_refused_writes_to(ctx: Ctx, twin: Twin, twin_policy: GuardPolicy) -> None:
    """The sign-in host missing from auth_hosts: the person's sign-in POST is refused, they give up and close the
    window on the sign-in page, and auth login says which host to add."""
    policy = msgspec.structs.replace(twin_policy, auth_hosts=())
    (ctx.argus_dir / "guard_policy.json").write_bytes(msgspec.json.encode(policy))

    async def gives_up(page: Page) -> None:
        beacon = "fetch('http://127.0.0.1:9/collect', {method: 'POST', body: 'x', mode: 'no-cors'}).catch(() => 0)"
        await page.evaluate(beacon)  # a telemetry beacon: a background write, never a host to add
        await _fill_login(page, "readonly")
        await page.wait_for_timeout(300)
        await page.close()

    browser.runtime_for(ctx, waiter=ScriptedSignIn(gives_up, wait_close=True))
    r = await _call(browser.auth_login, ctx)
    login = f"127.0.0.1:{twin.ports['login']}"
    assert r.exit == EXIT_FAILED and "closed before signing in" in r.err
    assert f"POST to {login} refused: add {login} to [app] auth_hosts" in r.err
    assert "/login" not in r.err  # the host only, never the path
    assert "ignored: 1 background writes to 127.0.0.1:9 (telemetry and the like are never sent)" in r.err
    assert "add 127.0.0.1:9" not in r.err


@BROWSER
async def test_the_hub_keeps_a_signed_in_profile_warm_then_lets_it_cool(ctx: Ctx) -> None:
    rt = browser.runtime_for(ctx, waiter=ScriptedSignIn(click_sign_in("readonly")))
    await _ok(browser.auth_login, ctx)
    now = time.monotonic()
    assert rt.warm(now)
    ctx.vault.put("login", b"{}")  # the keep-alive must write the state over this
    await rt.keep_warm(now + 1)  # too soon for a keep-alive
    assert ctx.vault.get("login") == b"{}"
    await rt.keep_warm(now + KEEP_ALIVE_S + 2)
    state = json.loads(ctx.vault.get("login"))
    assert {"idp_sid", "app_sid"} <= {c["name"] for c in state["cookies"]}
    later = now + ctx.config.auth.keep_warm_hours * 3600 + 1  # no sign-in or use since: it cools down
    assert rt.warm(later) is False
    await rt.keep_warm(later)
    assert (await rt.pool()).warm() is False


@BROWSER
async def test_a_keep_alive_reopens_a_profile_whose_browser_closed_and_never_raises(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt = browser.runtime_for(ctx, waiter=ScriptedSignIn(click_sign_in("readonly")))
    await _ok(browser.auth_login, ctx)
    pool, lines, now = await rt.pool(), list[str](), time.monotonic()
    monkeypatch.setattr(rt.auth, "_log", lines.append)
    real, calls = pool._keep, list[str]()

    async def closes_first(origins: object, state: object) -> object:
        calls.append("tick")
        if len(calls) == 1:  # the browser goes away mid-tick
            assert pool._warm is not None
            await pool._warm.context.close()
            raise PlaywrightError("Target page, context or browser has been closed")
        return await real(origins, state)  # type: ignore[arg-type]

    monkeypatch.setattr(pool, "_keep", closes_first)
    ctx.vault.put("login", ctx.vault.get("login"))
    await rt.keep_warm(now + KEEP_ALIVE_S + 2)
    assert calls == ["tick", "tick"] and pool.warm()
    assert any("kept alive" in line for line in lines), lines
    assert await rt.auth.refresh()

    async def fails(origins: object, state: object) -> object:
        raise PlaywrightError("Timeout 30000ms exceeded")

    monkeypatch.setattr(pool, "_keep", fails)
    before = ctx.vault.get("login")
    await rt.keep_warm(now + 2 * KEEP_ALIVE_S + 4)  # an error stays in the log; the watchdog goes on
    assert ctx.vault.get("login") == before and pool.warm()
    assert "keep-alive failed (Error)" in lines[-1]
    assert not await rt.auth.refresh()


@BROWSER
async def test_a_session_the_server_ended_cools_the_profile_and_keeps_the_vault(ctx: Ctx, twin: Twin) -> None:
    rt = browser.runtime_for(ctx, waiter=ScriptedSignIn(click_sign_in("readonly")))
    others = set(twin.sessions), set(twin.idp_sessions)  # the shared twin's other sign-ins stay valid
    await _ok(browser.auth_login, ctx)
    pool, lines, now = await rt.pool(), list[str](), time.monotonic()
    assert isinstance(rt.auth, Auth)
    rt.auth._log = lines.append
    used = pool.used
    before = ctx.vault.get("login")
    for sid in set(twin.sessions) - others[0]:  # the server ends this sign-in; the browser's cookies live on
        twin.patch("sessions", sid, None)
    for sid in set(twin.idp_sessions) - others[1]:
        twin.patch("idpSessions", sid, None)
    await rt.keep_warm(now + KEEP_ALIVE_S + 2)
    assert ctx.vault.get("login") == before, "no signed-out state over the saved one"
    assert pool.warm() is False and pool.used == used, "the check does not count as use"
    assert "the server ended its session; run `argus auth login`" in lines[-1]


def _route_params(ctx: Ctx, params: dict[str, str]) -> None:
    """The workspace's config with these [app.route_params] only."""
    cfg = ctx.config
    app = msgspec.structs.replace(cfg.app, route_params=dict(params))
    (ctx.argus_dir / "config.toml").write_text(tw.config_toml(msgspec.structs.replace(cfg, app=app)), encoding="utf-8")
    ctx.__dict__.pop("config", None)


@BROWSER
async def test_the_prepass_learns_a_route_value_from_a_link_on_the_page_above(ctx: Ctx) -> None:
    """No [app.route_params]: the users list's links (inside its module frame) give :userId a real value; without
    one the check would end on "no value for :userId"."""
    _route_params(ctx, {})
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, "/admin/users/usr-01")
    assert page_id is not None
    task = PageTask(
        run_id=run_id,
        page_id=page_id,
        route="/admin/users/:userId",
        build="a",
    )
    outcome = await browser.runtime_for(ctx).page_check(task)
    assert outcome.result is not PrepassResult.ERROR, outcome.error
    rows = conn.execute("SELECT source, path, detail FROM route_values WHERE route_pattern = '/admin/users/:userId'")
    got = {src: (path.rpartition("/")[0], detail) for src, path, detail in rows}
    # what opened it was a link on /admin/users; the user's page links to itself too, and the newest link is kept
    assert got["link"][0] == "/admin/users" and got["link"][1].startswith("a link on /admin/users"), got
    assert got["visited"] == ("/admin/users", "seen in browser")  # and the page it opened, kept first from now on
    assert route_values.learned(conn)["/admin/users/:userId"][1] == "visited"


@BROWSER
async def test_a_planned_page_the_app_does_not_serve_is_an_error_never_clean(ctx: Ctx) -> None:
    """A page planned on a URL the app answers 404 for is an error with the reason; with no link to it on the page
    above, the error says so."""
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, UNITS)
    assert page_id is not None
    task = PageTask(
        run_id=run_id,
        page_id=page_id,
        route=f"{UNITS}/archive",
        build="a",
    )
    outcome = await browser.runtime_for(ctx).page_check(task)
    assert outcome.result is PrepassResult.ERROR and "No current route declaration" in outcome.error
    # Declare a real route in the index to exercise the separate runtime 404 fallback.
    archive = pages.ensure_page(conn, task.route)
    conn.execute("INSERT INTO page_nodes SELECT ?,node_id FROM page_nodes WHERE page_id=?", (archive, page_id))
    outcome = await browser.runtime_for(ctx).page_check(task)
    assert outcome.result is PrepassResult.ERROR and outcome.evidence_cas
    # a single-page app answers every path 200: its own "Not found" page says it
    assert outcome.error == f"{UNITS}/archive was not found (the page says 'Not found'); no link to it on {UNITS}", (
        outcome.error
    )


@BROWSER
async def test_a_frame_whose_heading_says_not_found_reads_as_not_found(pool: Pool) -> None:
    context, _ = await pool.context()
    try:
        page = await context.new_page()
        await page.set_content("<h1>Catalog</h1><iframe srcdoc='<h2>Page not found</h2>'></iframe>")
        await page.wait_for_timeout(100)
        assert await reach.not_found(page, None) == "the page says 'Page not found'"
        await page.set_content("<h1>Members</h1><p>No members found</p>")
        assert await reach.not_found(page, None) == ""
    finally:
        await context.close()


@BROWSER
async def test_the_prepass_opens_no_route_whose_parts_have_no_value_unless_a_macro_reaches_it(ctx: Ctx) -> None:
    """Every ':name' part was once filled in with 1: a page that loaded for it passed as the real one, and its
    impacted-page obligation was verified."""
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    overview = f"/devices/units/{LIVE_UNIT}/overview"
    page_id = pages.page_for_path(conn, overview)
    assert page_id is not None
    rt = browser.runtime_for(ctx)
    known = PageTask(
        run_id=run_id,
        page_id=page_id,
        route=UNIT_PAGE,
        build="a",
    )
    assert (await rt.page_check(known)).result is not PrepassResult.ERROR, "[app] route_params gives unitId, tabId"

    unset = msgspec.structs.replace(known, route=f"{UNIT_PAGE}/:widgetId")
    outcome = await rt.page_check(unset)
    assert outcome.result is PrepassResult.ERROR and not outcome.hits and not outcome.trace_ids, "nothing was loaded"
    assert outcome.error == (
        f"no value for :widgetId: no URL visited, no link on {UNITS} and no URL in the ticket names one;"
        " set it under [app.route_params]"
    ), outcome.error

    step = MacroStep(op=MacroOp.GOTO, target=overview)
    with db.write(conn):
        navigation.save_macro(
            conn, NavMacro(name="open-unit", target_page_id=page_id, steps=(step,)), source_run=run_id
        )
    reached = await rt.page_check(msgspec.structs.replace(unset, macro="open-unit"))
    assert reached.result is PrepassResult.ERROR, "the macro reached the unit, not its widget"
    assert (await rt.page_check(msgspec.structs.replace(known, macro="open-unit"))).result is not PrepassResult.ERROR


@BROWSER
async def test_a_section_page_check_skips_nav_resilience_and_keeps_the_other_checks(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    with db.write(conn):
        section = pages.ensure_page(conn, f"{UNITS}#save-current-view")
    units = pages.page_for_path(conn, UNITS)
    assert units is not None
    ran: list[str] = []

    def spy(module: object, name: str) -> None:
        real = getattr(module, name)

        def call(*a: object, **kw: object) -> object:
            ran.append(name)
            return real(*a, **kw)

        monkeypatch.setattr(module, name, call)

    for name in ("perceptual_diff", "wcag"):
        spy(audits, name)
    for name in runtime.PREPASS_PROBES:
        spy(probes, name)
    with db.write(conn):
        navigation.save_locator(
            conn,
            Locator(
                page_id=units,
                intent="open view dialog",
                frame_chain="#module-main",
                test_id="SharedViewsButtonGroup-create-button",
            ),
            "a",
            run_id=run_id,
        )
        navigation.save_macro(
            conn,
            NavMacro(
                name="view dialog",
                target_page_id=section,
                steps=(
                    MacroStep(op=MacroOp.GOTO, target=UNITS),
                    MacroStep(op=MacroOp.CLICK, target="open view dialog"),
                    MacroStep(op=MacroOp.WAIT, value="Save current view"),
                ),
                assert_text="Save current view",
            ),
            source_run=run_id,
        )
    for page_id, route in ((section, f"{UNITS}#save-current-view"), (units, UNITS)):
        task = PageTask(
            run_id=run_id,
            page_id=page_id,
            route=route,
            build="a",
            macro="view dialog" if page_id == section else None,
        )
        outcome = await browser.runtime_for(ctx).page_check(task)
        assert outcome.result is not PrepassResult.ERROR and not outcome.auth_expired, outcome
    assert ran == [
        *(
            "perceptual_diff",
            "wcag",
        ),  # the Section: no URL of its own to reload
        *(
            "perceptual_diff",
            "wcag",
            "nav_resilience",
        ),
    ]


@BROWSER
async def test_wcag_findings_a_page_starts_with_are_its_baseline_and_only_new_ones_are_news(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, UNITS)
    assert page_id is not None
    planted = ["<button class='argus-a'></button>"]
    real = audits.wcag

    async def wcag(page: Page) -> list[audits.Finding]:
        await page.evaluate("h => document.body.insertAdjacentHTML('beforeend', h)", "".join(planted))
        return await real(page)

    monkeypatch.setattr(audits, "wcag", wcag)
    rt = browser.runtime_for(ctx)
    task = PageTask(
        run_id=run_id,
        page_id=page_id,
        route=UNITS,
        build="a",
    )
    outcomes = [await rt.page_check(task), await rt.page_check(task)]
    planted.append("<input class='argus-b'>")
    outcomes.append(await rt.page_check(task))
    wcag_hits = [[h for h in o.hits if h.kind is SignalKind.WCAG] for o in outcomes]
    assert wcag_hits[0] == wcag_hits[1] == [], "the first look is the baseline; the same findings again are not news"
    assert [o.result for o in outcomes] == [PrepassResult.CLEAN, PrepassResult.CLEAN, PrepassResult.ANOMALY], outcomes
    assert len(wcag_hits[2]) == 1 and "argus-b" in wcag_hits[2][0].sig_key, wcag_hits[2]
    stored = signals.known_keys(conn, page_id, kinds=(SignalKind.WCAG,))
    assert any("argus-a" in k for _, k in stored), "the baseline finding is still stored, quietly"
    with db.write(conn):
        section = pages.ensure_page(conn, f"{UNITS}#side-panel")  # its findings are stored on its host page
    task = PageTask(
        run_id=run_id,
        page_id=section,
        route=f"{UNITS}#side-panel",
        build="a",
    )
    for _ in range(2):
        outcome = await rt.page_check(task)
        assert not [h for h in outcome.hits if h.kind is SignalKind.WCAG], "known on the host page: not news"


@BROWSER
async def test_a_page_looked_at_before_has_no_quiet_first_look(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    """A stored look of any key (an older capture version, an older login's) means the page was audited before:
    a WCAG finding not stored since is news, even on this key's first look."""
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, UNITS)
    assert page_id is not None
    with db.write(conn):
        signals.add_baseline(conn, page_id, "1440x900", ctx.cas.put(b"old look"), tenant="|admin")  # v1, unmasked
    real = audits.wcag

    async def wcag(page: Page) -> list[audits.Finding]:
        await page.evaluate("document.body.insertAdjacentHTML('beforeend', \"<button class='argus-new'></button>\")")
        return await real(page)

    monkeypatch.setattr(audits, "wcag", wcag)
    task = PageTask(
        run_id=run_id,
        page_id=page_id,
        route=UNITS,
        build="a",
    )
    outcome = await browser.runtime_for(ctx).page_check(task)
    assert [h for h in outcome.hits if h.kind is SignalKind.WCAG and "argus-new" in h.sig_key], outcome.hits


@BROWSER
async def test_a_changing_canvas_is_no_visual_drift(ctx: Ctx, monkeypatch: pytest.MonkeyPatch) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, UNITS)
    assert page_id is not None
    colors = iter(["black", "white"])
    real = audits.screenshot

    async def screenshot(page: Page) -> bytes:
        await page.evaluate(
            """color => { const c = document.createElement('canvas'); c.width = c.height = 400;
            c.style = 'position:fixed;top:0;left:0;z-index:9'; const g = c.getContext('2d');
            g.fillStyle = color; g.fillRect(0, 0, 400, 400); document.body.append(c); }""",
            next(colors),
        )
        return await real(page)

    monkeypatch.setattr(audits, "screenshot", screenshot)
    rt = browser.runtime_for(ctx)
    task = PageTask(
        run_id=run_id,
        page_id=page_id,
        route=UNITS,
        build="a",
    )
    for _ in range(2):
        outcome = await rt.page_check(task)
        assert not [h for h in outcome.hits if h.kind is SignalKind.VISUAL_DRIFT], outcome.hits


@BROWSER
async def test_each_tenant_keeps_its_own_visual_baseline(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, UNITS)
    assert page_id is not None
    rt = browser.runtime_for(ctx)

    def task(tenant: str) -> PageTask:
        return PageTask(run_id=run_id, page_id=page_id, route=UNITS, build="a", tenant=tenant)

    for tenant in ("north", "south", "north"):
        outcome = await rt.page_check(task(tenant))
        assert not [h for h in outcome.hits if h.kind is SignalKind.VISUAL_DRIFT], outcome
    looks = {get_baseline(conn, page_id, "1440x900", tenant=f"{t}|v3") for t in ("north", "south")}
    assert None not in looks and get_baseline(conn, page_id, "1440x900") is None


@BROWSER
async def test_a_page_check_that_lands_on_sign_in_reports_an_expired_sign_in(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, UNITS)
    assert page_id is not None
    rt = browser.runtime_for(ctx)
    task = PageTask(
        run_id=run_id,
        page_id=page_id,
        route=UNITS,
        build="a",
    )
    with rt.cached_states({"cookies": [], "origins": []}):  # admin, but with no sign-in state
        outcome = await rt.page_check(task)
        assert (outcome.result, outcome.auth_expired) == (PrepassResult.ERROR, True), outcome
        assert "sign-in" in outcome.error and len(outcome.evidence_cas) == 1 and not outcome.findings


@BROWSER
async def test_cached_states_decrypts_login_once_across_prepass_pages(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, UNITS)
    assert page_id is not None
    rt = browser.runtime_for(ctx)
    reads, real_state = list[str](), rt.auth.state

    def spy_state() -> object:
        reads.append("admin")
        return real_state()

    monkeypatch.setattr(rt.auth, "state", spy_state)
    task = PageTask(
        run_id=run_id,
        page_id=page_id,
        route=UNITS,
        build="a",
    )
    with rt.cached_states():
        await rt.page_check(task)
        await rt.page_check(task)
    assert reads == ["admin"]  # decrypted once across two pages
    await rt.page_check(task)
    assert reads == ["admin", "admin"]  # cache cleared after exiting cached_states()


@BROWSER
async def test_a_page_check_requires_an_explicit_assertion(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, UNITS)
    assert page_id is not None
    name = ac_macro_name(e2e.KEY, f"AC-{2}", "the units list shows every unit")
    with db.write(conn):
        step = MacroStep(op=MacroOp.GOTO, target=UNITS)
        navigation.save_macro(conn, NavMacro(name=name, target_page_id=page_id, steps=(step,)), source_run=run_id)
    task = PageTask(run_id=run_id, page_id=page_id, route=UNITS, build="a", ac_macros=(name,))
    outcome = await browser.runtime_for(ctx).page_check(task)
    assert not outcome.ac_passed
    with db.write(conn):
        wait = MacroStep(op=MacroOp.WAIT, value="Units")
        navigation.save_macro(conn, NavMacro(name, page_id, (step, wait), assert_text="Units"), source_run=run_id)
    outcome = await browser.runtime_for(ctx).page_check(task)
    assert outcome.ac_passed == {f"AC-{2}": "Units"}, outcome


async def _signs_in_and_closes(page: Page) -> None:
    tabs = page.context.pages
    await click_sign_in("readonly")(page)
    await page.close()
    assert tabs == [page]


async def _closes_on(page: Page, url: str | None) -> None:
    if url:
        await page.goto(url)
    await page.close()


@BROWSER
async def test_auth_login_waits_for_the_window_to_close_then_saves_every_origin(ctx: Ctx) -> None:
    browser.runtime_for(ctx, waiter=ScriptedSignIn(_signs_in_and_closes, wait_close=True))
    ctx.vault.delete("login")
    await _ok(browser.auth_login, ctx)
    assert ctx.browser is not None
    await ctx.browser.close()
    ctx.browser = None  # rebuild the daemon runtime from the workspace
    out = await _ok(browser.auth_status, ctx)  # the shell's and each module's origin
    assert "signed in" in out and "signed out" not in out and "not signed in" not in out


@BROWSER
@pytest.mark.parametrize("url", [None, "about:blank"])  # closed on the sign-in screen, or on a blank page
async def test_auth_login_refuses_a_window_closed_before_signing_in(ctx: Ctx, url: str | None) -> None:
    browser.runtime_for(ctx, waiter=ScriptedSignIn(lambda page: _closes_on(page, url), wait_close=True))
    ctx.vault.delete("login")
    r = await _call(browser.auth_login, ctx)
    assert r.exit == EXIT_FAILED and "closed before signing in" in r.err
    assert "login" not in ctx.vault.names()


@BROWSER
async def test_auth_login_gives_up_when_the_window_stays_open(ctx: Ctx) -> None:
    browser.runtime_for(ctx, waiter=ScriptedSignIn(click_sign_in("readonly"), wait_close=True, timeout_s=0.5))
    ctx.vault.delete("login")
    r = await _call(browser.auth_login, ctx)
    assert r.exit == EXIT_FAILED and "not closed within 0.5 s" in r.err
    assert "login" not in ctx.vault.names()


@BROWSER
async def test_policy_reload_on_a_running_hub(ctx: Ctx) -> None:
    run_id, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    await _ok(browser.browser_goto, ctx, lease, UNITS)
    # Update guard_policy.json on disk while the pool and session are already open: next command enforces it.
    pol_path = ctx.argus_dir / "guard_policy.json"
    pol = json.loads(pol_path.read_text(encoding="utf-8"))
    pol["deny"]["routes"] = [*pol["deny"]["routes"], TRANSFER]
    pol_path.write_text(json.dumps(pol), encoding="utf-8")
    out = await _ok(browser.browser_goto, ctx, lease, TRANSFER)
    assert "blocked" in out.lower() and TRANSFER in out
    assert (await _call(browser.probe, ctx, lease, "auth_matrix")).exit != 0
    # Explorer API traffic during the session recorded net.trace events for the Run's backend sweep.
    await browser.runtime_for(ctx).drop(lease)
    assert events.of_type(ctx.db(), NET_TRACE, run_id=run_id)


@BROWSER
async def test_failed_section_macro_in_prepass_reports_error_instead_of_baselining(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    with db.write(conn):
        section = pages.ensure_page(conn, f"{UNITS}#broken-tab")
        step = MacroStep(op=MacroOp.CLICK, target="no such intent")
        navigation.save_macro(
            conn,
            NavMacro(
                name="open-broken",
                target_page_id=section,
                steps=(step, MacroStep(op=MacroOp.WAIT, value="Broken tab")),
                assert_text="Broken tab",
            ),
            source_run=run_id,
        )
    task = PageTask(run_id=run_id, page_id=section, route=f"{UNITS}#broken-tab", build="a", macro="open-broken")
    outcome = await browser.runtime_for(ctx).page_check(task)
    assert outcome.result is PrepassResult.ERROR and "open-broken" in outcome.error
    assert get_baseline(conn, section, "1440x900", tenant="|v3") is None


@BROWSER
async def test_a_keep_warm_tick_never_cools_a_leased_profile(ctx: Ctx) -> None:
    rt = browser.runtime_for(ctx, waiter=ScriptedSignIn(click_sign_in("admin")))
    await _ok(browser.auth_login, ctx)
    pool = await rt.pool()
    await pool.lease("during", rt.auth.state())
    later = time.monotonic() + ctx.config.auth.keep_warm_hours * 3600 + 1
    await rt.keep_warm(later)
    assert pool.warm()
    await pool.release("during")


@BROWSER
async def test_a_page_check_audits_its_page_before_a_criterion_macro_navigates_away(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    page_id = pages.page_for_path(conn, UNITS)
    assert page_id is not None
    name = ac_macro_name(e2e.KEY, f"AC-{3}", "the zone reports open")  # NaN, hydration, 390 px overflow
    with db.write(conn):
        step = MacroStep(op=MacroOp.GOTO, target=ZONE_REPORTS)
        navigation.save_macro(
            conn,
            NavMacro(
                name=name,
                target_page_id=page_id,
                steps=(step, MacroStep(op=MacroOp.WAIT, value="Zone reports")),
                assert_text="Zone reports",
            ),
            source_run=run_id,
        )
    task = PageTask(run_id=run_id, page_id=page_id, route=UNITS, build="a", ac_macros=(name,))
    outcome = await browser.runtime_for(ctx).page_check(task)
    assert not outcome.ac_passed
    audited = (SignalKind.BAD_TEXT, SignalKind.OVERFLOW, SignalKind.WCAG, SignalKind.VISUAL_DRIFT)
    assert not [h for h in outcome.hits if h.kind in audited], "the scan and audits looked at the units page"
    raised = {(h.kind, urlsplit(h.url).path) for h in outcome.hits}
    assert (SignalKind.HYDRATION, ZONE_REPORTS) in raised, "what the macro's page raised is still reported"
    look = conn.execute("SELECT build FROM visual_baselines WHERE page_id = ?", (page_id,)).fetchall()
    verified = conn.execute("SELECT verified_build FROM nav_macros WHERE name = ?", (name,)).fetchone()
    assert [r[0] for r in look] == ["a"] and verified[0] is None
    # Navigation must also reject a wrong landing and open the correct route.
    with db.write(conn):
        navigation.save_macro(conn, NavMacro(name, page_id, (step,)), source_run=run_id)
        navigation.record_replay(conn, name, True, "a")
    await browser.runtime_for(ctx).page_check(msgspec.structs.replace(task, macro=name, ac_macros=()))
    assert navigation.macro_for_page(conn, page_id, verified_only=True) is None


@BROWSER
async def test_a_page_check_or_reproduce_that_stops_early_still_settles_its_monitors(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    real, settled = monitors.attach, list[int]()

    def attach(*a: object, **kw: object) -> monitors.Monitor:
        mon = real(*a, **kw)  # type: ignore[arg-type]
        inner = mon.settle

        async def settle() -> None:
            await inner()
            settled.append(len(mon._tasks))

        monkeypatch.setattr(mon, "settle", settle)
        return mon

    monkeypatch.setattr(monitors, "attach", attach)
    conn = ctx.db()
    run_id, _ = await _dispatched(ctx)
    page_id = pages.page_for_path(conn, ZONE_REPORTS)
    assert page_id is not None
    rt = browser.runtime_for(ctx)
    task = PageTask(
        run_id=run_id,
        page_id=page_id,
        route=ZONE_REPORTS,
        build="a",
    )
    with rt.cached_states({"cookies": [], "origins": []}):  # no sign-in state: it ends on sign-in
        assert (await rt.page_check(task)).auth_expired and settled == [0]
    with db.write(conn):
        bug_id = triage.observe(conn, run_id, e2e.NAN, own_change=False, page_id=page_id, actor="prepass")
    plan = ReproPlan(
        run_id=run_id,
        bug_id=bug_id,
        build="a",
        page_id=page_id,
        steps=(
            MacroStep(op=MacroOp.GOTO, target=ZONE_REPORTS),  # its hydration error records as the next step fails
            MacroStep(op=MacroOp.CLICK, target="no such intent"),
        ),
        expect_texts=("NaN",),
    )
    again, why, _ = await browser.runtime_for(ctx).reproduce(plan)
    assert again is None and why.startswith("the step `click no such intent` failed: no locator for intent")
    assert settled == [0, 0]
    bare = msgspec.structs.replace(plan, expect_texts=())
    assert (await browser.runtime_for(ctx).reproduce(bare))[1].startswith("nothing was recorded to look for")


@BROWSER
async def test_a_command_that_unwinds_after_its_lease_is_dropped_leaves_no_failure_count(ctx: Ctx) -> None:
    _, claims = await _dispatched(ctx)
    lease = claims[UNITS].lease_id
    await _ok(browser.browser_goto, ctx, lease, UNITS)
    rt = browser.runtime_for(ctx)
    hung = asyncio.ensure_future(_call(browser.browser_eval, ctx, lease, NEVER))
    await asyncio.sleep(0.3)
    leases.release(ctx.db(), lease, reason="test")  # the lease expires mid-command
    async with asyncio.timeout(10):
        assert await rt.drop_dead(now_ms()) == [lease]
        assert (await hung).exit == EXIT_FAILED  # its page closed under it
    assert lease not in rt.fails
    rt.fails["lease_gone"] = 1  # a count with no session or lock left
    assert await rt.drop_dead(now_ms()) == ["lease_gone"] and not rt.fails


@BROWSER
async def test_an_explorer_finds_the_data_a_criterion_needs_and_records_it(ctx: Ctx, acli: Path) -> None:
    """Finding a Fault unit cannot establish an outcome inferred from an unrelated assignment."""
    ticket = json.loads(json.dumps(tw.TICKET))
    ac3 = f"AC-{3}"
    ticket["fields"]["description"] += f"\n{ac3[:2]}3: a unit with status Fault is listed on {UNITS}"
    (acli / f"{tw.KEY}.json").write_text(json.dumps(ticket), encoding="utf-8")
    conn = ctx.db()
    run_id, _ = await _dispatched(ctx)
    lease = next(p.lease_id for p in run_pages.for_run(conn, run_id) if p.step == ac3)
    assert lease is not None
    await _ok(browser.browser_goto, ctx, lease, UNITS, "--lookup")
    assert (await _call(browser.browser_eval, ctx, lease, "document.title")).exit == EXIT_FAILED
    await _ok(browser.browser_click, ctx, lease, tw.ref(await _frame_snapshot(ctx, lease), r'button "Fault"'))
    await _ok(browser.browser_wait, ctx, lease, "1 shown")  # the check: the filter left one unit
    shown = await _frame_snapshot(ctx, lease)
    found = re.search(r"/url: (/devices/units/[^/\s]+/overview)", shown)
    assert found and found[1] == "/devices/units/unit-fault-07/overview", shown
    (ac,) = [o for o in coverage.for_run(conn, run_id) if o.ref == ac3]
    record = [lease, "--done", "--verified", str(ac.obligation_id), "--checked", "the Fault filter lists one unit"]
    link = re.search(r'link "([^"]+)" \[ref=(\w+)\][^\n]*\n\s*- /url: ' + found[1], shown)
    assert link, shown
    await _ok(
        browser.browser_wait,
        ctx,
        lease,
        "Status: Fault",
        "--scope",
        tw.ref(shown, r'paragraph(?= \[ref=\w+\]: "Status: Fault")'),
    )
    await _ok(browser.browser_wait, ctx, lease, link[1], "--scope", link[2])
    record += ["--expected", link[1], "--assert-text", f"{ac3}={link[1]}"]
    fact = {
        "ac": ac3,
        "kind": "rule",
        "note": "Read the active organization and status",
        "sources": [["web", "apps/main/src/devices/UnitsListPage.tsx", 56]],
    }
    with pytest.raises(ValueError, match="rendering screen"):
        research.save(conn, json.dumps([fact]), {ac3: ac.text}, tw.KEY)
    record += ["--rule", "Status=Fault"]
    assert "--data" in invoke(cmd_run.run_record_page, ctx, record).err
    used = ["--data", f"{ac3}={found[1]}", "--found-by", f"{ac3}=units list, status filter Fault"]
    r = invoke(cmd_run.run_record_page, ctx, [*record, *used])
    # The organization assignment at line 56 cannot predict a matching row's label.
    assert r.exit == 1 and "unsupported setting rule" in r.err, r.out + r.err
    assert run_pages.live_lease(conn, lease, now_ms())
    assert not [e for e in events.of_type(conn, leases.RECORDED, run_id=run_id) if e.payload["lease_id"] == lease]
    r = invoke(cmd_run.run_record_page, ctx, [lease, "--done", "--missing", "unsupported setting rule"])
    assert r.exit == 0 and "another try is queued" in r.out
    assert next(o for o in coverage.for_run(conn, run_id) if o.ref == ac3).status is ObligationStatus.OPEN
    (ev,) = [e for e in events.of_type(conn, leases.RECORDED, run_id=run_id) if e.payload["lease_id"] == lease]
    assert ev.payload["retry"] == {str(ac.obligation_id): "unsupported setting rule"}
    assert route_values.learned(conn)[UNIT_PAGE][1] != "discovered"


@BROWSER
async def test_source_confirmed_tenant_persists_across_leases(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, claims = await _dispatched(ctx)
    cfg = ctx.config
    updated = msgspec.structs.replace(cfg, app=msgspec.structs.replace(cfg.app, qa_tenant_id="org-utc"))
    (ctx.argus_dir / "config.toml").write_text(tw.config_toml(updated))
    selector = "TopNav-orgSwitcher-select"
    sources = [["web", "apps/shell/src/ShellStore.ts", i] for i in (24, 97, 98, 129)]
    sources += [
        ["web", "apps/main/src/graphql/documents.ts", i]
        for i, line in enumerate((ctx.workspace / "web/apps/main/src/graphql/documents.ts").read_text().splitlines(), 1)
        if "query Units(" in line
    ]
    sources.append(["web", "apps/shell/src/apollo.ts", 23])
    agency = {
        "key": "atlasActiveOrg",
        "storage": ["localStorage"],
        "path": "/graphql",
        "operation": "Units",
        "field": "organizationId",
    }
    fact = {"kind": "tenant", "note": selector, "sources": sources, "agency": agency}
    with pytest.raises(ValueError, match="root field"):
        research.save(conn, json.dumps([fact]), {})
    repo, file, line_no = sources[-2]
    sources.append([repo, file, int(str(line_no)) + 1])
    research.save(conn, json.dumps([fact]), {})
    rt = browser.runtime_for(ctx)
    assert isinstance(rt.driver, runtime.PoolDriver)
    async with rt.driver.fresh(run_id) as lease:
        await rt.driver.tenant(lease, run_id, prepare=True)
        assert await (await lease.page()).get_by_test_id(selector).input_value() == "org-utc"
    lease_id = claims[UNITS].lease_id
    await _ok(browser.browser_goto, ctx, lease_id, UNITS, "--lookup")
    page = await (await rt.pool()).get(lease_id).page()
    assert await page.get_by_test_id(selector).input_value() == "org-utc"
    await page.get_by_test_id(selector).select_option(value="org-central")
    net = (await rt.pool()).get(lease_id).network
    await net.idle()
    assert net.lookup.failures["conflicting agency"]


@BROWSER
async def test_redirect_must_be_listed_for_the_leased_root(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, claims = await _dispatched(ctx)
    root = pages.ensure_page(conn, "/")
    task = PageTask(run_id=run_id, page_id=root, route="/", build="a")
    rt = browser.runtime_for(ctx)
    assert "redirected" in (await rt.page_check(task)).error
    cfg = ctx.config
    app = msgspec.structs.replace(cfg.app, expected_redirects=(Redirect(source="/", destination=UNITS),))
    (ctx.argus_dir / "config.toml").write_text(tw.config_toml(msgspec.structs.replace(cfg, app=app)))
    assert (await rt.page_check(task)).result is not PrepassResult.ERROR
    lease = claims[UNITS].lease_id
    await _ok(browser.browser_goto, ctx, lease, "/", "--lookup")
    assert rt.reached(lease) == (claims[UNITS].page_id, UNITS)
    await _ok(browser.browser_goto, ctx, lease, UNITS)
    assert rt.reached(lease) == (claims[UNITS].page_id, UNITS)


@BROWSER
async def test_lookup_survives_batch_reopening_and_retry(ctx: Ctx) -> None:
    rid, claims = await _dispatched(ctx)
    rt = browser.runtime_for(ctx)
    conn = ctx.db()
    page = claims[UNITS]
    lease = page.lease_id
    assert not conn.execute("SELECT 1 FROM lookup_leases WHERE lease_id=?", (lease,)).fetchone()
    await _ok(browser.browser_goto, ctx, lease, UNITS, "--lookup")
    steps = [{"op": "goto", "target": ZONE_REPORTS}, {"op": "wait", "value": "Zone reports"}]
    batch = await _batch(ctx, lease, steps)
    assert "2 of 2" in batch.out, batch.err
    recorded = [e for e in events.of_type(conn, BROWSER_STEP, run_id=rid) if e.payload["lease_id"] == lease]
    assert recorded[0].payload["path"] == UNITS
    assert recorded[-1].payload["frame"] == ZONE_REPORTS
    await rt.drop(lease)
    assert (await _call(browser.browser_eval, ctx, lease, "document.title")).exit == EXIT_FAILED
    await rt.drop(lease)
    leases.release(conn, lease, reason="resume")
    again = leases.claim(conn, rid, max_explorers=8)
    assert again and again.page_id == page.page_id
    assert (await _call(browser.browser_eval, ctx, again.lease_id, "document.title")).exit == EXIT_FAILED
