"""Values for a route's ':name' parts learned from the app (spec 6.6), never invented: the item an explorer found for
a criterion's preconditions (`discovered`), a path the browser ended on (`visited`), the href of a link on a
page argus loaded (`link`), a URL or path the ticket names (`ticket`), a path a Playwright spec of the tests repo
opens (`spec`), or an id an API reply of the app carried (`api`). One path is kept per route and source, the newest,
so the values of a route with several parts come from one real URL. [app.route_params] always wins; then discovered,
visited, link, ticket, spec, api: a value nobody saw working never outranks one that was."""

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from urllib.parse import urlsplit

from argus.core.models import RouteParams, sample_path
from argus.store import research
from argus.store.db import now_ms
from argus.store.pages import best_route, hosts, selected_path, selectors

SOURCES = ("discovered", "visited", "link", "ticket", "spec", "api")  # the order a value is chosen in
_PATH = re.compile(r"(?<![\w/.:-])/[\w\-.~%!$&'()*+,;=:@/]+")
_URL = re.compile(r"https?://[^\s<>\"'\]]+")


_Patterns = dict[tuple[int, str], list[str]]


def _route_of(path: str, patterns: _Patterns, strict: bool) -> tuple[str, str] | None:
    """Suffix matches are only a fallback for workspaces without frontend source."""
    segs = path.strip("/").split("/")
    best = None
    for index in range(1 if strict else len(segs)):
        size = len(segs) - index
        candidates = patterns.get((size, segs[index]), []) + patterns.get((size, ""), [])
        if candidates and (hit := best_route(tail := "/" + "/".join(segs[index:]), candidates)):
            if not index:
                return hit, tail
            if not best or hit.count(":") < best[0].count(":"):
                best = hit, tail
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
    mapped, n = hosts(conn), 0
    patterns: _Patterns = {}
    for pattern in mapped:
        parts = pattern.strip("/").split("/")
        patterns.setdefault((len(parts), "" if parts[0].startswith(":") else parts[0]), []).append(pattern)
    strict = bool(conn.execute("SELECT 1 FROM repos WHERE role='frontend'").fetchone())
    latest: dict[str, str] = {}
    scope = research.scope(run_id) if run_id and source == "ticket" else research.live(conn, run_id)
    for url in urls:
        if (hit := _route_of(urlsplit(url).path, patterns, strict)) is None or ":" not in hit[0]:
            continue
        route, _, serving = mapped[hit[0]]
        if not route:
            continue
        path = hit[1].removeprefix(serving.prefix(route)) if serving else hit[1]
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


def forget(conn: sqlite3.Connection, route: str, run_id: str | None = None, path: str | None = None) -> None:
    """Drop a route's learned values (a page they opened said not found); the caller holds the write."""
    scope = research.live(conn, run_id)
    path = urlsplit(path).path if path else path
    if path and (serving := research.serving(conn, route)):
        path = path.removeprefix(serving.prefix(route))
    conn.execute(
        """DELETE FROM route_values WHERE route_pattern=? AND
        (scope=? OR (source='ticket' AND scope=?)) AND (? IS NULL OR path=?)""",
        (route, scope, research.scope(run_id or ""), path, path),
    )
    conn.execute(
        "DELETE FROM confirmed_paths WHERE route=? AND scope=? AND (? IS NULL OR path=?)", (route, scope, path, path)
    )


