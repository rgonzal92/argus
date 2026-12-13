"""Audits run on demand (roadmap 3.D): built-in WCAG checks, horizontal overflow at the two layout viewports, and a
Pillow perceptual diff against the page's visual baseline.

The DOM checks are plain functions evaluated in every frame, the cross-origin ones included, through the driver
(`frame.evaluate`), so a page's Content-Security-Policy never blocks them and nothing is fetched from a CDN. They
read the DOM only: no accessibility snapshot is taken, so the model's element refs are never reset."""

import asyncio
import contextlib
import io
import re
import sqlite3

import msgspec
from PIL import Image, ImageChops
from playwright.async_api import Error, Frame, Page, ViewportSize

from argus.core.enums import SignalKind
from argus.core.fingerprint import normalize_route
from argus.core.models import Viewport
from argus.store.cas import CAS
from argus.store.signals import add_baseline, get_baseline
from argus.store.write_queue import awrite

VIEWPORTS: tuple[Viewport, ...] = ("390x844", "1440x900")
LIMIT = 50  # findings per frame and check
THUMB_WIDTH = 160  # pixels; both images are compared at this width, the baseline's aspect ratio kept
PIXEL_TOLERANCE = 24  # grey levels a thumbnail pixel may move before it counts as changed
DRIFT_RATIO = 0.02  # the share of changed thumbnail pixels that counts as visual drift
_NTH = re.compile(r":nth-of-type\(\d+\)")


class Finding(msgspec.Struct, frozen=True, kw_only=True):
    """One DOM finding. `frame_url` is the frame it was found in (the page's own URL for the main frame)."""

    kind: SignalKind
    rule: str  # e.g. control-name, duplicate-id, overflow-x, NaN, i18n-key, broken-image
    selector: str
    frame_url: str
    message: str
    viewport: str = ""

    @property
    def sig_key(self) -> str:
        """Rule, frame route, viewport and selector: stable across ids, query strings and runs. The route drops the
        URL's '#' part, so a Section's findings key as its host page's do. A WCAG key goes through `wcag_key`, so
        unnamed siblings share one signal; `selector` stays exact."""
        key = " ".join(
            p for p in (self.rule, normalize_route(self.frame_url.split("#", 1)[0]), self.viewport, self.selector) if p
        )
        return wcag_key(key) if self.kind is SignalKind.WCAG else key


# shortcut: a genuinely new same-type sibling (one more unnamed toolbar button) shares its neighbours' key.
def wcag_key(sig_key: str) -> str:
    """A WCAG sig_key with sibling positions collapsed (`:nth-of-type(3)` reads `:nth-of-type(*)`), for keys made
    now and keys stored before the collapse alike. A layout or text finding keeps its exact position."""
    return _NTH.sub(":nth-of-type(*)", sig_key)


# Helpers every DOM check gets: a short CSS path to an element and a visibility test.
PRELUDE = """
const cssPath = (el) => {
  const parts = [];
  for (let e = el; e && e.nodeType === 1 && parts.length < 5; e = e.parentElement) {
    if (e.id && document.querySelectorAll('#' + CSS.escape(e.id)).length === 1) {
      parts.unshift('#' + CSS.escape(e.id)); break;
    }
    let s = e.localName + [...e.classList].slice(0, 2).map((c) => '.' + CSS.escape(c)).join('');
    const same = e.parentElement ? [...e.parentElement.children].filter((c) => c.localName === e.localName) : [];
    if (same.length > 1) s += `:nth-of-type(${same.indexOf(e) + 1})`;
    parts.unshift(s);
    if (e.localName === 'body') break;
  }
  return parts.join(' > ');
};
const visible = (el) => el.checkVisibility
  ? el.checkVisibility({opacityProperty: true, visibilityProperty: true, checkOpacity: true, checkVisibilityCSS: true})
  : el.getClientRects().length > 0;
const out = [];
const add = (kind, rule, el, message) => {
  if (out.length >= limit) return;
  out.push({kind, rule, selector: el ? cssPath(el) : 'html', message: String(message).slice(0, 200)});
};
"""

