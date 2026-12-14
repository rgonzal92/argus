"""Validate the Mapper's source references against the local index."""

import math
import re
import sqlite3
from pathlib import Path
from typing import Literal

import msgspec

from argus.codemap import impact, outcomes, sync
from argus.codemap.facts import file_key
from argus.codemap.sources import git, regular
from argus.core.config import WorkspaceConfig
from argus.core.fingerprint import content_hash
from argus.core.models import Struct, encode_json, ticket_result
from argus.core.sanitize import for_model, mask
from argus.store import db, research


def refresh(conn: sqlite3.Connection, config: WorkspaceConfig, workspace: Path) -> None:
    """An automatic refresh must never drop a repo or replace an unavailable checkout with an empty map."""
    repos = config.source_repos
    absent = {r.id for r in repos if not (workspace / r.root).is_dir()}
    indexed = {row[0] for row in conn.execute("SELECT repo_id FROM repos")}
    removed = indexed - {r.id for r in repos}
    if absent or removed:
        with db.write(conn):
            conn.executemany("UPDATE repos SET head_sha=NULL WHERE repo_id=?", [(r,) for r in absent | removed])
    if repos:
        sync.sync(conn, repos, workspace, config.codemap.names, unavailable=absent | removed)


class ToolDenial(Struct, frozen=True):
    tool: Literal["Bash", "Read", "Grep", "Glob"]
    reason: str = ""


class MapperReport(Struct, frozen=True):
    facts: list[object]
    tool_denials: tuple[ToolDenial, ...]


class Fact(Struct, frozen=True):
    kind: Literal["rule", "data", "route", "tenant", "independent"]
    note: str
    sources: tuple[tuple[str, str, int], ...]
    ac: str = ""
    agency: research.Agency | None = None
    serving: research.Serving | None = None
    settings: tuple[str, ...] = ()
    screen: str = ""
    field: str = ""


RENDERERS = """SELECT p.route_pattern,r.repo_id,r.rel_path,r.line,c.repo_id,c.rel_path,c.line,c.name
    FROM pages p JOIN page_nodes USING(page_id) JOIN code_nodes r USING(node_id)
    JOIN code_edges e ON e.src=r.node_id AND e.kind IN ('imports','renders')
    JOIN code_nodes c ON c.node_id=e.dst AND c.kind='component' WHERE r.kind='route'"""


def static_screen(conn: sqlite3.Connection, f: Fact, goal: str, lines: list[str]) -> dict[str, str]:
    """Only a complete static render of the literal under test can waive setting reads."""
    cited = dict(zip(sorted(set(f.sources)), lines, strict=True))
    for route, repo, path, line, ui, file, start, name in conn.execute(RENDERERS):
        renderer = cited.get((ui, file, start), "")
        if (
            (repo, path, line) in cited
            and (
                m := re.fullmatch(
                    r"\s*(?:export\s+)?const\s+"
                    + re.escape(name)
                    + r"\s*=\s*\(\s*\)\s*=>\s*<([a-z]\w*)>([^<>{}]+)</\1>\s*;?\s*",
                    renderer,
                )
            )
            and m[2].strip()
            and ticket_result(goal, m[2].strip())
        ):
            return {"static": str(route), "literal": m[2].strip()}
    raise ValueError("Cite the route and its static renderer. Otherwise supply a rule and current values.")


