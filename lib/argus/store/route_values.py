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

from argus.core.models import RouteParams, sample_path
from argus.store import research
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


def learn(
    conn: sqlite3.Connection,
    urls: Iterable[str],
    source: str,
    *,
    detail: str = "",
    now: int = 0,
    run_id: str | None = None,
) -> int:
    """Keep each URL or path that lands on a route with ':name' parts, newest per route and source; the caller holds
    the write. A path whose value is itself a ':name' (an unfilled pattern) is no value. Returns how many."""
    patterns, n = _patterns(conn), 0
    latest: dict[str, str] = {}
    scope = research.live(conn, run_id)
    for url in urls:
        if (hit := _route_of(urlsplit(url).path, patterns)) is None or ":" not in hit[0]:
            continue
        route, path = hit
        if any(v.startswith(":") for v in values(route, path).values()):
            continue
        if run_id and source in ("link", "visited", "api", "discovered"):
            conn.execute("INSERT OR IGNORE INTO confirmed_paths VALUES(?,?,?)", (scope, route, path))
        latest[route] = path
        n += 1
    for route, path in latest.items():
        conn.execute(
            "INSERT INTO route_values(route_pattern, source, path, detail, seen_ms,scope) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(route_pattern, source,scope) DO UPDATE SET path = excluded.path, detail = excluded.detail,"
            " seen_ms = excluded.seen_ms",
            (route, source, path, detail[:200], now or now_ms(), scope),
        )
    return n


def learn_text(conn: sqlite3.Connection, text: str, base_url: str, *, detail: str, run_id: str | None = None) -> int:
    """The URLs on base_url's origin and the bare paths a ticket's text names; never a bare number."""
    origin = urlsplit(base_url)
    urls = [u.rstrip(".,;:!?)") for u in _URL.findall(text)]
    found = [u for u in urls if (p := urlsplit(u)).scheme == origin.scheme and p.netloc == origin.netloc]
    found += [m.rstrip(".,;:!?)") for m in _PATH.findall(_URL.sub(" ", text))]
    return learn(conn, found, "ticket", detail=detail, run_id=run_id)


def unset(conn: sqlite3.Connection, run_id: str | None = None) -> list[str]:
    """The routes with a ':name' part that no source has a value for yet."""
    sql = (
        "SELECT route_pattern FROM pages WHERE host_route IS NULL AND route_pattern LIKE '%/:%'"
        " AND route_pattern NOT IN (SELECT route_pattern FROM route_values WHERE scope=? OR source='spec')"
    )
    return [str(r[0]) for r in conn.execute(sql, (research.live(conn, run_id),))]


def forget(conn: sqlite3.Connection, route: str, run_id: str | None = None) -> None:
    """Drop a route's learned values (a page they opened said not found); the caller holds the write."""
    scope = research.live(conn, run_id)
    conn.execute("DELETE FROM route_values WHERE route_pattern=? AND scope=?", (route, scope))
    conn.execute("DELETE FROM confirmed_paths WHERE route=? AND scope=?", (route, scope))


def learned(
    conn: sqlite3.Connection, routes: Iterable[str] | None = None, run_id: str | None = None
) -> dict[str, tuple[str, str, str]]:
    """Per route, the path chosen (source order, then newest) with its source and detail."""
    order = " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(SOURCES))
    rows = conn.execute(
        f"SELECT route_pattern, path, source, detail FROM route_values "
        f"WHERE scope=? OR ? IS NULL OR source='spec' ORDER BY CASE source {order} END, seen_ms DESC",
        (research.live(conn, run_id), run_id),
    )
    keep = None if routes is None else set(routes)
    out: dict[str, tuple[str, str, str]] = {}
    frontend = conn.execute("SELECT 1 FROM repos WHERE role='frontend'").fetchone()
    for route, path, source, detail in rows:
        if (keep is not None and route not in keep) or route in out:
            continue
        if run_id and frontend and source in ("spec", "ticket") and not direct(conn, path, run_id):
            continue
        out[route] = (path, source, detail)
    return out


