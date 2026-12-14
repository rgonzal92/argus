"""map impact: which pages a change can reach, ranked, plus what a page depends on.

Edges point from the dependent node to its dependency, so impact walks them backwards from the seeds to
route nodes, and a page's dependencies are found by walking forwards from its route nodes.
"""

import math
import re
import sqlite3
import subprocess
from collections.abc import Callable, Collection, Iterable, Sequence
from functools import lru_cache
from pathlib import Path

import msgspec

from argus.codemap.facts import file_key, rest_key, ver_wildcard
from argus.codemap.sources import git, nested_roots, regular
from argus.core.fingerprint import normalize_frame
from argus.core.models import BugObservation, PartialHistory
from argus.store.pages import best_route, scale_risk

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
_DOTNET_FRAME = re.compile(
    r"(?:at\s+)?([\w$.`<>]+)\([^()]*\)(?:\s+in\s+.*)?"
)  # no space before '(': not a browser frame
_ENTRY_STEMS = frozenset({"", "index", "main"})  # a bundle's entry file names no source file
# an identity prop in an edge variant ('k=v,k2=v2', sorted): its value runs to the next ',<prop>' item, so a comma
# inside an aria-label stays with it
_ID_PROPS = re.compile(r"(?i)(?:^|,)(?:data-testid|testid|id|key|aria-label)=.*?(?=,[\w-]+(?:=|,|$)|$)")

# (node, next node, variant) of the edges at the given nodes: backwards for impact, either way for a walk
_BACK = "SELECT dst, src, variant FROM code_edges WHERE dst IN (SELECT value FROM json_each(?))"
_DOWN = (
    "SELECT DISTINCT src, dst, '' FROM code_edges WHERE src IN (SELECT value FROM json_each(?)) AND kind != 'covers'"
)
_UP = "SELECT DISTINCT dst, src, '' FROM code_edges WHERE dst IN (SELECT value FROM json_each(?)) AND kind != 'covers'"
Adjacency = dict[int, list[tuple[int, str]]]
Hit = tuple[int, str, int, str, float]  # page_id, route, depth, variant, risk


def _json(values: Collection[object]) -> str:
    return msgspec.json.encode(list(values)).decode()


def _load(conn: sqlite3.Connection, adj: Adjacency, nodes: Collection[int], sql: str) -> None:
    """Add the edges of the nodes not yet in `adj`, by one indexed query."""
    todo = [n for n in nodes if n not in adj]
    for n in todo:
        adj[n] = []
    for node, nxt, variant in conn.execute(sql, (_json(todo),)) if todo else ():
        adj[node].append((nxt, variant))


def _bfs(conn: sqlite3.Connection, start: Iterable[int], sql: str, adj: Adjacency) -> dict[int, int]:
    """Node -> fewest edges from `start`, up to MAX_DEPTH, loading edges into `adj` one level at a time."""
    depth = dict.fromkeys(start, 0)
    frontier = list(depth)
    for d in range(1, MAX_DEPTH + 1):
        _load(conn, adj, frontier, sql)
        nxt = {m for n in frontier for m, _ in adj[n]} - depth.keys()
        depth.update(dict.fromkeys(nxt, d))
        if not (frontier := list(nxt)):
            break
    return depth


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
    sql = "SELECT node_id FROM code_nodes WHERE repo_id = ? AND rel_path IN (SELECT value FROM json_each(?))"
    return [r[0] for r in conn.execute(sql, (repo_id, _json(rel_paths)))]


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
    sql = "SELECT node_id FROM page_nodes WHERE page_id IN (SELECT value FROM json_each(?))"
    depth = _bfs(conn, [*(r[0] for r in conn.execute(sql, (_json(page_ids),))), *seeds], _UP if up else _DOWN, {})
    sql = (
        "SELECT node_id, kind, name, repo_id, rel_path, coalesce(line, 0) FROM code_nodes"
        " WHERE node_id IN (SELECT value FROM json_each(?)) ORDER BY node_id"
    )
    return {
        n: Node(n, kind, name, repo, rel, line, depth[n])
        for n, kind, name, repo, rel, line in conn.execute(sql, (_json(depth),))
    }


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
                "--no-renames",
                "-i",
                "--extended-regexp",
                f"--grep={pattern}",
                "--name-only",
                "--relative",
                "--format=",
                "-z",  # names as written: without it git quotes a non-ASCII one
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        ).stdout
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise OSError(f"Git history unavailable for {root}") from exc
    return {f.strip("\n") for f in out.split("\0") if f.strip("\n")}


