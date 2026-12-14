"""Pages and Sections. A Section's route is '<host route>#<section path>'."""

import sqlite3
from collections import Counter
from urllib.parse import parse_qs, urlencode, urlsplit

from argus.core.fingerprint import normalize_route
from argus.core.models import PartialHistory, encode_json
from argus.core.models import best_route as best_route
from argus.store import decisions, research


def map_coverage(conn: sqlite3.Connection, files: set[str]) -> str:
    if isinstance(files, PartialHistory) and files.failed:
        return files.warning() + ". Impact based on code search only."
    warning = files.warning() + "\n" if isinstance(files, PartialHistory) else ""
    if not files:
        return warning + "No files found in available ticket history. Check the ticket key and repository coverage."
    indexed, mapped = conn.execute(
        """SELECT count(f.rel_path),sum(EXISTS(SELECT 1 FROM code_nodes n
           WHERE n.repo_id=f.repo_id AND n.rel_path=f.rel_path))
           FROM json_each(?) j LEFT JOIN indexed_files f
           ON f.repo_id=substr(j.value,1,instr(j.value,':')-1) AND f.rel_path=substr(j.value,instr(j.value,':')+1)""",
        (encode_json(files).decode(),),
    ).fetchone()
    return (
        warning + f"Map coverage: {indexed} of {len(files)} touched files indexed, {mapped} with nodes."
        " Some nodes reach no page."
    )


def scale_risk(conn: sqlite3.Connection) -> None:
    conn.execute("""UPDATE pages SET risk=round(
        0.5*bug_ewma/coalesce(nullif((SELECT max(bug_ewma) FROM pages),0),1)
        +0.3*churn_30d/coalesce(nullif((SELECT max(churn_30d) FROM pages),0),1)
        +0.2*heal_ewma/coalesce(nullif((SELECT max(heal_ewma) FROM pages),0),1),4)""")


def finish_risk(conn: sqlite3.Connection, run_id: str) -> None:
    """Fold this Run's distinct bugs and locator repair rate into each tested page once."""
    conn.execute(
        """UPDATE pages SET
        bug_ewma=0.7*bug_ewma+0.3*(SELECT count(DISTINCT b.bug_id) FROM bug_sightings s JOIN bugs b USING(bug_id)
          WHERE s.run_id=? AND b.page_id=pages.page_id AND b.status!='INVALID'),
        heal_ewma=coalesce((SELECT 0.7*heal_ewma+0.3*heals/(hits+heals) FROM run_locator_counts u
          WHERE u.run_id=? AND u.page_id=pages.page_id),heal_ewma)
        WHERE page_id IN (SELECT page_id FROM run_pages WHERE run_id=?)""",
        (run_id, run_id, run_id),
    )
    scale_risk(conn)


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


def hosts(
    conn: sqlite3.Connection,
    *,
    declared: bool = False,
    run_id: str | None = None,
    rules: dict[str, research.Serving | None] | None = None,
) -> dict[str, tuple[str, int, research.Serving | None]]:
    rules = research.servings(conn) if rules is None else rules
    approved = decisions.approved_pages(conn, run_id) if declared and run_id else set()
    rows = conn.execute(
        """SELECT route_pattern,page_id,(SELECT count(DISTINCT CASE
            WHEN owner.value LIKE 'comp:@%#%' AND substr(owner.value,7,1) NOT IN ('.','/') THEN owner.value
            ELSE r.repo_id || ':' || r.rel_path || ':' || owner.value END)
        FROM page_nodes pn JOIN code_nodes r USING(node_id) JOIN json_each(r.attrs,'$.owners') owner
        WHERE pn.page_id=pages.page_id AND instr(r.name,'*')=0)
        FROM pages WHERE host_route IS NULL AND
        (NOT ? OR page_id IN (SELECT value FROM json_each(?)) OR EXISTS (
        SELECT 1 FROM page_nodes pn JOIN code_nodes USING(node_id) JOIN repos USING(repo_id)
        WHERE pn.page_id=pages.page_id AND role='frontend' AND head_sha IS NOT NULL AND kind='route'))""",
        (declared, encode_json(approved).decode()),
    )
    candidates = [
        (
            (serving.prefix(pattern) if serving else "") + pattern,
            (pattern, pid, serving) if owners <= 1 and (key not in rules or serving) else ("", 0, None),
        )
        for pattern, pid, owners in rows
        for key in [research.scope("route:" + pattern)]
        for serving in [rules.get(key)]
    ]
    counts = Counter(path for path, _ in candidates)
    return {path: row if counts[path] == 1 else ("", 0, None) for path, row in candidates}


def page_for_path(conn: sqlite3.Connection, path: str) -> int | None:
    """The page a URL or path is on. Stored host route patterns are matched segment by segment (':param' takes any
    segment, most literal segments winning, earliest literal on a tie); if none fits, the normalized route is looked
    up exactly."""
    clean = urlsplit(path).path
    patterns = hosts(conn)
    if matched := best_route(clean, patterns):
        return patterns[matched][1] or None
    return page_id(conn, normalize_route(path)) if "#" in path else None


def selectors(serving: research.Serving | None, url: str) -> dict[str, str]:
    query = parse_qs(urlsplit(url).query, keep_blank_values=True)
    return {
        k: vs[0]
        for k, allowed in (serving.tabs if serving else {}).items()
        if k.startswith("?") and (vs := query.get(k[1:])) and len(vs) == 1 and vs[0] in allowed
    }


def selected_path(path: str, fields: dict[str, str]) -> str:
    query = urlencode(sorted((k[1:], v) for k, v in fields.items() if k.startswith("?")))
    return path + ("?" + query if query else "")


def target_path(conn: sqlite3.Connection, target: str) -> str:
    parts = urlsplit(target)
    path = parts.path
    if parts.query and (pid := page_for_path(conn, path)):
        path = selected_path(path, selectors(research.serving(conn, route(conn, pid) or ""), target))
    return path + ("#" + parts.fragment if parts.fragment else "")


def resolve_page(conn: sqlite3.Connection, target: str) -> int | None:
    """A route pattern or Section ('<host>#<section>') exactly, else the page a path is on; a '#<section>' suffix
    resolves against the matched host route when that Section exists."""
    if (found := page_id(conn, target)) is not None:
        if any(row[1] == found for row in hosts(conn).values()) or "#" in target:
            return found
        return None
    path, _, section = target.partition("#")
    host = page_for_path(conn, path)
    if host is None or not section:
        return host
    return page_id(conn, section_route(route(conn, host) or path, section))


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
