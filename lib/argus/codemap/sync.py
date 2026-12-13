"""Code map sync, status and Mapper resolution (spec section 9.4).

Only files whose BLAKE3 hash changed are parsed. With a recorded commit, the candidates are what
`git diff` and the untracked list report, the paths that were dirty at the previous sync and indexed
paths now gone; without one, every file git lists is checked (the whole tree outside git). Imports are
resolved afterwards against the files indexed then, so when an import target appears, moves or goes
away, or tsconfig paths change, no importer needs a re-parse; each sync also retries the imports that found no
file, so git-ignored codegen output that appears is linked without `--full`. A full sync parses every file again,
and so does a change of what the rules read a repo with: its role, `[codemap.names]` or RULES_VERSION (meta
`rules:<repo>`). JSON files are indexed only when named like an OpenAPI document (openapi.is_openapi).

Resolving: a REST call is served by the controller action with its key (any of the action's routes), else by the
one whose route has `v{version}` where the call has `v1`, else, the same two ways, by an OpenAPI operation. In a
tests repo, the other TypeScript files (page objects, helpers) are read as usual plus the routes, test ids and
operations their literals name (pw_refs); each e2e test inherits those of the files its spec imports, up to 3
imports deep: `covers` refs to the routes and operations, and the test ids as `pom_test_ids` in its attrs,
recomputed at every resolve, so an edited page object needs no re-parse of its specs.

Rule counts (spec 9.2, for `admin clean-diag`): each file's extraction counts, per rule, matches (each fact the
rule records: a node, a ref, a constraint, an import spec) and misses (its syntactic trigger is there but a part it
needs is not static, so it records nothing or a nameless fact). A target that does not resolve across files is not
a miss: it is an unresolved edge. Misses, by rule: route-jsx and route-object, a non-literal `path` or an element
naming nothing imported or declared; route-lazy, a non-literal `import()` inside `lazy(...)`; route-nesting, a
child of a route whose `path` is not literal;
component-use, a capitalized tag neither imported nor declared; import, a non-literal `import()`; store-mobx, a
makeObservable call outside a class declaration; store-read and flag-read, a computed member (`store[key]`);
gql-document, an anonymous operation or a `gql` call without a template; gql-hook, a hook whose document is not
an identifier; rest-call, `fetch()` without a literal path from '/'; query-param and storage-key, a non-literal
key; guard, a configured guard without a literal permission; cs-controller, a public action without an HTTP verb
attribute; cs-rest-client, an HTTP call with a non-literal path or verb; cs-mediator, a `Send(` not followed (no
`new X(...)`, or outside a controller or resolver) in a file that names MediatR, IMediator, Mediator or ISender,
elsewhere only a `*mediator*.Send(` (another Send, as HttpClient's, is no trigger); cs-fluent, a rule outside the
catalog or a RuleFor or RuleForEach lambda that is not a member (modifiers such as WithMessage or When are neither);
pw-test, a test or suite title that is not a static string. component-def, overlay, ts-type, guard-branch, cs-resolver,
gql-input and schema-openapi never miss; the three other inactive rules never run. Counts are kept per file in
indexed_files.module and summed into meta `rule_counts:<repo>` at each sync that changes the map; rule_counts()
adds the repos up.
"""

import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from functools import cache
from multiprocessing import get_context
from pathlib import Path
from typing import Any

import msgspec

from argus.codemap import csharp, graphql, openapi, pwtest, typescript
from argus.codemap.facts import FileFacts, file_key, route_join, ver_wildcard
from argus.codemap.impact import recompute_risk
from argus.codemap.modules import Modules, mapper_graph, pair_targets
from argus.codemap.sources import SKIP_DIRS, files_in, git, listed, nested_roots, ownership_notes, regular
from argus.core.allowlists import RULE_NAMES
from argus.core.config import CodemapNames, RepoConfig
from argus.core.fingerprint import content_hash
from argus.core.models import mount_prefix
from argus.store import pages
from argus.store.db import now_ms, write
from argus.store.pages import best_route, ensure_page

LANGS = {
    ".ts": "ts",
    ".tsx": "tsx",
    ".js": "js",
    ".jsx": "jsx",
    ".cs": "csharp",
    ".graphql": "graphql",
    ".gql": "graphql",
    ".json": "json",  # an OpenAPI document only (openapi.is_openapi)
}
POOL_THRESHOLD = 64
RULES_VERSION = 10  # bump when an extractor reads the same source differently: every repo is parsed again
_encode = msgspec.json.Encoder().encode
_WORDS = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


class SyncReport(msgspec.Struct, frozen=True):
    parsed: int
    removed: int
    nodes: int
    edges: int
    unresolved: int
    elapsed_ms: float
    excluded: int = 0


class _Task(msgspec.Struct, frozen=True):
    repo_id: str
    rel: str
    path: str
    ts: typescript.TsContext
    tests: bool = False  # the repo's role is 'tests': its spec files are read by the pw-test rule


def _parse(task: _Task) -> tuple[str, str, str, str, FileFacts] | None:
    """None when the file cannot be read now (deleted or locked since the walk): it is left out as gone."""
    try:
        data = Path(task.path).read_bytes()
    except OSError:
        return None
    text = data.decode("utf-8", errors="replace")
    lang = LANGS[os.path.splitext(task.rel)[1]]
    if lang == "csharp":
        facts = csharp.extract(text, task.rel, file_key(task.repo_id, task.rel))
    elif lang == "graphql":
        facts = _graphql_facts(text)
    elif lang == "json":
        facts = openapi.extract(text)
    else:
        root = typescript.parse(text, task.rel) if task.tests else None
        if root is not None and pwtest.is_spec(task.rel):
            facts = pwtest.extract(text, task.rel, root=root)
        else:
            facts = typescript.extract(text, task.rel, task.ts, root=root)
            facts.pw_refs = pwtest.pom_refs(root) if root is not None else {}  # a page object, for specs importing it
        facts.pw_seed = pwtest.harvest(root, text) if root is not None else {}
    return task.repo_id, task.rel, content_hash(data), lang, facts


