"""The pw-test rule (spec 9.2): Playwright suites and tests in the `.spec.ts` and `.test.ts` files of a repo whose
role is 'tests'.

Each `test.describe(…)` (a suite) and each `test(…)` or `it(…)`, with or without `.only`, `.skip`, `.fixme`,
`.fail` or `.slow`, whose last argument is a function, becomes an `e2e_test` node named by its title path,
'suite › inner suite › test'. A suite's attrs carry "suite": true. Every node keeps, in its attrs, what the code
it runs names: routes (string literals that start with '/', query and fragment dropped, a template's
substitutions as ':p'), test ids (`getByTestId('x')`, `[data-testid="x"]`) and GraphQL operations (a literal
compared with or assigned to `operationName`, or `query X`, `mutation X`, `subscription X` in a literal). A test
runs its own callback plus the hooks and other code of its suites and of the file; a suite, all of it.

Each route and operation is also a soft `covers` ref, resolved by sync.resolve_all: a route to the most specific
route pattern it fits (store.pages.best_route), an operation to the operation node of that name. Any other literal of
two or more PascalCase words is a guessed operation ref, not listed in attrs, so a helper given a known operation's
name ('DashboardStats') links as well. What resolves to nothing is dropped, not recorded as unresolved. A title that
is not a static string is a miss: no node, and a nested test keeps the rest of its path.

A spec's import specs are recorded too. The repo's other TypeScript files (page objects, helpers) are parsed once and
handed to pom_refs; inherit_page_objects walks up to 3 import hops per spec, persists changed `$.pom_test_ids` on
its `e2e_test` nodes, and returns their inherited `covers` refs so e2e_tests_for matches both direct and inherited ids.
"""

import contextlib
import re
import sqlite3
from collections.abc import Callable, Collection, Mapping, Sequence
from functools import cache
from typing import Any

import msgspec
from ast_grep_py import SgNode

from argus.codemap import typescript
from argus.codemap.facts import FileFacts
from argus.codemap.sources import SPEC_SUFFIXES
from argus.core.enums import MacroOp
from argus.core.models import FRAME_SEP, Locator, MacroStep, NavMacro
from argus.store import navigation, route_values
from argus.store.navigation import SPEC_MACRO
from argus.store.pages import page_for_path

TEST_MODIFIERS = {"only", "skip", "fixme", "fail", "slow"}
SUITE_MODIFIERS = {"only", "skip", "fixme", "serial", "parallel"}
FUNCTIONS = {"arrow_function", "function_expression", "function"}
SEPARATOR = " › "  # how Playwright's reporters join a title path
_TEST_ID = re.compile(r"""data-testid\s*=\s*["']?([^"'\]\s]+)""")
_OPERATION = re.compile(r"\b(?:query|mutation|subscription)\s+([A-Za-z_]\w*)")
_CANDIDATE = re.compile(r"[A-Z][a-z][^\WA-Z]*[A-Z]\w*")
_ROUTE = re.compile(r"/(?!/)\S*")
_Q = r"""(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")"""
_FRAME = re.compile(rf"(?:locator\({_Q}\)\.contentFrame\(\)|frameLocator\({_Q}\))\.")
_BY_TEST_ID = re.compile(rf"getByTestId\({_Q}\)")
_BY_ROLE = re.compile(rf"getByRole\({_Q}(?:\s*,\s*\{{[^}}]*?\bname\s*:\s*{_Q}[^}}]*\}})?\)")
_BY_TEXT = re.compile(rf"getByText\({_Q}\)")
_CSS = re.compile(rf"locator\({_Q}\)")
_ALIAS = re.compile(r"(?:\b(?:const|let)\s+|\bthis\.)(\w+)\s*=\s*([^;\n]+)")
_CONST = re.compile(rf"\bconst\s+(\w+)\s*=\s*{_Q}")
LOCATES = {"getByTestId", "getByRole", "getByText", "locator"}
ACTS = {"click", "dblclick", "fill", "type", "press", "check", "uncheck", "selectOption", "setInputFiles"}
NAV_ROLES = {"link", "tab", "menuitem"}  # a click on one of these only moves: a macro may hold it
NARROWS = LOCATES | {"nth", "first", "last", "filter", "contentFrame", "frameLocator"}  # the anchor alone is not it
_DATA = re.compile(r"\bdata\s*:\s*(\{.*\})\s*,?\s*\}$", re.S)
_ID = re.compile(r"\.json\(\)\)\.([\w.]+)|\{\s*(\w+)\s*\}\s*=\s*await\s+\w+\.json\(\)")
_HARVESTED = "SELECT rel_path, module ->> '$.pw_seed' FROM indexed_files WHERE module ->> '$.pw_seed' IS NOT NULL"

