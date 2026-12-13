"""Reaching a page through the app (spec 6.6): the links a page offers, the route values they and the visited URL
teach (store/route_values), a page that says it was not found, and opening a route by a link on the page above."""

import re
import sqlite3
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Error, Page, Response

from argus.integrations.browser_pool import Lease
from argus.integrations.netlayer import NetConfig, is_staging, origin_of
from argus.store import route_values
from argus.store.pages import best_route, page_id
from argus.store.write_queue import awrite

MAX_LINKS = 500  # per frame
NOT_FOUND = re.compile(r"(?i)\b(?:not found|page (?:does not|doesn't) exist|no such page)\b")
_HREFS = f"els => els.slice(0, {MAX_LINKS}).map(e => e.href)"
_HEADINGS = "els => els.slice(0, 5).map(e => e.innerText.slice(0, 200))"


def redirect(cfg: NetConfig, base: str, requested: str, final: str) -> str:
    """Keep credit only for the actual goto landing on a listed pair."""
    return (
        requested
        if (
            origin_of(requested) == origin_of(base) == origin_of(final)
            and any(
                urlsplit(urljoin(base, r.source)) == urlsplit(requested)
                and urlsplit(urljoin(base, r.destination)) == urlsplit(final)
                for r in cfg.redirects
            )
        )
        else ""
    )


def arrival(
    conn: sqlite3.Connection,
    cfg: NetConfig,
    base: str,
    requested: str,
    final: str,
    actual: int | None,
    leased: int | None = None,
) -> int | None:
    if origin_of(final) != origin_of(base):
        return None
    src = urlsplit(requested).path
    if requested and (leased is None or leased == page_id(conn, src)) and redirect(cfg, base, requested, final):
        return page_id(conn, src)
    return actual


declared = route_values.direct


async def links(page: Page, cfg: NetConfig) -> list[str]:
    """Every link's absolute URL in every frame of the page, staging hosts only."""
    out: list[str] = []
    for frame in page.frames:
        try:
            out += await frame.eval_on_selector_all("a[href]", _HREFS)
        except Error:  # a frame that navigated or closed meanwhile
            continue
    return [u for u in dict.fromkeys(out) if is_staging(cfg, u)]


async def learn(conn: sqlite3.Connection, page: Page, cfg: NetConfig, run_id: str | None = None) -> list[str]:
    """Keep the route values the page's frames are on (visited) and its links hold (link). Returns the links."""
    hrefs = await links(page, cfg)
    seen = [f.url for f in page.frames if is_staging(cfg, f.url)]
    on = urlsplit(page.url).path
    async with awrite(conn):
        route_values.learn(conn, seen, "visited", detail="seen in browser", run_id=run_id)
        route_values.learn(conn, hrefs, "link", detail=f"a link on {on}", run_id=run_id)
    return hrefs


async def not_found(page: Page, response: Response | None) -> str:
    """Why the page reads as not found ('' when it does not): its document answered 404 or 410, or a title or a
    top heading in any frame says so. English words only."""
    if response is not None and response.status in (404, 410):
        return f"HTTP {response.status}"
    for frame in page.frames:
        try:
            said = [await frame.title(), *await frame.eval_on_selector_all("h1, h2", _HEADINGS)]
        except Error:
            continue
        if hit := next((t.strip() for t in said if NOT_FOUND.search(t or "")), ""):
            return f"the page says {hit[:80]!r}"
    return ""


async def checked_missing(lease: Lease, page: Page, response: Response | None) -> str:
    if response and response.status in (401, 403):
        return f"permission denied HTTP {response.status}"
    why = await not_found(page, response)
    if isinstance(lease, Lease) and lease.tenant_matches and not await lease.tenant_matches():
        if why:
            # A newly opened tab may have booted before the shell propagated the selection.
            old = lease.network.research
            lease.network.research = True
            try:
                again = await page.reload()
                await lease.network.idle()
                if await lease.tenant_matches():
                    return await not_found(page, again)
            finally:
                lease.network.research = old
        raise Error("QA tenant mismatch. Lease blocked.")
    return why


def by_link(route: str, hrefs: list[str]) -> str | None:
    """A link to the route: its path on the route pattern, or else ending in it (a module app's route served under
    a shell's prefix)."""
    n = len([s for s in route.split("/") if s])
    for exact in (True, False):
        for h in hrefs:
            segs = [s for s in urlsplit(h).path.split("/") if s]
            if (exact or len(segs) > n) and best_route("/" + "/".join(segs[len(segs) - n :]), [route]) == route:
                if exact and len(segs) != n:
                    continue
                return h
    return None
