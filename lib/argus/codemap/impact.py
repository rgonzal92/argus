"""map impact: which pages a change can reach, ranked, plus what a page depends on.

Edges point from the dependent node to its dependency, so impact walks them backwards from the seeds to
route nodes, and a page's dependencies are found by walking forwards from its route nodes.
"""

import math
import re
import sqlite3
import subprocess
from collections.abc import Collection, Sequence
from pathlib import Path

import msgspec

from argus.codemap.facts import file_key, rest_key
from argus.core.config import Persona
from argus.core.fingerprint import normalize_frame
from argus.core.models import BugObservation

AUTHORIZE = "Authorize"  # the code map's guard for a C# [Authorize] attribute: 'Authorize' or 'Authorize:<roles>'

MAX_DEPTH = 12
DECAY = 0.7
COVER_ABOVE = 8  # a seed reaching more routes than this is reduced to a covering set
COVER_GROUPS = 3
DARK_KINDS = ("flag", "query_param", "guard", "storage_key", "overlay")
RRF_K = 60  # reciprocal rank fusion of the two code FTS rankings
SEARCH_CANDIDATES = 50  # nodes taken from each FTS ranking
_WORD = re.compile(r"\w+")
_ENDPOINT = re.compile(r"^\s*(?:([A-Za-z]+)\s+)?(/\S*)(?:\s+(\w+))?")  # 'POST /graphql Op', 'DELETE /api/x/:id'
_FRAME_HEAD = re.compile(r"(?:at\s+)?(?:async\s+)?(?:([\w$.<>]+)\s*[@(]\s*)?")  # Chrome and Firefox, before the file
_ENTRY_STEMS = frozenset({"", "index", "main"})  # a bundle's entry file names no source file

_BACKWARD = f"""
WITH RECURSIVE reach(node_id, seed, depth, variant) AS (
  SELECT value, value, 0, '' FROM json_each(:seeds)
  UNION
  SELECT e.src, r.seed, r.depth + 1, CASE WHEN r.depth = 0 THEN e.variant ELSE r.variant END
    FROM code_edges e JOIN reach r ON e.dst = r.node_id WHERE r.depth < {MAX_DEPTH}
)
SELECT r.seed, pn.page_id, p.route_pattern, min(r.depth), r.variant, p.risk
  FROM reach r JOIN page_nodes pn ON pn.node_id = r.node_id JOIN pages p ON p.page_id = pn.page_id
 GROUP BY r.seed, pn.page_id, r.variant
"""
_WALK = """
WITH RECURSIVE reach(node_id, depth) AS (
  SELECT node_id, 0 FROM page_nodes WHERE page_id IN (SELECT value FROM json_each(:pages))
  UNION
  SELECT value, 0 FROM json_each(:seeds)
  UNION
  SELECT e.{to}, r.depth + 1 FROM code_edges e JOIN reach r ON e.{frm} = r.node_id
   WHERE r.depth < {depth} AND e.kind != 'covers'
)
SELECT n.node_id, n.kind, n.name, n.repo_id, n.rel_path, coalesce(n.line, 0), min(r.depth)
  FROM reach r JOIN code_nodes n USING (node_id) GROUP BY n.node_id
"""


def _json(values: Collection[object]) -> str:
    return msgspec.json.encode(list(values)).decode()


class Node(msgspec.Struct, frozen=True):
    node_id: int
    kind: str
    name: str
    repo: str
    rel_path: str
    line: int
    depth: int = 0  # edges from the nearest seed or route node


class ImpactHit(msgspec.Struct, frozen=True):
    page_id: int
    route: str
    score: float
    depth: int


class Constraint(msgspec.Struct, frozen=True):
    node: str
    field: str
    rule: str
    value: str


def seeds_for_files(conn: sqlite3.Connection, repo_id: str, rel_paths: set[str]) -> list[int]:
    return [
        r[0]
        for r in conn.execute("SELECT node_id, rel_path FROM code_nodes WHERE repo_id = ?", (repo_id,))
        if r[1] in rel_paths
    ]