def learned(
    conn: sqlite3.Connection,
    routes: Iterable[str] | None = None,
    run_id: str | None = None,
    *,
    rules: dict[str, research.Serving | None] | None = None,
) -> dict[str, tuple[str, str, str]]:
    """Per route, the path chosen (source order, then newest) with its source and detail."""
    order = " ".join(f"WHEN '{s}' THEN {i}" for i, s in enumerate(SOURCES))
    keep = None if routes is None else json.dumps(list(routes))
    rows = conn.execute(
        f"SELECT route_pattern,path,source,detail FROM (SELECT * FROM route_values UNION ALL "
        f"SELECT route,'confirmed',path,'',0,scope FROM confirmed_paths WHERE scope=? AND ? IS NOT NULL) "
        f"WHERE (scope=? OR ? IS NULL OR source='spec' OR (source='ticket' AND scope=?)) "
        f"AND (? IS NULL OR route_pattern IN (SELECT value FROM json_each(?))) "
        f"ORDER BY CASE source {order} ELSE 99 END, seen_ms DESC",
        ((scope := research.live(conn, run_id)), run_id, scope, run_id, research.scope(run_id or ""), keep, keep),
    )
    out: dict[str, tuple[str, str, str]] = {}
    frontend = (
        {route: serving for route, _, serving in hosts(conn, declared=True, run_id=run_id, rules=rules).values()}
        if run_id and conn.execute("SELECT 1 FROM repos WHERE role='frontend'").fetchone()
        else None
    )
    for route, path, source, detail in rows:
        if route in out:
            continue
        if frontend is not None:
            serving = frontend.get(route)
            mounted = serving.prefix(route) + path if serving else path
            if route not in frontend or not valid(conn, route, mounted, run_id, serving):
                continue
        out[route] = (path, source, detail)
    return out


def known(
    conn: sqlite3.Connection,
    configured: RouteParams,
    run_id: str | None = None,
    routes: Iterable[str] | None = None,
    *,
    rules: dict[str, research.Serving | None] | None = None,
) -> RouteParams:
    """[app.route_params] with each learned route's values added as its own table, under every configured value (a
    configured value, by name or by route, still wins)."""
    named = {k: v for k, v in configured.items() if isinstance(v, str)}
    out: dict[str, str | Mapping[str, str]] = dict(configured)
    for route, (path, _, _) in learned(conn, routes, run_id=run_id, rules=rules).items():
        own = configured.get(route)
        out[route] = values(route, path) | named | (dict(own) if isinstance(own, Mapping) else {})
    return out


def resolve(
    conn: sqlite3.Connection,
    route: str,
    configured: RouteParams,
    run_id: str | None,
    binding: dict[str, str] | None = None,
) -> tuple[str, tuple[str, ...]]:
    rules = research.servings(conn)
    path, missing = sample_path(route, known(conn, configured, run_id, [route], rules=rules))
    serving = rules.get(research.scope("route:" + route))
    fields = values(route, path) | (binding or {})
    if not serving:
        if binding:
            return sample_path(route, {k: v for k, v in fields.items() if not v.startswith(":")})
        return path, missing
    if binding and any(k in serving.tabs and v not in serving.tabs[k] for k, v in binding.items()):
        return path, ("unconfirmed screen parameters",)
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
            if binding and key in binding:
                return path, ("unconfirmed record",)
            fields[key] = ids[0] if ids else ":" + key
    path, missing = sample_path(route, {k: v for k, v in fields.items() if not v.startswith(":")})
    if (
        len(serving.entities) > 1
        and not missing
        and not valid(conn, route, selected_path(serving.prefix(route) + path, fields), run_id, serving)
    ):
        return path, ("unconfirmed record combination",)
    if not serving.allows(fields):
        return path, ("unconfirmed screen parameters",)
    if serving.indirect:
        return path, (serving.mode + " via " + serving.entry,)
    return selected_path(serving.prefix(route) + path, fields), missing


def entry_instruction(conn: sqlite3.Connection, target: str) -> str:
    """A stored pattern or concrete URL that must be opened using the app's own controls."""
    rules = research.servings(conn)
    serving = rules.get(research.scope("route:" + target))
    if not serving and rules:
        routes = hosts(conn, rules=rules)
        if hit := best_route(urlsplit(target).path, routes):
            serving = routes[hit][2]
    if serving and serving.indirect:
        return f"Open the {serving.mode} through {serving.entry}. Never open the target directly."
    return ""


