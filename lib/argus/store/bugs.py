"""Bug memory and the three-tier search.

Tier 1: exact fingerprint. Tier 2: the stemmed and trigram FTS5 tables, each ranked by BM25 and merged by
reciprocal rank fusion. Tier 3: MinHash rerank of the fused top 50 (first on the cut list).
"""

import re
import sqlite3
from collections.abc import Collection

import msgspec

from argus.core import minhash
from argus.core.enums import BugStatus
from argus.core.fingerprint import bug_fingerprint, normalize_route
from argus.core.ids import new_id
from argus.core.models import Bug, BugHit, BugObservation, Sighting
from argus.store.db import now_ms
from argus.store.pages import ensure_page

RRF_K = 60
CANDIDATES = 50
_WORD = re.compile(r"\w+")
_FRAGMENT = re.compile(r"[^\s\"\x00]{3,}")  # FTS5 cannot parse a NUL in a phrase


def find_by_fingerprint(conn: sqlite3.Connection, fingerprint: str) -> str | None:
    row = conn.execute("SELECT bug_id FROM bugs WHERE fingerprint = ?", (fingerprint,)).fetchone()
    return str(row[0]) if row else None


def insert_bug(
    conn: sqlite3.Connection,
    obs: BugObservation,
    *,
    status: BugStatus = BugStatus.SUSPECTED,
    build: str | None = None,
    fingerprint: str | None = None,
    page_id: int | None = None,
    ts_ms: int | None = None,
) -> str:
    """A new bug row. The caller has already checked tier 1, inside the same write transaction. The bug is on
    `page_id` when given, else on the page of the observation's normalized route."""
    ts = ts_ms or now_ms()
    bug_id = new_id("bug", ts)
    conn.execute(
        "INSERT INTO bugs(bug_id, fingerprint, page_id, title, symptom, severity, status, strikes, http_status,"
        " error_class, top_frame, endpoint, first_build, last_build, minhash, first_seen_ms, last_seen_ms)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            bug_id,
            fingerprint
            or bug_fingerprint(
                obs.route_pattern,
                obs.http_status,
                obs.top_frame,
                obs.error_class,
                title=obs.title,
                endpoint=obs.endpoint,
            ),
            page_id if page_id is not None else ensure_page(conn, normalize_route(obs.route_pattern)),
            obs.title,
            obs.symptom,
            obs.severity.value,
            status.value,
            2 if status is BugStatus.CONFIRMED else 1,
            obs.http_status,
            obs.error_class,
            obs.top_frame,
            obs.endpoint,
            build,
            build,
            minhash.signature(f"{obs.title}\n{obs.symptom}"),
            ts,
            ts,
        ),
    )
    return bug_id


def add_sighting(
    conn: sqlite3.Connection,
    bug_id: str,
    run_id: str,
    *,
    strike: int = 1,
    own_change: bool = False,
    build: str | None = None,
    tenant: str | None = None,
    trace_id: str | None = None,
    evidence_cas: str | None = None,
    ts_ms: int | None = None,
) -> bool:
    """Record a sighting and refresh the bug's last-seen fields. False when this sighting was already recorded."""
    ts = ts_ms or now_ms()
    cur = conn.execute(
        "INSERT INTO bug_sightings(bug_id, run_id, strike, own_change, build, tenant, trace_id, evidence_cas, ts_ms)"
        " VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        (bug_id, run_id, strike, int(own_change), build, tenant, trace_id, evidence_cas, ts),
    )
    if not cur.rowcount:
        conn.execute(
            "UPDATE bug_sightings SET own_change=CASE WHEN EXISTS("
            "SELECT 1 FROM decisions d WHERE d.run_id=bug_sightings.run_id AND d.bug_id=bug_sightings.bug_id "
            "AND d.answer IS NOT NULL) THEN own_change ELSE max(own_change,?) END, trace_id=coalesce(?,trace_id),"
            " evidence_cas=coalesce(?,evidence_cas),ts_ms=max(ts_ms,?) WHERE bug_id=? AND run_id=? AND strike=?",
            (int(own_change), trace_id, evidence_cas, ts, bug_id, run_id, strike),
        )
    if cur.rowcount or trace_id or evidence_cas:
        conn.execute(
            "UPDATE bugs SET last_seen_ms = max(last_seen_ms, ?), last_build = coalesce(?, last_build)"
            " WHERE bug_id = ?",
            (ts, build, bug_id),
        )
    return cur.rowcount > 0


def rebind_fingerprint(conn: sqlite3.Connection, bug_id: str, fingerprint: str) -> None:
    """An imported bug ('v1:...') takes the argus fingerprint of its first accepted re-sighting."""
    conn.execute("UPDATE bugs SET fingerprint = ? WHERE bug_id = ?", (fingerprint, bug_id))


_BUG_COLS = (
    "bug_id, fingerprint, page_id, title, symptom, severity, status, strikes, http_status, error_class, top_frame,"
    " endpoint, jira_key, first_build, last_build, fixed_build, regressed_count, first_seen_ms, last_seen_ms"
)


def _json_list(values: Collection[object]) -> str:
    return msgspec.json.encode(list(values)).decode()


def get(conn: sqlite3.Connection, bug_id: str) -> Bug | None:
    row = conn.execute(f"SELECT {_BUG_COLS} FROM bugs WHERE bug_id = ?", (bug_id,)).fetchone()
    return msgspec.convert(dict(row), Bug, strict=False) if row else None


