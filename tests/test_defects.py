"""The planted-defect matrix (spec section 14), each defect found through the integrations API against the twin,
plus the write-probe rules: no write before the deny list is reviewed (D10), none outside seed.allowed_tenants,
none without a seed recipe to undo it or a restore recipe to write the designated record's baseline back (D16),
and every record a probe creates is in the fixtures ledger and gone after teardown.

Two rows of the matrix are proved where their capability is tested, and are not repeated here:
  renamed test id   tests/test_locators.py::test_a_renamed_test_id_heals_through_role_and_name_across_builds
  390 px overflow   tests/test_audits.py::test_layout_flags_the_report_table_at_390_only"""

import asyncio
import contextlib
import dataclasses
import re
import time
from collections.abc import AsyncIterator, Mapping
from typing import Any

import msgspec
import pytest
from playwright.async_api import Page, Route

from argus.codemap import impact
from argus.core import observability
from argus.core.config import GuardPolicy, SeedRecipe
from argus.core.enums import MacroOp, SignalKind
from argus.core.models import Locator, MacroStep, NavMacro
from argus.integrations import probes
from argus.integrations.browser_pool import Lease
from argus.integrations.env_seed import BorrowLease, WriteEnv, seed, send, teardown, watch_creates
from argus.integrations.monitors import attach
from argus.integrations.session import Session
from argus.store import db, events, fixtures
from argus.store.db import now_ms
from argus.store.navigation import save_locator, save_macro
from argus.store.pages import page_for_path
from synthetic_twin.app.server import LIVE_UNIT, SERVICES, Twin
from synthetic_twin.grafana_stub import query_loki
from twin_browser import (
    BROWSER,
    RESTORE_UNIT_SETTINGS,
    TwinStore,
    _gql,
    app_url,
    config_tool_frame,
    main_frame,
    new_run,
    seed_recipes,
)

ORACLES = {"DELETE /api/config-transfers/:transferId": frozenset({"readonly"})}  # who must be refused, besides anon
UNIT_TAB = "/devices/units/:unitId/:tabId"
OVERVIEW, SETTINGS = f"/devices/units/{LIVE_UNIT}/overview", f"/devices/units/{LIVE_UNIT}/settings"


@pytest.fixture
def reviewed(twin_policy: GuardPolicy) -> GuardPolicy:
    return msgspec.structs.replace(twin_policy, deny=msgspec.structs.replace(twin_policy.deny, reviewed_ms=now_ms()))


def _session(lease: Lease, twin: Twin, store: TwinStore, run_id: str) -> Session:
    return Session(lease, store.conn, store.cas, base_url=twin.origin("app"), run_id=run_id)


def _fixed_leases(leases: Mapping[str, Lease]) -> BorrowLease:
    @contextlib.asynccontextmanager
    async def borrow(persona: str) -> AsyncIterator[Lease]:
        yield leases[persona]

    return borrow


def _writes(
    store: TwinStore,
    policy: GuardPolicy,
    recipes: list[SeedRecipe],
    base: str,
    run_id: str,
    *,
    leases: Mapping[str, Lease] | None = None,
) -> WriteEnv:
    return WriteEnv(
        store.conn,
        store.cas,
        policy,
        recipes,
        base,
        run_id,
        personas=tuple(leases) if leases is not None else (),
        borrow=_fixed_leases(leases) if leases is not None else None,
    )


def _ref(text: str, pattern: str) -> str:
    m = re.search(pattern + r"(?: \[[^\]]*\])* \[ref=((?:f\d+)?e\d+)\]", text)
    assert m, text
    return m.group(1)


async def _frame(s: Session, within: str = "") -> str:
    """A snapshot of the main-module iframe, or of the element `within` names at its top levels, reached by refs:
    the shell's navs alone fill a capped full snapshot of a main-module page."""
    frame = _ref(await s.snapshot(depth=3), "iframe")
    if not within:
        return await s.snapshot(scope=frame)
    return await s.snapshot(scope=_ref(await s.snapshot(scope=frame, depth=2), within))


def _page_id(store: TwinStore, route: str) -> int:
    page_id = page_for_path(store.conn, route)
    assert page_id is not None
    return page_id


