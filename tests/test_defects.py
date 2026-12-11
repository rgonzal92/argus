"""The planted-defect matrix (spec section 14), each defect found through the integrations API against the twin,
plus the write-probe rules: no write before the deny list is reviewed (D10), none without a seed recipe to undo it
(D16), and every record a probe creates is in the fixtures ledger and gone after teardown.

Two rows of the matrix are proved where their capability is tested, and are not repeated here:
  renamed test id   tests/test_locators.py::test_a_renamed_test_id_heals_through_role_and_name_across_builds
  390 px overflow   tests/test_audits.py::test_layout_flags_the_report_table_at_390_only"""

import asyncio
import re
import time

import msgspec
import pytest
from playwright.async_api import Route

from argus.codemap import impact
from argus.core import observability
from argus.core.config import GuardPolicy, SeedRecipe
from argus.core.enums import MacroOp, SignalKind
from argus.core.models import Locator, MacroStep, NavMacro
from argus.integrations import probes
from argus.integrations.browser_pool import Lease
from argus.integrations.env_seed import seed, teardown, watch_creates
from argus.integrations.monitors import attach
from argus.integrations.session import Session
from argus.store import db, events, fixtures
from argus.store.db import now_ms
from argus.store.navigation import save_locator, save_macro
from argus.store.pages import page_for_path
from synthetic_twin.app.server import SERVICES, Twin
from synthetic_twin.grafana_stub import query_loki
from twin_browser import BROWSER, TwinStore, app_url, members_frame, new_run, seed_recipes

ORACLES = {"DELETE /api/members/:memberId": frozenset({"readonly"})}  # who must be refused, besides anon


@pytest.fixture
def reviewed(twin_policy: GuardPolicy) -> GuardPolicy:
    return msgspec.structs.replace(twin_policy, deny=msgspec.structs.replace(twin_policy.deny, reviewed_ms=now_ms()))


def _session(lease: Lease, twin: Twin, store: TwinStore, run_id: str) -> Session:
    return Session(lease, store.conn, store.cas, base_url=twin.origin("app"), run_id=run_id)


def _writes(store: TwinStore, policy: GuardPolicy, recipes: list[SeedRecipe], base: str, run_id: str) -> probes.Writes:
    return probes.Writes(store.conn, store.cas, policy, recipes, base, run_id)


def _ref(text: str, pattern: str) -> str:
    m = re.search(pattern + r"(?: \[[^\]]*\])* \[ref=((?:f\d+)?e\d+)\]", text)
    assert m, text
    return m.group(1)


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


@BROWSER
async def test_hydration_and_the_nan_badge_are_found_by_the_monitors(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = attach(admin, twin_store.conn, twin_store.cas, run_id=twin_store.run_id)
    page = await admin.page()
    await page.goto(app_url(twin, "/dashboard"))
    await members_frame(page).locator("#overdue").filter(has_text="NaN").wait_for()
    await admin.network.idle()
    await mon.scan(page)
    await mon.settle()
    kinds = {(h.kind, "NaN" in h.sig_key) for h in mon.drain()}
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
        drain=mon.drain,
        settle=mon.settle,
        scan=mon.scan,
    )  # as BrowserRuntime.session wires it
    seen = await s.goto("/dashboard")
    page = await admin.page()
    await members_frame(page).locator("#overdue").filter(has_text="NaN").wait_for()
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
async def test_readonly_deleting_a_member_is_found_by_the_auth_matrix(
    admin: Lease, readonly: Lease, anon: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), seed_recipes(twin), twin.origin("app")
    doomed = await seed(twin_store.conn, admin, recipes["member"], base_url=base, run_id=run_id)
    page = await admin.page()
    await page.goto(app_url(twin, "/members"))  # delete the seeded member through the page, as admin
    frame = members_frame(page)
    await frame.locator(f"[data-testid=delete-member][data-id='{doomed.remote_id}']").click()
    await frame.locator("#del").click()
    await frame.locator(f"[data-id='{doomed.remote_id}']").wait_for(state="detached")
    await admin.network.idle()

    result = await probes.auth_matrix(
        _writes(twin_store, reviewed, list(recipes.values()), base, run_id),
        {"admin": admin, "readonly": readonly, "anon": anon},
        captured_as="admin",
        oracles=ORACLES,
        page_id=_page_id(twin_store, "/members"),
    )
    assert result.ran, result.reason
    assert [(f.title, f.http_status) for f in result.findings] == [("readonly can DELETE /api/members/:id", 204)]
    assert "anon 401" in result.reason and "readonly 204" in result.reason
    assert len(set(result.created_ids)) == 2  # one seeded member per replay, never a reused id
    await _torn_down(twin_store, admin, run_id)
    assert not {doomed.remote_id, *result.created_ids} & set(twin.members)


