"""Locators (spec section 8.5): resolution in the order test id, role and name, stable selector, component
reference, across the frame chain; a cache hit within 5 ms; one heal on a miss, which marks an accessibility
regression when the role and name anchor is the one that stopped matching; refs that become intents; and no
internal aria snapshot, so the refs the model holds keep working."""

import re
import sqlite3
import statistics
import time
from unittest.mock import AsyncMock, Mock

import msgspec
import pytest
from playwright.async_api import Page

from argus.core.enums import SignalKind
from argus.core.models import FRAME_SEP, Locator
from argus.integrations import locators
from argus.integrations.browser_pool import Lease
from argus.integrations.locators import (
    LocatorMiss,
    anchors_from_ref,
    frame_root,
    ref_role_name,
    resolve,
)
from argus.integrations.session import LeaseBrowser, Session
from argus.integrations.snapshot import snapshot
from argus.store import db, events
from argus.store.navigation import get_locator, save_locator
from argus.store.pages import ensure_page, page_for_path
from synthetic_twin.app.server import LIVE_UNIT, Twin
from twin_browser import BROWSER, TwinStore, app_url, config_tool_frame, main_frame

V1 = '<main><h1>Form</h1><button data-testid="save-v1" id="save" data-component="SaveButton">Save</button></main>'
V2 = '<main><h1>Form</h1><div data-testid="save-v2" id="save" onclick="1">Save</div></main>'
OVERVIEW = f"/devices/units/{LIVE_UNIT}/overview"
TRANSFER = "/config-tool/transfer"
CT_01 = "Copy office comfort to tower floors"  # config transfer ct-01, org-central's only one


def _page_id(store: TwinStore, route: str) -> int:
    with db.write(store.conn):
        return ensure_page(store.conn, route)


def _row(store: TwinStore, page_id: int, intent: str) -> dict[str, object]:
    row = store.conn.execute(
        "SELECT * FROM locator_cache WHERE page_id = ? AND intent = ?", (page_id, intent)
    ).fetchone()
    return dict(row)


def test_ref_role_name_reads_the_snapshot_line() -> None:
    text = '- generic [ref=e1]:\n  - button "Say \\"hi\\"" [ref=e2]\n  - link "Units" [ref=f1e3]:\n  - textbox [ref=e4]'
    assert ref_role_name(text, "e2") == ("button", 'Say "hi"')
    assert ref_role_name(text, "f1e3") == ("link", "Units")
    assert ref_role_name(text, "e4") is None  # no name, no role-and-name anchor
    assert ref_role_name(text, "e9") is None


# ---------------------------------------------------------------- resolution order and the 5 ms budget


@BROWSER
async def test_resolution_follows_the_anchor_order(admin: Lease, twin_store: TwinStore) -> None:
    page = await admin.page()
    await page.set_content(V1)
    pid = _page_id(twin_store, "/locator-order")
    full = Locator(
        page_id=pid,
        intent="save button",
        test_id="save-v1",
        aria_role="button",
        aria_name="Save",
        stable_selector="#save",
        component_ref="SaveButton",
    )
    cases = {
        "save button": (full, "test_id"),
        "save by role": (Locator(page_id=pid, intent="", aria_role="button", aria_name="Save"), "role"),
        "save by selector": (Locator(page_id=pid, intent="", stable_selector="#save"), "stable_selector"),
        "save by component": (Locator(page_id=pid, intent="", component_ref="SaveButton"), "component_ref"),
    }
    with db.write(twin_store.conn):
        for intent, (loc, _) in cases.items():
            save_locator(twin_store.conn, msgspec.structs.replace(loc, intent=intent), "a")
    for intent, (_, anchor) in cases.items():
        r = await resolve(twin_store.conn, page, pid, intent)
        assert (r.anchor, r.healed) == (anchor, False), intent
        assert await r.target.text_content() == "Save"
    assert _row(twin_store, pid, "save button")["hit_count"] == 1


@BROWSER
async def test_a_cached_resolution_takes_under_5_ms(admin: Lease, twin_store: TwinStore) -> None:
    page = await admin.page()
    await page.set_content(V1)
    pid = _page_id(twin_store, "/locator-budget")
    with db.write(twin_store.conn):
        save_locator(twin_store.conn, Locator(page_id=pid, intent="save button", test_id="save-v1"), "a")
    await resolve(twin_store.conn, page, pid, "save button")
    timings = []
    for _ in range(30):
        t = time.perf_counter()
        await resolve(twin_store.conn, page, pid, "save button")
        timings.append((time.perf_counter() - t) * 1000)
    report = f"cached locator resolution, median of 30: {statistics.median(timings):.2f} ms"
    print(report)
    assert statistics.median(timings) <= 5, report


