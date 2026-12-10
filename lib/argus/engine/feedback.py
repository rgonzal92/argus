"""`feedback analyze` and `admin clean-diag` (spec 4.1, roadmap 3.F), the successors of v1's plugin-log.

analyze() counts, since a time, what made Runs cost more than they should: locator heals, failed macro replays,
expired leases, BLOCKED pages, requests the network layer refused, and the token ledger with the pre-pass savings.
render() turns that into a few short hints. clean_diag() is what may leave the laptop: integer counts under the
keys of core.allowlists.CLEAN_DIAG_KEYS and nothing else, so no path, name, host or text can cross the clean-room."""

import json
import os
import re
import sqlite3
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path

from argus.core.allowlists import CLEAN_DIAG_KEYS, DETECTED_PACKAGES
from argus.core.models import Struct
from argus.store import events

TOP = 3  # names per hint
# A dependency name that means the package is used, per DETECTED_PACKAGES entry.
_PACKAGES = {
    "zustand": re.compile(r"zustand"),
    "redux": re.compile(r"redux|react-redux|@reduxjs/toolkit"),
    "zod": re.compile(r"zod"),
    "openapi": re.compile(r".*openapi.*"),
}
_DEPENDENCY_FIELDS = ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies")
_MAP_COUNTS = (
    "SELECT (SELECT count(*) FROM indexed_files), (SELECT count(*) FROM code_nodes),"
    " (SELECT count(*) FROM code_edges), (SELECT count(*) FROM unresolved_edges)"
)


class Report(Struct, frozen=True):
    since_ms: int
    heals: int
    a11y_regressions: int  # heals that lost the role-and-name anchor
    heals_by_intent: dict[str, int]
    macro_failures: dict[str, int]  # failed replays by macro name
    lease_expiries: int
    blocked_pages: int  # in Runs touched since since_ms
    net_blocked: dict[str, int]  # refused requests by guard rule
    tokens: dict[str, int]  # estimated tokens by token_ledger kind; prepass_saved is the pre-pass savings


def analyze(conn: sqlite3.Connection, since_ms: int) -> Report:
    def of(kind: str) -> list[dict[str, object]]:
        return [dict(e.payload) for e in events.of_type(conn, kind, since_ms=since_ms)]

    heals = of("locator.healed")
    blocked = conn.execute(
        "SELECT count(*) FROM run_pages rp JOIN runs r ON r.run_id = rp.run_id"
        " WHERE rp.status = 'BLOCKED' AND r.updated_ms >= ?",
        (since_ms,),
    ).fetchone()[0]
    return Report(
        since_ms=since_ms,
        heals=len(heals),
        a11y_regressions=sum(p.get("a11y_regressed") is True for p in heals),
        heals_by_intent=dict(Counter(str(p.get("intent")) for p in heals)),
        macro_failures=dict(Counter(str(p.get("name")) for p in of("macro.replayed") if p.get("ok") is False)),
        lease_expiries=len(of("lease.expired")),
        blocked_pages=int(blocked),
        net_blocked=dict(Counter(str(p.get("rule")) for p in of("net.blocked"))),
        tokens={t.kind.value: t.est_tokens for t in events.token_totals(conn, since_ms)},
    )


def _top(counts: Mapping[str, int]) -> str:
    return ", ".join(f"{name} ({n})" for name, n in Counter(counts).most_common(TOP))


def _n(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def render(r: Report) -> str:
    """At most one line per finding, most actionable first, and the token line last."""
    hints = []
    if r.heals:
        heals = f"{_n(r.heals, 'locator heal')} ({r.a11y_regressions} lost role and name)"
        hints.append(f"{heals}, most on {_top(r.heals_by_intent)}: ask for a stable data-testid there.")
    for name, n in Counter(r.macro_failures).most_common(TOP):
        hints.append(f"Macro {name!r} failed {n} times: re-record it (nav heal) or drop it.")
    if r.lease_expiries:
        hints.append(f"{_n(r.lease_expiries, 'lease')} expired: explorers overran 180 s; split heavy pages up.")
    if r.blocked_pages:
        hints.append(f"{_n(r.blocked_pages, 'page')} BLOCKED after two attempts: check by hand.")
    if r.net_blocked:
        n = sum(r.net_blocked.values())
        hints.append(
            f"{_n(n, 'request')} refused by the network guard, by rule {_top(r.net_blocked)}: allow if legitimate."
        )
    if not hints:
        return "Nothing to tune: no heals, failures, expiries or blocks."
    saved = r.tokens.get("prepass_saved", 0)
    spent = sum(v for k, v in r.tokens.items() if k != "prepass_saved")
    share = f" ({100 * saved // (spent + saved)}%)" if spent + saved else ""
    hints.append(f"Tokens: {spent:,} spent, {saved:,} saved by the pre-pass{share}.")
    return "\n".join(hints)


def clean_diag(conn: sqlite3.Connection, rule_counts: Mapping[str, int], repos: Sequence[Path]) -> dict[str, int]:
    """Allowlisted integer counts: the caller's rule and guard counts (unknown keys dropped, a value that is not a
    non-negative int refused), package detection from the repos' package.json files as 0/1, and code-map totals."""
    out: dict[str, int] = {}
    for key, value in rule_counts.items():
        if key not in CLEAN_DIAG_KEYS:
            continue
        if type(value) is not int:
            raise TypeError(f"{key}: clean-diag values are integers")
        if value < 0:
            raise ValueError(f"{key}: clean-diag counts are not negative")
        out[key] = value
    deps = {name for repo in repos for name in _dependencies(repo)}
    for package in DETECTED_PACKAGES:
        out[f"package.{package}"] = int(any(_PACKAGES[package].fullmatch(d) for d in deps))
    files, nodes, edges, unresolved = conn.execute(_MAP_COUNTS).fetchone()
    out |= {"map.files": files, "map.nodes": nodes, "map.edges": edges, "map.unresolved_edges": unresolved}
    return {k: int(v) for k, v in out.items() if k in CLEAN_DIAG_KEYS}


def _dependencies(repo: Path) -> Iterator[str]:
    """Dependency names declared by every package.json under the repo, outside node_modules and dot directories.
    Unreadable or malformed files are skipped."""
    for top, dirs, files in os.walk(repo):
        dirs[:] = [d for d in dirs if d != "node_modules" and not d.startswith(".")]
        if "package.json" not in files:
            continue
        try:
            doc = json.loads((Path(top) / "package.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for field in _DEPENDENCY_FIELDS:
            section = doc.get(field) if isinstance(doc, dict) else None
            yield from section if isinstance(section, dict) else ()