def _graphql_facts(text: str) -> FileFacts:
    facts = FileFacts(nodes=[], unresolved=[])
    doc = graphql.parse(text)
    for op in doc.operations:
        typescript.add_operation(facts, op)
    for inp in doc.inputs:
        v = facts.node("validator", inp.name, inp.line)
        facts.tally("gql-input")
        for field, typ in inp.fields.items():
            if typ.endswith("!"):
                v.constraints.append((field, "required", ""))
            if typ.strip("[]!") in doc.enums:
                v.constraints.append((field, "enum", "|".join(doc.enums[typ.strip("[]!")])))
    return facts


def _wanted(rel: str) -> bool:
    """An indexed language (JSON: an OpenAPI document), outside dependency and build output folders at any depth."""
    ext = os.path.splitext(rel)[1]
    return ext in LANGS and (ext != ".json" or openapi.is_openapi(rel)) and SKIP_DIRS.isdisjoint(rel.split("/")[:-1])


def walk(root: Path) -> set[str]:
    return files_in(root, _wanted)


def _changed(root: Path, since: str) -> set[str] | None:
    """Paths changed since a commit, committed or not, plus untracked ones; None when git cannot tell."""
    diff = git(root, "diff", "--no-renames", "-z", "--name-only", "--relative", since, "--", ".")
    untracked = git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", ".")
    if diff is None or untracked is None:
        return None
    return {p for p in (diff + untracked).split("\0") if _wanted(p)}


def _pick(
    root: Path, since: str | None, head: str | None, indexed: dict[str, str], dirty_before: list[str]
) -> tuple[set[str], set[str], set[str]]:
    """(files to hash, indexed files to drop, paths dirty now) for one repo, by the same rules as a full
    walk. The paths dirty at the previous sync are rechecked, which catches a reverted edit, a deleted
    untracked file and an untracked file that is ignored now."""
    changed = _changed(root, since) if since else None
    dirty = changed if changed is not None or head is None else _changed(root, head)
    if changed is None:
        present = walk(root)
        return present, set(indexed) - present, dirty or set()
    cands = changed | set(dirty_before) | {p for p in indexed if not os.path.isfile(root / p)}
    present = {p for p in cands if regular(root, p)}
    tracked = listed(root, *sorted(present)) if present else set()
    present = present if tracked is None else present & tracked
    return present, (cands - present) & indexed.keys(), changed


def _terms(name: str) -> str:
    return " ".join(w.lower() for w in _WORDS.findall(name)) or name.lower()


def _invalidate_contracts(conn: Any) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES ('map_revision', hex(randomblob(16)))")