def seeds_for_file_keys(conn: sqlite3.Connection, files: Collection[str]) -> list[int]:
    """Node ids declared in `<repo_id>:<rel_path>` file keys."""
    by_repo: dict[str, set[str]] = {}
    for key in files:
        repo, _, rel = key.partition(":")
        by_repo.setdefault(repo, set()).add(rel)
    return [n for repo, rels in by_repo.items() for n in seeds_for_files(conn, repo, rels)]


def walk_nodes(
    conn: sqlite3.Connection, seeds: Collection[int] = (), page_ids: Collection[int] = (), *, up: bool = False
) -> dict[int, Node]:
    """Code nodes reached from seeds/pages (down), or leading to them (up), excluding e2e 'covers' edges."""
    sql = _WALK.format(to="src" if up else "dst", frm="dst" if up else "src", depth=MAX_DEPTH)
    rows = conn.execute(sql, {"pages": _json(page_ids), "seeds": _json(seeds)})
    return {r[0]: Node(*r) for r in rows}


def _ere_escape(text: str) -> str:
    return re.sub(r"([.^$*+?()\[\]{}|\\])", r"\\\1", text)


def files_for_ticket(root: Path, ticket_key: str) -> set[str]:
    """Files changed by commits (including merges) whose message names the ticket key as a whole word."""
    if not ticket_key:
        return set()
    pattern = rf"(^|[^[:alnum:]_-]){_ere_escape(ticket_key)}($|[^[:alnum:]_-])"
    try:
        out = subprocess.run(
            [
                "git",
                "-C",
                str(root),
                "log",
                "--diff-merges=first-parent",
                "-i",
                "--extended-regexp",
                f"--grep={pattern}",
                "--name-only",
                "--relative",
                "--format=",
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {f for f in out.splitlines() if f}


def impact(conn: sqlite3.Connection, seeds: list[int], *, cover: bool = True) -> list[ImpactHit]:
    """Pages reached from the seed nodes, best first.

    score = max over seeds of irf(seed) * 0.7^depth * (1 + page risk), where irf = ln(1 + R / r(seed)):
    R routes in all, r of them reached by the seed. A widely shared primitive therefore scores low, and
    when it reaches more than 8 pages only the riskiest page per call-site variant is kept (at most 3).
    """
    if not seeds:
        return []
    total = conn.execute("SELECT count(*) FROM page_nodes").fetchone()[0] or 1
    per_seed: dict[int, list[tuple[int, str, int, str, float]]] = {}
    for seed, page_id, route, depth, variant, risk in conn.execute(
        _BACKWARD, {"seeds": msgspec.json.encode(seeds).decode()}
    ):
        per_seed.setdefault(seed, []).append((page_id, route, depth, variant, risk))
    best: dict[int, ImpactHit] = {}
    for hits in per_seed.values():
        pages = {h[0] for h in hits}
        irf = math.log(1 + total / len(pages))
        if cover and len(pages) > COVER_ABOVE:
            hits = _covering_set(hits)
        for page_id, route, depth, _, risk in hits:
            hit = ImpactHit(page_id=page_id, route=route, score=round(irf * DECAY**depth * (1 + risk), 4), depth=depth)
            if page_id not in best or hit.score > best[page_id].score:
                best[page_id] = hit
    return sorted(best.values(), key=lambda h: (-h.score, h.route))


def _covering_set(hits: list[tuple[int, str, int, str, float]]) -> list[tuple[int, str, int, str, float]]:
    groups: dict[str, tuple[int, str, int, str, float]] = {}
    for h in sorted(hits, key=lambda h: (-h[4], h[2], h[1])):
        groups.setdefault(h[3], h)
    return sorted(groups.values(), key=lambda h: (-h[4], h[2], h[1]))[:COVER_GROUPS]


Deps = list[tuple[int, str, str, str, str]]


def dependencies(conn: sqlite3.Connection, page_id: int | None, seeds: Collection[int] = ()) -> Deps:
    """(node_id, repo_id, rel_path, kind, name) of everything the page, or the seed nodes, depend on, across repos."""
    pids = (page_id,) if page_id is not None else ()
    return [(n.node_id, n.repo, n.rel_path, n.kind, n.name) for n in walk_nodes(conn, seeds, pids).values()]


def _endpoint_files(conn: sqlite3.Connection, endpoint: str, deps: Deps) -> set[str]:
    """The files of the endpoint's operation, or of its REST client and handler nodes, of everything they lead to,
    and of the page's code (deps) that calls them."""
    if (m := _ENDPOINT.match(endpoint)) is None:
        return set()
    method, path, op = m.groups()
    rest = "" if op else rest_key(method or "GET", path)
    seeds = [
        r[0]
        for r in conn.execute(
            "SELECT node_id FROM code_nodes WHERE (kind = 'operation' AND name = ?) OR (kind = 'api_client' AND"
            " name = ?) OR (kind = 'handler' AND json_extract(attrs, '$.rest') = ?)",
            (op or "", rest, rest),
        )
    ]
    sql = "SELECT src FROM code_edges WHERE dst IN (SELECT value FROM json_each(?))"
    callers = {r[0] for r in conn.execute(sql, (msgspec.json.encode(seeds).decode(),))} if seeds else set()
    reached = dependencies(conn, None, seeds) if seeds else []
    return {file_key(d[1], d[2]) for d in deps if d[0] in callers} | {file_key(d[1], d[2]) for d in reached}


def _frame_files(frame: str, deps: Deps) -> set[str]:
    """The page's files (deps) the stack frame names: by its function or component, or by its file name."""
    f = normalize_frame(frame).removesuffix(")")
    loc = re.split(r"[\s()@]", f)[-1]  # the file is the whole trailing run without whitespace, parens or '@'
    m = _FRAME_HEAD.fullmatch(f[: len(f) - len(loc)])
    names = set((m.group(1) or "").split(".")) - {""} if m else set()
    stem = Path(loc).stem.split(".")[0] if m else ""
    return {
        file_key(d[1], d[2]) for d in deps if d[4] in names or (stem not in _ENTRY_STEMS and Path(d[2]).stem == stem)
    }


def dark_nodes_in_files(conn: sqlite3.Connection, files: set[tuple[str, str]]) -> dict[int, Node]:
    """Dark-feature nodes declared in `(repo_id, rel_path)` files."""
    if not files:
        return {}
    sql = f"SELECT node_id, kind, name, repo_id, rel_path, coalesce(line, 0) FROM code_nodes WHERE kind IN {DARK_KINDS}"
    return {r[0]: Node(*r) for r in conn.execute(sql) if (r[3], r[4]) in files}


def dark_features(conn: sqlite3.Connection, page_id: int) -> dict[str, list[str]]:
    """Flags, query parameters, guards, storage keys and overlays in the files the page is built from."""
    files = {(r[1], r[2]) for r in dependencies(conn, page_id) if r[3] in ("component", "route")}
    out: dict[str, list[str]] = {}
    for n in sorted(dark_nodes_in_files(conn, files).values(), key=lambda n: (n.kind, n.name)):
        out.setdefault(n.kind, []).append(n.name)
    return out


def constraints_for_nodes(conn: sqlite3.Connection, node_ids: Collection[int]) -> list[tuple[int, str, str, str, str]]:
    """(node_id, node_name, field, rule, value) for schema_constraints attached to any of `node_ids`."""
    if not node_ids:
        return []
    sql = (
        "SELECT c.node_id, n.name, c.field, c.rule, c.value FROM schema_constraints c JOIN code_nodes n"
        " USING (node_id) WHERE c.node_id IN (SELECT value FROM json_each(?)) ORDER BY n.name, c.field, c.rule, c.value"
    )
    return [(r[0], r[1], r[2], r[3], r[4]) for r in conn.execute(sql, (_json(node_ids),))]


def constraints(conn: sqlite3.Connection, page_id: int) -> list[Constraint]:
    rows = constraints_for_nodes(conn, [r[0] for r in dependencies(conn, page_id)])
    return [Constraint(node=name, field=f, rule=r, value=v) for _, name, f, r, v in rows]


def oracles(conn: sqlite3.Connection, page_id: int, personas: Sequence[Persona]) -> dict[str, frozenset[str]]:
    """Personas refused each operation or REST call the page reaches via `[Authorize:<roles>]` guards."""
    known, out = [p for p in personas if p.roles], dict[str, frozenset[str]]()
    for node_id, _, _, kind, name in dependencies(conn, page_id) if known else []:
        if kind not in ("operation", "api_client"):
            continue
        guards = [d[4].partition(":") for d in dependencies(conn, None, [node_id]) if d[3] == "guard"]
        needs = [{r.strip() for r in roles.split(",")} - {""} for head, _, roles in guards if head == AUTHORIZE]
        if refused := frozenset(p.name for p in known for need in needs if need and not need & set(p.roles)):
            out[name] = refused
    return out


def services(conn: sqlite3.Connection, page_id: int) -> list[str]:
    """Service names of the backend repos whose handlers the page reaches: the log-query selectors."""
    repos = {r[1] for r in dependencies(conn, page_id) if r[3] == "handler"}
    return sorted(
        r[0]
        for r in conn.execute(
            "SELECT service_name FROM repos WHERE service_name IS NOT NULL AND repo_id IN "
            "(SELECT value FROM json_each(?))",
            (msgspec.json.encode(sorted(repos)).decode(),),
        )
    )


def recompute_risk(conn: sqlite3.Connection, churn_by_file: dict[tuple[str, str], int]) -> None:
    """risk = 0.5 bug density + 0.3 churn + 0.2 heal rate, each scaled to 0..1 across pages."""
    page_ids = [int(r[0]) for r in conn.execute("SELECT page_id FROM pages")]
    bugs = {
        int(r[0]): float(r[1])
        for r in conn.execute("SELECT page_id, count(*) FROM bugs WHERE status <> 'INVALID' GROUP BY page_id")
    }
    heals = {
        int(r[0]): float(r[1])
        for r in conn.execute(
            "SELECT page_id, sum(heal_count) * 1.0 / (sum(hit_count) + sum(heal_count))"
            " FROM locator_cache GROUP BY page_id HAVING sum(hit_count) + sum(heal_count) > 0"
        )
    }
    churn = {p: sum(churn_by_file.get((r[1], r[2]), 0) for r in dependencies(conn, p)) for p in page_ids}
    top = (
        max(bugs.values(), default=0.0) or 1.0,
        max(churn.values(), default=0) or 1,
        max(heals.values(), default=0.0) or 1.0,
    )
    rows = [
        (
            bugs.get(p, 0.0),
            round(heals.get(p, 0.0), 4),
            churn[p],
            round(0.5 * bugs.get(p, 0.0) / top[0] + 0.3 * churn[p] / top[1] + 0.2 * heals.get(p, 0.0) / top[2], 4),
            p,
        )
        for p in page_ids
    ]
    conn.executemany("UPDATE pages SET bug_ewma = ?, heal_ewma = ?, churn_30d = ?, risk = ? WHERE page_id = ?", rows)


def _fts(conn: sqlite3.Connection, table: str, terms: list[str]) -> list[int]:
    """Node ids whose column matches any term, best BM25 first. Every term is a quoted string, so no ticket text is
    read as FTS5 syntax. E2e tests are left out: their titles read like ticket text, and no page is reached from
    them (their 'covers' edges point at the routes)."""
    query = " OR ".join('"' + t.replace('"', '""') + '"' for t in dict.fromkeys(terms))
    sql = (
        f"SELECT rowid FROM {table} WHERE {table} MATCH ?"
        " AND rowid NOT IN (SELECT node_id FROM code_nodes WHERE kind = 'e2e_test')"
        f" ORDER BY bm25({table}) LIMIT {SEARCH_CANDIDATES}"
    )
    return [r[0] for r in conn.execute(sql, (query,))] if query else []


def search_nodes(conn: sqlite3.Connection, text: str, *, limit: int = 20) -> list[tuple[int, float]]:
    """(node id, score 0..1) of the code nodes the text names, best first: the stemmed name terms and the trigram
    names (words of 4 letters or more, so a fragment finds 'DashboardStats'), each ranked by BM25, fused by RRF."""
    words = [w.lower() for w in _WORD.findall(text)]
    fused: dict[int, float] = {}
    for ranking in (_fts(conn, "code_fts_stem", words), _fts(conn, "code_fts_tri", [w for w in words if len(w) > 3])):
        for rank, node in enumerate(ranking, 1):
            fused[node] = fused.get(node, 0.0) + 1.0 / (RRF_K + rank)
    best = max(fused.values(), default=1.0)
    return sorted(((n, f / best) for n, f in fused.items()), key=lambda x: (-x[1], x[0]))[:limit]


class MapFacts:
    """engine.ports.CodeFacts over the code map and git; a file is '<repo_id>:<rel_path>'. Read-only: it opens no
    write, and the engine asks it before opening its own. Repo roots are the ones the last `map sync` recorded."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._touched: dict[str, set[str]] = {}

    def touched_files(self, ticket_key: str) -> set[str]:
        if not ticket_key:
            return set()
        if ticket_key not in self._touched:
            repos = self.conn.execute("SELECT repo_id, root FROM repos ORDER BY repo_id").fetchall()
            self._touched[ticket_key] = {
                file_key(repo, rel) for repo, root in repos for rel in files_for_ticket(Path(root), ticket_key)
            }
        return set(self._touched[ticket_key])

    def impact_of_files(self, files: Collection[str]) -> Sequence[ImpactHit]:
        return impact(self.conn, seeds_for_file_keys(self.conn, files))

    def impact_of_pages(self, page_ids: Collection[int]) -> Sequence[ImpactHit]:
        return impact(self.conn, [d[0] for p in page_ids for d in dependencies(self.conn, p)])

    def search_code(self, text: str, *, limit: int = 20) -> Sequence[ImpactHit]:
        """Pages reached from the `limit` best nodes the text names. A page scores the sum, over those nodes, of its
        impact score times the node's, so a page that many matching nodes reach ranks first."""
        found: dict[int, ImpactHit] = {}
        for node, weight in search_nodes(self.conn, text, limit=limit):
            for h in impact(self.conn, [node]):
                old = found.get(h.page_id, msgspec.structs.replace(h, score=0.0))
                found[h.page_id] = ImpactHit(h.page_id, h.route, old.score + h.score * weight, min(h.depth, old.depth))
        hits = [msgspec.structs.replace(h, score=round(h.score, 4)) for h in found.values()]
        return sorted(hits, key=lambda h: (-h.score, h.route))[:limit]

    def dark_features(self, page_id: int) -> dict[str, list[str]]:
        return dark_features(self.conn, page_id)

    def services(self, page_id: int) -> list[str]:
        return services(self.conn, page_id)

    def constraints(self, page_id: int) -> list[Constraint]:
        return constraints(self.conn, page_id)

    def oracles(self, page_id: int, personas: Sequence[Persona]) -> dict[str, frozenset[str]]:
        return oracles(self.conn, page_id, personas)

    def place(self, page_id: int, obs: BugObservation) -> set[str] | None:
        """With an endpoint or a top frame, only the files they connect the bug to (_endpoint_files, _frame_files);
        with neither, the component files the page is built from. None when that finds nothing: the map cannot
        place the bug, and the human decides at the close Gate."""
        deps = dependencies(self.conn, page_id)
        if not (obs.endpoint or obs.top_frame):
            return {file_key(d[1], d[2]) for d in deps if d[3] == "component"} or None
        found = _endpoint_files(self.conn, obs.endpoint, deps) if obs.endpoint else set()
        return (found | (_frame_files(obs.top_frame, deps) if obs.top_frame else set())) or None
