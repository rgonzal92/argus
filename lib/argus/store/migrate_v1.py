"""admin migrate-v1: import bugs (with sightings and Jira keys), confirmed locators and answered questions
from a v1 database. The v1 file is opened read-only. Running it twice changes nothing. Reports counts only."""

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import msgspec

from argus.core.enums import BugStatus, Severity
from argus.core.fingerprint import normalize_route
from argus.core.models import FRAME_SEP, BugObservation, Locator
from argus.store import bugs, navigation
from argus.store.db import now_ms, write
from argus.store.pages import ensure_page, page_for_path

_COPY_STATUS = {"FILED", "FIXED", "INVALID", "REGRESSED"}
_Q = r"""(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")"""
_FRAME = re.compile(rf"(?:locator\({_Q}\)\.contentFrame\(\)|frameLocator\({_Q}\))\.")
_TEST_ID = re.compile(rf"getByTestId\({_Q}\)")
_ROLE = re.compile(rf"getByRole\({_Q}(?:\s*,\s*\{{[^}}]*?\bname\s*:\s*{_Q}[^}}]*\}})?\)")
_CSS = re.compile(rf"locator\({_Q}\)")


class MigrateReport(msgspec.Struct, frozen=True):
    bugs: int = 0
    sightings: int = 0
    locators: int = 0
    locators_skipped: int = 0
    decisions: int = 0
    values_remapped: int = 0


def _q(m: re.Match[str], first: int) -> str:
    return m.group(first) if m.group(first) is not None else m.group(first + 1)


def parse_locator(expr: str) -> dict[str, str] | None:
    """Anchors from one v1 locator expression, or None when it is not one of the three shapes argus keeps."""
    frames: list[str] = []
    rest = expr.strip()
    while m := _FRAME.match(rest):
        frames.append(_q(m, 1) if m.group(1) is not None or m.group(2) is not None else _q(m, 3))
        rest = rest[m.end() :]
    out = {"frame_chain": FRAME_SEP.join(frames)}
    if m := _TEST_ID.fullmatch(rest):
        out["test_id"] = _q(m, 1)
    elif m := _ROLE.fullmatch(rest):
        out["aria_role"] = _q(m, 1)
        if m.group(3) is not None or m.group(4) is not None:
            out["aria_name"] = _q(m, 3)
    elif m := _CSS.fullmatch(rest):
        out["stable_selector"] = _q(m, 1)
    else:
        return None
    return out


def _ms(text: str | None, default: int) -> int:
    if not text:
        return default
    try:
        dt = datetime.fromisoformat(text.strip().replace(" ", "T", 1))
    except ValueError:
        return default
    return int((dt if dt.tzinfo else dt.replace(tzinfo=UTC)).timestamp() * 1000)


def _page(conn: sqlite3.Connection, path: str | None) -> int:
    """The page a v1 path is on: the code map's ('/items/42' is on '/items/:itemId'), else its normalized route."""
    return page_for_path(conn, path or "/") or ensure_page(conn, normalize_route(path or "/"))