def sync(
    conn: Any,
    repos: Sequence[RepoConfig],
    base: Path,
    names: CodemapNames | None = None,
    *,
    full: bool = False,
    unavailable: set[str] | None = None,
) -> SyncReport:
    """Index the configured repos. `repos` is the full list: the rows of any repo not in it are dropped.
    `base` is the folder relative repo roots are taken from."""
    t0 = time.perf_counter()
    names = names or CodemapNames()
    children = nested_roots({r.id: (base / r.root).resolve() for r in repos})
    ids = _encode(sorted({r.id for r in repos} | (unavailable or set()))).decode()
    with write(conn):  # a dropped repo's nodes go with its files, by cascade
        dropped = conn.execute(
            "DELETE FROM indexed_files WHERE repo_id NOT IN (SELECT value FROM json_each(?))", (ids,)
        )
        changed = dropped.rowcount > 0
        dropped = conn.execute("DELETE FROM repos WHERE repo_id NOT IN (SELECT value FROM json_each(?))", (ids,))
        changed |= dropped.rowcount > 0
        if changed:
            _invalidate_contracts(conn)
        conn.execute(
            "DELETE FROM meta WHERE (key GLOB 'dirty:*' OR key GLOB 'tsctx:*' OR key GLOB 'rule_counts:*'"
            " OR key GLOB 'rules:*')"
            " AND substr(key, instr(key, ':') + 1) NOT IN (SELECT value FROM json_each(?))",
            (ids,),
        )
    sql = "SELECT key, value FROM meta WHERE key GLOB 'dirty:*' OR key GLOB 'tsctx:*' OR key GLOB 'rules:*'"
    meta = dict(conn.execute(sql).fetchall())
    new_meta: dict[str, str] = {}
    contexts: dict[str, typescript.TsContext] = {}
    tasks: list[_Task] = []
    removed: list[tuple[str, str]] = []
    heads: dict[str, str | None] = {}
    for repo in repos:
        root = (base / repo.root).resolve()
        row = conn.execute("SELECT head_sha FROM repos WHERE repo_id = ?", (repo.id,)).fetchone()
        with write(conn):
            conn.execute(
                "INSERT INTO repos(repo_id, root, role, service_name) VALUES (?,?,?,?)"
                " ON CONFLICT(repo_id) DO UPDATE SET root = excluded.root, role = excluded.role,"
                " service_name = excluded.service_name",
                (repo.id, str(root), repo.role, repo.service_name),
            )
        if unavailable and repo.id in unavailable:
            continue
        head = heads[repo.id] = (git(root, "rev-parse", "HEAD") or "").strip() or None
        indexed = dict(
            conn.execute("SELECT rel_path, blake3_hash FROM indexed_files WHERE repo_id = ?", (repo.id,)).fetchall()
        )
        rules = new_meta[f"rules:{repo.id}"] = content_hash(
            _encode([RULES_VERSION, str(root), repo.role, names, sorted(children[repo.id].items())])
        )
        reread = full or meta.get(f"rules:{repo.id}") != rules  # what the rules read, or the rules, changed
        if reread:
            indexed = dict.fromkeys(indexed, "")
        since = None if reread or row is None else row[0]
        present, gone, dirty = _pick(root, since, head, indexed, json.loads(meta.get(f"dirty:{repo.id}", "[]")))
        if children[repo.id]:
            prefixes = tuple(children[repo.id])
            present = {p for p in present if not p.startswith(prefixes)}
            gone.update(p for p in indexed if p.startswith(prefixes))
        removed += [(repo.id, p) for p in sorted(gone)]
        ctx = contexts[repo.id] = typescript.ts_context(root, repo.id, names)
        new_meta[f"dirty:{repo.id}"] = _encode(sorted(dirty)).decode()
        new_meta[f"tsctx:{repo.id}"] = content_hash(_encode(ctx))  # a change re-resolves every import
        for rel in sorted(present):
            path = root / rel
            try:
                digest = content_hash(path.read_bytes()) if indexed.get(rel) else None
            except OSError:  # deleted or locked since the walk: as good as gone
                removed.append((repo.id, rel))
                continue
            if digest is None or indexed.get(rel) != digest:
                tasks.append(_Task(repo_id=repo.id, rel=rel, path=str(path), ts=ctx, tests=repo.role == "tests"))
    if len(tasks) >= POOL_THRESHOLD:
        with ProcessPoolExecutor(mp_context=get_context("forkserver")) as pool:
            parsed = list(pool.map(_parse, tasks, chunksize=16))
    else:
        parsed = [_parse(t) for t in tasks]
    removed += [(t.repo_id, t.rel) for t, r in zip(tasks, parsed, strict=True) if r is None]
    results = [r for r in parsed if r is not None]
    stale_meta = [(k, v) for k, v in new_meta.items() if meta.get(k) != v]
    changed |= bool(results or removed) or any(k.startswith("tsctx:") for k, _ in stale_meta)
    changed = changed or _imports_found_now(conn, contexts)
    with write(conn):
        sources = _pair_sources(conn) if results else {}  # a file parsed again gives its nodes new ids
        for repo_id, rel in removed + [(r[0], r[1]) for r in results]:
            conn.execute("DELETE FROM indexed_files WHERE repo_id = ? AND rel_path = ?", (repo_id, rel))
        ts = now_ms()
        for repo_id, rel, digest, lang, facts in results:
            _insert(conn, (repo_id, rel, digest, lang, ts), facts)
        if results:
            _rekey_pairs(conn, sources)
        if changed:
            _invalidate_contracts(conn)
            resolve_all(conn, contexts)
            _reapply_pairs(conn)  # the mapper's pairs outlive a re-resolve
            _restore_marks(conn)
            sync_pages(conn)
            pwtest.seed(conn)
            stale_meta += [(f"rule_counts:{r.id}", _encode(_repo_counts(conn, r.id)).decode()) for r in repos]
        for repo in repos:
            conn.execute(
                "UPDATE repos SET head_sha = ?, last_synced_ms = ? WHERE repo_id = ?", (heads.get(repo.id), ts, repo.id)
            )
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            stale_meta,
        )
    if changed:
        file_churn = churn(conn)
        with write(conn):
            recompute_risk(conn, file_churn)
    counts = conn.execute(
        "SELECT (SELECT count(*) FROM code_nodes), (SELECT count(*) FROM code_edges),"
        " (SELECT count(*) FROM unresolved_edges)"
    ).fetchone()
    return SyncReport(
        excluded=len(_meta(conn, "map_marks", {})),
        parsed=len(results),
        removed=len(removed),
        nodes=counts[0],
        edges=counts[1],
        unresolved=counts[2],
        elapsed_ms=round((time.perf_counter() - t0) * 1000, 2),
    )


_UNRESOLVED = " FROM unresolved_edges u JOIN code_nodes n ON n.node_id = u.src"


def _unresolved_imports(conn: sqlite3.Connection, repo: str | None = None) -> sqlite3.Cursor:
    """Sync checks each path once. Status counts every unresolved edge in the requested repo."""
    distinct = "DISTINCT " if repo is None else ""
    sql = (
        f"SELECT {distinct}n.repo_id, n.rel_path, u.target_text{_UNRESOLVED}"
        " WHERE u.kind = 'imports' AND u.reason IN ('missing_file', 'unknown_alias')"
    )
    return conn.execute(sql) if repo is None else conn.execute(sql + " AND n.repo_id = ?", (repo,))


def _imports_found_now(conn: Any, contexts: dict[str, typescript.TsContext]) -> bool:
    """Whether an import that found no file at the last sync finds one now. A file the map indexes would have been
    parsed, so this is one that it does not: git-ignored codegen output that appeared. One pass, against the disk."""
    rows = _unresolved_imports(conn)
    return any(r in contexts and typescript.resolve_spec(spec, rel, contexts[r], set())[0] for r, rel, spec in rows)


