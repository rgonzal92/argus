"""Decisions: ambiguities and their answers, kept across Runs (`run_id IS NULL`, one row per page/question/tenant),
and Run-scoped blocking questions (`run_id` + `gate` in 'plan'/'close', optional `bug_id` for unplaced bugs)."""

import sqlite3
from collections.abc import Collection
from typing import Literal

import msgspec

from argus.core.models import Decision
from argus.store.db import now_ms

Gate = Literal["plan", "close"]
_COLS = (
    "decision_id, page_id, ticket_key, tenant, question, assumption, answer, blocking,"
    " asked_ms, answered_ms, run_id, gate, bug_id"
)


def _decision(row: sqlite3.Row) -> Decision:
    return msgspec.convert(dict(row), Decision, strict=False)


def ask(
    conn: sqlite3.Connection,
    question: str,
    *,
    page_id: int | None = None,
    ticket_key: str | None = None,
    tenant: str | None = None,
    assumption: str | None = None,
    blocking: bool = False,
    run_id: str | None = None,
    gate: Gate | None = None,
    bug_id: str | None = None,
    ts_ms: int | None = None,
) -> int:
    """Record an open question and return its id. Workspace questions (`run_id` is None) deduplicate across open and
    answered rows on (page, question, tenant). Run-scoped questions (`run_id` set) deduplicate matching *open* rows
    on (run_id, gate, bug_id, question); asking again after an earlier row was answered creates a fresh row."""
    if run_id is None and (gate is not None or bug_id is not None):
        raise ValueError("gate and bug_id require run_id")
    if run_id is not None:
        resolved_gate: Gate = gate or ("close" if bug_id is not None else "plan")
        existing = conn.execute(
            "SELECT decision_id FROM decisions WHERE run_id = ? AND gate = ?"
            " AND coalesce(bug_id, '') = coalesce(?, '') AND question = ? AND answer IS NULL",
            (run_id, resolved_gate, bug_id, question),
        ).fetchone()
        if existing:
            return int(existing[0])
        cur = conn.execute(
            "INSERT INTO decisions(page_id, ticket_key, tenant, question, assumption, blocking, asked_ms,"
            " run_id, gate, bug_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                page_id,
                ticket_key,
                tenant,
                question,
                assumption,
                int(blocking),
                ts_ms or now_ms(),
                run_id,
                resolved_gate,
                bug_id,
            ),
        )
        assert cur.lastrowid is not None
        return int(cur.lastrowid)
    conn.execute(
        "INSERT INTO decisions(page_id, ticket_key, tenant, question, assumption, blocking, asked_ms)"
        " VALUES (?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
        (page_id, ticket_key, tenant, question, assumption, int(blocking), ts_ms or now_ms()),
    )
    row = conn.execute(
        "SELECT decision_id FROM decisions WHERE run_id IS NULL AND coalesce(page_id, 0) = coalesce(?, 0)"
        " AND question = ? AND coalesce(tenant, '') = coalesce(?, '')",
        (page_id, question, tenant),
    ).fetchone()
    return int(row[0])


PAGE_CONFIRM = "page:"


def approved_pages(conn: sqlite3.Connection, run_id: str) -> set[int]:
    return {
        pid
        for (pid,) in conn.execute(
            """SELECT page_id FROM decisions JOIN pages USING(page_id)
            WHERE run_id=? AND gate='plan' AND blocking AND bug_id IS NULL
            AND assumption=? || route_pattern AND answer='yes'""",
            (run_id, PAGE_CONFIRM),
        )
    }


def pending_pages(conn: sqlite3.Connection, run_id: str, pending: list[int]) -> None:
    conn.execute(
        """UPDATE decisions SET blocking=decision_id IN (SELECT value FROM json_each(?))
        WHERE run_id=? AND gate='plan' AND page_id IS NOT NULL AND answer IS NULL AND instr(assumption,?)=1""",
        (msgspec.json.encode(pending).decode(), run_id, PAGE_CONFIRM),
    )


def get(conn: sqlite3.Connection, decision_id: int) -> Decision | None:
    row = conn.execute(f"SELECT {_COLS} FROM decisions WHERE decision_id = ?", (decision_id,)).fetchone()
    return _decision(row) if row else None


def answer(conn: sqlite3.Connection, decision_id: int, text: str, *, ts_ms: int | None = None) -> bool:
    """Answer (or re-answer) a question. False when there is no such decision."""
    if not text.strip():
        raise ValueError("an answer needs text")
    cur = conn.execute(
        "UPDATE decisions SET answer = ?, answered_ms = ? WHERE decision_id = ?",
        (text, ts_ms or now_ms(), decision_id),
    )
    return cur.rowcount == 1


def open_blocking(
    conn: sqlite3.Connection,
    ticket_key: str | None,
    run_id: str,
    *,
    gate: Gate | None = None,
    run_only: bool = False,
) -> list[Decision]:
    """Unanswered blocking questions for `run_id` (and `ticket_key` unless `run_only` or `gate == 'close'`)."""
    with_ticket = not run_only and gate != "close" and ticket_key is not None
    run_match = "run_id = :run AND gate = :gate" if gate else "run_id = :run"
    scope = run_match
    if with_ticket:
        scope = f"(({run_match}) OR (run_id IS NULL AND ticket_key=:key))"
    rows = conn.execute(
        f"SELECT {_COLS} FROM decisions WHERE answer IS NULL AND blocking = 1 AND {scope} ORDER BY decision_id",
        {"key": ticket_key, "run": run_id, "gate": gate},
    )
    return [_decision(r) for r in rows]


def answered_for(
    conn: sqlite3.Connection,
    *,
    ticket_key: str | None = None,
    page_id: int | None = None,
    tenant: str | None = None,
) -> list[Decision]:
    """Answered workspace decisions about the ticket or page (with neither, all answered). Never a Run's own."""
    rows = conn.execute(
        f"SELECT {_COLS} FROM decisions WHERE answer IS NOT NULL AND run_id IS NULL"
        " AND ((:key IS NULL AND :page IS NULL) OR ticket_key = :key OR page_id = :page)"
        " AND (:tenant IS NULL OR tenant IS NULL OR tenant = :tenant) ORDER BY decision_id",
        {"key": ticket_key, "page": page_id, "tenant": tenant},
    )
    return [_decision(r) for r in rows]


def about(
    conn: sqlite3.Connection,
    *,
    page_ids: Collection[int] = (),
    ticket_key: str | None = None,
    tenant: str | None = None,
    limit: int = 50,
) -> list[Decision]:
    """Answered and open workspace decisions about any of the pages or the ticket, never a Run's own. Newest first."""
    rows = conn.execute(
        f"SELECT {_COLS} FROM decisions WHERE run_id IS NULL"
        " AND (page_id IN (SELECT value FROM json_each(:pages)) OR ticket_key = :key)"
        " AND (:tenant IS NULL OR tenant IS NULL OR tenant = :tenant) ORDER BY decision_id DESC LIMIT :limit",
        {"pages": msgspec.json.encode(list(page_ids)).decode(), "key": ticket_key, "tenant": tenant, "limit": limit},
    )
    return [_decision(r) for r in rows]


def for_bug(conn: sqlite3.Connection, run_id: str, bug_id: str) -> Decision | None:
    row = conn.execute(
        f"SELECT {_COLS} FROM decisions WHERE run_id=? AND bug_id=? AND answer IS NOT NULL"
        " ORDER BY answered_ms DESC, decision_id DESC LIMIT 1",
        (run_id, bug_id),
    ).fetchone()
    return _decision(row) if row else None