def set_status(conn: sqlite3.Connection, bug_id: str, to: BugStatus, *, frm: Collection[BugStatus] = ()) -> bool:
    """Set the status, only from one of `frm` when given. CONFIRMED records the second strike."""
    cur = conn.execute(
        "UPDATE bugs SET status = :to, strikes = CASE WHEN :to = 'CONFIRMED' THEN max(strikes, 2) ELSE strikes END"
        " WHERE bug_id = :bug AND (:any OR status IN (SELECT value FROM json_each(:frm)))",
        {"to": to.value, "bug": bug_id, "any": not frm, "frm": _json_list([s.value for s in frm])},
    )
    return cur.rowcount == 1


def mark_regressed(conn: sqlite3.Connection, bug_id: str, *, build: str | None = None) -> bool:
    """A FIXED bug seen again: REGRESSED, counted. False when the bug is not FIXED."""
    cur = conn.execute(
        "UPDATE bugs SET status = 'REGRESSED', regressed_count = regressed_count + 1,"
        " last_build = coalesce(?, last_build) WHERE bug_id = ? AND status = 'FIXED'",
        (build, bug_id),
    )
    return cur.rowcount == 1


def set_own_change(conn: sqlite3.Connection, bug_id: str, run_id: str, own_change: bool) -> int:
    """Mark every sighting of the bug in this Run as caused, or not, by the Run's own ticket. Returns rows."""
    cur = conn.execute(
        "UPDATE bug_sightings SET own_change = ? WHERE bug_id = ? AND run_id = ?", (int(own_change), bug_id, run_id)
    )
    return cur.rowcount


def for_pages(
    conn: sqlite3.Connection, page_ids: Collection[int], *, statuses: Collection[BugStatus] = ()
) -> list[Bug]:
    """Bugs on these pages, optionally only in these statuses; most recently seen first."""
    rows = conn.execute(
        f"SELECT {_BUG_COLS} FROM bugs WHERE page_id IN (SELECT value FROM json_each(:pages))"
        " AND (:any OR status IN (SELECT value FROM json_each(:st))) ORDER BY last_seen_ms DESC, id",
        {"pages": _json_list(page_ids), "any": not statuses, "st": _json_list([s.value for s in statuses])},
    )
    return [msgspec.convert(dict(r), Bug, strict=False) for r in rows]


def run_sightings(conn: sqlite3.Connection, run_id: str) -> list[Sighting]:
    """The Run's sightings with each bug's current status, in the order they were made."""
    rows = conn.execute(
        "SELECT s.bug_id, s.run_id, s.strike, s.own_change, b.status AS bug_status, s.build, s.tenant, s.trace_id,"
        " s.evidence_cas, s.ts_ms FROM bug_sightings s JOIN bugs b USING (bug_id) WHERE s.run_id = ?"
        " ORDER BY s.ts_ms, s.bug_id, s.strike",
        (run_id,),
    )
    return [msgspec.convert(dict(r), Sighting, strict=False) for r in rows]


def sightings(conn: sqlite3.Connection, bug_id: str) -> list[Sighting]:
    """Every sighting of the bug, in every Run, oldest first."""
    rows = conn.execute(
        "SELECT s.bug_id, s.run_id, s.strike, s.own_change, b.status AS bug_status, s.build, s.tenant, s.trace_id,"
        " s.evidence_cas, s.ts_ms FROM bug_sightings s JOIN bugs b USING (bug_id) WHERE s.bug_id = ?"
        " ORDER BY s.ts_ms, s.run_id, s.strike",
        (bug_id,),
    )
    return [msgspec.convert(dict(r), Sighting, strict=False) for r in rows]


def _fts_query(terms: list[str]) -> str:
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in dict.fromkeys(terms))


def _ranked(conn: sqlite3.Connection, table: str, query: str) -> list[int]:
    if not query:
        return []
    sql = f"SELECT rowid FROM {table} WHERE {table} MATCH ? ORDER BY bm25({table}) LIMIT {CANDIDATES}"
    return [r[0] for r in conn.execute(sql, (query,))]


def search(
    conn: sqlite3.Connection,
    text: str,
    *,
    fingerprint: str | None = None,
    limit: int = 10,
    rerank: bool = True,
) -> list[BugHit]:
    hits: list[BugHit] = []
    if fingerprint:
        row = conn.execute("SELECT bug_id, title, status FROM bugs WHERE fingerprint = ?", (fingerprint,)).fetchone()
        if row:
            hits.append(BugHit(bug_id=row[0], title=row[1], status=BugStatus(row[2]), score=1.0, tier=1))
    stem = _ranked(conn, "bugs_fts_stem", _fts_query([w.lower() for w in _WORD.findall(text)]))
    tri = _ranked(conn, "bugs_fts_tri", _fts_query(_FRAGMENT.findall(text)))
    fused: dict[int, float] = {}
    for ranking in (stem, tri):
        for rank, rowid in enumerate(ranking, 1):
            fused[rowid] = fused.get(rowid, 0.0) + 1.0 / (RRF_K + rank)
    if not fused:
        return hits[:limit]
    top = sorted(fused, key=lambda r: fused[r], reverse=True)[:CANDIDATES]
    marks = ",".join("?" * len(top))
    rows = {
        r[0]: r for r in conn.execute(f"SELECT id, bug_id, title, status, minhash FROM bugs WHERE id IN ({marks})", top)
    }
    best = max(fused.values())
    query_sig = minhash.signature(text) if rerank else b""
    seen = {h.bug_id for h in hits}
    scored = []
    for rowid in top:
        _, bug_id, title, status, sig = rows[rowid]
        if bug_id in seen:
            continue
        score, tier = fused[rowid] / best, 2
        if rerank and sig:
            score, tier = 0.5 * score + 0.5 * minhash.similarity(query_sig, sig), 3
        scored.append(BugHit(bug_id=bug_id, title=title, status=BugStatus(status), score=round(score, 4), tier=tier))
    scored.sort(key=lambda h: h.score, reverse=True)
    return (hits + scored)[:limit]
