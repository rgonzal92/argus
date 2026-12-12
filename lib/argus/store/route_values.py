"""Values for a route's ':name' parts learned from the app (spec 6.6), never invented: the item an explorer found for
a criterion's preconditions (`discovered`), a path the persona's browser ended on (`visited`), the href of a link on a
page argus loaded (`link`), a URL or path the ticket names (`ticket`), a path a Playwright spec of the tests repo
opens (`spec`), or an id an API reply of the app carried (`api`). One path is kept per route and source, the newest,
so the values of a route with several parts come from one real URL. [app.route_params] always wins; then discovered,
visited, link, ticket, spec, api: a value nobody saw working never outranks one that was."""

import re
import sqlite3
from collections.abc import Iterable, Mapping
from urllib.parse import urlsplit

from argus.core.models import RouteParams
from argus.store.db import now_ms
from argus.store.pages import best_route

SOURCES = ("discovered", "visited", "link", "ticket", "spec", "api")  # the order a value is chosen in
_PATH = re.compile(r"(?<![\w/.:-])/[\w\-.~%!$&'()*+,;=:@/]+")
_URL = re.compile(r"https?://[^\s<>\"'\]]+")


def _patterns(conn: sqlite3.Connection) -> list[str]:
    return [str(r[0]) for r in conn.execute("SELECT route_pattern FROM pages WHERE host_route IS NULL")]


def _route_of(path: str, patterns: list[str]) -> tuple[str, str] | None:
    """The route a path is on, and the part of the path on it: the whole path, else the tail with the fewest
    ':name' parts (a module app's URL under a prefix: '/modules/members/members/7' is '/members/7'; its list,
    '/modules/members/members', is the literal '/members', not a member called 'members')."""
    segs = [s for s in path.split("/") if s]
    tails = ["/" + "/".join(segs[i:]) for i in range(len(segs))]
    hits = [(r, t) for t in tails if (r := best_route(t, patterns))]
    if not hits or hits[0][1] == tails[0]:
        return hits[0] if hits else None
    return min(hits, key=lambda h: h[0].count(":"))


def values(route: str, path: str) -> dict[str, str]:
    """The ':name' values `path` gives `route`, as written in the path (one segment each)."""
    pat, segs = [s for s in route.split("/") if s], [s for s in path.split("/") if s]
    return {p[1:]: s for p, s in zip(pat, segs, strict=False) if p.startswith(":")}


def learn(conn: sqlite3.Connection, urls: Iterable[str], source: str, *, detail: str = "", now: int = 0) -> int:
    """Keep each URL or path that lands on a route with ':name' parts, newest per route and source; the caller holds
    the write. A path whose value is itself a ':name' (an unfilled pattern) is no value. Returns how many."""
    patterns, n = _patterns(conn), 0
    for url in urls:
        if (hit := _route_of(urlsplit(url).path, patterns)) is None or ":" not in hit[0]:
            continue
        route, path = hit
        if any(v.startswith(":") for v in values(route, path).values()):
            continue
        conn.execute(
            "INSERT INTO route_values(route_pattern, source, path, detail, seen_ms) VALUES (?,?,?,?,?)"
            " ON CONFLICT(route_pattern, source) DO UPDATE SET path = excluded.path, detail = excluded.detail,"
            " seen_ms = excluded.seen_ms",
            (route, source, path, detail[:200], now or now_ms()),
        )
        n += 1
    return n


def learn_text(conn: sqlite3.Connection, text: str, base_url: str, *, detail: str) -> int:
    """The URLs on base_url's origin and the bare paths a ticket's text names; never a bare number."""
    origin = urlsplit(base_url)
    urls = [u.rstrip(".,;:!?)") for u in _URL.findall(text)]
    found = [u for u in urls if (p := urlsplit(u)).scheme == origin.scheme and p.netloc == origin.netloc]
    found += [m.rstrip(".,;:!?)") for m in _PATH.findall(_URL.sub(" ", text))]
    return learn(conn, found, "ticket", detail=detail)


def unset(conn: sqlite3.Connection) -> list[str]:
    """The routes with a ':name' part that no source has a value for yet."""
    sql = (
        "SELECT route_pattern FROM pages WHERE host_route IS NULL AND route_pattern LIKE '%/:%'"
        " AND route_pattern NOT IN (SELECT route_pattern FROM route_values)"
    )
    return [str(r[0]) for r in conn.execute(sql)]


def forget(conn: sqlite3.Connection, route: str) -> None:
    """Drop a route's learned values (a page they opened said not found); the caller holds the write."""
    conn.execute("DELETE FROM route_values WHERE route_pattern = ?", (route,))


def learned(conn: sqlite3.Connection, routes: Iterable[str] | None = None) -> dict[str, tuple[str, str, str]]:
    """Per route, the path chosen (source order, then newest) with its source and detail."""
    order = " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(SOURCES))
    rows = conn.execute(
        f"SELECT route_pattern, path, source, detail FROM route_values ORDER BY CASE source {order} END, seen_ms DESC"
    )
    keep = None if routes is None else set(routes)
    out: dict[str, tuple[str, str, str]] = {}
    for route, path, source, detail in rows:
        if keep is None or route in keep:
            out.setdefault(str(route), (str(path), str(source), str(detail)))
    return out


def known(conn: sqlite3.Connection, configured: RouteParams) -> RouteParams:
    """[app.route_params] with each learned route's values added as its own table, under every configured value (a
    configured value, by name or by route, still wins)."""
    named = {k: v for k, v in configured.items() if isinstance(v, str)}
    out: dict[str, str | Mapping[str, str]] = dict(configured)
    for route, (path, _, _) in learned(conn).items():
        own = configured.get(route)
        out[route] = values(route, path) | named | (dict(own) if isinstance(own, Mapping) else {})
    return out


def above(conn: sqlite3.Connection, route: str) -> str | None:
    """The nearest page above a route that has no ':name' part: '/members' for '/members/:id/edit', when the code
    map has it, else '/' when it has that."""
    have = {str(r[0]) for r in conn.execute("SELECT route_pattern FROM pages WHERE host_route IS NULL")}
    segs = [s for s in route.split("/") if s]
    for n in range(len(segs) - 1, 0, -1):
        if (up := "/" + "/".join(segs[:n])) in have and ":" not in up:
            return up
    return "/" if "/" in have and segs else None
