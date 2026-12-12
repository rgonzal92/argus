"""`admin setup --discover`: what argus can read off the local source at no token cost, as one document for
`.argus/discovered.json` (config.toml wins over it, leaf key by leaf key).

Repos, when [[source_repos]] is empty: the folders in the workspace that hold source, or failing that the git repos
next to it, each with the role most of its files give (Playwright specs: tests; `.tsx`: frontend; `.cs`: backend).

[codemap.names], from the shape of the front-end code. A guard component takes `children` and a string prop,
returns something else early and its children (or `<Outlet/>`) last. A guard hook is the `use…` hook such a
component hands that prop to, or one whose single string parameter is looked up with `.includes` or `.has`. A flag
accessor is a variable bound to a `use…()` hook whose declared return type has three or more boolean members.

[deny] candidates, from the synced code map: purge, wipe, reset, billing, payment, charge, capture, refund and
webhook calls, a delete of a whole collection, and a delete of an account, tenant, organization or user. A plain
`DELETE /x/:id` is not one: a seed recipe's teardown needs it. They are proposals: nothing is denied, and no write
runs, before a human has read them and run `admin setup --deny-reviewed`.

Seed recipes, from the tests repo's API helpers (pwtest.harvest). They land in `seed.found`, apart from the human's
own recipes, and are used only after that same review (core.config.SeedConfig.found)."""

import difflib
import json
import os
import re
from collections.abc import Iterator, Mapping
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

import msgspec
from ast_grep_py import SgNode

from argus.codemap import pwtest, sync, typescript
from argus.core.config import CodemapNames, RepoConfig, WorkspaceConfig

ROLES = (  # on a tie the earlier role wins: a front end with as many unit specs as components is a front end
    ("frontend", lambda p: p.endswith(".tsx")),
    ("backend", lambda p: p.endswith(".cs")),
    ("tests", pwtest.is_spec),
)
_HOOK = re.compile(r"use[A-Z]\w*")
_CHILD = re.compile(r"\bchildren\b|<Outlet\b")
_STRING_PROP = re.compile(r"(\w+)\??\s*:\s*string\b")
_HOOK_CALL = re.compile(r"\b(use[A-Z]\w*)\(\s*(\w+)\s*\)")
_BOUND = re.compile(r"\bconst\s+(\w+)\s*=\s*(use[A-Z]\w*)\(\)")
_RISK = re.compile(r"(?i)purge|wipe|reset|billing|payment|charge|capture|refund|webhook")
_WHOLE = re.compile(r"(?i)^(?:delete|remove|drop)(?:all|account|tenant|organi[sz]ation|user)")
_OWNER = re.compile(r"(?i)/(?:accounts?|tenants?|organi[sz]ations?|users?)/:p$")
_MUTATIONS = "SELECT DISTINCT name FROM code_nodes WHERE kind = 'operation' AND attrs ->> '$.op_type' = 'mutation'"
_RECIPES = (
    "SELECT module ->> '$.pw_seed.recipes' FROM indexed_files"
    " WHERE module ->> '$.pw_seed.recipes' IS NOT NULL ORDER BY repo_id, rel_path"
)
_CALLS = (
    "SELECT attrs ->> '$.rest' FROM code_nodes WHERE kind = 'handler' AND attrs ->> '$.rest' IS NOT NULL"
    " UNION SELECT name FROM code_nodes WHERE kind = 'api_client'"
)


def repos(workspace: Path) -> list[dict[str, str]]:
    """The source folders of the workspace with their roles, or the git repos next to it when it holds none."""
    out: list[dict[str, str]] = []
    for base in (workspace, workspace.parent):
        for root in sorted(p for p in base.iterdir() if p.is_dir() and p != workspace and not p.name.startswith(".")):
            files = sync.walk(root) if base == workspace or (root / ".git").exists() else ()
            counts = {role: sum(map(test, files)) for role, test in ROLES}
            if root.name not in sync.SKIP_DIRS and any(counts.values()):
                role = max(counts, key=lambda r: counts[r])
                out.append({"id": root.name, "root": os.path.relpath(root, workspace), "role": role})
        if out:
            break
    return out


def _functions(root: SgNode) -> Iterator[tuple[str, SgNode]]:
    for fn in root.find_all(kind="function_declaration"):
        if (name := fn.field("name")) is not None:
            yield name.text(), fn
    for decl in root.find_all(kind="variable_declarator"):
        name, value = decl.field("name"), decl.field("value")
        if name is not None and value is not None and value.kind() == "arrow_function":
            yield name.text(), value


