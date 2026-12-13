"""Values for a route's ':name' parts learned from the app (spec 6.6), never invented: the item an explorer found for
a criterion's preconditions (`discovered`), a path the browser ended on (`visited`), the href of a link on a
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


_Patterns = dict[tuple[int, str], list[str]]


def _patterns(conn: sqlite3.Connection) -> _Patterns:
    groups: _Patterns = {}
    for (pattern,) in conn.execute("SELECT route_pattern FROM pages WHERE host_route IS NULL"):
        parts = [p for p in pattern.split("/") if p]
        if not parts:
            continue
        first = "" if parts[0].startswith(":") else parts[0]
        groups.setdefault((len(parts), first), []).append(pattern)
    return groups


def _route_of(path: str, patterns: _Patterns) -> tuple[str, str] | None:
    """Prefer the full path, then the suffix with fewest parameters, longest on ties."""
    segs = [s for s in path.split("/") if s]
    best = None
    for i, first in enumerate(segs):
        size = len(segs) - i
        candidates = patterns.get((size, first), []) + patterns.get((size, ""), [])
        if not candidates:
            continue
        tail = "/" + "/".join(segs[i:])
        if route := best_route(tail, candidates):
            if i == 0:
                return route, tail
            if best is None or route.count(":") < best[0].count(":"):
                best = (route, tail)
    return best


def values(route: str, path: str) -> dict[str, str]:
    """The ':name' values `path` gives `route`, as written in the path (one segment each)."""
    pat, segs = [s for s in route.split("/") if s], [s for s in path.split("/") if s]
    return {p[1:]: s for p, s in zip(pat, segs, strict=False) if p.startswith(":")}


def learn(conn: sqlite3.Connection, urls: Iterable[str], source: str, *, detail: str = "", now: int = 0) -> int:
    """Keep each URL or path that lands on a route with ':name' parts, newest per route and source; the caller holds
    the write. A path whose value is itself a ':name' (an unfilled pattern) is no value. Returns how many."""
    patterns, n = _patterns(conn), 0
    latest: dict[str, str] = {}
    for url in urls:
        if (hit := _route_of(urlsplit(url).path, patterns)) is None or ":" not in hit[0]:
            continue
        route, path = hit
        if any(v.startswith(":") for v in values(route, path).values()):
            continue
        latest[route] = path
        n += 1
    for route, path in latest.items():
        conn.execute(
            "INSERT INTO route_values(route_pattern, source, path, detail, seen_ms) VALUES (?,?,?,?,?)"
            " ON CONFLICT(route_pattern, source) DO UPDATE SET path = excluded.path, detail = excluded.detail,"
            " seen_ms = excluded.seen_ms",
            (route, source, path, detail[:200], now or now_ms()),
        )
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
    for route, (path, source, _) in learned(conn).items():
        if source == "ticket" and conn.execute("SELECT 1 FROM repos WHERE role='frontend'").fetchone():
            continue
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