Key = tuple[int, int]  # a node's span in the source: the same node however it was reached
Ref = tuple[str, str, str]  # ('route' | 'test_id' | 'operation', value, '?' for a guessed operation, else '')


def is_spec(rel_path: str) -> bool:
    return rel_path.endswith(SPEC_SUFFIXES)


def _q(m: re.Match[str], first: int) -> str:
    return m.group(first) if m.group(first) is not None else m.group(first + 1)


def parse_locator(expr: str) -> dict[str, str] | None:
    """Anchors from one Playwright locator expression (its leading `page.` already gone), or None when it is not a
    shape argus keeps: a test id, a role with or without a name, a text, or a CSS selector, behind any frames."""
    frames: list[str] = []
    rest = expr.strip()
    while m := _FRAME.match(rest):
        frames.append(_q(m, 1) if m.group(1) is not None or m.group(2) is not None else _q(m, 3))
        rest = rest[m.end() :]
    out = {"frame_chain": FRAME_SEP.join(frames)}
    if m := _BY_TEST_ID.fullmatch(rest):
        out["test_id"] = _q(m, 1)
    elif m := _BY_ROLE.fullmatch(rest):
        out["aria_role"] = _q(m, 1)
        if m.group(3) is not None or m.group(4) is not None:
            out["aria_name"] = _q(m, 3)
    elif m := _BY_TEXT.fullmatch(rest):
        out["stable_selector"] = f"text={_q(m, 1)}"
    elif m := _CSS.fullmatch(rest):
        out["stable_selector"] = _q(m, 1)
    else:
        return None
    return out


def _method(call: SgNode | None) -> str:
    fn = call.field("function") if call is not None and call.kind() == "call_expression" else None
    prop = fn.field("property") if fn is not None and fn.kind() == "member_expression" else None
    return prop.text() if prop is not None else ""


def harvest(root: SgNode, text: str) -> dict[str, list[Any]]:
    """What a tests-repo file gives a workspace that has never opened the app: the routes its `goto` calls open
    ('opens', a template's substitutions as ':p'), those paths with their constants filled in ('paths'), and the
    anchors of its locators ('locators'), each behind the frames its receiver was built from (`this.frame`, a
    `const frame = …`). A locator narrowed further (`.nth(1)`, `.filter(…)`), one with a variable part, a
    `getByLabel` and a `getByRole` with no name are left out: none is an anchor argus could resolve alone.
    'macros' holds each `goto` of a constant path followed by exactly one click on a named link, tab or menu item
    and then `toHaveURL('<path>')`: navigation only, never a fill or a button. Any other action in between drops it.
    'recipes' holds a seed recipe for each `request.post('/x', { data: {literal} })` the file pairs with a
    `request.delete(`/x/${id}`)` and whose reply it reads the id from: complete, or not there at all."""
    consts = {m[1]: _q(m, 2) for m in _CONST.finditer(text)}
    alias = dict(_ALIAS.findall(text))
    out: dict[str, list[Any]] = {"opens": [], "paths": [], "locators": [], "recipes": [], "macros": []}
    posts: dict[str, Any] = {}
    deletes, id_path = set(), _ID.search(text)
    chain: dict[str, Any] | None = None  # since the last goto: its path, and the one navigation click
    for call in root.find_all(kind="call_expression"):  # in source order: an action before the locator it acts on
        method, args, up = _method(call), typescript.call_args(call), call.parent()
        if method == "goto" and args and (route := typescript.string_literal(args[0])) and route.startswith("/"):
            path = re.sub(r"\$\{(\w+)\}", lambda m: consts.get(m[1], m[0]), args[0].text()[1:-1])
            out["opens"].append(re.split(r"[?#]", route)[0])
            out["paths"] += [path] * ("${" not in path)
            chain = {"from": path, "click": None} if "${" not in path else None
        if method in ACTS and chain is not None:
            fn = call.field("function")
            recv = fn.field("object") if fn is not None else None
            found = _anchor(recv, alias) if recv is not None and _method(recv) in LOCATES else None
            nav = method == "click" and chain["click"] is None and found and found.get("aria_role") in NAV_ROLES
            chain = {**chain, "click": found} if nav and "aria_name" in (found or {}) else None
        to = typescript.string_literal(args[0]) if method == "toHaveURL" and args else None
        if to and to.startswith("/") and chain is not None and chain["click"]:
            out["macros"].append({**chain, "to": to})
            chain = None
        url = typescript.string_literal(args[0]) if args and method in ("post", "delete") else None
        if url and url.startswith("/") and method == "delete" and url.endswith("/:p"):
            deletes.add(url[:-3])
        elif (
            url and url.startswith("/") and ":p" not in url and len(args) > 1 and (data := _DATA.search(args[1].text()))
        ):
            with contextlib.suppress(ValueError):  # a body with a variable in it is no JSON: no recipe
                posts[url] = msgspec.json.decode(re.sub(r"(\w+)\s*:", r'"\1":', data[1]).replace("'", '"'))
        if method not in LOCATES or (up is not None and _method(up.parent()) in NARROWS):
            continue
        found = _anchor(call, alias)
        if found and (found.get("aria_role") is None or "aria_name" in found) and found not in out["locators"]:
            out["locators"].append(found)
    for url in sorted(posts.keys() & deletes) if id_path else ():
        create, teardown = (
            {"method": "POST", "url": url, "body": posts[url]},
            {"method": "DELETE", "url": url + "/{id}"},
        )
        kind, where = url.rsplit("/", 1)[-1].removesuffix("s"), id_path.expand(r"\1\2") if id_path else ""
        out["recipes"].append({"kind": kind, "create": create, "id_path": where, "teardown": teardown})
    return {k: v for k, v in out.items() if v}


