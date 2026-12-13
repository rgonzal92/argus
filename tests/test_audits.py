"""Audits: the built-in WCAG checks (each one fires on a planted page, in the main frame and in an iframe),
the overflow check at 390x844 and 1440x900 (the twin's report table overflows at 390 only), the Pillow
perceptual diff against a stored visual baseline, and the screenshot it compares (canvases masked in every frame)."""

import asyncio
import io
import sqlite3
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest
from PIL import Image, ImageDraw
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from argus.core.enums import SignalKind
from argus.core.models import Viewport
from argus.integrations import audits
from argus.integrations.audits import DRIFT_RATIO, layout, perceptual_diff, wcag
from argus.integrations.browser_pool import Lease
from argus.integrations.netlayer import Net
from argus.store import db
from argus.store.cas import CAS
from argus.store.pages import ensure_page
from argus.store.signals import add_baseline, get_baseline
from synthetic_twin.app.server import LIVE_UNIT, Twin
from twin_browser import BROWSER, app_url, config_tool_frame, main_frame

# ---------------------------------------------------------------- perceptual diff (no browser)


def _png(boxes: int = 0, size: tuple[int, int] = (1440, 900)) -> bytes:
    img = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle((40, 40, 600, 120), fill="navy")  # a header bar
    for i in range(boxes):
        draw.rectangle((100 + i * 300, 300, 350 + i * 300, 700), fill="crimson")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_perceptual_diff_stores_a_baseline_then_measures_drift(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "argus.db")
    cas = CAS(tmp_path / "cas")
    with db.write(conn):
        page_id = ensure_page(conn, "/zone-reports")
    first = asyncio.run(perceptual_diff(conn, cas, page_id, "1440x900", _png()))
    assert first.baseline_created and first.ratio == 0.0 and not first.drifted
    assert get_baseline(conn, page_id, "1440x900") == first.image_cas
    assert cas.get(first.image_cas) == _png()

    same = asyncio.run(perceptual_diff(conn, cas, page_id, "1440x900", _png()))
    assert not same.baseline_created and same.ratio < 0.001 and not same.drifted

    changed = asyncio.run(perceptual_diff(conn, cas, page_id, "1440x900", _png(boxes=3)))
    assert changed.ratio > DRIFT_RATIO and changed.drifted
    assert get_baseline(conn, page_id, "1440x900") == first.image_cas  # a drift never replaces the baseline

    taller = asyncio.run(perceptual_diff(conn, cas, page_id, "1440x900", _png(size=(1440, 1800))))
    assert taller.drifted  # a different size is compared after scaling, not refused
    assert get_baseline(conn, page_id, "390x844") is None
    conn.close()


def test_a_baseline_another_process_stores_first_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, other = db.connect(tmp_path / "argus.db"), db.connect(tmp_path / "argus.db")
    cas = CAS(tmp_path / "cas")
    with db.write(conn):
        page_id = ensure_page(conn, "/zone-reports")
    theirs = cas.put(_png(boxes=3))
    read = get_baseline  # the function audits imported

    def racing(c: sqlite3.Connection, pid: int, viewport: Viewport, *, tenant: str = "") -> str | None:
        found = read(c, pid, viewport, tenant=tenant)
        with db.write(other):  # another process stores its first screenshot right after this read
            add_baseline(other, pid, viewport, theirs, tenant=tenant)
        return found

    monkeypatch.setattr(audits, "get_baseline", racing)
    result = asyncio.run(perceptual_diff(conn, cas, page_id, "1440x900", _png()))
    assert not result.baseline_created and result.drifted  # compared with the baseline that won
    assert get_baseline(conn, page_id, "1440x900") == theirs
    conn.close()
    other.close()


# ---------------------------------------------------------------- masked screenshots


CANVAS_PAGE = """<!doctype html><html><body style="margin:0">
<div id="block" style="width:1000px;height:300px;background:white"></div>
<iframe style="border:0;width:900px;height:500px" srcdoc="<body style='margin:0'>
<canvas width='880' height='480'></canvas></body>"></iframe>
</body></html>"""


@BROWSER
async def test_the_screenshot_masks_canvases_in_child_frames(anon: Lease) -> None:
    page = await anon.page()
    await page.set_viewport_size({"width": 1440, "height": 900})
    await page.set_content(CANVAS_PAGE)
    canvas = page.frames[-1].locator("canvas")
    await canvas.wait_for()

    async def paint(fill: str) -> None:
        await canvas.evaluate(
            "(c, fill) => { const g = c.getContext('2d'); g.fillStyle = fill; g.fillRect(0, 0, 880, 480) }", fill
        )

    await paint("black")
    raw, masked = await page.screenshot(), await audits.screenshot(page)
    await paint("white")
    assert audits.changed_ratio(raw, await page.screenshot()) > DRIFT_RATIO  # unmasked, the canvas alone drifts
    assert audits.changed_ratio(masked, await audits.screenshot(page)) == 0.0
    await page.evaluate("document.getElementById('block').style.background = 'navy'")
    assert audits.changed_ratio(masked, await audits.screenshot(page)) > DRIFT_RATIO  # the rest of the page counts