def _insert(conn: Any, file: tuple[str, str, str, str, int], facts: FileFacts) -> None:
    """One indexed_files row (repo, path, hash, lang, time) with its import data, then its nodes."""
    repo_id, rel = file[:2]
    imports = list(dict.fromkeys(facts.imports))
    parts = (
        ("patterns", facts.patterns),
        ("schemas", facts.schemas),
        ("exports", facts.exports),
        ("imports", imports),
        ("routers", facts.routers),
        ("reexports", facts.reexports),
        ("unresolved", facts.unresolved),
    )
    module = {
        k: v for k, v in (*parts, ("rules", facts.counts), ("pw_refs", facts.pw_refs), ("pw_seed", facts.pw_seed)) if v
    }
    conn.execute(
        "INSERT INTO indexed_files(repo_id, rel_path, blake3_hash, lang, last_synced_ms, module) VALUES (?,?,?,?,?,?)",
        (*file, _encode(module).decode() if module else None),
    )
    for n in facts.nodes:
        if n.kind == "component" and (
            n.attrs.get("schema_imports") or any(c[1] == "pattern_ref" for c in n.constraints)
        ):
            n.attrs["local_rules"] = n.constraints
        cur = conn.execute(
            "INSERT INTO code_nodes(repo_id, rel_path, kind, name, terms, line, attrs) VALUES (?,?,?,?,?,?,?)",
            (repo_id, rel, n.kind, n.name, _terms(n.name), n.line, _encode(dict(n.attrs, refs=n.refs)).decode()),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO schema_constraints(node_id, field, rule, value) VALUES (?,?,?,?)",
            [(cur.lastrowid, *c) for c in n.constraints if "local_rules" not in n.attrs],
        )


def _shorter(key: str) -> str:
    """Drop one gateway prefix from a method and route."""
    method, path = key.split(" ", 1)
    _, sep, suffix = path[1:].partition("/")
    return f"{method} /{suffix}" if sep else ""


