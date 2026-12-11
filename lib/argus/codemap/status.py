"""Code map status, Mapper unresolved-edge queue, git-ignored codegen import check, and Mapper ResolvePair storage
(spec section 9.4)."""

import sqlite3
import subprocess
from collections.abc import Sequence
from pathlib import Path

import msgspec

from argus.codemap import typescript
from argus.core.config import CodemapNames, RepoConfig
from argus.store import pages

MAPPER_BATCH = 100  # spec 9.4: the most rows one mapper run is given
# Edges that tie a page to the backend first, then the component tree, then imports, then the rest.
_VALUE = (
    "CASE u.kind WHEN 'calls_operation' THEN 0 WHEN 'served_by' THEN 0 WHEN 'invokes' THEN 0"
    " WHEN 'renders' THEN 1 WHEN 'imports' THEN 2 ELSE 3 END"
)
MapperRow = tuple[int, str, str, str, str]  # id, source '<repo_id>:<rel_path>:<line>', kind, target text, reason
_UNRESOLVED = " FROM unresolved_edges u JOIN code_nodes n ON n.node_id = u.src"


class MapStatus(msgspec.Struct, frozen=True):
    """Everything `map sync --status` reports, gathered in one read."""

    totals: dict[str, int]
    by_repo_kind: list[tuple[str, str, int]]
    rows: list[MapperRow]
    total: int
    reasons: list[tuple[str, str, str, int]]  # repo, kind, reason, rows: by repo, kind, then most rows
    scope: str = ""  # '' when no filter was given
    generated: tuple[tuple[str, int], ...] = ()  # (repo, imports of git-ignored files)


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
        rows = conn.execute(
            f"SELECT n.rel_path, u.target_text{_UNRESOLVED}"
            " WHERE n.repo_id = ? AND u.kind = 'imports' AND u.reason IN ('missing_file', 'unknown_alias')",
            (repo.id,),
        ).fetchall()
        tried = [[p for p in typescript.spec_paths(spec, rel, ctx) if not p.startswith("..")] for rel, spec in rows]
        ignored = _ignored(root, sorted({p for paths in tried for p in paths})) if rows else set()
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
    return MapStatus(pages.map_counts(conn), unresolved_by_repo_kind(conn), rows, total, reasons, scope, gen)


class ResolvePair(msgspec.Struct, frozen=True, forbid_unknown_fields=True, kw_only=True):
    """The Mapper's answer for one unresolved row (spec section 9.4), read by `map sync --resolve -`."""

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
    if keep is not None:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (PAIRS_KEY, msgspec.json.encode(keep).decode()),
        )
        return keep
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (PAIRS_KEY,)).fetchone()
    return msgspec.json.decode(row[0], type=list[Pair]) if row else []


def resolve_pairs(conn: sqlite3.Connection, pairs: Sequence[ResolvePair]) -> tuple[int, list[int]]:
    """Store Mapper pairs inside caller's write: add edges, delete resolved rows, and persist in meta."""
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
    """Stored pairs' source nodes by key (repo, file, kind, name), taken before files are parsed again."""
    ids = msgspec.json.encode([p[0] for p in _pairs(conn)]).decode()
    sql = "SELECT node_id, repo_id, rel_path, kind, name FROM code_nodes"
    sql += " WHERE node_id IN (SELECT value FROM json_each(?))"
    return {r[0]: (r[1], r[2], r[3], r[4]) for r in conn.execute(sql, (ids,))}


def rekey_pairs(conn: sqlite3.Connection, sources: dict[int, tuple[str, str, str, str]]) -> None:
    """After files are parsed again, inside caller's write: re-point pairs at the new source node ids."""
    if not (pairs := _pairs(conn)):
        return
    sql = "SELECT node_id FROM code_nodes WHERE repo_id = ? AND rel_path = ? AND kind = ? AND name = ?"
    found = {old: row[0] for old, key in sources.items() if (row := conn.execute(sql, key).fetchone())}
    _pairs(conn, [(found[p[0]], *p[1:]) for p in pairs if p[0] in found])


def reapply_pairs(conn: sqlite3.Connection) -> int:
    """After a re-resolve, inside caller's write: re-apply surviving Mapper pairs and drop stale ones."""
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