def _anchor(call: SgNode, alias: Mapping[str, str]) -> dict[str, str] | None:
    """The anchors of a locator call, its receiver followed back to `page` through the names bound to frames."""
    expr = call.text().removeprefix("this.")
    for _ in range(4):  # a receiver is page, or a name bound to a frame built from page
        head, _, rest = expr.partition(".")
        bound = alias.get(head, "").strip().removeprefix("this.")
        expr = rest if head == "page" else f"{bound}.{rest}" if bound else expr
    return parse_locator(expr)


def _intent(anchors: Mapping[str, str]) -> str:
    return " ".join(v for k, v in anchors.items() if k != "frame_chain")


def seed(conn: sqlite3.Connection) -> None:
    """Give the store what the harvested files know: a route value per concrete path (source 'spec', the lowest
    but one), and, for a file that opens exactly one page, its locators as unconfirmed rows that never replace
    a row argus confirmed. The caller holds the write."""
    for rel, raw in conn.execute(_HARVESTED).fetchall():
        got = msgspec.json.decode(raw)
        route_values.learn(conn, got.get("paths", ()), "spec", detail=rel)
        for m in got.get("macros", ()):  # unverified until a pre-pass replays it; never over a macro argus has
            start, end = page_for_path(conn, m["from"]), page_for_path(conn, m["to"])
            if start is None or end is None or start == end or navigation.macro_for_page(conn, end) is not None:
                continue
            navigation.seed_locator(conn, Locator(page_id=start, intent=_intent(m["click"]), **m["click"]))
            steps = (
                MacroStep(op=MacroOp.GOTO, target=m["from"]),
                MacroStep(op=MacroOp.CLICK, target=_intent(m["click"])),
            )
            navigation.save_macro(conn, NavMacro(name=f"{SPEC_MACRO}{m['to']}", target_page_id=end, steps=steps))
        opened = {page_for_path(conn, route) for route in got.get("opens", ())}
        page_id = next(iter(opened)) if len(opened) == 1 else None
        if page_id is None:
            continue
        for anchors in got.get("locators", ()):
            navigation.seed_locator(conn, Locator(page_id=page_id, intent=_intent(anchors), **anchors))


def _key(node: SgNode) -> Key:
    return node.range().start.index, node.range().end.index