def resolve_all(conn: Any, contexts: dict[str, typescript.TsContext]) -> tuple[int, int]:
    """Rebuild code_edges and unresolved_edges from the refs stored on every node and the import specs
    stored on every file. Specs resolve against the files indexed now; a symbol a file does not declare
    is looked for through its re-exports, at most 5 hops."""
    graph = Modules(conn, contexts)
    modules, by, resolve, exported = graph.modules, graph.by, graph.resolve, graph.exported
    rows = conn.execute("SELECT node_id, repo_id, rel_path, kind, name, attrs FROM code_nodes ORDER BY node_id")

    def add(key: tuple[str, ...], node_id: int) -> None:
        by.setdefault(key, []).append(node_id)

    @cache
    def validation(repo: str, source: str, spec: str, sym: str, hops: int = 0) -> set[tuple[tuple[str, str], str]]:
        path = resolve(repo, source, spec)[0]
        if not path or hops >= 5:
            return set()
        mod = modules.get(path, {})
        if sym in mod.get("exports", {}):
            return {(path, mod["exports"][sym])}
        via = mod.get("reexports", {})
        if sym in via:
            target, original = via[sym]
            return validation(*path, target, original, hops + 1)
        return {
            pair for target in via.get("*", []) if sym != "default" for pair in validation(*path, target, sym, hops + 1)
        }

    def rules(repo: str, source: str, attrs: dict[str, Any]) -> list[tuple[str, str, str]]:
        groups = [((repo, source), attrs.get("local_rules", []))]
        for spec, sym in attrs.get("schema_imports", []):
            targets = validation(repo, source, spec, sym)
            if len(targets) == 1:
                path, name = next(iter(targets))
                groups.append((path, modules[path].get("schemas", {}).get(name, [])))
        result = []
        for path, rows in groups:
            for field, rule, value in rows:
                if rule == "pattern_ref":
                    spec, _, sym = value.rpartition("#")
                    targets = validation(*path, spec, sym)
                    if len(targets) != 1:
                        continue
                    file, local = next(iter(targets))
                    rule, value = "regex", modules[file].get("patterns", {}).get(local)
                    if not value:
                        continue
                result.append((field, rule, value))
        return result

    nodes = []
    first: dict[tuple[str, str], int] = {}  # a file's import problems are recorded on its first node
    for node_id, repo_id, rel, kind, name, raw in rows:
        a = json.loads(raw or "{}")
        fk = file_key(repo_id, rel)
        nodes.append((node_id, repo_id, rel, kind, name, a))
        first.setdefault((repo_id, rel), node_id)
        add(("node", fk, kind, name), node_id)
        add((kind, name), node_id)
        if kind == "component":
            add(("comp", fk, name), node_id)
            if a.get("default") and name != "default":
                add(("comp", fk, "default"), node_id)
        for attr, tag in (
            ("const", "opconst"),
            ("fn", "fn"),
            ("rest", "rest"),
            ("rest_extra", "rest"),
            ("openapi_rest", "openapi_rest"),
            ("graphql_field", "gqlfield"),
            ("cs_method", "csclient"),
            ("command", "cmd"),
            ("target", "validatorfor"),
            ("client", "client"),
        ):
            values = a.get(attr)
            if values and (attr != "const" or kind == "operation"):
                for v in values if isinstance(values, list) else [values]:
                    add((tag, fk, v) if tag in ("opconst", "fn") else (tag, v), node_id)
    routes = [key[1] for key in by if len(key) == 2 and key[0] == "route"]
    gateways: dict[str, set[str]] = {}
    for key in by:
        if len(key) == 2 and key[0] == "rest":
            gateways.setdefault(_shorter(key[1]), set()).add(key[1])
    splats = [(n[0], n[4]) for n in nodes if n[3] == "route" and n[4].endswith("/*")]
    edges: set[tuple[int, int, str, str]] = set()
    unresolved: list[tuple[int, str, str, str]] = []
    pom_refs = pwtest.inherit_page_objects(
        conn,
        [(n[0], n[1], n[2], n[5]) for n in nodes if n[3] == "e2e_test"],
        modules,
        lambda r, p, s: resolve(r, p, s)[0],
    )
    routed = {
        (path, sym)
        for (repo, file), module in modules.items()
        for spec, sym in module.get("routers", [])
        if (path := resolve(repo, file, spec)[0])
    }
    for node_id, repo_id, rel, kind, name, a in nodes:
        if kind == "route" and "route_export" in a:
            conn.execute(
                "UPDATE code_nodes SET attrs=json_set(attrs,'$.unrouted',?) WHERE node_id=?",
                (int(((repo_id, rel), a["route_export"]) not in routed), node_id),
            )
        # Rebuild only consumers of imports. Their dependencies may have changed independently.
        if "local_rules" in a:
            conn.execute("DELETE FROM schema_constraints WHERE node_id=?", (node_id,))
            conn.executemany(
                "INSERT OR IGNORE INTO schema_constraints(node_id,field,rule,value) VALUES (?,?,?,?)",
                [(node_id, *row) for row in rules(repo_id, rel, a)],
            )
        for edge_kind, target, variant in a.get("refs", []) + pom_refs.get(node_id, []):
            soft = target.startswith("?")
            tag, _, rest = target.lstrip("?").partition(":")
            if tag == "node":  # node:<file>#<kind>#<name>
                dsts = by.get(("node", *rest.split("#", 2)), [])
            elif tag in ("comp", "opconst", "fn"):  # <tag>:<file>#<symbol>; an imported file is '@<spec>'
                fk, _, sym = rest.rpartition("#")
                if not fk.startswith("@"):
                    dsts = by.get((tag, fk, sym), [])
                elif path := resolve(repo_id, rel, fk[1:])[0]:
                    dsts = exported(tag, *path, sym)
                    if tag == "comp" and len(dsts) > 1:
                        dsts = []
                else:
                    continue  # an external package, or an import reported below from the file's specs
            elif tag == "hook":  # hook:<file>#<use<Name>Query>: the document a wrapper passes, else operation <Name>
                fk, _, sym = rest.rpartition("#")
                path = resolve(repo_id, rel, fk[1:])[0] if fk.startswith("@") else (repo_id, rel)
                dsts = exported("opconst", *path, sym) if path else []
                op = typescript.GENERATED_HOOK.match(sym)
                dsts = dsts or (by.get(("operation", op.group(1)), []) if op else [])
            elif tag == "url":  # a path an e2e test visits: the route pattern it is on
                dsts = by.get(("route", best_route(rest, routes) or ""), [])
            elif tag in ("op", "store", "input"):
                dsts = by.get(({"op": "operation", "store": "store", "input": "validator"}[tag], rest), [])
            elif tag == "csclient" and (tag, rest) not in by and re.match(r"I[A-Z]", rest):
                dsts = by.get((tag, rest[1:]), [])  # a field typed by the interface: ILendingClient
            elif tag == "rest":  # an action's route, the same with `v1` as `v{version}`, then an OpenAPI operation's
                keys = [(t, k) for t in ("rest", "openapi_rest") for k in (rest, ver_wildcard(rest))]
                dsts = next((by[k] for k in keys if k in by), [])
                if not dsts and not soft:  # a typed client: its method named like an operationId, then a near route
                    named = [by.get(("handler", f"openapi:{m.rsplit('.', 1)[-1]}"), []) for m in a.get("cs_method", [])]
                    dsts = next(filter(None, named), [])
                    if not dsts:
                        near = set(gateways.get(rest, ()))
                        shorter = _shorter(rest)
                        if ("rest", shorter) in by:
                            near.add(shorter)
                        if len(near) == 1:
                            dsts = by[("rest", near.pop())]
            else:
                dsts = by.get((tag, rest), [])
            dsts = [d for d in dsts if d != node_id]
            edges |= {(node_id, d, edge_kind, variant) for d in dsts}
            if not dsts and not soft:
                unresolved.append((node_id, edge_kind, target, "other"))
        if kind == "route" and not name.endswith("/*"):  # descendant routes render inside a splat route
            edges |= {(node_id, s_id, "renders", "") for s_id, s_name in splats if (name + "/").startswith(s_name[:-1])}
    for (repo_id, rel), module in modules.items():
        if (src := first.get((repo_id, rel))) is not None:  # a file without nodes has nowhere to record them
            unresolved += [
                (src, "imports", s, r) for s in module.get("imports", []) if (r := resolve(repo_id, rel, s)[1])
            ]
            unresolved += [(src, "imports", text, reason) for text, reason in module.get("unresolved", [])]
    conn.execute("DELETE FROM code_edges")
    # A stale Mapper batch must never answer a different row after a rebuild.
    last = max(
        _meta(conn, "map_last_id", 0), conn.execute("SELECT coalesce(max(id),0) FROM unresolved_edges").fetchone()[0]
    )
    _save(conn, "map_last_id", last + len(unresolved))
    _save(conn, "map_answered", [])
    conn.execute("DELETE FROM unresolved_edges")
    conn.executemany("INSERT OR IGNORE INTO code_edges(src, dst, kind, variant) VALUES (?,?,?,?)", sorted(edges))
    conn.executemany(
        "INSERT INTO unresolved_edges(id,src, kind, target_text, reason) VALUES (?,?,?,?,?)",
        ((i, *row) for i, row in enumerate(unresolved, last + 1)),
    )
    return len(edges), len(unresolved)