@BROWSER
async def test_an_unknown_intent_or_a_miss_on_every_anchor_raises(admin: Lease, twin_store: TwinStore) -> None:
    page = await admin.page()
    await page.set_content(V1)
    pid = _page_id(twin_store, "/locator-miss")
    with pytest.raises(LocatorMiss, match="no locator"):
        await resolve(twin_store.conn, page, pid, "nothing here")
    with db.write(twin_store.conn):
        save_locator(twin_store.conn, Locator(page_id=pid, intent="gone", test_id="gone", stable_selector="#gone"), "a")
    with pytest.raises(LocatorMiss, match="gone"):
        await resolve(twin_store.conn, page, pid, "gone", settle_ms=50)


# ---------------------------------------------------------------- heal


@BROWSER
async def test_a_lost_role_and_name_heals_once_and_marks_an_a11y_regression(
    admin: Lease, twin_store: TwinStore
) -> None:
    page = await admin.page()
    await page.set_content(V1)
    pid = _page_id(twin_store, "/locator-a11y")
    loc = Locator(
        page_id=pid,
        intent="save button",
        test_id="save-v1",
        aria_role="button",
        aria_name="Save",
        stable_selector="#save",
    )
    with db.write(twin_store.conn):
        save_locator(twin_store.conn, loc, "a")
    await page.set_content(V2)  # the test id changed and the button lost its role
    r = await resolve(twin_store.conn, page, pid, "save button", build="b", run_id=twin_store.run_id)
    assert (r.anchor, r.healed, r.a11y_regressed) == ("stable_selector", True, True)
    row = _row(twin_store, pid, "save button")
    assert (row["heal_count"], row["a11y_regressed"], row["test_id"]) == (1, 1, "save-v2")
    assert (row["aria_role"], row["aria_name"]) == (None, None)  # the anchor that no longer matches is dropped
    signal = twin_store.conn.execute(
        "SELECT kind, sig_key, sample FROM signals WHERE page_id = ? AND kind = ?", (pid, SignalKind.WCAG.value)
    ).fetchone()
    assert signal is not None and "save button" in signal["sig_key"]
    healed = [e for e in events.for_run(twin_store.conn, twin_store.run_id) if e.event_type == "locator.healed"]
    assert any(e.page_id == pid and e.payload["a11y_regressed"] is True for e in healed)

    again = await resolve(twin_store.conn, page, pid, "save button")  # healed anchors now hit
    assert (again.anchor, again.healed) == ("test_id", False)
    assert _row(twin_store, pid, "save button")["heal_count"] == 1


@BROWSER
async def test_a_miss_waits_for_the_higher_anchors_before_settling_for_a_lower_one(
    admin: Lease, twin_store: TwinStore
) -> None:
    """The form's container renders first and its button 300 ms later: the container's component anchor must not
    win, or the locator would heal onto a DIV, drop its anchors and raise a false accessibility signal."""
    page = await admin.page()
    pid = _page_id(twin_store, "/locator-late")
    late = Locator(
        page_id=pid, intent="late save", test_id="save-late", aria_role="button", aria_name="Save", component_ref="Form"
    )
    with db.write(twin_store.conn):
        save_locator(twin_store.conn, late, "a")
    await page.set_content(
        '<main data-component="Form"></main><script>setTimeout(() => document.querySelector("main").innerHTML ='
        " '<button data-testid=\"save-late\">Save</button>', 300)</script>"
    )
    r = await resolve(twin_store.conn, page, pid, "late save", run_id=twin_store.run_id)
    assert (r.anchor, r.healed) == ("test_id", False)
    row = _row(twin_store, pid, "late save")
    assert (row["heal_count"], row["test_id"], row["aria_role"]) == (0, "save-late", "button")
    assert not twin_store.conn.execute("SELECT 1 FROM signals WHERE page_id = ?", (pid,)).fetchall()