WCAG_JS = """
const text = (el) => (el.textContent || '').replace(/\\s+/g, ' ').trim();
const attr = (el, a) => (el.getAttribute(a) || '').trim();
const ids = (el) => attr(el, 'aria-labelledby').split(/\\s+/).filter(Boolean);
const labelledBy = (el) => ids(el).map((i) => document.getElementById(i)).filter(Boolean).map(text).join(' ').trim();
const labels = (el) => (el.labels ? [...el.labels].map(text).join(' ').trim() : '');
const BUTTON_TYPES = ['button', 'submit', 'reset', 'image'];
const isButton = (el) => el.localName === 'button' || attr(el, 'role') === 'button'
  || (el.localName === 'input' && BUTTON_TYPES.includes(el.type));
const own = (el) => {
  if (el.localName === 'input' && (el.type === 'submit' || el.type === 'reset')) return el.value || el.type;
  if (el.localName === 'input' && el.type === 'button') return el.value;
  if (el.localName === 'input' && el.type === 'image') return attr(el, 'alt');
  if (isButton(el)) return text(el) || [...el.querySelectorAll('img[alt]')].map((i) => i.alt.trim()).join(' ');
  return '';
};
const name = (el) => labelledBy(el) || attr(el, 'aria-label') || labels(el) || own(el).trim()
  || attr(el, 'title') || attr(el, 'placeholder');
const shown = (el) => visible(el) && !el.closest('[aria-hidden="true"],[inert]');
for (const el of document.querySelectorAll('button,[role=button],input:not([type=hidden]),select,textarea')) {
  if (!shown(el)) continue;
  const what = isButton(el) ? 'button' : el.localName;
  if (!name(el)) add('wcag', 'control-name', el, `${what} without an accessible name`);
  else if (!isButton(el) && !labels(el) && !attr(el, 'aria-label') && !labelledBy(el))
    add('wcag', 'label', el, `${what} without a label`);
}
for (const el of document.querySelectorAll('[aria-labelledby]')) {
  const missing = ids(el).filter((i) => !document.getElementById(i));
  if (missing.length) add('wcag', 'aria-labelledby', el, `aria-labelledby names missing ids: ${missing.join(' ')}`);
}
const dialogs = new Set(document.querySelectorAll('[aria-modal="true"]'));
for (const el of document.querySelectorAll('.modal,.dialog')) {
  const pos = getComputedStyle(el).position;
  if (visible(el) && (pos === 'fixed' || pos === 'absolute')) dialogs.add(el);
}
for (const el of dialogs) {
  if (el.localName !== 'dialog' && !['dialog', 'alertdialog'].includes(attr(el, 'role')))
    add('wcag', 'dialog-role', el, 'a modal without role=dialog');
}
const seen = new Map();
for (const el of document.querySelectorAll('[id]')) {
  if (el.id) seen.set(el.id, [...(seen.get(el.id) || []), el]);
}
for (const [id, els] of seen) {
  if (els.length > 1) add('wcag', 'duplicate-id', els[0], `id "${id}" is used ${els.length} times`);
}
return out;
"""

LAYOUT_JS = """
// two frames for layout to settle; a hidden frame never paints, so a timer ends the wait there
await new Promise((r) => { requestAnimationFrame(() => requestAnimationFrame(r)); setTimeout(r, 100); });
const root = document.scrollingElement || document.documentElement;
const width = root.clientWidth;
if (!document.body || root.scrollWidth <= width + 1) return out;
const right = (el) => el.getBoundingClientRect().right + window.scrollX;
const clipped = (el) => {
  for (let p = el.parentElement; p && p !== document.body; p = p.parentElement)
    if (getComputedStyle(p).overflowX !== 'visible') return true;
  return false;
};
for (const el of document.body.querySelectorAll('*')) {
  if (el.getBoundingClientRect().width === 0 || right(el) <= width + 1 || !visible(el) || clipped(el)) continue;
  const p = el.parentElement;
  if (p && p !== document.body && right(p) > width + 1) continue;  // report the outermost offender only
  add('overflow', 'overflow-x', el, `${el.localName} ends at ${Math.round(right(el))}px in a ${width}px wide frame`);
}
if (!out.length) add('overflow', 'overflow-x', null, `the document is ${root.scrollWidth}px wide in ${width}px`);
return out;
"""