def _repo_counts(conn: Any, repo_id: str) -> dict[str, int]:
    out: dict[str, int] = {}
    sql = "SELECT module FROM indexed_files WHERE repo_id = ? AND module IS NOT NULL"
    for (module,) in conn.execute(sql, (repo_id,)):
        for key, n in json.loads(module).get("rules", {}).items():
            out[key] = out.get(key, 0) + n
    return out


def rule_counts(conn: Any) -> dict[str, int]:
    """Matches and misses of every rule over all source repos, keyed 'rule.<name>.matches' and 'rule.<name>.missed'
    (core.allowlists.CLEAN_DIAG_KEYS): integers only, never a path, name or source text."""
    out = {f"rule.{r}.{c}": 0 for r in RULE_NAMES for c in ("matches", "missed")}
    for (value,) in conn.execute("SELECT value FROM meta WHERE key GLOB 'rule_counts:*'"):
        for key, n in json.loads(value).items():
            if key in out and isinstance(n, int):
                out[key] += n
    return out


def sync_pages(conn: Any) -> None:
    """Every concrete route is a page. A splat route ('/members/*') is a container that mounts a module app: the
    routes declared beside the component it renders are the module's, and their page is the URL the shell serves
    them on (route_join(mount, route), unless the route already starts with the mount). A splat route with no such
    routes is planned as its owning shell page, the mount itself."""
    mounted = _mounted(conn)
    conn.execute("DELETE FROM page_nodes")
    for node_id, name in conn.execute("""SELECT node_id,name FROM code_nodes WHERE kind='route'
        AND coalesce(attrs->>'unrouted',0)=0""").fetchall():
        if "*" not in name:
            mount = mounted.get(node_id, "/")
            url = route_join(mount_prefix(mount, name), name)
            conn.execute(
                "INSERT OR IGNORE INTO page_nodes(page_id, node_id) VALUES (?,?)", (ensure_page(conn, url), node_id)
            )
        elif (shell := name.removesuffix("*").rstrip("/") or "/") not in mounted.values():
            conn.execute(
                "INSERT OR IGNORE INTO page_nodes(page_id, node_id) VALUES (?,?)", (ensure_page(conn, shell), node_id)
            )


def _mounted(conn: Any) -> dict[int, str]:
    """Route node -> the mount of the splat route whose rendered component's folder declares it (its own file aside).
    shortcut: same folder stands for "one import away"; follow the component file's imports when a module's routes
    live elsewhere."""
    sql = (
        "SELECT s.name, s.repo_id, s.rel_path, c.repo_id, c.rel_path FROM code_nodes s"
        " JOIN code_edges e ON e.src = s.node_id AND e.kind IN ('renders', 'imports')"
        " JOIN code_nodes c ON c.node_id = e.dst AND c.kind = 'component'"
        " WHERE s.kind = 'route' AND s.name LIKE '%*'"
    )
    out: dict[int, str] = {}
    for name, srepo, spath, crepo, cpath in conn.execute(sql).fetchall():
        folder = cpath.rpartition("/")[0]
        rows = conn.execute(
            "SELECT node_id, rel_path FROM code_nodes WHERE kind = 'route' AND repo_id = ? AND name NOT LIKE '%*'",
            (crepo,),
        ).fetchall()
        for node_id, path in rows:
            if path.rpartition("/")[0] == folder and (crepo, path) != (srepo, spath):
                out[node_id] = name.removesuffix("*").rstrip("/") or "/"
    return out


def churn(conn: Any, days: int = 30) -> dict[tuple[str, str], int]:
    """Commits touching each indexed file in the last `days` days."""
    out: dict[tuple[str, str], int] = {}
    for repo_id, root in conn.execute("SELECT repo_id, root FROM repos").fetchall():
        log = git(
            Path(root), "log", f"--since={days}.days.ago", "--name-only", "--format=", "--relative", "-z", "--", "."
        )
        for line in (f.strip("\n") for f in (log or "").split("\0")):  # -z: a non-ASCII name as written
            if line:
                out[(repo_id, line)] = out.get((repo_id, line), 0) + 1
    return out


# Mapper queue and saved resolutions
MAPPER_BATCH = 100  # spec 9.4: the most rows one mapper run is given
# Edges that tie a page to the backend first, then the component tree, then imports, then the rest.
_VALUE = (
    "CASE u.kind WHEN 'calls_operation' THEN 0 WHEN 'served_by' THEN 0 WHEN 'invokes' THEN 0"
    " WHEN 'renders' THEN 1 WHEN 'imports' THEN 2 ELSE 3 END"
)
MapperRow = tuple[int, str, str, str, str]  # id, source '<repo_id>:<rel_path>:<line>', kind, target text, reason


class MapStatus(msgspec.Struct, frozen=True):
    """Everything `map sync --status` reports, gathered in one read."""

    totals: dict[str, int]
    by_repo_kind: list[tuple[str, str, int]]
    rows: list[MapperRow]
    total: int
    reasons: list[tuple[str, str, str, int]]  # repo, kind, reason, rows: by repo, kind, then most rows
    scope: str = ""  # '' when no filter was given
    generated: tuple[tuple[str, int], ...] = ()  # (repo, imports of git-ignored files)

    notes: tuple[str, ...] = ()
    excluded: list[MapperRow] | None = None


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
    """Rows the Mapper answers (spec 9.4): highest-value kinds first unfiltered; by id when filtered/paged."""
    where, params = _where(kind, repo, after)
    order = "u.id" if where else f"{_VALUE}, u.id"
    sql = (
        "SELECT u.id, n.repo_id || ':' || n.rel_path || ':' || coalesce(n.line, 0), u.kind, u.target_text, u.reason"
        f"{_UNRESOLVED}{where} ORDER BY {order} LIMIT ?"
    )
    return [(r[0], r[1], r[2], r[3], r[4]) for r in conn.execute(sql, (*params, limit))]