def impact(conn: sqlite3.Connection, seeds: list[int], *, cover: bool = True) -> list[ImpactHit]:
    """Pages reached from the seed nodes, best first.

    score = max over seeds of irf(seed) * 0.7^depth * (1 + page risk), where irf = ln(1 + R / r(seed)):
    R routes in all, r of them reached by the seed. A widely shared primitive therefore scores low, and
    when it reaches more than 8 pages only the riskiest page per call-site variant is kept (at most 3).
    """
    if not seeds:
        return []
    total = conn.execute("SELECT count(*) FROM page_nodes").fetchone()[0] or 1
    found, order, pages = _masks(conn, seeds)

    def row(page_id: int, depth: int, variant: str) -> Hit:
        return (page_id, pages[page_id][0], depth, variant, pages[page_id][1])

    best: dict[int, ImpactHit] = {}
    for masks in found.values():
        reached = 0
        for _, _, bits in masks:
            reached |= bits
        irf = math.log(1 + total / reached.bit_count())
        if cover and reached.bit_count() > COVER_ABOVE:  # only a mask's riskiest page, its lowest bit, can be kept
            hits = _covering_set([row(order[(b & -b).bit_length() - 1], d, v) for v, d, b in masks])
        else:
            hits = [row(order[i], d, v) for v, d, b in masks for i in range(b.bit_length()) if b >> i & 1]
        for page_id, route, depth, _, risk in hits:
            hit = ImpactHit(page_id=page_id, route=route, score=round(irf * DECAY**depth * (1 + risk), 4), depth=depth)
            if page_id not in best or hit.score > best[page_id].score:
                best[page_id] = hit
    return sorted(best.values(), key=lambda h: (-h.score, h.route))


Masks = dict[int, list[tuple[str, int, int]]]  # seed -> (variant, depth, pages as bits)


def _masks(conn: sqlite3.Connection, seeds: list[int]) -> tuple[Masks, list[int], dict[int, tuple[str, float]]]:
    """Per seed, ascending: the pages each variant reaches the seed from in the fewest edges (walks, up to
    MAX_DEPTH), as (variant, depth, bits); bit i is `order[i]`, riskiest page first, then by route. The variant is
    the first edge's; the seed's own page has '', at depth 0. Also page -> (route, risk).

    Two stages instead of a walk per seed. `near` is every node within MAX_DEPTH edges back of any seed. Then all
    pages walk forwards inside `near` at once, a node holding a bitmask of the pages that reach it (bit i: the i-th
    page by id): a page first reaching the source of an edge (source -> seed, v) after d edges reaches the seed
    with variant v after d + 1, and `done` keeps only the first, fewest, per (seed, variant, page). Exact, as every
    node on such a walk is within MAX_DEPTH edges back of the seed, so in `near`, and has its edges in `adj`."""
    adj: Adjacency = {}
    near = _bfs(conn, seeds, _BACK, adj)
    ahead: dict[int, list[int]] = {n: [] for n in near}  # the edges inside `near`, forwards
    for dst, sources in adj.items():
        for src, _ in sources:
            if src in near:
                ahead[src].append(dst)
    into: dict[int, set[tuple[int, str]]] = {}  # source -> the (seed, variant) of its edges into seeds
    for s in set(seeds):
        for src, v in adj[s]:
            into.setdefault(src, set()).add((s, v))
    pages: dict[int, tuple[str, float]] = {}
    routes: list[tuple[int, int]] = []
    sql = "SELECT pn.node_id, p.page_id, p.route_pattern, p.risk FROM page_nodes pn JOIN pages p USING (page_id)"
    for node, page_id, route, risk in conn.execute(sql):
        pages[page_id] = (route, risk)
        if node in near:
            routes.append((node, page_id))
    order = sorted({p for _, p in routes}, key=lambda p: (-pages[p][1], pages[p][0], p))
    bit = {p: 1 << i for i, p in enumerate(order)}
    level: dict[int, int] = {}  # node -> the pages first reaching it at this depth
    for node, page_id in routes:
        level[node] = level.get(node, 0) | bit[page_id]
    seen = dict(level)
    done = {(s, ""): level[s] for s in level.keys() & set(seeds)}  # (seed, variant) -> pages already reached
    found: Masks = {}
    for (s, _), bits in done.items():
        found.setdefault(s, []).append(("", 0, bits))
    for d in range(1, MAX_DEPTH + 1):
        for src, bits in level.items():
            for key in into.get(src, ()):
                if new := bits & ~done.get(key, 0):
                    done[key] = done.get(key, 0) | new
                    found.setdefault(key[0], []).append((key[1], d, new))
        reached: dict[int, int] = {}
        for n, bits in level.items() if d < MAX_DEPTH else ():
            for m in ahead[n]:
                reached[m] = reached.get(m, 0) | bits
        level = {m: new for m, bits in reached.items() if (new := bits & ~seen.get(m, 0))}
        for m, new in level.items():
            seen[m] = seen.get(m, 0) | new
        if not level:
            break
    return dict(sorted(found.items())), order, pages


