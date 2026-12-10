"""`map explain`'s packet (docs/EXPLAIN_SKILL_SPEC.md): what the code map and the store know about a ticket, a page or
Section, or a code symbol, gathered in one pure read for the explain skill. No write, no browser, no Jira: the caller
passes the ticket's text and the Jira history in. Every list is capped here, and `dropped` counts what each cap left
out, so the view's `+N more` is true.

The target picks the mode: a ticket key is 'ticket' (A), a route ('/...', a route pattern, '<host route>#<section
path>') is 'page' (B), anything else is 'symbol' (C). A ticket is seeded from the files of the commits naming it, else
from the code its text names (dual FTS); a page from its route nodes (a Section's, its host's); a symbol from the
code nodes of exactly that name, else from the ones the dual FTS finds. The code chain is everything the seeds lead
to, and for a ticket or a symbol also everything that leads to them."""

import sqlite3
from collections.abc import Callable, Collection, Sequence

import msgspec

from argus.codemap import pwtest
from argus.codemap.impact import DARK_KINDS, MAX_DEPTH, ImpactHit, MapFacts, impact, search_nodes, seeds_for_files
from argus.core.enums import MacroOp
from argus.core.ids import TICKET_KEY_RE
from argus.core.models import Decision, Locator, MacroStep
from argus.store import bugs, decisions, navigation, pages, signals
from argus.store.signals import Signal

MAX_PAGES = 5
MAX_ROWS = 20  # every other list
MAX_PER_GROUP = 10  # code chain nodes of each group
MAX_TEXT = 2_000  # characters kept of the ticket's summary and of its description
FETCH = 500  # rows read from the store before the caps
SEARCH_NODES = 5  # code nodes taken from the dual FTS
GROUPS = ("component", "store", "operation/api", "handler/service", "validator")
GROUP_OF = {"component": 0, "store": 1, "operation": 2, "api_client": 2, "handler": 3, "service": 3, "validator": 4}
COUNTED = ("CONFIRMED", "FILED", "REGRESSED")  # bug statuses that are findings; the others are labeled by status
RULE_RANK = {"guard_branch": 0, "required": 2, "nullable": 2, "type": 2}  # what a tester needs first; others 1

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


class Node(msgspec.Struct, frozen=True):
    node_id: int
    kind: str
    name: str
    repo: str
    rel_path: str
    line: int
    depth: int = 0  # edges from the nearest seed or route node


class PageInfo(msgspec.Struct, frozen=True):
    page_id: int
    route: str
    host_route: str | None
    section_path: str | None
    frame_chain: str
    risk: float
    last_build: str | None


class Rule(msgspec.Struct, frozen=True):
    node: Node
    field: str
    rule: str
    value: str


class E2eTest(msgspec.Struct, frozen=True):
    title: str
    repo: str
    rel_path: str
    line: int


class BugInfo(msgspec.Struct, frozen=True):
    bug_id: str
    status: str
    severity: str
    title: str
    route: str


class ExplainPacket(msgspec.Struct, kw_only=True):
    mode: str  # 'ticket' | 'page' | 'symbol'
    target: str
    warnings: list[str] = []
    summary: str = ""  # the ticket's, when Jira gave it
    description: str = ""
    files: list[str] = []  # '<repo_id>:<rel_path>' changed by the commits naming the ticket
    pages: list[PageInfo] = []
    macro: str = ""  # the verified macro nav_steps come from
    nav_steps: list[str] = []
    locators: list[tuple[Locator, bool]] = []  # with a11y_regressed
    chain: list[Node] = []  # by group (GROUPS), then nearest first
    constraints: list[Rule] = []
    dark: list[Node] = []
    tests: list[E2eTest] = []
    bugs: list[BugInfo] = []  # CONFIRMED, FILED and REGRESSED first
    signals: list[Signal] = []  # ACTIVE, then IGNORED
    settled: list[Decision] = []
    open_questions: list[Decision] = []
    jira: list[tuple[str, str, str]] = []  # key, summary, status
    roots: dict[str, str] = {}  # repo_id -> its root folder, for every repo an anchor names
    dropped: dict[str, int] = {}  # list name ('chain:<group>' for the chain) -> rows its cap left out


def mode_of(conn: sqlite3.Connection, target: str) -> str:
    if TICKET_KEY_RE.fullmatch(target):
        return "ticket"
    return "page" if target.startswith("/") or pages.page_id(conn, target) is not None else "symbol"


def step_text(step: MacroStep) -> str:
    """A macro step as a person would do it."""
    t, v = step.target, step.value
    if step.op is MacroOp.GOTO:
        return f"Open {t}"
    if step.op is MacroOp.CLICK:
        return f"Click {t}"
    if step.op is MacroOp.FILL:
        return f'Type "{v}" into {t}'
    if step.op is MacroOp.SELECT:
        return f'Choose "{v}" in {t}'
    if step.op is MacroOp.PRESS:
        return f"Press {v}" + (f" in {t}" if t else "")
    return f"Wait for {t or v}"