def _role(call: SgNode) -> str | None:
    """'suite' or 'test' for a Playwright block call; None for hooks, steps, annotations and anything else."""
    fn, args = call.field("function"), typescript.call_args(call)
    if fn is None or not args or args[-1].kind() not in FUNCTIONS:
        return None
    head, *mods = fn.text().split(".")
    if head == "test" and mods[:1] == ["describe"] and set(mods[1:]) <= SUITE_MODIFIERS:
        return "suite"
    if head == "describe" and set(mods) <= SUITE_MODIFIERS:
        return "suite"
    return "test" if head in ("test", "it") and set(mods) <= TEST_MODIFIERS else None


def _title(call: SgNode) -> str | None:
    """The static title, or None for one built at run time."""
    arg = typescript.call_args(call)[0]
    if arg.kind() == "template_string" and arg.find(kind="template_substitution") is not None:
        return None
    return typescript.string_literal(arg)


def _refs(literal: SgNode) -> list[Ref]:
    """What one string or template literal names."""
    value = typescript.string_literal(literal) or ""
    parent = literal.parent()
    out: list[Ref] = []
    if _ROUTE.fullmatch(value):
        out.append(("route", re.split(r"[?#]", value)[0] or "/", ""))
    call = parent.parent() if parent is not None and parent.kind() == "arguments" else None
    fn = typescript.callee(call) if call is not None else None
    if fn is not None and fn.text().endswith("getByTestId"):
        out.append(("test_id", value, ""))
    out += [("test_id", m, "") for m in _TEST_ID.findall(value)]
    out += [("operation", m, "") for m in _OPERATION.findall(value)]
    if parent is not None and parent.kind() in ("binary_expression", "pair") and "operationName" in parent.text():
        out.append(("operation", value, ""))
    elif _CANDIDATE.fullmatch(value):
        out.append(("operation", value, "?"))
    return out


def pom_refs(root: SgNode) -> dict[str, list[str]]:
    """What the literals of an already-parsed tests-repo file (page object, helper) name: 'routes', 'test_ids' and
    'operations' (guessed ones too, as their refs are soft), for the specs that import it (inherit_page_objects)."""
    refs = {r for lit in [*root.find_all(kind="string"), *root.find_all(kind="template_string")] for r in _refs(lit)}
    found = {k: sorted({v for kind, v, _ in refs if kind == k}) for k in ("route", "test_id", "operation")}
    return {f"{k}s": values for k, values in found.items() if values}


def extract(text: str, rel_path: str, *, root: SgNode | None = None) -> FileFacts:
    """The suites and tests of one spec file, with what each names (module docstring), and its import specs."""
    facts = FileFacts(nodes=[], unresolved=[])
    tree = root if root is not None else typescript.parse(text, rel_path)
    typescript.read_imports(tree, facts)
    blocks: dict[Key, tuple[SgNode, str, str | None]] = {}
    for call in tree.find_all(kind="call_expression"):
        if role := _role(call):
            blocks[_key(call)] = (call, role, _title(call))
            facts.tally("pw-test", blocks[_key(call)][2] is not None)
    titles = {_key(typescript.call_args(call)[0]) for call, _, _ in blocks.values()}

    def around(node: SgNode) -> list[Key]:
        """The blocks enclosing a node, nearest first."""
        return [_key(a) for a in node.ancestors() if a.kind() == "call_expression" and _key(a) in blocks]

    found: list[tuple[list[Key], Ref]] = []  # what each literal names, with the blocks around it
    for literal in [*tree.find_all(kind="string"), *tree.find_all(kind="template_string")]:
        if _key(literal) not in titles:
            found += [(around(literal), ref) for ref in _refs(literal)]
    for k, (call, role, title) in blocks.items():
        if title is None:
            continue
        outer = around(call)
        path = [blocks[o][2] for o in reversed(outer)] + [title]
        # a literal inside this block, or in the code of an enclosing block or the file outside any nested block
        refs = {r for inside, r in found if k in inside or not inside or inside[0] in outer}
        operations = sorted({v for kind, v, _ in refs if kind == "operation"})
        attrs = {
            "routes": sorted({v for kind, v, _ in refs if kind == "route"}),
            "test_ids": sorted({v for kind, v, _ in refs if kind == "test_id"}),
            "operations": sorted({v for kind, v, guess in refs if kind == "operation" and not guess}),
        }
        node = facts.node("e2e_test", SEPARATOR.join(t for t in path if t is not None), call.range().start.line + 1)
        node.attrs.update(attrs, **({"suite": True} if role == "suite" else {}))
        node.refs += [("covers", f"?url:{v}", "") for v in attrs["routes"]]
        node.refs += [("covers", f"?op:{v}", "") for v in operations]
    return facts


