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
from typing import NamedTuple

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
_FRAME = re.compile(r"(?:at\s+)?(?:async\s+)?(?:([\w$.<>]+)\s*[@(]\s*)?([^\s()@]*)\)?\s*$")  # Chrome and Firefox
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
_FORWARD = f"""
WITH RECURSIVE reach(node_id, depth) AS (
  SELECT node_id, 0 FROM page_nodes WHERE page_id = :page
  UNION
  SELECT value, 0 FROM json_each(:seeds)
  UNION
  SELECT e.dst, r.depth + 1 FROM code_edges e JOIN reach r ON e.src = r.node_id WHERE r.depth < {MAX_DEPTH}
)
SELECT DISTINCT n.node_id, n.repo_id, n.rel_path, n.kind, n.name FROM reach r JOIN code_nodes n USING (node_id)
"""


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
    args = {"page": page_id, "seeds": msgspec.json.encode(list(seeds)).decode()}
    return [tuple(r) for r in conn.execute(_FORWARD, args)]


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
    m = _FRAME.match(normalize_frame(frame))
    names = set((m.group(1) or "").split(".")) - {""} if m else set()
    stem = Path(m.group(2)).stem.split(".")[0] if m else ""
    return {
        file_key(d[1], d[2]) for d in deps if d[4] in names or (stem not in _ENTRY_STEMS and Path(d[2]).stem == stem)
    }


def dark_features(conn: sqlite3.Connection, page_id: int) -> dict[str, list[str]]:
    """Flags, query parameters, guards, storage keys and overlays in the files the page is built from."""
    files = {(r[1], r[2]) for r in dependencies(conn, page_id) if r[3] in ("component", "route")}
    out: dict[str, list[str]] = {}
    for repo_id, rel, kind, name in conn.execute(
        f"SELECT repo_id, rel_path, kind, name FROM code_nodes WHERE kind IN {DARK_KINDS} ORDER BY kind, name"
    ):
        if (repo_id, rel) in files:
            out.setdefault(kind, []).append(name)
    return out


def constraints(conn: sqlite3.Connection, page_id: int) -> list[Constraint]:
    ids = [r[0] for r in dependencies(conn, page_id)]
    rows = conn.execute(
        "SELECT n.name, c.field, c.rule, c.value FROM schema_constraints c JOIN code_nodes n USING (node_id)"
        " WHERE c.node_id IN (SELECT value FROM json_each(?)) ORDER BY n.name, c.field, c.rule",
        (msgspec.json.encode(ids).decode(),),
    )
    return [Constraint(node=r[0], field=r[1], rule=r[2], value=r[3]) for r in rows]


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
        by_repo: dict[str, set[str]] = {}
        for key in files:
            repo, _, rel = key.partition(":")
            by_repo.setdefault(repo, set()).add(rel)
        return impact(self.conn, [n for repo, rels in by_repo.items() for n in seeds_for_files(self.conn, repo, rels)])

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


MAPPER_BATCH = 100  # spec 9.4: the most rows one mapper run is given
# Edges that tie a page to the backend first, then the component tree, then imports, then the rest.
_VALUE = "CASE u.kind WHEN 'calls_operation' THEN 0 WHEN 'served_by' THEN 0 WHEN 'invokes' THEN 0"
_VALUE += " WHEN 'renders' THEN 1 WHEN 'imports' THEN 2 ELSE 3 END"


MapperRow = tuple[int, str, str, str, str]  # id, source '<repo_id>:<rel_path>:<line>', kind, target text, reason
_UNRESOLVED = " FROM unresolved_edges u JOIN code_nodes n ON n.node_id = u.src"


class MapperBatch(NamedTuple):
    """What `map sync --status` shows the mapper: one batch of rows, how many rows match the filters in all, the
    reasons of the matching (repo, kind) pairs when --kind or --repo narrowed them, and the filters in words."""

    rows: list[MapperRow]
    total: int
    reasons: list[tuple[str, str, str, int]]  # repo, kind, reason, rows: by repo, kind, then the most rows
    scope: str  # '' when no filter was given
    generated: tuple[tuple[str, int], ...] = ()  # (repo, imports of git-ignored files): sync.generated_imports