async def _torn_down(store: TwinStore, lease: Lease, run_id: str) -> None:
    await teardown(store.conn, lambda _: lease.network, run_id)
    assert not fixtures.live(store.conn, run_id)
    assert not store.conn.execute(
        "SELECT 1 FROM fixtures_ledger WHERE run_id = ? AND status != 'TORN_DOWN'", (run_id,)
    ).fetchall()


# ---------------------------------------------------------------- the matrix


async def _nan_badge(page: Page) -> None:
    await main_frame(page).get_by_test_id("ZoneReports-drift-badge").filter(has_text="NaN").wait_for()


@BROWSER
async def test_hydration_and_the_nan_badge_are_found_by_the_monitors(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = attach(admin, twin_store.conn, twin_store.cas, run_id=twin_store.run_id)
    page = await admin.page()
    await page.goto(app_url(twin, "/zone-reports"))
    await _nan_badge(page)
    await admin.network.idle()
    kinds = {(h.kind, "NaN" in h.sig_key) for h in await mon.collect(page)}
    assert {(SignalKind.HYDRATION, False), (SignalKind.BAD_TEXT, True)} <= kinds


@BROWSER
async def test_an_explorers_session_reports_the_nan_badge_and_a_broken_image_without_being_asked(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = attach(admin, twin_store.conn, twin_store.cas, run_id=twin_store.run_id)
    s = Session(
        admin,
        twin_store.conn,
        twin_store.cas,
        base_url=twin.origin("app"),
        run_id=twin_store.run_id,
        monitor=mon,
    )  # as BrowserRuntime.session wires it
    seen = await s.goto("/zone-reports")
    page = await admin.page()
    await _nan_badge(page)
    await page.evaluate(
        "document.body.insertAdjacentHTML('beforeend', '<img alt=\"chart\" src=\"/no-such-image.png\">')"
    )
    await page.locator("img[alt=chart]").evaluate(
        "img => new Promise(done => img.complete ? done(0) : (img.onerror = done))"
    )
    seen += await s.eval("1")  # the badge may already be up when goto answers; each finding is listed once
    assert seen.count("monitor bad_text:") == 1 and "NaN" in seen
    assert seen.count("monitor broken_image:") == 1
    kinds = {r["kind"] for r in twin_store.conn.execute("SELECT kind FROM signals")}
    assert {SignalKind.BAD_TEXT.value, SignalKind.BROKEN_IMAGE.value} <= kinds
    assert "monitor" not in await s.eval("2"), "each finding is reported once"


@BROWSER
async def test_readonly_deleting_a_config_transfer_is_found_by_the_auth_matrix(
    admin: Lease, readonly: Lease, anon: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), seed_recipes(twin), twin.origin("app")
    doomed = await seed(twin_store.conn, admin, recipes["config_transfer"], base_url=base, run_id=run_id)
    page = await admin.page()
    await page.goto(app_url(twin, "/config-tool/transfer"))  # delete the seeded transfer through the page, as admin
    frame = config_tool_frame(page)
    await frame.locator(f"[data-testid=ConfigTransfer-delete-button][data-itemid='{doomed.remote_id}']").click()
    await frame.get_by_test_id("DeleteTransferDialog-confirm-button").click()
    await frame.locator(f"[data-testid=ConfigTransfer-row][data-itemid='{doomed.remote_id}']").wait_for(
        state="detached"
    )
    await admin.network.idle()

    result = await probes.auth_matrix(
        _writes(
            twin_store,
            reviewed,
            list(recipes.values()),
            base,
            run_id,
            leases={"admin": admin, "readonly": readonly, "anon": anon},
        ),
        admin,
        oracles=ORACLES,
        page_id=_page_id(twin_store, "/config-tool/transfer"),
    )
    assert result.ran, result.reason
    assert [(f.title, f.http_status) for f in result.findings] == [
        ("readonly can DELETE /api/config-transfers/:id", 204)
    ]
    assert "anon 401" in result.reason and "readonly 204" in result.reason
    assert len(set(result.created_ids)) == 2  # one seeded transfer per replay, never a reused id
    await _torn_down(twin_store, admin, run_id)
    assert not {doomed.remote_id, *result.created_ids} & set(twin.config_transfers)


@BROWSER
async def test_double_booking_is_found_by_double_submit_on_a_harvested_macro(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    s = _session(admin, twin, twin_store, run_id)
    async with watch_creates(twin_store.conn, admin, recipes, base_url=base, run_id=run_id) as harvesting:
        await s.goto(OVERVIEW)
        await s.click(_ref(await _frame(s), r'button "Schedule check"'))
        await s.click(_ref(await _frame(s, r'dialog "[^"]*"'), r'button "Schedule"'))
        await s.wait("Check scheduled")
    macro = await s.harvest(f"schedule a check of {LIVE_UNIT}")
    assert macro is not None and macro.writes and len(harvesting.created) == 1

    result = await probes.double_submit(_writes(twin_store, reviewed, recipes, base, run_id), admin, macro)
    assert result.ran, result.reason
    assert len(result.created_ids) == 3 and set(result.created_ids) <= set(twin.unit_checks)  # one check, then two
    assert [f.title for f in result.findings] == ["submitting twice creates 2 unit_check records"]
    await _torn_down(twin_store, admin, run_id)
    assert not set(result.created_ids) & set(twin.unit_checks)


@BROWSER
async def test_the_background_diagnostics_failure_is_found_by_the_sweep(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    start = now_ms()
    s = _session(admin, twin, twin_store, twin_store.run_id)
    await s.goto("/devices/units/unit-02/settings")
    await s.click(_ref(await _frame(s), r'button "Run diagnostics"'))
    await s.wait("Diagnostics started")
    traces = [c.trace_id for c in admin.network.calls if c.operation == "RunUnitDiagnostics" and c.trace_id]
    assert traces
    deadline = time.monotonic() + 3
    while True:
        plans, _ = observability.sweep("service_name", list(SERVICES), [(t, start, now_ms()) for t in traces], now_ms())
        lines = [ln for q in plans for ln in query_loki(twin.logs, q.logql, q.start_ms, q.end_ms, q.limit)]
        if lines or time.monotonic() > deadline:
            break
        await admin.network.idle(50)
    assert lines and "ERROR diagnostic job failed" in lines[0] and traces[0] in lines[0]


async def _save_settings(lease: Lease, twin: Twin, unit: str = LIVE_UNIT) -> None:
    """Capture the settings form's UpdateUnitSettings call once: Edit, then Save unchanged (its values stay)."""
    page = await lease.page()
    await page.goto(app_url(twin, f"/devices/units/{unit}/settings"))
    await _save_open_settings(lease)


async def _save_open_settings(lease: Lease) -> None:
    frame = main_frame(await lease.page())
    await frame.get_by_test_id("UnitSettings-edit-button").click()
    await frame.get_by_test_id("UnitSettings-save-button").click()
    await frame.get_by_test_id("Toast-message-display").filter(has_text="Settings saved").wait_for()
    await lease.network.idle()


def _settings(twin: Twin, unit: str = LIVE_UNIT) -> dict[str, Any]:
    settings: dict[str, Any] = twin.units[unit]["settings"]
    return settings


@BROWSER
async def test_the_validator_bypass_is_found_by_boundary_inputs(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    await _save_settings(admin, twin)  # capture the settings form's call once (TEST-UNIT-01 keeps its settings)
    before = _settings(twin)

    result = await probes.boundary_inputs(
        _writes(twin_store, reviewed, recipes, base, run_id),
        admin,
        target="UpdateUnitSettings",
        constraints=impact.MapFacts(twin_store.conn).constraints(_page_id(twin_store, UNIT_TAB)),
    )
    assert result.ran, result.reason
    accepted = {f.symptom.split(" was accepted")[0] for f in result.findings}
    assert "AirflowLimit = 201 (max 200)" in accepted and not [a for a in accepted if a.startswith("AirflowLimit = 19")]
    assert len(result.created_ids) == 1 and _settings(twin) == before
    await _torn_down(twin_store, admin, run_id)
    assert result.created_ids[0] not in twin.units


@BROWSER
async def test_boundary_inputs_replays_on_the_seeded_record_not_the_captured_one(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    """The settings form is saved on an org-utc unit with org-utc switched on; the seed recipe creates its unit in
    org-central. The replay must reach the seeded unit, never the captured org-utc one.
    (Toolshed planted a decoy with the seeded id on the other branch; Atlas Ops ids are global and its
    UpdateUnitSettings call names no organization, so no record can share the seeded id.)"""
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    page = await admin.page()
    await page.goto(app_url(twin, "/devices/units"))
    await page.get_by_test_id("TopNav-orgSwitcher-select").select_option("org-utc")
    try:
        await _save_settings(admin, twin, "unit-17")
        captured = _settings(twin, "unit-17")
        result = await probes.boundary_inputs(
            _writes(twin_store, reviewed, recipes, base, run_id),
            admin,
            target="UpdateUnitSettings",
            constraints=impact.MapFacts(twin_store.conn).constraints(_page_id(twin_store, UNIT_TAB)),
        )
        assert result.ran and len(result.created_ids) == 1, result.reason
        (made,) = result.created_ids
        assert twin.units[made]["organizationId"] == "org-central"
        assert any(f.symptom.startswith("AirflowLimit = 201 ") for f in result.findings), result.reason
        # the last accepted replay (FanSpeed = 0) landed on the seeded unit; the captured one is untouched
        assert _settings(twin, made)["fanSpeed"] == 0 and _settings(twin, "unit-17") == captured
    finally:
        await page.get_by_test_id("TopNav-orgSwitcher-select").select_option("org-central")
    await _torn_down(twin_store, admin, run_id)


@BROWSER
async def test_boundary_inputs_never_aims_at_a_call_that_creates(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    before = set(twin.unit_checks)
    page = await admin.page()
    await page.goto(app_url(twin, OVERVIEW))
    await main_frame(page).get_by_test_id("UnitOverview-scheduleCheck-button").click()
    await main_frame(page).get_by_test_id("ConfirmCheckDialog-confirm-button").click()
    await main_frame(page).get_by_test_id("Toast-message-display").filter(has_text="Check scheduled").wait_for()
    await admin.network.idle()
    made = set(twin.unit_checks) - before
    note = impact.Constraint(node="CreateUnitCheckInput", field="note", rule="max_length", value="200")
    result = await probes.boundary_inputs(
        _writes(twin_store, reviewed, recipes, base, run_id), admin, target="CreateUnitCheck", constraints=[note]
    )
    assert not result.ran and "stands in for" in result.reason
    assert set(twin.unit_checks) - before == made and not fixtures.live(twin_store.conn, run_id)
    for rid in made:
        twin.patch("unitChecks", rid, None)


def _check_macro(store: TwinStore, name: str) -> NavMacro:
    """Schedule a check of TEST-UNIT-01 through its confirm dialog: a macro that writes, its locators saved."""
    pid = _page_id(store, UNIT_TAB)
    with db.write(store.conn):
        for intent, test_id in (
            ("schedule check button", "UnitOverview-scheduleCheck-button"),
            ("confirm check button", "ConfirmCheckDialog-confirm-button"),
        ):
            save_locator(
                store.conn, Locator(page_id=pid, intent=intent, frame_chain="#module-main", test_id=test_id), "a"
            )
    steps = (
        MacroStep(op=MacroOp.GOTO, target=OVERVIEW),
        MacroStep(op=MacroOp.CLICK, target="schedule check button"),
        MacroStep(op=MacroOp.CLICK, target="confirm check button"),
    )
    macro = NavMacro(name=name, target_page_id=pid, steps=steps, writes=True)
    with db.write(store.conn):
        save_macro(store.conn, macro)
    return macro


def _drop_checks(twin: Twin, before: set[str]) -> None:
    for rid in set(twin.unit_checks) - before:
        twin.patch("unitChecks", rid, None)


@BROWSER
async def test_double_submit_doubles_only_a_click_seen_to_create_what_a_recipe_undoes(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), seed_recipes(twin), twin.origin("app")
    w = _writes(twin_store, reviewed, list(recipes.values()), base, run_id)
    before = set(twin.unit_checks)
    check = _check_macro(twin_store, "schedule a check for double submit")

    reads = await probes.double_submit(w, admin, msgspec.structs.replace(check, writes=False))
    assert not reads.ran and "does not write" in reads.reason and set(twin.unit_checks) == before

    settings = _page_id(twin_store, UNIT_TAB)
    with db.write(twin_store.conn):
        save_locator(
            twin_store.conn,
            Locator(
                page_id=settings, intent="edit button", frame_chain="#module-main", aria_role="button", aria_name="Edit"
            ),
            "a",
        )
    edit = NavMacro(
        name="start editing the settings",
        target_page_id=settings,
        steps=(MacroStep(op=MacroOp.GOTO, target=SETTINGS), MacroStep(op=MacroOp.CLICK, target="edit button")),
        writes=True,
    )
    no_create = await probes.double_submit(w, admin, edit)
    assert not no_create.ran and "created no record" in no_create.reason and set(twin.unit_checks) == before

    blind = msgspec.structs.replace(recipes["unit_check"], id_path="data.createUnitCheck.nope")  # the id cannot be read
    lost = await probes.double_submit(_writes(twin_store, reviewed, [blind], base, run_id), admin, check)
    assert not lost.ran and "no id" in lost.reason
    made = set(twin.unit_checks) - before
    assert len(made) == 1  # the one check click: never doubled
    orphaned = [e for e in events.for_run(twin_store.conn, run_id) if e.event_type == "fixture.orphaned"]
    assert orphaned and "unit_check" in str(orphaned[0].payload)
    _drop_checks(twin, before)


@BROWSER
async def test_double_submit_is_not_judged_while_the_second_click_is_in_flight(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, recipes, base = new_run(twin_store), seed_recipes(twin), twin.origin("app")
    w = _writes(twin_store, reviewed, list(recipes.values()), base, run_id)
    check = _check_macro(twin_store, "schedule a check, the second click slow")
    before, creates = set(twin.unit_checks), [0]

    async def slow_second_click(route: Route) -> None:
        if "CreateUnitCheck" in (route.request.post_data or ""):
            creates[0] += 1
            if creates[0] == 3:  # the check, the first click, then this one
                await asyncio.sleep(1.5)
        await route.fallback()

    monkeypatch.setattr(probes, "SETTLE_MS", 400)
    await admin.context.route("**/graphql", slow_second_click)
    result = await probes.double_submit(w, admin, check)
    assert not result.ran and "still in flight" in result.reason, result.reason
    orphaned = [e.payload for e in events.for_run(twin_store.conn, run_id) if e.event_type == "fixture.orphaned"]
    assert orphaned and "still in flight" in str(orphaned)
    assert await admin.network.idle(timeout_ms=5_000)
    await _torn_down(twin_store, admin, run_id)
    _drop_checks(twin, before)  # the late one, which argus could not ledger


@BROWSER
async def test_double_submit_passes_a_control_that_disables_itself(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    check = _check_macro(twin_store, "schedule a check, the confirm button guarded")
    await admin.context.add_init_script(  # every frame: the confirm button disables itself once clicked
        "addEventListener('click', e => { const b = e.target.closest"
        "('[data-testid=\"ConfirmCheckDialog-confirm-button\"]'); if (b) setTimeout(() => { b.disabled = true; }); },"
        " true);"
    )
    started = time.monotonic()
    result = await probes.double_submit(_writes(twin_store, reviewed, recipes, base, run_id), admin, check)
    assert time.monotonic() - started < 5, "the second click waits DOUBLE_CLICK_MS, not Playwright's 30 s"
    assert result.ran and not result.findings and "second click blocked" in result.reason, result.reason
    assert len(result.created_ids) == 2  # the check's record and the first click's
    await _torn_down(twin_store, admin, run_id)


# ---------------------------------------------------------------- probing a designated record in place


def _ledger(store: TwinStore, run_id: str) -> list[tuple[str, str]]:
    rows = store.conn.execute(
        "SELECT kind, status FROM fixtures_ledger WHERE run_id = ? ORDER BY fixture_id", (run_id,)
    )
    return [(r[0], r[1]) for r in rows]


@BROWSER
async def test_boundary_inputs_probes_a_designated_record_in_place_and_restores_it(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, base = new_run(twin_store), twin.origin("app")
    await _save_settings(admin, twin)
    baseline = _settings(twin)
    settings = impact.constraints(twin_store.conn, _page_id(twin_store, UNIT_TAB))
    nullable = [
        impact.Constraint(node="UnitSettingsInput", field="airflowLimit", rule=r, value="")
        for r in ("required", "nullable")
    ]
    other_tenant = msgspec.structs.replace(RESTORE_UNIT_SETTINGS, tenant="org-utc")
    w = WriteEnv(twin_store.conn, twin_store.cas, reviewed, [], base, run_id, restores=[other_tenant])
    refused = await probes.boundary_inputs(w, admin, target="UpdateUnitSettings", constraints=settings)
    assert not refused.ran and "tenant 'org-utc'" in refused.reason and not _ledger(twin_store, run_id)

    w = dataclasses.replace(w, restores=[RESTORE_UNIT_SETTINGS])
    result = await probes.boundary_inputs(w, admin, target="UpdateUnitSettings", constraints=[*settings, *nullable])
    assert result.ran and result.created_ids == (), result.reason  # nothing created: the record was changed in place
    assert "AirflowLimit = 201 (max 200)" in {f.symptom.split(" was accepted")[0] for f in result.findings}
    assert "airflowLimit='' refused" in result.reason and "airflowLimit=None" not in result.reason  # null is allowed
    assert "FanSpeed=0 accepted" in result.reason and "UnitId" not in result.reason  # written back / the bound id
    assert _settings(twin) == baseline
    assert _ledger(twin_store, run_id) == [("unit_settings", "TORN_DOWN")]

    # a restore that does not write back every field the call sends would leave the others changed: refused
    partial = msgspec.structs.replace(
        RESTORE_UNIT_SETTINGS,
        kind="unit_airflow",
        restore=_gql("UpdateUnitSettings", input={"unitId": "{id}", "airflowLimit": "{baseline.airflowLimit}"}),
    )
    w = dataclasses.replace(w, restores=[partial])
    result = await probes.boundary_inputs(w, admin, target="UpdateUnitSettings", constraints=settings)
    assert not result.ran and "also writes ['alias', 'commissionedat', " in result.reason, result.reason
    assert _ledger(twin_store, run_id) == [("unit_settings", "TORN_DOWN")]  # nothing read, nothing changed


@BROWSER
async def test_boundary_inputs_restores_the_record_when_the_probe_dies_midway(
    admin: Lease,
    twin: Twin,
    twin_store: TwinStore,
    reviewed: GuardPolicy,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id, base = new_run(twin_store), twin.origin("app")
    await _save_settings(admin, twin)
    baseline = _settings(twin)

    async def dies_after_landing(*args: Any) -> tuple[int, bytes]:
        await send(*args)
        assert _settings(twin)["airflowLimit"] == 201  # the bad value landed on the designated record
        raise RuntimeError("the probe died midway")

    monkeypatch.setattr(probes, "send", dies_after_landing)  # the probe's sends only: the restore's stay real
    airflow = impact.Constraint(node="UnitSettingsInput", field="airflowLimit", rule="max", value="200")
    w = WriteEnv(twin_store.conn, twin_store.cas, reviewed, [], base, run_id, restores=[RESTORE_UNIT_SETTINGS])
    with pytest.raises(RuntimeError, match="died midway"):
        await probes.boundary_inputs(w, admin, target="UpdateUnitSettings", constraints=[airflow])
    assert _settings(twin) == baseline and _ledger(twin_store, run_id) == [("unit_settings", "TORN_DOWN")]


@BROWSER
async def test_a_seed_recipe_wins_over_a_restore_recipe(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    await _save_settings(admin, twin)
    baseline = _settings(twin)
    airflow = impact.Constraint(node="UnitSettingsInput", field="airflowLimit", rule="max", value="200")
    w = WriteEnv(twin_store.conn, twin_store.cas, reviewed, recipes, base, run_id, restores=[RESTORE_UNIT_SETTINGS])
    result = await probes.boundary_inputs(w, admin, target="UpdateUnitSettings", constraints=[airflow])
    assert result.ran and len(result.created_ids) == 1 and result.findings, result.reason
    assert _ledger(twin_store, run_id) == [("unit", "LIVE")] and _settings(twin) == baseline
    await _torn_down(twin_store, admin, run_id)


# ---------------------------------------------------------------- the read-only probes


@BROWSER
async def test_network_fault_reports_the_unhandled_failure_without_monitor_noise(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = attach(admin, twin_store.conn, twin_store.cas)
    base = twin.origin("app")
    result = await probes.network_fault(admin, base_url=base, route="/zone-reports", match="ZoneReportStats")
    await mon.settle()
    assert result.ran and result.reason.startswith("unhandled") and len(result.findings) == 1
    assert result.findings[0].error_class == "TypeError"
    noise = [h for h in mon.drain() if h.kind in (SignalKind.HTTP_ERROR, SignalKind.GRAPHQL_ERROR)]
    assert not noise

    missed = await probes.network_fault(admin, base_url=base, route="/zone-reports", match="NoSuchCall")
    assert not missed.ran and "no call matched" in missed.reason


@BROWSER
async def test_nav_resilience_passes_back_forward_and_reload(admin: Lease, twin: Twin) -> None:
    result = await probes.nav_resilience(admin, base_url=twin.origin("app"), route=OVERVIEW, via="/devices/units")
    assert result.ran and not result.findings, result.reason


# ---------------------------------------------------------------- the write-probe rules


@BROWSER
async def test_write_probes_refuse_before_the_deny_list_is_reviewed(
    admin: Lease, twin: Twin, twin_store: TwinStore, twin_policy: GuardPolicy
) -> None:
    assert twin_policy.deny.reviewed_ms == 0
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    macro = NavMacro(name="m", target_page_id=_page_id(twin_store, "/devices/units"), steps=(), writes=True)
    w = _writes(twin_store, twin_policy, recipes, base, run_id)
    results = [
        await probes.boundary_inputs(w, admin, target="UpdateUnitSettings", constraints=[]),
        await probes.double_submit(w, admin, macro),
        await probes.auth_matrix(w, admin, oracles=ORACLES),
    ]
    assert [(r.ran, "not been reviewed" in r.reason) for r in results] == [(False, True)] * 3
    assert not fixtures.live(twin_store.conn, run_id) and not admin.network.calls


@BROWSER
async def test_write_probes_refuse_without_a_seed_recipe(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, base = new_run(twin_store), twin.origin("app")
    await _save_settings(admin, twin, "unit-03")
    writes = len([c for c in admin.network.calls if c.is_write])
    w = _writes(twin_store, reviewed, [], base, run_id)
    result = await probes.boundary_inputs(w, admin, target="UpdateUnitSettings", constraints=[])
    assert not result.ran and "no seed recipe" in result.reason
    assert len([c for c in admin.network.calls if c.is_write]) == writes and not fixtures.live(twin_store.conn, run_id)


@BROWSER
async def test_write_probes_fail_closed_outside_the_allowed_tenants(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    macro = NavMacro(name="m", target_page_id=_page_id(twin_store, "/devices/units"), steps=(), writes=True)

    def in_tenant(run_tenant: str | None, tenant: str | None) -> WriteEnv:
        with db.write(twin_store.conn):
            twin_store.conn.execute("UPDATE runs SET tenant = ? WHERE run_id = ?", (run_tenant, run_id))
        w = _writes(twin_store, reviewed, recipes, base, run_id)
        return dataclasses.replace(w, restores=[RESTORE_UNIT_SETTINGS], allowed_tenants=("org-central",), tenant=tenant)

    # the Writes' own tenant wins
    for run_tenant, tenant in ((None, None), ("org-utc", None), ("org-central", "org-utc")):
        w = in_tenant(run_tenant, tenant)
        results = [
            await probes.boundary_inputs(w, admin, target="UpdateUnitSettings", constraints=[]),
            await probes.double_submit(w, admin, macro),
            await probes.auth_matrix(w, admin, oracles=ORACLES),
        ]
        assert [(r.ran, "is not in seed.allowed_tenants" in r.reason) for r in results] == [(False, True)] * 3
    assert not fixtures.live(twin_store.conn, run_id) and not admin.network.calls  # nothing read, seeded or sent

    allowed = await probes.boundary_inputs(in_tenant("org-central", None), admin, target="NoSuchCall", constraints=[])
    assert not allowed.ran and "no captured call" in allowed.reason  # past the gate


@BROWSER
async def test_double_submit_passes_a_server_that_refuses_the_duplicate_with_a_graphql_error(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    check, creates = _check_macro(twin_store, "schedule a check, the duplicate refused"), [0]
    duplicate = '{"data": {"createUnitCheck": null}, "errors": [{"message": "duplicate"}]}'

    async def refuse_the_second_click(route: Route) -> None:
        if "CreateUnitCheck" in (route.request.post_data or ""):
            creates[0] += 1
            if creates[0] == 3:  # the check, the first click, then this one: an idempotency guard's HTTP 200
                await route.fulfill(status=200, content_type="application/json", body=duplicate)
                return
        await route.fallback()

    await admin.context.route("**/graphql", refuse_the_second_click)
    result = await probes.double_submit(_writes(twin_store, reviewed, recipes, base, run_id), admin, check)
    assert result.ran and not result.findings and len(result.created_ids) == 2, result.reason
    assert not [e for e in events.for_run(twin_store.conn, run_id) if e.event_type == "fixture.orphaned"]
    await _torn_down(twin_store, admin, run_id)