@BROWSER
async def test_double_booking_is_found_by_double_submit_on_a_harvested_macro(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    s = _session(admin, twin, twin_store, run_id)
    async with watch_creates(twin_store.conn, admin, recipes, base_url=base, run_id=run_id) as harvesting:
        await s.click(_ref(await s.goto("/catalog/items/1"), r'button "Reserve"'))
        await s.click(_ref(await s.snapshot(), r'button "Confirm"'))
        await s.wait("Reserved")
    macro = s.harvest("reserve item 1")
    assert macro is not None and macro.writes and len(harvesting.created) == 1

    result = await probes.double_submit(_writes(twin_store, reviewed, recipes, base, run_id), admin, macro)
    assert result.ran, result.reason
    assert len(result.created_ids) == 3 and set(result.created_ids) <= set(twin.reservations)  # one check, then two
    assert [f.title for f in result.findings] == ["submitting twice creates 2 reservation records"]
    await _torn_down(twin_store, admin, run_id)
    assert not set(result.created_ids) & set(twin.reservations)


@BROWSER
async def test_the_background_repair_failure_is_found_by_the_sweep(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    start = now_ms()
    s = _session(admin, twin, twin_store, twin_store.run_id)
    await s.click(_ref(await s.goto("/catalog/items/2/settings"), r'button "Request repair"'))
    await s.wait("Repair requested")
    traces = [c.trace_id for c in admin.network.calls if c.operation == "RequestRepair" and c.trace_id]
    assert traces
    deadline = time.monotonic() + 3
    while True:
        plans = observability.sweep("service_name", list(SERVICES), traces, start, now_ms() + 1)
        lines = [ln for q in plans for ln in query_loki(twin.logs, q.logql, q.start_ms, q.end_ms, q.limit)]
        if lines or time.monotonic() > deadline:
            break
        await admin.network.idle(50)
    assert lines and "ERROR repair job failed" in lines[0] and traces[0] in lines[0]


@BROWSER
async def test_the_validator_bypass_is_found_by_boundary_inputs(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    page = await admin.page()  # capture the settings form's call once (item 1 keeps its limit of 5)
    await page.goto(app_url(twin, "/catalog/items/1/settings"))
    await members_frame(page).get_by_test_id("save-limits").click()
    await members_frame(page).get_by_role("status").filter(has_text="Saved").wait_for()
    await admin.network.idle()
    settings = _page_id(twin_store, "/catalog/items/:itemId/settings")

    result = await probes.boundary_inputs(
        _writes(twin_store, reviewed, recipes, base, run_id),
        admin,
        target="UpdateLoanLimits",
        constraints=impact.constraints(twin_store.conn, settings),
    )
    assert result.ran, result.reason
    accepted = {f.symptom.split(" was accepted")[0] for f in result.findings}
    assert "MaxLoans = 11 (max 10)" in accepted and not [a for a in accepted if a.startswith("MaxLoans = -1")]
    assert len(result.created_ids) == 1 and twin.items["north"]["1"]["maxLoans"] == 5
    await _torn_down(twin_store, admin, run_id)
    assert result.created_ids[0] not in twin.items["north"]


@BROWSER
async def test_boundary_inputs_replays_in_the_seeded_records_branch(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    """The settings form is saved on branch south; the seed recipe creates its item on north. The replay must
    reach the seeded north item, never a south item that happens to carry the same id."""
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog/items/1/settings"))
    await page.get_by_test_id("branch-switcher").select_option("south")
    await members_frame(page).get_by_test_id("save-limits").click()
    await members_frame(page).get_by_role("status").filter(has_text="Saved").wait_for()
    await admin.network.idle()
    decoy = str(twin.last_id + 1)  # the id the seed is about to get, planted on south
    twin.items["south"][decoy] = {"id": decoy, "name": "decoy", "available": 1, "maxLoans": 5, "loanDays": 14}
    try:
        result = await probes.boundary_inputs(
            _writes(twin_store, reviewed, recipes, base, run_id),
            admin,
            target="UpdateLoanLimits",
            constraints=impact.constraints(twin_store.conn, _page_id(twin_store, "/catalog/items/:itemId/settings")),
        )
        assert result.ran and result.created_ids == (decoy,), result.reason
        assert any(f.symptom.startswith("MaxLoans = 11 ") for f in result.findings), result.reason
        assert twin.items["south"][decoy]["maxLoans"] == 5 and twin.items["south"]["1"]["maxLoans"] == 5
    finally:
        twin.items["south"].pop(decoy)
    await _torn_down(twin_store, admin, run_id)


@BROWSER
async def test_boundary_inputs_never_aims_at_a_call_that_creates(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    before = set(twin.reservations)
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog/items/1"))
    await members_frame(page).get_by_test_id("reserve-btn").click()
    await members_frame(page).get_by_test_id("confirm-reserve").click()
    await members_frame(page).get_by_role("status").filter(has_text="Reserved").wait_for()
    await admin.network.idle()
    made = set(twin.reservations) - before
    days = impact.Constraint(node="ReserveItemInput", field="days", rule="max", value="30")
    result = await probes.boundary_inputs(
        _writes(twin_store, reviewed, recipes, base, run_id), admin, target="ReserveItem", constraints=[days]
    )
    assert not result.ran and "stands in for" in result.reason
    assert set(twin.reservations) - before == made and not fixtures.live(twin_store.conn, run_id)
    for rid in made:
        twin.reservations.pop(rid)


def _reserve_macro(store: TwinStore, name: str) -> NavMacro:
    """Reserve item 1 through its confirm dialog: a macro that writes, its locators saved."""
    pid = _page_id(store, "/catalog/items/1")
    with db.write(store.conn):
        for intent, test_id in (("reserve button", "reserve-btn"), ("confirm button", "confirm-reserve")):
            save_locator(store.conn, Locator(page_id=pid, intent=intent, frame_chain="#module", test_id=test_id), "a")
    steps = (
        MacroStep(op=MacroOp.GOTO, target="/catalog/items/1"),
        MacroStep(op=MacroOp.CLICK, target="reserve button"),
        MacroStep(op=MacroOp.CLICK, target="confirm button"),
    )
    macro = NavMacro(name=name, target_page_id=pid, steps=steps, writes=True)
    with db.write(store.conn):
        save_macro(store.conn, macro)
    return macro


@BROWSER
async def test_double_submit_doubles_only_a_click_seen_to_create_what_a_recipe_undoes(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, recipes, base = new_run(twin_store), seed_recipes(twin), twin.origin("app")
    w = _writes(twin_store, reviewed, list(recipes.values()), base, run_id)
    before = set(twin.reservations)
    reserve = _reserve_macro(twin_store, "reserve item 1 for double submit")

    reads = await probes.double_submit(w, admin, msgspec.structs.replace(reserve, writes=False))
    assert not reads.ran and "does not write" in reads.reason and set(twin.reservations) == before

    settings = _page_id(twin_store, "/catalog/items/:itemId/settings")
    with db.write(twin_store.conn):
        save_locator(
            twin_store.conn,
            Locator(
                page_id=settings, intent="limits button", frame_chain="#module", aria_role="button", aria_name="Limits"
            ),
            "a",
        )
    tab = NavMacro(
        name="open the limits tab",
        target_page_id=settings,
        steps=(
            MacroStep(op=MacroOp.GOTO, target="/catalog/items/1/settings"),
            MacroStep(op=MacroOp.CLICK, target="limits button"),
        ),
        writes=True,
    )
    no_create = await probes.double_submit(w, admin, tab)
    assert not no_create.ran and "created no record" in no_create.reason and set(twin.reservations) == before

    blind = msgspec.structs.replace(recipes["reservation"], id_path="data.reserveItem.nope")  # the id cannot be read
    lost = await probes.double_submit(_writes(twin_store, reviewed, [blind], base, run_id), admin, reserve)
    assert not lost.ran and "no id" in lost.reason
    made = set(twin.reservations) - before
    assert len(made) == 1  # the one check click: never doubled
    orphaned = [e for e in events.for_run(twin_store.conn, run_id) if e.event_type == "fixture.orphaned"]
    assert orphaned and "reservation" in str(orphaned[0].payload)
    for rid in made:
        twin.reservations.pop(rid)


@BROWSER
async def test_double_submit_is_not_judged_while_the_second_click_is_in_flight(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id, recipes, base = new_run(twin_store), seed_recipes(twin), twin.origin("app")
    w = _writes(twin_store, reviewed, list(recipes.values()), base, run_id)
    reserve = _reserve_macro(twin_store, "reserve item 1, the second click slow")
    before, reserves = set(twin.reservations), [0]

    async def slow_second_click(route: Route) -> None:
        if "ReserveItem" in (route.request.post_data or ""):
            reserves[0] += 1
            if reserves[0] == 3:  # the check, the first click, then this one
                await asyncio.sleep(1.5)
        await route.fallback()

    monkeypatch.setattr(probes, "SETTLE_MS", 400)
    await admin.context.route("**/graphql", slow_second_click)
    result = await probes.double_submit(w, admin, reserve)
    assert not result.ran and "still in flight" in result.reason, result.reason
    orphaned = [e.payload for e in events.for_run(twin_store.conn, run_id) if e.event_type == "fixture.orphaned"]
    assert orphaned and "still in flight" in str(orphaned)
    assert await admin.network.idle(timeout_ms=5_000)
    await _torn_down(twin_store, admin, run_id)
    for rid in set(twin.reservations) - before:  # the late one, which argus could not ledger
        twin.reservations.pop(rid)


# ---------------------------------------------------------------- the read-only probes


@BROWSER
async def test_network_fault_reports_the_unhandled_failure_without_monitor_noise(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = attach(admin, twin_store.conn, twin_store.cas)
    result = await probes.network_fault(admin, base_url=twin.origin("app"), route="/dashboard", match="DashboardStats")
    await mon.settle()
    assert result.ran and result.reason.startswith("unhandled") and len(result.findings) == 1
    assert result.findings[0].error_class == "TypeError"
    noise = [h for h in mon.drain() if h.kind in (SignalKind.HTTP_ERROR, SignalKind.GRAPHQL_ERROR)]
    assert not noise

    missed = await probes.network_fault(admin, base_url=twin.origin("app"), route="/dashboard", match="NoSuchCall")
    assert not missed.ran and "no call matched" in missed.reason


@BROWSER
async def test_nav_resilience_passes_back_forward_and_reload(admin: Lease, twin: Twin) -> None:
    result = await probes.nav_resilience(admin, base_url=twin.origin("app"), route="/catalog/items/1", via="/catalog")
    assert result.ran and not result.findings, result.reason


# ---------------------------------------------------------------- the write-probe rules


@BROWSER
async def test_write_probes_refuse_before_the_deny_list_is_reviewed(
    admin: Lease, twin: Twin, twin_store: TwinStore, twin_policy: GuardPolicy
) -> None:
    assert twin_policy.deny.reviewed_ms == 0
    run_id, recipes, base = new_run(twin_store), list(seed_recipes(twin).values()), twin.origin("app")
    macro = NavMacro(name="m", target_page_id=_page_id(twin_store, "/catalog"), steps=(), writes=True)
    w = _writes(twin_store, twin_policy, recipes, base, run_id)
    results = [
        await probes.boundary_inputs(w, admin, target="UpdateLoanLimits", constraints=[]),
        await probes.double_submit(w, admin, macro),
        await probes.auth_matrix(w, {"admin": admin}, captured_as="admin", oracles=ORACLES),
    ]
    assert [(r.ran, "not been reviewed" in r.reason) for r in results] == [(False, True)] * 3
    assert not fixtures.live(twin_store.conn, run_id) and not admin.network.calls


@BROWSER
async def test_write_probes_refuse_without_a_seed_recipe(
    admin: Lease, twin: Twin, twin_store: TwinStore, reviewed: GuardPolicy
) -> None:
    run_id, base = new_run(twin_store), twin.origin("app")
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog/items/3/settings"))
    await members_frame(page).get_by_test_id("save-limits").click()
    await members_frame(page).get_by_role("status").filter(has_text="Saved").wait_for()
    await admin.network.idle()
    writes = len([c for c in admin.network.calls if c.is_write])
    w = _writes(twin_store, reviewed, [], base, run_id)
    result = await probes.boundary_inputs(w, admin, target="UpdateLoanLimits", constraints=[])
    assert not result.ran and "no seed recipe" in result.reason
    assert len([c for c in admin.network.calls if c.is_write]) == writes and not fixtures.live(twin_store.conn, run_id)