def known(conn: sqlite3.Connection, configured: RouteParams, run_id: str | None = None) -> RouteParams:
    """[app.route_params] with each learned route's values added as its own table, under every configured value (a
    configured value, by name or by route, still wins)."""
    named = {k: v for k, v in configured.items() if isinstance(v, str)}
    out: dict[str, str | Mapping[str, str]] = dict(configured)
    for route, (path, _, _) in learned(conn, run_id=run_id).items():
        own = configured.get(route)
        out[route] = values(route, path) | named | (dict(own) if isinstance(own, Mapping) else {})
    return out


def resolve(
    conn: sqlite3.Connection, route: str, configured: RouteParams, run_id: str | None
) -> tuple[str, tuple[str, ...]]:
    path, missing = sample_path(route, known(conn, configured, run_id))
    serving = research.serving(conn, route)
    if not serving:
        return path, missing
    fields = values(route, path)
    for key, allowed in serving.tabs.items():
        if fields.get(key) not in allowed and allowed:
            fields[key] = allowed[0]
    for key, kind in serving.entities.items():
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT remote_id FROM observed_entities WHERE kind=? AND scope=? ORDER BY seen_ms DESC",
                (kind, research.live(conn, run_id)),
            )
        ]
        if fields.get(key) not in ids:
            fields[key] = ids[0] if ids else ":" + key
    path, missing = sample_path(route, {k: v for k, v in fields.items() if not v.startswith(":")})
    if serving.mode in ("frame", "overlay", "popup"):
        return path, (serving.mode + " via " + serving.entry,)
    return serving.mount + path, missing


def direct(
    conn: sqlite3.Connection, url: str, run_id: str | None = None, configured: RouteParams | None = None
) -> bool:
    if not conn.execute("SELECT 1 FROM repos WHERE role='frontend'").fetchone():
        return True
    path = urlsplit(url).path
    if any(p.startswith(":") or p in (".", "..") for p in path.split("/")) or "%" in path or "\\" in path:
        return False
    rows = conn.execute("""SELECT DISTINCT route_pattern FROM pages JOIN page_nodes USING(page_id)
        JOIN code_nodes USING(node_id) JOIN repos USING(repo_id)
        WHERE role='frontend' AND head_sha IS NOT NULL AND kind='route'""")
    routes: dict[str, tuple[str, research.Serving | None]] = {}
    has_serving = conn.execute("SELECT 1 FROM research WHERE kind='serving' LIMIT 1").fetchone()
    for (route,) in rows:
        if not has_serving:
            routes[route] = (route, None)
            continue
        serving = research.serving(conn, route)
        if not serving and research.facts(conn, "route:" + route, stale=True):
            continue
        routes[(serving.mount if serving else "") + route] = (route, serving)
    if not (hit := best_route(path, routes)):
        return False
    route, serving = routes[hit]
    if serving and serving.mode not in ("module", "shell"):
        return False
    fields = values(hit, path)
    if not fields:
        return True
    confirmed = conn.execute(
        "SELECT 1 FROM confirmed_paths WHERE scope=? AND route=? AND path=?",
        (research.live(conn, run_id), route, path.removeprefix(serving.mount) if serving else path),
    ).fetchone()
    configured_path, missing = sample_path(route, configured or {})
    trusted = not missing and path == (serving.mount if serving else "") + configured_path
    return all(
        v in serving.tabs[k]
        if serving and k in serving.tabs
        else bool(
            conn.execute(
                "SELECT 1 FROM observed_entities WHERE scope=? AND kind=? AND remote_id=?",
                (research.live(conn, run_id), serving.entities[k], v),
            ).fetchone()
        )
        if serving and k in serving.entities
        else bool(confirmed or trusted)
        for k, v in fields.items()
    )


def above(conn: sqlite3.Connection, route: str) -> str | None:
    """The nearest page above a route that has no ':name' part: '/members' for '/members/:id/edit', when the code
    map has it, else '/' when it has that."""
    have = {str(r[0]) for r in conn.execute("SELECT route_pattern FROM pages WHERE host_route IS NULL")}
    segs = [s for s in route.split("/") if s]
    for n in range(len(segs) - 1, 0, -1):
        if (up := "/" + "/".join(segs[:n])) in have and ":" not in up:
            return up
    return "/" if "/" in have and segs else None