def unresolved_by_repo_kind(conn: sqlite3.Connection) -> list[tuple[str, str, int]]:
    """(repo, edge kind, unresolved edges) for every pair that has any, the most first."""
    sql = (
        f"SELECT n.repo_id, u.kind, count(*){_UNRESOLVED}"
        " GROUP BY n.repo_id, u.kind ORDER BY count(*) DESC, n.repo_id, u.kind"
    )
    return [(r[0], r[1], r[2]) for r in conn.execute(sql)]


def _ignored(root: Path, paths: Sequence[str]) -> set[str]:
    """Those of `paths` git ignores, whether or not they exist; none outside git or when git fails."""
    cmd = ["git", "-C", str(root), "check-ignore", "-z", "--stdin"]
    try:
        run = subprocess.run(cmd, input="\0".join(paths), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return set()
    return set(run.stdout.split("\0")) - {""} if run.returncode in (0, 1) else set()


def generated_imports(
    conn: sqlite3.Connection, repos: Sequence[RepoConfig], base: Path, names: CodemapNames | None = None
) -> tuple[tuple[str, int], ...]:
    """(repo, count) of unresolved imports whose target path would be git-ignored (unbuilt codegen)."""
    out: list[tuple[str, int]] = []
    for repo in repos:
        root = (base / repo.root).resolve()
        ctx = typescript.ts_context(root, repo.id, names or CodemapNames())
        rows = _unresolved_imports(conn, repo.id)
        tried = [[p for p in typescript.spec_paths(spec, rel, ctx) if not p.startswith("..")] for _, rel, spec in rows]
        ignored = _ignored(root, sorted({p for paths in tried for p in paths})) if tried else set()
        if n := sum(bool(ignored.intersection(paths)) for paths in tried):
            out.append((repo.id, n))
    return tuple(out)


def map_status(
    conn: sqlite3.Connection,
    repos: Sequence[RepoConfig],
    base: Path,
    names: CodemapNames | None = None,
    *,
    kind: str | None = None,
    repo: str | None = None,
    after: int | None = None,
    show_excluded: bool = False,
) -> MapStatus:
    """Gather Code map totals, unresolved breakdown, generated-import hints, and one Mapper batch."""
    where, params = _where(kind, repo, after)
    total = int(conn.execute(f"SELECT count(*){_UNRESOLVED}{where}", params).fetchone()[0])
    reasons: list[tuple[str, str, str, int]] = []
    if kind is not None or repo is not None:
        rwhere, rparams = _where(kind, repo, None)
        sql = (
            f"SELECT n.repo_id, u.kind, u.reason, count(*){_UNRESOLVED}{rwhere}"
            " GROUP BY n.repo_id, u.kind, u.reason ORDER BY n.repo_id, u.kind, count(*) DESC, u.reason"
        )
        reasons = [(r[0], r[1], r[2], r[3]) for r in conn.execute(sql, rparams)]
    scope = ", ".join(f"{k} {v}" for k, v in (("kind", kind), ("repo", repo), ("id after", after)) if v is not None)
    rows = unresolved_rows(conn, kind=kind, repo=repo, after=after)
    gen = generated_imports(conn, repos, base, names)
    marks = _meta(conn, "map_marks", {})
    notes = ownership_notes(nested_roots({r: Path(root) for r, root in conn.execute("SELECT repo_id,root FROM repos")}))
    if marks:
        notes.append(f"{len(marks)} unresolvable excluded. See --status --unresolvable")
    excluded: list[MapperRow] | None = None
    if show_excluded:
        excluded = [
            (int(uid), file_key(data[0], data[1]), "served_by", data[5], data[-1])
            for uid, data in marks.items()
            if int(uid) > (after or 0)
        ]
        excluded.sort()
    return MapStatus(
        pages.map_counts(conn), unresolved_by_repo_kind(conn), rows, total, reasons, scope, gen, tuple(notes), excluded
    )


class ResolvePair(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """The Mapper's answer for one unresolved row (spec section 9.4), read by `map sync --resolve -`."""

    id: int  # unresolved_edges.id
    file: str  # the target's file key, '<repo_id>:<rel_path>'
    name: str = ""  # the target node's name in that file; empty: every node the file declares


PAIRS_KEY = "resolved_pairs"  # meta: [src node, its file's hash, kind, target text, target file, target name]
Pair = tuple[int, str, str, str, str, str]


def _meta(conn: sqlite3.Connection, key: str, default: Any) -> Any:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else default


def _save(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, _encode(value).decode()))


_MARK_ROW = """SELECT n.repo_id,n.rel_path,n.kind,n.name,f.blake3_hash,u.target_text,u.reason
 FROM unresolved_edges u JOIN code_nodes n ON n.node_id=u.src JOIN indexed_files f USING(repo_id,rel_path)
 WHERE u.kind='served_by'"""


def mark_row(conn: sqlite3.Connection, uid: int, reason: str | None) -> None:
    marks = _meta(conn, "map_marks", {})
    if reason is None:
        if str(uid) not in marks:
            raise ValueError("No such exclusion. Check --status --unresolvable")
        repo, rel, kind, name, digest, text, original, _ = marks.pop(str(uid))
        conn.execute(
            """INSERT INTO unresolved_edges(id,src,kind,target_text,reason)
        SELECT ?,node_id,'served_by',?,? FROM code_nodes JOIN indexed_files USING(repo_id,rel_path)
        WHERE repo_id=? AND rel_path=? AND kind=? AND name=? AND blake3_hash=?""",
            (uid, text, original, repo, rel, kind, name, digest),
        )
    else:
        if reason not in ("external_service", "test_client"):
            raise ValueError("Use external_service or test_client")
        row = conn.execute(_MARK_ROW + " AND u.id=?", (uid,)).fetchone()
        if not row:
            raise ValueError("Only pending served_by rows can be marked unresolvable")
        marks[str(uid)] = [*row, reason]
        conn.execute("DELETE FROM unresolved_edges WHERE id=?", (uid,))
    _save(conn, "map_marks", marks)


def _restore_marks(conn: sqlite3.Connection) -> None:
    marks = _meta(conn, "map_marks", {})
    if not marks:
        return
    kept = {}
    for data in marks.values():
        row = conn.execute(
            """SELECT u.id FROM unresolved_edges u JOIN code_nodes n ON n.node_id=u.src
        JOIN indexed_files f USING(repo_id,rel_path) WHERE u.kind='served_by' AND n.repo_id=? AND n.rel_path=?
        AND n.kind=? AND n.name=? AND f.blake3_hash=? AND u.target_text=? AND u.reason=? LIMIT 1""",
            data[:-1],
        ).fetchone()
        if row:
            kept[str(row[0])] = data
            conn.execute("DELETE FROM unresolved_edges WHERE id=?", (row[0],))
    _save(conn, "map_marks", kept)


def _link(conn: sqlite3.Connection, src: int, dsts: list[int], kind: str) -> int:
    sql = "INSERT OR IGNORE INTO code_edges(src, dst, kind) VALUES (?,?,?)"
    return conn.executemany(sql, [(src, d, kind) for d in dsts]).rowcount


def _pairs(conn: sqlite3.Connection, keep: list[Pair] | None = None) -> list[Pair]:
    if keep is not None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (PAIRS_KEY, msgspec.json.encode(keep).decode()),
        )
        return keep
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (PAIRS_KEY,)).fetchone()
    return msgspec.json.decode(row[0], type=list[Pair]) if row else []


