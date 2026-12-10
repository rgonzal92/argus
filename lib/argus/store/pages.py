"""Pages and Sections. A Section's route is '<host route>#<section path>'."""

import sqlite3
from urllib.parse import urlsplit

from argus.core.fingerprint import normalize_route


def section_route(host_route: str, section_path: str) -> str:
    return f"{host_route}#{section_path.strip('/')}"


def ensure_page(conn: sqlite3.Connection, route_pattern: str) -> int:
    """The page id for a route pattern, creating the row if needed. A '#' marks a Section."""
    host, _, section = route_pattern.partition("#")
    conn.execute(
        "INSERT INTO pages(route_pattern, host_route, section_path) VALUES (?,?,?)"
        " ON CONFLICT(route_pattern) DO NOTHING",
        (route_pattern, host if section else None, section or None),
    )
    row = conn.execute("SELECT page_id FROM pages WHERE route_pattern = ?", (route_pattern,)).fetchone()
    return int(row[0])


def page_for_path(conn: sqlite3.Connection, path: str) -> int | None:
    """The page a URL or path is on. Stored route patterns are matched segment by segment, a ':param' segment
    taking any one segment ('/items/42' is on '/items/:itemId', the code map's name for it); the most specific
    pattern wins: most literal segments, then the earliest literal. A URL fragment is ignored, since a Section's
    path is a click path, not a URL. Failing that, the normalized route is looked up exactly."""
    segs = [s for s in urlsplit(path).path.split("/") if s]
    best: tuple[tuple[int, tuple[bool, ...]], int] | None = None
    for page_id, pattern in conn.execute("SELECT page_id, route_pattern FROM pages WHERE host_route IS NULL"):
        pat = [s for s in pattern.split("/") if s]
        if len(pat) != len(segs) or any(p != s and not p.startswith(":") for p, s in zip(pat, segs, strict=True)):
            continue
        literal = tuple(not p.startswith(":") for p in pat)
        rank = (sum(literal), literal)
        if best is None or rank > best[0]:
            best = (rank, page_id)
    if best:
        return best[1]
    row = conn.execute("SELECT page_id FROM pages WHERE route_pattern = ?", (normalize_route(path),)).fetchone()
    return int(row[0]) if row else None


def page_id(conn: sqlite3.Connection, route_pattern: str) -> int | None:
    """The page whose route pattern is exactly this one (a Section's is '<host route>#<section path>')."""
    row = conn.execute("SELECT page_id FROM pages WHERE route_pattern = ?", (route_pattern,)).fetchone()
    return int(row[0]) if row else None


def route(conn: sqlite3.Connection, page_id: int) -> str | None:
    row = conn.execute("SELECT route_pattern FROM pages WHERE page_id = ?", (page_id,)).fetchone()
    return str(row[0]) if row else None


def is_section(conn: sqlite3.Connection, page_id: int) -> bool:
    """A Section: part of a host page, with no URL of its own (its host_route is set)."""
    row = conn.execute("SELECT host_route IS NOT NULL FROM pages WHERE page_id = ?", (page_id,)).fetchone()
    return bool(row and row[0])


def listing(conn: sqlite3.Connection) -> list[tuple[int, str, str, float]]:
    """Every page as (page_id, route pattern, title or '', risk), by page id."""
    rows = conn.execute("SELECT page_id, route_pattern, coalesce(title, ''), risk FROM pages ORDER BY page_id")
    return [(int(r[0]), str(r[1]), str(r[2]), float(r[3])) for r in rows]


def map_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Code-map totals: indexed files, nodes, edges and unresolved edges."""
    row = conn.execute(
        "SELECT (SELECT count(*) FROM indexed_files), (SELECT count(*) FROM code_nodes),"
        " (SELECT count(*) FROM code_edges), (SELECT count(*) FROM unresolved_edges)"
    ).fetchone()
    return dict(zip(("files", "nodes", "edges", "unresolved_edges"), map(int, row), strict=True))


def mutation_names(conn: sqlite3.Connection) -> set[str]:
    """Names of the GraphQL mutations the code map found (code_nodes of kind 'operation', op_type 'mutation')."""
    rows = conn.execute(
        "SELECT name FROM code_nodes WHERE kind = 'operation' AND json_extract(attrs, '$.op_type') = 'mutation'"
    )
    return {r[0] for r in rows}
