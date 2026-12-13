"""Validate the Mapper's source references against the local index."""

import re
import sqlite3
from pathlib import Path
from typing import Literal

import msgspec

from argus.codemap import sync
from argus.codemap.sources import git, regular
from argus.core.config import WorkspaceConfig
from argus.core.fingerprint import content_hash
from argus.core.models import Struct, encode_json
from argus.core.sanitize import for_model, mask
from argus.store import db, research


def refresh(conn: sqlite3.Connection, config: WorkspaceConfig, workspace: Path) -> None:
    """An automatic refresh must never drop a repo or replace an unavailable checkout with an empty map."""
    repos = config.source_repos
    indexed = {row[0] for row in conn.execute("SELECT repo_id FROM repos")}
    if repos and indexed.issubset({r.id for r in repos}) and all((workspace / r.root).is_dir() for r in repos):
        sync.sync(conn, repos, workspace, config.codemap.names)
    elif conn.execute("SELECT 1 FROM research").fetchone():
        with db.write(conn):
            conn.execute("UPDATE repos SET head_sha=NULL")


class Fact(Struct, frozen=True):
    kind: Literal["rule", "data", "route", "tenant"]
    note: str
    sources: tuple[tuple[str, str, int], ...]
    ac: str = ""


def save(conn: sqlite3.Connection, raw: str, criteria: dict[str, str]) -> None:
    rows = []
    for f in msgspec.json.decode(raw, type=list[Fact]):
        if not f.sources or not f.note.strip() or len(f.note) > 500 or mask(f.note) != f.note:
            raise ValueError("Supply a short non-sensitive fact and its source references")
        tenant = f.kind == "tenant"
        if tenant and (f.ac or not re.fullmatch(r"[\w.-]+", f.note)):
            raise ValueError("Tenant selection needs a local select test id")
        if not tenant and f.ac not in criteria:
            raise ValueError("Unknown criterion")
        if f.kind == "route":
            declarations = conn.execute(
                """SELECT repo_id,rel_path,line FROM pages JOIN page_nodes USING(page_id)
                JOIN code_nodes USING(node_id) WHERE route_pattern=?""",
                (f.note,),
            )
            if not any(tuple(row) in f.sources for row in declarations):
                raise ValueError("Cite the indexed route declaration for that pattern")
        sources: list[tuple[str, str, int, str, str]] = []
        local = False
        for repo, path, line in f.sources:
            row = conn.execute(
                """SELECT root,head_sha,blake3_hash FROM indexed_files JOIN repos USING(repo_id)
            WHERE repo_id=? AND rel_path=?""",
                (repo, path),
            ).fetchone()
            if not row or not row[1] or not regular(Path(row[0]), path):
                raise ValueError("Missing indexed source or commit")
            root, sha, digest = Path(row[0]), row[1], row[2]
            data = (root / path).read_bytes()
            if (
                not 0 < line <= len(data.splitlines())
                or content_hash(data) != digest
                or (git(root, "rev-parse", "HEAD") or "").strip() != sha
            ):
                raise ValueError("Stale source reference. Refresh the map.")
            if tenant:
                local |= b"localStorage.setItem" in data
            if (
                tenant
                and not sources
                and (f.note.encode() not in data or not re.search(rb"<(?:NativeSelect|select)\b", data))
            ):
                raise ValueError("First source must declare the tenant selector")
            sources.append((repo, path, line, sha, digest))
        if tenant and not local:
            raise ValueError("Tenant switch needs a source for local persistence")
        rows.append((research.scope("" if tenant else criteria[f.ac]), f.kind, f.note, encode_json(sources).decode()))
    with db.write(conn):
        conn.executemany("DELETE FROM research WHERE scope=? AND kind=?", [(s, k) for s, k, _, _ in rows])
        conn.executemany("INSERT OR IGNORE INTO research VALUES (?,?,?,?)", rows)


def find(conn: sqlite3.Connection, term: str) -> str:
    """Only return indexed anchors. Source reads still pass the normal file guard."""
    rows = conn.execute(
        """SELECT n.repo_id,n.rel_path,n.line,n.kind,n.name,p.head_sha
    FROM code_nodes n JOIN repos p USING(repo_id)
    WHERE instr(lower(name),lower(?)) OR instr(lower(rel_path),lower(?))
    ORDER BY name=? DESC,n.node_id LIMIT 30""",
        (term, term, term),
    )
    return for_model(
        "\n".join(f"{repo}:{path}:{line}@{sha} {kind} {name}" for repo, path, line, kind, name, sha in rows), 1500
    )