@lru_cache(4096)  # the same few variants recur across every page's hits
def _site_free(variant: str) -> str:
    return _ID_PROPS.sub("", variant).lstrip(",")


def _covering_set(hits: list[tuple[int, str, int, str, float]]) -> list[tuple[int, str, int, str, float]]:
    """The riskiest hit per call-site variant, the variant read without the props that only name the call site (a
    test id, a key, an aria-label): two Buttons that differ by testId are one variant."""
    groups: dict[str, tuple[int, str, int, str, float]] = {}
    for h in hits:  # one pass, not a sort: the first of the riskiest, then shallowest, then route, per group
        g = groups.get(k := _site_free(h[3]))
        if g is None or h[4] > g[4] or (h[4] == g[4] and (h[2], h[1], h[3]) < (g[2], g[1], g[3])):
            groups[k] = h
    return sorted(groups.values(), key=lambda h: (-h[4], h[2], h[1], h[3]))[:COVER_GROUPS]


Deps = list[tuple[int, str, str, str, str]]


def dependencies(conn: sqlite3.Connection, page_id: int | None, seeds: Collection[int] = ()) -> Deps:
    """(node_id, repo_id, rel_path, kind, name) of everything the page, or the seed nodes, depend on, across repos."""
    pids = (page_id,) if page_id is not None else ()
    return [(n.node_id, n.repo, n.rel_path, n.kind, n.name) for n in walk_nodes(conn, seeds, pids).values()]


def _endpoint_files(conn: sqlite3.Connection, endpoint: str, deps: Deps) -> set[str]:
    """The files of the endpoint's operation, or of its REST client and handler nodes (a controller action by any of
    its routes, `v1` matching `v{version}`, or an OpenAPI operation), of everything they lead to, and of the page's
    code (deps) that calls them."""
    if (m := _ENDPOINT.match(endpoint)) is None:
        return set()
    method, path, op = m.groups()
    rest = "" if op else rest_key(method or "GET", path)
    seeds = [
        r[0]
        for r in conn.execute(
            "SELECT node_id FROM code_nodes WHERE (kind = 'operation' AND name = :op) OR (kind = 'api_client' AND"
            " name = :rest) OR (kind = 'handler' AND (json_extract(attrs, '$.rest') IN (:rest, :wild)"
            " OR json_extract(attrs, '$.openapi_rest') IN (:rest, :wild)"
            " OR EXISTS (SELECT 1 FROM json_each(attrs, '$.rest_extra') WHERE value IN (:rest, :wild))))",
            {"op": op or "", "rest": rest, "wild": ver_wildcard(rest)},
        )
    ]
    sql = "SELECT src FROM code_edges WHERE dst IN (SELECT value FROM json_each(?))"
    callers = {r[0] for r in conn.execute(sql, (msgspec.json.encode(seeds).decode(),))} if seeds else set()
    reached = dependencies(conn, None, seeds) if seeds else []
    return {file_key(d[1], d[2]) for d in deps if d[0] in callers} | {file_key(d[1], d[2]) for d in reached}