def validate(conn: sqlite3.Connection, value: object, criteria: dict[str, str], ticket: str) -> list[tuple[str, ...]]:
    f = msgspec.convert(value, Fact)
    assert isinstance(value, dict)
    if not f.sources or any(not repo or not path or line < 1 for repo, path, line in f.sources):
        raise ValueError("Supply sources as [[repo id, relative path, one-based line], ...]")
    if not f.note.strip() or len(f.note) > 500 or mask(f.note) != f.note:
        raise ValueError("Supply a non-sensitive note of 1 to 500 characters")
    tenant = f.kind == "tenant"
    if tenant and ("ac" in value or not f.agency):
        raise ValueError("Omit ac and supply agency storage and identifying request")
    if not tenant and (not f.ac or f.ac not in criteria):
        raise ValueError("Unknown criterion. Use the exact ac from hydration")
    if not tenant and "agency" in value:
        raise ValueError("Only tenant facts take agency")
    if f.kind != "route" and "serving" in value:
        raise ValueError("Only route facts take serving")
    if f.kind != "rule" and value.keys() & {"settings", "field", "screen"}:
        raise ValueError("Only rule facts take settings, field or screen")
    if f.kind == "route":
        declarations = conn.execute(
            """SELECT repo_id,rel_path,line FROM pages JOIN page_nodes USING(page_id)
                JOIN code_nodes USING(node_id) WHERE route_pattern=? AND kind='route'""",
            (f.note,),
        )
        if not any(tuple(row) in f.sources for row in declarations):
            raise ValueError("Cite the indexed route declaration for that pattern")
        if (
            f.serving
            and f.serving.mode == "overlay"
            and not any(
                (ui, file, at) in f.sources
                for route, _, _, _, ui, file, _, name in conn.execute(RENDERERS)
                if route == f.note
                for (at,) in conn.execute(
                    "SELECT line FROM code_nodes WHERE kind='overlay' AND repo_id=? AND rel_path=? AND name LIKE ?",
                    (ui, file, name + ".%"),
                )
            )
        ):
            raise ValueError("Cite an overlay rendered by this route")
    sources: list[tuple[str, str, int, str, str]] = []
    lines = []
    files: dict[tuple[str, str], bytes] = {}
    for repo, path, line in sorted(set(f.sources)):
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
        files[repo, path] = data
        text = data.splitlines()[line - 1].decode(errors="replace")
        if not text.strip() or text.lstrip().startswith(("//", "/*", "*", "<!--")):
            raise ValueError("Cite executable source. Skip blank lines and comments")
        lines.append(text)
        sources.append((repo, path, line, sha, digest))
    src = encode_json(sources).decode()
    evidence = "".join(
        ("\n" if i and sources[i - 1][:3] == (repo, path, line - 1) else "\n;\n") + text
        for i, ((repo, path, line, *_), text) in enumerate(zip(sources, lines, strict=True))
    )
    if tenant and (a := f.agency):
        validate_agency(a, evidence)
        if a.operation:
            field = re.escape(a.field)
            argument = r"(?=\s*[(\{])" if a.header else rf"\s*\([^);]*\b{field}\s*:\s*\${field}\b"
            roots = re.findall(
                r"\bquery\s+" + re.escape(a.operation) + r"\s*(?:\([^);]*\))?\s*\{\s*(\w+)" + argument, evidence
            )
            if len(set(roots)) != 1 or (a.root and a.root != roots[0]):
                raise ValueError("Cite the selected GraphQL operation and its root field")
            a = msgspec.structs.replace(a, root=roots[0])
        return [(research.scope(""), "tenant", encode_json(a).decode(), src, "{}")]
    if any(
        not re.fullmatch(r"[\w. -]+", k)
        or not re.search(r"(?<!\w)" + re.escape(k) + r"(?!\w)", evidence)
        or mask(k) != k
        for k in f.settings
    ):
        raise ValueError("Cite each setting name in the rule")
    route = f.serving or research.Serving()
    if route.marker:
        raise ValueError("Overlay identity must come from the renderer")
    if route.mode == "overlay":
        markers = re.findall(r"<(?:Dialog|Modal|Popover)\b[^>]*>\s*([^<>{}]+?)\s*</", evidence)
        if len(markers) != 1:
            raise ValueError("Cite one literal overlay heading")
        route = msgspec.structs.replace(route, marker=research.scope(markers[0]))
    settings = sorted(set(f.settings).union(re.findall(r"\bsettings\??\.(\w+)", evidence)))
    record_settings = sorted(set(re.findall(r"\b\w+\??\.settings\??\.(\w+)", evidence)))
    detail = encode_json(
        {"settings": settings, "record_settings": record_settings} if f.kind == "rule" else route
    ).decode()
    if f.kind == "rule":
        matches: list[dict[str, object]] = []
        linked = False
        for pattern, _, _, _, ui, file, start, name in conn.execute(RENDERERS):
            if (f.screen and f.screen != pattern) or (ui, file) not in files:
                continue
            cited = {n for r, p, n in f.sources if (r, p) == (ui, file)}
            linked |= start in cited
            matches.extend(
                row | {"screen": pattern}
                for row in outcomes.rendered(files[ui, file], file, cited, start, name, f.field)
            )
        if len(matches) == 1:
            detail = encode_json(matches[0]).decode()
        elif f.screen or f.field or not linked or f.settings:
            raise ValueError("Cite one rule on its rendering screen and field")
    if f.kind == "independent":
        detail = encode_json(static_screen(conn, f, criteria[f.ac], lines)).decode()
    rows: list[tuple[str, ...]] = [
        (
            research.scope(research.criterion(ticket, f.ac, criteria[f.ac])),
            f.kind,
            f.note,
            src,
            detail,
        )
    ]
    if f.kind == "route":
        if (
            route.groups
            or (route.mode in ("popup", "frame", "overlay") and not route.entry)
            or (route.mode == "module" and not route.mount)
            or (route.mount and not re.fullmatch(r"/[\w/-]+", route.mount))
            or route.mount.startswith("//")
            or any(
                not re.fullmatch(r"\?[a-zA-Z]\w*", k)
                or re.search("secret|auth|token|password|key", k, re.I)
                or not set(vals)
                <= {
                    value
                    for pattern, _, _, _, ui, file, start, name in conn.execute(RENDERERS)
                    if pattern == f.note and (ui, file) in files
                    for value in outcomes.selectors(
                        files[ui, file], file, {n for r, p, n in f.sources if (r, p) == (ui, file)}, start, name, k[1:]
                    )
                }
                for k, vals in route.tabs.items()
                if k.startswith("?")
            )
            or not ({k for k in route.tabs if not k.startswith("?")} | route.entities.keys())
            <= {p[1:] for p in f.note.split("/") if p.startswith(":")}
            or route.tabs.keys() & route.entities.keys()
            or any(
                not vs or any(not re.fullmatch(r"[\w.-]+", v) or v in (".", "..") for v in vs)
                for vs in route.tabs.values()
            )
            or math.prod(map(len, route.tabs.values())) > 256
            or any(
                not v or not re.search(r"(?<![\w.-])" + re.escape(v) + r"(?![\w.-])", evidence)
                for v in [
                    *route.entities.values(),
                    *(v for vals in route.tabs.values() for v in vals),
                    *filter(None, (route.entry, route.mount)),
                ]
            )
        ):
            raise ValueError("Cite serving path, entry, entity kinds and allowed tabs")
        if not f.serving:
            return rows
        rows.append(
            (
                research.scope("route:" + f.note),
                "serving",
                encode_json(msgspec.structs.replace(route, alternative="")).decode(),
                src,
                "{}",
            )
        )
    return rows


