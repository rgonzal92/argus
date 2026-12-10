"""map sync: index changed files of every source repo, then rebuild cross-file edges and pages.

Only files whose BLAKE3 hash changed are parsed. With a recorded commit, the candidates are what
`git diff` and the untracked list report; without one, the whole tree is walked.
"""

import json
import os
import re
import subprocess
import time
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path
from typing import Any

import msgspec

from argus.codemap import csharp, graphql, typescript
from argus.codemap.facts import FileFacts, file_key
from argus.codemap.impact import recompute_risk
from argus.core.config import CodemapNames, RepoConfig
from argus.core.fingerprint import content_hash
from argus.store.db import now_ms, write
from argus.store.pages import ensure_page

LANGS = {
    ".ts": "ts",
    ".tsx": "tsx",
    ".js": "js",
    ".jsx": "jsx",
    ".cs": "csharp",
    ".graphql": "graphql",
    ".gql": "graphql",
}
SKIP_DIRS = {"node_modules", "bin", "obj", "dist", "build", ".git", ".nx", "coverage", ".next", "out"}
POOL_THRESHOLD = 64
_encode = msgspec.json.Encoder().encode
_WORDS = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


class SyncReport(msgspec.Struct, frozen=True):
    parsed: int
    removed: int
    nodes: int
    edges: int
    unresolved: int
    elapsed_ms: float


class _Task(msgspec.Struct, frozen=True):
    repo_id: str
    rel: str
    path: str
    ts: typescript.TsContext


def _git(root: Path, *args: str) -> str | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=True, timeout=30
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None