class _Frame:
    def __init__(self, name: str, detached: bool = False) -> None:
        self.name, self.detached = name, detached

    def is_detached(self) -> bool:
        return self.detached

    def locator(self, selector: str) -> tuple[str, str]:
        return self.name, selector


class _Page:
    """Fails its first `fails` screenshots as a frame detaching mid-call would; the child frame is gone after one."""

    def __init__(self, fails: int) -> None:
        self.fails, self.masks = fails, list[object]()
        self.frames = [_Frame("main"), _Frame("child"), _Frame("gone", detached=True)]

    def locator(self, selector: str) -> tuple[str, str]:
        return "page", selector

    async def screenshot(self, *, mask: list[object], animations: str) -> bytes:
        assert animations == "disabled"
        self.masks.append(mask)
        if len(self.masks) <= self.fails:
            self.frames = self.frames[:1]
            raise PlaywrightError("Frame was detached")
        return b"png"


@pytest.mark.parametrize(
    ("fails", "masks"),
    [
        (0, [[("main", "canvas"), ("child", "canvas")]]),
        (1, [[("main", "canvas"), ("child", "canvas")], [("main", "canvas")]]),  # the frames are listed again
        (2, [[("main", "canvas"), ("child", "canvas")], [("main", "canvas")], [("page", "canvas")]]),
    ],
)
def test_a_frame_detaching_mid_screenshot_retries_then_masks_the_main_frame(fails: int, masks: list[object]) -> None:
    page = _Page(fails)
    assert asyncio.run(audits.screenshot(cast(Page, page))) == b"png"
    assert page.masks == masks


def test_a_screenshot_that_keeps_failing_raises() -> None:
    with pytest.raises(PlaywrightError):
        asyncio.run(audits.screenshot(cast(Page, _Page(fails=3))))


# ---------------------------------------------------------------- WCAG


PLANTED = """<!doctype html><html><body>
<button id="ok">Save</button><label>Name <input id="named"></label>
<button class="icon"></button>
<input id="nameless">
<input id="placeholder-only" placeholder="Email">
<section aria-labelledby="no-such-id">Orphan</section>
<div aria-modal="true" id="fake-modal">Are you sure?</div>
<div class="modal" style="position:fixed;top:0">Popup</div>
<p id="twice">one</p><p id="twice">two</p>
<div hidden><button></button></div>
<iframe srcdoc="<button></button>"></iframe>
</body></html>"""


async def _settle(net: Net) -> None:
    assert await net.idle(quiet_ms=300, timeout_ms=10_000), "the page never went quiet"


@BROWSER
async def test_each_wcag_check_fires_on_a_planted_page(anon: Lease) -> None:
    page = await anon.page()
    await page.set_content(PLANTED)
    await page.frames[-1].wait_for_load_state()
    found = await wcag(page)
    assert {f.kind for f in found} == {SignalKind.WCAG}
    by_rule = sorted((f.rule, f.selector) for f in found if f.frame_url == page.url)
    assert by_rule == [
        ("aria-labelledby", "body > section"),
        ("control-name", "#nameless"),
        ("control-name", "body > button.icon:nth-of-type(2)"),
        ("dialog-role", "#fake-modal"),
        ("dialog-role", "body > div.modal:nth-of-type(2)"),
        ("duplicate-id", "body > p:nth-of-type(1)"),
        ("label", "#placeholder-only"),
    ]
    in_frame = [(f.rule, f.selector) for f in found if f.frame_url != page.url]
    assert in_frame == [("control-name", "body > button")]
    assert all(f.message for f in found)


@BROWSER
async def test_sibling_wcag_findings_share_a_sig_key_but_keep_their_selectors(anon: Lease) -> None:
    page = await anon.page()
    await page.set_content('<body><nav><button class="icon"></button><button class="icon"></button></nav></body>')
    found = await wcag(page)
    assert sorted(f.selector for f in found) == [
        "body > nav > button.icon:nth-of-type(1)",
        "body > nav > button.icon:nth-of-type(2)",
    ]
    assert {f.sig_key for f in found} == {"control-name /blank body > nav > button.icon:nth-of-type(*)"}


