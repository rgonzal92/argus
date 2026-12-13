"""Shared file ownership and export lookup for automatic links and Mapper pairs."""

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

from argus.codemap import typescript
from argus.codemap.facts import file_key
from argus.codemap.sources import nested_roots
from argus.core.config import CodemapNames


class Modules:
    def __init__(self, conn: sqlite3.Connection, contexts: dict[str, typescript.TsContext]) -> None:
        self.contexts = contexts
        self.roots = {r: Path(ctx.root) for r, ctx in contexts.items()}
        self.nested = nested_roots(self.roots)
        self.files: dict[str, set[str]] = {}
        self.modules: dict[tuple[str, str], dict[str, Any]] = {}
        for repo, rel, raw in conn.execute("SELECT repo_id,rel_path,module FROM indexed_files"):
            self.files.setdefault(repo, set()).add(rel)
            if raw:
                self.modules[repo, rel] = json.loads(raw)
        self.by: dict[tuple[str, ...], list[int]] = {}
        self.resolved: dict[tuple[str, str, str], tuple[tuple[str, str] | None, str | None]] = {}
        self.exports: dict[tuple[str, str, str, str, int], list[int]] = {}

    def owner(self, repo: str, rel: str) -> tuple[str, str]:
        for prefix, child in self.nested[repo].items():
            if rel.startswith(prefix):
                return child, rel[len(prefix) :]
        if rel.startswith("../"):
            path = Path(os.path.normpath(self.roots[repo] / rel))
            for parent, root in self.roots.items():
                if root in self.roots[repo].parents and path.is_relative_to(root):
                    return self.owner(parent, str(path.relative_to(root)))
        return repo, rel

    def resolve(self, repo: str, rel: str, spec: str) -> tuple[tuple[str, str] | None, str | None]:
        key = (repo, os.path.dirname(rel) if spec.startswith(".") else "", spec)
        if key not in self.resolved:
            ctx = self.contexts[repo]
            path, reason = typescript.resolve_spec(spec, rel, ctx, self.files.get(repo, set()))
            self.resolved[key] = (self.owner(repo, path) if path else None, reason)
        return self.resolved[key]

    def exported(self, tag: str, repo: str, rel: str, sym: str, hops: int = 0) -> list[int]:
        key = (tag, repo, rel, sym, hops)
        if key in self.exports:
            return self.exports[key]
        mod = self.modules.get((repo, rel), {})
        fk = file_key(repo, rel)
        local = mod.get("exports", {}).get(sym, sym)
        found = self.by.get((tag, fk, sym), []) or self.by.get((tag, fk, local), [])
        if not found and hops < 5:
            via = mod.get("reexports", {})
            steps = [via[sym]] if sym in via else [(spec, sym) for spec in via.get("*", []) if sym != "default"]
            ids = {
                n
                for spec, orig in steps
                if (path := self.resolve(repo, rel, spec)[0])
                for n in self.exported(tag, *path, orig, hops + 1)
            }
            found = sorted(ids)
        if not found and tag == "opconst" and sym.endswith("Document"):
            found = self.by.get(("operation", sym.removesuffix("Document")), [])
        self.exports[key] = found
        return found


def mapper_graph(conn: sqlite3.Connection) -> Modules:
    contexts = {
        repo: typescript.ts_context(Path(root), repo, CodemapNames())
        for repo, root in conn.execute("SELECT repo_id, root FROM repos")
    }
    graph = Modules(conn, contexts)
    for node, repo, rel, name, default in conn.execute(
        "SELECT node_id,repo_id,rel_path,name,kind='component' AND attrs ->> '$.default' FROM code_nodes"
    ):
        fk = file_key(repo, rel)
        for key in {"", name, "default" if default else name}:
            graph.by.setdefault(("mapper", fk, key), []).append(node)
    return graph


def pair_targets(graph: Modules, src: int, file: str, name: str, text: str) -> tuple[list[int], str]:
    repo, _, rel = file.partition(":")
    if not repo or not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in rel.split("/")):
        return [], "invalid_file_key"
    if repo not in graph.roots:
        return [], "unknown_repo"
    owner = graph.owner(repo, rel)
    if owner != (repo, rel):
        return [], "wrong_root use " + file_key(*owner)
    if rel not in graph.files.get(repo, set()):
        return [], "file_not_indexed"
    local = graph.by.get(("mapper", file, ""), [])
    barrel = graph.modules.get((repo, rel), {}).get("reexports")
    if not name and barrel and text.startswith("comp:"):
        name = text.rpartition("#")[2]
    if not name and barrel and not local:
        return [], "name_required"
    if not local and not barrel:
        return [], "no_nodes"
    found = graph.exported("mapper", repo, rel, name) if name else local
    if not found:
        return [], "name_not_found"
    if name and len(found) > 1:
        return [], "ambiguous_target"
    targets = [n for n in found if n != src]
    return targets, "" if targets else "self_reference"