def _frame_files(conn: sqlite3.Connection, frame: str, deps: Deps) -> set[str]:
    """The page's files (deps) the stack frame names: by its function or component, or by its file name. A .NET
    frame (`Ns.Class.Method(args)`, an async `<Method>d__4.MoveNext` read as Method) names a handler node: one the
    page reaches, else the one handler file of that name anywhere in the map (several: none, never a guess)."""
    if net := _DOTNET_FRAME.fullmatch(normalize_frame(frame)):
        parts = re.sub(r"\.<(\w+)>d__\d+\.MoveNext$", r".\1", net[1]).split(".")
        names = {".".join(parts[i:j]) for j in (len(parts) - 1, len(parts)) for i in range(j)}
        if hit := {file_key(d[1], d[2]) for d in deps if d[3] == "handler" and d[4] in names}:
            return hit
        sql = "SELECT repo_id, rel_path FROM code_nodes WHERE kind = 'handler'"
        sql += " AND name IN (SELECT value FROM json_each(?))"
        anywhere = {file_key(r[0], r[1]) for r in conn.execute(sql, (_json(names),))}
        return anywhere if len(anywhere) == 1 else set()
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


def constraints(conn: sqlite3.Connection, page_id: int, *, forms: bool = True) -> list[Constraint]:
    """The rules in the code the page reaches. `forms` False leaves out a form's own rules (schema-zod rows, on a
    component): a write probe sends values outside the API's rules only, since a form may be stricter than its
    API on purpose. A component's guard branches stay."""
    deps = dependencies(conn, page_id)
    comps = set() if forms else {d[0] for d in deps if d[3] == "component"}
    rows = constraints_for_nodes(conn, [d[0] for d in deps])
    return [Constraint(node=name, field=f, rule=r, value=v) for i, name, f, r, v in rows if i not in comps or not f]


def drift(conn: sqlite3.Connection, page_id: int) -> list[str]:
    """Where the page's front-end rules (TS files) and back-end rules (any other file) set the same rule on the same
    field, by name with case dropped, to different values: 'fanSpeed min: front end 0, back end >0'. A note for
    the dossier: a value one side takes and the other refuses is a boundary worth testing."""
    deps = dependencies(conn, page_id)
    front = {d[0] for d in deps if d[2].endswith((".ts", ".tsx"))}
    sides: dict[tuple[str, str], dict[bool, set[str]]] = {}
    spelt: dict[str, str] = {}  # the front end's spelling of each field
    for node_id, _, f, rule, value in constraints_for_nodes(conn, [d[0] for d in deps]):
        sides.setdefault((f.lower(), rule), {}).setdefault(node_id in front, set()).add(value)
        spelt.setdefault(f.lower(), f) if node_id in front else None
    return [
        f"{spelt.get(f, f)} {rule}: front end {', '.join(sorted(s[True]))}, back end {', '.join(sorted(s[False]))}"
        for (f, rule), s in sorted(sides.items())
        if f and len(s) == 2 and s[True] != s[False] and rule not in ("required", "nullable", "guard_branch")
    ]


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
    conn.executemany("UPDATE pages SET churn_30d=? WHERE page_id=?", [(churn[p], p) for p in page_ids])
    # Bootstrap old workspaces only until their first completed Run supplies samples.
    conn.executemany(
        """UPDATE pages SET bug_ewma=?,heal_ewma=? WHERE page_id=? AND NOT EXISTS(
        SELECT 1 FROM run_pages rp JOIN runs r USING(run_id) WHERE rp.page_id=pages.page_id
        AND r.status IN ('CLOSED','REPORTED'))""",
        [(bugs.get(p, 0.0), heals.get(p, 0.0), p) for p in page_ids],
    )
    scale_risk(conn)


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