def _json(values: Collection[object]) -> str:
    return msgspec.json.encode(list(values)).decode()


def _resolve(conn: sqlite3.Connection, target: str) -> int | None:
    """A route pattern exactly, else the page a path is on; a path's '#<section path>' names a Section of it."""
    if (found := pages.page_id(conn, target)) is not None:
        return found
    path, _, section = target.partition("#")
    host = pages.page_for_path(conn, path)
    if host is None or not section:
        return host
    return pages.page_id(conn, pages.section_route(pages.route(conn, host) or path, section)) or host


def _host(conn: sqlite3.Connection, page_id: int) -> int:
    """The page whose route nodes are the code of this one: a Section's host page, else the page itself."""
    sql = "SELECT h.page_id FROM pages p JOIN pages h ON h.route_pattern = p.host_route WHERE p.page_id = ?"
    row = conn.execute(sql, (page_id,)).fetchone()
    return int(row[0]) if row else page_id


def _walk(conn: sqlite3.Connection, seeds: Sequence[int], page_ids: Sequence[int] = (), *, up: bool) -> dict[int, Node]:
    """Code nodes the seeds and the pages' route nodes lead to (down), or that lead to the seeds (up)."""
    sql = _WALK.format(to="src" if up else "dst", frm="dst" if up else "src", depth=MAX_DEPTH)
    rows = conn.execute(sql, {"pages": _json(page_ids), "seeds": _json(seeds)})
    return {r[0]: Node(*r) for r in rows}


def _reached(conn: sqlite3.Connection, seeds: Sequence[int], page_ids: Sequence[int] = ()) -> dict[int, Node]:
    nodes = _walk(conn, seeds, page_ids, up=False)
    if not page_ids:
        for node_id, n in _walk(conn, seeds, up=True).items():
            if node_id not in nodes or n.depth < nodes[node_id].depth:
                nodes[node_id] = n
    return nodes


def _page_infos(conn: sqlite3.Connection, ids: Sequence[int]) -> list[PageInfo]:
    sql = (
        "SELECT page_id, route_pattern, host_route, section_path, frame_chain, risk, last_build FROM pages"
        " WHERE page_id IN (SELECT value FROM json_each(?))"
    )
    found = {r[0]: PageInfo(*r) for r in conn.execute(sql, (_json(ids),))}
    return [found[i] for i in ids if i in found]


def _scope(conn: sqlite3.Connection, ids: Sequence[int]) -> dict[int, str]:
    """The pages with the host of each Section and the Sections of each page: whose bugs, signals, locators and
    decisions concern the target. page_id -> route."""
    sql = (
        "SELECT r.page_id, r.route_pattern FROM pages p JOIN pages r ON r.page_id = p.page_id"
        " OR r.route_pattern = p.host_route OR r.host_route = p.route_pattern"
        " WHERE p.page_id IN (SELECT value FROM json_each(?)) ORDER BY r.page_id"
    )
    return {int(r[0]): str(r[1]) for r in conn.execute(sql, (_json(ids),))}


def _rules(conn: sqlite3.Connection, nodes: dict[int, Node]) -> list[Rule]:
    sql = (
        "SELECT node_id, field, rule, value FROM schema_constraints"
        " WHERE node_id IN (SELECT value FROM json_each(?)) ORDER BY node_id, field, rule, value"
    )
    rules = [Rule(nodes[r[0]], r[1], r[2], r[3]) for r in conn.execute(sql, (_json(nodes),))]
    return sorted(rules, key=lambda c: (RULE_RANK.get(c.rule, 1), c.node.depth, c.node.name, c.field, c.rule))


def _dark(conn: sqlite3.Connection, nodes: dict[int, Node]) -> list[Node]:
    """Dark features the walk reached, and the ones declared in the files of the components and routes it reached."""
    files = {(n.repo, n.rel_path) for n in nodes.values() if n.kind in ("component", "route")}
    sql = f"SELECT node_id, kind, name, repo_id, rel_path, coalesce(line, 0) FROM code_nodes WHERE kind IN {DARK_KINDS}"
    found = {r[0]: Node(*r) for r in conn.execute(sql) if (r[3], r[4]) in files}
    found |= {i: n for i, n in nodes.items() if n.kind in DARK_KINDS}
    return sorted(found.values(), key=lambda n: (n.kind, n.depth, n.name, n.repo, n.rel_path))


def _seeds(conn: sqlite3.Connection, mode: str, target: str, text: str, files: Sequence[str]) -> list[int]:
    if mode == "ticket":
        by_repo: dict[str, set[str]] = {}
        for key in files:
            repo, _, rel = key.partition(":")
            by_repo.setdefault(repo, set()).add(rel)
        found = [n for repo, rels in by_repo.items() for n in seeds_for_files(conn, repo, rels)]
        return found or [n for n, _ in search_nodes(conn, text, limit=SEARCH_NODES)]
    sql = "SELECT node_id FROM code_nodes WHERE name = ? AND kind != 'e2e_test' ORDER BY node_id"
    exact = [int(r[0]) for r in conn.execute(sql, (target,))]
    return exact or [n for n, _ in search_nodes(conn, target, limit=SEARCH_NODES)]


