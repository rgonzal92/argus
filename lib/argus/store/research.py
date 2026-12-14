"""Source-backed facts. Live observations belong to the lease, never this cache."""

import json
import re
import sqlite3
from itertools import product
from pathlib import Path
from typing import Any, Literal, cast

import msgspec

from argus.core.fingerprint import content_hash
from argus.core.fingerprint import scope as scope
from argus.core.models import Obligation, Struct, mount_prefix
from argus.store.fs import git, regular


class Agency(Struct, frozen=True):
    storage: tuple[Literal["sessionStorage", "localStorage"], ...]
    key: str
    path: str
    field: str
    user_key: str = ""
    operation: str = ""
    root: str = ""
    header: str = ""
    subscription: str = ""


class Serving(Struct, frozen=True):
    mode: Literal["shell", "module", "popup", "frame", "overlay"] = "shell"
    entry: str = ""
    mount: str = ""
    tabs: dict[str, tuple[str, ...]] = msgspec.field(default_factory=dict)
    entities: dict[str, str] = msgspec.field(default_factory=dict)
    alternative: str = ""
    marker: str = ""
    groups: tuple[dict[str, tuple[str, ...]], ...] = ()

    @property
    def indirect(self) -> bool:
        return self.mode in ("frame", "overlay", "popup")

    def allows(self, fields: dict[str, str]) -> bool:
        return any(all(fields.get(k) in vals for k, vals in group.items()) for group in self.groups or (self.tabs,))

    def prefix(self, route: str) -> str:
        return mount_prefix(self.mount, route)

    def merge(self, other: "Serving") -> "Serving":
        if self.tabs.keys() != other.tabs.keys() or self != msgspec.structs.replace(
            other, tabs=self.tabs, groups=self.groups
        ):
            raise ValueError("Conflicting route mode, entry or parameters")
        return msgspec.structs.replace(
            self,
            groups=(*(self.groups or (self.tabs,)), other.tabs),
            tabs={k: tuple(dict.fromkeys(v + other.tabs[k])) for k, v in self.tabs.items()},
        )


def criterion(ticket: str | None, ref: str, text: str) -> str:
    return json.dumps([ticket, ref.split("@")[0], text]) if ticket else text


def key(conn: sqlite3.Connection, run_id: str, ref: str, text: str) -> str:
    return criterion(conn.execute("SELECT ticket_key FROM runs WHERE run_id=?", (run_id,)).fetchone()[0], ref, text)


def live(conn: sqlite3.Connection, run_id: str | None) -> str:
    row = conn.execute(
        """SELECT r.build,i.agency,r.tenant FROM runs r LEFT JOIN investigation i USING(run_id)
    WHERE r.run_id=?""",
        (run_id,),
    ).fetchone()
    return scope(json.dumps(["v3", row[1] or run_id, row[0] or run_id, row[2]])) if row else ""


def issue(conn: sqlite3.Connection, run_id: str) -> str:
    row = conn.execute("SELECT blocked FROM investigation WHERE run_id=?", (run_id,)).fetchone()
    return (row and row[0]) or ""


_BUILD = "Build: "


def blocks(conn: sqlite3.Connection, run_id: str) -> tuple[str, str]:
    """Build and tenant reasons. Older Runs have just a tenant reason."""
    saved = issue(conn, run_id)
    if saved.startswith(_BUILD):
        build, _, tenant = saved.removeprefix(_BUILD).partition("\n")
        return build, tenant
    return "", saved


def set_block(conn: sqlite3.Connection, run_id: str, *, build: str | None = None, tenant: str | None = None) -> None:
    """Reserve the first line for a Build failure. Keep any existing tenant block underneath."""
    old_build, old_tenant = blocks(conn, run_id)
    build = old_build if build is None else build
    tenant = old_tenant if tenant is None else tenant
    if (old_build, old_tenant) != (build, tenant):
        blocked = "\n".join(filter(None, (_BUILD + build if build else "", tenant)))
        conn.execute(
            """INSERT INTO investigation(run_id,blocked) VALUES(?,?)
            ON CONFLICT(run_id) DO UPDATE SET blocked=excluded.blocked""",
            (run_id, blocked or None),
        )


def agency(conn: sqlite3.Connection) -> Agency | None:
    rows = [n for k, n, _ in facts(conn, "") if k == "tenant"]
    return msgspec.json.decode(rows[0], type=Agency) if len(rows) == 1 else None