def _where(kind: str | None, repo: str | None, after: int | None) -> tuple[str, list[str | int]]:
    tests = [("u.kind = ?", kind), ("n.repo_id = ?", repo), ("u.id > ?", after)]
    given = [(sql, value) for sql, value in tests if value is not None]
    return (" WHERE " + " AND ".join(sql for sql, _ in given) if given else ""), [value for _, value in given]


def unresolved_rows(
    conn: sqlite3.Connection,
    *,
    limit: int = MAPPER_BATCH,
    kind: str | None = None,
    repo: str | None = None,
    after: int | None = None,
) -> list[MapperRow]:
    """The rows the mapper answers (spec section 9.4): id, source '<repo_id>:<rel_path>:<line>', kind, the
    target's text and why it did not resolve. With no filter, the highest-value kinds first, then oldest first.
    With any of kind, repo (their ids) or after (only ids above it), by id, so that `after` the last id seen
    pages through the rows without repeating or skipping one."""
    where, params = _where(kind, repo, after)
    order = "u.id" if where else f"{_VALUE}, u.id"
    sql = (
        "SELECT u.id, n.repo_id || ':' || n.rel_path || ':' || coalesce(n.line, 0), u.kind, u.target_text, u.reason"
        f"{_UNRESOLVED}{where} ORDER BY {order} LIMIT ?"
    )
    return [(r[0], r[1], r[2], r[3], r[4]) for r in conn.execute(sql, (*params, limit))]


def mapper_batch(
    conn: sqlite3.Connection, *, kind: str | None = None, repo: str | None = None, after: int | None = None
) -> MapperBatch:
    """unresolved_rows with the count of every row the filters match and, for --kind or --repo, their reasons
    (counted without `after`: the population being paged through, not what is left of it)."""
    where, params = _where(kind, repo, after)
    total = conn.execute(f"SELECT count(*){_UNRESOLVED}{where}", params).fetchone()[0]
    reasons: list[tuple[str, str, str, int]] = []
    if kind is not None or repo is not None:
        where, params = _where(kind, repo, None)
        sql = (
            f"SELECT n.repo_id, u.kind, u.reason, count(*){_UNRESOLVED}{where}"
            " GROUP BY n.repo_id, u.kind, u.reason ORDER BY n.repo_id, u.kind, count(*) DESC, u.reason"
        )
        reasons = [(r[0], r[1], r[2], r[3]) for r in conn.execute(sql, params)]
    given = [("kind", kind), ("repo", repo), ("id after", after)]
    scope = ", ".join(f"{name} {value}" for name, value in given if value is not None)
    return MapperBatch(unresolved_rows(conn, kind=kind, repo=repo, after=after), total, reasons, scope)


def unresolved_by_repo_kind(conn: sqlite3.Connection) -> list[tuple[str, str, int]]:
    """(repo, edge kind, unresolved edges) for every pair that has any, the most first."""
    sql = (
        "SELECT n.repo_id, u.kind, count(*) FROM unresolved_edges u JOIN code_nodes n ON n.node_id = u.src"
        " GROUP BY n.repo_id, u.kind ORDER BY count(*) DESC, n.repo_id, u.kind"
    )
    return [(r[0], r[1], r[2]) for r in conn.execute(sql)]


class ResolvePair(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """The mapper's answer for one unresolved row (spec section 9.4), read by `map sync --resolve -`."""

    id: int  # unresolved_edges.id
    file: str  # the target's file key, '<repo_id>:<rel_path>'
    name: str = ""  # the target node's name in that file; empty: every node the file declares


PAIRS_KEY = "resolved_pairs"  # meta: [src node, its file's hash, kind, target text, target file, target name]
Pair = tuple[int, str, str, str, str, str]


def _targets(conn: sqlite3.Connection, src: int, file: str, name: str) -> list[int]:
    repo, colon, rel = file.partition(":")
    sql = "SELECT node_id FROM code_nodes WHERE repo_id = ? AND rel_path = ? AND ? IN ('', name) AND node_id != ?"
    return [r[0] for r in conn.execute(sql, (repo, rel, name, src))] if colon else []


def _link(conn: sqlite3.Connection, src: int, dsts: list[int], kind: str) -> int:
    sql = "INSERT OR IGNORE INTO code_edges(src, dst, kind) VALUES (?,?,?)"
    return conn.executemany(sql, [(src, d, kind) for d in dsts]).rowcount


def _pairs(conn: sqlite3.Connection, keep: list[Pair] | None = None) -> list[Pair]:
    """The stored pairs; with `keep`, store those instead."""
    if keep is not None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (PAIRS_KEY, msgspec.json.encode(keep).decode()),
        )
        return keep
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (PAIRS_KEY,)).fetchone()
    return msgspec.json.decode(row[0], type=list[Pair]) if row else []