def inherit_page_objects(
    conn: sqlite3.Connection,
    e2e_nodes: Sequence[tuple[int, str, str, dict[str, Any]]],
    modules: Mapping[tuple[str, str], Mapping[str, Any]],
    resolve: Callable[[str, str, str], str | None],
) -> dict[int, list[tuple[str, str, str]]]:
    """Walk up to 3 import hops from each spec file, update changed `$.pom_test_ids` on its `e2e_test` nodes,
    and return each node's inherited `covers` refs (routes and operations) for edge resolution."""

    # shortcut: page objects count per spec file, not per test block, so a shared one makes every test of the
    # spec cover its routes (more tests, never fewer); read the imports per test block if that selects too many.
    @cache
    def walk(repo_id: str, rel: str) -> dict[str, list[str]]:
        out: dict[str, set[str]] = {}
        seen, frontier = {rel}, {rel}
        for _ in range(3):
            specs = [(f, s) for f in frontier for s in modules.get((repo_id, f), {}).get("imports", ())]
            frontier = {p for f, s in specs if (p := resolve(repo_id, f, s))} - seen
            seen |= frontier
            for key, values in (
                kv for f in frontier for kv in modules.get((repo_id, f), {}).get("pw_refs", {}).items()
            ):
                out.setdefault(key, set()).update(values)
        return {k: sorted(v) for k, v in out.items()}

    poms = [(nid, walk(repo_id, rel), attrs) for nid, repo_id, rel, attrs in e2e_nodes]
    conn.executemany(
        "UPDATE code_nodes SET attrs = json_set(attrs, '$.pom_test_ids', json(?)) WHERE node_id = ?",
        [
            (msgspec.json.encode(p.get("test_ids", [])).decode(), nid)
            for nid, p, a in poms
            if p.get("test_ids", []) != a.get("pom_test_ids", [])
        ],
    )
    return {
        nid: [("covers", f"?url:{v}", "") for v in p.get("routes", ())]
        + [("covers", f"?op:{v}", "") for v in p.get("operations", ())]
        for nid, p, _ in poms
    }


_TESTS_FOR = """
WITH routes(node_id) AS (
  SELECT pn.node_id FROM pages p JOIN pages host ON host.route_pattern = coalesce(p.host_route, p.route_pattern)
    JOIN page_nodes pn ON pn.page_id = host.page_id
   WHERE p.page_id IN (SELECT value FROM json_each(:pages))
)
SELECT t.name, t.repo_id, t.rel_path, coalesce(t.line, 0) FROM code_nodes t
 WHERE t.kind = 'e2e_test' AND json_extract(t.attrs, '$.suite') IS NULL AND (
   EXISTS (SELECT 1 FROM code_edges e WHERE e.src = t.node_id AND e.kind = 'covers'
            AND (e.dst IN routes OR e.dst IN (SELECT value FROM json_each(:operations))))
   OR EXISTS (SELECT 1 FROM json_each(t.attrs, '$.test_ids') j WHERE j.value IN (SELECT value FROM json_each(:ids)))
   OR EXISTS (SELECT 1 FROM json_each(t.attrs, '$.pom_test_ids') j
               WHERE j.value IN (SELECT value FROM json_each(:ids))))
 ORDER BY t.repo_id, t.rel_path, t.line, t.name
"""


def e2e_tests_for(
    conn: sqlite3.Connection,
    *,
    page_ids: Collection[int] = (),
    operation_ids: Collection[int] = (),
    test_ids: Collection[str] = (),
) -> list[tuple[str, str, str, int]]:
    """(title path, repo_id, rel_path, line) of the e2e tests linked to any of the pages (by a 'covers' edge to one
    of their route nodes; a Section, to its host route's), to any of the operation nodes, or naming any of the test
    ids (match them against locator_cache.test_id). Suites are left out, since every test's title carries them.
    Read-only; ordered by repo, file and line."""
    enc = msgspec.json.encode
    args = {"pages": enc(list(page_ids)), "operations": enc(list(operation_ids)), "ids": enc(list(test_ids))}
    rows = conn.execute(_TESTS_FOR, {k: v.decode() for k, v in args.items()})
    return [(str(r[0]), str(r[1]), str(r[2]), int(r[3])) for r in rows]