def servings(conn: sqlite3.Connection) -> dict[str, Serving | None]:
    result: dict[str, Serving | None] = {}
    for key, note, stale in conn.execute(f"SELECT scope,note,{STALE} FROM research WHERE kind='serving'"):
        if stale:
            result.setdefault(key, None)
        else:
            row = msgspec.json.decode(note, type=Serving)
            result[key] = prior.merge(row) if (prior := result.get(key)) else row
    return result


def serving(conn: sqlite3.Connection, route: str) -> Serving | None:
    return servings(conn).get(scope("route:" + route))


def screens(conn: sqlite3.Connection, text: str) -> list[tuple[str, str, str]]:
    rows = conn.execute("""SELECT note,details FROM research WHERE scope=? AND kind='route'""", (scope(text),))
    groups: dict[tuple[str, str], set[str]] = {}
    for route, detail in rows:
        serving = msgspec.json.decode(detail, type=Serving)
        for combo in product(*serving.tabs.values()):
            params = json.dumps(dict(zip(serving.tabs, combo, strict=True)), sort_keys=True)
            groups.setdefault((route, params), set()).add(serving.alternative)
    # A screen is optional only when all its citations agree on the same alternative.
    return sorted(
        (route, next(iter(group)) if len(group) == 1 else "", params) for (route, params), group in groups.items()
    )


def binding(conn: sqlite3.Connection, run_id: str, ref: str) -> dict[str, str]:
    row = conn.execute("SELECT params FROM screens WHERE run_id=? AND ref=?", (run_id, ref)).fetchone()
    return json.loads(row[0]) if row else {}


STALE = """EXISTS(SELECT 1 FROM json_each(research.sources) s
    LEFT JOIN repos p ON p.repo_id=s.value->>0
    LEFT JOIN indexed_files f ON f.repo_id=p.repo_id AND f.rel_path=s.value->>1
    WHERE p.head_sha IS NOT s.value->>3 OR f.blake3_hash IS NOT s.value->>4)"""


def facts(conn: sqlite3.Connection, text: str, *, stale: bool = False) -> list[tuple[str, str, str]]:
    rows = conn.execute(f"SELECT kind,note,sources FROM research WHERE scope=? AND {STALE}=?", (scope(text), stale))
    return [(k, n, scope(src)[:12]) for k, n, src in rows]


def notes(conn: sqlite3.Connection, text: str) -> list[str]:
    return [
        f"{k}: {note if k != 'tenant' else 'startup selection'} ({source})" for k, note, source in facts(conn, text)
    ]


def settings(conn: sqlite3.Connection, text: str, *, per_record: bool = False, route: str = "") -> set[str]:
    return {
        r[0]
        for r in conn.execute(
            f"""SELECT j.value FROM research, json_each(details,?) j
        WHERE scope=? AND kind='rule' AND NOT {STALE} AND (?='' OR coalesce(details->>'screen',?)=?)""",
            ("$.record_settings" if per_record else "$.settings", scope(text), route, route, route),
        )
    }


def requires_updates(conn: sqlite3.Connection, text: str) -> bool:
    return bool(
        re.search(r"\b(live updates?|real[- ]?time|graphql subscription)\b", " ".join([text, *notes(conn, text)]), re.I)
    )


def needs_live(conn: sqlite3.Connection, text: str, assertion: str | None = None, *, route: str = "") -> bool:
    """Waiving the record search requires positive evidence for this screen, even without indexed repos."""
    kinds = {k for k, _, _ in facts(conn, text)}
    static = {
        r[0]
        for r in conn.execute(
            f"""SELECT details->>'static' FROM research WHERE scope=? AND kind='independent'
            AND details->>'literal' IS NOT NULL AND (? IS NULL OR details->>'literal'=?) AND NOT {STALE}""",
            (scope(text), assertion, assertion),
        )
    }
    return (
        "rule" in kinds
        or (bool(route) and route not in static)
        or bool(facts(conn, text, stale=True))
        or (
            bool(conn.execute("SELECT 1 FROM repos").fetchone())
            and ("route" not in kinds or any(route not in static for route, _, _ in screens(conn, text)))
        )
    )