def direct(
    conn: sqlite3.Connection, url: str, run_id: str | None = None, configured: RouteParams | None = None
) -> bool:
    if not conn.execute("SELECT 1 FROM repos WHERE role='frontend'").fetchone():
        return not entry_instruction(conn, url)
    path = urlsplit(url).path
    routes = hosts(conn, declared=True, run_id=run_id)
    if not (hit := best_route(path, routes)):
        return False
    route, _, serving = routes[hit]
    if not route or (serving and serving.indirect):
        return False
    return valid(conn, route, url, run_id, serving, configured)


def valid(
    conn: sqlite3.Connection,
    route: str,
    path: str,
    run_id: str | None,
    serving: research.Serving | None,
    configured: RouteParams | None = None,
) -> bool:
    query = selectors(serving, path)
    path = urlsplit(path).path
    if any(p.startswith(":") or p in (".", "..") for p in path.split("/")) or "%" in path or "\\" in path:
        return False
    hit = (serving.prefix(route) if serving else "") + route
    if not best_route(path, [hit]):
        return False
    fields = values(hit, path) | query
    if not fields and not (serving and serving.tabs):
        return True
    confirmed = conn.execute(
        "SELECT 1 FROM confirmed_paths WHERE scope=? AND route=? AND path=?",
        (research.live(conn, run_id), route, path.removeprefix(serving.prefix(route)) if serving else path),
    ).fetchone()
    if serving and len(serving.entities) > 1 and not confirmed:
        return False
    configured_path, missing = sample_path(route, configured or {})
    trusted = not missing and path == (serving.prefix(route) if serving else "") + configured_path
    return (not serving or serving.allows(fields)) and all(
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


def on_screen(conn: sqlite3.Connection, route: str, run_id: str, ref: str, path: str, mode: str) -> bool:
    strict = bool(conn.execute("SELECT 1 FROM repos WHERE role='frontend'").fetchone())
    routes = hosts(conn, declared=strict, run_id=run_id)
    if not (hit := best_route(urlsplit(path).path, routes)) or routes[hit][0] != route:
        return False
    serving, params = routes[hit][2], research.binding(conn, run_id, ref)
    if not serving:
        return (
            mode == "shell"
            and params.items() <= values(hit, urlsplit(path).path).items()
            and (not strict or valid(conn, route, path, run_id, None))
        )
    return (
        (
            mode == "overlay:" + serving.marker and bool(serving.marker)
            if serving.mode == "overlay"
            else mode == serving.mode
        )
        and valid(conn, route, path, run_id, serving)
        and params.items() <= (values(hit, urlsplit(path).path) | selectors(serving, path)).items()
    )


def live_keys(conn: sqlite3.Connection, url: str) -> tuple[str, ...]:
    path = urlsplit(url).path
    mapped = hosts(conn)
    if not (hit := best_route(path, mapped)) or not (serving := mapped[hit][2]) or not serving.entities:
        return ()
    parents = {k: v for k, v in values(hit, path).items() if k in serving.entities}
    key, item = parents.popitem()
    return tuple(
        research.scope(json.dumps([research.scope(item), k, v]))
        for k, v in (parents | {"__typename": serving.entities[key].casefold()}).items()
    )


def matches_record(conn: sqlite3.Connection, route: str, frame: str, item: str) -> bool:
    serving = research.serving(conn, route)
    fields = values((serving.prefix(route) if serving else "") + route, frame)
    ids = [v for k, v in fields.items() if not serving or k not in serving.tabs]
    if not ids:
        return True
    return item == frame or item == ids[-1]


def above(conn: sqlite3.Connection, route: str) -> str | None:
    """The nearest page above a route that has no ':name' part: '/members' for '/members/:id/edit', when the code
    map has it, else '/' when it has that."""
    have = {str(r[0]) for r in conn.execute("SELECT route_pattern FROM pages WHERE host_route IS NULL")}
    segs = [s for s in route.split("/") if s]
    for n in range(len(segs) - 1, 0, -1):
        if (up := "/" + "/".join(segs[:n])) in have and ":" not in up:
            return up
    return "/" if "/" in have and segs else None