def resolve_pairs(conn: sqlite3.Connection, pairs: Sequence[ResolvePair]) -> tuple[int, list[tuple[int, str]]]:
    """Store Mapper pairs inside caller's write: add edges, delete resolved rows, and persist in meta."""
    added, refused, kept = 0, [], _pairs(conn)
    graph = mapper_graph(conn)
    answered = set(_meta(conn, "map_answered", []))
    for p in pairs:
        row = conn.execute(
            "SELECT u.src, u.kind, u.target_text, f.blake3_hash FROM unresolved_edges u JOIN code_nodes n"
            " ON n.node_id = u.src JOIN indexed_files f USING (repo_id, rel_path) WHERE u.id = ?",
            (p.id,),
        ).fetchone()
        if not row:
            refused.append((p.id, "already_resolved" if p.id in answered else "unknown_row"))
            continue
        dsts, reason = pair_targets(graph, row[0], p.file, p.name, row[2])
        if not dsts:
            refused.append((p.id, reason))
            continue
        answered.add(p.id)
        added += _link(conn, row[0], dsts, row[1])
        conn.execute("DELETE FROM unresolved_edges WHERE id = ?", (p.id,))
        kept.append((row[0], row[3], row[1], row[2], p.file, p.name))
    _pairs(conn, kept)
    _save(conn, "map_answered", sorted(answered))
    return added, refused


def _pair_sources(conn: sqlite3.Connection) -> dict[int, tuple[str, str, str, str]]:
    """Stored pairs' source nodes by key (repo, file, kind, name), taken before files are parsed again."""
    ids = msgspec.json.encode([p[0] for p in _pairs(conn)]).decode()
    sql = "SELECT node_id, repo_id, rel_path, kind, name FROM code_nodes"
    sql += " WHERE node_id IN (SELECT value FROM json_each(?))"
    return {r[0]: (r[1], r[2], r[3], r[4]) for r in conn.execute(sql, (ids,))}


def _rekey_pairs(conn: sqlite3.Connection, sources: dict[int, tuple[str, str, str, str]]) -> None:
    """After files are parsed again, inside caller's write: re-point pairs at the new source node ids."""
    if not (pairs := _pairs(conn)):
        return
    sql = "SELECT node_id FROM code_nodes WHERE repo_id = ? AND rel_path = ? AND kind = ? AND name = ?"
    found = {old: row[0] for old, key in sources.items() if (row := conn.execute(sql, key).fetchone())}
    _pairs(conn, [(found[p[0]], *p[1:]) for p in pairs if p[0] in found])


def _reapply_pairs(conn: sqlite3.Connection) -> int:
    """After a re-resolve, inside caller's write: re-apply surviving Mapper pairs and drop stale ones."""
    kept = []
    pairs = _pairs(conn)
    if not pairs:
        return 0
    graph = mapper_graph(conn)
    for src, digest, kind, text, file, name in pairs:
        same = conn.execute(
            "SELECT 1 FROM code_nodes n JOIN indexed_files f USING (repo_id, rel_path)"
            " WHERE n.node_id = ? AND f.blake3_hash = ?",
            (src, digest),
        ).fetchone()
        pending = conn.execute(
            "SELECT 1 FROM unresolved_edges WHERE src=? AND kind=? AND target_text=?", (src, kind, text)
        ).fetchone()
        if same and pending and (dsts := pair_targets(graph, src, file, name, text)[0]):
            _link(conn, src, dsts, kind)
            conn.execute(
                "DELETE FROM unresolved_edges WHERE src = ? AND kind = ? AND target_text = ?", (src, kind, text)
            )
            kept.append((src, digest, kind, text, file, name))
    return len(_pairs(conn, kept))