def _evaluate(tree: list[Any], values: dict[str, str]) -> str | bool:
    op, *args = tree
    if op == "literal":
        return cast(str | bool, args[0])
    if op == "read":
        return values[args[0]]
    if op == "map":
        return _evaluate(args[0][_evaluate(args[1], values)], values)
    left = _evaluate(args[0], values)
    if op in ("===", "!=="):
        right = _evaluate(args[1], values)
        if type(right) is bool and left in ("true", "false"):
            left = left == "true"
        return (left == right) == bool(op == "===")
    if left not in (True, False, "true", "false"):
        raise ValueError
    flag = left in (True, "true")
    if op == "?":
        return _evaluate(args[1 if flag else 2], values)
    if op == "!":
        return not flag
    if op in ("&&", "||"):
        right = _evaluate(args[1], values)
        if right not in (True, False, "true", "false"):
            raise ValueError
        return all((flag, right in (True, "true"))) if op == "&&" else any((flag, right in (True, "true")))
    raise ValueError


def prediction(conn: sqlite3.Connection, text: str, route: str, rule: str, expected: str, fields: object) -> str:
    rows = [
        json.loads(r[0])
        for r in conn.execute(
            f"""SELECT details FROM research WHERE kind='rule' AND scope=? AND NOT {STALE}
        AND coalesce(details->>'screen',?)=?""",
            (scope(text), route, route),
        )
    ]
    values = {k.strip(): v.strip() for part in rule.split("|") for k, sep, v in [part.partition("=")] if sep}
    if len(rows) != 1 or not (expr := rows[0].get("expr")):
        return "unsupported setting rule or missing renderer"
    if not (field := rows[0].get("field")) or not isinstance(fields, list) or scope(field) not in fields:
        return "missing intended field"
    try:
        if set(values) == set(rows[0]["settings"]) and _evaluate(expr, values) == expected:
            return ""
    except (KeyError, ValueError, TypeError, IndexError):
        pass
    return "expected result does not follow from the source setting rule"


def api_basis(conn: sqlite3.Connection, rid: str) -> str:
    """Stable across reindexing. Follow each planned page to the API files it uses, including cycles."""
    rows = conn.execute(
        """
        WITH RECURSIVE deps(page_id,node_id) AS (
          SELECT page_id,node_id FROM run_pages JOIN page_nodes USING(page_id) WHERE run_id=?
          UNION
          SELECT page_id,dst FROM deps JOIN code_edges ON src=node_id WHERE kind<>'covers'
        )
        SELECT DISTINCT page_id,repo_id,rel_path,kind,name,blake3_hash,root FROM deps
        JOIN code_nodes USING(node_id) JOIN indexed_files USING(repo_id,rel_path)
        JOIN repos USING(repo_id)
        WHERE kind IN ('api_client','operation','handler','service','validator')
        ORDER BY 1,2,3,4,5
        """,
        (rid,),
    )
    files: dict[tuple[str, str], str | None] = {}
    basis = []
    for page, repo, path, kind, name, digest, root in rows:
        key = (repo, path)
        if key not in files:
            try:
                files[key] = content_hash((Path(root) / path).read_bytes()) if regular(Path(root), path) else None
            except OSError:
                files[key] = None
        basis.append((page, repo, path, kind, name, digest, files[key]))
    return scope(json.dumps(basis))


def basis(conn: sqlite3.Connection, o: Obligation, cache: dict[tuple[str, str], str]) -> str | None:
    """Hash current dependencies, checking each cited file and commit once per decision."""
    text = key(conn, o.run_id, o.ref, o.text)
    route = conn.execute("SELECT route_pattern FROM pages WHERE page_id=?", (o.page_id,)).fetchone()
    scopes = (scope(text), scope(""), scope("route:" + route[0]) if route else "")
    rows = []
    for kind, note, sources, details, stale in conn.execute(
        f"SELECT kind,note,sources,details,{STALE} FROM research WHERE scope IN (?,?,?) "
        "ORDER BY scope,kind,note,details",
        scopes,
    ):
        if stale:
            return None
        rows.append((kind, note, sources, details))
        for repo, path, _, sha, digest in json.loads(sources):
            try:
                if (repo, path) not in cache:
                    root = Path(conn.execute("SELECT root FROM repos WHERE repo_id=?", (repo,)).fetchone()[0])
                    if (repo, "") not in cache:
                        cache[repo, ""] = (git(root, "rev-parse", "HEAD") or "").strip()
                    cache[repo, path] = content_hash((root / path).read_bytes()) if regular(root, path) else ""
                if cache[repo, ""] != sha or cache[repo, path] != digest:
                    return None
            except OSError:
                return None
    return scope(json.dumps([rows, binding(conn, o.run_id, o.ref), live(conn, o.run_id)]))
