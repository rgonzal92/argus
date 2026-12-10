"""Pages and Sections. A Section's route is '<host route>#<section path>'."""

import sqlite3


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