def _strip_jsonc(text: str) -> str:
    text = re.sub(r'("(?:[^"\\]|\\.)*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)
    return re.sub(r",(\s*[}\]])", r"\1", text)


def ts_context(root: Path, repo_id: str, names: CodemapNames) -> typescript.TsContext:
    """Path aliases from tsconfig.json or tsconfig.base.json at the repo root."""
    for name in ("tsconfig.json", "tsconfig.base.json"):
        p = root / name
        if p.is_file():
            try:
                opts = json.loads(_strip_jsonc(p.read_text(encoding="utf-8"))).get("compilerOptions", {})
            except ValueError:
                break
            paths = tuple((k, tuple(v)) for k, v in (opts.get("paths") or {}).items())
            return typescript.TsContext(
                repo_id=repo_id, root=str(root), base_url=opts.get("baseUrl", "."), aliases=paths, names=names
            )
    return typescript.TsContext(repo_id=repo_id, root=str(root), names=names)


def _parse(task: _Task) -> tuple[str, str, str, str, FileFacts]:
    data = Path(task.path).read_bytes()
    text = data.decode("utf-8", errors="replace")
    lang = LANGS[os.path.splitext(task.rel)[1]]
    if lang == "csharp":
        facts = csharp.extract(text, task.rel, file_key(task.repo_id, task.rel))
    elif lang == "graphql":
        facts = _graphql_facts(text)
    else:
        facts = typescript.extract(text, task.rel, task.ts)
    return task.repo_id, task.rel, content_hash(data), lang, facts


def _graphql_facts(text: str) -> FileFacts:
    facts = FileFacts(nodes=[], unresolved=[])
    doc = graphql.parse(text)
    for op in doc.operations:
        typescript.add_operation(facts, op)
    for inp in doc.inputs:
        v = facts.node("validator", inp.name, inp.line)
        for field, typ in inp.fields.items():
            if typ.endswith("!"):
                v.constraints.append((field, "required", ""))
            if typ.strip("[]!") in doc.enums:
                v.constraints.append((field, "enum", "|".join(doc.enums[typ.strip("[]!")])))
    return facts


def _walk(root: Path) -> set[str]:
    out = set()
    for d, dirs, files in os.walk(root):
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        out |= {os.path.relpath(os.path.join(d, f), root) for f in files if os.path.splitext(f)[1] in LANGS}
    return out


def _candidates(root: Path, since_sha: str | None) -> set[str] | None:
    """Changed paths since a commit (committed, uncommitted and untracked), or None to walk everything."""
    if not since_sha:
        return None
    diff = _git(root, "diff", "--name-only", "--relative", since_sha, "--", ".")
    untracked = _git(root, "ls-files", "--others", "--exclude-standard", "--", ".")
    if diff is None or untracked is None:
        return None
    return {p for p in (diff + untracked).splitlines() if p and os.path.splitext(p)[1] in LANGS}


def _terms(name: str) -> str:
    return " ".join(w.lower() for w in _WORDS.findall(name)) or name.lower()


def sync(
    conn: Any,
    repos: Sequence[RepoConfig],
    base: Path,
    names: CodemapNames | None = None,
    *,
    full: bool = False,
) -> SyncReport:
    """Index every configured repo. `base` is the folder relative repo roots are taken from."""
    t0 = time.perf_counter()
    names = names or CodemapNames()
    tasks: list[_Task] = []
    removed: list[tuple[str, str]] = []
    heads: dict[str, str | None] = {}
    for repo in repos:
        root = (base / repo.root).resolve()
        row = conn.execute("SELECT head_sha FROM repos WHERE repo_id = ?", (repo.id,)).fetchone()
        heads[repo.id] = (_git(root, "rev-parse", "HEAD") or "").strip() or None
        indexed = dict(
            conn.execute("SELECT rel_path, blake3_hash FROM indexed_files WHERE repo_id = ?", (repo.id,)).fetchall()
        )
        cands = None if full or row is None else _candidates(root, row[0])
        if cands is None:
            present = _walk(root)
            removed += [(repo.id, p) for p in indexed if p not in present]
        else:
            present = {p for p in cands if (root / p).is_file()}
            removed += [(repo.id, p) for p in cands - present if p in indexed]
        ctx = ts_context(root, repo.id, names)
        for rel in sorted(present):
            path = root / rel
            if indexed.get(rel) != content_hash(path.read_bytes()):
                tasks.append(_Task(repo_id=repo.id, rel=rel, path=str(path), ts=ctx))
        with write(conn):
            conn.execute(
                "INSERT INTO repos(repo_id, root, role, service_name) VALUES (?,?,?,?)"
                " ON CONFLICT(repo_id) DO UPDATE SET root = excluded.root, role = excluded.role,"
                " service_name = excluded.service_name",
                (repo.id, str(root), repo.role, repo.service_name),
            )
    if len(tasks) >= POOL_THRESHOLD:
        with ProcessPoolExecutor(mp_context=get_context("forkserver")) as pool:
            results = list(pool.map(_parse, tasks, chunksize=16))
    else:
        results = [_parse(t) for t in tasks]
    changed = bool(results or removed)
    with write(conn):
        for repo_id, rel in removed + [(r[0], r[1]) for r in results]:
            conn.execute("DELETE FROM indexed_files WHERE repo_id = ? AND rel_path = ?", (repo_id, rel))
        ts = now_ms()
        for repo_id, rel, digest, lang, facts in results:
            conn.execute(
                "INSERT INTO indexed_files(repo_id, rel_path, blake3_hash, lang, last_synced_ms) VALUES (?,?,?,?,?)",
                (repo_id, rel, digest, lang, ts),
            )
            _insert_nodes(conn, repo_id, rel, facts)
        if changed:
            resolve_all(conn)
            sync_pages(conn)
        for repo in repos:
            conn.execute(
                "UPDATE repos SET head_sha = ?, last_synced_ms = ? WHERE repo_id = ?", (heads[repo.id], ts, repo.id)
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
        parsed=len(results),
        removed=len(removed),
        nodes=counts[0],
        edges=counts[1],
        unresolved=counts[2],
        elapsed_ms=round((time.perf_counter() - t0) * 1000, 2),
    )


def _insert_nodes(conn: Any, repo_id: str, rel: str, facts: FileFacts) -> None:
    for i, n in enumerate(facts.nodes):
        attrs = dict(n.attrs, refs=n.refs)
        if i == 0 and facts.unresolved:
            attrs["unresolved"] = facts.unresolved
        cur = conn.execute(
            "INSERT INTO code_nodes(repo_id, rel_path, kind, name, terms, line, attrs) VALUES (?,?,?,?,?,?,?)",
            (repo_id, rel, n.kind, n.name, _terms(n.name), n.line, _encode(attrs).decode()),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO schema_constraints(node_id, field, rule, value) VALUES (?,?,?,?)",
            [(cur.lastrowid, *c) for c in n.constraints],
        )


def resolve_all(conn: Any) -> tuple[int, int]:
    """Rebuild code_edges and unresolved_edges from the refs stored on every node."""
    rows = conn.execute("SELECT node_id, repo_id, rel_path, kind, name, attrs FROM code_nodes").fetchall()
    by: dict[tuple[str, ...], list[int]] = {}

    def add(key: tuple[str, ...], node_id: int) -> None:
        by.setdefault(key, []).append(node_id)

    nodes = []
    for node_id, repo_id, rel, kind, name, raw in rows:
        a = json.loads(raw or "{}")
        fk = file_key(repo_id, rel)
        nodes.append((node_id, kind, name, a))
        add(("node", fk, kind, name), node_id)
        add((kind, name), node_id)
        if kind == "component":
            add(("comp", fk, name), node_id)
            if a.get("default"):
                add(("comp", fk, "default"), node_id)
        for attr, tag in (
            ("const", "opconst"),
            ("fn", "fn"),
            ("rest", "rest"),
            ("graphql_field", "gqlfield"),
            ("cs_method", "csclient"),
            ("command", "cmd"),
            ("target", "validatorfor"),
        ):
            if a.get(attr) and (attr != "const" or kind == "operation"):
                add((tag, fk, a[attr]) if tag in ("opconst", "fn") else (tag, a[attr]), node_id)
    edges: set[tuple[int, int, str, str]] = set()
    unresolved: list[tuple[int, str, str, str]] = []
    for node_id, kind, name, a in nodes:
        for edge_kind, target, variant in a.get("refs", []):
            soft = target.startswith("?")
            tag, _, rest = target.lstrip("?").partition(":")
            key: tuple[str, ...]
            if tag == "node":  # node:<file>#<kind>#<name>
                f, k, sym = rest.split("#", 2)
                key = ("node", f, k, sym)
            elif tag in ("comp", "opconst", "fn"):  # <tag>:<file>#<symbol>
                fk, _, sym = rest.rpartition("#")
                key = (tag, fk, sym)
            elif tag in ("op", "store", "input"):
                key = ({"op": "operation", "store": "store", "input": "validator"}[tag], rest)
            else:
                key = (tag, rest)
            dsts = [d for d in by.get(key, []) if d != node_id]
            edges |= {(node_id, d, edge_kind, variant) for d in dsts}
            if not dsts and not soft:
                unresolved.append((node_id, edge_kind, target, "other"))
        for text, reason in a.get("unresolved", []):
            unresolved.append((node_id, "imports", text, reason))
        if kind == "route" and not name.endswith("/*"):  # descendant routes render inside a splat route
            for splat_id, s_kind, s_name, _ in nodes:
                if s_kind == "route" and s_name.endswith("/*") and (name + "/").startswith(s_name[:-1]):
                    edges.add((node_id, splat_id, "renders", ""))
    conn.execute("DELETE FROM code_edges")
    conn.execute("DELETE FROM unresolved_edges")
    conn.executemany("INSERT OR IGNORE INTO code_edges(src, dst, kind, variant) VALUES (?,?,?,?)", sorted(edges))
    conn.executemany("INSERT INTO unresolved_edges(src, kind, target_text, reason) VALUES (?,?,?,?)", unresolved)
    return len(edges), len(unresolved)


def sync_pages(conn: Any) -> None:
    """Every concrete route is a page. Splat routes are containers, not pages."""
    for node_id, name in conn.execute("SELECT node_id, name FROM code_nodes WHERE kind = 'route'").fetchall():
        if "*" not in name:
            conn.execute(
                "INSERT OR IGNORE INTO page_nodes(page_id, node_id) VALUES (?,?)", (ensure_page(conn, name), node_id)
            )


def churn(conn: Any, days: int = 30) -> dict[tuple[str, str], int]:
    """Commits touching each indexed file in the last `days` days."""
    out: dict[tuple[str, str], int] = {}
    for repo_id, root in conn.execute("SELECT repo_id, root FROM repos").fetchall():
        log = _git(Path(root), "log", f"--since={days}.days.ago", "--name-only", "--format=", "--relative", "--", ".")
        for line in (log or "").splitlines():
            if line:
                out[(repo_id, line)] = out.get((repo_id, line), 0) + 1
    return out