def validate_agency(a: research.Agency, evidence: str) -> None:
    key = re.escape(a.key)
    if a.user_key:
        if not re.fullmatch(r"[\w.-]+", a.user_key) or not re.search(
            r"\buser(?:Id|Key)?\s*=\s*localStorage\.getItem\(['\"]" + re.escape(a.user_key) + r"['\"]\)", evidence
        ):
            raise ValueError("Cite signed-in user key derivation")
        key = key.replace(re.escape("{user}"), r"\$\{user(?:Id|Key)?\}")
    arg = r"['\"\x60]" + key + r"['\"\x60]"
    if aliases := re.findall(r"\bconst\s+(\w+)\s*=\s*" + arg, evidence):
        arg = "(?:" + arg + "|" + "|".join(aliases) + ")"
    reads = re.findall(r"\b(sessionStorage|localStorage)\.getItem\(\s*" + arg + r"\s*\)", evidence)
    if (
        not a.storage
        or tuple(dict.fromkeys(reads)) != a.storage
        or not re.fullmatch(r"[\w.:-]+(?:\{user\})?", a.key)
        or bool(a.user_key) != ("{user}" in a.key)
        or not re.search("agency|tenant|org", a.key, re.I)
        or re.search("auth|password|token|secret|session", a.key, re.I)
        or not re.fullmatch(r"/[\w/-]+", a.path)
        or not re.search(re.escape(a.path) + r"(?![\w/-])", evidence)
        or not re.fullmatch(r"[\w-]+", a.field)
        or any(
            v and not re.search(r"(?<![\w-])" + re.escape(v) + r"(?![\w-])", evidence)
            for v in (a.field, a.operation, a.header, a.subscription)
        )
        or not re.search("agency|tenant|org", a.field, re.I)
        or any(not re.search(r"\b" + s + r"\.setItem\(\s*" + arg + r"\s*,", evidence) for s in a.storage)
    ):
        raise ValueError("Cite active agency reads in precedence order, persistence and identifying request")