def resolve_pairs(conn: sqlite3.Connection, pairs: Sequence[ResolvePair]) -> tuple[int, list[int]]:
    """Store the mapper's pairs inside the caller's write: each one adds edges, of the row's kind, from the row's
    source node to the target nodes, and deletes the row. Returns (edges added, ids of the pairs refused because
    the row or the target is unknown). Each pair is kept in meta and re-applied after every re-resolve."""
    added, refused, kept = 0, [], _pairs(conn)
    for p in pairs:
        row = conn.execute(
            "SELECT u.src, u.kind, u.target_text, f.blake3_hash FROM unresolved_edges u JOIN code_nodes n"
            " ON n.node_id = u.src JOIN indexed_files f USING (repo_id, rel_path) WHERE u.id = ?",
            (p.id,),
        ).fetchone()
        if not (dsts := _targets(conn, row[0], p.file, p.name) if row else []):
            refused.append(p.id)
            continue
        added += _link(conn, row[0], dsts, row[1])
        conn.execute("DELETE FROM unresolved_edges WHERE id = ?", (p.id,))
        kept.append((row[0], row[3], row[1], row[2], p.file, p.name))
    _pairs(conn, kept)
    return added, refused


def pair_sources(conn: sqlite3.Connection) -> dict[int, tuple[str, str, str, str]]:
    """The stored pairs' source nodes by key (repo, file, kind, name), taken before files are parsed again."""
    ids = msgspec.json.encode([p[0] for p in _pairs(conn)]).decode()
    sql = "SELECT node_id, repo_id, rel_path, kind, name FROM code_nodes"
    sql += " WHERE node_id IN (SELECT value FROM json_each(?))"
    return {r[0]: (r[1], r[2], r[3], r[4]) for r in conn.execute(sql, (ids,))}


def rekey_pairs(conn: sqlite3.Connection, sources: dict[int, tuple[str, str, str, str]]) -> None:
    """After files are parsed again, inside the caller's write: each pair points at the node that now has its source's
    key (a full sync parses an unchanged file again). A pair whose source is gone is dropped."""
    if not (pairs := _pairs(conn)):
        return
    sql = "SELECT node_id FROM code_nodes WHERE repo_id = ? AND rel_path = ? AND kind = ? AND name = ?"
    found = {old: row[0] for old, key in sources.items() if (row := conn.execute(sql, key).fetchone())}
    _pairs(conn, [(found[p[0]], *p[1:]) for p in pairs if p[0] in found])


def reapply_pairs(conn: sqlite3.Connection) -> int:
    """After a re-resolve, inside the caller's write: the stored pairs add their edges again and delete the rows the
    re-resolve brought back. A pair whose source file changed (its hash) or whose target is gone is dropped, so its
    row goes back to the mapper. Returns the number of pairs kept."""
    kept = []
    for src, digest, kind, text, file, name in _pairs(conn):
        same = conn.execute(
            "SELECT 1 FROM code_nodes n JOIN indexed_files f USING (repo_id, rel_path)"
            " WHERE n.node_id = ? AND f.blake3_hash = ?",
            (src, digest),
        ).fetchone()
        if same and (dsts := _targets(conn, src, file, name)):
            _link(conn, src, dsts, kind)
            conn.execute(
                "DELETE FROM unresolved_edges WHERE src = ? AND kind = ? AND target_text = ?", (src, kind, text)
            )
            kept.append((src, digest, kind, text, file, name))
    return len(_pairs(conn, kept))
