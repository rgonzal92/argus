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
route pattern it fits (best_route), an operation to the operation node of that name. Any other literal of two or
more PascalCase words is a guessed operation ref, not listed in attrs, so a helper given a known operation's name
('DashboardStats') links as well. What resolves to
nothing is dropped, not recorded as unresolved. A title that is not a static string is a miss: no node, and a
nested test keeps the rest of its path.

A spec's import specs are recorded too. The repo's other TypeScript files (page objects, helpers) are read as any
TypeScript plus, by pom_refs, what their literals name; sync.resolve_all gives each test of a spec what the files the
spec imports name: their routes and operations as `covers` refs, their test ids as `pom_test_ids`, which
e2e_tests_for matches as it does `test_ids`.
"""

import re
import sqlite3
from collections.abc import Collection

import msgspec
from ast_grep_py import SgNode, SgRoot

from argus.codemap.facts import FileFacts
from argus.codemap.typescript import _args, _imports, _str
from argus.store.pages import best_route as best_route

SPEC_SUFFIXES = (".spec.ts", ".test.ts")
TEST_MODIFIERS = {"only", "skip", "fixme", "fail", "slow"}
SUITE_MODIFIERS = {"only", "skip", "fixme", "serial", "parallel"}
FUNCTIONS = {"arrow_function", "function_expression", "function"}
SEPARATOR = " › "  # how Playwright's reporters join a title path
_TEST_ID = re.compile(r"""data-testid\s*=\s*["']?([^"'\]\s]+)""")
_OPERATION = re.compile(r"\b(?:query|mutation|subscription)\s+([A-Za-z_]\w*)")
_CANDIDATE = re.compile(r"[A-Z][a-z][^\WA-Z]*[A-Z]\w*")
_ROUTE = re.compile(r"/(?!/)\S*")

Key = tuple[int, int]  # a node's span in the source: the same node however it was reached
Ref = tuple[str, str, str]  # ('route' | 'test_id' | 'operation', value, '?' for a guessed operation, else '')


def is_spec(rel_path: str) -> bool:
    return rel_path.endswith(SPEC_SUFFIXES)


def _key(node: SgNode) -> Key:
    return node.range().start.index, node.range().end.index


def _role(call: SgNode) -> str | None:
    """'suite' or 'test' for a Playwright block call; None for hooks, steps, annotations and anything else."""
    fn, args = call.field("function"), _args(call)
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
    arg = _args(call)[0]
    if arg.kind() == "template_string" and arg.find(kind="template_substitution") is not None:
        return None
    return _str(arg)


def _refs(literal: SgNode) -> list[Ref]:
    """What one string or template literal names."""
    value = _str(literal) or ""
    parent = literal.parent()
    out: list[Ref] = []
    if _ROUTE.fullmatch(value):
        out.append(("route", re.split(r"[?#]", value)[0] or "/", ""))
    call = parent.parent() if parent is not None and parent.kind() == "arguments" else None
    fn = call.field("function") if call is not None else None
    if fn is not None and fn.text().endswith("getByTestId"):
        out.append(("test_id", value, ""))
    out += [("test_id", m, "") for m in _TEST_ID.findall(value)]
    out += [("operation", m, "") for m in _OPERATION.findall(value)]
    if parent is not None and parent.kind() in ("binary_expression", "pair") and "operationName" in parent.text():
        out.append(("operation", value, ""))
    elif _CANDIDATE.fullmatch(value):
        out.append(("operation", value, "?"))
    return out


def pom_refs(text: str) -> dict[str, list[str]]:
    """What the literals of a tests repo's other TypeScript (page objects, helpers) name: 'routes', 'test_ids' and
    'operations' (guessed ones too, as their refs are soft), for the specs that import it (sync.resolve_all)."""
    root = SgRoot(text, "typescript").root()
    refs = {r for lit in [*root.find_all(kind="string"), *root.find_all(kind="template_string")] for r in _refs(lit)}
    found = {k: sorted({v for kind, v, _ in refs if kind == k}) for k in ("route", "test_id", "operation")}
    return {f"{k}s": values for k, values in found.items() if values}


def extract(text: str, rel_path: str) -> FileFacts:
    """The suites and tests of one spec file, with what each names (module docstring), and its import specs."""
    facts = FileFacts(nodes=[], unresolved=[])
    root = SgRoot(text, "typescript").root()
    _imports(root, facts)
    blocks: dict[Key, tuple[SgNode, str, str | None]] = {}
    for call in root.find_all(kind="call_expression"):
        if role := _role(call):
            blocks[_key(call)] = (call, role, _title(call))
            facts.tally("pw-test", blocks[_key(call)][2] is not None)
    titles = {_key(_args(call)[0]) for call, _, _ in blocks.values()}

    def around(node: SgNode) -> list[Key]:
        """The blocks enclosing a node, nearest first."""
        return [_key(a) for a in node.ancestors() if a.kind() == "call_expression" and _key(a) in blocks]

    found: list[tuple[list[Key], Ref]] = []  # what each literal names, with the blocks around it
    for literal in [*root.find_all(kind="string"), *root.find_all(kind="template_string")]:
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