def _booleans(text: str, type_name: str) -> int:
    body = re.search(rf"\b(?:interface|type)\s+{re.escape(type_name)}\b[^{{]*\{{([^}}]*)\}}", text)
    return len(re.findall(r":\s*boolean\b", body[1])) if body else 0


def names(sources: Mapping[str, str]) -> dict[str, list[str]]:
    """[codemap.names] read off front-end files (rel path -> text); see the module docstring for each shape."""
    # shortcut: a callback's `return` counts as the component's own; read only top-level returns if that misfires.
    comps: set[str] = set()
    hooks: set[str] = set()
    flag_hooks: set[str] = set()
    for rel, text in sources.items():
        for name, fn in _functions(typescript.parse(text, rel)):
            params, body, ret = fn.field("parameters"), fn.field("body"), fn.field("return_type")
            if params is None or body is None:
                continue
            props = set(_STRING_PROP.findall(params.text()))
            returns = [r.text() for r in body.find_all(kind="return_statement")]
            if name[:1].isupper() and "children" in params.text() and props and len(returns) > 1:
                if _CHILD.search(returns[-1]) and not all(_CHILD.search(r) for r in returns[:-1]):
                    comps.add(name)
                    hooks |= {hook for hook, arg in _HOOK_CALL.findall(body.text()) if arg in props}
            elif _HOOK.fullmatch(name) and len(props) == 1 and params.text().count(":") == 1:
                if re.search(rf"\.(?:includes|has)\(\s*{next(iter(props))}\s*\)", body.text()):
                    hooks.add(name)
            elif _HOOK.fullmatch(name) and ret is not None and _booleans(text, ret.text().lstrip(": ")) >= 3:
                flag_hooks.add(name)
    bound = {var for text in sources.values() for var, hook in _BOUND.findall(text) if hook in flag_hooks}
    found = {"flag_accessors": bound, "guard_components": comps, "guard_hooks": hooks}
    return {k: sorted(v) for k, v in found.items() if v}


def deny(conn: Any) -> dict[str, Any]:
    """[deny] candidates from the synced code map (module docstring)."""
    operations = sorted(n for (n,) in conn.execute(_MUTATIONS) if _RISK.search(n) or _WHOLE.match(n))
    http = []
    for call in sorted(str(r[0]) for r in conn.execute(_CALLS)):
        method, _, path = call.partition(" ")
        whole = method == "DELETE" and (":p" not in path or _OWNER.search(path))
        if method != "GET" and (whole or _RISK.search(path)):
            http.append({"method": method, "path": path.replace(":p", "*")})
    return {k: v for k, v in (("graphql_operations", operations), ("http", http)) if v}


def learn(conn: Any, workspace: Path, mine: WorkspaceConfig) -> dict[str, Any]:
    """The document for discovered.json, given config.toml alone (`mine`); syncs the code map on the way."""
    doc: dict[str, Any] = {} if mine.source_repos else {"source_repos": repos(workspace)}
    found = mine.source_repos or tuple(msgspec.convert(r, RepoConfig) for r in doc["source_repos"])
    sources = {
        f"{r.id}/{rel}": (workspace / r.root / rel).read_text(encoding="utf-8", errors="replace")
        for r in found
        if r.role == "frontend"
        for rel in sync.walk((workspace / r.root).resolve())
        if rel.endswith((".ts", ".tsx"))
    }
    if named := names(sources):
        doc["codemap"] = {"names": named}
    given = msgspec.to_builtins(mine.codemap.names)
    sync.sync(
        conn, found, workspace, msgspec.convert({k: v or named.get(k, ()) for k, v in given.items()}, CodemapNames)
    )
    if denied := deny(conn):
        doc["deny"] = denied
    stops = [*denied.get("http", ()), *msgspec.to_builtins(mine.deny.http)]
    rows = conn.execute(_RECIPES).fetchall()
    recipes = {r["kind"]: r for (raw,) in rows for r in json.loads(raw) if not _stopped(r["teardown"], stops)}
    if recipes:
        doc["seed"] = {"found": [recipes[k] for k in sorted(recipes)]}
    return doc


def _stopped(call: Mapping[str, str], stops: list[dict[str, str]]) -> bool:
    """A recipe whose teardown the deny list would refuse can never clean up: it is left out."""
    return any(s["method"] in ("*", call["method"]) and fnmatchcase(call["url"], s["path"]) for s in stops)


def diff(old: str, doc: Mapping[str, Any]) -> tuple[str, str]:
    """(the new discovered.json text, its unified diff against the old text)."""
    new = json.dumps(doc, indent=2, sort_keys=True) + "\n"
    lines = difflib.unified_diff(old.splitlines(), new.splitlines(), "discovered.json", "discovered.json", lineterm="")
    return new, "\n".join(lines)
