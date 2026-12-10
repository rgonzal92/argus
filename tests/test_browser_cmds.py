"""The daemon's browser commands (surface/browser.py), called in-process on a temp workspace over the synthetic
twin: browser verbs on a live lease log their steps (a secret fill masked), a lease that is not live is refused,
five failures in a row trip the lease's breaker, `run prepass` takes a planned Run to DISPATCHED and resumes after
--max-s, `bug reverify` confirms a bug whose expected text recurs, `run abort` tears down a seeded fixture, the
watchdog's drop_dead closes sessions of dead leases, and `auth login` signs in through a callback, never a person.
`env_report` (surface/envcheck.py) is checked without a browser.

The workspace holds the twin's config and policy, a copy of the e2e module's code map over git copies of the twin's
sources, and the twin's personas in the vault. Skips without Chrome or Edge, like twin_browser, and fails instead
under ARGUS_REQUIRE_BROWSER=1."""

import json
import re
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import msgspec
import pytest
import pytest_asyncio
from playwright.async_api import StorageState

import test_engine_e2e as e2e
from argus.codemap.impact import MapFacts
from argus.core.config import EnvConfig, GuardPolicy, SeedConfig, WorkspaceConfig
from argus.core.enums import BugStatus, FixtureStatus, PrepassResult, RunStatus
from argus.core.sanitize import MASK
from argus.engine import leases, prepass, triage
from argus.engine.leases import Claim
from argus.engine.ports import BROWSER_STEP, EnvReport, PageOutcome, PageTask
from argus.store import bugs, db, events, fixtures, navigation, runs
from argus.store.db import now_ms
from argus.surface import browser
from argus.surface.context import EXIT_FAILED, AsyncHandler, Ctx, Reply, ainvoke
from argus.surface.envcheck import env_report
from synthetic_twin.app.server import Twin
from twin_browser import *  # noqa: F403
from twin_browser import BROWSER, click_sign_in, seed_recipes

mapped, acli = e2e.mapped, e2e.acli  # the e2e module's fixtures: the code map over git copies, the fake acli


def _toml(value: object) -> str:
    """A value as TOML, tables inline; None fields are left out (TOML has no null)."""
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k)} = {_toml(v)}" for k, v in value.items() if v is not None) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    return json.dumps(value)


@pytest_asyncio.fixture(loop_scope="module")
async def ctx(
    tmp_path: Path,
    mapped: e2e.Mapped,
    acli: None,
    twin: Twin,
    twin_ws: WorkspaceConfig,
    twin_policy: GuardPolicy,
    personas: dict[str, StorageState],
) -> AsyncIterator[Ctx]:
    ws = msgspec.structs.replace(twin_ws, seed=SeedConfig(recipes=tuple(seed_recipes(twin).values())))
    argus_dir = tmp_path / "ws" / ".argus"
    argus_dir.mkdir(parents=True)
    doc = msgspec.to_builtins(ws)
    (argus_dir / "config.toml").write_text("\n".join(f"{k} = {_toml(v)}" for k, v in doc.items()), encoding="utf-8")
    (argus_dir / "guard_policy.json").write_bytes(msgspec.json.encode(twin_policy))
    shutil.copy(mapped.store, argus_dir / "argus.db")
    c = Ctx(tmp_path / "ws", data_dir=tmp_path / "data")
    for name, state in personas.items():
        c.vault.put(name, json.dumps(state).encode())
    try:
        yield c
    finally:
        await browser.shutdown()
        c.close()


async def _call(handler: AsyncHandler, ctx: Ctx, *argv: str) -> Reply:
    return await ainvoke(handler, ctx, list(argv))


async def _ok(handler: AsyncHandler, ctx: Ctx, *argv: str) -> str:
    r = await _call(handler, ctx, *argv)
    assert r.exit == 0, r.err
    return r.out


def _ref(text: str, pattern: str) -> str:
    m = re.search(pattern + r"(?: \[[^\]]*\])* \[ref=((?:f\d+)?e\d+)\]", text)
    assert m, text
    return m.group(1)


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
    while (c := leases.claim(conn, run_id)) is not None:
        claims[c.route] = c
    return run_id, claims