def test_only_wcag_sig_keys_collapse_sibling_positions() -> None:
    assert audits.wcag_key("label div:nth-of-type(12) > input:nth-of-type(3)") == (
        "label div:nth-of-type(*) > input:nth-of-type(*)"
    )
    assert audits.wcag_key(audits.wcag_key("a:nth-of-type(2)")) == "a:nth-of-type(*)"  # idempotent
    assert audits.wcag_key("label #id") == "label #id"
    selector = "body > table:nth-of-type(2)"
    for kind in (SignalKind.OVERFLOW, SignalKind.BAD_TEXT, SignalKind.BROKEN_IMAGE):
        f = audits.Finding(kind=kind, rule="r", selector=selector, frame_url="http://app.example.com/a", message="m")
        assert f.sig_key == f"r /a {selector}"  # a layout or text finding keeps its exact position


def test_a_sections_findings_key_as_its_host_pages_do() -> None:
    def key(url: str) -> str:
        return audits.Finding(kind=SignalKind.WCAG, rule="r", selector="b", frame_url=url, message="m").sig_key

    assert key("http://app.example.com/units/7#side-panel") == key("http://app.example.com/units/7") == "r /units/:id b"


@BROWSER
async def test_the_twin_pages_pass_the_wcag_checks(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    for path, frame, ready in (
        ("/devices/units", main_frame, "UnitsGrid-name-link"),
        (f"/devices/units/{LIVE_UNIT}/overview", main_frame, "UnitOverview-scheduleCheck-button"),
        (f"/devices/units/{LIVE_UNIT}/settings", main_frame, "UnitSettings-edit-button"),
        ("/zone-reports", main_frame, "ZoneReports-zone-row"),
        ("/config-tool/transfer", config_tool_frame, "ConfigTransfer-row"),
    ):
        await page.goto(app_url(twin, path))
        await frame(page).get_by_test_id(ready).first.wait_for()
        await _settle(admin.network)
        found = await wcag(page)
        assert found == [], (path, found)


# ---------------------------------------------------------------- layout


@BROWSER
async def test_layout_flags_the_report_table_at_390_only(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, "/zone-reports"))
    await main_frame(page).get_by_test_id("ZoneReports-drift-badge").filter(has_text="NaN").wait_for()
    await main_frame(page).locator("table.wide-report").wait_for()
    await _settle(admin.network)
    before = page.viewport_size
    found = await layout(page)
    assert page.viewport_size == before, "the viewport is restored"
    assert {f.viewport for f in found} == {"390x844"}
    assert {f.kind for f in found} == {SignalKind.OVERFLOW}
    table = [f for f in found if f.selector.endswith(" > table.MuiTable-root.wide-report")]  # the first two classes
    assert table == found and len(table) == 1, [f.selector for f in found]  # the shell itself fits at 390
    assert table[0].frame_url == twin.origin("main") + "/zone-reports"
    assert "390x844" in table[0].sig_key and table[0].rule == "overflow-x"
    assert await layout(page, viewports=("1440x900",)) == []


@BROWSER
async def test_layout_returns_with_a_hidden_cross_origin_iframe(admin: Lease, twin: Twin) -> None:
    """A display:none out-of-process frame never runs requestAnimationFrame: the check falls back to a timer."""
    page = await admin.page()
    await page.goto(app_url(twin, "/devices/units"))
    await main_frame(page).get_by_test_id("UnitsGrid-name-link").first.wait_for()
    hidden = f'<iframe style="display:none" src="{twin.origin("config_tool")}/config-tool/transfer"></iframe>'
    await page.evaluate("html => document.body.insertAdjacentHTML('beforeend', html)", hidden)
    frame = page.frames[-1]
    await frame.wait_for_load_state()
    assert frame.url.startswith(twin.origin("config_tool"))
    async with asyncio.timeout(10):
        assert await layout(page, viewports=("1440x900",)) == []


@pytest.mark.asyncio
async def test_frame_checks_overlap_and_keep_frame_order() -> None:
    ready = asyncio.Event()
    entered = []

    async def evaluate(js: str, limit: int) -> list[dict[str, str]]:
        entered.append(js)
        if len(entered) == 2:
            ready.set()
        await asyncio.wait_for(ready.wait(), 1)
        return [{"kind": "bad_text", "rule": "text", "selector": "p", "message": "NaN"}]

    frames = [Mock(url=url, evaluate=evaluate) for url in ("first", "second")]
    findings = await audits.run_in_frames(Mock(frames=frames), audits.LAYOUT_JS)
    assert [f.frame_url for f in findings] == ["first", "second"]