def _tables(v1: sqlite3.Connection) -> set[str]:
    return {r[0] for r in v1.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def migrate(conn: sqlite3.Connection, v1_path: Path) -> MigrateReport:
    v1 = sqlite3.connect(f"{v1_path.resolve().as_uri()}?mode=ro", uri=True)
    v1.row_factory = sqlite3.Row
    try:
        with write(conn):
            return _import(conn, v1, _tables(v1))
    finally:
        v1.close()


def _import(conn: sqlite3.Connection, v1: sqlite3.Connection, tables: set[str]) -> MigrateReport:
    n_bugs = n_sight = n_loc = n_skip = n_dec = n_remap = 0
    t0 = now_ms()
    by_hash: dict[str, tuple[str, int]] = {}
    last_fields: list[tuple[str | None, int, str]] = []  # set after the sightings, which would overwrite them
    if "bugs" in tables:
        for b in v1.execute("SELECT * FROM bugs"):
            first, last = _ms(b["first_seen"], t0), _ms(b["last_seen"], t0)
            status_text = (b["status"] or "").upper()
            if status_text in _COPY_STATUS:
                status = BugStatus(status_text)
            else:
                n_remap += status_text != "OPEN"
                confirmed = (b["classification"] or "").upper().startswith("CONFIRMED")
                status = BugStatus.CONFIRMED if confirmed else BugStatus.SUSPECTED
            sev_text = (b["severity"] or "").upper()
            n_remap += sev_text not in Severity.__members__
            # Keyed in meta, not by the 'v1:' fingerprint, which a re-sighting rebinds.
            key = f"v1_bug:{b['hash']}"
            row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
            existing = str(row[0]) if row else None
            if existing is None:
                obs = BugObservation(
                    route_pattern=normalize_route(b["page"] or "/"),
                    title=b["title"] or "(untitled)",
                    symptom=b["symptom"] or "",
                    severity=Severity.__members__.get(sev_text, Severity.MEDIUM),
                    endpoint=b["endpoint"],
                )
                page_id, fp = _page(conn, b["page"]), f"v1:{b['hash']}"
                existing = bugs.insert_bug(
                    conn, obs, status=status, build=b["first_build"], fingerprint=fp, page_id=page_id, ts_ms=first
                )
                conn.execute("INSERT INTO meta(key, value) VALUES (?, ?)", (key, existing))
                conn.execute(
                    "UPDATE bugs SET jira_key = ?, fixed_build = ?, regressed_count = ? WHERE bug_id = ?",
                    (b["jira_key"], b["fixed_build"], b["regressed_count"] or 0, existing),
                )
                last_fields.append((b["last_build"], last, existing))
                n_bugs += 1
            by_hash[b["hash"]] = (existing, first)
    if "sightings" in tables:
        for s in v1.execute("SELECT run_id, hash, build FROM sightings WHERE hash IS NOT NULL AND run_id IS NOT NULL"):
            if s["hash"] in by_hash:
                bug_id, first = by_hash[s["hash"]]
                n_sight += bugs.add_sighting(conn, bug_id, s["run_id"], build=s["build"], ts_ms=first)
    conn.executemany(
        "UPDATE bugs SET last_build = coalesce(?, last_build), last_seen_ms = ? WHERE bug_id = ?", last_fields
    )
    if "locators" in tables:
        for loc in v1.execute(
            "SELECT page, name, locator, build, last_verified FROM locators WHERE coalesce(stale, 0) = 0"
        ):
            anchors = parse_locator(loc["locator"] or "")
            if anchors is None or not loc["name"]:
                n_skip += 1
                continue
            page_id = _page(conn, loc["page"])
            if navigation.get_locator(conn, page_id, loc["name"]) is None:
                navigation.save_locator(
                    conn,
                    Locator(page_id=page_id, intent=loc["name"], **anchors),
                    loc["build"],
                    ts_ms=_ms(loc["last_verified"], t0),
                )
                n_loc += 1
    if "questions" in tables:
        for q in v1.execute("SELECT * FROM questions WHERE status = 'resolved' AND answer IS NOT NULL"):
            cur = conn.execute(
                "INSERT INTO decisions(page_id, ticket_key, tenant, question, answer, asked_ms, answered_ms)"
                " VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (
                    _page(conn, q["page"]),
                    q["ticket"],
                    q["scope"],
                    q["text"],
                    q["answer"],
                    _ms(q["first_seen"], t0),
                    _ms(q["last_seen"], t0),
                ),
            )
            n_dec += cur.rowcount
    return MigrateReport(
        bugs=n_bugs,
        sightings=n_sight,
        locators=n_loc,
        locators_skipped=n_skip,
        decisions=n_dec,
        values_remapped=n_remap,
    )