def save(conn: sqlite3.Connection, raw: str | list[object], criteria: dict[str, str], ticket: str = "") -> list[str]:
    with db.write(conn):
        return _save(
            conn, msgspec.json.decode(raw, type=list[object]) if isinstance(raw, str) else raw, criteria, ticket
        )


def _save(conn: sqlite3.Connection, items: list[object], criteria: dict[str, str], ticket: str) -> list[str]:
    rows = []
    errors = []
    known = research.servings(conn)
    for i, value in enumerate(items, 1):
        try:
            additions = validate(conn, value, criteria, ticket)
            key, kind, note, *_ = additions[-1]
            if kind == "serving":
                row = msgspec.json.decode(note, type=research.Serving)
                known[key] = prior.merge(row) if (prior := known.get(key)) else row
            rows.extend(additions)
        except msgspec.ValidationError as e:
            # Unexpected keys and enum values are untrusted. Keep only schema names and type diagnostics.
            reason, *location = str(e).rsplit(" - at ", 1)
            if reason.startswith("Invalid enum"):
                reason = "Unsupported value"
            elif "unknown field" in reason:
                reason = "Unexpected field"
                location = []
            errors.append(" ".join([f"#{i}", *location, reason]))
        except (ValueError, OSError) as e:
            errors.append(f"#{i} " + (str(e) if type(e) is ValueError else "Source unavailable. Refresh the map."))
    if errors and not rows:
        raise ValueError(f"0 accepted, {len(errors)} rejected. See `argus run plan --help`.\n" + "\n".join(errors))
    for key, kind, _, _, detail in rows:
        if kind == "rule" and '"screen"' in detail:
            conn.execute(
                """DELETE FROM research WHERE scope=? AND kind='rule'
                AND details->>'screen' = json_extract(?, '$.screen')
                AND details->>'field' = json_extract(?, '$.field')""",
                (key, detail, detail),
            )
    # A correction may contain only the rejected entries. Preserve the other current dependencies.
    conn.executemany("DELETE FROM research WHERE scope=? AND kind=?", [(s, k) for s, k, *_ in rows if k == "tenant"])
    conn.executemany(
        f"DELETE FROM research WHERE scope=? AND kind=? AND note=? AND details=? AND {research.STALE}",
        [(s, k, n, d) for s, k, n, _, d in rows],
    )
    conn.executemany("INSERT OR REPLACE INTO research VALUES (?,?,?,?,?)", rows)
    return errors


def find(conn: sqlite3.Connection, term: str) -> str:
    """Only return indexed anchors. Source reads still pass the normal file guard."""
    words = set(re.findall(r"\w+", term.lower()))
    ranked = {n: i for i, (n, _) in enumerate(impact.search_nodes(conn, term, limit=150))}
    ticket = conn.execute("SELECT ticket_key FROM runs WHERE status='HYDRATED' ORDER BY id DESC LIMIT 1").fetchone()
    touched = impact.MapFacts(conn).touched_files(ticket[0]) if ticket and ticket[0] else set()
    hits = []
    for repo, path, line, kind, name, sha, node in conn.execute(
        """SELECT f.repo_id,f.rel_path,coalesce(n.line,1),coalesce(n.kind,'file'),coalesce(n.name,''),
        p.head_sha,n.node_id
        FROM indexed_files f JOIN repos p USING(repo_id) LEFT JOIN code_nodes n USING(repo_id,rel_path)
        WHERE p.head_sha IS NOT NULL"""
    ):
        matches = sum(w in (name + " " + path).lower() for w in words)
        if matches or node in ranked:
            hits.append(
                (
                    (file_key(repo, path) not in (touched or ()), -matches, ranked.get(node, 999)),
                    (repo, path, line, kind, name, sha),
                )
            )
    rows = [row for _, row in sorted(hits)[:30]]
    return for_model(
        "\n".join(f"{repo}:{path}:{line}@{sha} {kind} {name}" for repo, path, line, kind, name, sha in rows), 1500
    )