_CONTRACTS = (
    "SELECT attrs ->> '$.openapi_rest', attrs ->> '$.response_required' FROM code_nodes"
    " WHERE kind = 'handler' AND attrs ->> '$.response_required' IS NOT NULL AND attrs ->> '$.openapi_rest' LIKE ?"
)


def _ticket_files(repos: list[tuple[str, str]], ticket_key: str) -> tuple[set[str] | None, tuple[str, ...]]:
    children = nested_roots({repo: Path(root) for repo, root in repos})
    files: set[str] = set()
    unavailable = []
    for repo, root in repos:
        try:
            paths = files_for_ticket(Path(root), ticket_key)
        except OSError:
            unavailable.append(repo)
            continue
        files.update(file_key(repo, path) for path in paths if not path.startswith(tuple(children[repo])))
    return (None if repos and len(unavailable) == len(repos) else files), tuple(unavailable)


class MapFacts:
    """engine.ports.CodeFacts over the code map and git; a file is '<repo_id>:<rel_path>'. Read-only: it opens no
    write, and the engine asks it before opening its own. Repo roots are the ones the last `map sync` recorded."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn
        self._touched: dict[str, tuple[set[str] | None, tuple[str, ...]]] = {}

        self._revision: str | None = None
        self._contracts: dict[str, dict[str, dict[str, list[str]]]] = {}

        contracts = self._contracts

        @lru_cache
        def match(method: str, path: str) -> str | None:
            return best_route(path, contracts[method])

        self._match = match

    def _repos(self) -> list[tuple[str, str]]:
        return self.conn.execute("SELECT repo_id, root FROM repos ORDER BY repo_id").fetchall()

    def history_loader(self, ticket_key: str) -> Callable[[], None]:
        """Read SQLite here. The returned job can run Git on a worker thread."""
        repos, touched = self._repos(), self._touched

        def load() -> None:
            if ticket_key not in touched:
                touched[ticket_key] = _ticket_files(repos, ticket_key)

        return load

    def touched_files(self, ticket_key: str) -> set[str] | None:
        if not ticket_key:
            return set()
        if ticket_key not in self._touched:
            self.history_loader(ticket_key)()
        found, missing = self._touched[ticket_key]
        return PartialHistory(found, missing) if missing else set(found or ())

    def sweep_required(self, ticket_key: str) -> bool | None:
        files = self.touched_files(ticket_key)
        if not files:
            return None
        repos = {
            key: (Path(root), role, sha)
            for key, root, role, sha in self.conn.execute("SELECT repo_id,root,role,head_sha FROM repos")
        }
        changed = [(repos[repo], path) for repo, _, path in (f.partition(":") for f in files)]
        if any(role == "backend" for (_, role, _), _ in changed):
            return True
        seeds = seeds_for_file_keys(self.conn, files)
        if seeds and any(
            n.kind in ("api_client", "operation", "handler") for n in walk_nodes(self.conn, seeds).values()
        ):
            return True
        if isinstance(files, PartialHistory) or not all(
            role == "frontend"
            and path.endswith((".css", ".scss", ".sass", ".less"))
            and regular(root, path)
            and not (root / path).is_symlink()
            for (root, role, _), path in changed
        ):
            return None
        for root, _, sha in repos.values():
            if not sha or git(root, "rev-parse", "HEAD", "--is-shallow-repository") != f"{sha}\nfalse\n":
                return None
            if git(root, "diff", "--quiet", "HEAD", "--", ".") != "":
                return None
        return False

    def contract(self, method: str, path: str, status: int = 200) -> Sequence[str]:
        """The top-level fields a 2xx reply of this REST call must carry, from its OpenAPI operation; none when no
        document describes the call."""
        row = self.conn.execute("SELECT value FROM meta WHERE key='map_revision'").fetchone()
        revision = row[0] if row else None
        if revision != self._revision:
            self._contracts.clear()
            self._match.cache_clear()
            self._revision = revision
        if method not in self._contracts:
            rows = self.conn.execute(_CONTRACTS, (f"{method} %",))
            self._contracts[method] = {str(key).split(" ", 1)[1]: msgspec.json.decode(fields) for key, fields in rows}
        by_status = self._contracts[method].get(self._match(method, path.lower()) or "")
        if not isinstance(by_status, dict):
            return []
        return list(by_status.get(str(status), by_status.get("2XX")) or []) if 200 <= status < 300 else []

    def impact_of_files(self, files: Collection[str]) -> Sequence[ImpactHit]:
        return impact(self.conn, seeds_for_file_keys(self.conn, files))

    def impact_of_pages(self, page_ids: Collection[int]) -> Sequence[ImpactHit]:
        return impact(self.conn, list(walk_nodes(self.conn, page_ids=page_ids)))

    def search_code(self, text: str, *, limit: int = 20) -> Sequence[ImpactHit]:
        """Pages reached from the `limit` best nodes the text names. A page scores the sum, over those nodes, of its
        impact score times the node's, so a page that many matching nodes reach ranks first."""
        found: dict[int, ImpactHit] = {}
        # Small page searches can otherwise spend their entire allowance on helpers without callers.
        for i, (node, weight) in enumerate(search_nodes(self.conn, text, limit=max(limit, 10)), 1):
            for h in impact(self.conn, [node]):
                old = found.get(h.page_id, msgspec.structs.replace(h, score=0.0))
                found[h.page_id] = ImpactHit(h.page_id, h.route, old.score + h.score * weight, min(h.depth, old.depth))
            if i >= limit and len(found) >= limit:
                break
        hits = [msgspec.structs.replace(h, score=round(h.score, 4)) for h in found.values()]
        return sorted(hits, key=lambda h: (-h.score, h.route))[:limit]

    def dark_features(self, page_id: int) -> dict[str, list[str]]:
        return dark_features(self.conn, page_id)

    def services(self, page_id: int) -> list[str]:
        return services(self.conn, page_id)

    def constraints(self, page_id: int) -> list[Constraint]:
        return constraints(self.conn, page_id, forms=False)

    def criterion_hint(self, page_id: int, text: str) -> str:
        """The validation rules in the code the page reaches for the one field `text` (an unsettled criterion)
        names, as 'field: rule value, ... (where)'; '' when no field or more than one fits. A field counts when
        its name, four letters or more, is in the text with spaces and case dropped. A hint for the report: it
        is matched by name alone, so it never decides a QA Status."""
        flat = re.sub(r"[^a-z0-9]", "", text.lower())
        fits = [c for c in constraints(self.conn, page_id) if len(c.field) > 3 and c.field.lower() in flat]
        if len({c.field.lower() for c in fits}) != 1:
            return ""
        rules = ", ".join(dict.fromkeys(f"{c.rule} {c.value}".strip() for c in fits))
        return f"{fits[0].field}: {rules} ({', '.join(dict.fromkeys(c.node for c in fits))})"

    def place(self, page_id: int, obs: BugObservation) -> tuple[set[str], str] | None:
        """With an endpoint or a top frame, only the files they connect the bug to (_endpoint_files, _frame_files),
        and which of them did; with neither, the component files the page is built from, a weak link (any bug on a
        page the ticket touched reads as its own). None when that finds nothing: the map cannot place the bug."""
        deps = dependencies(self.conn, page_id)
        by = {
            "its endpoint": _endpoint_files(self.conn, obs.endpoint, deps) if obs.endpoint else set(),
            "its stack frame": _frame_files(self.conn, obs.top_frame, deps) if obs.top_frame else set(),
        }
        if not (obs.endpoint or obs.top_frame):
            by = {"the page's components (weak)": {file_key(d[1], d[2]) for d in deps if d[3] == "component"}}
        return (files, " and ".join(k for k, v in by.items() if v)) if (files := set().union(*by.values())) else None