@BROWSER
async def test_a_renamed_test_id_heals_through_role_and_name_across_builds(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    """Build a has data-testid UnitOverview-scheduleCheck-button, build b UnitOverview-scheduleCheckAction-button.
    The intent is confirmed on build a from a ref, then a click by intent on build b heals through role and name:
    no accessibility regression."""
    old_id, new_id = "UnitOverview-scheduleCheck-button", "UnitOverview-scheduleCheckAction-button"
    session = Session(
        LeaseBrowser(admin, twin_store.conn, twin.origin("app"), twin_store.run_id, None, "explorer", None),
        twin_store.conn,
        twin_store.cas,
        base_url=twin.origin("app"),
        run_id=twin_store.run_id,
    )
    pid = page_for_path(twin_store.conn, OVERVIEW)
    assert pid is not None
    await session.goto(OVERVIEW)
    page = await admin.page()
    await main_frame(page).get_by_role("button", name="Schedule check").wait_for()
    # the admin shell fills a capped full snapshot: the button is reached through the frame's ref, a few levels deep
    frame = re.search(r"iframe \[ref=(e\d+)\]", await session.snapshot(depth=3))
    assert frame
    snap = await session.snapshot(scope=frame.group(1), depth=4)
    ref = re.search(r'button "Schedule check" \[ref=(f\d+e\d+)\]', snap)
    assert ref, snap
    out = await session.click(ref.group(1))
    assert 'intent "schedule check button"' in out
    saved = get_locator(twin_store.conn, pid, "schedule check button")
    assert saved is not None and (saved.test_id, saved.aria_role, saved.aria_name) == (
        old_id,
        "button",
        "Schedule check",
    )
    assert saved.frame_chain == "#module-main"

    twin.build = "b"
    try:
        await session.goto(OVERVIEW)  # a reload: the page picks up build b
        out = await session.click("schedule check button")
        assert "healed" in out, out
        # the confirmation dialog opened (past the shell, so outside the click's capped snapshot)
        await main_frame(page).get_by_role("dialog", name=re.compile("Schedule a check of")).wait_for()
    finally:
        twin.build = "a"
    row = _row(twin_store, pid, "schedule check button")
    assert (row["heal_count"], row["a11y_regressed"], row["test_id"]) == (1, 0, new_id)
    healed = [e for e in events.for_run(twin_store.conn, twin_store.run_id) if e.event_type == "locator.healed"]
    assert any(e.page_id == pid and e.payload["intent"] == "schedule check button" for e in healed)
    pairs = {(e.payload["old_test_id"], e.payload["new_test_id"]) for e in healed if e.page_id == pid}
    assert pairs == {(old_id, new_id)}


# ---------------------------------------------------------------- refs


@BROWSER
async def test_resolving_an_intent_keeps_the_models_refs(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    """The refs of the last user snapshot still resolve after argus resolves (and heals) an intent and turns a
    ref into anchors, in the shell and in the cross-origin iframe."""
    page = await admin.page()
    await page.goto(app_url(twin, TRANSFER))
    await config_tool_frame(page).get_by_role("button", name=f"Delete {CT_01}").wait_for()
    pid = page_for_path(twin_store.conn, TRANSFER)
    assert pid is not None
    with db.write(twin_store.conn):
        save_locator(  # its test id is stale, so resolving it heals through role and name
            twin_store.conn,
            Locator(
                page_id=pid,
                intent="new transfer button",
                frame_chain="#module-config-tool",
                test_id="old",
                aria_role="button",
                aria_name="New transfer",
            ),
            "a",
        )
    snap = await snapshot(page)
    delete = re.search(rf'button "Delete {CT_01}" \[ref=(f\d+e\d+)\]', snap)
    shell = re.search(r'link "Main" \[ref=(e\d+)\]', snap)
    assert delete and shell, snap

    r = await resolve(twin_store.conn, page, pid, "new transfer button", settle_ms=200)
    assert r.healed and r.anchor == "role"
    assert await anchors_from_ref(page, pid, delete.group(1), snap) is not None

    assert await page.get_by_ref(shell.group(1)).count() == 1
    assert await page.get_by_ref(delete.group(1)).count() == 1
    await page.get_by_ref(delete.group(1)).click()  # opens the delete dialog; nothing is deleted
    await config_tool_frame(page).get_by_role("heading", name="Delete transfer?").wait_for()


@BROWSER
async def test_any_internal_aria_snapshot_would_reset_the_refs(admin: Lease) -> None:
    """Why internal code takes no aria snapshot at all: even a default-mode one replaces the snapshot the
    frame's refs resolve against (Playwright 1.65)."""
    page = await admin.page()
    await page.set_content(V1 + "<button>Other</button>")
    snap = await snapshot(page)
    ref = re.search(r'button "Other" \[ref=(e\d+)\]', snap)
    assert ref, snap
    assert await page.get_by_ref(ref.group(1)).count() == 1
    await page.get_by_test_id("save-v1").aria_snapshot()  # default mode
    assert await page.get_by_ref(ref.group(1)).count() == 0


@BROWSER
async def test_a_ref_in_the_iframe_becomes_an_intent_with_its_frame_chain(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, "/devices/units"))
    await main_frame(page).get_by_role("link", name="Fan Coil South 1").wait_for()
    pid = page_for_path(twin_store.conn, "/devices/units")
    assert pid is not None
    snap = await snapshot(page)
    link = re.search(r'link "Fan Coil South 1" \[ref=(f\d+e\d+)\]', snap)
    assert link, snap
    loc = await anchors_from_ref(page, pid, link.group(1), snap)
    assert loc is not None
    assert (loc.intent, loc.frame_chain, loc.aria_role, loc.aria_name) == (
        "fan coil south 1 link",
        "#module-main",
        "link",
        "Fan Coil South 1",
    )
    assert loc.test_id is None  # its data-testid repeats on every row: no unique anchor
    root = frame_root(page, loc.frame_chain)
    assert await root.get_by_role("link", name="Fan Coil South 1", exact=True).count() == 1
    assert FRAME_SEP not in loc.frame_chain  # one level deep


@pytest.mark.asyncio
@pytest.mark.parametrize("matches", [0, 1, 2])
async def test_only_a_unique_fallback_can_replace_a_missing_role(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch, matches: int
) -> None:
    with db.write(conn):
        pid = ensure_page(conn, "/form")
        original = Locator(page_id=pid, intent="save", aria_role="button", aria_name="Save", stable_selector="#save")
        save_locator(conn, original, "a")
    page = Mock(spec=Page)
    page.get_by_role.return_value.count = AsyncMock(return_value=0)
    target = page.locator.return_value
    target.count = AsyncMock(return_value=matches)
    target.evaluate = AsyncMock(return_value={"testId": "new", "selector": "#save"})
    page.get_by_test_id.return_value.count = AsyncMock(return_value=1)
    monkeypatch.setattr(locators, "_attached", AsyncMock())
    if matches != 1:
        with pytest.raises(LocatorMiss, match="matches one element"):
            await resolve(conn, page, pid, "save")
        assert get_locator(conn, pid, "save") == original
        return
    result = await resolve(conn, page, pid, "save")
    assert result.healed and result.a11y_regressed and result.target is target
    assert result.stored.test_id == "new" and result.stored.aria_role is None
    cached = await resolve(conn, page, pid, "save")
    assert cached.anchor == "test_id" and not cached.healed
    assert conn.execute("SELECT count(*) FROM signals").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("unique", [True, False])
async def test_frame_ref_keeps_only_unique_anchors_and_disposes_handles(unique: bool) -> None:
    page = Mock(spec=Page)
    target = page.get_by_ref.return_value
    target.count = AsyncMock(return_value=1)
    target.evaluate = AsyncMock(return_value={"testId": "shared", "selector": "#shared"})
    owner = Mock(evaluate=AsyncMock(return_value="#editor"), dispose=AsyncMock())
    frame = Mock(parent_frame=Mock(parent_frame=None), frame_element=AsyncMock(return_value=owner))
    handle = Mock(owner_frame=AsyncMock(return_value=frame), dispose=AsyncMock())
    target.element_handle = AsyncMock(return_value=handle)
    root = page.frame_locator.return_value
    root.get_by_test_id.return_value.count = AsyncMock(return_value=2)
    root.locator.return_value.count = AsyncMock(return_value=2)
    root.get_by_role.return_value.count = AsyncMock(return_value=1 if unique else 2)
    loc = await anchors_from_ref(page, 1, "e2", '- button "Save" [ref=e2]')
    owner.dispose.assert_awaited_once()
    handle.dispose.assert_awaited_once()
    if unique:
        assert loc == Locator(
            page_id=1, intent="save button", frame_chain="#editor", aria_role="button", aria_name="Save"
        )
    else:
        assert loc is None