async def run_in_frames(page: Page, body: str) -> list[Finding]:
    """Evaluate a DOM check (`body` runs after PRELUDE and returns `out`) in every frame. A frame that detaches
    or navigates meanwhile is skipped."""
    js = f"async (limit) => {{ {PRELUDE}\n{body} }}"

    async def check(frame: Frame) -> list[Finding]:
        try:
            rows = await frame.evaluate(js, LIMIT)
        except Error:
            return []
        return [
            Finding(
                kind=SignalKind(r["kind"]),
                rule=str(r["rule"]),
                selector=str(r["selector"]),
                frame_url=frame.url,
                message=str(r["message"]),
            )
            for r in rows
        ]

    results = await asyncio.gather(*(check(frame) for frame in page.frames))
    return [item for group in results for item in group]


async def wcag(page: Page) -> list[Finding]:
    """Controls without an accessible name, form controls without a label, aria-labelledby naming missing ids,
    modals without a dialog role, and duplicate ids, in every frame. Hidden controls are skipped."""
    return await run_in_frames(page, WCAG_JS)


def _size(viewport: Viewport) -> ViewportSize:
    width, _, height = viewport.partition("x")
    return ViewportSize(width=int(width), height=int(height))


async def layout(page: Page, viewports: tuple[Viewport, ...] = VIEWPORTS) -> list[Finding]:
    """Horizontal overflow in every frame at each viewport: the outermost overflowing elements, or the document
    itself when none can be singled out. The page's viewport is restored afterwards."""
    before = page.viewport_size
    found: list[Finding] = []
    try:
        for viewport in viewports:
            await page.set_viewport_size(_size(viewport))
            found += [msgspec.structs.replace(f, viewport=viewport) for f in await run_in_frames(page, LAYOUT_JS)]
    finally:
        if before is not None:
            await page.set_viewport_size(before)
    return found


async def screenshot(page: Page) -> bytes:
    """The page with animations stopped and every <canvas> masked, in each attached frame: a chart or WebGL canvas
    repaints on its own, so it is not drift. A frame detaching mid-call fails it: the frames are listed again once,
    then only the main frame's canvases are masked."""
    for _ in range(2):
        with contextlib.suppress(Error):
            mask = [f.locator("canvas") for f in page.frames if not f.is_detached()]  # listed again on a retry
            return await page.screenshot(mask=mask, animations="disabled")
    return await page.screenshot(mask=[page.locator("canvas")], animations="disabled")


class DiffResult(msgspec.Struct, frozen=True, kw_only=True):
    ratio: float  # share of thumbnail pixels that changed, 0..1
    drifted: bool  # ratio > DRIFT_RATIO
    baseline_created: bool  # there was no baseline, so this image became it
    image_cas: str  # the compared screenshot, kept in the CAS as evidence


def _thumb(img: Image.Image, size: tuple[int, int]) -> Image.Image:
    return img.convert("L").resize(size, Image.Resampling.BOX)


def changed_ratio(baseline: bytes, current: bytes) -> float:
    """Grey thumbnails at the baseline's aspect ratio, differenced; the share of pixels beyond the tolerance."""
    with Image.open(io.BytesIO(baseline)) as base, Image.open(io.BytesIO(current)) as cur:
        size = (THUMB_WIDTH, max(1, round(THUMB_WIDTH * base.height / base.width)))
        diff = ImageChops.difference(_thumb(base, size), _thumb(cur, size))
    changed = sum(diff.histogram()[PIXEL_TOLERANCE + 1 :])
    return changed / (size[0] * size[1])


async def perceptual_diff(
    conn: sqlite3.Connection,
    cas: CAS,
    page_id: int,
    viewport: Viewport,
    png: bytes,
    *,
    tenant: str = "",
    build: str | None = None,
) -> DiffResult:
    """Compare a screenshot with the page's baseline at this viewport. With no baseline yet, the screenshot is
    stored as the baseline. A drift never replaces the baseline; accepting a new look is the caller's decision."""
    image_cas = cas.put(png)
    baseline = get_baseline(conn, page_id, viewport, tenant=tenant)
    if baseline is None:  # another process may store one meanwhile: the insert decides which one is the baseline
        async with awrite(conn):  # on the event loop: never wait for the lock blocking it
            baseline = add_baseline(conn, page_id, viewport, image_cas, tenant=tenant, build=build)
    if baseline is None:
        return DiffResult(ratio=0.0, drifted=False, baseline_created=True, image_cas=image_cas)
    ratio = 0.0 if baseline == image_cas else changed_ratio(cas.get(baseline), png)
    return DiffResult(ratio=ratio, drifted=ratio > DRIFT_RATIO, baseline_created=False, image_cas=image_cas)
