"""Audits: the built-in WCAG checks (each one fires on a planted page, in the main frame and in an iframe),
the overflow check at 390x844 and 1440x900 (the twin's report table overflows at 390 only), and the Pillow
perceptual diff against a stored visual baseline."""

import asyncio
import io
import sqlite3
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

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
from synthetic_twin.app.server import Twin
from twin_browser import *  # noqa: F403
from twin_browser import BROWSER, app_url, members_frame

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
        page_id = ensure_page(conn, "/dashboard")
    first = perceptual_diff(conn, cas, page_id, "1440x900", _png())
    assert first.baseline_created and first.ratio == 0.0 and not first.drifted
    assert get_baseline(conn, page_id, "1440x900") == first.image_cas
    assert cas.get(first.image_cas) == _png()

    same = perceptual_diff(conn, cas, page_id, "1440x900", _png())
    assert not same.baseline_created and same.ratio < 0.001 and not same.drifted

    changed = perceptual_diff(conn, cas, page_id, "1440x900", _png(boxes=3))
    assert changed.ratio > DRIFT_RATIO and changed.drifted
    assert get_baseline(conn, page_id, "1440x900") == first.image_cas  # a drift never replaces the baseline

    taller = perceptual_diff(conn, cas, page_id, "1440x900", _png(size=(1440, 1800)))
    assert taller.drifted  # a different size is compared after scaling, not refused
    assert get_baseline(conn, page_id, "390x844") is None
    conn.close()


def test_a_baseline_another_process_stores_first_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    conn, other = db.connect(tmp_path / "argus.db"), db.connect(tmp_path / "argus.db")
    cas = CAS(tmp_path / "cas")
    with db.write(conn):
        page_id = ensure_page(conn, "/dashboard")
    theirs = cas.put(_png(boxes=3))
    read = get_baseline  # the function audits imported

    def racing(c: sqlite3.Connection, pid: int, viewport: Viewport, *, tenant: str = "") -> str | None:
        found = read(c, pid, viewport, tenant=tenant)
        with db.write(other):  # another process stores its first screenshot right after this read
            add_baseline(other, pid, viewport, theirs, tenant=tenant)
        return found

    monkeypatch.setattr(audits, "get_baseline", racing)
    result = perceptual_diff(conn, cas, page_id, "1440x900", _png())
    assert not result.baseline_created and result.drifted  # compared with the baseline that won
    assert get_baseline(conn, page_id, "1440x900") == theirs
    conn.close()
    other.close()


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
async def test_the_twin_pages_pass_the_wcag_checks(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    for path, ready in (
        ("/catalog", "#list li"),
        ("/catalog/items/1", "#reserve"),
        ("/catalog/items/1/settings", "#save"),
        ("/dashboard", "#overdue"),
        ("/members", "#list li"),
    ):
        await page.goto(app_url(twin, path))
        await members_frame(page).locator(ready).first.wait_for()
        await _settle(admin.network)
        found = await wcag(page)
        assert found == [], (path, found)


# ---------------------------------------------------------------- layout


@BROWSER
async def test_layout_flags_the_report_table_at_390_only(admin: Lease, twin: Twin) -> None:
    page = await admin.page()
    await page.goto(app_url(twin, "/dashboard"))
    await members_frame(page).locator("#overdue").filter(has_text="NaN").wait_for()
    await _settle(admin.network)
    before = page.viewport_size
    found = await layout(page)
    assert page.viewport_size == before, "the viewport is restored"
    assert {f.viewport for f in found} == {"390x844"}
    assert {f.kind for f in found} == {SignalKind.OVERFLOW}
    table = [f for f in found if "table.wide-report" in f.selector]
    assert table == found and len(table) == 1, found  # the shell itself fits at 390
    assert "/modules/catalog/dashboard" in table[0].frame_url
    assert "390x844" in table[0].sig_key and table[0].rule == "overflow-x"
    assert await layout(page, viewports=("1440x900",)) == []


@BROWSER
async def test_layout_returns_with_a_hidden_cross_origin_iframe(admin: Lease, twin: Twin) -> None:
    """A display:none out-of-process frame never runs requestAnimationFrame: the check falls back to a timer."""
    page = await admin.page()
    await page.goto(app_url(twin, "/catalog"))
    await members_frame(page).locator("#list li").first.wait_for()
    hidden = f'<iframe style="display:none" src="{twin.origin("members")}/modules/members/members"></iframe>'
    await page.evaluate("html => document.body.insertAdjacentHTML('beforeend', html)", hidden)
    frame = page.frames[-1]
    await frame.wait_for_load_state()
    assert frame.url.startswith(twin.origin("members"))
    async with asyncio.timeout(10):
        assert await layout(page, viewports=("1440x900",)) == []
