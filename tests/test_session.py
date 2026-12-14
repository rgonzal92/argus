"""The browser command handlers (spec section 8.3), transport-neutral, on a lease against the twin: goto,
snapshot, click, fill, select, press, wait, eval and screenshot. Elements are named by ref or by intent; a ref that
worked is offered back as an intent; every output is fenced, capped and booked, and lists the monitor hits and the
network refusals since the previous command. goto replays a page's verified macro."""

import asyncio
import re
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest
from playwright.async_api import Error, Page

from argus.core.enums import MacroOp, SignalKind, TokenKind
from argus.core.models import Locator, MacroStep, MonitorHit, NavMacro
from argus.core.sanitize import MASK, est_tokens
from argus.integrations import session as session_module
from argus.integrations.browser_pool import Lease
from argus.integrations.macros import Replay, replay
from argus.integrations.netlayer import Block
from argus.integrations.session import (
    MAX_BATCH,
    LeaseBrowser,
    PageMonitor,
    ProbeRunner,
    Session,
    SessionError,
    batch_steps,
)
from argus.integrations.snapshot import MAX_TOKENS
from argus.store import db
from argus.store.cas import CAS
from argus.store.events import token_totals
from argus.store.navigation import get_locator, record_replay, save_locator, save_macro
from argus.store.pages import ensure_page, page_for_path
from synthetic_twin.app.server import LIVE_UNIT, Twin
from twin_browser import BROWSER, DENY_HTTP, DENY_ROUTE, TwinStore, main_frame

UNITS = "/devices/units"
SETTINGS_2 = "/devices/units/unit-02/settings"
TRANSFER = "/config-tool/transfer"  # the config-tool module: its shell and frame fit one capped snapshot
CT_01 = "Copy office comfort to tower floors"  # config transfer ct-01, org-central's only one
MODULES = 'navigation "Modules"'  # the shell's top nav


class _FakeMonitor:
    def __init__(self, *hits: MonitorHit) -> None:
        self._hits = list(hits)
        self.collected: list[str] = []

    async def collect(self, page: Page | None = None) -> list[MonitorHit]:
        self.collected.append(urlsplit(page.url).path if page is not None else "none")
        out, self._hits = list(self._hits), []
        return out

    async def settle(self) -> None:
        pass


def _session(
    lease: Lease,
    twin: Twin,
    store: TwinStore,
    monitor: PageMonitor | None = None,
    run_probe: ProbeRunner | None = None,
) -> Session:
    return Session(
        LeaseBrowser(lease, store.conn, twin.origin("app"), store.run_id, None, "explorer", monitor),
        store.conn,
        store.cas,
        base_url=twin.origin("app"),
        run_id=store.run_id,
        run_probe=run_probe,
    )


def test_batch_steps_are_checked_before_any_runs() -> None:
    raw = b'[{"op": "goto", "target": "/a"}, {"op": "fill", "target": "e1", "value": "x"}, '
    raw += b'{"op": "wait", "value": "idle"}]'
    assert batch_steps(raw) == [("goto", "/a", ""), ("fill", "e1", "x"), ("wait", "", "idle")]
    assert batch_steps(b'[{"op": "fill", "target": "e1", "value": ""}]') == [("fill", "e1", "")]  # clears the field
    bad = [
        b"",
        b"not json",
        b"{}",
        b"[]",
        ("[" + ",".join(['{"op": "press", "value": "a"}'] * (MAX_BATCH + 1)) + "]").encode(),
        b'[{"op": "eval", "value": "1"}]',
        b'[{"op": "click"}]',
        b'[{"op": "click", "target": ""}]',
        b'[{"op": "select", "target": "e1", "value": ""}]',
        b'[{"op": "press", "value": "Tab", "target": "e1"}]',
        b'[{"op": "fill", "target": "e1", "value": 7}]',
        b'["goto"]',
    ]
    for raw in bad:
        with pytest.raises(ValueError, match="browser batch"):
            batch_steps(raw)


def _ref(text: str, pattern: str) -> str:
    m = re.search(pattern + r"(?: \[[^\]]*\])* \[ref=((?:f\d+)?e\d+)\]", text)
    assert m, text
    return m.group(1)