def test_env_report_reads_the_build_and_health_and_reports_a_failure(twin: Twin) -> None:
    assert env_report(twin.origin("app"), EnvConfig()) == EnvReport(build="a", healthy=True)
    down = env_report(twin.origin("members"), EnvConfig(health_path="/api/no-such-path"))
    assert (down.build, down.healthy) == ("a", False) and "HTTP Error 401" in down.detail
    html = env_report(twin.origin("app"), EnvConfig(build_key="build.id", health_path="/catalog"))
    assert (html.build, html.healthy) == (None, False)  # build.id is not in the version JSON: no Build, unhealthy
    assert "no 'build.id' in" in html.detail


@BROWSER
async def test_verbs_drive_a_live_lease_and_log_their_steps_with_secrets_masked(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, claims = await _dispatched(ctx)
    lease = claims["/catalog"].lease_id
    out = await _ok(browser.browser_goto, ctx, lease, "/catalog/items/2/settings")
    await _ok(browser.browser_fill, ctx, lease, _ref(out, r'spinbutton "Max loans"'), "7")
    out = await _ok(browser.browser_snapshot, ctx, lease)
    await _ok(browser.browser_click, ctx, lease, _ref(out, r'button "Fees"'))
    form = "<label>Password <input type=password></label>"
    await _ok(browser.browser_eval, ctx, lease, f"document.body.insertAdjacentHTML('beforeend', '{form}')")
    out = await _ok(browser.browser_snapshot, ctx, lease)
    out = await _ok(browser.browser_fill, ctx, lease, _ref(out, r'textbox "Password"'), "hunter2-secret")
    assert "hunter2" not in out
    await _ok(browser.browser_press, ctx, lease, "Tab")
    assert "probe nav_resilience: ran" in await _ok(browser.probe, ctx, lease, "nav_resilience")

    steps = events.of_type(conn, BROWSER_STEP, run_id=run_id)
    assert [(e.payload["op"], e.payload["target"], e.payload["value"]) for e in steps] == [
        ("goto", "/catalog/items/2/settings", ""),
        ("fill", "max loans spinbutton", "7"),
        ("click", "fees button", ""),
        ("fill", "password textbox", MASK),
        ("press", "", "Tab"),
    ]
    assert {e.payload["lease_id"] for e in steps} == {lease} and "hunter2" not in json.dumps([e.payload for e in steps])


@BROWSER
async def test_a_lease_that_is_not_live_is_refused_and_five_failures_trip_the_breaker(ctx: Ctx) -> None:
    r = await _call(browser.browser_goto, ctx, "lease-nobody-holds", "/catalog")
    assert r.exit == EXIT_FAILED and "not live" in r.err

    _, claims = await _dispatched(ctx)
    lease = claims["/catalog"].lease_id
    for _ in range(4):
        assert (await _call(browser.browser_click, ctx, lease, "e9999")).exit == EXIT_FAILED
    await _ok(browser.browser_goto, ctx, lease, "/catalog")  # a success resets the count
    for _ in range(5):
        r = await _call(browser.browser_click, ctx, lease, "e9999")
        assert r.exit == EXIT_FAILED and "record-page" not in r.err
    r = await _call(browser.browser_snapshot, ctx, lease)
    assert r.exit == EXIT_FAILED and f"argus run record-page {lease} --blocked" in r.err

    leases.release(ctx.db(), claims["/dashboard"].lease_id, reason="test")
    r = await _call(browser.browser_snapshot, ctx, claims["/dashboard"].lease_id)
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
    assert len(checked) == 2


@BROWSER
async def test_bug_reverify_confirms_a_bug_whose_expected_text_recurs(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id, claims = await _dispatched(ctx)
    dash = claims["/dashboard"]
    await _ok(browser.browser_goto, ctx, dash.lease_id, "/dashboard")
    actor = f"explorer:{dash.lease_id}"
    expect = {"lease_id": dash.lease_id, "op": browser.EXPECT_OP, "target": "", "value": "NaN"}
    with db.write(conn):  # what `run record-page --failed ... --expect-text NaN` logs
        events.append(conn, run_id, actor, BROWSER_STEP, dict(expect), page_id=dash.page_id)
        bug_id = triage.observe(conn, run_id, e2e.NAN, own_change=True, page_id=dash.page_id, actor=actor)
    leases.record_page(conn, dash.lease_id, outcome="done", resolutions={})

    out = await _ok(browser.bug_reverify, ctx, bug_id)
    bug = bugs.get(conn, bug_id)
    assert bug is not None and bug.status is BugStatus.CONFIRMED, out
    assert [e.payload["reproduced"] for e in events.of_type(conn, triage.BUG_REVERIFIED, run_id=run_id)] == [True]


@BROWSER
async def test_seed_teardown_and_run_abort_remove_seeded_fixtures(ctx: Ctx) -> None:
    conn = ctx.db()
    run_id = e2e._plan(conn, ctx.cas, MapFacts(conn))
    assert "seeded item" in await _ok(browser.seed_setup, ctx, run_id, "item")
    assert len(fixtures.live(conn, run_id)) == 1
    assert str(FixtureStatus.TORN_DOWN) in await _ok(browser.seed_teardown, ctx, run_id)
    assert not fixtures.live(conn, run_id)

    await _ok(browser.seed_setup, ctx, run_id, "item")
    r = await _call(browser.run_abort, ctx, run_id)
    assert r.exit == EXIT_FAILED and fixtures.live(conn, run_id), "an abort without a reason tears nothing down"
    await _ok(browser.run_abort, ctx, run_id, "--reason", "the test is over")
    run = runs.get(conn, run_id)
    assert run is not None and run.status is RunStatus.ABORTED and not fixtures.live(conn, run_id)
    rows = conn.execute("SELECT status FROM fixtures_ledger WHERE run_id = ?", (run_id,)).fetchall()
    assert [r[0] for r in rows] == ["TORN_DOWN", "TORN_DOWN"]


@BROWSER
async def test_drop_dead_closes_the_sessions_of_dead_leases(ctx: Ctx) -> None:
    _, claims = await _dispatched(ctx)
    live, dead = claims["/catalog"].lease_id, claims["/dashboard"].lease_id
    await _ok(browser.browser_goto, ctx, live, "/catalog")
    await _ok(browser.browser_goto, ctx, dead, "/dashboard")
    hub = browser.hub_for(ctx)
    assert await hub.drop_dead(now_ms()) == []
    leases.release(ctx.db(), dead, reason="test")
    assert await hub.drop_dead(now_ms()) == [dead]
    assert sorted(hub.sessions) == [live] and dead not in (await hub.pool()).leases()


@BROWSER
async def test_finish_stores_the_lease_steps_as_criteria_macros_and_closes_the_session(ctx: Ctx) -> None:
    _, claims = await _dispatched(ctx)
    lease = claims["/catalog"].lease_id
    await _ok(browser.browser_goto, ctx, lease, "/catalog")
    hub = browser.hub_for(ctx)
    await hub.finish(lease, ["ac:DEMO-7:AC-2"], source_run="run_x")
    macro = navigation.macro_by_name(ctx.db(), "ac:DEMO-7:AC-2")
    assert macro is not None and [s.target for s in macro.steps] == ["/catalog"]
    assert lease not in hub.sessions and lease not in (await hub.pool()).leases()
    await hub.finish("lease_never_used", ["ac:DEMO-7:AC-1"], source_run="run_x")  # no session: nothing to store
    assert navigation.macro_by_name(ctx.db(), "ac:DEMO-7:AC-1") is None


@BROWSER
async def test_auth_login_signs_in_through_a_callback_and_auth_status_checks_it(
    ctx: Ctx, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser, "LOGIN_HEADLESS", True)
    monkeypatch.setattr(browser, "human_signs_in", lambda _policy: click_sign_in("readonly"))
    ctx.vault.delete("readonly")
    assert "readonly: not signed in" in await _ok(browser.auth_status, ctx, "readonly")
    await _ok(browser.auth_login, ctx, "readonly")
    assert "readonly" in ctx.vault.names()
    out = await _ok(browser.auth_status, ctx, "readonly")
    assert "signed in" in out and "signed out" not in out and "not signed in" not in out