def _ticket_pages(conn: sqlite3.Connection, seeds: list[int], text: str) -> list[ImpactHit]:
    """The pages the ticket's code reaches, then the ones the code its text names reaches."""
    hits = impact(conn, seeds)
    seen = {h.page_id for h in hits}
    named = [n for n, _ in search_nodes(conn, text, limit=SEARCH_NODES)] if text else []
    return hits + [h for h in impact(conn, named) if h.page_id not in seen]


def build(
    conn: sqlite3.Connection,
    target: str,
    *,
    tenant: str | None = None,
    ticket: tuple[str, str] | None = None,
    history: Sequence[tuple[str, str, str]] = (),
    warnings: Sequence[str] = (),
    commits_for: Callable[[str], Collection[str]] | None = None,
) -> ExplainPacket:
    """The packet for `target` (module docstring). `ticket` is its (summary, description) when Jira gave it;
    `commits_for(key)` lists the files of the commits naming a key (default: git, through MapFacts)."""
    mode, notes, dropped = mode_of(conn, target), list(warnings), {}

    def cap[T](name: str, rows: Sequence[T], most: int = MAX_ROWS) -> list[T]:
        if len(rows) > most:
            dropped[name] = len(rows) - most
        return list(rows[:most])

    files = sorted((commits_for or MapFacts(conn).touched_files)(target)) if mode == "ticket" else []
    text = " ".join(ticket or ())
    if mode == "page":
        page = _resolve(conn, target)
        page_ids = [page] if page is not None else []
        nodes = _reached(conn, [], [_host(conn, page)]) if page is not None else {}
    else:
        seeds = _seeds(conn, mode, target, text, files)
        hits = _ticket_pages(conn, seeds, text) if mode == "ticket" else impact(conn, seeds)
        page_ids = [h.page_id for h in hits]
        nodes = _reached(conn, seeds)
    if not page_ids and not nodes:
        notes.append(f"nothing in the code map matches {target}; next: argus map sync")
    infos = _page_infos(conn, cap("pages", page_ids, MAX_PAGES))
    scope = _scope(conn, [p.page_id for p in infos])
    macro = next(filter(None, (navigation.macro_for_page(conn, p.page_id, verified_only=True) for p in infos)), None)
    locators = navigation.key_locators(conn, list(scope), limit=FETCH)
    chain: list[Node] = []
    ordered = sorted(
        (n for n in nodes.values() if n.kind in GROUP_OF),
        key=lambda n: (GROUP_OF[n.kind], n.depth, n.repo, n.rel_path, n.line, n.name),
    )
    for g, group in enumerate(GROUPS):
        chain += cap(f"chain:{group}", [n for n in ordered if GROUP_OF[n.kind] == g], MAX_PER_GROUP)
    operations = [i for i, n in nodes.items() if n.kind == "operation"]
    test_ids = [loc.test_id for loc, _ in locators if loc.test_id]
    tests = pwtest.e2e_tests_for(conn, page_ids=list(scope), operation_ids=operations, test_ids=test_ids)
    found = bugs.for_pages(conn, list(scope))
    found.sort(key=lambda b: b.status.value not in COUNTED)  # stable: most recently seen first within each
    asked = decisions.about(
        conn, page_ids=list(scope), ticket_key=target if mode == "ticket" else None, tenant=tenant, limit=FETCH
    )
    named = {n.repo for n in nodes.values()} | {t[1] for t in tests} | {f.partition(":")[0] for f in files}
    roots = {str(r[0]): str(r[1]) for r in conn.execute("SELECT repo_id, root FROM repos ORDER BY repo_id")}
    return ExplainPacket(
        mode=mode,
        target=target,
        warnings=notes,
        summary=ticket[0][:MAX_TEXT] if ticket else "",
        description=ticket[1][:MAX_TEXT] if ticket else "",
        files=cap("files", files),
        pages=infos,
        macro=macro.name if macro else "",
        nav_steps=cap("nav_steps", [step_text(s) for s in macro.steps] if macro else []),
        locators=cap("locators", locators),
        chain=chain,
        constraints=cap("constraints", _rules(conn, nodes)),
        dark=cap("dark", _dark(conn, nodes)),
        tests=cap("tests", [E2eTest(*t) for t in tests]),
        bugs=cap(
            "bugs", [BugInfo(b.bug_id, b.status.value, b.severity.value, b.title, scope[b.page_id]) for b in found]
        ),
        signals=cap("signals", signals.for_pages(conn, list(scope), limit=FETCH)),
        settled=cap("settled", [d for d in asked if d.answer is not None]),
        open_questions=cap("open_questions", [d for d in asked if d.answer is None]),
        jira=cap("jira", list(history), 5),
        roots={k: v for k, v in roots.items() if k in named},
        dropped=dropped,
    )