async def _frame(s: Session, within: str = "", depth: int | None = None) -> str:
    """A snapshot scoped to the module iframe (`depth` levels of it), or to the element `within` names inside it:
    the admin shell's top and side nav alone fill a capped full snapshot of a main-module page, so the frame is
    reached as the cut note says, by its ref."""
    inside = await s.snapshot(scope=_ref(await s.snapshot(depth=3), "iframe"), depth=depth)
    return await s.snapshot(scope=_ref(inside, within)) if within else inside


@BROWSER
async def test_goto_and_snapshot_show_fenced_refs_and_book_tokens(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    before = {t.kind: t.entries for t in token_totals(twin_store.conn)}.get(TokenKind.BROWSER_OUTPUT, 0)
    s = _session(admin, twin, twin_store)
    out = await s.goto(TRANSFER)
    assert out.startswith("<untrusted_evidence nonce=")
    assert re.search(rf'button "Delete {CT_01}" \[ref=f\d+e\d+\]', out), out
    scoped = await s.snapshot(_ref(out, MODULES), depth=2)
    assert 'link "Config Tool"' in scoped and CT_01 not in scoped
    after = {t.kind: t.entries for t in token_totals(twin_store.conn)}[TokenKind.BROWSER_OUTPUT]
    assert after == before + 2


@BROWSER
async def test_click_by_ref_reports_changes_and_offers_an_intent(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    s = _session(admin, twin, twin_store)
    intent = f"delete {CT_01.lower()} button"
    out = await s.goto(TRANSFER)
    out = await s.click(_ref(out, rf'button "Delete {CT_01}"'))  # opens the delete dialog; nothing is deleted
    assert f'intent "{intent}"' in out
    assert re.search(r'^\+ .*heading "Delete transfer\?"', out, re.M), out
    pid = page_for_path(twin_store.conn, TRANSFER)
    assert pid is not None and get_locator(twin_store.conn, pid, intent) is not None
    assert [(t.step.op, t.step.target) for t in s.steps] == [
        (MacroOp.GOTO, TRANSFER),
        (MacroOp.CLICK, intent),
    ]

    with pytest.raises(SessionError, match="not in the latest snapshot"):
        await s.click("e999")
    with pytest.raises(SessionError, match="no locator"):
        await s.click("an intent nobody saved")


@BROWSER
async def test_fill_select_press_wait_eval_and_screenshot(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    s = _session(admin, twin, twin_store)
    out = await s.goto(SETTINGS_2)
    # the org switch comes first: switching org drops a settings edit in progress
    out = await s.select(_ref(out, r'combobox "Organization"'), "org-utc")
    assert 'intent "organization combobox"' in out
    page = await admin.page()
    assert await page.get_by_test_id("TopNav-orgSwitcher-select").input_value() == "org-utc"
    form = 'form "Unit settings"'
    await s.click(_ref(await _frame(s, form), r'button "Edit"'))  # the fields stay disabled until Edit
    out = await s.fill(_ref(await _frame(s, form), r'spinbutton "Airflow limit"'), "150")
    assert 'intent "airflow limit spinbutton"' in out and "150" in out
    await s.click("airflow limit spinbutton")  # an intent now; confirms its locator
    await s.press("Tab")
    out = await s.click(_ref(await _frame(s, form), r'button "Save"'))
    await s.wait("Settings saved")
    assert "Settings saved" in await _frame(s, depth=4)  # the toast, past the shell in the wait's own snapshot
    await s.wait("idle")
    assert "Settings saved" in await _frame(s, depth=4)
    assert '"Fan Coil South 1: Settings"' in await s.eval("document.title")  # the module sets the title
    assert '{"a":[1,2]}' in await s.eval("({a: [1, 2]})")
    long = await s.eval("'x'.repeat(10000)")
    assert "x" * 100 in long and est_tokens(long) <= MAX_TOKENS + 40
    shot = await s.screenshot()
    digest = re.search(r"evidence ([0-9a-f]{16,})", shot)
    assert digest and twin_store.cas.get(digest.group(1))[:8] == b"\x89PNG\r\n\x1a\n"
    ops = [t.step.op for t in s.steps]
    assert ops == [
        MacroOp.GOTO,
        MacroOp.SELECT,
        MacroOp.CLICK,
        MacroOp.FILL,
        MacroOp.CLICK,
        MacroOp.PRESS,
        MacroOp.CLICK,
        MacroOp.WAIT,
        MacroOp.WAIT,
    ]
    macro = await s.harvest("save settings of unit 2")
    assert macro is not None and macro.writes  # UpdateUnitSettings went out
    with pytest.raises(SessionError, match="eval"):
        await s.eval("throw new Error('boom')")


@BROWSER
async def test_eval_and_a_snapshot_can_be_scoped_into_the_cross_origin_iframe(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    """`eval` ran in the top document only, where a cross-origin frame's document cannot be read."""
    s = _session(admin, twin, twin_store)
    await s.goto(UNITS)
    await main_frame(await admin.page()).get_by_role("link", name="Fan Coil South 1").wait_for()
    frame = _ref(await s.snapshot(depth=3), "iframe")
    inside = await s.snapshot(scope=frame)
    assert 'heading "Units"' in inside, "an iframe's ref shows what is in the frame"
    grid = await s.snapshot(scope=_ref(inside, 'region "Units"'))  # its first row stays when the rest fold
    top, links = "String(window === window.top)", "String(document.querySelectorAll('a[href]').length > 1)"
    assert '"true"' in await s.eval(top)
    assert "null" in await s.eval("document.querySelector('#module-main').contentDocument")
    for scope in (frame, _ref(grid, r'link "[^"]+"')):  # the iframe itself, and an element inside it
        assert '"false"' in await s.eval(top, scope) and '"true"' in await s.eval(links, scope)
    assert "cut to fit" not in await s.eval("'x'.repeat(10000)", frame)
    with pytest.raises(SessionError, match="not in the latest snapshot"):
        await s.eval(top, "e999")


@BROWSER
async def test_a_password_fill_is_never_echoed_or_harvested(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    s = _session(admin, twin, twin_store)
    await s.goto(UNITS)
    page = await admin.page()
    await page.set_content('<label>Password <input type="password" id="pw"></label><button id="go">Go</button>')
    snap = await s.snapshot()  # set_content keeps the URL, so the page is still /devices/units
    out = await s.fill(_ref(snap, r'textbox "Password"'), "hunter2-secret")
    assert "hunter2-secret" not in out
    assert s.steps[-1].secret and s.steps[-1].step.target == "password textbox"
    macro = await s.harvest("sign in form")
    assert macro is not None and [st.op for st in macro.steps] == [MacroOp.GOTO]
    stored = twin_store.conn.execute("SELECT steps FROM nav_macros WHERE name = 'sign in form'").fetchone()[0]
    assert "hunter2" not in stored and "password" not in stored


@BROWSER
async def test_outputs_list_monitor_hits_and_refusals_since_the_last_command(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _FakeMonitor(
        MonitorHit(
            kind=SignalKind.HYDRATION, sig_key="h1", message="Text content did not match", url="/zone-reports", ts_ms=1
        )
    )
    s = _session(admin, twin, twin_store, mon)
    out = await s.goto("/zone-reports")
    assert "monitor hydration: Text content did not match" in out and mon.collected == ["/zone-reports"]
    out = await s.eval(f"fetch('{DENY_ROUTE.replace('*', 'reset')}').then(() => 'sent', () => 'refused')")
    assert "monitor" not in out  # drained already
    assert "blocked by deny.routes" in out and '"refused"' in out
    assert "blocked" not in await s.eval("1")


@BROWSER
async def test_goto_replays_the_pages_verified_macro(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    settings_3 = "/devices/units/unit-03/settings"
    pid = page_for_path(twin_store.conn, settings_3)
    assert pid is not None
    with db.write(twin_store.conn):
        save_locator(
            twin_store.conn,
            Locator(
                page_id=pid,
                intent="help button",
                frame_chain="#module-main",
                aria_role="button",
                aria_name="Help",
            ),
            "a",
            run_id=twin_store.run_id,
        )
        save_macro(
            twin_store.conn,
            NavMacro(
                name="unit 3 settings help",
                target_page_id=pid,
                steps=(
                    MacroStep(op=MacroOp.GOTO, target=settings_3),
                    MacroStep(op=MacroOp.CLICK, target="help button"),
                ),
            ),
            source_run=twin_store.run_id,
        )
    s = _session(admin, twin, twin_store)
    out = await s.goto(settings_3)
    assert "replayed macro" not in out  # not verified yet
    with db.write(twin_store.conn):
        twin_store.conn.execute("UPDATE nav_macros SET verified_build = 'a' WHERE name = 'unit 3 settings help'")
    out = await s.goto(settings_3)
    assert "replayed macro unit 3 settings help" in out
    assert re.search(r'button "Close help"', await _frame(s, 'dialog "Settings help"', depth=3)), (
        out
    )  # the drawer the macro opened
    page = await admin.page()
    assert await main_frame(page).get_by_role("button", name="Close help").is_visible()


@BROWSER
async def test_probes_use_the_injected_probe_runner(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    s = _session(admin, twin, twin_store)
    with pytest.raises(SessionError, match="unknown probe 'nav_resilience'"):
        await s.probe("nav_resilience")

    async def fake(session: Session, name: str, form: str | None) -> str:
        return f"ran {name} on {form}"

    probe: ProbeRunner = fake
    s2 = _session(admin, twin, twin_store, run_probe=probe)
    assert "ran fake on save form" in await s2.probe("fake", "save form")


@BROWSER
async def test_goto_and_replay_never_replay_a_macro_that_writes(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    overview = f"/devices/units/{LIVE_UNIT}/overview"
    pid = page_for_path(twin_store.conn, overview)
    assert pid is not None
    with db.write(twin_store.conn):
        for intent, test_id in (
            ("schedule check button", "UnitOverview-scheduleCheck-button"),
            ("confirm button", "ConfirmCheckDialog-confirm-button"),
        ):
            save_locator(
                twin_store.conn, Locator(page_id=pid, intent=intent, frame_chain="#module-main", test_id=test_id), "a"
            )
        steps = tuple(
            MacroStep(op=op, target=t)
            for op, t in (
                (MacroOp.GOTO, overview),
                (MacroOp.CLICK, "schedule check button"),
                (MacroOp.CLICK, "confirm button"),
            )
        )
        save_macro(twin_store.conn, NavMacro(name="schedule check", target_page_id=pid, steps=steps, writes=True))
        twin_store.conn.execute("UPDATE nav_macros SET verified_build = 'a' WHERE name = 'schedule check'")
    before = set(twin.unit_checks)
    out = await _session(admin, twin, twin_store).goto(overview)
    assert "replayed macro" not in out and set(twin.unit_checks) == before
    macro = NavMacro(name="schedule check", target_page_id=pid, steps=steps, writes=True)
    r = await replay(twin_store.conn, admin, macro, base_url=twin.origin("app"), build="a")
    assert (r.ok, r.steps_done) == (False, 0) and "writes" in r.error and set(twin.unit_checks) == before
    verified = twin_store.conn.execute("SELECT verified_build FROM nav_macros WHERE name = 'schedule check'").fetchone()
    assert verified[0] == "a"  # a refusal is not a failed replay


@BROWSER
async def test_harvest_marks_a_write_that_polling_pushed_out_of_the_call_log(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    s = _session(admin, twin, twin_store)
    await s.goto(SETTINGS_2)
    await s.click(_ref(await _frame(s), r'button "Edit"'))
    await s.click(_ref(await _frame(s), r'button "Save"'))
    await s.wait("Settings saved")
    admin.network.calls.clear()  # as if 500 polling calls had come after the save
    macro = await s.harvest("save settings, then polling")
    assert macro is not None and macro.writes
    await s.goto(SETTINGS_2)
    reads = await s.harvest("open unit 2 settings")
    assert reads is not None and not reads.writes


@BROWSER
async def test_a_ref_never_takes_the_intent_of_another_element(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    s = _session(admin, twin, twin_store)
    await s.goto(UNITS)
    page = await admin.page()
    await page.set_content('<button>Save</button><iframe id="inner" srcdoc="<button>Save</button>"></iframe>')
    await page.frame_locator("#inner").get_by_role("button", name="Save").wait_for()

    async def save_ref(in_frame: bool) -> str:
        m = re.search(
            r'button "Save" \[ref=(f\d+e\d+)\]' if in_frame else r'button "Save" \[ref=(e\d+)\]', await s.snapshot()
        )
        assert m
        return m.group(1)

    assert 'intent "save button" saved' in await s.click(await save_ref(False))
    assert 'intent "save button 2" saved' in await s.click(await save_ref(True))
    assert 'intent "save button" saved' in await s.click(await save_ref(False))  # the same element keeps its intent
    pid = page_for_path(twin_store.conn, UNITS)
    assert pid is not None
    shell, inner = get_locator(twin_store.conn, pid, "save button"), get_locator(twin_store.conn, pid, "save button 2")
    assert shell is not None and inner is not None and (shell.frame_chain, inner.frame_chain) == ("", "#inner")


@BROWSER
async def test_a_scoped_snapshot_by_ref_does_not_build_an_intent(
    admin: Lease, twin: Twin, twin_store: TwinStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _session(admin, twin, twin_store)
    out = await s.goto(UNITS)

    async def never(*_: object) -> None:
        raise AssertionError("a scoped snapshot built anchors for its ref")

    monkeypatch.setattr(session_module, "anchors_from_ref", never)
    assert 'link "Config Tool"' in await s.snapshot(_ref(out, MODULES), depth=2)
    assert "evidence" in await s.screenshot(_ref(out, MODULES))


@BROWSER
async def test_session_collects_from_monitor_once_per_output_and_batch(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    mon = _FakeMonitor()
    s = _session(admin, twin, twin_store, mon)
    await s.goto(UNITS)
    await s.batch([("goto", UNITS, ""), ("wait", "", "Units")])
    assert mon.collected == [UNITS, UNITS]


@BROWSER
async def test_a_ref_from_a_scoped_snapshot_is_described_by_that_snapshot_first(
    admin: Lease, twin: Twin, twin_store: TwinStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = _session(admin, twin, twin_store)
    out = await s.goto(UNITS)
    scoped = await s.snapshot(_ref(out, MODULES), depth=2)
    first, full, seen = s._scoped, s._shown, list[str]()

    async def anchors(page: Page, page_id: int, ref: str, text: str = "") -> None:
        seen.append(text)

    monkeypatch.setattr(session_module, "anchors_from_ref", anchors)
    await s.click(_ref(scoped, 'link "Config Tool"'))
    assert first and full and seen == [f"{first}\n{full}"]  # the older full snapshot renumbers: it must not shadow


@BROWSER
async def test_a_blocked_write_is_not_counted_as_a_write(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    s = _session(admin, twin, twin_store)
    await s.goto(UNITS)
    mark = admin.network.allowed_writes
    post = "fetch('{}', {{method: 'POST', body: '{{}}'}}).then(() => 'sent', () => 'refused')"
    out = await s.eval(post.format(DENY_HTTP.path.replace("*", "purge")))
    assert '"refused"' in out and "blocked by deny.http" in out
    assert admin.network.allowed_writes == mark, "the request never left the browser"
    await s.eval(post.format("/v1/traces"))  # a trace export from the page's own telemetry
    assert admin.network.allowed_writes == mark, "noise is no write"
    assert (m := await s.harvest("read only units")) is not None and not m.writes
    await s.eval(post.format("/api/not-denied"))
    assert admin.network.allowed_writes == mark + 1
    assert (w := await s.harvest("writing units")) is not None and w.writes


@BROWSER
async def test_a_host_that_is_no_staging_host_is_named_once_and_a_deny_rule_every_time(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    """A page's telemetry posts on every command: each output carried its refusals again."""
    s = _session(admin, twin, twin_store)
    await s.goto(UNITS)
    post = "fetch('{}', {{method: 'POST', body: '{{}}'}}).then(() => 'sent', () => 'refused')"
    beacon, denied = (
        post.format("https://Beacon.Example.com/collect"),
        post.format(DENY_HTTP.path.replace("*", "purge")),
    )
    first = await s.eval(beacon)
    assert '"refused"' in first and "blocked by staging_hosts 'beacon.example.com'" in first
    assert "(more writes to this host are refused without a line)" in first
    again = await s.eval(beacon)
    assert '"refused"' in again and "blocked by" not in again
    assert admin.network.refused_hosts == {"beacon.example.com"}
    for _ in range(2):
        assert "blocked by deny.http" in await s.eval(denied)
    assert admin.network.refused_hosts == {"beacon.example.com"}, "only hosts that are no staging host"


@BROWSER
async def test_a_stale_scoped_snapshot_cannot_misname_a_ref(admin: Lease, twin: Twin, twin_store: TwinStore) -> None:
    """Playwright binds a ref to its element's role and name, and never reuses one on the page: a renamed element
    gets a new ref, so an older scoped snapshot cannot describe a ref differently from the latest full one."""
    s = _session(admin, twin, twin_store)
    await s.goto(UNITS)
    page = await admin.page()
    await page.set_content('<nav><button id="a">Hold</button></nav><button id="b">Keep</button>')
    scoped = await s.snapshot(_ref(await s.snapshot(), "navigation"), depth=2)
    old = _ref(scoped, 'button "Hold"')
    await page.evaluate("[a.textContent, b.textContent] = ['Keep', 'Hold']")  # the names swap
    full = await s.snapshot()
    ref = _ref(full, 'button "Keep"')
    assert ref != old and f"[ref={old}]" not in full
    with pytest.raises(SessionError, match="not in the latest snapshot"):
        await s.click(old)
    assert 'intent "keep button" saved' in await s.click(ref)
    pid = page_for_path(twin_store.conn, UNITS)
    assert pid is not None and get_locator(twin_store.conn, pid, "hold button") is None
    loc = get_locator(twin_store.conn, pid, "keep button")
    assert loc is not None and (loc.aria_role, loc.aria_name, loc.stable_selector) == ("button", "Keep", "#a")


@BROWSER
async def test_a_full_snapshot_drops_an_older_scoped_one_across_navigation(
    admin: Lease, twin: Twin, twin_store: TwinStore
) -> None:
    """A new page (a tab, a reopened context) numbers its refs from e1 again, so a ref from an older scoped
    snapshot may name another element: a full snapshot drops it, and a click reads the latest full snapshot."""
    s = _session(admin, twin, twin_store)
    await s.goto(UNITS)
    page = await admin.page()
    await page.set_content('<nav><button id="a">Stay</button></nav>')
    scoped = await s.snapshot(_ref(await s.snapshot(), "navigation"), depth=2)
    old = _ref(scoped, 'button "Stay"')
    await s.goto(UNITS)
    await page.set_content('<nav><button id="b">Leave</button></nav>')
    ref = _ref(await s.snapshot(), 'button "Leave"')
    assert s._scoped == ""  # its refs could name elements of the page it came from
    assert 'intent "leave button" saved' in await s.click(ref)
    pid = page_for_path(twin_store.conn, UNITS)
    assert pid is not None and get_locator(twin_store.conn, pid, "stay button") is None
    loc = get_locator(twin_store.conn, pid, "leave button")
    assert loc is not None and (loc.aria_role, loc.aria_name) == ("button", "Leave"), (old, ref, loc)


class MemoryBrowser:
    def __init__(self) -> None:
        self.snapshots: list[str] = []
        self.hits: list[MonitorHit] = []
        self.waits = 0

    replayed = False
    writes = 0
    pid: int | None = None
    blocks: tuple[Block, ...] = ()

    def allowed_writes(self) -> int:
        return self.writes

    def drain_blocks(self) -> tuple[Block, ...]:
        return self.blocks

    async def open(self, url: str) -> None:
        if url.endswith("/error"):
            raise SessionError("offline")
        self.url = url

    async def missing(self) -> str:
        return "404"

    async def eval(self, expression: str, scope: str | None = None, *, refs: str = "") -> object:
        return {"scope": scope, "expression": expression}

    async def replay(self, macro: NavMacro) -> Replay:
        return Replay(self.replayed, 0, "missing")

    async def press(self, key: str) -> None:
        return

    async def wait_text(self, what: str) -> None:
        return

    async def screenshot(self, scope: str | None = None, *, refs: str = "") -> bytes:
        return b"image"

    async def snapshot(self, scope: str | None = None, depth: int | None = None, *, refs: str = "") -> str:
        return "scoped e2" if scope else "full e1"

    async def act(self, op: MacroOp, element: str, value: str, *, refs: str = "") -> session_module.ActResult:
        self.snapshots.append(refs)
        if element == "missing" or (element == "e2" and "scoped" not in refs):
            raise SessionError("missing or stale")
        if element == "cancel":
            raise asyncio.CancelledError
        if op is MacroOp.FILL:
            return session_module.ActResult(value=MASK, secret=True)
        if element == "offer" and self.pid:
            return session_module.ActResult(
                value=value, offered=Locator(page_id=self.pid, intent="item", test_id="item")
            )
        if element == "save":
            return session_module.ActResult(value=value, stored_intent=element, healed="test_id", a11y_regressed=True)
        return session_module.ActResult(value=value)

    async def settle(self, quiet_ms: int | None = 100, *, reuse: bool = False) -> bool:
        self.waits += int(not reuse)
        return True

    async def collect(self) -> session_module.Collected:
        hits, self.hits = self.hits, []
        return hits, self.pid, "/items"


@pytest.mark.asyncio
async def test_memory_session_partial_batch_and_cancel(conn: sqlite3.Connection, tmp_path: Path) -> None:
    browser = MemoryBrowser()
    session = Session(browser, conn, CAS(tmp_path / "cas"), base_url="https://app.example.com")
    await session.snapshot()
    await session.snapshot("e1")
    browser.hits.append(
        MonitorHit(
            kind=SignalKind.JS_ERROR, sig_key="err", message="bad view", url="", ts_ms=1, evidence_cas=("proof",)
        )
    )
    out = await session.batch([("fill", "e2", "secret-one"), ("click", "missing", "")])
    assert browser.snapshots[1].startswith("scoped e2") and "batch stopped at step 2" in out
    assert "bad view" in out and session.evidence == ["proof"] and browser.waits == 2
    assert "secret-one" not in out and [s.value for s in session.last_steps] == [MASK]
    with pytest.raises(SessionError, match="stale"):
        await session.click("e2")
    with pytest.raises(asyncio.CancelledError):
        await session.batch([("click", "e1", ""), ("click", "cancel", "")])
    assert [s.target for s in session.last_steps] == ["e1"]
    assert "full e1" in await session.snapshot()
    before = browser.waits
    await session.batch([("click", "e1", "")])
    assert browser.waits == before + 1


@pytest.mark.asyncio
async def test_memory_browser_navigation_actions_and_harvest(conn: sqlite3.Connection, tmp_path: Path) -> None:
    browser = MemoryBrowser()
    session = Session(browser, conn, CAS(tmp_path / "cas"), base_url="https://example.test")
    assert await session.harvest("empty") is None
    pid = browser.pid = ensure_page(conn, "/items")
    save_macro(conn, NavMacro("items", pid, (MacroStep(op=MacroOp.GOTO, target="/items"),)))
    record_replay(conn, "items", True, "a")
    text = await session.goto("/items")
    assert "macro items failed" in text and "not found" in text and browser.url == "https://example.test/items"
    browser.replayed = True
    assert "replayed macro" in await session.goto("/items")
    assert "saved from ref" in await session.click("offer")
    assert "a11y regression" in await session.click("save")
    await session.press("Tab")
    await session.wait("password=private-example")
    assert session.steps[-1].secret and session.last_steps[-1].value == "password=[masked]"
    assert '"scope":"e1"' in await session.eval("1", "e1")
    browser.writes += 1
    saved = await session.harvest("saved")
    assert saved and saved.writes and all("private-example" not in step.value for step in saved.steps)
    browser.blocks = (Block(rule="staging_hosts", entry="example.test", method="POST", url="https://example.test"),)
    assert "more writes" in await session.screenshot()
    assert session.cas.get(session.evidence[-1]) == b"image"
    assert "more writes" not in await session.snapshot()
    browser.blocks = (
        Block(
            rule="staging_hosts",
            entry="beacon.example.com",
            method="POST",
            url="https://beacon.example.com/collect",
            telemetry=True,
        ),
    )
    assert "reviewed telemetry to beacon.example.com was blocked" in await session.snapshot()
    assert "reviewed telemetry" not in await session.snapshot()
    browser.blocks = (
        Block(rule="staging_hosts", entry="beacon.example.com", method="POST", url="https://beacon.example.com/login"),
    )
    assert "blocked by staging_hosts" in await session.snapshot()
    assert "goto failed" in await session.goto("https://other.example.test/error")
    assert "batch stopped" in await session.batch([("goto", "/error", "")])
    assert "1 of 1" in await session.batch([("goto", "/new", "")])
    await session.wait("idle")
    with pytest.raises(SessionError):
        await session.probe("unknown")

    async def probe(s: Session, name: str, form: str | None) -> str:
        return "observed"

    session.run_probe = probe
    assert "observed" in await session.probe("sample")


@pytest.mark.asyncio
async def test_lease_browser_masks_secrets_and_scopes_evaluation(conn: sqlite3.Connection) -> None:
    page = Mock(
        url="https://example.test/form",
        frames=[],
        wait_for_load_state=AsyncMock(),
        aria_snapshot=AsyncMock(side_effect=[Error("navigation"), "ready"]),
    )
    target = Mock(
        count=AsyncMock(return_value=1),
        evaluate=AsyncMock(return_value=True),
        fill=AsyncMock(),
        element_handle=AsyncMock(),
    )
    page.get_by_ref.return_value = target
    lease = Mock(page=AsyncMock(return_value=page))
    lease.network.idle = AsyncMock(return_value=True)
    lease.network.cfg.redirects = ()
    lease.network.allowed_writes = 2
    lease.network.drain_blocks.return_value = []
    browser = LeaseBrowser(lease, conn, "https://example.test", None, None, "tester", None)
    assert await browser.snapshot() == "ready"
    page.wait_for_load_state.assert_awaited_once()
    assert browser.allowed_writes() == 2 and not browser.drain_blocks()
    assert await browser.settle(None)
    result = await browser.act(MacroOp.FILL, "e1", "sentinel")
    assert result.secret and result.value == MASK
    target.evaluate.side_effect = Error("changed")
    target.fill.side_effect = Error("sentinel")
    with pytest.raises(SessionError, match="secret input failed"):
        await browser.act(MacroOp.FILL, "e1", "sentinel")
    handle = target.element_handle.return_value
    handle.content_frame.return_value.evaluate.return_value = 1
    handle.owner_frame.return_value.evaluate.return_value = 2
    assert await browser.eval("x", "e1") == 1
    handle.content_frame.return_value = None
    assert await browser.eval("x", "e1") == 2
    page.keyboard.press = AsyncMock()
    await browser.press("Tab")
    page.screenshot = AsyncMock(return_value=b"image")
    assert await browser.screenshot() == b"image"
    page.goto = AsyncMock(return_value=Mock(status=404))
    await browser.open(page.url)
    assert "404" in await browser.missing()
    assert await browser.collect() == ((), None, "/form")
    with pytest.raises(SessionError):
        await browser.act(MacroOp.CLICK, "unknown", "")
    target.count.side_effect = Error("gone")
    with pytest.raises(SessionError, match="new snapshot"):
        await browser.act(MacroOp.CLICK, "e1", "")
    page.goto.side_effect = Error("offline")
    with pytest.raises(SessionError, match="offline"):
        await browser.open(page.url)

    target.count.side_effect = None
    target.screenshot = AsyncMock(return_value=b"scope")
    assert await browser.screenshot("e1") == b"scope"
    pid = ensure_page(conn, "/form")
    save_locator(conn, Locator(page_id=pid, intent="save", test_id="ok"), None)
    page.get_by_test_id.return_value = target
    target.click = AsyncMock()
    assert (await browser.act(MacroOp.CLICK, "save", "")).stored_intent == "save"
    with pytest.raises(SessionError, match="no locator"):
        await browser.act(MacroOp.CLICK, "missing", "")
    macro = NavMacro("write", pid, (), writes=True)
    assert not (await browser.replay(macro)).ok
    page.frames = [Mock()]
    page.frames[0].get_by_text.return_value.filter.return_value.count = AsyncMock(return_value=1)
    await browser.wait_text("ready")
    await browser.settle()
    assert await browser.settle(reuse=True)
